"""A strategy that does nothing over the full data set: pnl 0, no fills, no actions.

Run:  python -m optisim.tests.test_do_nothing
"""
import sys

import pandas as pd

from optisim.backtest import run_backtest
from optisim.strategies.do_nothing import DoNothing


def main():
    ex, s = run_backtest(DoNothing(), "test_do_nothing", tick_ms=1000, verbose=False)
    fills = pd.read_parquet("runs/test_do_nothing/fills.parquet")
    pnl = pd.read_parquet("runs/test_do_nothing/pnl.parquet")
    checks = {
        "final pnl_mid == 0": s["pnl_mid"] == 0,
        "final pnl_last_traded == 0": s["pnl_last_traded"] == 0,
        "pnl == 0 at every tick": bool((pnl.pnl_mid == 0).all() and (pnl.pnl_last_traded == 0).all()),
        "no fills": len(fills) == 0,
        "no order actions": s["order_actions"] == 0,
        "flat positions": all(v == 0 for v in s["positions"].values()),
        "no violations": all(v == 0 for v in s["violations"].values()),
    }
    for k, v in checks.items():
        print(f"{'OK  ' if v else 'FAIL'} {k}")
    print(f"{s['ticks']} ticks, {s['run_events']} events in {s['run_seconds']}s "
          f"({s['run_events_per_second']:,} events/s)")
    print("PASS" if all(checks.values()) else "FAIL")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
