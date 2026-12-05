"""comp2/: who takes liquidity in the stocks, and would quoting them pay?

Per stock, IOCs (the 'new' row of each) split by size: 20 lots (the exchange's taker bot) and >= 90 lots.
Per class: count/h and lots/h by UTC hour; mid markout at 1/2/5 s in the IOC's direction (positive = the
taker was right = what a maker loses); willingness = share of IOCs whose limit price reaches fair +/- d
(buy: price >= fair + d), d = 0.02/0.05/0.10/0.15, with fair = the book mid just before the IOC.

Mid: book rebuilt from the limit-order rows (optisim.book.Book), BBO mid after every event; the first
60 s are dropped (orders resting before the data starts are missing).

Floor prior per stock: argmax over d of sum_class lots/h * share(d) * (d - markout_2s | reach >= d), the edge an
IOC that reaches our quote pays minus what the mid does against us over 2 s. Skipped (not quoted) when
the 90+ class's 2 s markout exceeds SKIP_MARKOUT.

    python -m optisim.experiments.stock_iocs [data_dir]   (default comp2) -> runs/stock_iocs[_<data_dir>]/{hourly,summary,priors}.csv/json;
    only comp2 writes the repo priors.json "stocks" (enabled only if it also pays on VALIDATE). A third class "other" (all other sizes) is reported, not used for the floor.
"""
import json
import os
import sys

import numpy as np
import pandas as pd

from optisim.book import Book
from optisim.data import BID, ASK

STOCKS = ["ASML", "SAP", "AAPL", "NVDA", "TSLA", "MU", "PLTR", "RDDT", "SNDK", "UBER"]
DS = (0.02, 0.05, 0.10, 0.15)
HS = (1, 2, 5)
SKIP_MARKOUT = 0.03
OUT = "runs/stock_iocs"
PRIORS = "priors.json"
VALIDATE = ("comp3",)               # run these first: python -m optisim.experiments.stock_iocs comp3


def mid_series(x):
    """x: one instrument's rows, time-ordered. -> (ts, mid) arrays, one entry per BBO change."""
    b = Book(1)
    ts_out, mid_out, last = [], [], None
    for t, oid, px, vol, side, action, otype in zip(x.timestamp_ns.values, x.order_id.values, x.price.values,
                                                    x.volume.values, x.side.values, x.action.values,
                                                    x.order_type.values):
        if otype != "limit":
            continue
        if action == "new":
            if vol > 0:
                b.add(oid, 0, BID if side == "bid" else ASK, int(round(px * 100)), int(vol))
        else:
            b.update(oid, 0 if action in ("cancelled", "fill") else int(vol))
        bb, ba = b.best(0, BID), b.best(0, ASK)
        m = None if bb is None or ba is None else (bb[0] + ba[0]) / 200
        if m != last and m is not None:
            if ts_out and ts_out[-1] == t:
                mid_out[-1] = m
            else:
                ts_out.append(t)
                mid_out.append(m)
            last = m
    return np.array(ts_out, dtype="int64"), np.array(mid_out)


def at(ts, mid, q, strict):
    """mid in force at times q (strict: last change before q, else at or before q)."""
    i = np.searchsorted(ts, q, side="left" if strict else "right") - 1
    out = np.where(i >= 0, mid[np.clip(i, 0, None)], np.nan)
    return out


