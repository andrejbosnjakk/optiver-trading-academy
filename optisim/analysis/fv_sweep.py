"""Tune the FV engine modules on 26 Nov 14:00-18:47, then test on 26 Nov 18:47 - 27 Nov 08:30
without retuning. Data: combined/ (dump + fut, complete books from exchange start).

Run:  python -m optisim.analysis.fv_sweep tune     # grid per module, alone, at 1 and 5 ms
      python -m optisim.analysis.fv_sweep test     # best tuning params: each module alone + all combined,
                                                   # on the tuning and the test window
      python -m optisim.analysis.fv_sweep smoke    # 20 minutes per module, default params
Results: runs/fv_tune.csv, runs/fv_test.csv; one run dir per run under runs/fv_*.
"""
import argparse
import itertools
import json
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import pandas as pd

from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import DATASETS, instruments_in, load_events, to_ns
from optisim.instruments import definitions, weights_source
from optisim.strategies.fv_engine import MODULES, FVEngine

DATA = "combined"
TUNE = ("2026-11-26 14:00", "2026-11-26 18:47")
TEST = ("2026-11-26 18:47", "2026-11-27 08:30")
LATENCIES = [1, 5]
MAX_POS = 30
TICK_MS, LOG_MS = 10, 1000
GRIDS = {
    "dual_arb": [dict(min_edge=e) for e in (0.02, 0.05, 0.10)],
    "dual_mm": [dict(min_edge=e, skew=k, size=10) for e, k in itertools.product((0.04, 0.08), (0.001, 0.003))],
    "stock_futures": [dict(min_edge=e) for e in (0.05, 0.10, 0.20)],
    "etf_futures": [dict(min_edge=e) for e in (0.02, 0.05, 0.10)],
    "index_basket": [dict(min_edge=e) for e in (0.10, 0.20, 0.40)],
    "pcp": [dict(min_edge=e) for e in (0.10, 0.20, 0.40)],
    "small_mm": [dict(min_edge=e, skew=0.002, size=2) for e in (0.02, 0.05, 0.10)],
}
DUMP_ONLY = {"pcp", "small_mm"}   # their instruments have no data after 26 Nov 18:46


def needed_instruments(modules):
    names = instruments_in(DATASETS[DATA])
    defs = definitions(names)
    eng = FVEngine({k: v for k, v in modules.items()})
    for m in eng.modules:
        m.setup(defs)
    return sorted({n for m in eng.modules for n in m.inputs})


def run_one(cfg):
    label, modules, window, lat = cfg
    name = f"fv_{label}_{'tune' if window == TUNE else 'test' if window == TEST else 'smoke'}_lat{lat}"
    insts = needed_instruments(modules)
    eng = FVEngine(modules, position_limit=MAX_POS)
    ev = load_events(DATA, insts, end_ns=to_ns(window[1]))
    _, s = run_backtest(eng, name, window[0], window[1], tick_ms=TICK_MS, latency_ms=lat, events=ev,
                        verbose=False, log_ms=LOG_MS)
    fills = pd.read_parquet(Path(RUNS_DIR) / name / "fills.parquet")
    hours = (s["end_ns"] - s["start_ns"]) / 3.6e12
    by_type = pnl_by_type(Path(RUNS_DIR) / name, eng.defs)
    r = dict(label=label, window="tune" if window == TUNE else "test" if window == TEST else "smoke",
             latency_ms=lat, params=json.dumps(modules), pnl_mid=s["pnl_mid"], pnl_last_traded=s["pnl_last_traded"],
             fills=int((fills.liquidity != "penalty").sum()), lots=int(fills[fills.liquidity != "penalty"].volume.sum()),
             delta_penalties=s["violations"]["delta_penalty"],
             other_violations=sum(v for k, v in s["violations"].items() if k != "delta_penalty"),
             actions_per_s=s["order_actions"] / (hours * 3600),
             owed_left=round(sum(abs(v) for v in eng.owed.values()), 2),
             max_abs_pos=max(abs(v) for v in s["positions"].values()) if s["positions"] else 0,
             **{f"pnl_{k}": v for k, v in by_type.items()},
             run_seconds=s["run_seconds"])
    print(f"{name}: pnl {r['pnl_mid']:.0f} fills {r['fills']} penalties {r['delta_penalties']} "
          f"viol {r['other_violations']} {r['run_seconds']:.0f}s", flush=True)
    return r


def pnl_by_type(run_dir, defs):
    """Final pnl split by instrument type: cash + position at the last logged mid, per instrument."""
    ticks = pd.read_parquet(run_dir / "ticks.parquet")
    last = ticks.sort_values("timestamp_ns").groupby("instrument_id").last()
    mid = (last.best_bid + last.best_ask) / 2
    pnl = last.cash + last.position * mid.fillna(0)
    t = {n: getattr(defs[n].instrument_type, "name", str(defs[n].instrument_type)) for n in last.index}
    t = {n: ("DUAL" if n.endswith("_DUAL") else v) for n, v in t.items()}
    return pnl.groupby(pd.Series(t)).sum().round(2).to_dict()


def run_all(cfgs, jobs):
    with Pool(jobs) as pool:
        return pd.DataFrame(pool.map(run_one, cfgs, chunksize=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["smoke", "tune", "test"])
    ap.add_argument("--jobs", type=int, default=4)
    a = ap.parse_args()
    print(f"OB5X weights: {weights_source()}", flush=True)
    t0 = time.perf_counter()
    if a.what == "smoke":
        w = ("2026-11-26 16:00", "2026-11-26 16:20")
        df = run_all([(m, {m: {}}, w, 5) for m in MODULES], a.jobs)
        out = "fv_smoke.csv"
    elif a.what == "tune":
        cfgs = [(f"{m}_{i}", {m: p}, TUNE, lat) for m, grid in GRIDS.items() for i, p in enumerate(grid)
                for lat in LATENCIES]
        df = run_all(cfgs, a.jobs)
        out = "fv_tune.csv"
    else:
        tune = pd.read_csv(Path(RUNS_DIR) / "fv_tune.csv")
        cfgs = []
        for lat in LATENCIES:
            best = {}
            for m in GRIDS:
                rows = tune[(tune.latency_ms == lat) & tune.label.str.startswith(m + "_")
                            & tune.label.str[len(m) + 1:].str.isdigit()]
                top = rows.sort_values("pnl_mid", ascending=False).iloc[0]
                best[m] = json.loads(top.params)[m]
            for m, p in best.items():
                cfgs.append((m, {m: p}, TUNE, lat))
                if m not in DUMP_ONLY:
                    cfgs.append((m, {m: p}, TEST, lat))
            cfgs.append(("all", best, TUNE, lat))
            cfgs.append(("all", best, TEST, lat))
        df = run_all(cfgs, a.jobs)
        out = "fv_test.csv"
    df.to_csv(Path(RUNS_DIR) / out, index=False)
    with pd.option_context("display.width", 300, "display.max_columns", 40, "display.max_rows", 200,
                           "display.float_format", "{:.2f}".format):
        print(df.drop(columns=["params"]).to_string(index=False))
    print(f"saved runs/{out}; total {time.perf_counter() - t0:.0f}s")


if __name__ == "__main__":
    sys.exit(main())
