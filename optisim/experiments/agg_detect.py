"""Validate the aggregated-data detector (fv_engine.BookBots) against the order-level ground truth.

The live client sees aggregated price levels and trade ticks only. This replays a day order by order (ground truth:
every order's original size, the near bots' latest quotes, the 625 bot's resting orders) and feeds BookBots only
what the live client would see: the aggregated book of a stock and the trade ticks since its last update.

Snapshots: 'books' = the exchange's recorded PriceBook messages (pricebooks.parquet: the first 10 minutes of a day,
~one book per matching event, stamped 8-170 us after it) -- exactly what the live client receives;
'event' = the reconstructed book after every exchange timestamp that touched the stock, skipping crossed states (a
crossing order's 'new' row comes ~1 us before its fills; the exchange publishes after the match);
'<n>ms' = the state at every n ms grid point (coalesced updates, like the backtester's 10 ms tick).

Per snapshot, X = edge threshold:
  fair error   |BookBots fair - order-level fair| (order-level = mean of the near bots' latest new limit pair mids)
  detection    best ask <= fair_agg - X (buy) or best bid >= fair_agg + X (sell); an episode starts when that
               (stock, side, price) was not detected at the stock's previous snapshot
  precision    share of detections whose level holds a resting 625-bot order; 'through' = the level is >= X
               through the order-level fair (a real opportunity whoever owns it)
  ground truth a resting 625-bot order >= X through the order-level fair; recall = share of them detected while
               resting; latency = first detection - the 625 order's arrival
  edge         order-level fair - price (buy) per detection, and the volume resting at that level

    python -m optisim.experiments.agg_detect [data=comp3] [modes=event,10ms] [X=0.05] [hours=all]
        -> runs/agg_detect/<data>_<mode>_{detections,truth}.parquet + summary.csv
"""
import json
import os
import sys
from types import SimpleNamespace as NS

import numpy as np
import pandas as pd

from optisim.book import Book
from optisim.data import BID, ASK
from optisim.strategies.fv_engine import BookBots, NOISY_BOT

STOCKS = ["MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA"]
NEAR = {s: (200, 300) for s in STOCKS[:5]}
NEAR.update({s: (200, 500) for s in ("TSLA", "NVDA")})
OUT = "runs/agg_detect"


def load(data, hours, books=False):
    o = pd.read_parquet(f"{data}/orders.parquet", filters=[("instrument_id", "in", STOCKS), ("order_type", "==", "limit")],
                        columns=["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action"])
    t = pd.read_parquet(f"{data}/trades.parquet", filters=[("instrument_id", "in", STOCKS)],
                        columns=["timestamp_ns", "instrument_id", "price", "volume", "aggressor_side"])
    t0 = o.timestamp_ns.min()
    if hours != "all":
        o = o[o.timestamp_ns < t0 + float(hours) * 3.6e12]
        t = t[t.timestamp_ns < t0 + float(hours) * 3.6e12]
    o = o.assign(kind=0, aggr="", bj="", aj="")
    t = t.rename(columns={"aggressor_side": "aggr"}).assign(kind=1, order_id=-1, side="", action="trade", bj="", aj="")
    parts = [o, t[o.columns]]
    if books:
        b = pd.read_parquet(f"{data}/pricebooks.parquet", filters=[("instrument_id", "in", STOCKS)],
                            columns=["timestamp_ns", "instrument_id", "bids_json", "asks_json"])
        b = b.rename(columns={"bids_json": "bj", "asks_json": "aj"}).assign(kind=2, order_id=-1, price=0.0, volume=0,
                                                                            side="", action="book", aggr="")
        parts.append(b[o.columns])
        end = b.timestamp_ns.max()
        parts = [x[x.timestamp_ns <= end] for x in parts]
    ev = pd.concat(parts, ignore_index=True).sort_values(["timestamp_ns", "kind"], kind="stable")
    return ev.reset_index(drop=True), t0


