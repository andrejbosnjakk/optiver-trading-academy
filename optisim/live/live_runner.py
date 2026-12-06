"""Run a strategy live on Optibook, behind the Guard (rate limit, max_pos, kill switch, CSV logs).

    python live_runner.py dual_mm:DualMM --param min_edge=0.04 --param skew=0.002 \
        --max-pos 30 --max-loss 500 --log-dir logs

Upload this file, guard.py and the strategy file into one folder in the cloud environment.

Event-driven (default with the real optibook client): the main thread blocks on an Event that
optibook's network thread sets on every info-feed message (book, order event, trade tick), then
runs one strategy pass on the latest state. No polling, no sleep; messages that arrive during a pass
coalesce into the next one. --idle-ms (default 50) wakes it anyway when the market is quiet, so
timers (hedge waits, pnl checks) still run. Each action logs its reaction time (see guard.py).
--tick-ms N runs on a fixed tick grid instead; --poll loops continuously (the old behaviour).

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


try:
    from .guard import EventFeed, Guard          # inside the optisim package
except ImportError:
    from guard import EventFeed, Guard           # flat upload in the cloud


def _exchange_cls():
    from optibook.synchronous_client import Exchange   # imported here: parse_value works without optibook
    return Exchange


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
    ap.add_argument("--loss-avg-s", type=float, default=0,
                    help="judge max-loss on the average pnl over this many seconds (0: the raw mid pnl)")
    ap.add_argument("--max-realised-loss", type=float, default=None,
                    help="stop when realised pnl since start (average cost; open positions not marked) < -this")
    ap.add_argument("--max-actions-per-s", type=int, default=20)
    ap.add_argument("--max-disconnects", type=int, default=2)
    ap.add_argument("--duration-s", type=float, help="stop (with the clean shutdown) after this long")
    ap.add_argument("--log-dir", default="logs")
    ap.add_argument("--tick-ms", type=float, default=0, help="fixed tick grid instead of event-driven")
    ap.add_argument("--poll", action="store_true", help="loop continuously instead of waiting for events")
    ap.add_argument("--idle-ms", type=float, default=50, help="event mode: wake at least this often")
    a = ap.parse_args(argv)
    mod, cls_name = a.strategy.split(":")
    cls = getattr(importlib.import_module(mod), cls_name)
    params = dict(kv.split("=", 1) for kv in a.param)
    params = {k: parse_value(v) for k, v in params.items()}
    if "position_limit" in inspect.signature(cls).parameters:
        params.setdefault("position_limit", a.max_pos)
    if "max_actions_per_s" in inspect.signature(cls).parameters:
        params.setdefault("max_actions_per_s", a.max_actions_per_s)
    guard = Guard(cls(**params), max_pos=a.max_pos, max_loss=a.max_loss, max_disconnects=a.max_disconnects,
                  max_actions_per_s=a.max_actions_per_s, log_dir=a.log_dir, duration_s=a.duration_s,
                  exchange_factory=_exchange_cls(), loss_avg_s=a.loss_avg_s,
                  max_realised_loss=a.max_realised_loss)
    return guard, a


def run(exchange, guard, tick_ms=0, poll=False, idle_ms=50):
    tick_ns = int(tick_ms * 1e6)
    t = time.time_ns()
    feed = None
    if not tick_ns and not poll:
        feed = EventFeed()
        if feed.attach(exchange):
            guard.feed = feed
        else:
            feed = None              # no optibook info client (e.g. a sim): fall back to polling
    print(f"loop: {'event-driven' if feed else f'tick {tick_ms} ms' if tick_ns else 'polling'}", file=sys.stderr)
    try:
        while not guard.stopped:
            if feed is not None:
                guard.trigger = feed.wait(idle_ms / 1e3)
            guard.on_tick(exchange)
            if feed is not None:
                continue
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
    exchange = _exchange_cls()()
    exchange.connect()
    run(exchange, guard, a.tick_ms, a.poll, a.idle_ms)


if __name__ == "__main__":
    main()
