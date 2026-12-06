"""Backtest driver: replays history through SimExchange and calls strategy.on_tick(exchange).

    python -m optisim.backtest --strategy optisim.strategies.ioc_roundtrip:IocRoundTrip \
        --run-name ioc_test --start "2026-11-25 17:00" --end "2026-11-25 18:00" --instruments ASML

Outputs (parquet) in runs/<run_name>/: ticks, pnl, fills, actions, plus summary.json.
"""
import argparse
import importlib
import inspect
import json
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from .data import DEFAULT_DATA_DIR, load_events, to_ns
from .sim_exchange import SimExchange

RUNS_DIR = Path(__file__).resolve().parents[1] / "runs"

_I, _F, _S, _B = pa.int64(), pa.float64(), pa.string(), pa.bool_()
TICK_SCHEMA = pa.schema(list(zip(SimExchange.TICK_COLUMNS, [_I, _S, _I, _F, _F, _I, _F, _I, _F, _I, _F, _I, _I, _I, _I])))
PNL_SCHEMA = pa.schema([("timestamp_ns", _I), ("pnl_mid", _F), ("pnl_last_traded", _F), ("cash", _F)])
FILL_SCHEMA = pa.schema(list(zip(SimExchange.FILL_COLUMNS, [_I, _S, _S, _F, _I, _S, _I, _I, _I, _I])))
ACTION_SCHEMA = pa.schema(list(zip(SimExchange.ACTION_COLUMNS, [_I, _I, _S, _S, _I, _S, _F, _I, _S, _B, _S])))


class _ParquetLog:
    """Row buffer flushed to a parquet file in chunks, so long runs don't hold everything in memory."""

    def __init__(self, path, schema, flush_rows=200_000):
        self.path, self.schema, self.flush_rows = path, schema, flush_rows
        self.rows, self.writer = [], pq.ParquetWriter(path, schema)

    def extend(self, rows):
        self.rows.extend(rows)
        if len(self.rows) >= self.flush_rows:
            self.flush()

    def flush(self):
        if self.rows:
            self.writer.write_table(_table(self.rows, self.schema))
            self.rows = []

    def close(self):
        self.flush()
        self.writer.close()


def _table(rows, schema):
    cols = list(zip(*rows)) if rows else [[] for _ in schema]
    return pa.table({f.name: pa.array(list(c), f.type) for f, c in zip(schema, cols)}, schema=schema)


def load_strategy(spec, **kwargs):
    """'package.module:ClassName' -> instance."""
    mod, cls = spec.split(":")
    return getattr(importlib.import_module(mod), cls)(**kwargs)


