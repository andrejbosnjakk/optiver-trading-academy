"""bot625_taker: trigger, size, skew, group room, cooldown, log-only arming; FairValue.bots_fair; BookBots."""
from types import SimpleNamespace as NS

from optisim.strategies.fv_engine import BookBots, Bot625Taker, FairValue, FVEngine


def lv(*pv):
    return [NS(price=p, volume=v) for p, v in pv]


def ctx(asks, bids, fair=10.0, pos=0, group=False, gd=0.0, room=float("inf"), now=0):
    return NS(now=now, books={"MU": NS(asks=lv(*asks), bids=lv(*bids))}, pos={"MU": pos}, tick=lambda i: 0.01,
              fv_bots=lambda s: fair, in_group=lambda s: group, gdelta=lambda s: gd,
              taker_room=lambda s, side: room, quote_age=lambda s, side, px: 40.0,
              quote_src=lambda s, side, px: "625")


def make(**kw):
    kw.setdefault("arm_after_s", 0)
    m = Bot625Taker(stocks="MU", bandit=False, keep_log=True, **kw)
    m.setup({"MU": None})
    return m


def test_trigger_and_size():
    m = make(edge=0.05, size=95)
    o = m.opportunities(ctx([(9.94, 60), (9.95, 70), (9.96, 500)], [(9.90, 10)]))
    assert len(o) == 1 and o[0].side == "bid"
    assert abs(o[0].price - 9.95) < 1e-9 and o[0].size == 95      # 60 + 70 up to fair - X, capped at 95
    o = make(edge=0.05).opportunities(ctx([(9.94, 60), (9.95, 70), (9.96, 500)], [(9.90, 10)]))
    assert o[0].size == 130            # default: the resting volume; the engine caps it by the room to the far limit
    assert abs(o[0].edge - 0.06) < 1e-9 and o[0].plans == []
    assert m.opportunities(ctx([(9.96, 100)], [(9.90, 10)])) == []   # only 0.04 from fair


def test_price_at_level_and_levels():
    """run20: IOCs at fair - X with X = 0.03 earned 0.049/lot. Priced at the detected level, X only gates."""
    m = make(edge=0.08, levels=(0.08, 0.10, 0.12), price_at_level=True)
    assert m.LEVELS == (0.08, 0.10, 0.12)
    o = m.opportunities(ctx([(9.90, 60), (9.91, 70)], [(9.80, 10)]))
    assert len(o) == 1 and abs(o[0].price - 9.90) < 1e-9 and o[0].size == 60   # only the detected level
    assert m.opportunities(ctx([(9.93, 60)], [(9.80, 10)])) == []              # 0.07 < X = 0.08
    o = m.opportunities(ctx([(9.90, 100)], [(10.09, 25), (10.08, 40)]))
    assert [x.side for x in o] == ["bid", "ask"] and abs(o[1].price - 10.09) < 1e-9 and o[1].size == 25


def test_sell_side_and_skew():
    m = make(edge=0.05, skew=0.001)
    # long 50: fair shifts to 9.95, so a bid at 10.00 is enough to sell, and an ask at 9.94 is not enough to buy
    o = m.opportunities(ctx([(9.94, 100)], [(10.00, 30)], pos=50))
    assert [x.side for x in o] == ["ask"] and o[0].size == 30


def test_group_room_and_cooldown():
    m = make(edge=0.05)
    o = m.opportunities(ctx([(9.90, 100)], [(9.80, 10)], group=True, gd=60.0, room=10.0))
    assert o[0].size == 10                                          # band room caps it
    m.on_sent(1, o[0], 10, 0)
    assert m.opportunities(ctx([(9.90, 100)], [(9.80, 10)], now=10_000_000)) == []        # within 25 ms
    assert len(m.opportunities(ctx([(9.90, 100)], [(9.80, 10)], now=30_000_000))) == 1


def test_bots_fair_excludes_625():
    f = FairValue()
    f.sizes = {"MU": (200, 625, 300)}
    for size, b, a in ((200, 9.9, 10.1), (625, 10.4, 10.6), (300, 9.95, 10.15)):
        f.last[("MU", size, "bid")], f.last[("MU", size, "ask")] = b, a
    assert abs(f.bots_fair("MU") - 10.025) < 1e-9


def test_log_only_then_arm():
    m = make(edge=0.05, arm_after_s=60)
    book = ([(9.90, 100)], [(9.80, 10)])
    assert m.opportunities(ctx(*book, now=0)) == [] and not m.armed
    assert m.opportunities(ctx(*book, now=10**9)) == []
    assert [r[-1] for r in m.det_log] == ["log_only"]               # one detection, logged once
    assert len(m.opportunities(ctx(*book, now=61 * 10**9))) == 1 and m.armed
    m2 = make(edge=0.05, arm_after_s=60)
    m2.opportunities(ctx([(9.99, 100)], [(9.98, 10)], now=0))       # nothing detected in the window
    m2.opportunities(ctx([(9.99, 100)], [(9.98, 10)], now=61 * 10**9))
    assert not m2.armed


def test_skip_reason_logged():
    m = make(edge=0.05)
    o = m.opportunities(ctx([(9.90, 100)], [(9.80, 10)]))[0]
    m.on_skip(o, "budget", 5)
    m.on_skip(o, "budget", 6)                                        # same outcome: not repeated
    m.on_sent(7, o, 100, 7)
    assert [r[-1] for r in m.det_log] == ["budget", "sent 100"]


