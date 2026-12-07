from types import SimpleNamespace as NS

from optisim.live.guard import Guard, SafeExchange
from optisim.strategies.fv_engine import FVEngine, Opp


def test_taker_arm_override_preserves_default():
    assert FVEngine(modules="bot625_taker").modules[0].arm_ns == 60_000_000_000
    taker = FVEngine(modules="bot625_taker", taker_arm_after_s=5).modules[0]
    assert taker.arm_ns == 5_000_000_000 and not taker.armed
    assert FVEngine(modules="bot625_taker", taker_arm_after_s=0).modules[0].armed


def test_rolling_reserve_retains_quote_without_two_slots_but_allows_required_cancel(tmp_path):
    now = 1_000_000_000
    ex = NS(sim_time_ns=lambda: now, get_positions=lambda: {},
            get_instruments=lambda: {"F": NS(instrument_type="STOCK_FUTURE")},
            get_outstanding_orders=lambda inst: orders.get(inst, {}))
    guard = Guard(NS(), log_dir=tmp_path)
    safe = SafeExchange(ex, guard)
    e = FVEngine(modules={}, taker_request_reserve=2, position_limit=90)
    e._ex = safe
    e._setup(ex)
    key = "F", "bid"
    e._quotes[key] = 3
    orders = {"F": {3: NS(side="bid", price=100, volume=10)}}
    safe._sent.extend([now - 500_000_000] * 17)
    actions = []
    batch = NS(delete=lambda *a, **k: actions.append("delete"), insert=lambda *a, **k: actions.append("insert"))
    quote = Opp("fut_mm", "F", "bid", 100.1, 10, .1, kind="quote")

    assert safe.rate_available() == 3 and e._routine_quote_room(now)
    e._queue_quotes(safe, NS(), [quote], batch, [])
    assert actions == [] and e._quotes[key] == 3
    orders["F"][3].price = 100.25  # The old bid is now through fair.
    e._queue_quotes(safe, NS(), [quote], batch, [])
    assert actions == ["delete"]
    e._queue_quotes(safe, NS(), [], batch, [])
    assert actions == ["delete", "delete"]


def test_rolling_reserve_does_not_reserve_two_additional_burst_slots(tmp_path):
    now = 1_000_000_000
    ex = NS(sim_time_ns=lambda: now)
    guard = Guard(NS(), log_dir=tmp_path)
    safe = SafeExchange(ex, guard)
    e = FVEngine(modules={}, taker_request_reserve=2)
    e._ex = safe
    safe._sent.extend([now] * 5)
    assert safe.rate_available() == 1 and safe.rolling_rate_available() == 15
    assert e._routine_quote_room(now)
    assert not e._routine_quote_room(now, actions=2)


def test_rolling_reserve_allows_same_price_reduction_when_hedge_room_shrinks(tmp_path):
    now = 1_000_000_000
    defs = {name: NS(instrument_type="STOCK_FUTURE") for name in ("F", "H")}
    orders = {"F": {3: NS(side="ask", price=100, volume=10)}}
    ex = NS(sim_time_ns=lambda: now, get_positions=lambda: {"H": 88}, get_instruments=lambda: defs,
            get_outstanding_orders=lambda inst: orders.get(inst, {}))
    guard = Guard(NS(), log_dir=tmp_path)
    safe = SafeExchange(ex, guard)
    safe._sent.extend([now - 500_000_000] * 18)
    e = FVEngine(modules={}, taker_request_reserve=2, position_limit=90)
    e._ex = safe
    e._setup(ex)
    e._quotes["F", "ask"] = 3
    amendments = []
    batch = NS(amend=lambda inst, **kw: amendments.append((inst, kw["volume"])))
    quote = Opp("fut_mm", "F", "ask", 100, 10, .1, [[("H", 1.0)]], "quote")
    assert not e._routine_quote_room(now)
    e._queue_quotes(safe, NS(), [quote], batch, [])
    assert amendments == [("F", 2)]


def test_taker_prefers_risk_sized_displayed_value_over_touch_edge():
    now = 1_000_000_000
    defs = {stock: NS(instrument_type="STOCK", tick_size=.01) for stock in ("MU", "PLTR")}
    orders = []

    def insert(inst, **order):
        orders.append((inst, order["volume"]))
        return NS(success=True, order_id=1)

    ex = NS(sim_time_ns=lambda: now, get_positions=lambda: {}, get_instruments=lambda: defs,
            poll_new_trades=lambda inst: [], get_last_price_book=lambda inst: ctx.books.get(inst),
            get_outstanding_orders=lambda inst: {}, rate_available=lambda: 1 - len(orders), insert_order=insert)
    e = FVEngine(modules="bot625_taker", taker_stocks="MU,PLTR", taker_position_cap=90, position_limit=95,
                 taker_rank_value=True)
    e._ex = ex
    e._setup(ex)
    mu = Opp("bot625_taker", "MU", "bid", 9.99, 90, .10)
    pltr = Opp("bot625_taker", "PLTR", "bid", 9.95, 90, .05)
    mu.meta = {"fair": 10, "best": 9.90}
    pltr.meta = {"fair": 10, "best": 9.95}
    ctx = NS(books={"MU": NS(asks=[NS(price=9.90, volume=2), NS(price=9.99, volume=88)]),
                    "PLTR": NS(asks=[NS(price=9.95, volume=90)])})
    assert round(e._taker_displayed_value(mu, ctx), 3) == 0.900
    assert round(e._taker_displayed_value(pltr, ctx), 3) == 4.320
    e._takes(ex, ctx, [mu, pltr])
    assert orders == [("PLTR", 90)]


def test_reconnect_reserves_three_and_waits_at_exchange_limit(tmp_path):
    now = 1_000_000_000
    connects = []
    ex = NS(sim_time_ns=lambda: now, get_positions=lambda: {}, connect=lambda: connects.append(now))
    guard = Guard(NS(), max_actions_per_s=22, log_dir=tmp_path)
    guard.safe = SafeExchange(ex, guard)
    guard.safe._sent.extend([now] * 22)
    assert guard._reconnect(ex) is ex
    assert guard.safe.rolling_rate_available(25) == 0 and guard.safe.rate_available() < 0
    assert guard._reconnect(ex) is None and len(connects) == 1
    now += 1_000_000_000
    assert guard._reconnect(ex) is ex and len(connects) == 2


def test_guard_inflight_age_uses_simulated_clock(tmp_path):
    now = 1_000_000_000
    book = NS(bids=[NS(price=99.99)], asks=[NS(price=100.01)])
    ex = NS(sim_time_ns=lambda: now, get_last_price_book=lambda inst: book,
            get_instruments=lambda: {}, get_positions=lambda: {}, get_outstanding_orders=lambda inst: {},
            is_connected=lambda: True, insert_order=lambda inst, **kw: NS(success=True, order_id=7))
    guard = Guard(NS(), log_dir=tmp_path)
    safe = SafeExchange(ex, guard)
    assert safe.insert_order("F", price=100.01, volume=1, side="ask").success
    assert safe._self_trade_error("F", "bid", 100.01)
    now += 301_000_000
    assert safe._self_trade_error("F", "bid", 100.01) is None
