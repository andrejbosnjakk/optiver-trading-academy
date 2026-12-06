"""Fit an ASML futures quote scorer on comp2 and replay it on comp3.

    python -m optisim.experiments.quote_score fit
    python -m optisim.experiments.quote_score replay

The fit uses public IOC requests and historical queue depth as a fill proxy.
The evaluation uses SimExchange's own matching and the same hedges as "live".
"""

import argparse
from collections import defaultdict
import copy
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd

from optisim.backtest import run_backtest
from optisim.book import Book
from optisim.data import ASK, BID, load_events, to_ns
from optisim.experiments.cmp_slices import make, slices
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import DEFAULT_MODULES, FutMM, round_to_tick


FUTURES = ("ASML_202703_F", "ASML_202706_F", "ASML_202709_F")
OUTPUT = Path("runs/quote_score")
MS = 1_000_000
LATENCY_MS = 25
QUOTE_SIZE = 50
HORIZON_MS = 250
MARKOUT_MS = 2000
DISTANCES = (-2, -1, 0, 1, 2, 3)


def pressure_bucket(bid_size, ask_size, sign):
    imbalance = sign * (bid_size - ask_size) / (bid_size + ask_size)
    return int(imbalance > 0.25) - int(imbalance < -0.25)


def book_path(orders):
    """Top of book and same-side depth at the touch and next three ticks."""
    book = Book(1)
    times, snapshots = [], []
    last = None
    for row in orders.itertuples(index=False):
        if row.order_type != "limit":
            continue
        if row.action == "new" and row.volume > 0:
            side = BID if row.side == "bid" else ASK
            book.add(row.order_id, 0, side, round(row.price * 100), row.volume)
        else:
            remaining = 0 if row.action in ("cancelled", "fill") else row.volume
            book.update(row.order_id, remaining)
        snapshot = []
        for side, sign in ((BID, -1), (ASK, 1)):
            depth = dict(book.depth(0, side))
            if depth:
                tick = next(iter(depth))
                snapshot.extend([tick, *(depth.get(tick + sign * i * 10, 0) for i in range(4))])
            else:
                snapshot.extend([0] * 5)
        if snapshot != last:
            times.append(row.timestamp_ns)
            snapshots.append(snapshot)
            last = snapshot
    return np.asarray(times), np.asarray(snapshots)


def accumulate(orders, quotes, rows, side):
    times, book = quotes
    sign, col = (1, 5) if side == "ask" else (-1, 0)
    takers = orders[(orders.order_type == "ioc") & (orders.action == "new") & (orders.side != side)]
    taker_times = takers.timestamp_ns.to_numpy()
    taker_prices = np.rint(takers.price.to_numpy() * 100).astype(int)
    taker_sizes = takers.volume.to_numpy()
    grid = np.arange(times[0] + 60_000 * MS, times[-1] - 3_000 * MS, 100 * MS)
    before = book[np.searchsorted(times, grid, side="right") - 1]
    arriving = book[np.searchsorted(times, grid + LATENCY_MS * MS, side="right") - 1]
    future = book[np.searchsorted(times, taker_times + MARKOUT_MS * MS, side="right") - 1]
    future_mid = (future[:, 0] + future[:, 5]) / 200
    begins = np.searchsorted(taker_times, grid + LATENCY_MS * MS)
    ends = np.searchsorted(taker_times, grid + (LATENCY_MS + HORIZON_MS) * MS)

    for initial, current, lo, hi in zip(before, arriving, begins, ends):
        if not (0 < initial[0] < initial[5] and 0 < current[0] < current[5]):
            continue
        state = pressure_bucket(initial[1], initial[6], sign)
        initial_mid = (initial[0] + initial[5]) / 200
        for distance in DISTANCES:
            tick = initial[col] + sign * distance * 10
            if sign * (tick - initial[5 - col]) <= 0 or sign * (tick - current[5 - col]) <= 0:
                continue
            levels = sign * (tick - current[col]) // 10 + 1
            if levels > 4:
                # Depth beyond the captured levels is unknown.
                continue
            ahead = sum(current[col + 1:col + 1 + max(0, levels)])
            stat = rows[distance, state]
            stat[0] += 1
            filled = 0
            for j in range(lo, hi):
                if sign * (taker_prices[j] - tick) < 0:
                    continue
                size = max(0, min(QUOTE_SIZE - filled, taker_sizes[j] - ahead))
                if future[j, 0] > 0 and future[j, 5] > future[j, 0]:
                    filled += size
                    stat[2] += size * sign * (initial_mid - future_mid[j])
                if filled >= QUOTE_SIZE:
                    break
            stat[1] += filled
            stat[3] += bool(filled)


