"""Exchange risk-limit handling (logs9): the guard records limit-checker notifications; the taker caps index
constituents by the exchange's hedged delta (position + weight/divisor * 0.0625 * ETF position)."""
import logging
import os
import tempfile
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

from optisim.live.guard import Guard, SafeExchange
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import FVEngine, Opp, TAKER_CAP_NS, TAKER_REPEAT_NS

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
    stamp, reported = SafeExchange(g.exchange, g).hedged_reports_since(0)[0]
    assert stamp > 0 and reported == frozenset({"TSLA", "NVDA"})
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


def test_guarded_taker_settlement_overcap_and_expiry():
    e = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR", taker_position_cap=50)
    e._pc = {"MU": 35, "PLTR": -20}
    now = 1_000_000_000
    open_orders = {}
    reports = []
    events = []
    e.defs = {"MU": None, "PLTR": None}
    e._mods = {"bot625_taker": NS(stocks=("MU", "PLTR"))}
    e._ex = NS(hedged_reports_since=lambda index: reports[index:],
               log_taker_recovery=lambda *event: events.append(event), sim_time_ns=lambda: now, get_positions=lambda: e._pc,
               get_outstanding_orders=lambda inst: open_orders.get(inst, {}))
    assert e.modules[0].stocks_arg == ("MU", "PLTR")
    assert e._taker_trial_room("MU", "bid") == 15
    assert e._taker_trial_room("MU", "ask") == 85
    reports.append((now, frozenset({"MU"})))
    assert e._taker_trial_room("MU", "ask") == 0
    now += e.hedge_wait_ns
    settle = now
    assert e._taker_trial_room("MU", "bid") == 10
    assert e._taker_trial_room("PLTR", "bid") == 70
    e._pc["MU"] = 48
    open_orders["MU"] = {1: NS(side="ask", volume=10)}
    assert e._taker_trial_room("MU", "bid") == 0
    assert e._taker_trial_room("MU", "ask") == 38
    e._taker_ioc_until["MU"] = now + e.hedge_wait_ns
    assert e._taker_trial_room("MU", "ask") == 0
    now += e.hedge_wait_ns
    assert e._taker_trial_room("MU", "bid") == 0
    assert e._taker_trial_room("MU", "ask") == 38
    e._taker_ioc_until["PLTR"] = now + e.hedge_wait_ns
    assert e._taker_trial_room("PLTR", "bid") == 70
    now = settle + TAKER_CAP_NS - 1
    assert e._taker_trial_room("MU", "bid") == 0
    now += 1
    assert e._taker_trial_room("MU", "bid") == 2
    assert [event for event, _ in events] == ["taker_cooldown", "taker_cap", "taker_resume", "taker_cap_released"]


def test_coalesced_notices_extend_only_repeated_symbol_and_asml_is_settlement_only():
    e = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR,RDDT", taker_position_cap=90)
    e._mods = {"bot625_taker": NS(stocks=("MU", "PLTR", "RDDT"))}
    e.defs = dict.fromkeys(("MU", "PLTR", "RDDT", "ASML", "NVDA"))
    e._pc = {}
    now = 1_000_000_000
    g = Guard(e, log_dir=tempfile.mkdtemp())
    g.exchange = NS(get_positions=lambda: e._pc, get_outstanding_orders=lambda inst: {},
                    sim_time_ns=lambda: now)
    e._ex = SafeExchange(g.exchange, g)
    logger = logging.getLogger("optibook")
    logger.setLevel(logging.INFO)
    logger.info("%s", MSG.replace("TSLA", "MU"))
    logger.info("%s", MSG.replace("TSLA", "PLTR"))
    asml = MSG.replace("TSLA", "ASML")
    logger.info("%s", asml + "\n[per_instrument]\ninstrument=RDDT limit_name=delta limit_value=100, your_value=105")
    assert e._ex.hedged_reports_since(0)[-1] == (now, frozenset({"ASML", "NVDA"}))
    assert e._taker_trial_room("RDDT", "ask") == 0
    assert set(e._taker_cap_until) == {"MU", "PLTR"}
    now += e.hedge_wait_ns - 1
    logger.info("%s", MSG.replace("TSLA", "MU"))
    logger.info("%s", asml)
    assert e._taker_trial_room("RDDT", "ask") == 0
    now += e.hedge_wait_ns
    assert e._taker_trial_room("RDDT", "bid") == 90
    assert e._taker_trial_room("MU", "bid") == e._taker_trial_room("PLTR", "bid") == 45
    now += TAKER_CAP_NS
    assert e._taker_trial_room("PLTR", "bid") == 90
    assert e._taker_trial_room("MU", "bid") == 45
    now += TAKER_REPEAT_NS - TAKER_CAP_NS
    assert e._taker_trial_room("MU", "bid") == 90
    log = list(pd.read_csv(os.path.join(g.log_dir, "events.csv")).event)
    assert log.count("taker_resume") == 1 and log.count("taker_notice") == log.count("taker_cap_released") == 2


