"""Exchange risk-limit handling (logs9): the guard records limit-checker notifications; the taker caps index
constituents by the exchange's hedged delta (position + weight/divisor * 0.0625 * ETF position)."""
import logging
import os
import tempfile
from types import SimpleNamespace as NS

import pandas as pd

from optisim.live.guard import Guard
from optisim.strategies.fv_engine import FVEngine

MSG = """Notification [limit-checker]: You breached the risk limits. Your positions have been reduced automatically to bring them within limits.
Automatically reducing your positions comes at a small cost. Your positions are reduced to 90% of the limit at a premium of 2.0% compared to the fair price of the instrument.
The following limits were breached:
[per_underlying_hedged]
instrument=TSLA limit_name=delta limit_value=100, your_value=108.33199659375
instrument=NVDA limit_name=delta limit_value=100, your_value=-100.6596618125"""


def test_guard_records_notifications():
    d = tempfile.mkdtemp()
    g = Guard(NS(on_tick=lambda ex: None), log_dir=d)
    g.exchange = NS(get_positions=lambda: {"TSLA": 95, "NVDA": -95, "MU": 0})
    logging.getLogger("optibook").setLevel(logging.INFO)
    logging.getLogger("optibook").info("%s", MSG)
    x = pd.read_csv(os.path.join(d, "limits.csv"))
    assert list(x.instrument) == ["TSLA", "NVDA"] and g.limit_breaches == 1
    assert g.hedged_breach_count == 1
    assert x.kind.iloc[0] == "per_underlying_hedged" and abs(x.value.iloc[1] + 100.6596618125) < 1e-9
    assert '"TSLA": 95' in x.positions.iloc[0] and "MU" not in x.positions.iloc[0]


def test_taker_room_includes_etf():
    e = FVEngine(modules={}, risk_cap=85)
    e.defs = {"TSLA": NS(instrument_type="STOCK"), "OB5X_ETF": NS(instrument_type="INDEX_TRACKING_ETF")}
    e.fair.w = {"TSLA": 2.2453889}
    e._grp_of = {}
    e._pc = {"TSLA": 70, "OB5X_ETF": 95}
    v = 70 + 2.2453889 * 0.0625 * 95                      # 83.33: the exchange's value (logs9 formula)
    assert abs(e._taker_room("TSLA", "bid", None) - (85 - v)) < 1e-9
    assert abs(e._taker_room("TSLA", "ask", None) - (85 + v)) < 1e-9
    assert e._taker_room("MU", "bid", None) == float("inf")


def test_guarded_taker_caps_positions_and_only_reduces_after_breach():
    e = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR", taker_position_cap=50)
    e._pc = {"MU": 35, "PLTR": -20}
    now = 1_000_000_000
    open_orders = {}
    e._ex = NS(hedged_breach_count=0, sim_time_ns=lambda: now, get_positions=lambda: e._pc,
               get_outstanding_orders=lambda inst: open_orders.get(inst, {}))
    assert e.modules[0].stocks_arg == ("MU", "PLTR")
    assert e._taker_trial_room("MU", "bid") == 15
    assert e._taker_trial_room("MU", "ask") == 85
    e._ex.hedged_breach_count = 1
    assert e._taker_trial_room("MU", "ask") == 0
    now += e.hedge_wait_ns
    assert e._taker_trial_room("MU", "bid") == 0
    assert e._taker_trial_room("MU", "ask") == 35
    assert e._taker_trial_room("PLTR", "bid") == 20
    assert e._taker_trial_room("RDDT", "bid") == 0
    open_orders["MU"] = {1: NS(side="ask", volume=10)}
    assert e._taker_trial_room("MU", "ask") == 25
    e._taker_ioc_until["MU"] = now + e.hedge_wait_ns
    assert e._taker_trial_room("MU", "ask") == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
