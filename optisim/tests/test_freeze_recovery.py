"""Freeze recovery (logs19 froze 52 min): a stalled feed, an unanswered remote call and a blocked trading
thread must each be recovered within 5 s; a terminal that stops reading must not block any writer.
Fake optibook client with a real asyncio loop thread. Run: PYTHONPATH=. python optisim/tests/test_freeze_recovery.py"""
import asyncio
import csv
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types

sys.path.insert(0, "optisim/live")
sys.modules["optibook"] = types.ModuleType("optibook")
_m = types.ModuleType("optibook.synchronous_client")
_m.Exchange = object
sys.modules["optibook.synchronous_client"] = _m
import live_runner  # noqa: E402
from guard import Guard  # noqa: E402


class Resp:
    def __init__(self, oid=None):
        self.success, self.order_id, self.error_reason = True, oid, None


class FakeE:
    def __init__(self, hang):
        self.hang, self.n = hang, 0

    async def insert_order(self, *, instrument_id, price, volume, side, order_type):
        if self.hang:
            await asyncio.Event().wait()        # the reply never comes
        await asyncio.sleep(0.002)
        self.n += 1
        return Resp(self.n)


class FakeI:
    def __init__(self):
        self.cbs = []

    def add_message_callback(self, f):
        self.cbs.append(f)


class FakeExchange:
    """feed_s: send info messages for this long after connect (None: forever). hang: inserts never answer."""
    made = []

    def __init__(self, feed_s=None, hang=False):
        self._e, self._i = FakeE(hang), FakeI()
        self.feed_s, self.connected_at, self.closed = feed_s, None, False
        self.loop = asyncio.new_event_loop()
        self._wrapper = types.SimpleNamespace(get_loop=lambda: self.loop)
        FakeExchange.made.append(self)

    def connect(self):
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.connected_at = time.monotonic()

        async def feed():
            while self.feed_s is None or time.monotonic() - self.connected_at < self.feed_s:
                await asyncio.sleep(0.01)
                m = types.SimpleNamespace(timestamp=time.time_ns())
                for f in self._i.cbs:
                    f(m)
        asyncio.run_coroutine_threadsafe(feed(), self.loop)

    def disconnect(self):
        self.closed = True
        self.loop.call_soon_threadsafe(self.loop.stop)

    def is_connected(self):
        return self.connected_at is not None and not self.closed

    def get_positions(self):
        return {}

    def get_instruments(self):
        return {}

    def get_last_price_book(self, i):
        lv = lambda p: [types.SimpleNamespace(price=p, volume=1)]
        return types.SimpleNamespace(bids=lv(0.99), asks=lv(1.01))

    def get_outstanding_orders(self, i):
        return {}

    def get_trade_history(self, i):
        return []

    def get_pnl(self, valuations=None):
        return 0.0

    def get_positions_and_cash(self):
        return {}


class Strat:
    def __init__(self, insert_at=None, block_at=None):
        self.insert_at, self.block_at = insert_at, block_at
        self.t0 = None
        self.ticks_by_client = {}
        self.inserted = self.blocked = False

    def on_tick(self, ex):
        now = time.monotonic()
        self.t0 = self.t0 or now
        self.ticks_by_client[id(ex._ex)] = self.ticks_by_client.get(id(ex._ex), 0) + 1
        if self.insert_at is not None and not self.inserted and now - self.t0 >= self.insert_at:
            self.inserted = True
            ex.insert_order("X", price=1.0, volume=1, side="bid", order_type="ioc")
        if self.block_at is not None and not self.blocked and now - self.t0 >= self.block_at:
            self.blocked = True
            time.sleep(8)                         # a blocked write, as in logs19


def events(d):
    with open(os.path.join(d, "events.csv"), newline="") as f:
        return list(csv.DictReader(f))


def run_case(name, first, factory, strat, duration):
    d = tempfile.mkdtemp(prefix=name)
    g = Guard(strat, max_pos=10**6, max_actions_per_s=20, log_dir=d, duration_s=duration,
              exchange_factory=factory, max_disconnects=10)
    first.connect()
    t0 = time.time_ns()
    live_runner.run(first, g, idle_ms=50)
    return g, events(d), t0


def test_feed_stall():
    """The feed goes silent 0.5 s after connect while the client still looks connected."""
    FakeExchange.made = []
    first = FakeExchange(feed_s=0.5)
    strat = Strat()
    g, ev, t0 = run_case("feed", first, lambda: FakeExchange(), strat, duration=6.0)
    stall = (first.connected_at - time.monotonic()) * 1e9 + time.time_ns() + 0.5e9   # approx feed stop
    forced = next(e for e in ev if e["event"] == "forced_reconnect")
    back = next(e for e in ev if e["event"] == "reconnected")
    assert "feed silent" in forced["detail"], forced
    took = (int(back["time_ns"]) - (t0 + 0.5e9)) / 1e9
    assert took < 5.0, took
    assert first.closed and len(FakeExchange.made) == 2
    assert strat.ticks_by_client.get(id(FakeExchange.made[1]), 0) > 10      # trading resumed on the new client
    print(f"ok feed stall: reconnected {took:.2f} s after the feed stopped")


