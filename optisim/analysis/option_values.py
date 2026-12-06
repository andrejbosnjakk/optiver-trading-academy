"""Print a read-only CSV snapshot of every option in a captured market."""
import argparse
import csv
import json
import sys
from pathlib import Path

from optisim.data import load_events, to_ns
from optisim.instruments import _from_json
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import Ctx, R
from optisim.strategies.option_valuation import OptionValuation


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", help="dataset name or folder containing orders.parquet")
    parser.add_argument("--at", required=True, help="as-of UTC timestamp")
    parser.add_argument("--volatility", type=float, default=3.0, help="annual decimal volatility fallback")
    parser.add_argument("--definitions", type=Path, help="instrument export from this exchange instance")
    args = parser.parse_args()
    now = to_ns(args.at)
    defs = None
    if args.definitions:
        raw = json.loads(args.definitions.read_text(encoding="utf-8"))
        defs = {iid: _from_json(d) for iid, d in raw.items()}
    events = load_events(args.data, sorted(defs) if defs else None, end_ns=now, with_trades=False)
    exchange = SimExchange(events, instrument_defs=defs)
    exchange._advance_to(now)
    exchange._now = now
    defs = exchange.get_instruments()
    observer = OptionValuation(defs, args.volatility, R)
    rows = observer.snapshot(Ctx(exchange, defs, observer.inputs, now))
    if not rows:
        print("No listed options in this universe.", file=sys.stderr)
        return
    writer = csv.DictWriter(sys.stdout, fieldnames=next(iter(rows.values())).keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows.values())


if __name__ == "__main__":
    main()
