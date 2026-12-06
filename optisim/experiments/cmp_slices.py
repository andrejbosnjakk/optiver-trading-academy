"""Full engine in 10-minute rounds (cold start each slice) on comp2 + comp3: configs x latencies.

Configs: live = the deploy_live5 command (dual_arb, stock_futures, fut_mm, idx_mm, bands 40/70, short-round bandit);
         taker = live + bot625_taker (defaults: X bandit over 0.03/0.05/0.08 starting at 0.05, 7 stocks, size = the
         resting volume up to the room to the far limit, 60 s log-only start); taker95 = the same, size <= 95.
The sim gives what the live client gives: aggregated books + trade ticks (no per-order feed; since 6 Dec, logs8),
so every fair is the book-inferred one (BookBots). Results before that (order-level fair) are in runs/slices.
Per slice: pnl (marked at mid), order actions per second, delta penalties and other violations, per-module
stats; for the taker: IOCs, share filled 0 (someone was faster), edge and 2 s markout vs the bots' fair.

    python -m optisim.experiments.cmp_slices run live,taker 5,25 [jobs]   -> runs/slices/<data>_<cfg>_<lat>_<start>.json
    python -m optisim.experiments.cmp_slices report live,taker 5,25
"""
import json
import os
import sys
from multiprocessing import Pool

import numpy as np
import pandas as pd

OUT = "runs/slices8"
DAYS = {"comp2": ("2026-12-03 03:51", "2026-12-03 15:47"), "comp3": ("2026-12-05 08:42", "2026-12-05 20:38")}
SLICE_MIN = 10
COMMON = dict(position_limit=95, band=(40, 70), idx_band=(40, 70), idx_offset_hl=30, idx_room="band",
              max_actions_per_s=20, bandit=True, epoch_s=10, bandit_hl=6)


def make(cfg):
    import optisim.strategies.fv_engine as m
    mods = {k: dict(m.DEFAULT_MODULES[k]) for k in ("dual_arb", "stock_futures", "fut_mm", "idx_mm")}
    if cfg in ("taker", "taker95"):
        mods["bot625_taker"] = dict(keep_log=True, size=95 if cfg == "taker95" else 0)
    elif cfg != "live":
        raise ValueError(cfg)
    return m.FVEngine(mods, **COMMON)


def slices():
    out = []
    for data, (a, b) in DAYS.items():
        t = pd.Timestamp(a, tz="UTC")
        while t + pd.Timedelta(minutes=SLICE_MIN) <= pd.Timestamp(b, tz="UTC"):
            out.append((data, t.strftime("%Y-%m-%d %H:%M"), (t + pd.Timedelta(minutes=SLICE_MIN)).strftime("%Y-%m-%d %H:%M")))
            t += pd.Timedelta(minutes=SLICE_MIN)
    return out


def path(data, cfg, lat, start):
    return f"{OUT}/{data}_{cfg}_{lat}_{start.replace(' ', 'T').replace(':', '')}.json"


def run_slice(args):
    """All (cfg, lat) runs of one slice: the data is loaded and the sim warmed up to the slice start once, then
    each run gets a deep copy of the warm sim (the event arrays are shared, not copied)."""
    import copy
    from optisim.data import load_events, to_ns
    from optisim.sim_exchange import SimExchange
    data, start, end, cfgs, lats = args
    todo = [(c, l) for c in cfgs for l in lats if not os.path.exists(path(data, c, l, start))]
    if not todo:
        return 0
    ev = load_events(data, None, end_ns=to_ns(end))
    base = SimExchange(ev, latency_ms=5.0)
    base._advance_to(to_ns(start) - 1)
    for c, l in todo:
        ex = copy.deepcopy(base, {id(base._ev): base._ev, id(base._c): base._c, id(base.defs): base.defs})
        ex.latency_ns = int(round(l * 1e6))
        run_one((data, start, end, c, l), ev, ex)
    return len(todo)


def run_one(args, ev=None, ex=None):
    data, start, end, cfg, lat = args
    p = path(data, cfg, lat, start)
    if os.path.exists(p):
        return p
    from optisim.backtest import run_backtest
    from optisim.data import load_events, to_ns
    if ev is None:
        ev = load_events(data, None, end_ns=to_ns(end))
    eng = make(cfg)
    name = f"slices8_tmp/{data}_{cfg}_{lat}_{start.replace(' ', 'T').replace(':', '')}"   # one dir per run (parallel workers)
    _, s = run_backtest(eng, name, start, end, tick_ms=10, latency_ms=lat, events=ev, verbose=False, log_ms=60000,
                        exchange=ex)
    r = dict(data=data, cfg=cfg, lat=lat, start=start, pnl=s["pnl_mid"], actions=s["order_actions"],
             violations=s["violations"], stats={k: dict(v) for k, v in eng.stats.items()})
    tk = [m for m in eng.modules if m.name == "bot625_taker"]
    if tk:
        L = pd.DataFrame(tk[0].log, columns=["t", "stock", "side", "X", "limit", "size", "filled", "avg", "fair", "edge",
                                             "age", "markout", "zero"])
        r["taker"] = dict(iocs=len(L), zero=int(L.zero.sum()) if len(L) else 0, lots=int(L.filled.sum()) if len(L) else 0,
                          edge=float(L.edge.sum()) if len(L) else 0.0, markout=float(L.markout.sum()) if len(L) else 0.0,
                          age_med=float(L.age.median()) if len(L) else None,
                          per_stock={s: dict(edge=float(g.edge.sum()), markout=float(g.markout.sum()),
                                             lots=int(g.filled.sum())) for s, g in L.groupby("stock")},
                          x=dict(L.groupby("X").filled.sum().astype(int)) if len(L) else {})
        r["taker"]["x"] = {str(k): int(v) for k, v in r["taker"]["x"].items()}
        r["det"] = dict(pd.Series([row[-1].split(" ")[0] for row in tk[0].det_log]).value_counts().astype(int))
        r["det"] = {k: int(v) for k, v in r["det"].items()}
    os.makedirs(OUT, exist_ok=True)
    json.dump(r, open(p, "w"))
    return p


