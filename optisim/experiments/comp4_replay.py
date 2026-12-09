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
DATA = Path(os.environ.get("C4_DATA", ROOT.parent.parent / "comp4"))     # comp3: 5 Dec 08:40-20:40 UTC
OUT = ROOT / os.environ.get("C4_OUT", "comp4_replay")
sys.path[:0] = [str(SRC), str(SRC / "optisim/live"), str(SRC / "optisim/strategies")]
NS = 1_000_000_000
TICK_NS = 10_000_000
SLICES = tuple(f"{os.environ.get('C4_DAY', '2026-12-08')} {h:02d}:15" for h in range(9, 21))       # 12 slices, one per hour


def live21a_args():
    text = Path(os.environ.get("C4_LOOP", SRC / "optisim/live/launch/loop.sh")).read_text().replace("\r\n", "\n")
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
    "L22": (), "L22Q0": ("option_quote=false",),
    "L22R": ("group_risk=true", f"option_scores={SRC / 'optisim/experiments/options_comp4/final_option_scores.json'}"),
    "O": O, "AO": A + O, "BO": B + O, "BPO": B + P + O, "APO": A + P + O, "CPO": C + P + O,
}

_R = VARIANTS["L22R"]
_MODS = next(a for a in live21a_args() if a.startswith("modules="))
VARIANTS.update({
    "L22RF": _R + (_MODS + ",fut_bot_taker",),
    "L22RT": _R + ("select_tiers=true",), "L22RD": _R + ("requote_delete_all=true",),
})
VARIANTS.update({
    "L22RFT": VARIANTS["L22RF"] + ("select_tiers=true",), "L22RFD": VARIANTS["L22RF"] + ("requote_delete_all=true",),
    "L22RFTD": VARIANTS["L22RF"] + ("select_tiers=true", "requote_delete_all=true"),
})
VARIANTS.update({f"OP{x}": O + ("prepos=true", f"prepos_x=0.0{x}") for x in (6, 7, 8)})   # bot625_preposition
VARIANTS.update({f"OP{x}T": VARIANTS[f"OP{x}"] + ("prepos_taker_min_x=0",) for x in (6, 7, 8)})   # taker levels unchanged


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
    prepos = rows("prepos")
    fut_taker = rows("fut_taker")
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
        req_tier={"hedge": sum(1 for a in actions if a[8] == "ioc" and a[3] in ("ASML", "SAP")),
                  "ioc": sum(1 for a in actions if a[8] == "ioc" and a[3] not in ("ASML", "SAP")),
                  "quote": sum(1 for a in actions if a[8] != "ioc")},
        delete_orders=sum(1 for a in actions if a[2] == "delete_orders"),
        fut_taker_iocs=len(fut_taker), fut_taker_lots=sum(int(r["filled"]) for r in fut_taker),
        fut_taker_edge=round(sum(float(r["edge"]) for r in fut_taker), 1),
        fut_taker_markout=round(sum(float(r["markout"]) for r in fut_taker), 1),
        fut_taker_got_zero=round(sum(int(r["got_zero"]) for r in fut_taker) / max(1, len(fut_taker)), 3),
        taker_got_zero=round(sum(int(r["got_zero"]) for r in taker) / max(1, len(taker)), 3),
        peak_1s=peak((a[0] for a in actions), NS), peak_250ms=peak((a[0] for a in actions), NS // 4),
        hedged_cuts=ex.violations.get("hedged_cut"), hedged_cost=round(getattr(ex, "hedged_cost", 0.0), 1),
        hedged_cuts_by=getattr(ex, "hedged_cuts_by", None),
        group_notices=dict(getattr(ex, "option_group_notices", {})), group_cut_cost=round(getattr(ex, "option_group_cost", 0.0), 1),
        group_peaks={k: round(v, 1) for k, v in getattr(ex, "option_group_peaks", {}).items()},
        prepos_orders=len(prepos), prepos_filled_orders=sum(1 for r in prepos if int(r["filled"]) > 0),
        prepos_lots=sum(int(r["filled"]) for r in prepos), prepos_placed_lots=sum(int(r["size"]) for r in prepos),
        prepos_edge=round(sum(float(r["edge"]) for r in prepos), 1),
        prepos_markout=round(sum(float(r["markout"]) for r in prepos), 1),
        prepos_ends=dict(Counter(r["end"] for r in prepos)),
        prepos_stats={k: v for k, v in stats.get("bot625_preposition", {}).items()},
        fut_mm_fills=int(fut.get("fills", 0)), option_edge=round(sum(stats.get(k, {}).get("edge_lots", 0.0)
                                                                    for k in ("option_mm", "option_take")), 1), violations=dict(ex.violations), stop=guard.kill_reason,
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


def group_cut_sim(events, latency):
    """SimExchange plus the ASML/OB5X option-group cut model of options_comp4/quote_replay.py (RoundExchange,
    without its seed tape): |group delta| > 100 -> cut to 90 at 2% worse than mid; counted per group."""
    import math
    from collections import Counter
    from optisim.sim_exchange import SimExchange, _OptionDeltaContext

    class GroupCutSim(SimExchange):
        def __init__(self, events, latency_ms):
            super().__init__(events, latency_ms=latency_ms, hedged_limits=True, order_feed=True)
            self.option_group_peaks, self.option_group_notices, self.option_group_cost = Counter(), Counter(), 0.0
            self.option_groups = {n: self._group_members[self._under_names.index(n)]
                                  for n in ("ASML", "OB5X") if n in self._under_names}
            self.last_option_delta = {}

        def _delta_unit(self, index, ts=None):
            iid = self.instruments[index]
            if iid not in self._option_risk.sources:
                return super()._delta_unit(index, ts)
            mark = self._option_risk.mark(iid, _OptionDeltaContext(self, self._now if ts is None else ts))
            if mark["delta"] is not None:
                self.last_option_delta[iid] = mark["delta"]
            return self.last_option_delta.get(iid, 0.5 if mark["kind"] == "CALL" else -0.5)

        def _check_hedged(self, ts):
            super()._check_hedged(ts)
            for name, legs in self.option_groups.items():
                terms = [(i, self._delta_unit(i, ts), self._pos[i]) for i in legs if self._pos[i]]
                value = sum(w * p for _, w, p in terms)
                self.option_group_peaks[name] = max(self.option_group_peaks[name], abs(value))
                if abs(value) <= 100:
                    continue
                self.option_group_notices[name] += 1
                if self.hedged_listener is not None:
                    self.hedged_listener(ts, name)
                sign = math.copysign(1, value)
                same = [(i, abs(w), p) for i, w, p in terms if sign * w * p > 0]
                total = sum(w * abs(p) for _, w, p in same)
                for i, w, p in same:
                    mid = self._mid(i)
                    if mid is None:
                        continue
                    qty = min(abs(p), math.ceil((abs(value) - 90) * abs(p) / total - 1e-9))
                    if qty < 1:
                        continue
                    d = 1 if p > 0 else -1
                    px = mid * (1 - 0.02 * d)
                    self._pos[i] -= d * qty
                    self._cash[i] += d * qty * px
                    self.option_group_cost += qty * mid * 0.02
                    self.fills_log.append((ts, self.instruments[i], "ask" if p > 0 else "bid", px, qty, "penalty",
                                           -1, -1, -1, self._pos[i]))

    return GroupCutSim(events, latency)


def run_slice(start_text, variants, latency):
    from optisim.data import load_events, to_ns
    from optisim.sim_exchange import SimExchange
    todo = [v for v in variants if not (OUT / f"{v}_lat{latency}" / start_text[-5:].replace(":", "")
                                        / "summary.json").exists()]
    if not todo:
        return []
    start = to_ns(start_text)
    events = load_events(DATA, end_ns=start + 612 * NS)
    if os.environ.get("C4_GROUP_CUTS"):
        base = group_cut_sim(events, latency)
    else:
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
    for k in ("req_tier",):
        if k in df:
            for t in ("hedge", "ioc", "quote"):
                df[f"rps_{t}"] = df[k].map(lambda d: (d if isinstance(d, dict) else {}).get(t, 0) / 600)
    for k in ("fut_taker_edge", "fut_taker_markout"):
        if k in df:
            df[k + "_h"] = df[k] * 6
    if "taker_edge" in df:
        df["taker_edge_h"] = df.taker_edge * 6
    df["rps"] = df.requests / 600
    df["notices"] = df.violations.map(lambda d: sum((d or {}).values()) if isinstance(d, dict) else 0)
    if "prepos_orders" in df:
        df["prepos_orders_h"] = df.prepos_orders * 6
        df["prepos_fills_h"] = df.prepos_filled_orders * 6
        df["prepos_lots_h"] = df.prepos_lots * 6
        df["prepos_edge_lot"] = df.prepos_edge / df.prepos_lots.where(df.prepos_lots > 0)
        df["prepos_mark_lot"] = df.prepos_markout / df.prepos_lots.where(df.prepos_lots > 0)
        df["prepos_fill_rate"] = df.prepos_filled_orders / df.prepos_orders.where(df.prepos_orders > 0)
        df["prepos_edge_h"] = df.prepos_edge * 6
        df["prepos_markout_h"] = df.prepos_markout * 6
    if "group_notices" in df:
        df["asml_notices"] = df.group_notices.map(lambda d: (d or {}).get("ASML", 0))
        df["hedge_cost_h"] = df.hedge_cost * 6
    cols = ["pnl", "prepos_orders_h", "prepos_fills_h", "prepos_lots_h", "prepos_fill_rate", "prepos_edge_lot",
            "prepos_mark_lot", "prepos_edge_h", "prepos_markout_h", "rps", "peak_1s", "peak_250ms", "notices",
            "taker_edge_h", "taker_got_zero", "fut_taker_edge_h", "fut_taker_markout_h", "fut_taker_got_zero",
            "rps_hedge", "rps_ioc", "rps_quote", "delete_orders", "asml_notices", "group_cut_cost", "hedge_cost_h", "fut_mm_fills", "option_edge", "taker_lots_min", "taker_edge", "det_sent", "det_budget", "det_group", "det_cooldown",
            "det_limit", "fut_mm_net", "fut_mm_edge", "hedge_cost", "idx_mm_edge", "requests", "quote_requests",
            "hedged_cuts", "hedged_cost"]
    cols = [c for c in cols if c in df]
    common = set.intersection(*(set(df[df.variant == v].slice) for v in variants))
    df = df[df.slice.isin(common)]
    print(f"{len(common)} common slices, latency {latency} ms; means per 10-min slice (det_* per minute)")
    mean = df.groupby("variant")[cols].mean().reindex(variants).round(1)
    print(mean.T.to_string())
    if len(variants) > 1:
        b = df[df.variant == variants[0]].set_index("slice").pnl
        print(f"\npnl delta vs {variants[0]} per slice: mean / min / wins")
        for v in variants[1:]:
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
