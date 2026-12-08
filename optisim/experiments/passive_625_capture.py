"""Passive capture of the 625 bot's arrival sweep (comp3 + 6 Dec day data, order level).

The 625 bot posts one 625-lot limit order per stock every ~1.3 s, alternating sides, ~0.15 through the other
bots' fair: it sweeps the resting book up to its price on arrival (~230 lots), then rests. A quote resting at
fair + X on the side it will sweep next (ask before a 625 bid) is filled by that sweep at fair + X.

For every arrival (MU PLTR RDDT SNDK UBER TSLA NVDA):
  - sweep depth: lots the arrival traded at each price level, i.e. the volume ahead of a resting quote;
  - a quote of Q lots (45, 90) at fair + X (X = 0.06 ... 0.15, rounded away from fair), placed 50 ms after the
    previous arrival (opposite side) at the fair then, requoted (delete + insert) when the fair moves >= 0.02
    from its placement fair, cancelled if the arrival does not fill it: is it filled by the sweep, how many lots
    (625 - volume ahead), at what edge vs the non-625 fair at arrival, 2 s markout;
  - other takers' trades through the quote before the arrival (aggressive trades at or through its price that
    are not 625 sweeps): lots, edge, 2 s markout;
  - requests (insert + requotes + cancel) and edge per request, vs the taker's ~7.6;
  - interaction with the taker: the sweep fill is in the same direction as the taker's IOC into the 625's
    resting remainder on the same arrival, so both draw on one risk room (cap 90).

    python -m optisim.experiments.passive_625_capture [comp3|day ...]
"""
import sys

import numpy as np
import pandas as pd

STOCKS = ("MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA")
OTHERS = {s: (200, 300) for s in ("MU", "PLTR", "RDDT", "SNDK", "UBER")}
OTHERS.update({s: (200, 500) for s in ("TSLA", "NVDA")})
XS = (0.06, 0.08, 0.10, 0.12, 0.15)
SIZES = (45, 90)
NS = 1_000_000_000
REACT_NS = 50_000_000
REQUOTES = (0.03, 0.05)          # requote when the fair moves this far from the quote's anchor
TICK = 0.01
from pathlib import Path
RUNS = Path(__file__).resolve().parents[3]                    # runs/latest_20261206
PATHS = {"comp3": str(RUNS.parents[1] / "comp3"), "day": str(RUNS / "day")}


def fair_series(orders, stock):
    """Mean of the non-625 bots' pair mids, from their last new limit order per (size, side), event times."""
    o = orders[(orders.action == "new") & (orders.order_type == "limit")]
    t = np.sort(o.timestamp_ns.unique())
    mids = []
    for size in OTHERS[stock]:
        legs = []
        for side in ("bid", "ask"):
            x = o[(o.volume == size) & (o.side == side)][["timestamp_ns", "price"]]
            x = x.drop_duplicates("timestamp_ns", keep="last")
            legs.append(pd.merge_asof(pd.DataFrame({"timestamp_ns": t}), x, on="timestamp_ns").price.values)
        mids.append((legs[0] + legs[1]) / 2)
    return t, np.nanmean(np.vstack(mids), axis=0)


def at(t, f, when):
    i = np.searchsorted(t, when, side="right") - 1
    return np.where(i >= 0, f[np.clip(i, 0, len(f) - 1)], np.nan)


