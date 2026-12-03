"""Quick checks on comp2/: stock bot-pair fairs -> OB5X index; ETF / OB5X futures makers vs that fair
(and a refit of the index weights); taker IOC rates and 5 s markout, busy (10-15 UTC) vs quiet."""
import numpy as np, pandas as pd
from optisim.instruments import EXPIRIES, ESTIMATED_WEIGHTS

STOCKS = ["AAPL", "ASML", "NVDA", "SAP", "TSLA"]
o = pd.read_parquet("comp2/orders.parquet", columns=["timestamp_ns", "instrument_id", "price", "volume", "side",
                                                      "action", "order_type"])
T0, T1 = o.timestamp_ns.min() + 60_000_000_000, o.timestamp_ns.max() - 10_000_000_000
grid = np.arange(T0, T1, 1_000_000_000).astype("int64")
lim = o[(o.action == "new") & (o.order_type == "limit")]


def last_at(x, ts):
    x = x[["timestamp_ns", "price"]].drop_duplicates("timestamp_ns", keep="last")
    return pd.merge_asof(pd.DataFrame({"timestamp_ns": ts}), x, on="timestamp_ns").price.values


def pair_fair(inst, sizes, ts):
    a = lim[lim.instrument_id == inst].sort_values("timestamp_ns")
    mids = [(last_at(a[(a.volume == v) & (a.side == "bid")], ts) + last_at(a[(a.volume == v) & (a.side == "ask")], ts)) / 2
            for v in sizes]
    return np.nanmedian(np.vstack(mids), axis=0)


def g(inst, ts):
    return np.exp(0.03 * (EXPIRIES[inst.split("_")[1]].timestamp() - ts / 1e9) / (365 * 86400))


S = {s: pair_fair(s, (500, 200, 625), grid) for s in STOCKS}
X = sum(ESTIMATED_WEIGHTS[s] * S[s] for s in STOCKS) / 1000
etf = pair_fair("OB5X_ETF", (500, 750), grid)
print(f"ETF maker mid - (2.5 + 0.25 X):  mean {np.nanmean(etf - 2.5 - 0.25 * X):+.4f}  sd {np.nanstd(etf - 2.5 - 0.25 * X):.4f}")
for f in ["OB5X_202703_F", "OB5X_202706_F", "OB5X_202709_F"]:
    fm = pair_fair(f, (100, 150), grid)
    r = fm - X * g(f, grid)
    print(f"{f} maker mid - X*g:  mean {np.nanmean(r):+.4f}  sd {np.nanstd(r):.4f}")
# refit: ETF maker mid = 2.5 + 0.25 * sum(w S)/1000  ->  4000 (etf - 2.5) = sum w S
ok = ~np.isnan(etf) & ~np.isnan(np.vstack(list(S.values()))).any(axis=0)
A = np.vstack([S[s][ok] for s in STOCKS]).T
w, *_ = np.linalg.lstsq(A, 4000 * (etf[ok] - 2.5), rcond=None)
print("refit weights:", {s: round(x, 2) for s, x in zip(STOCKS, w)}, " estimated:", ESTIMATED_WEIGHTS)
resid = 2.5 + 0.25 * (A @ w) / 1000 - etf[ok]
print(f"  refit ETF residual sd {resid.std():.4f}")

# taker IOCs: rate per minute (busy / quiet) and 5 s markout vs the maker-pair fair
hour = pd.to_datetime(o.timestamp_ns).dt.hour
for inst, vol, sizes in [("ASML_202703_F", 50, (100, 150)), ("ASML_DUAL", 50, None), ("OB5X_ETF", 500, (500, 750)),
                         ("OB5X_202703_F", 50, (100, 150))]:
    x = o[(o.instrument_id == inst) & (o.action == "new") & (o.order_type == "ioc") & (o.volume == vol)]
    h = pd.to_datetime(x.timestamp_ns).dt.hour
    busy = (h >= 10) & (h < 15)
    rate_b = busy.sum() / (5 * 60)
    rate_q = (~busy).sum() / ((o.timestamp_ns.max() - o.timestamp_ns.min()) / 60e9 - 5 * 60)
    ts = x.timestamp_ns.values
    fair = pair_fair("ASML", (500, 200, 625), ts) if sizes is None else pair_fair(inst, sizes, ts)
    fair5 = pair_fair("ASML", (500, 200, 625), ts + 5_000_000_000) if sizes is None else pair_fair(inst, sizes, ts + 5_000_000_000)
    sgn = np.where(x.side.values == "bid", 1, -1)
    print(f"{inst} {vol}-lot IOC: {rate_b:.0f}/min busy, {rate_q:.0f}/min quiet; markout 5s {np.nanmean(sgn * (fair5 - fair)):+.4f}")
