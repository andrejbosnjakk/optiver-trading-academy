"""Exercise live_runner.py, guard.py and flatten.py without the real exchange.

A fake `optibook.synchronous_client` module is installed whose Exchange is a SimExchange whose clock
moves forward 0.25 ms on every is_connected() call, so the no-sleep live loop advances simulated
time. Then:
  1. live_runner with DualMM, 2 min, --duration-s: clean stop, max_pos and 20 actions/s respected,
     no exchange violations, CSV logs written
  2. kill switch on loss (max_loss=1): stops, no open orders; on stop only deletes (no flattening)
  3. kill switch on two disconnects
  4. flatten.py closes every position

Run:  python -m optisim.tests.test_live
"""
import shutil
import sys
import types
from pathlib import Path

import pandas as pd

from optisim.data import load_events, to_ns
from optisim.sim_exchange import SimExchange

START = to_ns("2026-11-26 16:00")
OUT = Path(__file__).resolve().parents[2] / "runs" / "test_live"
STEP_NS = 250_000


class ClockedSim(SimExchange):
    def is_connected(self):
        self._advance_to(self._now + STEP_NS)
        self._now += STEP_NS
        return super().is_connected()


EVENTS = load_events(end_ns=START + 600 * 10**9)


def fresh_exchange():
    ex = ClockedSim(EVENTS, latency_ms=5)
    ex._advance_to(START)
    ex._now = START
    return ex


_current = {}
fake = types.ModuleType("optibook.synchronous_client")
fake.Exchange = lambda: _current["ex"]
sys.modules["optibook"] = types.ModuleType("optibook")
sys.modules["optibook.synchronous_client"] = fake
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategies"))   # flat imports, like the cloud

from optisim.live import flatten as flatten_mod  # noqa: E402
from optisim.live import live_runner  # noqa: E402
from optisim.live.guard import Guard  # noqa: E402


def only_deletes_after_kill(log_dir):
    """On stop the guard deletes orders and sends nothing else (no flattening)."""
    ev = pd.read_csv(Path(log_dir) / "events.csv")
    t_kill = ev[ev.event == "kill_switch"].time_ns.iloc[0]
    acts = pd.read_csv(Path(log_dir) / "actions.csv")
    after = acts[acts.time_ns >= t_kill]
    return set(after.action) <= {"delete", "delete_orders"}


def check(name, cond, checks):
    checks[name] = bool(cond)


def main():
    shutil.rmtree(OUT, ignore_errors=True)
    checks = {}

    # 1. live runner, duration stop
    ex = _current["ex"] = fresh_exchange()
    log1 = OUT / "run"
    guard, a = live_runner.build(["dual_mm:DualMM", "--param", "min_edge=0.04", "--param", "skew=0.002",
                                  "--param", "quote_size=5", "--duration-s", "120", "--log-dir", str(log1)])
    live_runner.run(ex, guard, a.tick_ms)
    acts = pd.read_csv(log1 / "actions.csv")
    pnl = pd.read_csv(log1 / "pnl.csv")
    fills = pd.read_csv(log1 / "fills.csv")
    sent = acts[~acts.error.fillna("").str.startswith("refused")]
    per_s = sent.time_ns.apply(lambda t: ((sent.time_ns > t - 10**9) & (sent.time_ns <= t)).sum()).max()
    pos_cols = [c for c in pnl.columns if c.startswith("pos_")]
    print(f"run 1: {len(acts)} actions ({len(acts) - len(sent)} refused locally), {len(fills)} fills, "
          f"max actions in 1s {per_s}, max |pos| {pnl[pos_cols].abs().max().max()}, "
          f"final pnl {guard.last_pnl:.2f}, stop: {guard.kill_reason}")
    check("1 stopped after duration", guard.stopped and guard.kill_reason == "duration reached", checks)
    check("1 no open orders, only deletes after the stop", not any(ex.get_outstanding_orders(i) for i in ex.instruments)
          and only_deletes_after_kill(log1), checks)
    check("1 <= 20 actions sent in any 1s", per_s <= 20, checks)
    check("1 |position| <= max_pos 30", pnl[pos_cols].abs().max().max() <= 30
          and all(abs(v) <= 30 for v in ex.get_positions().values()), checks)
    check("1 no exchange violations", not any(ex.violations.values()), checks)
    check("1 fills logged == sim fills", len(fills) == len([f for f in ex.fills_log if f[5] != "penalty"]), checks)

    # 2. kill switch on loss
    ex = _current["ex"] = fresh_exchange()
    from dual_mm import DualMM
    g = Guard(DualMM(min_edge=0.02, quote_size=20, position_limit=30), max_pos=30, max_loss=1.0,
              log_dir=str(OUT / "loss"))
    live_runner.run(ex, g)
    print(f"run 2: stop: {g.kill_reason}; positions {ex.get_positions()}")
    check("2 loss kill switch stops", g.stopped and g.kill_reason.startswith("pnl"), checks)
    check("2 no open orders, only deletes after the stop", not any(ex.get_outstanding_orders(i) for i in ex.instruments)
          and only_deletes_after_kill(OUT / "loss"), checks)

    # 4. flatten what run 2 left
    def sim_wait(seconds):
        ex._advance_to(ex._now + int(seconds * 1e9))
        ex._now += int(seconds * 1e9)

    left = flatten_mod.flatten(ex, clock=lambda: ex._now, wait=sim_wait)
    check("4 flatten: all positions 0, no orders", not left and not any(ex.get_outstanding_orders(i)
                                                                        for i in ex.instruments), checks)

    # 3. two disconnects
    class Disconnector:
        def __init__(self):
            self.n = 0

        def on_tick(self, exchange):
            self.n += 1
            if self.n in (100, 300):
                exchange._disconnect(exchange.sim_time_ns(), "test")

    ex = _current["ex"] = fresh_exchange()
    g = Guard(Disconnector(), log_dir=str(OUT / "disconnect"))
    live_runner.run(ex, g)
    print(f"run 3: stop: {g.kill_reason}; disconnects seen {g.disconnects}")
    check("3 kill switch after 2 disconnects", g.stopped and g.disconnects == 2 and "disconnected" in g.kill_reason,
          checks)

    for k, v in checks.items():
        print(f"{'OK  ' if v else 'FAIL'} {k}")
    print("PASS" if all(checks.values()) else "FAIL")
    sys.exit(0 if all(checks.values()) else 1)


if __name__ == "__main__":
    main()
