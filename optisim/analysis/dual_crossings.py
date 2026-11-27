"""How often are X and X_DUAL crossed with each other, by how much, for how many lots, for how long?

Event-level: both books are rebuilt from the order feed, and the pair is re-evaluated after every
timestamp at which either book changed (all rows sharing a timestamp are one matching event, so
we never look at a half-processed match).

  direction 'dual_bid>orig_ask':  buy X at its ask, sell X_DUAL at its bid
  direction 'orig_bid>dual_ask':  buy X_DUAL at its ask, sell X at its bid

edge       = the price difference at the top of book (e.g. dual_bid - orig_ask)
top_lots   = min(volume at the two best levels)
total_lots = all lots crossable when walking both books while the prices still cross
duration   = from the first evaluation where the books are crossed to the first where they aren't

Run:  python -m optisim.analysis.dual_crossings
Saves runs/analysis_dual_crossings/{episodes.parquet, summary.csv, hourly.csv}.
"""
import time
from pathlib import Path

import numpy as np
import pandas as pd

from optisim.book import Book
from optisim.data import ASK, BID, DEFAULT_DATA_DIR, NEW, load_events

OUT = Path(__file__).resolve().parents[2] / "runs" / "analysis_dual_crossings"
PAIRS = [("ASML", "ASML_DUAL"), ("SAP", "SAP_DUAL")]


def crossable(book, buy_inst, sell_inst):
    """(edge ticks, top lots, total lots) for buying buy_inst's asks and selling into sell_inst's bids."""
    asks, bids = book.depth(buy_inst, ASK), book.depth(sell_inst, BID)
    if not asks or not bids or bids[0][0] <= asks[0][0]:
        return None
    edge = bids[0][0] - asks[0][0]
    top = min(bids[0][1], asks[0][1])
    total, i, j = 0, 0, 0
    a_left, b_left = asks[0][1], bids[0][1]
    while i < len(asks) and j < len(bids) and bids[j][0] > asks[i][0]:
        q = min(a_left, b_left)
        total += q
        a_left -= q
        b_left -= q
        if a_left == 0:
            i += 1
            a_left = asks[i][1] if i < len(asks) else 0
        if b_left == 0:
            j += 1
            b_left = bids[j][1] if j < len(bids) else 0
    return edge, top, total


def main():
    t0 = time.perf_counter()
    ev = load_events(with_trades=False)
    insts = ev["instruments"]
    code = {n: i for i, n in enumerate(insts)}
    pair_of = {}
    for p, (o, d) in enumerate(PAIRS):
        pair_of[code[o]] = p
        pair_of[code[d]] = p
    # per (pair, direction): (buy instrument, sell instrument)
    dirs = []
    for p, (o, d) in enumerate(PAIRS):
        dirs.append((p, "dual_bid>orig_ask", code[o], code[d]))
        dirs.append((p, "orig_bid>dual_ask", code[d], code[o]))

    book = Book(len(insts))
    open_ep = [None] * len(dirs)
    episodes = []
    ts_l, inst_l, oid_l, tick_l, vol_l, side_l, act_l, ioc_l = (
        ev[k].tolist() for k in ("ts", "inst", "oid", "tick", "vol", "side", "action", "ioc"))
    n = len(ts_l)
    dirty = set()

    def evaluate(ts):
        for k, (p, name, buy, sell) in enumerate(dirs):
            if p not in dirty:
                continue
            c = crossable(book, buy, sell)
            ep = open_ep[k]
            if c is not None:
                edge, top, total = c
                if ep is None:
                    open_ep[k] = [ts, edge, top, total, edge, top, total]
                else:
                    ep[4] = max(ep[4], edge)
                    ep[5] = max(ep[5], top)
                    ep[6] = max(ep[6], total)
            elif ep is not None:
                episodes.append((PAIRS[p][0], name, ep[0], ts, *ep[1:]))
                open_ep[k] = None
        dirty.clear()

    for i in range(n):
        ts = ts_l[i]
        if dirty and ts != ts_l[i - 1]:
            evaluate(ts_l[i - 1])
        if ioc_l[i]:
            continue
        if act_l[i] == NEW:
            book.add(oid_l[i], inst_l[i], side_l[i], tick_l[i], vol_l[i])
        else:
            book.update(oid_l[i], vol_l[i])
        dirty.add(pair_of[inst_l[i]])
    if dirty:
        evaluate(ts_l[-1])
    span_ns = ts_l[-1] - ts_l[0]
    print(f"replayed {n:,} rows in {time.perf_counter() - t0:.1f}s; episodes still open at the end are dropped")

    df = pd.DataFrame(episodes, columns=["pair", "direction", "start_ns", "end_ns", "edge_start", "top_lots_start",
                                         "total_lots_start", "edge_max", "top_lots_max", "total_lots_max"])
    for c in ("edge_start", "edge_max"):
        df[c] = df[c] / 100.0
    df["duration_ms"] = (df.end_ns - df.start_ns) / 1e6
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUT / "episodes.parquet", index=False)

    rows = []
    for (pair, direction), g in df.groupby(["pair", "direction"]):
        d = g.duration_ms
        rows.append(dict(
            pair=f"{pair}/{pair}_DUAL", direction=direction, episodes=len(g),
            per_hour=len(g) / (span_ns / 3.6e12),
            pct_time_crossed=100 * d.sum() / (span_ns / 1e6),
            edge_median=g.edge_start.median(), edge_mean=g.edge_start.mean(), edge_p90=g.edge_start.quantile(.9),
            edge_max_median=g.edge_max.median(),
            top_lots_median=g.top_lots_start.median(), top_lots_p90=g.top_lots_start.quantile(.9),
            total_lots_median=g.total_lots_start.median(), total_lots_p90=g.total_lots_start.quantile(.9),
            dur_median_ms=d.median(), dur_p90_ms=d.quantile(.9), dur_max_ms=d.max(),
            pct_longer_5ms=100 * (d > 5).mean(), pct_longer_20ms=100 * (d > 20).mean(),
            pct_longer_100ms=100 * (d > 100).mean(),
            edge_x_toplots_sum=(g.edge_start * g.top_lots_start).sum(),
        ))
    summary = pd.DataFrame(rows)
    summary.to_csv(OUT / "summary.csv", index=False)
    with pd.option_context("display.width", 250, "display.max_columns", 40, "display.float_format", "{:.3f}".format):
        print(summary.set_index(["pair", "direction"]).T)
    print(f"saved {OUT / 'episodes.parquet'} and summary.csv")
    hourly(df, ts_l[0], ts_l[-1])


