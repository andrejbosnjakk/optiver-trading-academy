"""Convert optibook_dump/data (one parquet file per feed per minute) to dump/{orders,trades,pricebooks}.parquet,
then build combined/ = dump/ + the rows of fut/ after the end of the dump.

Run:  python -m optisim.convert_dump [--src optibook_dump/data] [--dst dump]

dump/ and fut/ were checked to be row-for-row identical where they overlap (26 Nov 14:00-18:46), and
lean/ is identical to dump/ for its 4 instruments. fut/ starts at 14:00 without the orders that
were already resting then, so combined/ is the one to replay the test window with: its books
are complete from the exchange start.

Files are read in name (= time) order and sorted by timestamp with a stable sort, so rows with equal
timestamps keep their original order (a match's rows share one timestamp).
"""
import argparse
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]


def convert(src, dst):
    dst.mkdir(parents=True, exist_ok=True)
    for feed in ("orders", "trades", "pricebooks"):
        files = sorted(src.glob(f"public-all.{feed}.*.parquet"))
        tables = [pq.read_table(f) for f in files]
        schema = tables[0].schema
        t = pa.concat_tables([x.cast(schema) for x in tables])
        t = t.take(pa.compute.sort_indices(t, [("timestamp_ns", "ascending")]))   # stable
        pq.write_table(t, dst / f"{feed}.parquet", row_group_size=1_000_000, compression="zstd")
        ts = t.column("timestamp_ns")
        print(f"{feed}: {len(files)} files, {t.num_rows:,} rows, "
              f"{pa.compute.min(ts).as_py()} .. {pa.compute.max(ts).as_py()}")


def build_combined(dump_dir, fut_dir, dst):
    dst.mkdir(parents=True, exist_ok=True)
    for feed in ("orders", "trades", "pricebooks"):
        d = pq.read_table(dump_dir / f"{feed}.parquet")
        end = pa.compute.max(d.column("timestamp_ns")).as_py()
        f = pq.read_table(fut_dir / f"{feed}.parquet", filters=pa.compute.field("timestamp_ns") > end)
        t = pa.concat_tables([d, f.cast(d.schema)])
        pq.write_table(t, dst / f"{feed}.parquet", row_group_size=1_000_000, compression="zstd")
        print(f"combined {feed}: {d.num_rows:,} from dump + {f.num_rows:,} from fut after {end}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "optibook_dump" / "data"))
    ap.add_argument("--dst", default=str(ROOT / "dump"))
    ap.add_argument("--fut", default=str(ROOT / "fut"))
    ap.add_argument("--combined", default=str(ROOT / "combined"))
    a = ap.parse_args()
    if not (Path(a.dst) / "orders.parquet").exists():
        convert(Path(a.src), Path(a.dst))
    build_combined(Path(a.dst), Path(a.fut), Path(a.combined))


if __name__ == "__main__":
    main()
