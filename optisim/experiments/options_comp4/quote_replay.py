"""Seed comp4 rounds from the public order feed, then compare the final option profile."""
import argparse
import csv
import json
import math
import re
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from optisim import backtest
from optisim.data import BID, load_events, to_ns
from optisim.live.guard import Guard
from optisim.live.live_runner import parse_value
from optisim.sim_exchange import SimExchange, _OptionDeltaContext
from optisim.strategies.fv_engine import FVEngine

BASE = Path("runs/final_options")
OPTIONS = re.compile(r"_\d{6}_\d+[CP]$")
DEFAULT_WINDOWS = ("2026-12-08 13:15", "2026-12-08 17:15", "2026-12-08 20:45")


def prepare(data, starts, output):
    starts = sorted(to_ns(s) for s in starts)
    ten_minutes = 600 * 10**9
    events = load_events(data, end_ns=starts[-1] + ten_minutes)
    if int(events["ts"][-1]) < starts[-1] + ten_minutes - 5 * 10**9:
        raise ValueError(f"Tape ends too early for the last requested round, {events['ts'][-1]}")
    order_sessions = pq.read_table(data/"orders.parquet", columns=["exchange_started_at", "timestamp_ns"]).to_pandas()
    bounds = order_sessions.groupby("exchange_started_at").timestamp_ns.agg(["min", "max"]).sort_values("min")
    del order_sessions
    exchange = None
    session_start = None
    target = output / "rounds"
    target.mkdir(parents=True, exist_ok=True)
    for begin in starts:
        end = begin + ten_minutes
        covered = bounds[(bounds["min"] <= begin) & (bounds["max"] >= end - 5 * 10**9)]
        if len(covered) != 1:
            raise ValueError(f"{begin}: round must fit within one exchange session")
        first_session_event = int(covered["min"].iloc[0])
        if session_start != first_session_event:
            cut = np.searchsorted(events["ts"], first_session_event)
            exchange = SimExchange({n: arr[cut:] if n != "instruments" else arr for n, arr in events.items()})
            session_start = first_session_event
        exchange._advance_to(begin - 1)
        orders = [(oid, inst, side, -key if side == BID else key, lots)
                  for oid, (inst, side, key, lots, _) in exchange.book.orders.items()]
        ticks = [(inst, *tick) for inst, history in enumerate(exchange._tick_hist) for tick in history]
        book_times = [ns if ns is not None else -1 for ns in exchange._public_book_ns]
        first, stop = np.searchsorted(events["ts"], (begin, end))
        tape = {name: values[first:stop] for name, values in events.items() if name != "instruments"}
        path = target / f"{begin}.npz"
        np.savez(path, **tape, instruments=events["instruments"], start=begin, cutoff=end,
                 seed_orders=np.asarray(orders, dtype=np.int64).reshape(-1, 5),
                 seed_ticks=np.asarray(ticks, dtype=np.int64).reshape(-1, 6), seed_book_times=book_times)
        print(path, len(tape["ts"]), len(orders), flush=True)


