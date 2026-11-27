"""Instrument definitions for the sim's get_instruments().

If instruments.json exists in the project root (written in the cloud by live/dump_instruments.py
from the real get_instruments()), it is used. Otherwise definitions are derived from the
instrument names and the course notebook's example output:
  * stocks and X_DUAL: tick 0.01, instrument_group = the stock
  * X_YYYYMM_F, OB5X_YYYYMM_F, OB5X_ETF, options X_YYYYMM_KKK[C|P]: tick 0.1
  * expiries 2027-03-19 / 06-18 / 09-17 12:00 UTC, interest rate 0.03
  * OB5X_ETF = 2.5 + 0.25 * OB5X, OB5X = sum(w_i * S_i) / 1000
The OB5X weights below are ESTIMATED by regressing the OB5X_202703_F-implied index on the five
stocks over 25-26 Nov (residual 0.3 index points). Replace them with the real ones.
"""
import json
import re
from datetime import datetime
from pathlib import Path

from .common_types import Instrument, InstrumentType, OptionKind

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS_FILE = ROOT / "instruments.json"

EXPIRIES = {"202703": datetime(2027, 3, 19, 12), "202706": datetime(2027, 6, 18, 12),
            "202709": datetime(2027, 9, 17, 12)}
INTEREST_RATE = 0.03
INDEX = "OB5X"
INDEX_DIVISOR = 1000.0
ESTIMATED_WEIGHTS = {"AAPL": 119.27, "ASML": 933.31, "NVDA": 912.14, "SAP": 170.06, "TSLA": 2171.23}
ETF_CASH_COMP, ETF_MULTIPLIER = 2.5, 0.25

_FUT = re.compile(r"^([A-Z0-9]+)_(\d{6})_F$")
_OPT = re.compile(r"^([A-Z0-9]+)_(\d{6})_(\d{3})([CP])$")


def _from_name(name):
    index_kw = dict(index_id=INDEX, index_constituents=dict(ESTIMATED_WEIGHTS), index_divisor=INDEX_DIVISOR)
    m = _FUT.match(name)
    if m:
        base, ym = m.groups()
        if base == INDEX:
            return Instrument(name, 0.1, InstrumentType.INDEX_FUTURE, expiry=EXPIRIES[ym],
                              interest_rate=INTEREST_RATE, instrument_group=INDEX, **index_kw)
        return Instrument(name, 0.1, InstrumentType.STOCK_FUTURE, expiry=EXPIRIES[ym], base_instrument_id=base,
                          interest_rate=INTEREST_RATE, instrument_group=base)
    m = _OPT.match(name)
    if m:
        base, ym, k, cp = m.groups()
        kind = OptionKind.CALL if cp == "C" else OptionKind.PUT
        if base == INDEX:
            return Instrument(name, 0.1, InstrumentType.INDEX_OPTION, expiry=EXPIRIES[ym], option_kind=kind,
                              strike=float(k), interest_rate=INTEREST_RATE, instrument_group=INDEX, **index_kw)
        return Instrument(name, 0.1, InstrumentType.STOCK_OPTION, expiry=EXPIRIES[ym], option_kind=kind,
                          strike=float(k), base_instrument_id=base, interest_rate=INTEREST_RATE,
                          instrument_group=base)
    if name == f"{INDEX}_ETF":
        return Instrument(name, 0.1, InstrumentType.INDEX_TRACKING_ETF, etf_cash_comp=ETF_CASH_COMP,
                          etf_multiplier=ETF_MULTIPLIER, instrument_group=INDEX, **index_kw)
    group = name[:-5] if name.endswith("_DUAL") else name
    return Instrument(name, 0.01, InstrumentType.STOCK, instrument_group=group)


def _from_json(d):
    d = dict(d)
    iid, tick = d.pop("instrument_id"), d.pop("tick_size")
    for k in ("price_change_limit", "price_limit", "paused", "expired", "expiration_value", "parameters"):
        d.pop(k, None)
    return Instrument.from_dict(iid, tick, None, d)


def definitions(names):
    """name -> Instrument for the given instrument ids."""
    real = {}
    if DEFINITIONS_FILE.exists():
        real = {k: _from_json(v) for k, v in json.loads(DEFINITIONS_FILE.read_text()).items()}
    return {n: real.get(n) or _from_name(n) for n in names}


def weights_source():
    return "instruments.json" if DEFINITIONS_FILE.exists() else "ESTIMATED (regression)"