def main(data="comp2"):
    out = OUT if data == "comp2" else f"{OUT}_{data}"
    os.makedirs(out, exist_ok=True)
    o = pd.read_parquet(f"{data}/orders.parquet", filters=[("instrument_id", "in", STOCKS)],
                        columns=["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action",
                                 "order_type"])
    t_start = o.timestamp_ns.min() + 60_000_000_000
    t_end = o.timestamp_ns.max() - 10_000_000_000
    hours_total = (t_end - t_start) / 3.6e12
    hourly, summary, priors = [], [], {}
    for s in STOCKS:
        x = o[o.instrument_id == s].sort_values("timestamp_ns", kind="stable")
        ts, mid = mid_series(x)
        ioc = x[(x.order_type == "ioc") & (x.action == "new") & (x.timestamp_ns >= t_start) & (x.timestamp_ns < t_end)]
        cls = np.where(ioc.volume == 20, "20", np.where(ioc.volume >= 90, "90+", "other"))
        ioc = ioc.assign(cls=cls)
        t = ioc.timestamp_ns.values
        sgn = np.where(ioc.side.values == "bid", 1.0, -1.0)
        m0 = at(ts, mid, t, strict=True)
        ioc = ioc.assign(sgn=sgn, m0=m0, reach=sgn * (ioc.price.values - m0),
                         hour=pd.to_datetime(t, utc=True).hour)
        for h in HS:
            ioc[f"mo{h}"] = sgn * (at(ts, mid, t + h * 1_000_000_000, strict=False) - m0)
        val = {d: 0.0 for d in DS}
        rec = {}
        for c, g in ioc.groupby("cls"):
            for hr, gh in g.groupby("hour"):
                lo = max(t_start, gh.timestamp_ns.min() // 3_600_000_000_000 * 3_600_000_000_000)
                span = min(t_end, lo + 3_600_000_000_000) - lo
                hourly.append(dict(stock=s, cls=c, hour=hr, n_per_h=len(gh) / (span / 3.6e12),
                                   lots_per_h=gh.volume.sum() / (span / 3.6e12)))
            r = dict(stock=s, cls=c, n_per_h=len(g) / hours_total, lots_per_h=g.volume.sum() / hours_total,
                     avg_lots=g.volume.mean())
            for h in HS:
                r[f"mo{h}s"] = np.nanmean(g[f"mo{h}"])
            for d in DS:
                hit = g.reach >= d - 1e-9
                r[f"w{d:.2f}"] = np.mean(hit)
                r[f"mo2|{d:.2f}"] = np.nanmean(g.mo2[hit]) if hit.any() else np.nan   # IOCs that reach d only
                if hit.any() and c != "other":
                    val[d] += r["lots_per_h"] * r[f"w{d:.2f}"] * (d - r[f"mo2|{d:.2f}"])
            summary.append(r)
            rec[c] = r
        big = rec.get("90+")
        skip = big is not None and big["mo2s"] > SKIP_MARKOUT
        best = max(DS, key=lambda d: val[d])
        priors[s] = dict(floor=best, enabled=bool(not skip and val[best] > 0),
                         value_per_h={f"{d:.2f}": round(float(val[d]), 1) for d in DS},
                         mo2s_90=None if big is None else round(float(big["mo2s"]), 4),
                         mo2s_20=None if "20" not in rec else round(float(rec["20"]["mo2s"]), 4))
        print(s, priors[s], flush=True)
    pd.DataFrame(hourly).to_csv(f"{out}/hourly.csv", index=False)
    pd.DataFrame(summary).to_csv(f"{out}/summary.csv", index=False)
    json.dump(priors, open(f"{out}/priors.json", "w"), indent=1)
    if data != "comp2":
        return
    # enabled only if it also pays on every validation set (user, 5 Dec: TSLA paid on comp2 only)
    for v in VALIDATE:
        other = json.load(open(f"{OUT}_{v}/priors.json"))
        for s in priors:
            priors[s]["enabled"] = priors[s]["enabled"] and other[s]["enabled"]
            priors[s][f"enabled_{v}"] = other[s]["enabled"]
    p = json.load(open(PRIORS)) if os.path.exists(PRIORS) else {}
    p["stocks"] = {"source": "optisim/experiments/stock_iocs.py: floor from comp2, enabled only if it pays on comp2 "
                             "and " + ", ".join(VALIDATE), "skip_if_mo2s_90_above": SKIP_MARKOUT, **priors}
    json.dump(p, open(PRIORS, "w"), indent=1)


if __name__ == "__main__":
    main(*sys.argv[1:])