class RoundExchange(SimExchange):
    """The upstream linked limits plus a separate instantaneous model for the two option groups."""

    def __init__(self, events, latency_ms):
        super().__init__(events, latency_ms=latency_ms, hedged_limits=True)
        for oid, inst, side, tick, vol in events["seed_orders"].tolist():
            self.book.add(oid, inst, side, tick, vol)
        for inst, ts, tick, vol, side, trade_id in events["seed_ticks"].tolist():
            self._public_trade(ts, inst, tick, vol, side, trade_id)
        self._public_book_ns = [int(ns) if ns >= 0 else None for ns in events["seed_book_times"]]
        self.option_group_peaks = Counter()
        self.option_group_notices = Counter()
        self.option_group_cost = 0.0
        self.option_groups = {n: self._group_members[self._under_names.index(n)]
                              for n in ("ASML", "OB5X") if n in self._under_names}
        self.cutoff = int(events["cutoff"])
        self.last_option_delta = {}
        for iid in self._option_risk.sources:
            self._delta_unit(self._code[iid], int(events["start"]))

    def _delta_unit(self, index, ts=None):
        iid = self.instruments[index]
        if iid not in self._option_risk.sources:
            return super()._delta_unit(index, ts)
        # A book side can disappear for a few milliseconds while the makers roll.
        # Keep the last valid mark rather than changing the whole book to half-delta.
        context = _OptionDeltaContext(self, self._now if ts is None else ts)
        mark = self._option_risk.mark(iid, context)
        if mark["delta"] is not None:
            self.last_option_delta[iid] = mark["delta"]
        default = 0.5 if mark["kind"] == "CALL" else -0.5
        return self.last_option_delta.get(iid, default)

    def _begin_action(self):
        if self._now + self.latency_ns >= self.cutoff:
            return self._now, "round ended before arrival"
        return super()._begin_action()

    def _check_hedged(self, ts):
        super()._check_hedged(ts)
        for name, legs in self.option_groups.items():
            terms = [(i, self._delta_unit(i, ts), self._pos[i]) for i in legs if self._pos[i]]
            value = sum(weight * p for _, weight, p in terms)
            self.option_group_peaks[name] = max(self.option_group_peaks[name], abs(value))
            if abs(value) <= 100:
                continue
            self.option_group_notices[name] += 1
            if self.hedged_listener is not None:
                self.hedged_listener(ts, name)
            sign = math.copysign(1, value)
            same = [(i, abs(weight), p) for i, weight, p in terms if sign * weight * p > 0]
            total = sum(weight * abs(p) for _, weight, p in same)
            for i, weight, p in same:
                mid = self._mid(i)
                if mid is None:
                    continue
                qty = min(abs(p), math.ceil((abs(value) - 90) * abs(p) / total - 1e-9))
                if qty < 1:
                    continue
                direction = 1 if p > 0 else -1
                px = mid * (1 - 0.02 * direction)
                self._pos[i] -= direction * qty
                self._cash[i] += direction * qty * px
                self.option_group_cost += qty * mid * 0.02
                self.fills_log.append((ts, self.instruments[i], "ask" if p > 0 else "bid", px,
                                       qty, "penalty", -1, -1, -1, self._pos[i]))