def hourly(df, t_start, t_end):
    """Per UTC clock hour (date + hour; partial first/last hours are scaled to a per-hour rate):
    crossing episodes/hour, edge, duration and % of time crossed, next to public trades/hour."""
    hour_ns = 3600 * 10**9
    first = t_start // hour_ns * hour_ns
    hours = np.arange(first, t_end + 1, hour_ns)
    covered_h = (np.minimum(hours + hour_ns, t_end) - np.maximum(hours, t_start)) / hour_ns
    cov = pd.Series(covered_h, index=hours)

    trades = pd.read_parquet(DEFAULT_DATA_DIR / "trades.parquet", columns=["timestamp_ns", "instrument_id"])
    trades["hour"] = trades.timestamp_ns // hour_ns * hour_ns
    tcount = trades.groupby(["hour", "instrument_id"]).size().unstack(fill_value=0)

    df = df.assign(hour=df.start_ns // hour_ns * hour_ns)
    tables = []
    for pair in [p[0] for p in PAIRS]:
        g = df[df.pair == pair].groupby("hour")
        t = pd.DataFrame({
            "crossings_per_h": g.size(),
            "pct_time_crossed": g.duration_ms.sum() / 1e3 / 36,
            "edge_median": g.edge_start.median(),
            "dur_median_ms": g.duration_ms.median(),
            "dur_p90_ms": g.duration_ms.quantile(.9),
            "pct_longer_20ms": g.duration_ms.apply(lambda d: 100 * (d > 20).mean()),
        }).reindex(hours)
        t["covered_h"] = cov
        t["crossings_per_h"] /= cov
        t["pct_time_crossed"] /= cov
        t[f"trades_per_h_{pair}"] = tcount.get(pair).reindex(hours).fillna(0) / cov
        t[f"trades_per_h_{pair}_DUAL"] = tcount.get(pair + "_DUAL").reindex(hours).fillna(0) / cov
        t.insert(0, "pair", pair)
        t.index = pd.to_datetime(t.index, utc=True).strftime("%m-%d %H:00")
        t.index.name = "hour_utc"
        tables.append(t)
        with pd.option_context("display.width", 250, "display.max_columns", 40, "display.max_rows", 100,
                               "display.float_format", "{:.2f}".format):
            print(f"\n=== {pair}/{pair}_DUAL by UTC hour (both directions; rates scaled for partial hours)")
            print(t.drop(columns="pair").round({"crossings_per_h": 0, "dur_median_ms": 0, "dur_p90_ms": 0,
                                                f"trades_per_h_{pair}": 0, f"trades_per_h_{pair}_DUAL": 0}))
        c = t[t.covered_h > 0.5]
        tot = c[f"trades_per_h_{pair}"] + c[f"trades_per_h_{pair}_DUAL"]
        print(f"rank correlation with total trades/h (full hours): crossings/h {c.crossings_per_h.corr(tot, 'spearman'):+.2f}, "
              f"median duration {c.dur_median_ms.corr(tot, 'spearman'):+.2f}, median edge {c.edge_median.corr(tot, 'spearman'):+.2f}")
    pd.concat(tables).to_csv(OUT / "hourly.csv")
    print(f"saved {OUT / 'hourly.csv'}")


if __name__ == "__main__":
    main()
