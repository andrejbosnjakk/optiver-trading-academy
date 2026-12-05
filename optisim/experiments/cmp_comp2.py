"""comp2/: old engine -> + fut_mm -> competitor-relative -> + idx_mm -> + quote skew -> + bandit, and fixed floors.

Run:     cmp_comp2.py run <configs> <latencies> <jobs> [start end]     (one run dir per config, runs/c2_*;
         a config written cfg@lat runs at that latency only)
Report:  cmp_comp2.py report <configs> <latencies> [tag]               (busy 10-15 UTC / quiet tables)
Configs: old, futmm, futcomp, idx, skew, bandit, inv (+ makers' inventory skew), live (deploy_live5), fix0..fix4 (fixed floor
level k on top of 'skew').
"""
import json
import pickle
import sys
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
from optisim.backtest import RUNS_DIR, run_backtest
from optisim.data import load_events, to_ns

START, END = "2026-12-03 03:51", "2026-12-03 15:48"
BUSY = (10, 15)                         # UTC hours [10, 15)
LIVE = ("dual_arb", "stock_futures", "etf_futures", "pcp")
SKEW = 0.002
# idx_offset_hl=30 + idx_room=band: the stock-only index fair (spec, idx_offset_hl=none) runs one-sided against
# the index makers' persistent offset and band hedging then costs more than the edge (see README)
# OB5X weights: the real ones from instruments.json (get_instruments on the competition exchange)
COMMON = dict(position_limit=95, max_actions_per_s=23, band=(40, 70), idx_band=(40, 70),
              keep_fill_log=True, idx_offset_hl=30, idx_room="band")
TAKER = {"OB5X_ETF": 500}               # taker IOC size per instrument (50 elsewhere)


def parse_value(v):
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return {"true": True, "false": False, "none": None}.get(v.lower(), v)


def make(cfg):
    """cfg = base[+key=value...]: extra engine kwargs, e.g. skew+idx_offset_hl=30+idx_room=band"""
    cfg, *extra = cfg.split("+")
    extra = {k: parse_value(v) for k, v in (e.split("=", 1) for e in extra)}
    if cfg == "old":
        import fv_engine_old as m
        return m.FVEngine({k: m.DEFAULT_MODULES[k] for k in LIVE}, position_limit=95, max_actions_per_s=23)
    import optisim.strategies.fv_engine as m
    if cfg == "live":   # the deploy_live5 command (4 Dec review): engine defaults, 20/s, short-round bandit
        mods = {k: dict(m.DEFAULT_MODULES[k]) for k in ("dual_arb", "stock_futures", "fut_mm", "idx_mm")}
        kw = dict(COMMON, max_actions_per_s=20, bandit=True, epoch_s=10, bandit_hl=6)
        kw.update(extra)
        return m.FVEngine(mods, **kw)
    mods = {k: dict(m.DEFAULT_MODULES[k]) for k in LIVE}
    mods["stock_futures"] = {"min_edge": 0.10, "exit_edge": None, "calendar": False}
    kw = dict(COMMON)
    if cfg == "futmm":
        mods["fut_mm"] = {"min_edge": 0.15}
    else:
        mods["fut_mm"] = {"min_edge": 0.15, "dual_edge": 0.06, "track": True}
    if cfg not in ("futmm", "futcomp"):
        del mods["etf_futures"]
        mods["idx_mm"] = {"etf_edge": 0.05, "fut_edge": 0.15}
    if cfg not in ("futmm", "futcomp", "idx"):
        kw["skew"] = SKEW
    if cfg in ("bandit", "inv"):
        kw["bandit"] = True
    if cfg == "inv":                        # + index futures makers' inventory skew in the quoting fair
        kw["idx_inv_skew"] = (-0.067, -0.046)
    if cfg.startswith("fix"):
        kw["fixed_level"] = int(cfg[3:])
    kw.update(extra)
    return m.FVEngine(mods, **kw)


def name_of(cfg, lat):
    return f"c2_{cfg.replace('+', '_').replace('=', '')}_lat{lat}"


