"""Run from the repo root: python -m optisim.tests.test_reconnect"""
import sys, tempfile
sys.path.insert(0, "optisim/live")
from guard import Guard

class Fake:
    n = 0
    def __init__(self, fail=None):
        Fake.n += 1; self.id = Fake.n; self.connected = False; self.fail = fail
    def connect(self):
        if self.fail: raise Exception(self.fail)
        self.connected = True
    def disconnect(self): self.connected = False
    def is_connected(self): return self.connected
    def get_positions(self): return {}
    def get_trade_history(self, i): return []
    def get_pnl(self, valuations=None): return 0.0
    def get_positions_and_cash(self): return {}
    def get_outstanding_orders(self, i): return {}

class Strat:
    def __init__(self): self.seen = []
    def on_tick(self, ex): self.seen.append(ex._ex.id)

def run(fail_msg):
    first = Fake(); first.connect()
    fails = iter([fail_msg])
    g = Guard(Strat(), log_dir=tempfile.mkdtemp(), max_disconnects=5,
              exchange_factory=lambda: Fake(next(fails, None)))
    g.on_tick(first); first.connected = False
    for _ in range(3): g.on_tick(first)
    g._next_reconnect_ns = 0          # skip the backoff wait
    g.on_tick(first)
    return g

g = run(None)        # immediate fresh reconnect
assert g.exchange.id != 1 and g.strategy.seen[-1] == g.exchange.id and not g.stopped, g.strategy.seen
g = run("login failed: user is blacklisted")
assert g.stopped and g.kill_reason == "blacklisted"
g = run("timeout")   # first fresh client fails, retried later with another fresh one
assert not g.stopped and g.exchange.is_connected() and g._reconnect_wait_s == 1.0

# exchange restart (4 Dec 15:28): pnl was at a high peak, the fresh account comes back at 0 -> no kill switch
class Rich(Fake):
    def get_pnl(self, valuations=None): return 260000.0
class Strat2(Strat):
    def __init__(self): super().__init__(); self.reconnects = 0
    def on_reconnect(self, ex): self.reconnects += 1
first = Rich(); first.connect()
g = Guard(Strat2(), log_dir=tempfile.mkdtemp(), max_disconnects=5, max_loss=1500, loss_avg_s=20,
          exchange_factory=lambda: Fake())
g.on_tick(first)
assert g.peak_pnl == 260000.0
first.connected = False
g._next_reconnect_ns = 0
g.on_tick(first)
g._next_check_ns = 0
g.on_tick(g.exchange)
assert g.kill_reason is None and not g.stopped and g.peak_pnl == 0.0 and g.strategy.reconnects == 1, g.kill_reason
# forced disconnect inside the strategy's pass (live22: "someone else logged in"): reconnect and resume, no kill
class Kicked(Strat):
    def on_tick(self, ex):
        super().on_tick(ex)
        if len(self.seen) == 1:
            ex._ex.connected = False
            assert ex._ex.is_connected(), "Cannot call function until connected. Call connect() first"
first = Fake(); first.connect()
g = Guard(Kicked(), log_dir=tempfile.mkdtemp(), max_disconnects=5, exchange_factory=lambda: Fake())
g.on_tick(first)
assert g.kill_reason is None and not g.stopped, g.kill_reason
g._next_reconnect_ns = 0
g.on_tick(first)
assert g.kill_reason is None and g.exchange.id != first.id and g.strategy.seen[-1] == g.exchange.id, g.strategy.seen
print("reconnect tests ok")
