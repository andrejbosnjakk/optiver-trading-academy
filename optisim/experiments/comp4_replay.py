"""live22 candidates vs live21a: cold-start 10-minute replays on comp4 (8 Dec 09:07-21:07 UTC), guard included.

    PYTHONHASHSEED=0 python comp4_replay.py run VARIANT[,VARIANT...] [latency_ms=5] [jobs=6]
    python comp4_replay.py report VARIANT[,VARIANT...] [latency_ms=5]

One worker per slice: the events up to the slice end are loaded and the sim is warmed to the slice start once,
then each variant gets a deep copy of the warm sim. The engine is the worktree's (flags off = live21a), with the
live21a launch arguments (loop.sh, 22 req/s) plus each variant's edits.
Per run (comp4_replay/<variant>_lat<ms>/<slice>/summary.json): pnl at mid at 10 min, taker IOCs / lots / edge,
detections per minute by outcome, fut_mm edge less the ASML/SAP hedge cost, requests, hedged-limit cuts.
"""
import copy
import csv
import json
import os
import shlex
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(os.environ.get("C4_ROOT", Path(__file__).resolve().parent))   # run from runs/latest_20261206
SRC = Path(os.environ.get("C4_SRC", ROOT / "live16-integration"))
DATA = ROOT.parent.parent / "comp4"
OUT = ROOT / "comp4_replay"
sys.path[:0] = [str(SRC), str(SRC / "optisim/live"), str(SRC / "optisim/strategies")]
NS = 1_000_000_000
TICK_NS = 10_000_000
SLICES = tuple(f"2026-12-08 {h:02d}:15" for h in range(9, 21))       # 12 slices, one per hour


def live21a_args():
    text = (SRC / "optisim/live/launch/loop.sh").read_text().replace("\r\n", "\n")
    cmd = text.split("python -u live_runner.py ", 1)[1].split(" &\n", 1)[0].replace("\\\n", " ")
    cmd = cmd.replace('"$RATE"', "22").replace("$(( MIN * 60 ))", "600").split(' --end-at "$END"')[0]
    return shlex.split(cmd)


def edit(args, items):
    """'key=value' sets --param key=value; '--flag value' sets a runner flag."""
    out = list(args)
    for item in items:
        if item.startswith("--"):
            flag, value = item.split(" ", 1)
            out[out.index(flag) + 1] = value
            continue
        key = item.split("=")[0]
        idx = [j for j in range(len(out) - 1) if out[j] == "--param" and out[j + 1].split("=")[0] == key]
        if idx:
            out[idx[0] + 1] = item
        else:
            out += ["--param", item]
    return out


A = ("taker_strict=true",)
B = A + ("fut_requote_ticks=1",)
C = B + ("drop_duals=ASML_DUAL:0,SAP_DUAL:0",)
P = ("taker_pair_cap=95", "taker_pair_rank=true")
O = ("taker_order_feed=true",)
VARIANTS = {
    "base": (),
    "A": A, "B": B, "C": C,
    "P": P, "BP": B + P, "CP": C + P,
    "O": O, "AO": A + O, "BO": B + O, "BPO": B + P + O, "APO": A + P + O, "CPO": C + P + O,
}


def peak(times, span):
    from collections import deque
    seen, high = deque(), 0
    for t in times:
        while seen and seen[0] <= t - span:
            seen.popleft()
        seen.append(t)
        high = max(high, len(seen))
    return high


