"""Regression test: rebuilding the book from limit-order rows reproduces every exchange snapshot.

Run:  python -m optisim.tests.test_rebuild                       # lean, all snapshots
      python -m optisim.tests.test_rebuild --data dump --every 25   # all 31 instruments, every 25th snapshot
"""
import argparse
import json
import sys
import time

from optisim.book import Book
from optisim.data import ASK, BID, NEW, instruments_in, data_dir_of, load_events, load_pricebooks, to_ticks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="lean")
    ap.add_argument("--every", type=int, default=1, help="check every n-th snapshot")
    a = ap.parse_args()
    insts = instruments_in(data_dir_of(a.data))
    pb = load_pricebooks(a.data, insts)
    pb = pb.iloc[::a.every].reset_index(drop=True)   # file is already in time order
    ev = load_events(a.data, insts, end_ns=int(pb.timestamp_ns.max()), with_trades=False)
    insts = ev["instruments"]
    code = {n: i for i, n in enumerate(insts)}
    book = Book(len(insts))
    ts, inst, oid, tick, vol, side, action, ioc = (ev[k].tolist() for k in
                                                    ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc"))
    n = len(ts)
    i = 0
    matched = 0
    mismatches = []
    t0 = time.perf_counter()
    for snap in pb.itertuples(index=False):
        while i < n and ts[i] <= snap.timestamp_ns:
            if not ioc[i]:
                if action[i] == NEW:
                    book.add(oid[i], inst[i], side[i], tick[i], vol[i])
                else:
                    book.update(oid[i], vol[i])
            i += 1
        c = code[snap.instrument_id]
        want_b = [(to_ticks(p), v) for p, v in json.loads(snap.bids_json)]
        want_a = [(to_ticks(p), v) for p, v in json.loads(snap.asks_json)]
        if book.raw_depth(c, BID) == want_b and book.raw_depth(c, ASK) == want_a:
            matched += 1
        else:
            mismatches.append(snap.timestamp_ns)
    total = len(pb)
    if mismatches:
        bad = pb[pb.timestamp_ns.isin(mismatches)]
        print("mismatches per instrument:", bad.instrument_id.value_counts().to_dict())
    print(f"replayed {i} order rows in {time.perf_counter() - t0:.2f}s")
    print(f"snapshots matched: {matched}/{total} ({100 * matched / total:.3f}%)")
    if mismatches:
        print("first mismatching snapshot timestamps:", mismatches[:5])
        sys.exit(1)
    print("PASS")


if __name__ == "__main__":
    main()
