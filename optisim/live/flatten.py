"""Cancel all orders and close all positions with IOCs.

    python flatten.py [--slack 0.05] [--timeout-s 30]

Each IOC goes at the instrument's best opposite price made worse by --slack, for the whole position.
It repeats until every position is 0 or the timeout passes, staying under 20 actions/s. A closing
order only reduces the position, so it can't breach the worst-case position limit. Only needs
optibook.
"""
import argparse
import time
from collections import deque

from optibook.synchronous_client import Exchange

MAX_ACTIONS_PER_S = 20


def flatten(exchange, slack=0.05, timeout_s=30.0, clock=time.time_ns, wait=time.sleep):
    """wait(seconds) pauses: 1 s first, so the exchange's rolling 1 s action window is clear (e.g. right
    after a strategy shut down), then 0.5 s between rounds, so position updates of the last IOCs have
    arrived and a close is not sent twice (which would flip the position)."""
    sent = deque()
    wait(1.0)

    def budget_ok():
        now = clock()
        while sent and sent[0] <= now - 1_000_000_000:
            sent.popleft()
        if len(sent) < MAX_ACTIONS_PER_S:
            sent.append(now)
            return True
        return False

    deadline = clock() + int(timeout_s * 1e9)
    instruments = list(exchange.get_positions())
    for inst in instruments:
        while not budget_ok():
            wait(0.05)
        exchange.delete_orders(inst)
    while clock() < deadline:
        open_positions = {i: p for i, p in exchange.get_positions().items() if p != 0}
        if not open_positions:
            break
        for inst, pos in open_positions.items():
            book = exchange.get_last_price_book(inst)
            side = "ask" if pos > 0 else "bid"
            lv = (book.bids if side == "ask" else book.asks) if book else None
            if not lv or not budget_ok():
                continue
            px = lv[0].price - slack if side == "ask" else lv[0].price + slack
            r = exchange.insert_order(inst, price=round(px, 2), volume=abs(pos), side=side, order_type="ioc")
            print(f"{inst}: {side} {abs(pos)} @ {px:.2f} ioc -> {r}")
        wait(0.5)
    left = {i: p for i, p in exchange.get_positions().items() if p != 0}
    print("flat" if not left else f"NOT flat after {timeout_s}s: {left}")
    return left


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--slack", type=float, default=0.05)
    ap.add_argument("--timeout-s", type=float, default=30)
    a = ap.parse_args(argv)
    exchange = Exchange()
    exchange.connect()
    flatten(exchange, a.slack, a.timeout_s)


if __name__ == "__main__":
    main()
