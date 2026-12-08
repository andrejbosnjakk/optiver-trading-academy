import asyncio
import threading
from types import SimpleNamespace as NS

import pytest

from optisim.live.guard import Guard, SafeExchange
from optisim.strategies.fv_engine import FVEngine, TAKER_CAP_NS


def market(mid):
    return NS(bids=[NS(price=mid - .01)], asks=[NS(price=mid + .01)])


def exchange_stub():
    ex = NS(now=1_000_000_000, positions={}, working={}, trades={}, reports=[], events=[])
    defs = {s: NS(instrument_type="STOCK", tick_size=.01) for s in ("MU", "UBER", "SAP", "SNDK", "PLTR")}
    books = {"MU": market(80), "UBER": market(40), "SNDK": market(50)}
    ex.get_instruments = lambda: defs
    ex.get_positions = lambda: ex.positions.copy()
    ex.get_outstanding_orders = lambda stock: ex.working.get(stock, {})
    ex.hedged_reports_since = lambda index: ex.reports[index:]
    ex.log_taker_recovery = lambda *event: ex.events.append(event)
    ex.taker_execution_snapshot = lambda stocks, trades: (
        ex.now, ex.get_positions(), {s: ex.get_outstanding_orders(s) for s in stocks}, books, ex.trades if trades else {}
    )
    return ex


def setup(ex, stocks, **kwargs):
    engine = FVEngine(modules="bot625_taker", taker_stocks=stocks, taker_position_cap=90, **kwargs)
    engine._ex = ex
    engine._setup(ex)
    return engine


def test_live_sap_and_sndk_require_distinct_explicit_opt_ins():
    ex = exchange_stub()
    with pytest.raises(ValueError, match="own opt-ins"):
        setup(ex, "MU,UBER,SAP")
    with pytest.raises(ValueError, match="own opt-ins"):
        setup(ex, "MU,UBER,SNDK", allow_live_sap_taker=True)
    with pytest.raises(ValueError, match="from 1 to 45"):
        setup(ex, "MU,UBER,SNDK", taker_sndk_cap=46)
    engine = setup(ex, "MU,UBER,SAP,SNDK", allow_live_sap_taker=True, taker_sndk_cap=45)
    assert engine._mods["bot625_taker"].stocks == ["MU", "UBER", "SAP", "SNDK"]
    assert engine._taker_risk_stocks == ("SNDK",)


def test_mu_uber_counts_pending_on_both_sides_and_requires_fresh_expiry(monkeypatch):
    ex = exchange_stub()
    ex.positions.update(MU=70, UBER=20)
    engine = setup(ex, "MU,UBER", mu_uber_shared_cap=True)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    deadline = ex.now + engine.hedge_wait_ns
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 16
    engine._taker_pending.reserve("MU", "bid", 10, 123, deadline)
    engine._taker_pending.reserve("UBER", "ask", 8, 456, deadline)
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 6
    assert engine._taker_trial_room("UBER", "bid", refresh_risk=True) == 17
    ex.positions["MU"] += 4
    ex.trades = {"MU": [NS(order_id=123, volume=4)]}
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 6
    # Expiry cannot be inferred from the strategy clock when the snapshot is still old.
    original = ex.taker_execution_snapshot
    ex.taker_execution_snapshot = lambda *args: (deadline - 1, *original(*args)[1:])
    ex.now = deadline
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 6
    ex.taker_execution_snapshot = original
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 12
    assert [name for name, _ in ex.events] == ["taker_ioc_expired", "taker_ioc_expired"]
    ex.taker_execution_snapshot = lambda *args: None
    assert engine._taker_trial_room("MU", "ask", refresh_risk=True) == 0


def test_joint_room_cannot_override_pending_inclusive_individual_cap(monkeypatch):
    ex = exchange_stub()
    ex.positions.update(MU=85, UBER=-70)
    engine = setup(ex, "MU,UBER", mu_uber_shared_cap=True)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 5
    deadline = ex.now + engine.hedge_wait_ns
    engine._taker_pending.reserve("MU", "bid", 5, 1, deadline)
    engine._taker_pending.reserve("MU", "bid", 5, 2, deadline)
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 0
    assert engine._taker_trial_room("MU", "ask", refresh_risk=True) > 0


@pytest.mark.parametrize("reported", ["PLTR", "SNDK"])
def test_relevant_notice_temporarily_halves_sndk_only(monkeypatch, reported):
    ex = exchange_stub()
    engine = setup(ex, "SNDK,MU", taker_sndk_cap=45)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    assert engine._taker_trial_room("SNDK", "bid") == 45
    ex.reports.append((ex.now, frozenset({reported})))
    assert engine._taker_trial_room("SNDK", "bid") == 0
    ex.now += engine.hedge_wait_ns
    assert engine._taker_trial_room("SNDK", "bid") == 22
    assert engine._taker_trial_room("MU", "bid") == 90
    ex.positions["SNDK"] = 30
    engine._taker_pending.reserve("SNDK", "ask", 7, 17, ex.now + engine.hedge_wait_ns)
    assert engine._taker_trial_room("SNDK", "bid", refresh_risk=True) == 0
    assert engine._taker_trial_room("SNDK", "ask", refresh_risk=True) == 23
    ex.now += TAKER_CAP_NS
    assert engine._taker_trial_room("SNDK", "bid", refresh_risk=True) == 15


