
"""Causal comp4 option census, volatility fit and virtual quote request estimates."""
import argparse
import json
import math
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from optisim.instruments import definitions
from optisim.strategies.option_valuation import option_value

FLOORS = (0.10, 0.15, 0.20)
YEAR_NS = 365 * 86400 * 10**9
RATE = 0.03


def asof(stamps, frame, column, max_age=None):
    if frame.empty:
        return np.full(len(stamps), np.nan)
    src = frame.timestamp_ns.to_numpy()
    idx = np.searchsorted(src, stamps, side="right") - 1
    chosen = np.maximum(0, idx)
    good = idx >= 0
    if max_age is not None:
        good &= stamps - src[chosen] <= max_age
    return np.where(good, frame[column].to_numpy()[chosen], np.nan)


def maker_pairs(orders, size, tolerance=100_000_000):
    entries = orders[orders.volume.eq(size)]
    sides = [entries[entries.side.eq(side)][["timestamp_ns", "price"]].rename(
        columns={"timestamp_ns": side + "_ns", "price": side}) for side in ("bid", "ask")]
    if any(side.empty for side in sides):
        return pd.DataFrame(columns=["timestamp_ns", "mid"])
    bid, ask = sides
    paired = []
    for left, right, t, other in ((bid, ask, "bid_ns", "ask_ns"), (ask, bid, "ask_ns", "bid_ns")):
        m = pd.merge_asof(left, right, left_on=t, right_on=other, direction="backward", tolerance=tolerance)
        m = m.dropna().loc[lambda r: r.bid.le(r.ask)]
        paired.append(pd.DataFrame({"timestamp_ns": m[t].astype("int64"), "mid": (m.bid + m.ask) / 2}))
    return pd.concat(paired).sort_values("timestamp_ns").drop_duplicates("timestamp_ns", keep="last")


def stock_fair(orders, sizes=(200, 500)):
    series = [maker_pairs(orders, size, 100_000_000) for size in sizes]
    stamps = np.unique(np.concatenate([s.timestamp_ns.to_numpy(dtype=np.int64) for s in series]))
    if len(stamps) == 0:
        return pd.DataFrame(columns=["timestamp_ns", "mid"])
    parts = np.array([asof(stamps, s, "mid", 5 * 10**9) for s in series])
    counts = np.isfinite(parts).sum(axis=0)
    return pd.DataFrame({"timestamp_ns": stamps[counts > 0],
                         "mid": (np.nansum(parts, axis=0)[counts > 0] / counts[counts > 0])})



def book(path, iid):
    """Rebuild BBO from all order events; the release snapshots cover its last ten minutes only."""
    from optisim.book import Book
    columns = ["timestamp_ns", "order_id", "side", "price", "volume", "action", "exchange_started_at"]
    o = pq.read_table(path, columns=columns, filters=[("instrument_id", "=", iid),
                                                    ("order_type", "=", "limit")]).to_pandas()
    o = o.sort_values("timestamp_ns", kind="stable")
    out = []
    b = Book(1)
    previous = session = None
    for ns, oid, side, price, lots, action, current in o.itertuples(index=False, name=None):
        if current != session:
            b = Book(1)
            session, previous = current, None
        if action == "new":
            b.add(oid, 0, 0 if side == "bid" else 1, round(100 * price), lots)
        else:
            b.update(oid, lots)
        bid, ask = b.best(0, 0), b.best(0, 1)
        if (bid, ask) != previous:
            bp, bv = bid if bid else (np.nan, 0)
            ap, av = ask if ask else (np.nan, 0)
            out.append((ns, bp / 100, ap / 100, bv, av))
            previous = bid, ask
    frame = pd.DataFrame(out, columns=["timestamp_ns", "bid", "ask", "bid_lots", "ask_lots"])
    frame = frame.drop_duplicates("timestamp_ns", keep="last")
    frame["mid"] = (frame["bid"] + frame["ask"]) / 2
    return frame