def fit():
    fields = ["timestamp_ns", "order_id", "price", "volume", "side", "action", "order_type"]
    rows = defaultdict(lambda: [0, 0, 0.0, 0])
    for inst in FUTURES:
        orders = pd.read_parquet("comp2/orders.parquet", columns=fields, filters=[
            ("instrument_id", "==", inst), ("timestamp_ns", "<", to_ns("2026-12-03 06:51"))
        ]).sort_values("timestamp_ns", kind="stable")
        quotes = book_path(orders)
        for side in ("bid", "ask"):
            accumulate(orders, quotes, rows, side)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    path = OUTPUT / "model.json"
    records = [
        {"distance": d, "pressure": p, "samples": n, "lots": int(lots), "markout": float(markout), "fills": fills}
        for (d, p), (n, lots, markout, fills) in sorted(rows.items())
    ]
    path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"Fit {len(records)} cells over {sum(r['samples'] for r in records):,} quote observations")


class QuoteScoreMM(FutMM):
    def __init__(self, records):
        super().__init__(**DEFAULT_MODULES["fut_mm"])
        self.stats = {(row["distance"], row["pressure"]): row for row in records}

    def _price(self, ctx, inst, side, fair, cur, other):
        baseline = super()._price(ctx, inst, side, fair, cur, other)
        if inst not in FUTURES or other is None:
            return baseline
        opposite = ctx.best(inst, "bid" if side == "ask" else "ask", exclude_own=True)
        spot = ctx.defs[inst].base_instrument_id
        bid, ask = ctx.best(spot, "bid"), ctx.best(spot, "ask")
        if opposite is None or bid is None or ask is None:
            return baseline
        sign = 1 if side == "ask" else -1
        tick = ctx.tick(inst)
        bid_size, ask_size = (opposite[1], other[1]) if side == "ask" else (other[1], opposite[1])
        pressure = pressure_bucket(bid_size, ask_size, sign)
        # A fill moving the group farther from flat is more likely to incur a hedge.
        hedge_cost = (ask[0] - bid[0]) * ctx.w(inst) / 2 if sign * ctx.gdelta(inst) <= 0 else 0
        best, best_score = baseline, -math.inf
        for shift in (0, -1, 1):
            price = round_to_tick(baseline + sign * tick * shift, tick, side == "ask")
            if sign * (price - fair) < -1e-9 or sign * (price - opposite[0]) < tick - 1e-9:
                continue
            distance = round(sign * (price - other[0]) / tick)
            stat = self.stats.get((distance, pressure))
            if stat is None or stat["samples"] < 100:
                continue
            gross_edge = sign * (price - (other[0] + opposite[0]) / 2)
            score = (stat["markout"] + stat["lots"] * (gross_edge - hedge_cost)) / stat["samples"]
            if cur is not None and abs(cur.price - price) > 1e-9:
                score -= 0.02
            if score > best_score:
                best, best_score = price, score
        return best


def replay(windows):
    records = json.loads((OUTPUT / "model.json").read_text(encoding="utf-8"))
    rounds = [row for row in slices() if row[0] == "comp3"]
    for index in windows:
        data, start, end = rounds[index]
        events = load_events(data, None, end_ns=to_ns(end))
        warm = SimExchange(events, latency_ms=LATENCY_MS)
        warm._advance_to(to_ns(start) - 1)
        result = {}
        for mode in ("baseline", "score"):
            engine = make("live")
            if mode == "score":
                engine.modules = [QuoteScoreMM(records) if m.name == "fut_mm" else m for m in engine.modules]
            exchange = copy.deepcopy(warm, {id(warm._ev): warm._ev, id(warm._c): warm._c, id(warm.defs): warm.defs})
            run = f"comp3_{index:02d}_{mode}"
            _, summary = run_backtest(engine, run, start, end, tick_ms=10, latency_ms=LATENCY_MS,
                                      events=events, verbose=False, log_ms=60000, exchange=exchange, runs_dir=OUTPUT)
            result[mode] = {key: summary[key] for key in ("pnl_mid", "order_actions", "violations")}
        print(start, json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("fit", "replay"))
    parser.add_argument("--windows", type=int, nargs="+", default=[4, 16, 28, 40, 52, 64])
    args = parser.parse_args()
    if args.command == "fit":
        fit()
    else:
        replay(args.windows)
