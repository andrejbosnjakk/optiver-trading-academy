"""guard.FastPath on a fake optibook client (real asyncio loop thread, onOrder called on it).
Run from the repo root: python -m optisim.tests.test_fast_path"""
import asyncio, csv, sys, tempfile, threading, time, types
from collections import defaultdict, deque
from datetime import datetime, timezone
sys.path.insert(0, "optisim/live")
from guard import Guard

RTT = 0.002


class Resp:
    def __init__(self, oid): self.success, self.order_id, self.error_reason = True, oid, None


class FakeE:
    def __init__(self): self.sent = []
    async def insert_order(self, *, instrument_id, price, volume, side, order_type):
        self.sent.append((time.time_ns(), instrument_id, price, volume, side, order_type))
        await asyncio.sleep(RTT)
        return Resp(1000 + len(self.sent))


class FakeInfo:
    def __init__(self): self._order_history = defaultdict(lambda: deque(maxlen=1000))
    def onOrder(self, msg, timestamp):
        self._order_history[msg.instrumentId].append(types.SimpleNamespace(
            instrument_id=msg.instrumentId, order_id=msg.orderId, price=msg.price, volume=msg.volume, side=msg.side,
            action=msg.action, order_type=msg.orderType, timestamp=datetime.fromtimestamp(timestamp / 1e9, tz=timezone.utc)))
    def add_message_callback(self, f): pass
    def add_disconnect_callback(self, f): pass


class Wrapper:
    def __init__(self):
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
    def get_loop(self): return self.loop


class FakeExchange:
    def __init__(self): self._e, self._i, self._wrapper = FakeE(), FakeInfo(), Wrapper()
    def is_connected(self): return True
    def get_positions(self): return {}
    def get_instruments(self): return {}
    def get_outstanding_orders(self, i): return {}
    def get_trade_history(self, i): return []
    def get_pnl(self, valuations=None): return 0.0
    def get_positions_and_cash(self): return {}

    def event(self, oid, inst, side, price, volume, action="new"):
        """An order event, delivered on the network loop as optibook's _on_message would."""
        msg = types.SimpleNamespace(instrumentId=inst, orderId=oid, price=price, volume=volume, side=side,
                                    action=action, orderType="limit")
        t0 = time.time_ns()
        done = threading.Event()
        self._wrapper.loop.call_soon_threadsafe(lambda: (self._i.onOrder(msg, t0), done.set()))
        done.wait(1)
        time.sleep(0.02)                       # the IOC task runs and replies


class Strat:
    def on_tick(self, ex): pass


d = tempfile.mkdtemp()
g = Guard(Strat(), max_pos=100, max_actions_per_s=22, log_dir=d)
g.fast_path = True
ex = FakeExchange()
g.on_tick(ex)
fast = g.safe.fast
assert fast is not None, "fast path not attached"
# MU: buy 625 asks at or below 49.90, sell 625 bids at or above 50.10; room 100 bid / 40 ask
fast.publish({"MU": ((625,), 49.90, 50.10, 100, 40, 50.0, 0.10, "bot625_taker")}, fast.seq)

ex.event(1, "MU", "ask", 49.95, 625)           # not through the limit
ex.event(2, "MU", "ask", 49.90, 500)           # not a bot size
ex.event(3, "MU", "bid", 50.0, 625)
assert ex._e.sent == [], ex._e.sent
ex.event(4, "MU", "ask", 49.85, 625)           # through: buy 100 (the room) at 49.85
assert [s[1:] for s in ex._e.sent] == [("MU", 49.85, 100, "bid", "ioc")], ex._e.sent
ex.event(4, "MU", "ask", 49.85, 625)           # the same order id again (a replayed event): nothing
ex.event(5, "MU", "ask", 49.80, 625)           # room used up by the undrained IOC
assert len(ex._e.sent) == 1 and fast.skips["room"] == 1, (ex._e.sent, fast.skips)
ex.event(6, "MU", "bid", 50.20, 625)           # sell side has its own room
assert ex._e.sent[-1][1:] == ("MU", 50.20, 40, "ask", "ioc"), ex._e.sent

recs = fast.drain()
assert [(r["inst"], r["side"], r["size"], r["ok"], r["oid"]) for r in recs] == [
    ("MU", "bid", 100, True, 1001), ("MU", "ask", 40, True, 1002)], recs
assert all(r["reply"] - r["seen"] < 50_000_000 for r in recs)

# engine inserts after the publish use the same room; a new publish resets it
fast.publish({"MU": ((625,), 49.90, 50.10, 30, 30, 50.0, 0.10, "bot625_taker")}, fast.seq)
fast.consume("MU", "bid", 25)
ex.event(7, "MU", "ask", 49.70, 625)
assert ex._e.sent[-1][1:] == ("MU", 49.70, 5, "bid", "ioc"), ex._e.sent

# a stale snapshot (the engine stalled) sends nothing
fast.pub = (fast.pub[0], fast.pub[1], time.time_ns() - 10**9)
n = len(ex._e.sent)
ex.event(8, "MU", "ask", 49.60, 625)
assert len(ex._e.sent) == n and fast.skips["stale"] == 1

# the shared rate limit: a full burst window refuses
fast.publish({"MU": ((625,), 49.90, 50.10, 10**6, 10**6, 50.0, 0.10, "bot625_taker")}, fast.seq)
for i in range(10):
    ex.event(100 + i, "MU", "ask", 49.5, 625)
assert fast.skips["rate"] > 0, fast.skips
assert fast.error is None, fast.error

fast.drain()
rows = list(csv.DictReader(open(f"{d}/actions.csv")))
ioc = [r for r in rows if r["order_type"] == "ioc"]
assert len(ioc) == len(ex._e.sent) and all(r["success"] == "True" for r in ioc), (len(ioc), len(ex._e.sent))
print(f"fast path tests ok ({len(ex._e.sent)} IOCs, skips {dict(fast.skips)})")