def bk(bids, asks):
    return NS(bids=lv(*bids), asks=lv(*asks))


def tk(side, vol):
    return NS(aggressor_side=side, volume=vol, price=0.0)


def test_bookbots_infers_bot_quotes():
    b = BookBots({"MU": (200, 300)})
    b.update("MU", bk([(9.99, 300), (9.98, 200)], [(10.01, 300), (10.02, 200)]), [], 0)   # cold start
    assert abs(b.fair("MU") - 10.0) < 1e-9
    b.update("MU", bk([(10.00, 300), (9.98, 200)], [(10.01, 300), (10.02, 200)]), [], 1)  # 300 bot bid moved up
    assert b.px[("MU", 300, "bid")] == 10.00
    # 625 ask at 9.90 sweeps both bids (500 lots) and rests 125: tagged 625, bot prices kept
    b.update("MU", bk([], [(9.90, 125), (10.01, 300), (10.02, 200)]), [tk("ask", 300), tk("ask", 200)], 2)
    assert b.src("MU", "ask", 9.90) == "625" and abs(b.fair("MU") - 10.0025) < 1e-9
    # the 200 bot's new bid at 9.99 crosses the 9.90 residual: 125 filled, 75 rest -> still recognised
    b.update("MU", bk([(9.99, 75)], [(10.01, 300), (10.02, 200)]), [tk("bid", 125)], 3)
    assert b.px[("MU", 200, "bid")] == 9.99
    # someone else's 95 lots: ignored
    b.update("MU", bk([(9.99, 75), (9.97, 95)], [(10.01, 300), (10.02, 200)]), [], 4)
    assert b.px[("MU", 200, "bid")] == 9.99 and b.age_ms("MU", "bid", 9.97, 4_000_000) == 4.0 - 4e-6


def test_trade_tick_deque_mutation_retries_then_keeps_625_signal():
    f = FairValue()
    f.setup({}, ("MU",))
    current_book = bk([(9.99, 300), (9.98, 200)], [(10.01, 300), (10.02, 200)])
    errors = []
    polls = []

    def poll(inst):
        polls.append(inst)
        if errors:
            raise errors.pop()
        return []

    ex = NS(poll_new_trade_ticks=poll, get_last_price_book=lambda inst: current_book)
    f.update(ex, 0)
    errors.extend([RuntimeError("deque mutated during iteration")] * 2)
    current_book = bk([(9.80, 20)], [(9.90, 125), (10.01, 300), (10.02, 200)])
    assert f.update(ex, 1)
    state = ctx([(9.90, 125)], [(9.80, 20)], now=1)
    state.fv_bots = f.bots_fair
    assert polls == ["MU"] * 4
    assert [o.side for o in make().opportunities(state)] == ["bid"]


def test_trade_tick_deque_mutation_exhaustion_skips_orders_then_recovers():
    engine = FVEngine(modules=[make()], position_limit=90)
    now = 0
    book = bk([(9.99, 300), (9.98, 200)], [(10.01, 300), (10.02, 200)])
    sent = []

    def insert(inst, **order):
        sent.append((inst, order))
        return NS(success=True, order_id=1)

    ex = NS(poll_new_trade_ticks=lambda inst: [], get_last_price_book=lambda inst: book,
            sim_time_ns=lambda: now, get_positions=lambda: {}, get_outstanding_orders=lambda inst: {},
            get_instruments=lambda: {"MU": NS(instrument_type="STOCK", tick_size=.01)},
            poll_new_trades=lambda inst: [], insert_order=insert)
    engine.on_tick(ex)
    assert not sent
    seen_book = engine.fair._seen_book["MU"]
    polls = []

    def poll(inst):
        polls.append(inst)
        if inst == "MU":
            raise RuntimeError("deque mutated during iteration")
        return []

    ex.poll_new_trade_ticks = poll
    book = bk([(9.80, 20)], [(9.90, 125), (10.01, 300), (10.02, 200)])
    now += 1
    engine.on_tick(ex)
    assert polls.count("MU") == 3 and not sent
    assert engine.fair._seen_book["MU"] is seen_book
    ex.poll_new_trade_ticks = lambda inst: []
    now += 1
    engine.on_tick(ex)
    assert engine.fair._seen_book["MU"] is book
    assert [(inst, order["side"], order["order_type"]) for inst, order in sent] == [("MU", "bid", "ioc")]


def test_trade_tick_other_runtime_error_propagates():
    f = FairValue()
    f.setup({}, ("MU",))

    def poll(inst):
        raise RuntimeError("unexpected client error")

    try:
        f.update(NS(poll_new_trade_ticks=poll), 0)
    except RuntimeError as exc:
        assert str(exc) == "unexpected client error"
    else:
        raise AssertionError("unrelated poll errors must propagate")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_bandit_arms_from_levels():
    m = Bot625Taker(stocks="MU", bandit=True, arm_after_s=0, levels=(0.08, 0.10, 0.12))
    m.setup({"MU": None})
    assert m.x["MU"] in (0.08, 0.10, 0.12)


def test_burst_cap_rounds_down():
    from optisim.live.guard import burst_cap
    assert (burst_cap(20), burst_cap(22), burst_cap(24)) == (6, 6, 7)
