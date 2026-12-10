"""stock_mm: inside quotes never closer than the floor to the skewed fair, never through the other side."""
from types import SimpleNamespace as NS

from optisim.strategies.fv_engine import StockMM


def ctx(bid, ask, pos=0, orders=None):
    books = {"bid": None if bid is None else (bid, 100), "ask": None if ask is None else (ask, 100)}
    return NS(now=0, tick=lambda i: .01, pos={"MU": pos}, fv=lambda i: 80.0, orders={"MU": orders or {}},
              best=lambda i, side, exclude_own=False: books[side], in_group=lambda i: False)


def mm(**kw):
    m = StockMM(stocks="MU", **kw)
    m.setup({"MU": NS(instrument_type="STOCK")})
    return m


def quotes(m, c):
    return {o.side: (o.price, o.size) for o in m.opportunities(c)}


def test_improves_the_inside_but_keeps_the_floor():
    assert quotes(mm(), ctx(79.90, 80.10)) == {"bid": (79.91, 95), "ask": (80.09, 95)}
    assert quotes(mm(), ctx(79.98, 80.02)) == {"bid": (79.97, 95), "ask": (80.03, 95)}   # floor 0.03


def test_never_crosses_the_other_side():
    m = mm(floor=0.0)
    m.floor["MU"] = 0.0
    q = quotes(m, ctx(79.99, 80.00))
    assert q["bid"][0] < 80.00 and q["ask"][0] > 79.99


def test_inventory_skew_shifts_both_quotes():
    q = quotes(mm(), ctx(79.98, 80.02, pos=95))     # long 95: ref 0.04 lower
    assert q == {"bid": (79.93, 95), "ask": (80.01, 95)}


def test_blocked_side_is_not_quoted():
    m = mm()
    m.blocked = lambda i, side: side == "bid"
    assert set(quotes(m, ctx(79.90, 80.10))) == {"ask"}


def test_requote_only_when_worse_than_best_or_fair_moved_half_a_floor_or_filled():
    m = mm()
    c = ctx(79.90, 80.10)
    assert quotes(m, c)["bid"] == (79.91, 95)
    ours = {1: NS(side="bid", price=79.91, volume=95)}
    m.quote_ids = {1}
    c = ctx(79.90, 80.10, orders=ours)
    c.fv = lambda i: 80.01                      # fair +0.01 < floor / 2: keep
    assert quotes(m, c)["bid"][0] == 79.91
    c.best = lambda i, side, exclude_own=False: {"bid": (79.92, 100), "ask": (80.10, 100)}[side]
    assert quotes(m, c)["bid"][0] == 79.93      # someone 1 tick better: requote
    ours[1].price = 79.93
    c = ctx(79.90, 80.10, orders=ours)
    assert quotes(m, c)["bid"][0] == 79.93      # target 79.91 differs, fair back 0.01 only: keep
    m.record_fill(0, "MU", 5, 79.93)
    assert quotes(m, c)["bid"][0] == 79.91      # after a fill: requote


def test_live25_mode_requotes_when_someone_joins_and_uses_skew_002():
    m = mm(inv_skew=0.02, strict=False)
    assert quotes(m, ctx(79.98, 80.02, pos=95)) == {"bid": (79.95, 95), "ask": (80.01, 95)}
    m = mm(strict=False)
    quotes(m, ctx(79.90, 80.10))
    ours = {1: NS(side="bid", price=79.91, volume=95)}
    m.quote_ids = {1}
    c = ctx(79.90, 80.10, orders=ours)
    c.best = lambda i, side, exclude_own=False: {"bid": (79.91, 100), "ask": (80.10, 100)}[side]
    assert quotes(m, c)["bid"][0] == 79.92      # someone joined our price: live25 requotes (live26 keeps)