def analyse(data, stock):
    path = PATHS[data]
    orders = pd.read_parquet(f"{path}/orders.parquet", filters=[("instrument_id", "==", stock)],
                             columns=["timestamp_ns", "price", "volume", "side", "action", "order_type"])
    trades = pd.read_parquet(f"{path}/trades.parquet", filters=[("instrument_id", "==", stock)],
                             columns=["timestamp_ns", "price", "volume", "aggressor_side"])
    trades = trades.sort_values("timestamp_ns", kind="stable").reset_index(drop=True)
    t, f = fair_series(orders, stock)
    arr = orders[(orders.action == "new") & (orders.volume == 625) & (orders.order_type == "limit")]
    arr = arr.sort_values("timestamp_ns", kind="stable").reset_index(drop=True)
    if len(arr) < 3:
        return []
    tt, tp, tv = trades.timestamp_ns.values, trades.price.values, trades.volume.values
    ta = (trades.aggressor_side.values == "bid")
    # sweep: aggressive trades on the arrival's side within 1 ms of it
    lo = np.searchsorted(tt, arr.timestamp_ns.values, side="left")
    hi = np.searchsorted(tt, arr.timestamp_ns.values + 1_000_000, side="right")
    swept = np.zeros(len(tt), bool)
    rows = []
    for k in range(1, len(arr)):
        a, prev = arr.iloc[k], arr.iloc[k - 1]
        if a.side == prev.side:
            continue                                         # no alternation: we would not have quoted this side
        sign = 1 if a.side == "bid" else -1                  # bid arrival sweeps asks: our quote is an ask
        idx = np.arange(lo[k], hi[k])
        idx = idx[ta[idx] == (sign == 1)]
        swept[idx] = True
        fair_arr = at(t, f, a.timestamp_ns - 1)
        if np.isnan(fair_arr):
            continue
        through = sign * (a.price - fair_arr)                # how far through fair the 625 order is
        sweep_px, sweep_vol = tp[idx], tv[idx]
        place = prev.timestamp_ns + REACT_NS
        if place >= a.timestamp_ns:
            continue
        fair_place = at(t, f, place)
        # fair moves while the quote rests: requotes
        j0, j1 = np.searchsorted(t, place), np.searchsorted(t, a.timestamp_ns)
        path_f = f[j0:j1]
        fair_m2 = at(t, f, a.timestamp_ns + 2 * NS)
        changes = path_f[np.r_[True, np.diff(path_f) != 0]] if len(path_f) else path_f
        for x, rq in ((x, rq) for x in XS for rq in REQUOTES):
            anchor, requotes = fair_place, 0
            for v in changes:
                if np.isfinite(v) and abs(v - anchor) >= rq - 1e-9:
                    anchor, requotes = v, requotes + 1
            px = np.round(np.ceil(np.round((anchor + x) / TICK, 6)) * TICK, 2) if sign == 1 else \
                np.round(np.floor(np.round((anchor - x) / TICK, 6)) * TICK, 2)
            ahead = sweep_vol[(sign * (sweep_px - px) < 1e-9)].sum()       # at or better than our price
            reach = sign * (a.price - px) >= -1e-9
            # other takers through our price before the arrival (not 625 sweeps), since the last requote
            w0 = np.searchsorted(tt, place)
            w1 = lo[k]
            mask = np.zeros(max(0, w1 - w0), bool)
            if w1 > w0:
                seg = slice(w0, w1)
                mask = (ta[seg] == (sign == 1)) & (sign * (tp[seg] - px) >= -1e-9) & ~swept[seg]
            other_lots = tv[w0:w1][mask].sum() if w1 > w0 else 0
            other_t = tt[w0:w1][mask] if w1 > w0 else np.array([], dtype=np.int64)
            for q in SIZES:
                other = min(q, int(other_lots))
                left = q - other
                fill = int(min(left, max(0, 625 - ahead))) if reach else 0
                edge = sign * (px - fair_arr)
                mark = sign * (px - fair_m2) if np.isfinite(fair_m2) else np.nan
                o_mark = np.nan
                if other:
                    fo2 = at(t, f, other_t[0] + 2 * NS)
                    o_mark = sign * (px - fo2)
                requests = 1 + 2 * requotes + (0 if fill + other >= q else 1)
                rows.append(dict(data=data, stock=stock, x=x, requote=rq, q=q, through=through, ahead=int(ahead),
                                 sweep=int(sweep_vol.sum()), reach=bool(reach), fill=fill, edge=edge,
                                 markout2=mark, other=other, other_markout2=o_mark, requests=requests,
                                 life_ms=(a.timestamp_ns - place) / 1e6,
                                 hours=(arr.timestamp_ns.iloc[-1] - arr.timestamp_ns.iloc[0]) / 3600 / NS))
    return rows


def main():
    sets = sys.argv[1:] or ["comp3", "day"]
    rows = []
    for data in sets:
        for stock in STOCKS:
            rows += analyse(data, stock)
            print(data, stock, "done", flush=True)
    r = pd.DataFrame(rows)
    r.to_parquet(RUNS / "passive_625_capture_rows.parquet")
    r["fill_edge"] = r.fill * r.edge
    r["fill_mark"] = r.fill * r.markout2
    r["other_edge"] = r.other * r.markout2.where(r.other == 0, r.other_markout2)
    pd.set_option("display.width", 250)
    print("\narrival geometry (q=45, x=0.10 rows; one per arrival):")
    g = r[(r.q == 45) & (r.x == 0.10) & (r.requote == REQUOTES[0])]
    print(g.groupby("data").through.describe(percentiles=[.1, .25, .5, .75, .9]).round(3))
    print(g.groupby(["data", "stock"]).agg(arrivals=("sweep", "size"), through=("through", "median"),
                                           sweep=("sweep", "median"), life_ms=("life_ms", "median")).round(3))
    summary = r.groupby(["data", "requote", "q", "x"]).agg(
        arrivals=("fill", "size"), fill_rate=("fill", lambda s: (s > 0).mean()), lots=("fill", "sum"),
        edge=("fill_edge", "sum"), markout2=("fill_mark", "sum"), other_lots=("other", "sum"),
        other_markout2=("other_edge", "sum"), requests=("requests", "sum"), hours=("hours", "max"))
    hours = r.groupby(["data", "stock"]).hours.max().groupby("data").sum() / len(STOCKS)
    summary["edge_per_lot"] = summary.edge / summary.lots
    summary["markout_per_lot"] = summary.markout2 / summary.lots
    summary["edge_per_request"] = summary.edge / summary.requests
    summary["markout_per_request"] = (summary.markout2 + summary.other_markout2) / summary.requests
    summary["requests_per_s"] = summary.requests / (hours.reindex(summary.index.get_level_values(0)).values * 3600)
    summary["edge_per_h"] = summary.edge / hours.reindex(summary.index.get_level_values(0)).values
    print("\nall 7 stocks:")
    print(summary.drop(columns="hours").round(3).to_string())
    summary.to_csv(RUNS / "passive_625_capture_summary.csv")


if __name__ == "__main__":
    main()
