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
print("reconnect tests ok")
