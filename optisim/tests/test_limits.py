"""Exchange limits: position limit, outstanding volume, rate limit (each disconnects and deletes all
our orders) and the delta penalty.

Run:  python -m optisim.tests.test_limits
"""
import sys

from optisim.data import load_events, to_ns
from optisim.sim_exchange import SimExchange

T0 = to_ns("2026-11-25 17:00")


def fresh(events):
    ex = SimExchange(events, latency_ms=1)
    ex._advance_to(T0)
    ex._now = T0
    return ex


def far_bid(ex, inst):
    return round(ex.get_last_price_book(inst).bids[0].price - 1.0, 2)  # far from the market: never fills


def main():
    events = load_events(instruments=["ASML", "ASML_DUAL"], end_ns=T0 + 120 * 10**9)
    checks = {}

    ex = fresh(events)
    p = far_bid(ex, "ASML")
    ok1 = ex.insert_order("ASML", price=p, volume=60, side="bid").success
    r = ex.insert_order("ASML", price=p, volume=41, side="bid")   # worst case 60+41 = 101 > 100
    checks["position limit: worst case 101 rejected"] = ok1 and not r.success
    checks["position limit: disconnected, orders deleted"] = (not ex.is_connected()
                                                              and not ex.get_outstanding_orders("ASML")
                                                              and ex.violations["position_limit"] == 1)

    ex = fresh(events)
    p = far_bid(ex, "ASML")
    ex.insert_order("ASML", price=p, volume=100, side="bid")
    ask = round(ex.get_last_price_book("ASML").asks[0].price + 1.0, 2)
    r = ex.insert_order("ASML", price=ask, volume=100, side="ask")   # 200 open: allowed
    r2 = ex.insert_order("ASML", price=ask, volume=1, side="ask")    # 201 open: violation
    checks["outstanding volume: 200 ok, 201 rejected"] = r.success and not r2.success \
        and ex.violations["outstanding_volume_limit"] == 1

    ex = fresh(events)
    p = far_bid(ex, "ASML")
    results = [ex.insert_order("ASML", price=p, volume=1, side="bid").success for _ in range(26)]
    checks["rate limit: 25 actions ok, 26th within 1s rejected"] = all(results[:25]) and not results[25] \
        and ex.violations["rate_limit"] == 1 and not ex.get_outstanding_orders("ASML")

    ex = fresh(events)
    for inst in ("ASML", "ASML_DUAL"):
        a = ex.get_last_price_book(inst).asks[0].price
        ex.insert_order(inst, price=round(a + 0.5, 2), volume=60, side="bid", order_type="ioc")
    pos = ex.get_positions()
    t_breach = ex._now
    ex._advance_to(t_breach + 9 * 10**9)
    n9 = ex.violations["delta_penalty"]
    ex._advance_to(t_breach + 10 * 10**9 + 1)
    pos_after = ex.get_positions()
    pen = [f for f in ex.fills_log if f[5] == "penalty"]
    print("positions before penalty:", pos, "after:", pos_after, "penalty fill:", pen)
    checks["delta penalty after 10s: 10% of delta closed"] = (
        sum(pos.values()) >= 100 and n9 == 0 and ex.violations["delta_penalty"] == 1
        and sum(pos.values()) - sum(pos_after.values()) == sum(pos.values()) // 10)

    for k, v in checks.items():
        print(f"{'OK  ' if v else 'FAIL'} {k}")
    print("PASS" if all(checks.values()) else "FAIL")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
