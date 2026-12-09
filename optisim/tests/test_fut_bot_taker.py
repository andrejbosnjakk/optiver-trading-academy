"""fut_bot_taker: futures maker bots (100/150 lots) picked off from the per-order feed, once per order id."""
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from optisim.strategies.fv_engine import FutBotTaker

T = datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)
DEFS = {"ASML_202703_F": NS(instrument_type="STOCK_FUTURE", base_instrument_id="ASML"),
        "ASML_DUAL": NS(instrument_type="STOCK", base_instrument_id=None),
        "ASML": NS(instrument_type="STOCK", base_instrument_id=None)}
F = "ASML_202703_F"


def order(oid, action, volume, side="ask", price=66.7):
    return NS(order_type="limit", action=action, volume=volume, order_id=oid, side=side, price=price, timestamp=T)


def ctx(events, fair=67.0):
    return NS(now=1, order_events=lambda s: events.get(s, []), fv_stock=lambda s: fair, gdelta=lambda s: 0.0,
              w=lambda s: 1.0, tick=lambda s: 0.1)


def taker(**kw):
    t = FutBotTaker(bandit=False, edge=0.10, **kw)
    t.setup(DEFS)
    return t


def test_futures_only_by_default():
    assert taker().stocks == [F]
    assert taker(duals=True).stocks == [F, "ASML_DUAL"]


def test_bot_order_below_fair_is_bought_at_its_price_for_the_remainder():
    t = taker()
    opps = t.opportunities(ctx({F: [order(1, "new", 150), order(1, "partialFill", 45)]}))
    assert [(o.instrument, o.side, o.price, o.size) for o in opps] == [(F, "bid", 66.7, 45)]
    assert abs(opps[0].edge - 0.3) < 1e-9


def test_other_sizes_near_fair_and_gone_orders_are_ignored():
    t = taker()
    events = {F: [order(2, "new", 625), order(3, "new", 100, price=66.95), order(4, "new", 100),
                  order(4, "cancelled", 0)]}
    assert t.opportunities(ctx(events)) == []


def test_once_per_order_id():
    t = taker()
    o = t.opportunities(ctx({F: [order(5, "new", 100)]}))[0]
    t.on_sent(99, o, o.size, 1)
    assert t.opportunities(ctx({})) == []