def run(data, mode, X, hours):
    ev, t0 = load(data, hours, books=mode == "books")
    warm = t0 + (5 if mode == "books" else 60) * 10**9
    grid = None if mode in ("event", "books") else int(float(mode[:-2]) * 1e6)
    idx = {s: i for i, s in enumerate(STOCKS)}
    book = Book(len(STOCKS))
    bb = BookBots(NEAR)
    orig = {}                                  # order id -> original size
    true_px = {}                               # (stock, size, side) -> price of the bot's latest new limit
    r625 = {s: {} for s in STOCKS}             # stock -> {oid: [side, price, arrival ns]}
    ticks = {s: [] for s in STOCKS}
    dirty = set()
    prev_det = {s: set() for s in STOCKS}
    gt = {}                                    # oid -> dict(stock, side, price, arr, first_active, det)
    det_rows, ferr = [], []
    next_grid = (ev.timestamp_ns.iat[0] // grid + 1) * grid if grid else None

    def true_fair(s):
        m = [(true_px[(s, v, "bid")] + true_px[(s, v, "ask")]) / 2 for v in NEAR[s]
             if (s, v, "bid") in true_px and (s, v, "ask") in true_px]
        return sum(m) / len(m) if m else None

    def snapshot(s, now, rec=None):
        i = idx[s]
        if rec is not None:
            bk = NS(bids=[NS(price=round(p, 2), volume=v) for p, v in json.loads(rec[0])],
                    asks=[NS(price=round(p, 2), volume=v) for p, v in json.loads(rec[1])])
        else:
            bk = NS(bids=[NS(price=t / 100, volume=v) for t, v in book.depth(i, BID)],
                    asks=[NS(price=t / 100, volume=v) for t, v in book.depth(i, ASK)])
            if grid is None and bk.bids and bk.asks and bk.bids[0].price >= bk.asks[0].price:
                return                   # mid-match: not published
        bb.update(s, bk, ticks[s], now)
        ticks[s] = []
        if now < warm:
            return
        fa, ft = bb.fair(s), true_fair(s)
        if fa is not None and ft is not None:
            ferr.append(abs(fa - ft))
        elif ft is not None:
            ferr.append(np.nan)
        # ground truth: resting 625 orders >= X through the order-level fair
        if ft is not None:
            for oid, (side, px, arr) in r625[s].items():
                thr = px >= ft + X - 1e-9 if side == "bid" else px <= ft - X + 1e-9
                if thr and oid not in gt:
                    gt[oid] = dict(stock=s, side=side, price=px, arr=arr, first_active=now, det=None, edge=abs(px - ft))
        cur = set()
        if fa is not None:
            for side, lv in (("ask", bk.asks), ("bid", bk.bids)):
                if not lv:
                    continue
                px, vol = lv[0].price, lv[0].volume
                if (side == "ask" and px <= fa - X + 1e-9) or (side == "bid" and px >= fa + X - 1e-9):
                    key = (side, round(px, 2))
                    cur.add(key)
                    own = [oid for oid, (sd, p, _) in r625[s].items() if sd == side and abs(p - px) < 1e-9]
                    for oid in own:
                        if oid in gt and gt[oid]["det"] is None:
                            gt[oid]["det"] = now
                    if key not in prev_det[s]:
                        through = ft is not None and ((side == "ask" and px <= ft - X + 1e-9) or
                                                      (side == "bid" and px >= ft + X - 1e-9))
                        det_rows.append((now, s, side, px, vol, fa, ft, bool(own), through,
                                         bb.src(s, side, px), min((r625[s][o][2] for o in own), default=None)))
        prev_det[s] = cur

    ts_a, inst_a, oid_a, px_a, vol_a, side_a, act_a, kind_a, aggr_a, bj_a, aj_a = (
        ev[c].values for c in ("timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action", "kind",
                               "aggr", "bj", "aj"))
    books_mode = mode == "books"
    n = len(ev)
    k = 0
    while k < n:
        t = ts_a[k]
        if grid is not None and t >= next_grid:
            for s in STOCKS:
                snapshot(s, next_grid)
            next_grid += grid * ((t - next_grid) // grid + 1)
        while k < n and ts_a[k] == t:
            s = inst_a[k]
            if kind_a[k] == 2:
                snapshot(s, t, (bj_a[k], aj_a[k]))
            elif kind_a[k] == 1:
                ticks[s].append(NS(aggressor_side=aggr_a[k], volume=int(vol_a[k]), price=round(px_a[k], 2)))
            else:
                oid, act, side = oid_a[k], act_a[k], side_a[k]
                if act == "new":
                    v = int(vol_a[k])
                    orig[oid] = v
                    if v > 0:
                        book.add(oid, idx[s], BID if side == "bid" else ASK, int(round(px_a[k] * 100)), v)
                    if v in NEAR[s]:
                        true_px[(s, v, side)] = px_a[k]
                    if v == NOISY_BOT:
                        r625[s][oid] = [side, round(px_a[k], 2), t]
                else:
                    rem = 0 if act in ("cancelled", "fill") else int(vol_a[k])
                    book.update(oid, rem)
                    if rem == 0:
                        r625[s].pop(oid, None)
            if not books_mode:
                dirty.add(s)
            k += 1
        if grid is None and not books_mode:
            for s in dirty:
                snapshot(s, t)
            dirty.clear()
    d = pd.DataFrame(det_rows, columns=["t", "stock", "side", "price", "vol", "fair_agg", "fair_true", "has625",
                                        "through", "src", "arr625"])
    g = pd.DataFrame(list(gt.values()))
    hrs = (ts_a[-1] - warm) / 3.6e12
    fe = np.array(ferr)
    lat = (d.t - d.arr625).dropna() / 1e6
    g_lat = ((g.det - g.arr) / 1e6).dropna() if len(g) else pd.Series(dtype=float)
    edge = np.where(d.side == "ask", d.fair_true - d.price, d.price - d.fair_true)
    summ = dict(data=data, mode=mode, X=X, hours=round(hrs, 2), detections=len(d), det_per_s=len(d) / hrs / 3600,
                precision_625=d.has625.mean(), precision_through=d.through.mean(),
                src625_share=(d.src == "625").mean(), precision_625_if_src625=d.has625[d.src == "625"].mean(),
                truth=len(g), truth_per_s=len(g) / hrs / 3600, recall=g.det.notna().mean() if len(g) else np.nan,
                edge_mean=np.nanmean(edge), edge_med=np.nanmedian(edge), vol_mean=d.vol.mean(),
                vol_mean_625=d.vol[d.has625].mean(),
                lat_ms_med=g_lat.median(), lat_ms_p90=g_lat.quantile(.9), det_age_ms_med=lat.median(),
                fair_cover=np.isfinite(fe).mean(), fair_err_med=np.nanmedian(fe), fair_err_p90=np.nanquantile(fe, .9),
                fair_err_p99=np.nanquantile(fe, .99), fair_err_gt_002=np.nanmean(fe > 0.02))
    os.makedirs(OUT, exist_ok=True)
    d.to_parquet(f"{OUT}/{data}_{mode}_detections.parquet")
    g.to_parquet(f"{OUT}/{data}_{mode}_truth.parquet")
    per = d.assign(edge=edge).groupby("stock").agg(det_per_min=("t", lambda v: len(v) / hrs / 60),
                                                    precision_625=("has625", "mean"), through=("through", "mean"),
                                                    edge=("edge", "mean"), vol=("vol", "mean"))
    rec = g.assign(found=g.det.notna()).groupby("stock").found.mean() if len(g) else None
    if rec is not None:
        per["recall"] = rec
    print(f"\n== {data} {mode} X={X}")
    print(per.round(3).to_string())
    return summ


def main(data="comp3", modes="event,10ms", X="0.05", hours="all"):
    rows = [run(data, m, float(X), hours) for m in modes.split(",")]
    r = pd.DataFrame(rows)
    os.makedirs(OUT, exist_ok=True)
    p = f"{OUT}/summary.csv"
    r.to_csv(p, mode="a", header=not os.path.exists(p), index=False)
    pd.set_option("display.width", 250)
    print(r.round(4).T.to_string())


if __name__ == "__main__":
    main(*sys.argv[1:])
