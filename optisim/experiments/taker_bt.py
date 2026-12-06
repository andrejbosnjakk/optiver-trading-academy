"""comp2 / comp3: taker backtest on stale maker quotes (event driven; the tick-grid backtester is too coarse for ~40 ms
opportunities).

fair(stock) = mean of the pair mids (latest new limit bid / ask) of the maker bots other than the 625-lot one
(standalone stocks: 200 / 300 lots; TSLA, NVDA, AAPL, ASML, SAP: 200 / 500). ioc_features.py: the 90+ IOC flow hits the 625 bot's
quotes, 0.12 better than this fair, and this fair does not move the taker's way afterwards (-0.002 over 2 s).

Per configuration (latency L, edge X), all run in one pass over the merged feed of the 7 stocks:
  trigger  after any event in a stock: best ask <= fair_skewed - X (buy) or best bid >= fair_skewed + X (sell),
           fair_skewed = fair - K_SKEW * pos; not while our previous IOC in that stock is in flight;
           at most RATE IOCs per rolling second over all stocks.
  IOC      arrives at t + L, limit price fair_skewed -/+ X fixed at the trigger, size <= 95 and |pos| <= 95;
           fills against the book as history left it at t + L (orders we already took from are reduced by
           what we took), best price first.
  gone     nothing fillable at arrival: 'taken' = the trigger's head order was filled by someone else,
           'cancelled' = it was cancelled / replaced, 'moved' = still there but no longer >= X (fair moved).
  pnl      cash + position marked at fair; per hour; also the 2 s markout of our fills vs fair.

    python -m optisim.experiments.taker_bt [data_dir] [latencies_ms, e.g. 10,25,50]
        -> runs/taker_bt[_<data>][_lat<...>]/{summary.csv, fills.parquet}
"""
import os
import sys
from collections import deque

import numpy as np
import pandas as pd

from optisim.book import Book
from optisim.data import BID, ASK

TARGET = ["MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA", "AAPL", "ASML", "SAP"]
FAIR_BOTS = {s: (200, 300) for s in ["MU", "PLTR", "RDDT", "SNDK", "UBER"]}
FAIR_BOTS.update({s: (200, 500) for s in ["TSLA", "NVDA", "AAPL", "ASML", "SAP"]})
LATENCIES_MS = (2, 5)
EDGES = (0.03, 0.05, 0.08)
MAX_LOTS = 95
K_SKEW = 0.0005          # fair shift per lot of position (0.0475 at 95 lots)
RATE = 20


class Cfg:
    def __init__(self, lat_ms, x):
        self.lat, self.x = int(lat_ms * 1e6), x
        self.pos = {s: 0 for s in TARGET}
        self.cash = {s: 0.0 for s in TARGET}
        self.taken = {}                       # historical order id -> lots we took from it
        self.inflight = {}                    # stock -> pending IOC dict
        self.sent = deque()
        self.n = {"trig": 0, "filled": 0, "taken": 0, "cancelled": 0, "moved": 0, "rate_skip": 0}
        self.fills = []


