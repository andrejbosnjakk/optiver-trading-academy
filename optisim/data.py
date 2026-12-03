"""Loading the historical feeds into one time-ordered event stream (numpy arrays)."""
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
DATASETS = {
    "lean": ROOT / "lean",          # ASML(+DUAL), SAP(+DUAL), 25 Nov 16:08 - 26 Nov 18:46
    "dump": ROOT / "dump",          # all instruments incl. options, same period
    "fut": ROOT / "fut",            # stocks, duals, futures, ETF, 26 Nov 14:00 - 27 Nov 08:30 (no book before 14:00)
    "combined": ROOT / "combined",  # dump + fut after 18:46: complete books, 25 Nov 16:08 - 27 Nov 08:30
    "comp": ROOT / "comp",          # competition exchange (a different instance), 27 Nov 08:00 - 12:53, all
                                    # instruments; no history before 08:00 -> replay after a warm-up
    "comp2": ROOT / "comp2",        # competition exchange after its 1 Dec restart, 3 Dec 03:49 - 15:49,
                                    # all instruments except options
}
DEFAULT_DATA_DIR = DATASETS["lean"]
ALL_INSTRUMENTS = ["ASML", "ASML_DUAL", "SAP", "SAP_DUAL"]   # the lean set


def data_dir_of(data):
    """A dataset name from DATASETS or a path."""
    return DATASETS.get(str(data), Path(data))


# action codes
NEW, PARTIAL_FILL, FILL, CANCELLED, AMENDED, TRADE = 0, 1, 2, 3, 4, 5
ACTIONS = {"new": NEW, "partialFill": PARTIAL_FILL, "fill": FILL, "cancelled": CANCELLED, "amended": AMENDED}
BID, ASK = 0, 1
SIDES = {"bid": BID, "ask": ASK}
SIDE_NAMES = ("bid", "ask")
TICKS_PER_UNIT = 100  # tick size 0.01


def to_ticks(price) -> int:
    return int(round(price * TICKS_PER_UNIT))


def from_ticks(ticks: int) -> float:
    return round(ticks / TICKS_PER_UNIT, 2)


def _read(path, columns, instruments, end_ns, dictionary=()):
    filt = None
    if instruments is not None:
        filt = pc.field("instrument_id").isin(instruments)
    if end_ns is not None:
        f2 = pc.field("timestamp_ns") <= end_ns
        filt = f2 if filt is None else filt & f2
    return pq.read_table(path, columns=columns, filters=filt, read_dictionary=list(dictionary))


def _codes(col, mapping, dtype):
    """Dictionary-encoded column -> numpy array of mapping[value] (cheap: maps the dictionary, not the rows)."""
    col = col.combine_chunks() if hasattr(col, "combine_chunks") else col
    lut = np.array([mapping.get(v, -1) for v in col.dictionary.to_pylist()], dtype=dtype)  # dictionary may hold filtered-out values
    return lut[col.indices.to_numpy(zero_copy_only=False)]


def instruments_in(data_dir=DEFAULT_DATA_DIR):
    t = pq.read_table(Path(data_dir) / "orders.parquet", columns=["instrument_id"], read_dictionary=["instrument_id"])
    return sorted(t.column(0).combine_chunks().dictionary.to_pylist())


def load_events(data_dir=DEFAULT_DATA_DIR, instruments=None, end_ns=None, with_trades=True):
    """Return a dict of equal-length numpy arrays, sorted by time.

    Order rows and (optionally) public trades are merged into one stream; at equal timestamps
    order rows come first. Columns: ts, inst (index into 'instruments'), oid, tick, vol, side,
    action, ioc. For trades: oid = trade_id, side = aggressor side, action = TRADE.
    data_dir: a path or a DATASETS name. instruments=None loads every instrument in the data.
    """
    data_dir = data_dir_of(data_dir)
    instruments = sorted(instruments) if instruments else instruments_in(data_dir)
    inst_code = {name: i for i, name in enumerate(instruments)}

    o = _read(data_dir / "orders.parquet",
              ["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action", "order_type"],
              instruments, end_ns, dictionary=("instrument_id", "side", "action", "order_type"))
    parts = [dict(
        ts=o.column("timestamp_ns").to_numpy(),
        inst=_codes(o.column("instrument_id"), inst_code, np.int16),
        oid=o.column("order_id").to_numpy(),
        tick=np.rint(o.column("price").to_numpy() * TICKS_PER_UNIT).astype(np.int64),
        vol=o.column("volume").to_numpy().astype(np.int64),
        side=_codes(o.column("side"), SIDES, np.int8),
        action=_codes(o.column("action"), ACTIONS, np.int8),
        ioc=_codes(o.column("order_type"), {"ioc": True, "limit": False}, bool),
    )]
    del o
    if with_trades:
        t = _read(data_dir / "trades.parquet",
                  ["timestamp_ns", "instrument_id", "price", "volume", "aggressor_side", "trade_id"],
                  instruments, end_ns, dictionary=("instrument_id", "aggressor_side"))
        parts.append(dict(
            ts=t.column("timestamp_ns").to_numpy(),
            inst=_codes(t.column("instrument_id"), inst_code, np.int16),
            oid=t.column("trade_id").to_numpy(),
            tick=np.rint(t.column("price").to_numpy() * TICKS_PER_UNIT).astype(np.int64),
            vol=t.column("volume").to_numpy().astype(np.int64),
            side=_codes(t.column("aggressor_side"), SIDES, np.int8),
            action=np.full(t.num_rows, TRADE, np.int8),
            ioc=np.zeros(t.num_rows, bool),
        ))
    ev = {k: np.concatenate([p[k] for p in parts]) for k in parts[0]}
    order = np.argsort(ev["ts"], kind="stable")  # stable: orders (first part) before trades on ties
    ev = {k: v[order] for k, v in ev.items()}
    ev["instruments"] = instruments
    return ev


def load_pricebooks(data_dir=DEFAULT_DATA_DIR, instruments=None, end_ns=None) -> pd.DataFrame:
    instruments = list(instruments or ALL_INSTRUMENTS)
    return _read(data_dir_of(data_dir) / "pricebooks.parquet",
                 ["timestamp_ns", "instrument_id", "bids_json", "asks_json"], instruments, end_ns).to_pandas()


def to_ns(t) -> int:
    """Accept ns int, or anything pandas can parse as a UTC timestamp ('2026-11-25 18:00')."""
    if t is None:
        return None
    if isinstance(t, (int, np.integer)):
        return int(t)
    ts = pd.Timestamp(t)
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.value)