def run(args):
    cfg, lat, start, end = args
    eng = make(cfg)
    name = name_of(cfg, lat)
    ev = load_events("comp2", None, end_ns=to_ns(end))
    _, s = run_backtest(eng, name, start, end, tick_ms=10, latency_ms=lat, events=ev, verbose=False, log_ms=1000)
    out = Path(RUNS_DIR) / name
    art = dict(summary=s, stats={k: dict(v) for k, v in eng.stats.items()},
               fill_log=getattr(eng, "fill_log", None),
               epochs=eng.ctl.log if getattr(eng, "ctl", None) else [],
               best={m.name: (dict(m.best_ns), dict(m.elapsed_ns)) for m in eng.modules if hasattr(m, "best_ns")},
               groups={k: v[0] + v[1] for k, v in getattr(eng, "groups", {}).items()})
    (out / "artifacts.pkl").write_bytes(pickle.dumps(art))
    print(f"{name}: pnl {s['pnl_mid']:.0f} pen {s['violations']['delta_penalty']} viol {s['violations']} "
          f"{s['run_seconds']:.0f}s", flush=True)
    return name


# ------------------------------------------------------------------------------------------------
def window_of(ns):
    h = pd.to_datetime(ns, utc=True).hour
    return np.where((h >= BUSY[0]) & (h < BUSY[1]), "busy", "quiet")


def taker_lots():
    o = pd.read_parquet("comp2/orders.parquet", columns=["timestamp_ns", "instrument_id", "order_id", "volume",
                                                         "action", "order_type"])
    o = o[(o.action == "new") & (o.order_type == "ioc")]
    size = o.instrument_id.map(lambda i: TAKER.get(i, 50))
    t = o[o.volume == size.values]
    t = t.assign(window=window_of(t.timestamp_ns.values))
    return set(t.order_id), t.groupby(["instrument_id", "window"]).volume.sum()


def group_of(inst):
    if inst.startswith("OB5X"):
        return "OB5X"
    if inst.startswith("ASML"):
        return "ASML"
    return "other"