def replay(job):
    window, arm, latency, tick_ms, scores, threshold, output = job
    with np.load(window) as file:
        events = {k: file[k] for k in file.files}
    events["instruments"] = events["instruments"].tolist()
    start, end = int(events["start"]), int(events["cutoff"])
    checked = output / "replay" / f"{latency:g}ms" / window.stem
    logs = checked / arm / "guard"
    params = {}
    for key, value in re.findall(r"--param ([a-z_]+)=([\w,.]+)", Path("optisim/live/launch/loop.sh").read_text()):
        params[key] = parse_value(value)
    params.update(max_actions_per_s=22, option_quote=arm in ("quote", "risk"),
                  option_scores=str(scores), option_min_score=threshold, keep_fill_log=True, log_dir=str(logs))
    engine = FVEngine(**params)
    if arm == "risk":
        if not engine.final_options:
            raise ValueError("the risk-only arm needs a qualifying score profile")
        engine.option_mm.opportunities = lambda ctx: []
    guard = Guard(engine, max_pos=100, max_actions_per_s=22, max_loss=5000, loss_avg_s=20,
                  max_disconnects=10, log_dir=str(logs), duration_s=590, shutdown_timeout_s=9.9)
    exchange = RoundExchange(events, latency_ms=latency)
    exchange.hedged_listener = lambda ts, name: guard._hedged_reports.append((ts, (name,)))
    ex, summary = backtest.run_backtest(guard, arm, start, end, events=events, exchange=exchange,
                                        runs_dir=checked, latency_ms=latency, tick_ms=tick_ms, log_ms=500,
                                        verbose=False)
    if guard.kill_reason != "duration reached":
        raise RuntimeError(f"{window.stem} {arm}: unexpected stop {guard.kill_reason}")
    actions = [a for a in ex.actions_log if a[2] != "deleted_by_disconnect"]
    option_actions = [a for a in actions if OPTIONS.search(a[3])]
    maker = engine.option_mm
    seconds = (end - start) / 1e9
    quotes = [f for f in ex.fills_log if OPTIONS.search(f[1]) and f[5] == "passive"]
    engine_cost = sum((price - fair) * qty for _, _, tag, qty, price, fair in engine.fill_log
                      if tag == "hedge" and fair is not None)
    pruned = engine.stats["option_mm"]
    with (logs/"events.csv").open(newline="") as file:
        stopped = next((r["detail"] for r in csv.DictReader(file) if r["event"] == "stopped"), "not stopped")
    with (logs/"rate.csv").open(newline="") as file:
        requests = sum(int(row["sent"]) for row in csv.DictReader(file))
    result = dict(start_ns=start, case=arm, latency_ms=latency, tick_ms=tick_ms,
                  pnl=summary["pnl_mid"], maker_edge_h=pruned["edge_lots"] * 3600 / seconds,
                  option_edge_h=(pruned["edge_lots"] + engine.stats["option_take"]["edge_lots"]) * 3600 / seconds,
                  hedge_cost_h=engine_cost * 3600 / seconds, requests_s=requests/seconds,
                  option_requests_s=len(option_actions)/seconds, option_maker_fills=len(quotes),
                  option_maker_lots=sum(f[4] for f in quotes), enabled=",".join(sorted(set(a[3] for a in option_actions if a[8] == "limit"))),
                  cap_checks=maker.cap_checks if maker else 0, cap_bound=maker.cap_bound if maker else 0,
                  risk_bound=maker.risk_bound if maker else 0, asml_peak=ex.option_group_peaks["ASML"],
                  ob5x_peak=ex.option_group_peaks["OB5X"], asml_immediate=ex.option_group_notices["ASML"],
                  ob5x_immediate=ex.option_group_notices["OB5X"], group_cut_cost=ex.option_group_cost,
                  shutdown=stopped, **summary["violations"])
    (checked / arm / "final_options_metrics.json").write_text(json.dumps(result, indent=2))
    print(window.stem, arm, latency, round(result["pnl"], 2), "maker fills", len(quotes),
          "ASML/OB5X cuts", result["asml_immediate"], result["ob5x_immediate"], stopped, flush=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("comp4"))
    parser.add_argument("--output", type=Path, default=BASE)
    parser.add_argument("--scores", type=Path, default=BASE/"train"/"option_scores.json")
    parser.add_argument("--prepare", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--starts", nargs="+", default=DEFAULT_WINDOWS)
    parser.add_argument("--latencies", nargs="+", type=float, default=[5, 25])
    parser.add_argument("--tick-ms", type=float, default=25)
    parser.add_argument("--rounds-dir", type=Path)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--min-score", type=float, default=0.5)
    parser.add_argument("--label", default="comparison")
    parser.add_argument("--arms", nargs="+", choices=("base", "quote", "risk"), default=["base", "quote"])
    args = parser.parse_args()
    if args.prepare or args.prepare_only:
        prepare(args.data, args.starts, args.output)
    if args.prepare_only:
        return
    rounds_dir = args.rounds_dir or args.output/"rounds"
    jobs = [(p, arm, lag, args.tick_ms, args.scores, args.min_score, args.output)
            for p in sorted(rounds_dir.glob("*.npz"))
            for lag in args.latencies for arm in args.arms]
    if not jobs:
        parser.error("No prepared replay windows")
    with ProcessPoolExecutor(max_workers=args.workers) as executor:
        rows = list(executor.map(replay, jobs))
    with (args.output/f"{args.label}.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