def test_unknown_notices_have_bounded_global_backoff():
    e = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR", taker_position_cap=90)
    e.defs = dict.fromkeys(("MU", "PLTR"))
    e._mods = {"bot625_taker": NS(stocks=("MU", "PLTR"))}
    now = 1_000_000_000
    reports = [(now, frozenset())]
    e._ex = NS(hedged_reports_since=lambda index: reports[index:], log_taker_recovery=lambda *args: None,
               sim_time_ns=lambda: now, get_positions=lambda: {},
               get_outstanding_orders=lambda inst: {1: NS(side="bid", volume=5)} if inst == "MU" else {})
    assert e._taker_trial_room("MU", "bid") == 0
    now += e.hedge_wait_ns
    assert e._taker_trial_room("MU", "bid") == 40
    now += 1_000_000_000
    reports.append((now, frozenset({"UNKNOWN"})))
    assert e._taker_trial_room("PLTR", "bid") == 0
    now += e.hedge_wait_ns + TAKER_REPEAT_NS - 1
    assert e._taker_trial_room("PLTR", "bid") == 45
    now += 1
    assert e._taker_trial_room("PLTR", "bid") == 90
    # A notice more than 30s after the prior one gets a fresh 5s cap.
    reports.append((now, frozenset()))
    assert e._taker_trial_room("PLTR", "bid") == 0
    now += e.hedge_wait_ns + TAKER_CAP_NS
    assert e._taker_trial_room("PLTR", "bid") == 90


def test_guarded_taker_blocks_mid_pass_notice_then_resumes_and_restores_mu():
    events = {"instruments": ["MU", "PLTR"]}
    columns = ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc")
    rows = [(1_000_000_000, inst, 2 * inst + side + 1, 4999 + 2 * side, 200, side, 0, False)
            for inst in range(2) for side in range(2)]
    events.update(zip(columns, map(np.array, zip(*rows)), strict=True))
    exchange = SimExchange(events)
    exchange._advance_to(exchange.sim_time_ns())
    engine = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR", taker_position_cap=90, position_limit=95)
    guard = Guard(engine, max_pos=100, log_dir=tempfile.mkdtemp())
    guard.on_tick(exchange)
    taker = engine.modules[0]
    opps = [Opp(taker.name, inst, "bid", 50.01, 90, .09) for inst in ("MU", "PLTR")]
    for opp in opps:
        opp.meta = {"best": 50.01, "fair": 50.1, "x": .05, "vol": 90}
    taker.opportunities = lambda ctx: opps
    logger = logging.getLogger("optibook")
    logger.setLevel(logging.INFO)
    trial_room = engine._taker_trial_room

    def room_then_notice(inst, side):
        size = trial_room(inst, side)
        engine._taker_trial_room = trial_room
        logger.info("%s", MSG.replace("TSLA", "MU"))
        return size

    engine._taker_trial_room = room_then_notice
    guard.on_tick(exchange)
    assert not exchange.actions_log
    exchange._now += engine.hedge_wait_ns - 1
    guard.on_tick(exchange)
    assert not exchange.actions_log
    exchange._now += 1
    guard.on_tick(exchange)
    assert guard.kill_reason is None
    assert exchange.get_positions() == {"MU": 45, "PLTR": 90}
    exchange._now = engine._taker_cap_until["MU"]
    guard.on_tick(exchange)
    assert exchange.get_positions() == {"MU": 90, "PLTR": 90}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