def run_one(variant, start_text, base_ex, latency):
    import live_runner
    from optisim.data import to_ns
    case = OUT / f"{variant}_lat{latency}" / start_text[-5:].replace(":", "")
    case.mkdir(parents=True, exist_ok=True)
    for f in case.glob("*.csv"):
        f.unlink()
    start = to_ns(start_text)
    end = start + 600 * NS
    args = edit(live21a_args(), VARIANTS[variant] + (f"log_dir={case}", f"--log-dir {case}"))
    ex = copy.deepcopy(base_ex, {id(base_ex._ev): base_ex._ev, id(base_ex._c): base_ex._c,
                                 id(base_ex.defs): base_ex.defs})
    live_runner._exchange_cls = lambda: SimpleNamespace
    guard, _ = live_runner.build(args)
    engine = guard.strategy
    ex.hedged_listener = lambda ts, stock: guard._hedged_reports.append((ts, frozenset({stock})))
    marks = {}
    advance = ex._advance_to

    def horizon(target):
        if "end" not in marks and target >= end:
            advance(end)
            marks["end"] = ex.sim_pnl()[0]
            marks["stats"] = {k: dict(v) for k, v in engine.stats.items()}
        advance(target)

    ex._advance_to = horizon
    now = start
    while now <= end + 12 * NS and not guard.stopped:
        ex._advance_to(now)
        ex._now = now
        guard.on_tick(ex)
        now = start + ((ex._now - start) // TICK_NS + 1) * TICK_NS
    if "end" not in marks:
        horizon(end)

    def rows(name):
        path = case / f"{name}.csv"
        if not path.exists():
            return []
        with path.open(newline="", encoding="utf-8") as f:
            return [r for r in csv.DictReader(f) if int(r["time_ns"]) < end]

    taker = rows("taker")
    sent_src = Counter(r["src"] for r in rows("detections") if r["outcome"].startswith("sent"))
    outcomes = Counter("sent" if r["outcome"].startswith("sent") else "refused" if r["outcome"].startswith("refused")
                       else r["outcome"] for r in rows("detections"))
    actions = [a for a in ex.actions_log if a[0] < end and a[2] != "deleted_by_disconnect"]
    stats = marks["stats"]
    fut = stats.get("fut_mm", {})
    hedge_cost = sum(stats.get(k, {}).get("cost", 0.0) for k in ("hedge_ASML", "hedge_SAP"))
    quoted = ("ASML_202703_F", "ASML_202706_F", "ASML_202709_F", "ASML_DUAL", "SAP_DUAL", "OB5X_ETF")
    result = dict(
        variant=variant, slice=start_text, latency_ms=latency, pnl=round(marks["end"], 1),
        sent_by_src=dict(sent_src), taker_iocs=len(taker), taker_lots=sum(int(r["filled"]) for r in taker),
        taker_edge=round(sum(float(r["edge"]) for r in taker), 1),
        taker_markout=round(sum(float(r["markout"]) for r in taker), 1),
        det_per_min={k: round(v / 10, 1) for k, v in sorted(outcomes.items())},
        fut_mm_edge=round(fut.get("edge_lots", 0.0), 1), fut_mm_lots=int(fut.get("lots", 0)),
        hedge_cost=round(hedge_cost, 1), fut_mm_net=round(fut.get("edge_lots", 0.0) - hedge_cost, 1),
        idx_mm_edge=round(stats.get("idx_mm", {}).get("edge_lots", 0.0), 1),
        requests=len(actions), quote_requests=sum(1 for a in actions if a[3] in quoted),
        peak_1s=peak((a[0] for a in actions), NS), peak_250ms=peak((a[0] for a in actions), NS // 4),
        hedged_cuts=ex.violations.get("hedged_cut"), hedged_cost=round(getattr(ex, "hedged_cost", 0.0), 1),
        hedged_cuts_by=getattr(ex, "hedged_cuts_by", None), violations=dict(ex.violations), stop=guard.kill_reason,
    )
    (case / "summary.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def purge_stale(ex, events, start, max_age_ns=600 * NS):
    """The scrape misses some deletes: over hours those orders pile up as ghost levels far from fair (comp4 10:15:
    a SAP bid 6.8 below mid). Drop every resting historical order not inserted in the last max_age_ns."""
    import numpy as np
    from optisim.data import NEW
    ts, oid, action = events["ts"], events["oid"], events["action"]
    lo, hi = np.searchsorted(ts, start - max_age_ns), np.searchsorted(ts, start)
    recent = set(oid[lo:hi][action[lo:hi] == NEW].tolist())
    stale = [o for o in ex.book.orders if o not in recent]
    for o in stale:
        ex.book.update(o, 0)
    return len(stale)


def run_slice(start_text, variants, latency):
    from optisim.data import load_events, to_ns
    from optisim.sim_exchange import SimExchange
    todo = [v for v in variants if not (OUT / f"{v}_lat{latency}" / start_text[-5:].replace(":", "")
                                        / "summary.json").exists()]
    if not todo:
        return []
    start = to_ns(start_text)
    events = load_events(DATA, end_ns=start + 612 * NS)
    base = SimExchange(events, latency_ms=latency, hedged_limits=True, order_feed=True)   # polled only by O
    base._advance_to(start - 1)
    purge_stale(base, events, start)
    return [run_one(v, start_text, base, latency) for v in todo]


def main_run(variants, latency, jobs):
    assert os.environ.get("PYTHONHASHSEED") == "0"
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_slice, s, variants, latency) for s in reversed(SLICES)]
        for f in as_completed(futures):
            for r in f.result():
                print(json.dumps({k: r[k] for k in ("variant", "slice", "pnl", "taker_lots", "det_per_min",
                                                     "fut_mm_net")}), flush=True)


def main_report(variants, latency):
    import pandas as pd
    rows = []
    for v in variants:
        for p in sorted((OUT / f"{v}_lat{latency}").glob("*/summary.json")):
            r = json.loads(p.read_text())
            d = Counter()
            for k, v2 in r.pop("det_per_min").items():
                d["refused" if k.startswith("refused") else k] += v2
            r.update({f"det_{k}": round(v2, 1) for k, v2 in d.items()})
            rows.append(r)
    df = pd.DataFrame(rows)
    df["taker_lots_min"] = df.taker_lots / 10
    cols = ["pnl", "taker_lots_min", "taker_edge", "det_sent", "det_budget", "det_group", "det_cooldown",
            "det_limit", "fut_mm_net", "fut_mm_edge", "hedge_cost", "idx_mm_edge", "requests", "quote_requests",
            "hedged_cuts", "hedged_cost"]
    cols = [c for c in cols if c in df]
    common = set.intersection(*(set(df[df.variant == v].slice) for v in variants))
    df = df[df.slice.isin(common)]
    print(f"{len(common)} common slices, latency {latency} ms; means per 10-min slice (det_* per minute)")
    mean = df.groupby("variant")[cols].mean().reindex(variants).round(1)
    print(mean.T.to_string())
    if "base" in variants:
        b = df[df.variant == "base"].set_index("slice").pnl
        print("\npnl delta vs base per slice: mean / min / wins")
        for v in variants:
            if v != "base":
                d = df[df.variant == v].set_index("slice").pnl - b
                print(f"  {v:6s} {d.mean():9.1f} {d.min():9.1f} {int((d > 0).sum())}/{len(d)}")
    print("\nworst slice pnl:", df.groupby("variant").pnl.min().reindex(variants).round(0).to_dict())


if __name__ == "__main__":
    cmd, names = sys.argv[1], sys.argv[2].split(",")
    lat = int(sys.argv[3]) if len(sys.argv) > 3 else 5
    if cmd == "run":
        main_run(names, lat, int(sys.argv[4]) if len(sys.argv) > 4 else 6)
    else:
        main_report(names, lat)
