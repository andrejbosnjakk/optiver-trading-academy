"""Run DualArb over the full data for a grid of latency x min_edge and tabulate the results.

Run:  python -m optisim.analysis.dual_arb_sweep [--tick-ms 10] [--jobs 4]
Each run goes to runs/dual_arb_lat<L>_edge<E>/; the table to runs/dual_arb_sweep.csv.
"""
import argparse
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import pandas as pd

from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import load_events, to_ns
from optisim.strategies.dual_arb import DualArb

LATENCIES = [1, 5, 20, 50]
MIN_EDGES = [0.02, 0.05]
REGIME_SPLIT = to_ns("2026-11-26 14:00")  # activity rises sharply from here


def evaluate(strategy, run_dir, summary):
    fills = pd.read_parquet(run_dir / "fills.parquet")
    filled = fills[fills.liquidity != "penalty"].groupby("order_id").volume.sum()
    legs = []
    for t, orig, direction, size, ids in strategy.arbs:
        v = [int(filled.get(oid, 0)) if oid is not None else 0 for _, _, oid in ids]
        legs.append((t, orig, size, v[0], v[1]))
    a = pd.DataFrame(legs, columns=["t", "pair", "size", "first", "second"])
    one_leg = ((a["first"] > 0) != (a["second"] > 0))
    both_full = (a["first"] == a["size"]) & (a["second"] == a["size"])

    ticks = pd.read_parquet(run_dir / "ticks.parquet", columns=["timestamp_ns", "instrument_id", "position"])
    pos = ticks.pivot(index="timestamp_ns", columns="instrument_id", values="position")
    pnl = pd.read_parquet(run_dir / "pnl.parquet")
    pnl_split = pnl.pnl_mid[pnl.timestamp_ns <= REGIME_SPLIT].iloc[-1]
    return dict(
        pnl_mid=summary["pnl_mid"], pnl_last_traded=summary["pnl_last_traded"],
        pnl_before_26th_14h=pnl_split, pnl_after_26th_14h=summary["pnl_mid"] - pnl_split,
        arbs=len(a), arbs_both_full=int(both_full.sum()),
        one_leg_missed=int(one_leg.sum()), pct_one_leg_missed=100 * one_leg.mean() if len(a) else np.nan,
        both_missed=int(((a["first"] == 0) & (a["second"] == 0)).sum()),
        partial_mismatch=int(((a["first"] > 0) & (a["second"] > 0) & (a["first"] != a["second"])).sum()),
        lots_traded=int(fills[fills.liquidity == "aggressive"].volume.sum()),
        **{f"avg_abs_pos_{c}": pos[c].abs().mean() for c in pos.columns},
        avg_abs_delta_ASML=(pos["ASML"] + pos["ASML_DUAL"]).abs().mean(),
        avg_abs_delta_SAP=(pos["SAP"] + pos["SAP_DUAL"]).abs().mean(),
        delta_penalties=summary["violations"]["delta_penalty"],
        other_violations=sum(v for k, v in summary["violations"].items() if k != "delta_penalty"),
        run_seconds=summary["run_seconds"],
    )


def run_one(cfg):
    lat, edge, tick_ms = cfg
    name = f"dual_arb_lat{lat}_edge{edge:.2f}"
    strat = DualArb(min_edge=edge)
    _, s = run_backtest(strat, name, tick_ms=tick_ms, latency_ms=lat, events=load_events(), verbose=False)
    r = dict(latency_ms=lat, min_edge=edge, **evaluate(strat, Path(RUNS_DIR) / name, s))
    print(f"{name}: pnl_mid {r['pnl_mid']:.0f}, arbs {r['arbs']}, one-leg misses {r['one_leg_missed']} "
          f"({r['pct_one_leg_missed']:.1f}%), {r['run_seconds']:.0f}s", flush=True)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tick-ms", type=float, default=10)
    ap.add_argument("--jobs", type=int, default=4, help="runs in parallel (each loads the data, ~1.5 GB)")
    args = ap.parse_args()
    t0 = time.perf_counter()
    cfgs = [(lat, edge, args.tick_ms) for lat in LATENCIES for edge in MIN_EDGES]
    with Pool(args.jobs) as pool:
        rows = pool.map(run_one, cfgs)
    df = pd.DataFrame(rows)
    df.to_csv(Path(RUNS_DIR) / "dual_arb_sweep.csv", index=False)
    with pd.option_context("display.width", 250, "display.max_columns", 40, "display.float_format", "{:.2f}".format):
        print(df.set_index(["latency_ms", "min_edge"]).T)
    print(f"total {time.perf_counter() - t0:.0f}s; saved {Path(RUNS_DIR) / 'dual_arb_sweep.csv'}")


if __name__ == "__main__":
    main()
