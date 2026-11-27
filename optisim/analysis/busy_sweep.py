"""Evaluate DualArb (hedged) and DualMM on the busy hours only (26th 14:00 - 18:46 UTC).

Run:  python -m optisim.analysis.busy_sweep [--only arb|mm] [--jobs 5] [--tick-ms 10]
Each run goes to runs/busy_<strategy>_<params>/; tables to runs/busy_sweep_{arb,mm}.csv.

Metrics
  dual fills       our fills in X_DUAL (arb legs or MM quotes); hedges are the fills in X
  edge_vs_fair     per lot, side * (fair at fill - fill price), fair = mid of X at the fill tick
  markout_1s/5s    per lot, side * (fair 1s / 5s later - fill price)     (side +1 buy, -1 sell)
  dual_mo_1s/5s    the same against the dual's own mid
"""
import argparse
import itertools
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import pandas as pd

from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import load_events, to_ns
from optisim.strategies.dual_arb import DualArb
from optisim.strategies.dual_mm import DualMM

START, END = "2026-11-26 14:00", "2026-11-26 18:46"
LATENCIES = [5, 20]
ARB_GRID = [dict(hedge_slack=s) for s in (0.01, 0.02, 0.05)]
MM_GRID = [dict(min_edge=e, skew=k, quote_size=q)
           for e, k, q in itertools.product((0.02, 0.04, 0.08), (0, 0.001, 0.003), (5, 20))]
DUAL_OF = {"ASML_DUAL": "ASML", "SAP_DUAL": "SAP"}


def evaluate(run_dir, summary):
    fills = pd.read_parquet(run_dir / "fills.parquet")
    ticks = pd.read_parquet(run_dir / "ticks.parquet",
                            columns=["timestamp_ns", "instrument_id", "position", "best_bid", "best_ask"])
    ticks["mid"] = (ticks.best_bid + ticks.best_ask) / 2
    mid = ticks.pivot(index="timestamp_ns", columns="instrument_id", values="mid").ffill()
    pos = ticks.pivot(index="timestamp_ns", columns="instrument_id", values="position")
    hours = (summary["end_ns"] - summary["start_ns"]) / 3.6e12

    d = fills[fills.instrument_id.isin(list(DUAL_OF)) & (fills.liquidity != "penalty")].copy()
    out = {}
    if len(d):
        d["sgn"] = np.where(d.side == "bid", 1, -1)
        grid = mid.index.to_numpy()

        def at(ts, col):   # mid at the last tick <= ts
            idx = np.searchsorted(grid, ts, side="right") - 1
            return mid[col].to_numpy()[np.clip(idx, 0, len(grid) - 1)]

        for col_name, ref in (("fair", lambda r: DUAL_OF[r]), ("dual", lambda r: r)):
            vals = {h: np.empty(len(d)) for h in (0, 1, 5)}
            for inst, g in d.groupby("instrument_id"):
                m = d.instrument_id == inst
                for h in vals:
                    vals[h][m.to_numpy()] = at(g.timestamp_ns.to_numpy() + h * 10**9, ref(inst))
            w = d.volume.to_numpy()
            for h, v in vals.items():
                x = d.sgn.to_numpy() * (v - d.price.to_numpy())
                ok = ~np.isnan(x)
                key = {("fair", 0): "edge_vs_fair", ("fair", 1): "markout_1s", ("fair", 5): "markout_5s",
                       ("dual", 0): "edge_vs_dual_mid", ("dual", 1): "dual_mo_1s", ("dual", 5): "dual_mo_5s"}[(col_name, h)]
                out[key] = float((x[ok] * w[ok]).sum() / w[ok].sum()) if ok.any() else np.nan
    h = fills[fills.instrument_id.isin(list(DUAL_OF.values())) & (fills.liquidity == "aggressive")]
    pen = fills[fills.liquidity == "penalty"]
    return dict(
        pnl_mid=summary["pnl_mid"], pnl_last_traded=summary["pnl_last_traded"],
        dual_fills=len(d), dual_fills_per_h=len(d) / hours, dual_lots_per_h=d.volume.sum() / hours if len(d) else 0,
        **{k: out.get(k, np.nan) for k in ("edge_vs_fair", "markout_1s", "markout_5s",
                                           "edge_vs_dual_mid", "dual_mo_1s", "dual_mo_5s")},
        hedge_fills=len(h), hedge_lots=int(h.volume.sum()),
        avg_abs_pos_dual=float(np.mean([pos[c].abs().mean() for c in DUAL_OF])),
        avg_abs_imbalance=float(np.mean([(pos[c] + pos[o]).abs().mean() for c, o in DUAL_OF.items()])),
        delta_penalties=summary["violations"]["delta_penalty"], penalty_lots=int(pen.volume.sum()),
        other_violations=sum(v for k, v in summary["violations"].items() if k != "delta_penalty"),
        actions_per_s=summary["order_actions"] / (hours * 3600),
        final_positions=summary["positions"], run_seconds=summary["run_seconds"],
    )


def run_one(cfg):
    kind, params, lat, tick_ms = cfg
    cls = DualArb if kind == "arb" else DualMM
    name = f"busy_{kind}_lat{lat}_" + "_".join(f"{k}{v}" for k, v in params.items())
    _, s = run_backtest(cls(**params), name, START, END, tick_ms=tick_ms, latency_ms=lat,
                        events=load_events(end_ns=to_ns(END)), verbose=False)
    r = dict(strategy=kind, latency_ms=lat, **params, **evaluate(Path(RUNS_DIR) / name, s))
    print(f"{name}: pnl {r['pnl_mid']:.0f}, dual fills/h {r['dual_fills_per_h']:.0f}, "
          f"penalties {r['delta_penalties']}, {r['run_seconds']:.0f}s", flush=True)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["arb", "mm"])
    ap.add_argument("--jobs", type=int, default=5)
    ap.add_argument("--tick-ms", type=float, default=10)
    a = ap.parse_args()
    t0 = time.perf_counter()
    for kind, grid in (("arb", ARB_GRID), ("mm", MM_GRID)):
        if a.only and a.only != kind:
            continue
        cfgs = [(kind, p, lat, a.tick_ms) for lat in LATENCIES for p in grid]
        with Pool(a.jobs) as pool:
            df = pd.DataFrame(pool.map(run_one, cfgs))
        df.to_csv(Path(RUNS_DIR) / f"busy_sweep_{kind}.csv", index=False)
        with pd.option_context("display.width", 300, "display.max_columns", 60, "display.max_rows", 100,
                               "display.float_format", "{:.3f}".format):
            print(df.drop(columns=["final_positions"]).to_string(index=False))
    print(f"total {time.perf_counter() - t0:.0f}s")


if __name__ == "__main__":
    main()
