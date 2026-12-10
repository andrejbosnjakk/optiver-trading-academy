"""live29 stock_mm queue-holding rules (stock_mm_queue=true): edge vs the skewed fair, floor 0.03, tick 0.01."""
from types import SimpleNamespace as NS

from optisim.strategies.fv_engine import StockMM


def ctx(fair, bid, ask, orders, pos=0):
    books = {"bid": None if bid is None else (bid, 100), "ask": None if ask is None else (ask, 100)}
    return NS(now=0, tick=lambda i: .01, pos={"MU": pos}, fv=lambda i: fair, orders={"MU": orders},
              best=lambda i, side, exclude_own=False: books[side], in_group=lambda i: False)


def mm(ours):
    m = StockMM(stocks="MU", inv_skew=0.02, max_req_per_s=8, strict=False)
    m.queue = True
    m.setup({"MU": NS(instrument_type="STOCK")})
    m.quote_ids = set(ours)
    return m


def q(m, c):
    return {o.side: o.price for o in m.opportunities(c)}


ASK = {1: NS(order_id=1, side="ask", price=80.03, volume=95)}
BID = {2: NS(order_id=2, side="bid", price=79.97, volume=95)}


def test_keep_band_ignores_fair_moves_and_joiners():
    # resting at fair 80 +- 0.03; fair moves to 79.985 / 80.015 (edges 0.045 / 0.045, inside 1 tick..floor+2 ticks)
    for fair in (79.985, 80.0, 80.015, 79.99):
        m = mm({1, 2})
        assert q(m, ctx(fair, 79.97, 80.03, {**ASK, **BID})) == {"bid": 79.97, "ask": 80.03}   # unchanged price
    m = mm({1})
    assert q(m, ctx(80.0, 79.90, 80.03, dict(ASK)))["ask"] == 80.03     # someone joins our price: keep (rule 4)
    m = mm({1})
    assert q(m, ctx(80.0, 79.90, 80.02, dict(ASK)))["ask"] == 80.03     # someone better, edge 0.03 <= 0.05: keep


def test_danger_pulls_below_one_tick():
    m = mm({1})
    assert "ask" not in q(m, ctx(80.025, 79.90, 80.10, dict(ASK)))      # edge 0.005 < 0.01: no quote = pull
    assert m.danger["MU"] == 1
    q(m, ctx(80.025, 79.90, 80.10, dict(ASK)))
    assert m.danger["MU"] == 1                                          # counted once per order
    m = mm({1})
    assert "ask" not in q(m, ctx(80.0, 79.90, 80.10, dict(ASK), pos=-95 * 3))  # short: skew lifts ref 0.06


def test_move_only_when_wide_and_not_best():
    m = mm({1})
    # fair fell to 79.97: edge 0.06 > 0.05; best other ask 80.02 is better than ours -> 80.01 (edge 0.04 >= floor)
    assert q(m, ctx(79.97, 79.90, 80.02, dict(ASK)))["ask"] == 80.01
    m = mm({1})
    assert q(m, ctx(79.97, 79.90, 80.05, dict(ASK)))["ask"] == 80.03    # wide but we are the best: keep
    m = mm({1})
    assert q(m, ctx(79.97, 79.90, None, dict(ASK)))["ask"] == 80.03     # nobody else: keep


def test_new_quote_uses_target():
    m = mm(set())
    assert q(m, ctx(80.0, 79.90, 80.10, {})) == {"bid": 79.91, "ask": 80.09}


def test_partial_fill_adds_a_second_order_and_keeps_the_first():
    from optisim.strategies.fv_engine import FVEngine, Opp
    from optisim.tests.test_prepos import exchange_stub
    ex = exchange_stub()
    ex.amend_order = lambda s, *, order_id, volume: (ex.working[s][order_id].__dict__.update(volume=volume),
                                                     ex.log.append(("amend", s, order_id, volume)), NS(success=True))[2]
    e = FVEngine(modules="bot625_taker,stock_mm", taker_stocks="MU,UBER", taker_position_cap=90, position_limit=95, max_actions_per_s=22, stock_mm_queue=True,
                 stock_mm_stocks="MU", stock_mm_req_per_s=8, stock_mm_strict=False)
    e._ex = ex
    e._setup(ex)
    opp = lambda px: Opp("stock_mm", "MU", "ask", px, 95, px - 80.0, [], "quote", band=False)

    def run(px):
        ex.now += 1_000_000_000
        e._hedged_exposure = None
        e._pc = None
        e._maintain_quotes(ex, NS(now=ex.now), [opp(px)])
    run(80.03)
    first = e._quotes[("MU", "ask")]
    full = ex.log[-1][4]
    assert ex.log[-1][:4] == ("insert", "MU", "ask", 80.03) and full > 40
    ex.working["MU"][first].volume = full - 40       # partial fill of 40; our bid then buys 40 back: room returns
    ex.positions["MU"] = 0
    e._quote_left[first] -= 40                       # what the engine's fill processing does
    n = len(ex.log)
    run(80.03)
    assert len(ex.log[n:]) == 1 and ex.log[n][:4] == ("insert", "MU", "ask", 80.03)   # a second order;
    assert ex.working["MU"][first].volume == full - 40                               # the first is untouched
    assert e._quotes[("MU", "ask")] == first and ("MU", "ask") in e._smm_extra
    n = len(ex.log)
    run(80.03)
    assert ex.log[n:] == []                                         # max 2 orders a side: nothing more
    del ex.working["MU"][first]                                     # the first fills completely
    ex.positions["MU"] = -(full - 40)
    e._quote_left.pop(first, None)
    run(80.03)
    assert e._quotes[("MU", "ask")] != first and ("MU", "ask") not in e._smm_extra   # the second takes over