def analyse(name, taker_ids, taker_tot):
    d = Path(RUNS_DIR) / name
    a = pickle.loads((d / "artifacts.pkl").read_bytes())
    s = a["summary"]
    hours = {"busy": 5.0}
    hours["quiet"] = (s["end_ns"] - s["start_ns"]) / 3.6e12 - 5.0
    # mark-to-mid pnl per instrument from the per-second ticks log -> per window and group
    t = pd.read_parquet(d / "ticks.parquet", columns=["timestamp_ns", "instrument_id", "position", "cash",
                                                      "best_bid", "best_ask"])
    t["mid"] = (t.best_bid + t.best_ask) / 2
    t["mid"] = t.groupby("instrument_id").mid.ffill().fillna(0)
    t["v"] = t.cash + t.position * t.mid
    piv = t.pivot_table(index="timestamp_ns", columns="instrument_id", values="v").ffill().fillna(0)
    b0, b1 = to_ns(f"2026-12-03 {BUSY[0]:02d}:00"), to_ns(f"2026-12-03 {BUSY[1]:02d}:00")
    at = lambda ns: piv[piv.index <= ns].iloc[-1] if (piv.index <= ns).any() else piv.iloc[0] * 0
    first, last = piv.iloc[0] * 0, piv.iloc[-1]
    pnl_inst = {"busy": at(b1) - at(b0)}
    pnl_inst["quiet"] = (last - first) - pnl_inst["busy"]
    rows = []
    fl = pd.DataFrame(a["fill_log"] or [], columns=["ns", "inst", "module", "q", "price", "fair"])
    fl["window"] = window_of(fl.ns.values) if len(fl) else []
    fl["edge"] = (fl.fair - fl.price) * fl.q
    fills = pd.read_parquet(d / "fills.parquet")
    fills["window"] = window_of(fills.timestamp_ns.values)
    ep = pd.DataFrame(a["epochs"], columns=["time_ns", "time_utc", "instrument", "level", "floor", "fills", "lots",
                                           "edge", "hedge_cost", "markout", "reward_per_min", "pct_best",
                                           "position", "explore"])
    ep["window"] = window_of(ep.time_ns.values) if len(ep) else []
    for w in ("busy", "quiet"):
        r = dict(run=name, window=w, pnl=round(pnl_inst[w].sum()), pnl_per_h=round(pnl_inst[w].sum() / hours[w]))
        g = pnl_inst[w].groupby(group_of).sum()
        for k, v in g.items():
            r[f"pnl_{k}"] = round(v)
        f = fl[fl.window == w]
        for mod, x in f.groupby("module"):
            r[f"edge_{mod}"] = round(x.edge.sum())
            if mod in ("fut_mm", "idx_mm", "stock_futures", "dual_arb", "etf_futures"):
                r[f"edge_lot_{mod}"] = round(x.edge.sum() / x.q.abs().sum(), 3)
        h = f[f.module == "hedge"].copy()
        h["grp"] = h.inst.map(group_of)
        for grp, x in h.groupby("grp"):
            r[f"hedge_lots_{grp}"] = int(x.q.abs().sum())
            r[f"hedge_cost_{grp}"] = round(-x.edge.sum())
        r["penalties"] = int(((fills.liquidity == "penalty") & (fills.window == w)).sum())
        # taker share captured and % time best per quoted instrument
        pas = fills[(fills.liquidity == "passive") & (fills.window == w) & fills.cause_order_id.isin(taker_ids)]
        cap = pas.groupby("instrument_id").volume.sum()
        for mname, (best, el) in a["best"].items():
            hrs = [hh for hh in el if (BUSY[0] <= hh < BUSY[1]) == (w == "busy")]
            tot = sum(el[hh] for hh in hrs)
            insts = sorted({k[0] for k in best})
            for i in insts:
                bt = sum(v for (ii, _, hh), v in best.items() if ii == i and hh in hrs)
                r[f"best_{i}"] = round(100 * bt / (2 * tot), 1) if tot else None
                tt = taker_tot.get((i, w), 0)
                r[f"share_{i}"] = round(100 * cap.get(i, 0) / tt, 1) if tt else None
        e = ep[ep.window == w]
        for i, x in e.groupby("instrument"):
            r[f"reward_{i}"] = round(x.reward_per_min.sum() * 0.5)       # epoch reward in currency
            if x.level.notna().any():
                r[f"levels_{i}"] = x.floor.value_counts(normalize=True).sort_index().round(2).to_dict()
        rows.append(r)
    viol = {k: v for k, v in s["violations"].items() if k != "delta_penalty" and v}
    rows.append(dict(run=name, window="all", pnl=round(s["pnl_mid"]), violations=json.dumps(viol),
                     penalties=s["violations"]["delta_penalty"], act_s=round(s["order_actions"] / (
                        (s["end_ns"] - s["start_ns"]) / 1e9), 1), secs=round(s["run_seconds"])))
    return rows


def report(cfgs, lats, tag):
    ids, tot = taker_lots()
    rows = [r for c in cfgs for lat in lats for r in analyse(name_of(c, lat), ids, tot)]
    df = pd.DataFrame(rows)
    out = Path(RUNS_DIR) / f"c2_{tag}.csv"
    df.to_csv(out, index=False)
    with pd.option_context("display.width", 250, "display.max_columns", 200, "display.max_colwidth", 60):
        for w in ("all", "busy", "quiet"):
            x = df[df.window == w].dropna(axis=1, how="all")
            print(f"\n== {w} ==")
            print(x.drop(columns=[c for c in x.columns if c.startswith("levels_")]).to_string(index=False))
    print(f"saved {out}")
    return df


if __name__ == "__main__":
    what, cfgs, lats = sys.argv[1], sys.argv[2].split(","), [int(x) for x in sys.argv[3].split(",")]
    if what == "run":
        jobs = int(sys.argv[4])
        start, end = (sys.argv[5], sys.argv[6]) if len(sys.argv) > 6 else (START, END)
        # all configs at the first latency first; 'cfg@lat' runs that config at that latency only
        args = [(c, lat, start, end) for lat in lats for c in cfgs if "@" not in c]
        args += [(c.split("@")[0], int(c.split("@")[1]), start, end) for c in cfgs if "@" in c]
        with Pool(jobs) as p:
            p.map(run, args, chunksize=1)
    else:
        report(cfgs, lats, sys.argv[4] if len(sys.argv) > 4 else "cmp")