def main(data="comp3", latencies=None):
    lats = LATENCIES_MS if latencies is None else tuple(float(v) for v in latencies.split(","))
    out = "runs/taker_bt" + ("" if data == "comp3" else f"_{data}") + ("" if latencies is None else f"_lat{latencies.replace(',', '-')}")
    os.makedirs(out, exist_ok=True)
    o = pd.read_parquet(f"{data}/orders.parquet", filters=[("instrument_id", "in", TARGET), ("order_type", "==", "limit")],
                        columns=["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action"])
    o = o.sort_values("timestamp_ns", kind="stable")
    t_start, t_end = o.timestamp_ns.min() + 60 * 10**9, o.timestamp_ns.max() - 10 * 10**9
    idx = {s: i for i, s in enumerate(TARGET)}
    book = Book(len(TARGET))
    last_act = {}                                     # order id -> last action
    bot_px = {(s, b, sd): np.nan for s in TARGET for b in FAIR_BOTS[s] for sd in ("bid", "ask")}
    fair = {s: np.nan for s in TARGET}
    fair_hist = {s: ([], []) for s in TARGET}        # for markouts
    cfgs = [Cfg(l, x) for l in lats for x in EDGES]
    pend = []                                          # (arrival ns, cfg index, stock)

    def fillable(c, i, side, limit_tick):
        """[(order id, tick, lots)] we could take on the opposite side up to limit_tick, best first."""
        opp = ASK if side == "buy" else BID
        res = []
        for key in book.keys[i][opp]:
            tick = -key if opp == BID else key
            if (side == "buy" and tick > limit_tick) or (side == "sell" and tick < limit_tick):
                break
            for oid in book.levels[i][opp][key].orders:
                left = book.orders[oid][3] - c.taken.get(oid, 0)
                if left > 0:
                    res.append((oid, tick, left))
        return res

    def resolve(now):
        while pend and pend[0][0] <= now:
            arr, ci, s = pend.pop(0)
            c = cfgs[ci]
            p = c.inflight.pop(s)
            i = idx[s]
            want = min(MAX_LOTS, MAX_LOTS - c.pos[s] if p["side"] == "buy" else MAX_LOTS + c.pos[s])
            got = 0
            for oid, tick, left in fillable(c, i, p["side"], p["limit"]):
                q = min(left, want - got)
                if q <= 0:
                    break
                c.taken[oid] = c.taken.get(oid, 0) + q
                got += q
                sg = 1 if p["side"] == "buy" else -1
                c.pos[s] += sg * q
                c.cash[s] -= sg * q * tick / 100
                c.fills.append((arr, s, sg, tick / 100, q, p["fair"], p["t"]))
            if got:
                c.n["filled"] += 1
            else:
                a = last_act.get(p["head"])
                c.n["taken" if a in ("fill", "partialFill") else "cancelled" if a == "cancelled" or
                    p["head"] not in book.orders else "moved"] += 1

    insts, oids, pxs, vols, sides, acts, tss = (o.instrument_id.values, o.order_id.values, o.price.values,
                                                 o.volume.values, o.side.values, o.action.values, o.timestamp_ns.values)
    for n in range(len(o)):
        t = tss[n]
        if pend and pend[0][0] < t:
            resolve(t - 1)
        s, oid, side, act = insts[n], oids[n], sides[n], acts[n]
        i = idx[s]
        if act == "new":
            if vols[n] > 0:
                book.add(oid, i, BID if side == "bid" else ASK, int(round(pxs[n] * 100)), int(vols[n]))
            if (s, vols[n], side) in bot_px:
                bot_px[(s, vols[n], side)] = pxs[n]
                f = np.mean([(bot_px[(s, b, "bid")] + bot_px[(s, b, "ask")]) / 2 for b in FAIR_BOTS[s]])
                if f != fair[s]:
                    fair[s] = f
                    fair_hist[s][0].append(t)
                    fair_hist[s][1].append(f)
        else:
            book.update(oid, 0 if act in ("cancelled", "fill") else int(vols[n]))
        last_act[oid] = act
        if t < t_start or t >= t_end or np.isnan(fair[s]):
            continue
        bb, ba = book.best(i, BID), book.best(i, ASK)
        if bb and ba and bb[0] >= ba[0]:
            continue            # a crossing limit order before its fill rows: that liquidity is already going
        for ci, c in enumerate(cfgs):
            if s in c.inflight:
                continue
            fs = fair[s] - K_SKEW * c.pos[s]
            side = None
            if ba and ba[0] / 100 <= fs - c.x + 1e-9 and c.pos[s] < MAX_LOTS:
                side, limit, opp_key = "buy", int(np.floor((fs - c.x) * 100 + 1e-6)), ba[0]
            elif bb and bb[0] / 100 >= fs + c.x - 1e-9 and c.pos[s] > -MAX_LOTS:
                side, limit, opp_key = "sell", int(np.ceil((fs + c.x) * 100 - 1e-6)), -bb[0]
            if side is None:
                continue
            if not fillable(c, i, side, limit):
                continue                                   # only liquidity we already took
            while c.sent and c.sent[0] <= t - 10**9:
                c.sent.popleft()
            c.n["trig"] += 1
            if len(c.sent) >= RATE:
                c.n["rate_skip"] += 1
                continue
            c.sent.append(t)
            head = next(iter(book.levels[i][ASK if side == "buy" else BID][opp_key].orders))
            c.inflight[s] = dict(side=side, limit=limit, fair=fair[s], t=t, head=head)
            pend.append((t + c.lat, ci, s))
            pend.sort()
    resolve(np.iinfo("int64").max)

    hours = (t_end - t_start) / 3.6e12
    fh = {s: (np.array(a, dtype="int64"), np.array(b)) for s, (a, b) in fair_hist.items()}

    def fair_at(s, q):
        ts, v = fh[s]
        j = np.searchsorted(ts, q, side="right") - 1
        return np.where(j >= 0, v[np.clip(j, 0, None)], np.nan)

    rows, allf, stock_rows = [], [], []
    for c in cfgs:
        f = pd.DataFrame(c.fills, columns=["t", "stock", "sgn", "px", "lots", "fair_trig", "t_trig"])
        per = {s: c.cash[s] + c.pos[s] * fair_at(s, np.array([t_end]))[0] for s in TARGET}
        pnl = sum(per.values())
        for s in TARGET:
            stock_rows.append(dict(latency_ms=c.lat / 1e6, X=c.x, stock=s, pnl_per_h=per[s] / hours,
                                   lots_per_h=f.lots[f.stock == s].sum() / hours))
        edge = (f.sgn * (f.fair_trig - f.px) * f.lots).sum() if len(f) else 0.0
        mo2 = []
        for s, g in f.groupby("stock"):
            mo2.append((g.sgn * (fair_at(s, g.t.values + 2 * 10**9) - fair_at(s, g.t.values)) * g.lots).sum())
        gone = c.n["taken"] + c.n["cancelled"] + c.n["moved"]
        sent = c.n["filled"] + gone
        rows.append(dict(latency_ms=c.lat / 1e6, X=c.x, pnl_per_h=pnl / hours, edge_per_h=edge / hours,
                         fair_move_2s_per_lot=(sum(mo2) / f.lots.sum()) if len(f) else np.nan,
                         lots_per_h=f.lots.sum() / hours, iocs_per_h=sent / hours, fill_rate=c.n["filled"] / max(sent, 1),
                         gone_taken=c.n["taken"] / max(sent, 1), gone_cancelled=c.n["cancelled"] / max(sent, 1),
                         gone_moved=c.n["moved"] / max(sent, 1), rate_skipped=c.n["rate_skip"] / max(c.n["trig"], 1),
                         end_pos=dict(c.pos)))
        allf.append(f.assign(latency_ms=c.lat / 1e6, X=c.x))
    r = pd.DataFrame(rows)
    r.to_csv(f"{out}/summary.csv", index=False)
    ps = pd.DataFrame(stock_rows)
    ps.to_csv(f"{out}/per_stock.csv", index=False)
    pd.concat(allf).to_parquet(f"{out}/fills.parquet")
    pd.set_option("display.width", 250)
    print(r.drop(columns="end_pos").round(4).to_string(index=False))
    print(ps.pivot_table(index="stock", columns=["latency_ms", "X"], values="pnl_per_h").round(0).to_string())


if __name__ == "__main__":
    main(*sys.argv[1:])