def test_blocked_call():
    """An insert whose reply never arrives: bounded wait, then a fresh client."""
    FakeExchange.made = []
    first = FakeExchange(hang=True)
    strat = Strat(insert_at=0.3)
    g, ev, t0 = run_case("call", first, lambda: FakeExchange(), strat, duration=4.0)
    forced = next(e for e in ev if e["event"] == "forced_reconnect")
    back = next(e for e in ev if e["event"] == "reconnected")
    assert "no reply" in forced["detail"], forced
    took = (int(back["time_ns"]) - (t0 + 0.3e9)) / 1e9
    assert took < 5.0, took
    assert strat.ticks_by_client.get(id(FakeExchange.made[1]), 0) > 10
    print(f"ok blocked call: reconnected {took:.2f} s after the unanswered insert")


def test_blocked_thread():
    """The trading thread itself blocks: the watchdog dumps stacks at 3 s and exits for a restart before 5 s."""
    FakeExchange.made = []
    first = FakeExchange()
    strat = Strat(block_at=0.2)
    d = tempfile.mkdtemp(prefix="thread")
    g = Guard(strat, max_pos=10**6, max_actions_per_s=20, log_dir=d, duration_s=30.0,
              exchange_factory=lambda: FakeExchange())
    fired = threading.Event()
    wd = live_runner.Watchdog(g, 3.0, 3.5, exit_fn=fired.set, period_s=0.05)
    first.connect()
    stderr, sys.stderr = sys.stderr, open(os.path.join(d, "stacks.txt"), "w+")
    try:
        wd.start()
        t = threading.Thread(target=live_runner.run, args=(first, g), kwargs=dict(watchdog=wd), daemon=True)
        t0 = time.monotonic()
        t.start()
        assert fired.wait(6.0), "watchdog did not fire"
        took = time.monotonic() - t0 - 0.2
        sys.stderr.flush()
        sys.stderr.seek(0)
        dump = sys.stderr.read()
    finally:
        sys.stderr.close()
        sys.stderr = stderr
    ev = [e["event"] for e in events(d)]
    assert "watchdog_stall" in ev and "watchdog_restart" in ev, ev
    assert "time.sleep" in dump or "on_tick" in dump, dump[:500]
    assert took < 5.0, took
    g._kill(first, "test over")
    print(f"ok blocked thread: stacks dumped, restart exit {took:.2f} s after the block")


def test_slow_first_pass_is_not_a_stall():
    """Setup or a restart's cancels can make the first pass long: within the first-pass grace, no restart."""
    FakeExchange.made = []
    first = FakeExchange()
    d = tempfile.mkdtemp(prefix="first")
    g = Guard(Strat(block_at=0.0), max_pos=10**6, max_actions_per_s=20, log_dir=d, duration_s=30.0,
              exchange_factory=lambda: FakeExchange())
    fired = threading.Event()
    wd = live_runner.Watchdog(g, 3.0, 3.5, exit_fn=fired.set, period_s=0.05)
    first.connect()
    wd.start()
    threading.Thread(target=live_runner.run, args=(first, g), kwargs=dict(watchdog=wd), daemon=True).start()
    assert not fired.wait(9.0), "watchdog fired during the first pass"
    wd.stop()
    g._kill(first, "test over")
    print("ok slow first pass: 8 s first pass, no restart")


def test_console_never_blocks():
    """stderr is a pipe nobody reads (a browser terminal that stopped): 2 MB of output must not block."""
    d = tempfile.mkdtemp(prefix="console")
    code = textwrap.dedent(f"""
        import os, sys, time
        sys.path.insert(0, {os.path.abspath('optisim/live')!r})
        import types
        sys.modules['optibook'] = types.ModuleType('optibook')
        m = types.ModuleType('optibook.synchronous_client'); m.Exchange = object
        sys.modules['optibook.synchronous_client'] = m
        import live_runner
        r, w = os.pipe()                   # the 'terminal': never read
        os.dup2(w, 2)
        c = live_runner.Console({os.path.join(d, 'console.log')!r})
        t = time.monotonic()
        for i in range(20000):
            print('x' * 100, i, file=sys.stderr, flush=True)
        took = time.monotonic() - t
        time.sleep(0.5)
        os.write(3 if False else os.open({os.path.join(d, 'took.txt')!r}, os.O_WRONLY | os.O_CREAT), str(took).encode())
        os._exit(0)
    """)
    p = subprocess.run([sys.executable, "-c", code], timeout=30)
    assert p.returncode == 0
    took = float(open(os.path.join(d, "took.txt")).read())
    lines = open(os.path.join(d, "console.log"), "rb").read().count(b"\n")
    assert took < 5.0 and lines == 20000, (took, lines)
    print(f"ok console: 2 MB written in {took:.2f} s with a terminal that never reads; console.log complete")


if __name__ == "__main__":
    test_feed_stall()
    test_blocked_call()
    test_blocked_thread()
    test_slow_first_pass_is_not_a_stall()
    test_console_never_blocks()
    print("PASS")
