"""Action budget (4 Dec review): the guard's limiter spreads requests over the second and counts
reconnects; the self-trade check sees in-flight inserts; quotes are kept until fair moves half a tick
or a competitor is at or better than them.

Run:  python -m optisim.tests.test_actions
"""
import tempfile
from types import SimpleNamespace as NS

from optisim.live.guard import Guard, SafeExchange
from optisim.strategies.fv_engine import _CompMM


class FakeEx:
    def __init__(self):
        self.t = 0
        self.orders = {}

    def get_outstanding_orders(self, inst):
        return dict(self.orders.get(inst, {}))


def test_limiter():
    g = Guard(NS(), max_actions_per_s=20, log_dir=tempfile.mkdtemp())
    ex = FakeEx()
    s = SafeExchange(ex, g)
    import optisim.live.guard as gm
    clock = [10**12]
    gm_clock = gm._clock
    gm._clock = lambda e: clock[0]
    try:
        assert s.rate_available() == 6                   # ceil(0.3 * 20) inside 250 ms
        for _ in range(6):
            s._sent.append(clock[0])
        assert s.rate_available() == 0                   # burst full, 14 left in the second
        clock[0] += 260_000_000
        assert s.rate_available() == 6
        for _ in range(6):
            s._sent.append(clock[0])
        clock[0] += 260_000_000
        for _ in range(6):
            s._sent.append(clock[0])
        clock[0] += 260_000_000
        assert s.rate_available() == 2                   # 18 in the last second: per-second cap binds
        s.count_requests(3)                               # a reconnect: login + subscriptions
        assert s.rate_available() == -1
        clock[0] += 1_000_000_000
        assert s.rate_available() == 6
    finally:
        gm._clock = gm_clock


def test_self_trade_inflight():
    g = Guard(NS(), max_actions_per_s=20, log_dir=tempfile.mkdtemp())
    ex = FakeEx()
    s = SafeExchange(ex, g)
    import time
    s._inflight[7] = ("ETF", "ask", 41.2, time.time_ns())          # inserted, no order update yet
    assert s._self_trade_error("ETF", "bid", 41.2) is not None
    assert s._self_trade_error("ETF", "bid", 41.1) is None
    assert s._self_trade_error("FUT", "bid", 41.2) is None
    ex.orders["ETF"] = {7: NS(side="ask", price=41.2, volume=5)}   # the update arrived
    assert s._self_trade_error("ETF", "bid", 41.3) is not None
    assert 7 not in s._inflight
    assert s._self_trade_error("ETF", "ask", 41.0, [("ETF", "bid", 41.0)]) is not None   # same batch
    # an order that filled completely never appears as outstanding: forgotten after INFLIGHT_MS
    import optisim.live.guard as gm
    s._inflight[8] = ("FUT", "ask", 60.0, time.time_ns() - (gm.INFLIGHT_MS + 1) * 1_000_000)
    assert s._self_trade_error("FUT", "bid", 60.1) is None


def test_requote():
    m = _CompMM(size=50, requote=0.03, skew=0.0)
    m.floor = {"F": 0.10}
    ctx = NS(tick=lambda i: 0.1, gdelta=lambda i: 0.0, w=lambda i: 1.0)
    # first placement: ask at the best other ask - tick (floor 100.1)
    assert abs(m._track(ctx, "F", "ask", 100.0, None, (100.5, 50)) - 100.4) < 1e-9
    cur = NS(price=100.4)
    # competitor steps back to 100.7: target 100.6, but we are still best and fair has not moved -> keep
    assert m._track(ctx, "F", "ask", 100.0, cur, (100.7, 50)) == 100.4
    # fair moves 0.04 (< half a tick): keep
    assert m._track(ctx, "F", "ask", 100.04, cur, (100.7, 50)) == 100.4
    # a competitor joins our price: requote one tick ahead (still above the floor)
    assert abs(m._track(ctx, "F", "ask", 100.04, cur, (100.4, 50)) - 100.3) < 1e-9
    cur = NS(price=100.3)
    # fair moves >= half a tick from where it was placed: requote (floor 100.2 -> 100.3 ... to target)
    assert abs(m._track(ctx, "F", "ask", 100.3, cur, (100.7, 50)) - 100.6) < 1e-9


if __name__ == "__main__":
    test_limiter()
    test_self_trade_inflight()
    test_requote()
    print("PASS")
