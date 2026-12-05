"""Fake optibook client with a real asyncio loop thread: info messages every 20 ms, 3 ms reply delay.
Checks: event-driven wakeups, a batch of N actions takes ~1 round trip, reaction times are logged."""
import asyncio, sys, tempfile, threading, time, types
sys.path.insert(0, "optisim/live")
from guard import EventFeed, Guard
sys.modules["optibook"] = types.ModuleType("optibook"); _m = types.ModuleType("optibook.synchronous_client"); _m.Exchange = object; sys.modules["optibook.synchronous_client"] = _m
import live_runner

RTT = 0.003

class Resp:
    def __init__(self, oid=None): self.success, self.order_id, self.error_reason = True, oid, None

class FakeE:
    def __init__(self): self.n = 0
    async def insert_order(self, *, instrument_id, price, volume, side, order_type):
        await asyncio.sleep(RTT); self.n += 1; return Resp(self.n)
    async def amend_order(self, instrument_id, order_id, volume):
        await asyncio.sleep(RTT); return Resp()
    async def delete_order(self, instrument_id, order_id):
        await asyncio.sleep(RTT); return Resp()

class FakeI:
    def __init__(self): self.cbs = []
    def add_message_callback(self, f): self.cbs.append(f)
    def add_disconnect_callback(self, f): pass

class Wrapper:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
    def get_loop(self): return self.loop

class FakeExchange:
    def __init__(self):
        self._e, self._i, self._wrapper = FakeE(), FakeI(), Wrapper()
        async def feed():
            while True:
                await asyncio.sleep(0.02)
                m = types.SimpleNamespace(timestamp=time.time_ns() - 500_000)   # exchange stamped 0.5 ms ago
                for f in self._i.cbs: f(m)
        asyncio.run_coroutine_threadsafe(feed(), self._wrapper.loop)
    def is_connected(self): return True
    def _run(self, c): return asyncio.run_coroutine_threadsafe(c, self._wrapper.loop).result()
    def insert_order(self, inst, *, price, volume, side, order_type="limit"):
        return self._run(self._e.insert_order(instrument_id=inst, price=price, volume=volume, side=side, order_type=order_type))
    def get_positions(self): return {}
    def get_instruments(self): return {}          # no definitions: the guard's default price change limit
    def get_last_price_book(self, i):              # a book around the test's price (guard price check)
        lv = lambda p: [types.SimpleNamespace(price=p, volume=1)]
        return types.SimpleNamespace(bids=lv(0.99), asks=lv(1.01))
    def get_outstanding_orders(self, i): return {}
    def get_trade_history(self, i): return []
    def get_pnl(self, valuations=None): return 0.0
    def get_positions_and_cash(self): return {}

class Strat:
    def __init__(self): self.ticks = 0; self.batch_ms = []; self.sync_ms = []
    def on_tick(self, ex):
        self.ticks += 1
        if self.ticks % 5:
            return
        t = time.perf_counter(); b = ex.batch()
        ps = [b.insert("X", price=1.0, volume=1, side="bid") for _ in range(5)]
        b.flush(); self.batch_ms.append((time.perf_counter() - t) * 1e3)
        assert all(p.result().success for p in ps)
        t = time.perf_counter()
        for _ in range(5): ex.insert_order("X", price=1.0, volume=1, side="bid")
        self.sync_ms.append((time.perf_counter() - t) * 1e3)

d = tempfile.mkdtemp()
st = Strat()
g = Guard(st, max_pos=10**6, max_actions_per_s=10**6, log_dir=d, duration_s=1.0)
ex = FakeExchange()
t0 = time.perf_counter()
live_runner.run(ex, g)
el = time.perf_counter() - t0
import csv
rows = list(csv.DictReader(open(f"{d}/actions.csv")))
react = sorted(float(r["react_us"]) for r in rows if r["react_us"])
print(f"ticks {st.ticks} in {el:.2f}s (feed 50 msg/s; idle wake 20/s)")
print(f"batch of 5 inserts: median {sorted(st.batch_ms)[len(st.batch_ms)//2]:.1f} ms; 5 sync inserts: median {sorted(st.sync_ms)[len(st.sync_ms)//2]:.1f} ms")
print(f"react_us (receive -> send): median {react[len(react)//2]:.0f}, p90 {react[int(len(react)*.9)]:.0f}, n {len(react)}")
first = [float(r["react_us"]) for r in rows if r["react_us"]][::10]   # first action of each tick
print(f"react_us of the first action per tick: median {sorted(first)[len(first)//2]:.0f}")
mb, ms = sorted(st.batch_ms)[len(st.batch_ms)//2], sorted(st.sync_ms)[len(st.sync_ms)//2]
assert mb < 0.4 * ms, (mb, ms)            # 5 batched ~ 1 round trip, 5 sync ~ 5
assert sorted(first)[len(first)//2] < 2000   # event -> first send within 2 ms
assert st.ticks >= 15
print("PASS")
