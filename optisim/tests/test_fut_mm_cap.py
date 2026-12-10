from collections import defaultdict
from types import SimpleNamespace as NS

from optisim.strategies.fv_engine import FVEngine

FUTS = ["ASML_202703_F", "ASML_202706_F", "ASML_202709_F"]


def eng(pos, resting=None, pos_cap=55, sum_cap=150):
    e = NS(fut_mm_pos_cap=pos_cap, fut_mm_sum_cap=sum_cap, groups={"ASML": (["ASML"], FUTS + ["ASML_DUAL"])},
           stats=defaultdict(lambda: defaultdict(float)), _positions=lambda: pos)
    ex = NS(get_outstanding_orders=lambda f: (resting or {}).get(f, {}))
    return lambda inst, side: FVEngine._fut_mm_cap(e, ex, inst, side)


def test_per_future_cap():
    cap = eng({FUTS[0]: 40})
    assert cap(FUTS[0], "bid") == 15 and cap(FUTS[0], "ask") == 95
    assert eng({FUTS[0]: 60})(FUTS[0], "bid") == 0


def test_sum_cap_counts_positions_and_other_resting_quotes():
    pos = {FUTS[0]: 50, FUTS[1]: 50, FUTS[2]: 20}
    rest = {FUTS[1]: {1: NS(side="bid", volume=5)}, FUTS[0]: {2: NS(side="ask", volume=50)}}
    cap = eng(pos, rest)
    assert cap(FUTS[2], "bid") == 150 - 120 - 5
    assert cap(FUTS[2], "ask") == 75          # per future 55 + 20; sum 150 + 120 - 50 = 220


def test_off_and_not_a_future():
    assert eng({FUTS[0]: 200}, pos_cap=0, sum_cap=0)(FUTS[0], "bid") == 10 ** 9
    assert eng({})("ASML_DUAL", "bid") is None and eng({})("ASML", "bid") is None
