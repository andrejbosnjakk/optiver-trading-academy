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

Never freeze (logs19 stalled 52 min: the console pipe into a browser terminal stopped draining and a
print blocked the engine, then the network thread's logging):
  - live, stdout/stderr go through a relay thread: console.log in the log dir always, the terminal only when it
    takes the bytes (a separate writer thread; lines are dropped when it falls behind). Trading threads never
    write to the terminal themselves.
  - faulthandler: all thread stacks on SIGUSR1 (kill -USR1 <pid>) and on a stall.
  - watchdog thread: the loop beats every pass. Stalled > --watchdog-s: dump stacks; stalled > --watchdog-exit-s:
    exit with RESTART_EXIT so RUN.txt's loop starts a fresh process (fresh client, --cancel-on-start, the same
    --end-at). Remote calls are bounded by the guard (1 s) and a silent feed forces a reconnect in-process.
  - gc: frozen after startup and disabled while trading; generation 0 is collected when the loop is idle.
"""
import argparse
import faulthandler
import gc
import importlib
import inspect
import logging
import os
import queue
import signal
import sys
import threading
import time


try:
    from .guard import EventFeed, Guard          # inside the optisim package
except ImportError:
    from guard import EventFeed, Guard           # flat upload in the cloud


def _exchange_cls():
    from optibook.synchronous_client import Exchange   # imported here: parse_value works without optibook
    return Exchange


def _with_order_feed(factory):
    """Every Exchange the factory makes (start and reconnects) subscribes its InfoClient to the per-order feed
    too: optibook's Exchange builds InfoClient with book_update_type ["price"] and subscribes on connect."""
    def make():
        exchange = factory()
        info = getattr(exchange, "_i", None)
        if info is not None and hasattr(info, "_book_update_type"):
            info._book_update_type = ["price", "order"]
        return exchange
    return make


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
    ap.add_argument("--idle-ms", type=float, default=50, help="event mode: wake at least this often (max 100)")
    ap.add_argument("--end-at", type=float, help="absolute stop time, unix seconds (kept across restarts)")
    ap.add_argument("--cancel-on-start", action="store_true", help="restart: delete resting orders first")
    ap.add_argument("--watchdog-s", type=float, default=3.0, help="loop stall that dumps all thread stacks")
    ap.add_argument("--watchdog-exit-s", type=float, default=3.5, help="loop stall that exits for a restart")
    ap.add_argument("--order-feed", action="store_true",
                    help="subscribe the info feed to order events too (book_update_type price + order)")
    ap.add_argument("--fast-path", action="store_true",
                    help="send 625 / futures-bot IOCs from optibook's network thread on the order event "
                         "(guard.FastPath; needs --order-feed)")
    ap.add_argument("--switch-interval-ms", type=float, default=None,
                    help="sys.setswitchinterval: how long the trading thread may hold the GIL while optibook's "
                         "network thread waits to deliver a message (Python's default 5 ms)")
    a = ap.parse_args(argv)
    a.idle_ms = min(a.idle_ms, 100.0)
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
                  exchange_factory=_with_order_feed(_exchange_cls()) if a.order_feed else _exchange_cls(),
                  loss_avg_s=a.loss_avg_s,
                  max_realised_loss=a.max_realised_loss,
                  end_at_ns=int(a.end_at * 1e9) if a.end_at else None, cancel_on_start=a.cancel_on_start)
    if a.fast_path and not a.order_feed:
        ap.error("--fast-path needs --order-feed")
    guard.fast_path = a.fast_path
    return guard, a


RESTART_EXIT = 75                             # RUN.txt restarts the process on this exit code
FIRST_PASS_GRACE_S = 15.0


class Console:
    """Owns fds 1 and 2: a relay thread copies everything (prints, logging, faulthandler dumps) to console.log
    and hands it to a terminal writer through a bounded queue, so a terminal that stops reading only loses
    lines on screen. Neither the trading thread nor optibook's network thread can block on the terminal."""

    def __init__(self, path, max_chunks=256):
        self.dropped = 0
        self._log = open(path, "ab", buffering=0)
        self._term = os.dup(2)
        self._q = queue.Queue(max_chunks)
        r, w = os.pipe()
        sys.stdout.flush()
        sys.stderr.flush()
        os.dup2(w, 1)
        os.dup2(w, 2)
        os.close(w)
        self._r = r
        threading.Thread(target=self._relay, name="console-relay", daemon=True).start()
        threading.Thread(target=self._terminal, name="console-terminal", daemon=True).start()

    def _relay(self):
        while True:
            data = os.read(self._r, 65536)
            if not data:
                return
            try:
                self._log.write(data)
            except OSError:
                pass
            try:
                self._q.put_nowait(data)
            except queue.Full:
                self.dropped += len(data)

    def _terminal(self):
        while True:
            data = self._q.get()
            try:
                os.write(self._term, data)
            except OSError:
                pass