def actual_ioc_trades(folder, iid, start, end):
    cols = ["timestamp_ns", "order_id", "volume", "side", "action"]
    orders = pq.read_table(folder / "orders.parquet", columns=cols,
                           filters=[("instrument_id","=",iid), ("order_type","=","ioc"),
                                    ("timestamp_ns",">=",start), ("timestamp_ns","<",end)]).to_pandas()
    if orders.empty:
        return pd.DataFrame(columns=["timestamp_ns", "price", "volume", "aggressor_side"])
    start_orders = orders[orders.action.eq("new")]
    if iid.startswith("ASML"):
        start_orders = start_orders[start_orders.volume.between(40, 59)]
    terminal = orders[orders.action.eq("fill")].merge(
        start_orders[["order_id","volume"]], on="order_id", suffixes=("_remaining", "_new"))
    terminal["expected"] = terminal.volume_new - terminal.volume_remaining
    terminal = terminal[terminal.expected.gt(0) & ~terminal.duplicated(["timestamp_ns","side"], keep=False)]
    trades = pq.read_table(folder / "trades.parquet",
                           columns=["timestamp_ns", "price", "volume", "aggressor_side"],
                           filters=[("instrument_id","=",iid), ("timestamp_ns",">=",start),
                                    ("timestamp_ns","<",end)]).to_pandas()
    matched = trades.merge(terminal[["timestamp_ns","side","expected"]].rename(columns={"side":"aggressor_side"}),
                           on=["timestamp_ns","aggressor_side"])
    lots = matched.groupby(["timestamp_ns","aggressor_side"]).volume.transform("sum")
    return matched[lots.eq(matched.expected)]

def option_prices(spots, taus, strike, vol, kind):
    return np.fromiter((option_value(float(s), strike, float(t), RATE, vol, kind).price
                        if np.isfinite(s) and s > 0 and t > 0 else np.nan for s, t in zip(spots, taus)),
                       dtype=float, count=len(spots))


def fit_vol(spots, taus, mid, strike, kind, initial):
    keep = np.isfinite(spots) & np.isfinite(mid) & (taus > 0)
    spots, taus, mid = spots[keep], taus[keep], mid[keep]
    if not len(mid):
        return {}
    sample = np.linspace(0, len(mid)-1, min(len(mid), 2000), dtype=int)
    def loss(vol):
        e = mid[sample] - option_prices(spots[sample], taus[sample], strike, vol, kind)
        return float(np.mean(e**2))
    lo, hi = 0.05, 6.0
    for _ in range(24):
        a, b = (2 * lo + hi) / 3, (lo + 2 * hi) / 3
        if loss(a) < loss(b):
            hi = b
        else:
            lo = a
    fitted = (lo + hi) / 2
    fixed = mid - option_prices(spots, taus, strike, initial, kind)
    error = mid - option_prices(spots, taus, strike, fitted, kind)
    return dict(pairs=len(mid), fit_sigma=fitted, fixed_residual_median=float(np.median(fixed)),
                fixed_mae=float(np.mean(abs(fixed))), fitted_residual_median=float(np.median(error)),
                fitted_mae=float(np.mean(abs(error))))


def futures_index(frame, cash_series, weights, expiry):
    frame = frame.dropna(subset=["mid"]).copy()
    stamps = frame.timestamp_ns.to_numpy()
    if not len(stamps):
        return frame[["timestamp_ns", "mid"]]
    discounts = np.exp(-RATE * (expiry - stamps) / YEAR_NS)
    basket = sum(weight * asof(stamps, cash_series[iid], "mid", 5 * 10**9) for iid, weight in weights.items())
    future_mid = frame.mid.to_numpy()
    residual = future_mid - basket / discounts
    smoothed = np.full(len(stamps), np.nan)
    offset = last = None
    for i, (stamp, raw) in enumerate(zip(stamps, residual)):
        if math.isfinite(raw):
            offset = (raw if offset is None or stamp - last > 10e9 else
                      offset + (1 - 0.5 ** ((stamp - last) / 30e9)) * (raw - offset))
            last = stamp
            smoothed[i] = offset
    frame["mid"] = np.where(np.isfinite(smoothed), basket + smoothed * discounts, future_mid * discounts)
    return frame[["timestamp_ns", "mid"]]


