"""Run a strategy live on Optibook, behind the Guard (rate limit, max_pos, kill switch, CSV logs).

    python live_runner.py dual_mm:DualMM --param min_edge=0.04 --param skew=0.002 \
        --max-pos 30 --max-loss 500 --log-dir logs

Upload this file, guard.py and the strategy file into one folder in the cloud environment. The loop
does not sleep: it calls the strategy again as soon as the previous call returns. Each pass ends
with time.sleep(0), which only yields the GIL so optibook's network thread can deliver book
updates; without it a busy Python loop can delay those updates by up to the 5 ms switch interval.
Use --tick-ms N to run on a fixed tick grid instead.

The strategy gets position_limit=max_pos if its constructor accepts it, so its own sizing agrees
with the guard. Stops when the kill switch has finished shutting down (or on Ctrl-C, which runs
the same shutdown).
"""
import argparse
import importlib
import inspect
import logging
import sys
import time

from optibook.synchronous_client import Exchange

try:
    from .guard import Guard          # inside the optisim package
except ImportError:
    from guard import Guard           # flat upload in the cloud


def parse_value(v):
    for cast in (int, float):
        try:
            return cast(v)
        except ValueError:
            pass
    return {"true": True, "false": False}.get(v.lower(), v)


def build(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("strategy", help="module:Class, e.g. dual_mm:DualMM")
    ap.add_argument("--param", action="append", default=[], help="strategy kwarg, key=value (repeatable)")
    ap.add_argument("--max-pos", type=int, default=30)
    ap.add_argument("--max-loss", type=float, default=500)
    ap.add_argument("--max-actions-per-s", type=int, default=20)
    ap.add_argument("--max-disconnects", type=int, default=2)
    ap.add_argument("--duration-s", type=float, help="stop (with the clean shutdown) after this long")
    ap.add_argument("--log-dir", default="logs")
    ap.add_argument("--tick-ms", type=float, default=0, help="0 = loop continuously")
    a = ap.parse_args(argv)
    mod, cls_name = a.strategy.split(":")
    cls = getattr(importlib.import_module(mod), cls_name)
    params = dict(kv.split("=", 1) for kv in a.param)
    params = {k: parse_value(v) for k, v in params.items()}
    if "position_limit" in inspect.signature(cls).parameters:
        params.setdefault("position_limit", a.max_pos)
    guard = Guard(cls(**params), max_pos=a.max_pos, max_loss=a.max_loss, max_disconnects=a.max_disconnects,
                  max_actions_per_s=a.max_actions_per_s, log_dir=a.log_dir, duration_s=a.duration_s,
                  exchange_factory=Exchange)
    return guard, a


def run(exchange, guard, tick_ms=0):
    tick_ns = int(tick_ms * 1e6)
    t = time.time_ns()
    try:
        while not guard.stopped:
            guard.on_tick(exchange)
            if tick_ns:
                now = time.time_ns()
                t += tick_ns * ((now - t) // tick_ns + 1)
                time.sleep(max(0.0, (t - time.time_ns()) / 1e9))
            else:
                time.sleep(0)
    except KeyboardInterrupt:
        guard._kill(guard.exchange or exchange, "keyboard interrupt")
        while not guard.stopped:
            guard.on_tick(guard.exchange or exchange)
            time.sleep(0.01)
    exchange = guard.exchange or exchange   # the guard may have swapped in a fresh client
    try:
        positions = exchange.get_positions()
    except Exception as e:                  # e.g. blacklisted: not connected
        positions = f"unavailable ({e})"
    print(f"stopped: {guard.kill_reason}; last pnl {guard.last_pnl}, peak {guard.peak_pnl}; "
          f"positions {positions}", file=sys.stderr)


def main(argv=None):
    logging.basicConfig(level=logging.INFO)
    guard, a = build(argv)
    exchange = Exchange()
    exchange.connect()
    run(exchange, guard, a.tick_ms)


if __name__ == "__main__":
    main()