class Watchdog:
    """Wall-clock heartbeat of the trading loop, checked from its own thread."""

    def __init__(self, guard, dump_s=3.0, exit_s=3.5, exit_fn=None, period_s=0.1):
        self.guard, self.dump_ns, self.exit_ns = guard, int(dump_s * 1e9), int(exit_s * 1e9)
        self.exit_fn = exit_fn or (lambda: os._exit(RESTART_EXIT))
        self.period_s = period_s
        self.last = time.monotonic_ns()
        self.dumped = False
        self.fired = False
        self._stop = threading.Event()
        guard.watchdog = self

    def beat(self):
        self.last = time.monotonic_ns()
        self.dumped = False

    def grace(self, seconds):
        """A legitimately long step (connect() waits up to 5 s for the exchange): extend the next deadline."""
        self.last = max(self.last, time.monotonic_ns() + int(seconds * 1e9))

    def start(self):
        threading.Thread(target=self._run, name="watchdog", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()

    def _run(self):
        while not self._stop.wait(self.period_s):
            stalled = time.monotonic_ns() - self.last
            if stalled > self.dump_ns and not self.dumped:
                self.dumped = True
                try:
                    self.guard._event(None, "watchdog_stall", f"loop stalled {stalled / 1e9:.1f} s; thread stacks follow")
                    faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                except Exception:
                    pass
            if stalled > self.exit_ns and not self.fired:
                self.fired = True
                try:
                    self.guard._event(None, "watchdog_restart",
                                      f"loop stalled {stalled / 1e9:.1f} s; exit {RESTART_EXIT} for a fresh process")
                except Exception:
                    pass
                self.exit_fn()


class _GcPacer:
    """gc off while trading (startup objects frozen out of every later collection). After a pass with no message
    waiting, the young generation is collected once it holds a few thousand objects (well under 1 ms), every
    20th time generation 1 and every 500th the full heap; past 50,000 young objects it collects regardless."""

    def __init__(self, young=3000):
        self.n = 0
        self.young = young
        gc.collect()
        gc.freeze()
        gc.disable()

    def after_pass(self, idle):
        young = gc.get_count()[0]
        if (idle and young > self.young) or young > 50_000:
            self.n += 1
            gc.collect(2 if self.n % 500 == 0 else 1 if self.n % 20 == 0 else 0)

    @staticmethod
    def close():
        gc.enable()


def run(exchange, guard, tick_ms=0, poll=False, idle_ms=50, watchdog=None, gc_pacer=None):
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
    first = True
    try:
        while not guard.stopped:
            if watchdog is not None:
                watchdog.beat()
                if first:            # setup and a restart's order cancels: never mistaken for a stall
                    watchdog.grace(FIRST_PASS_GRACE_S)
                    first = False
            if feed is not None:
                guard.trigger = feed.wait(idle_ms / 1e3)
            guard.on_tick(exchange)
            if gc_pacer is not None:
                gc_pacer.after_pass(idle=feed is None or not feed.evt.is_set())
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
            if watchdog is not None:
                watchdog.beat()
            guard.on_tick(guard.exchange or exchange)
            time.sleep(0.01)
    if watchdog is not None:
        watchdog.stop()
    if gc_pacer is not None:
        gc_pacer.close()
    exchange = guard.exchange or exchange   # the guard may have swapped in a fresh client
    try:
        positions = exchange.get_positions()
    except Exception as e:                  # e.g. blacklisted: not connected
        positions = f"unavailable ({e})"
    print(f"stopped: {guard.kill_reason}; last pnl {guard.last_pnl}, peak {guard.peak_pnl}; "
          f"positions {positions}", file=sys.stderr)


def main(argv=None):
    raw = sys.argv[1:] if argv is None else argv
    log_dir = next((raw[i + 1] for i, v in enumerate(raw[:-1]) if v == "--log-dir"), "logs")
    os.makedirs(log_dir, exist_ok=True)
    console = Console(os.path.join(log_dir, "console.log")) if os.name == "posix" else None
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    faulthandler.enable(file=sys.stderr, all_threads=True)
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, file=sys.stderr, all_threads=True)
    def _stop(signum, frame):
        raise KeyboardInterrupt               # stop.sh sends SIGTERM: same clean shutdown as Ctrl+C
    signal.signal(signal.SIGINT, signal.default_int_handler)   # background launch starts with SIGINT ignored
    signal.signal(signal.SIGTERM, _stop)
    print(f"pid {os.getpid()}: kill -USR1 {os.getpid()} dumps all thread stacks"
          f"{'; console relayed to ' + os.path.join(log_dir, 'console.log') if console else ''}", file=sys.stderr)
    guard, a = build(argv)
    if a.switch_interval_ms is not None:
        sys.setswitchinterval(a.switch_interval_ms / 1e3)
    print(f"GIL switch interval {sys.getswitchinterval() * 1e3:g} ms", file=sys.stderr)
    exchange = guard.exchange_factory()
    exchange.connect()
    watchdog = Watchdog(guard, a.watchdog_s, a.watchdog_exit_s).start()
    run(exchange, guard, a.tick_ms, a.poll, a.idle_ms, watchdog=watchdog, gc_pacer=_GcPacer())
    if console is not None and console.dropped:
        print(f"console: {console.dropped} bytes not shown on the terminal (all in console.log)", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    time.sleep(0.2)                   # let the relay copy the last lines
    # a strategy exception stops this process, not the round: RUN.txt starts a fresh one
    os._exit(RESTART_EXIT if str(guard.kill_reason).startswith("strategy raised") else 0)


if __name__ == "__main__":
    main()