def test_execution_snapshot_getters_run_on_the_execution_loop(tmp_path):
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    thread = threading.Thread(target=loop.run_forever)
    loop.call_soon(ready.set)
    thread.start()
    assert ready.wait(1)
    reads = []

    def checked(value):
        assert threading.get_ident() == thread.ident
        reads.append(value)
        return value

    ex = NS(_wrapper=NS(get_loop=lambda: loop), is_connected=lambda: True,
            get_positions=lambda: checked({"MU": 1}),
            get_outstanding_orders=lambda stock: checked({}),
            get_last_price_book=lambda stock: checked(None),
            get_trade_history=lambda stock: checked([NS(order_id=1, volume=1)]))
    guard = Guard(NS(), log_dir=tmp_path)
    try:
        _, positions, _, _, trades = SafeExchange(ex, guard).taker_execution_snapshot(("MU",), True)
        assert positions == {"MU": 1} and trades["MU"][0].volume == 1 and len(reads) == 4
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()


def test_replied_ioc_releases_its_remainder_after_the_fence(monkeypatch):
    ex = exchange_stub()
    ex.positions.update(MU=70, UBER=20)
    engine = setup(ex, "MU,UBER", mu_uber_shared_cap=True)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    deadline = ex.now + engine.hedge_wait_ns
    pending = engine._taker_pending
    pending.reserve("MU", "bid", 10, 123, deadline, replied_ns=ex.now, sent_ns=ex.now - 3_000_000)
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 6      # inside the fence: still held
    ex.now += pending.fence_ns
    ex.positions["MU"] += 4                                                    # 4 of 10 filled
    ex.trades = {"MU": [NS(order_id=123, volume=4)]}
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 12     # remainder released, no expiry
    assert not pending.orders and pending.resolution_ns == [pending.fence_ns + 3_000_000]
    assert [name for name, _ in ex.events] == []
    # a fill after release: logged, and the fence doubles
    ex.now += 1_000_000
    ex.trades = {"MU": [NS(order_id=123, volume=4), NS(order_id=123, volume=2)]}
    engine._taker_trial_room("MU", "bid", refresh_risk=True)
    assert pending.late_fills == 1 and pending.fence_ns >= 10_000_000
    assert [name for name, _ in ex.events] == ["taker_ioc_late_fill"]


def test_unanswered_ioc_keeps_the_deadline(monkeypatch):
    ex = exchange_stub()
    ex.positions.update(MU=70)
    engine = setup(ex, "MU,UBER", mu_uber_shared_cap=True)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    engine._taker_pending.reserve("MU", "bid", 10, None, ex.now + engine.hedge_wait_ns, replied_ns=None)
    ex.now += 50_000_000
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 10     # cap 90 - 70 - 10 still held
    ex.now += engine.hedge_wait_ns
    assert engine._taker_trial_room("MU", "bid", refresh_risk=True) == 20
    assert [name for name, _ in ex.events] == ["taker_ioc_expired"]


def test_pltr_sndk_shared_limit_replaces_the_sndk_caps(monkeypatch):
    ex = exchange_stub()
    ex.positions.update(PLTR=60, SNDK=20)
    books = {"MU": market(80), "UBER": market(40), "SNDK": market(43), "PLTR": market(45.8)}
    ex.taker_execution_snapshot = lambda stocks, trades: (
        ex.now, ex.get_positions(), {s: ex.get_outstanding_orders(s) for s in stocks}, books, ex.trades if trades else {})
    engine = setup(ex, "MU,UBER,PLTR,SNDK", mu_uber_shared_cap=True, pltr_sndk_shared_cap=True)
    monkeypatch.setattr("optisim.strategies.fv_engine.time.time_ns", lambda: ex.now)
    w = 1.0974 * 43 / 45.8
    value = 60 + w * 20
    assert engine._taker_trial_room("PLTR", "bid", refresh_risk=True) == int(95 - value)
    assert engine._taker_trial_room("SNDK", "bid", refresh_risk=True) == int((95 - value) / w)
    assert engine._taker_trial_room("SNDK", "ask", refresh_risk=True) == 90 + 20     # SNDK's own cap binds
    # a PLTR notice caps PLTR only; no precautionary SNDK cap
    ex.reports.append((ex.now, frozenset({"PLTR"})))
    engine._taker_trial_room("PLTR", "bid")
    assert "SNDK" not in engine._taker_cap_until and "PLTR" in engine._taker_cap_until
