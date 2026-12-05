"""comp3/: who is BlackFriday trading with, and as taker or maker?

Input: runs/blackfriday/trades_pasted.csv, BlackFriday's trades 20:28:30-20:28:52 UTC as the Optibook UI shows them
(local time = UTC+1; buyer / seller names). comp3's own feed has no names.

Each pasted trade is matched to a comp3 trade (same instrument, price, volume, UTC second; one-to-one in time
order). At the trade's timestamp the order rows give the resting order (opposite the aggressor side, at the
trade price, its remaining volume dropping by the trade volume) and the aggressor's order (the latest 'new'
row on the aggressor side at or before the trade). For both: order type, size when sent, and age at the trade.

    python -m optisim.experiments.blackfriday      -> runs/blackfriday/matched.csv + summary on stdout
"""
import numpy as np
import pandas as pd

IN = "runs/blackfriday/trades_pasted.csv"
OUT = "runs/blackfriday/matched.csv"
T0, T1 = pd.Timestamp("2026-12-05 20:28:29", tz="UTC").value, pd.Timestamp("2026-12-05 20:28:54", tz="UTC").value


def main():
    p = pd.read_csv(IN)
    utc = pd.to_datetime("2026-12-05 " + p.time_local).dt.tz_localize("UTC") - pd.Timedelta(hours=1)
    p["sec"] = (utc - pd.Timestamp(0, tz="UTC")) // pd.Timedelta(seconds=1)
    p = p.iloc[::-1].reset_index(drop=True)      # pasted newest first
    t = pd.read_parquet("comp3/trades.parquet")
    t = t[(t.timestamp_ns >= T0) & (t.timestamp_ns < T1)].reset_index(drop=True)
    t["sec"] = t.timestamp_ns // 10**9
    o = pd.read_parquet("comp3/orders.parquet", filters=[("instrument_id", "in", sorted(p.instrument.unique()))],
                        columns=["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action",
                                 "order_type"])
    first = o[o.action == "new"].drop_duplicates("order_id").set_index("order_id")   # size / time / type when sent
    o = o[(o.timestamp_ns >= T0 - 60 * 10**9) & (o.timestamp_ns < T1)]
    used, rows = set(), []
    for _, r in p.iterrows():
        c = t[(t.instrument_id == r.instrument) & (np.isclose(t.price, r.price)) & (t.volume == r.volume)
              & (t.sec.between(r.sec - 1, r.sec + 1)) & (~t.index.isin(used))]
        if c.empty:
            rows.append(dict(r, matched=False))
            continue
        c = c.iloc[(c.sec - r.sec).abs().argsort()].iloc[[0]]
        tr = c.iloc[0]
        used.add(c.index[0])
        ag = tr.aggressor_side
        rest_side = "ask" if ag == "bid" else "bid"
        at = o[(o.instrument_id == r.instrument) & (o.timestamp_ns == tr.timestamp_ns)]
        rest = at[(at.side == rest_side) & np.isclose(at.price, tr.price) & at.action.isin(["fill", "partialFill"])]
        agg = at[(at.side == ag) & at.action.isin(["fill", "partialFill", "cancelled"])]
        bf_buys = r.buyer == "BlackFriday"
        d = dict(r, matched=True, ts=tr.timestamp_ns, aggressor=ag,
                 bf_role="taker" if (ag == "bid") == bf_buys else "maker",
                 counterparty=r.seller if bf_buys else r.buyer)
        for name, x in (("rest", rest), ("agg", agg)):
            if len(x):
                oid = x.order_id.iloc[0]
                f = first.loc[oid] if oid in first.index else None
                d.update({f"{name}_oid": oid, f"{name}_type": None if f is None else f.order_type,
                          f"{name}_size": None if f is None else f.volume,
                          f"{name}_age_ms": None if f is None else (tr.timestamp_ns - f.timestamp_ns) / 1e6,
                          f"{name}_n": len(x)})
        rows.append(d)
    m = pd.DataFrame(rows)
    m.to_csv(OUT, index=False)
    print(f"matched {m.matched.sum()} / {len(m)}")
    m = m[m.matched]
    stock = m.instrument.isin(["MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA", "AAPL"])
    for name, g in (("standalone + NVDA/TSLA/AAPL", m[stock]), ("everything else", m[~stock])):
        print(f"\n== {name}: {len(g)} trades, BlackFriday {dict(g.bf_role.value_counts())}")
        for role, gr in g.groupby("bf_role"):
            mk = "rest" if role == "taker" else "agg"     # the other side's order
            own = "agg" if role == "taker" else "rest"
            print(f"  BlackFriday {role}: own order type {dict(gr[own + '_type'].value_counts())}, "
                  f"own size {dict(gr[own + '_size'].value_counts().head(6))}")
            print(f"    counterparties {dict(gr.counterparty.value_counts().head(8))}")
            print(f"    their order type {dict(gr[mk + '_type'].value_counts())}, "
                  f"size {dict(gr[mk + '_size'].value_counts().head(6))}")
            print(f"    their order age ms: median {gr[mk + '_age_ms'].median():.0f}, "
                  f"p10 {gr[mk + '_age_ms'].quantile(.1):.0f}, p90 {gr[mk + '_age_ms'].quantile(.9):.0f}")
    print("\nper counterparty (stocks): BlackFriday role, the counterparty's order sizes")
    for cp, g in m[stock].groupby("counterparty"):
        sz = np.where(g.bf_role == "taker", g.rest_size, g.agg_size)
        tp = np.where(g.bf_role == "taker", g.rest_type, g.agg_type)
        print(f"  {cp:22s} n={len(g):3d} BF {dict(g.bf_role.value_counts())}  sizes {dict(pd.Series(sz).value_counts().head(5))}"
              f"  types {dict(pd.Series(tp).value_counts())}")


if __name__ == "__main__":
    main()
