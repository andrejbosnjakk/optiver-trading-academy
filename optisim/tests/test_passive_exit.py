from types import SimpleNamespace

import numpy as np
import pytest

from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import FVEngine, Opp, PassiveExit


def setup_exchange(side="ask", arrival_ns=None, arrival_ioc=True):
    rows = [(0, 0, 1, 4998, 40, 0, 0, False), (0, 0, 2, 5004, 40, 1, 0, False)]
    if arrival_ns is not None:
        rows.append((arrival_ns, 0, 3, 5003 if side == "ask" else 4999, 8, side == "bid", 0, arrival_ioc))
    columns = ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc")
    exchange = SimExchange(dict(zip(columns, map(np.array, zip(*rows)), strict=True)) | {"instruments": ["MU"]})
    exchange._advance_to(0)
    exchange._pos[0] = 12 if side == "ask" else -12
    engine = FVEngine(modules="bot625_taker,passive_exit", taker_stocks="MU", taker_position_cap=90, position_limit=95)
    engine._ex = exchange
    engine._setup(exchange)
    return engine, exchange


def quote(engine, exchange, side, size=8, price=None):
    price = price if price is not None else (50.03 if side == "ask" else 49.99)
    engine._hedged_exposure = None
    engine._maintain_quotes(exchange, None, [Opp(PassiveExit.name, "MU", side, price, size, .03, kind="quote")])


@pytest.mark.parametrize("side", ["ask", "bid"])
def test_resting_fill_during_same_side_ioc_cannot_flip(side, monkeypatch):
    engine, exchange = setup_exchange(side, arrival_ns=8_000_000)
    quote(engine, exchange, side)
    insert = exchange.insert_order

    def assert_reservation(inst, **order):
        assert engine._exit_iocs[(inst, side)] == 4
        assert engine._exit_reservations(inst, side) == 12
        return insert(inst, **order)

    monkeypatch.setattr(exchange, "insert_order", assert_reservation)
    price = 49.98 if side == "ask" else 50.04
    engine._hedged_exposure = None
    take = Opp("bot625_taker", "MU", side, price, 90, .10)
    take.meta = {"best": price, "fair": 50.01}
    engine._takes(exchange, None, [take])
    assert exchange.get_positions()["MU"] == 0
    assert not engine._exit_iocs and not exchange.get_outstanding_orders("MU")
    assert [(fill[4], fill[5]) for fill in exchange.fills_log] == [(8, "passive"), (4, "aggressive")]


def test_refused_cancel_is_reserved_and_reprice_waits_for_retirement(monkeypatch):
    engine, exchange = setup_exchange()
    quote(engine, exchange, "ask")
    first, = exchange.get_outstanding_orders("MU")
    delete = exchange.delete_order
    monkeypatch.setattr(exchange, "delete_order", lambda *args, **kwargs: SimpleNamespace(success=False))
    quote(engine, exchange, "ask", price=50.02)
    assert engine._exit_reservations("MU", "ask") == 8
    assert list(exchange.get_outstanding_orders("MU")) == [first]
    monkeypatch.setattr(exchange, "delete_order", delete)
    quote(engine, exchange, "ask", price=50.02)
    assert not exchange.get_outstanding_orders("MU")
    quote(engine, exchange, "ask", size=20, price=50.02)
    second, = exchange.get_outstanding_orders("MU").values()
    assert second.order_id != first and second.price == 50.02 and second.volume == 12
    assert all(action[2] != "amend" for action in exchange.actions_log)


def test_do_not_quote_while_an_ioc_is_unresolved():
    engine, exchange = setup_exchange()
    engine._exit_iocs["MU", "ask"] = 4
    quote(engine, exchange, "ask")
    assert not exchange.get_outstanding_orders("MU")


def test_post_only_rejects_price_that_crosses_at_effective_time():
    engine, exchange = setup_exchange(arrival_ns=4_000_000, arrival_ioc=False)
    quote(engine, exchange, "ask")
    assert not exchange.fills_log and not exchange.get_outstanding_orders("MU")
    assert exchange.actions_log[-1][-1] == "post-only order would cross"


def test_passive_exit_refuses_live_client():
    engine = FVEngine(modules="bot625_taker,passive_exit", taker_stocks="MU", taker_position_cap=90)
    with pytest.raises(ValueError, match="requires offline"):
        engine._setup(SimpleNamespace())