def run_backtest(strategy, run_name, start=None, end=None, instruments=None, tick_ms=100, latency_ms=5.0,
                 data_dir=DEFAULT_DATA_DIR, runs_dir=RUNS_DIR, events=None, verbose=True, log_ms=None,
                 order_feed=False, exchange=None):
    """Run 'strategy' over [start, end]. Returns (exchange, summary dict).

    'events' may be passed in (from load_events) to reuse loaded data across runs.
    data_dir: a path or a dataset name (lean, dump, fut, combined).
    log_ms: interval of the ticks/pnl log (default: every tick).
    order_feed: give the strategy the per-order feed (the live client does not: see SimExchange).
    exchange: a SimExchange already warmed up to just before 'start' (e.g. a copy shared by several runs).
    """
    wall0 = time.perf_counter()
    end_ns = to_ns(end)
    if events is None:
        events = load_events(data_dir, instruments, end_ns)
    load_s = time.perf_counter() - wall0
    ex = exchange if exchange is not None else SimExchange(events, latency_ms=latency_ms, order_feed=order_feed)
    start_ns = to_ns(start) if start is not None else int(events["ts"][0])
    end_ns = end_ns if end_ns is not None else int(events["ts"][-1])
    tick_ns = int(round(tick_ms * 1e6))
    log_ns = int(round((log_ms or tick_ms) * 1e6))
    next_log = start_ns

    out = Path(runs_dir) / run_name
    out.mkdir(parents=True, exist_ok=True)
    ticks_log = _ParquetLog(out / "ticks.parquet", TICK_SCHEMA)
    pnl_log = _ParquetLog(out / "pnl.parquet", PNL_SCHEMA)

    # warm-up: build the book from the start of the data up to 'start'
    w0 = time.perf_counter()
    if exchange is None:
        ex._advance_to(start_ns - 1)
    warm_events, warm_s = ex.events_processed, time.perf_counter() - w0

    r0 = time.perf_counter()
    t = start_ns
    n_ticks = strategy_errors_while_disconnected = 0
    while t <= end_ns and not getattr(strategy, "stopped", False):   # a Guard stops after its kill switch
        ex._advance_to(t)
        ex._now = t
        if not ex.is_connected():
            ex.connect()   # like the live runner: reconnect at the next tick
        if t >= next_log:
            next_log += log_ns * ((t - next_log) // log_ns + 1)
            ticks_log.extend(ex.sim_tick_rows())
            pnl_mid, pnl_ltp = ex.sim_pnl()
            pnl_log.extend([(t, pnl_mid, pnl_ltp, ex.get_cash())])
        try:
            strategy.on_tick(ex)
        except AssertionError:
            if ex.is_connected():
                raise
            strategy_errors_while_disconnected += 1  # strategy kept calling after being disconnected
        n_ticks += 1
        nxt = t + tick_ns
        if ex._now >= nxt:  # on_tick overran (blocking calls): skip to the next grid point
            nxt = t + tick_ns * ((ex._now - t) // tick_ns + 1)
        t = nxt
    ex._advance_to(end_ns)
    run_s = time.perf_counter() - r0
    run_events = ex.events_processed - warm_events

    ticks_log.close()
    pnl_log.close()
    pq.write_table(_table(ex.fills_log, FILL_SCHEMA), out / "fills.parquet")
    pq.write_table(_table(ex.actions_log, ACTION_SCHEMA), out / "actions.parquet")

    pnl_mid, pnl_ltp = ex.sim_pnl()
    liq = {}
    for f in ex.fills_log:
        liq.setdefault(f[5], [0, 0])
        liq[f[5]][0] += 1
        liq[f[5]][1] += f[4]
    summary = dict(
        run_name=run_name, strategy=type(strategy).__name__, instruments=ex.instruments,
        start_ns=start_ns, end_ns=end_ns, sim_hours=(end_ns - start_ns) / 3.6e12,
        tick_ms=tick_ms, latency_ms=latency_ms, ticks=n_ticks,
        pnl_mid=pnl_mid, pnl_last_traded=pnl_ltp,
        positions=ex.get_positions(), cash=ex.get_cash(),
        fills={k: {"count": v[0], "volume": v[1]} for k, v in liq.items()},
        order_actions=len([a for a in ex.actions_log if a[2] != "deleted_by_disconnect"]),
        violations=ex.violations,
        strategy_errors_while_disconnected=strategy_errors_while_disconnected,
        load_seconds=round(load_s, 2), warmup_events=warm_events, warmup_seconds=round(warm_s, 2),
        warmup_events_per_second=round(warm_events / warm_s) if warm_s > 0 else None,
        run_events=run_events, run_seconds=round(run_s, 2),
        run_events_per_second=round(run_events / run_s) if run_s > 0 else None,
    )
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    if verbose:
        print(json.dumps(summary, indent=2, default=str))
        print(f"results written to {out}")
    return ex, summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--strategy", required=True, help="module:Class, e.g. optisim.strategies.do_nothing:DoNothing")
    ap.add_argument("--run-name", required=True)
    ap.add_argument("--start", help="UTC time, e.g. '2026-11-25 17:00' (default: start of data)")
    ap.add_argument("--end", help="UTC time (default: end of data)")
    ap.add_argument("--instruments", help="comma separated subset, default all four")
    ap.add_argument("--tick-ms", type=float, default=100)
    ap.add_argument("--latency-ms", type=float, default=5)
    ap.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), help="path or lean/dump/fut/combined")
    ap.add_argument("--log-ms", type=float, help="ticks/pnl log interval (default every tick)")
    ap.add_argument("--param", action="append", default=[], help="strategy kwarg key=value (repeatable)")
    ap.add_argument("--guard", action="store_true", help="wrap in the live Guard (rate limit, max_pos, kill switch)")
    ap.add_argument("--max-pos", type=int, default=30)
    ap.add_argument("--max-loss", type=float, default=500)
    ap.add_argument("--max-actions-per-s", type=int, default=20, help="order action limit with --guard")
    ap.add_argument("--duration-s", type=float, help="start guard shutdown after this many seconds")
    a = ap.parse_args()
    from .live.live_runner import parse_value
    params = {k: parse_value(v) for k, v in (kv.split("=", 1) for kv in a.param)}
    if a.guard:
        mod, cls = a.strategy.split(":")
        signature = inspect.signature(getattr(importlib.import_module(mod), cls))
        if "position_limit" in signature.parameters:
            params.setdefault("position_limit", a.max_pos)
        if "max_actions_per_s" in signature.parameters:
            params.setdefault("max_actions_per_s", a.max_actions_per_s)
    strategy = load_strategy(a.strategy, **params)
    if a.guard:
        from .live.guard import Guard
        strategy = Guard(strategy, max_pos=a.max_pos, max_loss=a.max_loss,
                         max_actions_per_s=a.max_actions_per_s, duration_s=a.duration_s,
                         log_dir=str(RUNS_DIR / a.run_name / "guard"))
    run_backtest(strategy, a.run_name, a.start, a.end,
                 a.instruments.split(",") if a.instruments else None, a.tick_ms, a.latency_ms, a.data_dir,
                 log_ms=a.log_ms)


if __name__ == "__main__":
    main()
