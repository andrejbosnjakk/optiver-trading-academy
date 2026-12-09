"""per_underlying_hedged for index stocks: own + w x (0.0625 ETF + 0.25 OB5X futures + 0.25 delta OB5X options)."""
from types import SimpleNamespace as NS

import pytest

from optisim.strategies.fv_engine import _HedgedExposure, HEDGED_LIMIT

W = 2.2453889
DEFS = {"TSLA": NS(instrument_type="STOCK"), "NVDA": NS(instrument_type="STOCK"),
        "OB5X_ETF": NS(instrument_type="INDEX_TRACKING_ETF"),
        "OB5X_202703_F": NS(instrument_type="INDEX_FUTURE"),
        "OB5X_202703_080C": NS(instrument_type="INDEX_OPTION", index_id="OB5X"),
        "OB5X_202703_120P": NS(instrument_type="INDEX_OPTION", index_id="OB5X")}
DELTA = {"OB5X_202703_080C": 0.96, "OB5X_202703_120P": -0.7}


def exposure(pos):
    ex = NS(get_positions=lambda: pos, get_outstanding_orders=lambda inst: {})
    engine = NS(_ex=ex, defs=DEFS, _quotes={}, _quote_left={}, _index_option_delta=DELTA.get)
    return _HedgedExposure(engine)


def test_live22_notice_level():
    # 10:45:44 TSLA notice: -111.1 with options -42 080C ...; here only the legs this test defines
    pos = {"TSLA": -76, "OB5X_ETF": -95, "OB5X_202703_F": 93, "OB5X_202703_080C": -42, "OB5X_202703_120P": -6}
    e = exposure(pos)
    v = -76 + W * (0.0625 * -95 + 0.25 * 93 + 0.25 * (0.96 * -42 + -0.7 * -6))
    assert e.low["TSLA"] == pytest.approx(v) and e.high["TSLA"] == pytest.approx(v)


def test_future_and_put_rooms():
    e = exposure({"TSLA": 80})
    assert e.room("OB5X_202703_F", "bid", 100) == int((HEDGED_LIMIT - 80) / (W * 0.25))
    assert e.room("OB5X_202703_F", "ask", 100) == 100
    # selling a put adds positive TSLA delta, buying one reduces it
    assert e.room("OB5X_202703_120P", "ask", 100) == int((HEDGED_LIMIT - 80) / (W * 0.25 * 0.7))
    assert e.room("OB5X_202703_120P", "bid", 100) == 100
    e.reserve("OB5X_202703_120P", "ask", 5)
    assert e.high["TSLA"] == pytest.approx(80 + 5 * W * 0.25 * 0.7) and e.low["TSLA"] == 80