def virtual_quotes(stamps, fair, bids, asks, bid_lots, ask_lots, iocs, tick, floor, hours):
    position = [[None, 0, None], [None, 0, None]]
    requests = fills = 0
    gross = net = 0.0
    competitive = [None, None]
    best_spells = []
    for t, f, bid, ask, vb, va in zip(stamps, fair, bids, asks, bid_lots, ask_lots):
        for i, sign, comp, opposite in ((0, 1, bid, ask), (1, -1, ask, bid)):
            old, lots, anchor = position[i]
            desired = None
            if math.isfinite(f) and math.isfinite(comp) and math.isfinite(opposite):
                raw = min(sign * f - floor, sign * comp + tick, sign * opposite - tick)
                limit = sign * math.floor(raw / tick + 1e-8) * tick
                if limit > 0:
                    desired = limit
            unsafe = old is not None and (desired is None or sign * (f - old) < floor - 1e-8
                                          or sign * (opposite - old) <= 1e-8)
            better = old is not None and sign * (comp - old) > 1e-8
            if old is not None and (unsafe or desired is not None and abs(desired - old) > 1e-8
                                    and (better or abs(f - anchor) >= tick / 2 - 1e-9)):
                requests += 1
                old, lots = None, 0
            if desired is not None and old is None:
                requests += 1
                old, lots, anchor = desired, 50, f
            is_best = old is not None and sign * (old - comp) > 1e-8
            if is_best and competitive[i] is None:
                competitive[i] = t
            elif not is_best and competitive[i] is not None:
                best_spells.append((t - competitive[i]) / 1e6)
                competitive[i] = None
            position[i] = [old, lots, anchor]
        for side, limit, volume, mark in iocs.get(t, ()):
            i, sign, comp, at_touch = (1, -1, ask, va) if side == "bid" else (0, 1, bid, vb)
            price, remaining, anchor = position[i]
            if price is None or sign * (price - limit) < -1e-8 or sign * (price - comp) < -1e-8:
                continue
            ahead = at_touch if abs(price - comp) < 1e-8 else 0
            got = min(remaining, max(0, volume - ahead))
            if got:
                fills += got
                gross += got * sign * (f - price)
                net += got * sign * ((mark if math.isfinite(mark) else f) - price)
                remaining -= got
                position[i] = [price if remaining else None, remaining, anchor]
    return {"floor": floor, "requests_h": requests / hours, "lots_h": fills / hours,
            "edge_h": gross / hours, "markout_1s_h": net / hours,
            "edge_per_request": net / requests if requests else 0.0,
            "best_spell_ms_p50": float(np.median(best_spells)) if best_spells else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("comp4"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--start", help="UTC inclusive start (warm-up inputs remain visible)")
    parser.add_argument("--end", help="UTC exclusive end")
    args = parser.parse_args()
    orders_file = args.data / "orders.parquet"
    all_names = pq.read_table(orders_file, columns=["instrument_id"], read_dictionary=["instrument_id"])
    names = sorted(set(all_names.column(0).combine_chunks().dictionary.to_pylist()))
    defs = definitions(names)
    kinds = {"STOCK_OPTION", "INDEX_OPTION"}
    options = [iid for iid, d in defs.items() if d.instrument_type.name in kinds]
    idx = next(d for d in defs.values() if d.index_id == "OB5X" and d.index_constituents)
    weights = {iid: weight / idx.index_divisor for iid, weight in idx.index_constituents.items()}
    orders = pq.read_table(orders_file,
                           columns=["timestamp_ns","instrument_id","price","volume","side","action","order_type"],
                           filters=[("instrument_id","in",options + list(weights)), ("action","=","new")]).to_pandas()
    orders = orders.sort_values("timestamp_ns", kind="stable")
    start = int(pd.Timestamp(args.start, tz="UTC").value) if args.start else int(orders.timestamp_ns.min())
    end = int(pd.Timestamp(args.end, tz="UTC").value) if args.end else int(orders.timestamp_ns.max()) + 1
    hours = (end - start) / 3.6e12
    limits = orders[orders.order_type.eq("limit")]
    cash = {iid: stock_fair(limits[limits.instrument_id.eq(iid)]) for iid in weights}
    index_ref = {}
    args.output.mkdir(parents=True, exist_ok=True)
    rows = []
    for iid in options:
        d = defs[iid]
        expiry = int(pd.Timestamp(d.expiry).value)
        option_kind = d.option_kind.name
        if d.instrument_type.name == "STOCK_OPTION":
            ref, vol = cash[d.base_instrument_id], 3.0
        else:
            future = next(n for n, f in defs.items() if f.instrument_type.name == "INDEX_FUTURE"
                          and f.index_id == d.index_id and f.expiry == d.expiry)
            if future not in index_ref:
                maker_orders = pq.read_table(orders_file, columns=["timestamp_ns","price","volume","side"],
                                             filters=[("instrument_id","=",future), ("action","=","new"),
                                                      ("order_type","=","limit")]).to_pandas().sort_values("timestamp_ns")
                makers = stock_fair(maker_orders, sizes=(100, 150))
                index_ref[future] = futures_index(makers, cash, weights, expiry)
            ref, vol = index_ref[future], 1.5

        def fair_at(stamps):
            return option_prices(asof(stamps, ref, "mid", 5 * 10**9), (expiry - stamps) / YEAR_NS,
                                 d.strike, vol, option_kind)

        own = orders[orders.instrument_id.eq(iid)]
        own = own[own.timestamp_ns.ge(start) & own.timestamp_ns.lt(end)]
        maker = own[own.order_type.eq("limit")]
        taker = own[own.order_type.eq("ioc")]
        clocks = taker.timestamp_ns.to_numpy()
        sign = np.where(taker.side.eq("bid"), 1.0, -1.0)
        markouts = {}
        ahead = {}
        for sec in (1,2,5):
            f = fair_at(clocks + sec * 10**9)
            f = np.where(clocks + sec * 10**9 < end, f, np.nan)
            ok = np.isfinite(f)
            edge = sign * (f - taker.price.to_numpy())
            markouts[str(sec)] = float(np.average(edge[ok], weights=taker.volume.to_numpy()[ok])) if ok.any() else None
            if sec == 1:
                for t, side, p, q, m in zip(clocks, taker.side, taker.price, taker.volume, f):
                    ahead.setdefault(t, []).append((side, p, q, m))
        matched = actual_ioc_trades(args.data, iid, start, end)
        actual_markouts = {}
        trade_clock = matched.timestamp_ns.to_numpy(dtype=np.int64)
        trade_sign = np.where(matched.aggressor_side.eq("bid"), 1.0, -1.0)
        for seconds in (1, 2, 5):
            horizon = trade_clock + seconds * 10**9
            value = fair_at(horizon)
            ok = np.isfinite(value) & (horizon < end)
            edge = trade_sign * (value - matched.price.to_numpy())
            actual_markouts[str(seconds)] = float(np.average(edge[ok], weights=matched.volume.to_numpy()[ok])) if ok.any() else None
        pairs = pd.concat([maker_pairs(maker, s, 100_000_000 if s != 100 else 3 * 10**9)
                           for s in (20, 50, 100)]).sort_values("timestamp_ns")
        mt = pairs.timestamp_ns.to_numpy(dtype=np.int64)
        fit = fit_vol(asof(mt, ref, "mid", 5 * 10**9), (expiry-mt)/YEAR_NS,
                      pairs.mid.to_numpy(), d.strike, option_kind, vol)
        pb = book(orders_file, iid)
        pb = pb[pb.timestamp_ns.ge(start) & pb.timestamp_ns.lt(end)]
        stamps = np.union1d(np.union1d(pb.timestamp_ns.to_numpy(), clocks),
                            ref.loc[ref.timestamp_ns.ge(start) & ref.timestamp_ns.lt(end), "timestamp_ns"].to_numpy())
        fair = fair_at(stamps)
        b, a, bv, av = (asof(stamps, pb, col) for col in ("bid","ask","bid_lots","ask_lots"))
        estimates = [virtual_quotes(stamps, fair, b, a, bv, av, ahead, d.tick_size, fl, hours) for fl in FLOORS]
        rhythm = {str(s): float(np.median(np.diff(g.timestamp_ns.to_numpy())) / 1e6)
                  for s, g in maker[maker.volume.isin([20,50,100])].groupby("volume") if len(g) > 1}
        best = max(estimates, key=lambda x: x["edge_per_request"])
        row = dict(instrument=iid, sigma=vol, **fit, ioc_h=len(taker)/hours, ioc_lots_h=taker.volume.sum()/hours,
                   taker_limit_markouts=markouts, taker_trade_markouts=actual_markouts, matched_taker_lots=int(matched.volume.sum()), maker_period_ms_p50=rhythm, best_floor=best["floor"],
                   best_edge_per_request=best["edge_per_request"], estimates=estimates)
        rows.append(row)
        print(iid, "sigma", round(fit.get("fit_sigma", float("nan")), 3), "score", round(best["edge_per_request"], 3),
              "req/h", round(best["requests_h"]), flush=True)
    rows.sort(key=lambda r: -r["best_edge_per_request"])
    (args.output/"measurements.json").write_text(json.dumps({"start_ns": start, "end_ns": end, "hours": hours,
                                                            "ranked": rows}, indent=2))
    score_rows = {r["instrument"]: [round(a["edge_per_request"], 6) for a in r["estimates"]] for r in rows}
    (args.output/"option_scores.json").write_text(json.dumps(score_rows, indent=2))
    compact = [dict(instrument=r["instrument"], fit_sigma=r.get("fit_sigma"),
                    fixed_mid_residual=r.get("fixed_residual_median"), fitted_mid_residual=r.get("fitted_residual_median"),
                    iocs_per_h=r["ioc_h"], markout_1s=r["taker_trade_markouts"]["1"],
                    markout_2s=r["taker_trade_markouts"]["2"], markout_5s=r["taker_trade_markouts"]["5"],
                    best_floor=r["best_floor"], best_score=r["best_edge_per_request"],
                    **{f"req_h_{n}": x["requests_h"] for n,x in zip(("10","15","20"),r["estimates"])})
               for r in rows]
    pd.DataFrame(compact).to_csv(args.output/"ranking.csv", index=False)


if __name__ == "__main__":
    main()
