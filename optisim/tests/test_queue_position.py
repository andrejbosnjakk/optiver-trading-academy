"""Rest 1 lot at the best bid of ASML_DUAL; print the queue position over time and explain the
first passive fill with the historical event that caused it.

Run:  python -m optisim.tests.test_queue_position
"""
import sys

import pandas as pd
import pyarrow.compute as pc
import pyarrow.parquet as pq

from optisim.backtest import run_backtest
from optisim.data import DEFAULT_DATA_DIR
from optisim.strategies.rest_best_bid import RestBestBid

START, END = "2026-11-25 16:30", "2026-11-25 17:30"
INST = "ASML_DUAL"


def t(ns):
    return pd.Timestamp(ns, tz="UTC").strftime("%H:%M:%S.%f")[:-3]


class Recorder:
    """Wraps the strategy and records our queue position (sim-only helper) at every tick."""

    def __init__(self, inner):
        self.inner = inner
        self.rows = []

    def on_tick(self, ex):
        for oid, o in ex.get_outstanding_orders(INST).items():
            n_ahead, vol_ahead = ex.sim_queue_position(oid)
            self.rows.append((ex.sim_time_ns(), oid, o.price, n_ahead, vol_ahead))
        self.inner.on_tick(ex)


def main():
    rec = Recorder(RestBestBid(INST, max_position=3))
    ex, s = run_backtest(rec, "test_queue_position", START, END, [INST], tick_ms=100, latency_ms=5, verbose=False)
    q = pd.DataFrame(rec.rows, columns=["ts", "order_id", "price", "orders_ahead", "volume_ahead"])
    fills = pd.read_parquet("runs/test_queue_position/fills.parquet")
    print(f"{len(rec.inner.order_ids)} orders inserted, {len(fills)} fills, final position {s['positions'][INST]}")
    if fills.empty:
        print("FAIL: no passive fill")
        sys.exit(1)

    # explain the first fill of an order that actually had a queue in front of it, if there is one
    queued = set(q[q.volume_ahead > 0].order_id)
    f = next((r for r in fills.itertuples(index=False) if r.order_id in queued), fills.iloc[0])
    # queue history of the order that got filled (only rows where something changed)
    h = q[q.order_id == f.order_id]
    h = h[(h[["orders_ahead", "volume_ahead"]].diff().abs().sum(axis=1) != 0)]
    print(f"\nqueue position of order {f.order_id} (bid 1 @ {h.price.iloc[0]}), printed when it changes:")
    for r in h.itertuples(index=False):
        print(f"  {t(r.ts)}  orders ahead {r.orders_ahead:2d}  volume ahead {r.volume_ahead:4d}")

    print(f"\nfirst fill: {t(f.timestamp_ns)} {f.side} {f.volume} @ {f.price} {f.liquidity}, "
          f"caused by historical order {f.cause_order_id}")
    rows = pq.read_table(DEFAULT_DATA_DIR / "orders.parquet",
                         columns=["timestamp_ns", "order_id", "price", "volume", "side", "action", "order_type"],
                         filters=(pc.field("instrument_id") == INST) &
                                 (pc.field("timestamp_ns") >= int(f.timestamp_ns) - 50_000_000) &
                                 (pc.field("timestamp_ns") <= int(f.timestamp_ns) + 5_000_000)).to_pandas()
    print("historical rows around the fill (the causing order is marked >>):")
    for r in rows.itertuples(index=False):
        mark = ">>" if r.order_id == f.cause_order_id else "  "
        print(f"  {mark} {t(r.timestamp_ns)} id={r.order_id:<9} {r.side} {r.order_type:<5} {r.action:<11} "
              f"{r.price:.2f} x {r.volume}")
    last = h.iloc[-1]
    cause = rows[(rows.order_id == f.cause_order_id) & (rows.action == "new")].iloc[0]
    print(f"\nexplanation: incoming {cause.order_type} {cause.side} {cause.volume} @ {cause.price:.2f} crosses our "
          f"bid @ {f.price}; last recorded volume ahead of us was {int(last.volume_ahead)} "
          f"(plus any bids priced above ours), so {cause.volume} - ahead > 0 -> we get {f.volume} lot.")
    ok = f.liquidity == "passive" and cause.side == "ask" and cause.price <= f.price
    print("PASS" if ok else "FAIL")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
