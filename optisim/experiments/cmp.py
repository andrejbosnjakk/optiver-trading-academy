"""Old vs new fv_engine, default modules, max_pos as given, on windows x latencies."""
import sys, json, time
from multiprocessing import Pool
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import pandas as pd
from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import load_events, to_ns
from optisim.analysis.fv_sweep import pnl_by_type

WINDOWS = {"smoke": ("2026-11-26 16:00", "2026-11-26 16:20"),
           "tune": ("2026-11-26 14:00", "2026-11-26 18:47"),
           "test": ("2026-11-26 18:47", "2026-11-27 08:30"),
           "hour": ("2026-11-26 16:00", "2026-11-26 17:00")}

def run(cfg):
    ver, win, lat, maxpos = cfg
    if ver == "old":
        import fv_engine_old as m
    else:
        import optisim.strategies.fv_engine as m
    mods = {k: m.DEFAULT_MODULES[k] for k in ("dual_arb", "stock_futures", "etf_futures", "index_basket", "pcp")}
    if ver == "old":
        mods["stock_futures"] = {"min_edge": 0.10}
    if ver == "nocal":
        mods["stock_futures"] = {"min_edge": 0.10, "calendar": False}
    if ver == "nosplit":
        mods["stock_futures"] = {"min_edge": 0.10, "split": False}
    ekw = {} if ver == "old" else {"delta_limit": 1000}
    if ver == "util":
        mods["stock_futures"] = {"min_edge": 0.10, "calendar": False, "util_exit": True}
    if ver == "cap":
        mods["stock_futures"] = {"min_edge": 0.10, "exit_edge": None, "calendar": False}
        ekw = {"delta_limit": 95}
    if ver == "utilcap":
        mods["stock_futures"] = {"min_edge": 0.10, "calendar": False, "util_exit": True}
        ekw = {"delta_limit": 95}
    if ver == "safe":
        mods["stock_futures"] = {"min_edge": 0.10, "exit_edge": None, "calendar": False}
    if ver == "noexit":
        mods["stock_futures"] = {"min_edge": 0.10, "exit_edge": None}
    eng = m.FVEngine(mods, position_limit=maxpos, **ekw)
    defs = None
    name = f"cmp_{ver}_{win}_lat{lat}_mp{maxpos}"
    w = WINDOWS[win]
    ev = load_events("combined", None, end_ns=to_ns(w[1]))
    _, s = run_backtest(eng, name, w[0], w[1], tick_ms=10, latency_ms=lat, events=ev, verbose=False, log_ms=1000)
    fills = pd.read_parquet(Path(RUNS_DIR) / name / "fills.parquet")
    bt = pnl_by_type(Path(RUNS_DIR) / name, eng.defs)
    st = {k: dict(v) for k, v in eng.stats.items()}
    r = dict(ver=ver, win=win, lat=lat, maxpos=maxpos, pnl=round(s["pnl_mid"]), fills=len(fills),
             pen=s["violations"]["delta_penalty"], viol=sum(v for k, v in s["violations"].items() if k != "delta_penalty"),
             act_s=round(s["order_actions"] / ((s["end_ns"] - s["start_ns"]) / 1e9), 2),
             owed=round(sum(abs(v) for v in eng.owed.values()), 1),
             pos={k: v for k, v in s["positions"].items() if v}, secs=round(s["run_seconds"]),
             **{f"pnl_{k}": round(v) for k, v in bt.items()},
             sf_exits=st.get("stock_futures", {}).get("exits", 0), recon=st.get("reconcile", {}).get("lots", 0))
    print(r, flush=True)
    return r

if __name__ == "__main__":
    wins = sys.argv[1].split(","); lats = [int(x) for x in sys.argv[2].split(",")]
    mps = [int(x) for x in sys.argv[3].split(",")]; jobs = int(sys.argv[4])
    cfgs = [(v, w, l, mp) for w in wins for l in lats for mp in mps for v in sys.argv[5].split(",")]
    with Pool(jobs) as p:
        df = pd.DataFrame(p.map(run, cfgs, chunksize=1))
    df.to_csv(Path(RUNS_DIR) / f"cmp_{'_'.join(wins)}.csv", index=False)
    with pd.option_context("display.width", 300, "display.max_columns", 40):
        print(df.drop(columns=["pos"]).to_string(index=False))