def main_run(cfgs, lats, jobs):
    tasks = [(d, a, b, cfgs, lats) for d, a, b in slices()][::-1]     # the latest (longest warm-up) first
    with Pool(jobs, maxtasksperchild=4) as pool:
        for k, n in enumerate(pool.imap_unordered(run_slice, tasks), 1):
            print(f"slice {k}/{len(tasks)} ({n} runs)", flush=True)


def main_report(cfgs, lats):
    rows = []
    for d, a, _ in slices():
        for c in cfgs:
            for l in lats:
                p = path(d, c, l, a)
                if os.path.exists(p):
                    r = json.load(open(p))
                    t = r.get("taker", {})
                    rows.append(dict(data=d, cfg=c, lat=l, start=a, pnl=r["pnl"], req_s=r["actions"] / (SLICE_MIN * 60),
                                     pen=r["violations"]["delta_penalty"],
                                     other_viol=sum(v for k, v in r["violations"].items() if k != "delta_penalty"),
                                     taker_iocs_s=t.get("iocs", 0) / (SLICE_MIN * 60),
                                     zero=t.get("zero", 0) / max(t.get("iocs", 0), 1),
                                     t_edge=t.get("edge", 0.0), t_mo=t.get("markout", 0.0),
                                     t_lots=t.get("lots", 0), t_iocs=t.get("iocs", 0), t_zero=t.get("zero", 0),
                                     **{f"det_{k}": v for k, v in r.get("det", {}).items()},
                                     dropped=sum(v.get("ticks", 0) for k, v in r["stats"].items() if k.startswith("dropped"))))
    x = pd.DataFrame(rows)
    x.to_csv(f"{OUT}/report.csv", index=False)
    pd.set_option("display.width", 250)
    g = x.groupby(["data", "cfg", "lat"])
    print(g.agg(n=("pnl", "size"), mean=("pnl", "mean"), worst=("pnl", "min"), p10=("pnl", lambda v: v.quantile(.1)),
                best=("pnl", "max"), req_s=("req_s", "mean"), penalties=("pen", "sum"), other_viol=("other_viol", "sum"),
                taker_iocs_s=("taker_iocs_s", "mean"), zero=("zero", "mean"), t_edge=("t_edge", "mean"),
                t_markout=("t_mo", "mean"), dual_drop_ticks=("dropped", "sum")).round(3).to_string())
    per_h = 60 / SLICE_MIN
    s = g.agg(n=("pnl", "size"), pnl=("pnl", "sum"), lots=("t_lots", "sum"), edge=("t_edge", "sum"),
              iocs=("t_iocs", "sum"), zero_n=("t_zero", "sum"), pen=("pen", "sum"), worst=("pnl", "min"))
    print("\nper hour (mean of the 10-minute slices x 6):")
    print(pd.DataFrame({"pnl_per_h": s.pnl / s.n * per_h, "taker_lots_per_h": s.lots / s.n * per_h,
                        "edge_per_lot": s.edge / s.lots.where(s.lots > 0),
                        "got_zero": s.zero_n / s.iocs.where(s.iocs > 0),
                        "delta_penalties": s.pen, "worst_slice": s.worst}).round(4).to_string())
    det = [c for c in x.columns if c.startswith("det_")]
    if det:
        print("\ntaker detections by outcome, mean per slice:")
        print(x.groupby(["data", "cfg", "lat"])[det].mean().round(1).to_string())
    w = x.pivot_table(index=["data", "lat", "start"], columns="cfg", values="pnl")
    for a, b in (("taker", "live"), ("taker95", "live"), ("taker", "taker95")):
        if {a, b} <= set(w.columns):
            dlt = (w[a] - w[b]).groupby(level=[0, 1])
            print(f"\n{a} - {b} per slice:",
                  dlt.agg(["mean", "min", "max", lambda v: (v > 0).mean()]).round(1).to_string())


if __name__ == "__main__":
    cmd, cfgs, lats = sys.argv[1], sys.argv[2].split(","), [float(v) for v in sys.argv[3].split(",")]
    if cmd == "run":
        main_run(cfgs, lats, int(sys.argv[4]) if len(sys.argv) > 4 else 14)
    else:
        main_report(cfgs, lats)
