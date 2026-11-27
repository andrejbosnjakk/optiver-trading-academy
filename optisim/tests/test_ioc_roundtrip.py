"""IOC round trip on ASML (buy 1 every 10s, sell 5s later), checked against an independent,
naive book rebuild (dict of orders, recomputed from scratch at each action's effective time).

Run:  python -m optisim.tests.test_ioc_roundtrip
"""
import sys

import pandas as pd
import pyarrow.compute as pc
import pyarrow.parquet as pq

from optisim.backtest import run_backtest
from optisim.data import DEFAULT_DATA_DIR, to_ns
from optisim.strategies.ioc_roundtrip import IocRoundTrip

START, END = "2026-11-25 17:00:00", "2026-11-25 17:02:00"
LATENCY_MS = 5


def naive_best(rows, t_ns):
    """Best bid/ask of ASML at time t from limit rows with timestamp <= t (independent of optisim.book)."""
    live = {}
    for r in rows[rows.timestamp_ns <= t_ns].itertuples(index=False):
        if r.volume == 0:
            live.pop(r.order_id, None)
        else:
            live[r.order_id] = (r.side, round(r.price, 2), r.volume)
    bids = [p for s, p, v in live.values() if s == "bid"]
    asks = [p for s, p, v in live.values() if s == "ask"]
    best_bid, best_ask = max(bids), min(asks)
    bid_vol = sum(v for s, p, v in live.values() if s == "bid" and p == best_bid)
    ask_vol = sum(v for s, p, v in live.values() if s == "ask" and p == best_ask)
    return best_bid, bid_vol, best_ask, ask_vol


def main():
    strat = IocRoundTrip()
    ex, summary = run_backtest(strat, "test_ioc_roundtrip", START, END, ["ASML"], tick_ms=100,
                               latency_ms=LATENCY_MS, verbose=False)
    acts = pd.read_parquet("runs/test_ioc_roundtrip/actions.parquet")
    fills = pd.read_parquet("runs/test_ioc_roundtrip/fills.parquet")
    rows = pq.read_table(DEFAULT_DATA_DIR / "orders.parquet",
                         columns=["timestamp_ns", "order_id", "price", "volume", "side", "order_type"],
                         filters=(pc.field("instrument_id") == "ASML") & (pc.field("timestamp_ns") <= to_ns(END))
                         ).to_pandas()
    rows = rows[rows.order_type == "limit"]

    ok = True
    pos, cash = 0, 0.0
    print(f"{'sent':>15} {'effective':>15} side limit | naive book at effect: bid(vol) ask(vol) | fill  | pos  cash")
    for a in acts.itertuples(index=False):
        bb, bv, ba, av = naive_best(rows, a.effective_ns)
        f = fills[fills.order_id == a.order_id]
        if a.side == "bid":
            exp_fill = ba if ba <= a.price else None
        else:
            exp_fill = bb if bb >= a.price else None
        got = (f.price.iloc[0] if len(f) else None)
        got_vol = int(f.volume.sum()) if len(f) else 0
        if got is not None:
            pos += got_vol if a.side == "bid" else -got_vol
            cash += (-1 if a.side == "bid" else 1) * got_vol * got
        good = (got == exp_fill) and (got_vol == (a.volume if exp_fill is not None else 0)) and a.effective_ns - a.sent_ns == LATENCY_MS * 10**6
        ok &= good
        t = lambda ns: pd.Timestamp(ns, tz="UTC").strftime("%H:%M:%S.%f")[:-3]
        print(f"{t(a.sent_ns):>15} {t(a.effective_ns):>15} {a.side:>4} {a.price:6.2f} | "
              f"{bb:6.2f}({bv:4d}) {ba:6.2f}({av:4d}) | {str(got):>6} | {pos:3d} {cash:9.2f} {'OK' if good else 'MISMATCH'}")

    sim_pos = ex.get_positions()["ASML"]
    sim_cash = ex.get_cash()
    print(f"\nsim position {sim_pos}, hand position {pos}; sim cash {sim_cash:.2f}, hand cash {cash:.2f}")
    ok &= sim_pos == pos and abs(sim_cash - cash) < 1e-6
    ok &= len(fills) > 0 and set(fills.liquidity) == {"aggressive"}
    print("trade history:", ex.get_trade_history("ASML")[:2])
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
