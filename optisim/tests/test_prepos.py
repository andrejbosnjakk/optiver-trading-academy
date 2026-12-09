"""bot625_preposition: one resting order per stock on the side the 625 bot's next through-fair order will sweep."""
from types import SimpleNamespace as NS

import pytest

from optisim.strategies.fv_engine import FVEngine, Preposition

FAIR = {"MU": 80.0, "UBER": 40.0}


def exchange_stub():
    ex = NS(now=1_000_000_000, positions={}, working={}, next_id=[100], log=[])
    defs = {s: NS(instrument_type="STOCK", tick_size=.01) for s in ("MU", "UBER")}
    ex.get_instruments = lambda: defs
    ex.get_positions = lambda: dict(ex.positions)
    ex.get_outstanding_orders = lambda s: dict(ex.working.get(s, {}))

    def insert_order(s, *, price, volume, side, order_type):
        oid = ex.next_id[0] = ex.next_id[0] + 1
        ex.working.setdefault(s, {})[oid] = NS(price=price, volume=volume, side=side)
        ex.log.append(("insert", s, side, price, volume))
        return NS(success=True, order_id=oid)

    def delete_order(s, *, order_id):
        ex.working.get(s, {}).pop(order_id, None)
        ex.log.append(("delete", s, order_id))
        return NS(success=True)
    ex.insert_order, ex.delete_order = insert_order, delete_order
    ex.sim_time_ns = lambda: ex.now
    return ex


def setup(ex, **kw):
    engine = FVEngine(modules="bot625_taker", taker_stocks="MU,UBER", taker_position_cap=90, position_limit=95,
                      max_actions_per_s=22, prepos=True, prepos_stocks="MU,UBER", **kw)
    engine._ex = ex
    engine._setup(ex)
    engine.fair.bots_fair = lambda s: FAIR.get(s)
    return engine


def ctx(engine, ex):
    return NS(now=ex.now, fv_bots=lambda s: FAIR.get(s), tick=lambda s: .01, books={}, order_events=lambda s: [],
              taker_room=lambda s, side: min(engine._taker_room(s, side, lambda i: 0.0),
                                             engine._taker_trial_room(s, side)))


def step(engine, ex, ms=10):
    ex.now += ms * 1_000_000
    engine._hedged_exposure = None
    engine._preposition(ex, ctx(engine, ex))


def test_through_fair_625_predicts_its_own_side_for_us():
    ex = exchange_stub()
    engine = setup(ex)
    taker = engine._mods["bot625_taker"]
    assert taker.min_x == {"MU": 0.10, "UBER": 0.10}
    taker.on_new("MU", "bid", 80.02)             # only 0.02 through fair: no prediction
    step(engine, ex)
    assert ex.log == []
    ex.positions["MU"] = -30
    taker.on_new("MU", "bid", 80.08)             # through-fair bid -> the next through-fair 625 is an ask: rest a bid
    step(engine, ex)
    # room: trial cap 90 + 30 (the taker's) < limit 95 + 30
    assert ex.log == [("insert", "MU", "bid", 79.93, 120)]
    step(engine, ex)
    assert len(ex.log) == 1                      # kept, not re-placed


def test_flip_deletes_the_rest_and_rests_on_the_other_side():
    ex = exchange_stub()
    engine = setup(ex)
    taker = engine._mods["bot625_taker"]
    taker.on_new("MU", "bid", 80.10)
    step(engine, ex)
    (oid, order), = ex.working["MU"].items()
    order.volume = 40                            # the sweep filled 50 of 90
    ex.positions["MU"] = 50
    taker.on_new("MU", "ask", 79.90)
    step(engine, ex)
    assert ex.log[1:] == [("delete", "MU", oid), ("insert", "MU", "ask", 80.07, 140)]
    assert Preposition.name in engine.stats and engine.stats[Preposition.name]["deletes_next625"] == 1


def test_fair_move_against_replaces_and_small_moves_keep():
    ex = exchange_stub()
    engine = setup(ex)
    engine._mods["bot625_taker"].on_new("UBER", "ask", 39.90)   # through-fair ask -> rest an ask
    step(engine, ex)
    assert ex.log == [("insert", "UBER", "ask", 40.07, 90)]
    FAIR["UBER"] = 40.02                          # 0.02 against the ask: keep
    step(engine, ex)
    assert len(ex.log) == 1
    FAIR["UBER"] = 40.04                          # 0.04 against: replace at the new fair
    try:
        step(engine, ex)
    finally:
        FAIR["UBER"] = 40.0
    assert ex.log[1][0] == "delete" and ex.log[2] == ("insert", "UBER", "ask", 40.11, 90)


def test_room_counts_every_working_order_on_that_side():
    ex = exchange_stub()
    engine = setup(ex)
    ex.positions["MU"] = 20
    ex.working["MU"] = {7: NS(price=79.5, volume=30, side="bid")}   # another working bid
    engine._mods["bot625_taker"].on_new("MU", "bid", 80.10)
    step(engine, ex)
    assert ex.log == [("insert", "MU", "bid", 79.93, 40)]           # hedged exposure 90 - 20 - 30


def test_old_prediction_expires_and_full_budget_waits():
    ex = exchange_stub()
    engine = setup(ex)
    engine._mods["bot625_taker"].on_new("MU", "bid", 80.10)
    engine._sent.extend([ex.now] * 22)
    step(engine, ex, ms=1)
    assert ex.log == [] and engine.stats[Preposition.name]["budget_skips"] == 1
    step(engine, ex, ms=1500)                     # budget back, but the prediction is older than max_wait
    assert ex.log == []


def test_prepos_requires_the_taker_on_its_stocks():
    ex = exchange_stub()
    engine = FVEngine(modules="bot625_taker", taker_stocks="MU", taker_position_cap=90, prepos=True,
                      prepos_stocks="MU,UBER")
    engine._ex = ex
    with pytest.raises(ValueError, match="prepos needs bot625_taker"):
        engine._setup(ex)
