"""comp/: old engine vs old engine + fut_mm + band. Usage: cmp_comp.py START END lats jobs cfg,cfg,..."""
import sys, json
from multiprocessing import Pool
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
import pandas as pd
from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import load_events, to_ns
from optisim.analysis.fv_sweep import pnl_by_type

LIVE = ("dual_arb", "stock_futures", "etf_futures", "pcp")

def make(cfg):
    if cfg == "old":
        import fv_engine_old as m
        return m.FVEngine({k: m.DEFAULT_MODULES[k] for k in LIVE}, position_limit=100)
    import optisim.strategies.fv_engine as m
    mods = {k: dict(m.DEFAULT_MODULES[k]) for k in LIVE}
    mods["stock_futures"] = {"min_edge": 0.10, "exit_edge": None, "calendar": False}
    band = None
    if cfg != "base":                       # mm_e010_b2050
        _, e, b = cfg.split("_")
        mods["fut_mm"] = {"min_edge": int(e[1:]) / 100}
        band = (int(b[1:3]), int(b[3:5]))
    return m.FVEngine(mods, position_limit=100, delta_limit=1000, band=band)

def run(args):
    start, end, cfg, lat = args
    eng = make(cfg)
    name = f"comp_{cfg}_lat{lat}_{start[11:13]}{start[14:16]}-{end[11:13]}{end[14:16]}"
    ev = load_events("comp", None, end_ns=to_ns(end))
    _, s = run_backtest(eng, name, start, end, tick_ms=10, latency_ms=lat, events=ev, verbose=False, log_ms=1000)
    mins = (s["end_ns"] - s["start_ns"]) / 60e9
    bt = pnl_by_type(Path(RUNS_DIR) / name, eng.defs)
    st = {k: dict(v) for k, v in eng.stats.items()}
    r = dict(cfg=cfg, lat=lat, pnl=round(s["pnl_mid"]), pen=s["violations"]["delta_penalty"],
             viol=sum(v for k, v in s["violations"].items() if k != "delta_penalty"),
             act_s=round(s["order_actions"] / (mins * 60), 1), **{f"pnl_{k}": round(v) for k, v in bt.items()})
    for mod in ("dual_arb", "stock_futures", "etf_futures", "pcp", "fut_mm"):
        x = st.get(mod, {})
        if x.get("fills"):
            r[f"{mod}_fills_min"] = round(x["fills"] / mins, 1)
            if "edge_lots" in x:
                r[f"{mod}_edge_lot"] = round(x["edge_lots"] / x["lots"], 3)
                r[f"{mod}_edge_total"] = round(x["edge_lots"])
    fm = next((mm for mm in eng.modules if mm.name == "fut_mm"), None)
    if fm:
        r["fut_mm_pct_best"] = round(100 * sum(fm.best_ticks.values()) / (fm.ticks * 2 * len(fm.insts)), 1)
        r["fut_mm_pct_best_by"] = {f"{k[0]}:{k[1]}": round(100 * v / fm.ticks) for k, v in sorted(fm.best_ticks.items())}
    r["band_lots"] = round(st.get("band", {}).get("lots", 0))
    r["secs"] = round(s["run_seconds"])
    print(json.dumps(r), flush=True)
    return r

if __name__ == "__main__":
    start, end = sys.argv[1], sys.argv[2]
    lats = [int(x) for x in sys.argv[3].split(",")]; jobs = int(sys.argv[4]); cfgs = sys.argv[5].split(",")
    with Pool(jobs) as p:
        df = pd.DataFrame(p.map(run, [(start, end, c, l) for c in cfgs for l in lats], chunksize=1))
    df.to_csv(Path(RUNS_DIR) / f"comp_{sys.argv[6] if len(sys.argv) > 6 else 'cmp'}.csv", index=False)
    with pd.option_context("display.width", 400, "display.max_columns", 60):
        print(df.drop(columns=[c for c in df.columns if c.endswith("_by")]).to_string(index=False))
