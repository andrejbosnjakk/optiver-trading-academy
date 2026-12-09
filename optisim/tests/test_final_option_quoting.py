import json
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from optisim.experiments.options_comp4.quote_replay import RoundExchange
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import Ctx, FVEngine, OptionMM, _OptionGroupRisk
from optisim.tests import test_option_delta

NOW = test_option_delta.NOW


PUT = "ASML_202703_075P"
CALL = "ASML_202703_075C"


def test_signed_option_delta_counts_working_orders_and_hedge_debt():
    weights = {"ASML": ("ASML", 1, False), PUT: ("ASML", -.5, True),
               CALL: ("ASML", .5, True)}
    risk = _OptionGroupRisk(weights, {"ASML": 55}, {(PUT, "ask"): 20}, {"ASML": 10}, 200)
    assert risk.room(CALL, "bid", 50) == 20
    risk.reserve(CALL, "bid", 20)
    assert risk.room(PUT, "ask", 50) == 0
    assert risk.room(CALL, "bid", 20, existing=20) == 20
    assert risk.room(PUT, "bid", 50) == 50


def test_option_gross_cap_reserves_multiple_strikes_and_allows_reducing_orders():
    weights = {PUT: ("ASML", -.1, True), CALL: ("ASML", .1, True)}
    risk = _OptionGroupRisk(weights, {PUT: 85, CALL: -90}, {(CALL, "ask"): 10}, {}, 200)
    assert risk.room(PUT, "bid", 50) == 15
    assert risk.room(PUT, "ask", 50) == 50
    risk.reserve(PUT, "bid", 15)
    assert risk.room(CALL, "ask", 10) == 0


def test_old_option_quote_keeps_priority_until_competitor_is_better(tmp_path):
    score_file = tmp_path / "scores.json"
    score_file.write_text(json.dumps({PUT: [0.8, 0.4, 0.2]}))
    q = OptionMM()
    q.configure_final(score_file, 0.1, 200, 0.5)
    names = ["ASML", PUT]
    ex = SimExchange(dict(instruments=names, ts=[]), latency_ms=0)
    ex._now = NOW
    fixture = test_option_delta.OptionDeltaTests()
    ex._public_book_ns[fixture.set_book(ex, "ASML", 70)] = NOW
    fixture.set_book(ex, PUT, 41)
    q.setup(ex.defs)
    q.valuation.competition = True

    def context(fair, bid, oid=None):
        ctx = Ctx(ex, ex.defs, names, NOW)
        ctx.option_reference = lambda _: 70
        ctx.books[PUT].bids = [SimpleNamespace(price=bid, volume=10)]
        if oid is not None:
            ctx.orders[PUT][oid] = SimpleNamespace(side="bid", price=40.9, volume=15)
            ctx.books[PUT].bids.append(SimpleNamespace(price=40.9, volume=15))
            ctx.books[PUT].bids.sort(key=lambda level: -level.price)
        ctx.pos[PUT] = -15
        mark = {"reference": "ASML", "fair": fair, "tau": 0.25}
        with patch.object(q.valuation, "snapshot", return_value={PUT: mark}):
            return {o.side: o for o in q.opportunities(ctx)}

    initial = context(41.1, 40.8)["bid"]
    assert abs(initial.price - 40.9) < 1e-8 and initial.size == 15
    q.quote_live(1, initial)
    assert abs(context(41.12, 40.8, 1)["bid"].price - 40.9) < 1e-8
    better = context(41.12, 41.0, 1)["bid"]
    assert abs(better.price - 41.0) < 1e-8


def test_final_flag_disables_only_the_option_maker():
    e = FVEngine(modules="option_mm,option_take", option_quote=False)
    assert [m.name for m in e.modules] == ["option_take"]


def test_final_profile_without_a_qualifying_score_preserves_base(tmp_path):
    scores = tmp_path / "scores.json"
    scores.write_text(json.dumps({PUT: [0.499, 0.25, 0.1]}))
    e = FVEngine(modules="option_mm,option_take", option_quote=True, option_scores=scores)
    assert not e.final_options
    assert [m.name for m in e.modules] == ["option_take"]


def test_competition_stock_mark_uses_recognized_fair_with_crossed_raw_book():
    names = ["ASML", PUT]
    ex = SimExchange(dict(instruments=names, ts=[]), latency_ms=0)
    ex._now = NOW
    fixture = test_option_delta.OptionDeltaTests()
    fixture.set_book(ex, "ASML", 70)
    fixture.set_book(ex, PUT, 41)
    marker = OptionMM()
    marker.setup(ex.defs)
    marker.valuation.competition = True
    ctx = Ctx(ex, ex.defs, names, NOW)
    ctx.books["ASML"].bids = [SimpleNamespace(price=75, volume=10)]
    ctx.option_reference = lambda _: 70
    row = marker.valuation.mark(PUT, ctx)
    assert row["spot"] == 70 and row["volatility"] == 3.0


def test_group_replay_keeps_last_valid_delta_when_book_goes_one_sided():
    events = dict(instruments=["ASML", PUT], ts=[], start=NOW, cutoff=NOW + 10**9,
                  seed_orders=np.array([[1, 0, 0, 6990, 500], [2, 0, 1, 7010, 500]]),
                  seed_ticks=np.empty((0, 6), dtype=np.int64), seed_book_times=[NOW, -1])
    ex = RoundExchange(events, 5)
    ex._now = NOW
    last = ex._delta_unit(1)
    assert -.5 < last < 0
    ex.book.update(2, 0)
    assert ex._delta_unit(1) == last
