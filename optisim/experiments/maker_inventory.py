"""comp2/: do the futures makers (100/150-lot limit orders) skew their quotes by their own inventory?

inventory(t) = cumulative signed fills of orders that started at 100 or 150 lots (bought minus sold; a fill
= the drop in remaining volume on a partialFill / fill row), per instrument, from the start of the data
(the true starting inventory is unknown: only changes are meaningful).
offset(t) = makers' pair mid - stock-based fair (index futures: X e^{r tau} with the instruments.json
weights; ASML futures: fair(ASML) e^{r tau}), 1 s grid.

Inventory is a random walk, so level correlations are reported but not trusted; the tests are on changes:
slope of the 60 s offset change on the 60 s inventory change (shift per 100 lots), and the
cross-correlation of 10 s changes at leads/lags (lag > 0: inventory changes first).
"""
import numpy as np
import pandas as pd

from optisim.instruments import definitions

exec(open("optisim/experiments/verify_comp2.py").read().split("S = {s:")[0])   # o, lim, grid, pair_fair, g, STOCKS
W = definitions(["OB5X_ETF"])["OB5X_ETF"].index_constituents
S = {s: pair_fair(s, (500, 200, 625), grid) for s in STOCKS}
X = sum(W[s] * S[s] for s in STOCKS) / 1000
t_grid = pd.to_datetime(grid, utc=True)
WIN = (t_grid >= pd.Timestamp("2026-12-03 11:45", tz="UTC")) & (t_grid < pd.Timestamp("2026-12-03 12:20", tz="UTC"))
busy = (t_grid.hour >= 10) & (t_grid.hour < 15)


FUTS = ["OB5X_202703_F", "OB5X_202706_F", "OB5X_202709_F", "ASML_202703_F", "ASML_202706_F", "ASML_202709_F"]
OF = pd.read_parquet("comp2/orders.parquet", columns=["timestamp_ns", "instrument_id", "order_id", "volume", "side",
                                                      "action", "order_type"],
                     filters=[("instrument_id", "in", FUTS)])


def inventory(inst, sizes=(100, 150)):
    x = OF[OF.instrument_id == inst].sort_values(["order_id", "timestamp_ns"])
    start = x[x.action == "new"].groupby("order_id").volume.first()
    x = x[x.order_id.isin(start[start.isin(sizes)].index) & (x.order_type == "limit")]
    prev = x.groupby("order_id").volume.shift()
    f = x[x.action.isin(["partialFill", "fill"])].assign(q=(prev - x.volume)[x.action.isin(["partialFill", "fill"])])
    f = f[f.q > 0]
    signed = np.where(f.side == "bid", f.q, -f.q)
    s = pd.Series(signed, index=f.timestamp_ns.values).sort_index().cumsum()
    s = s[~s.index.duplicated(keep="last")]
    return pd.merge_asof(pd.DataFrame({"t": grid}), pd.DataFrame({"t": s.index, "inv": s.values}), on="t").inv.fillna(0).values


def slope(dy, dx):
    m = ~(np.isnan(dy) | np.isnan(dx))
    dx, dy = dx[m], dy[m]
    b = np.polyfit(dx, dy, 1)[0] if dx.std() > 0 else np.nan
    return b * 100, np.corrcoef(dx, dy)[0, 1]


rows, lead = [], {}
for inst in FUTS:
    base = X * g(inst, grid) if inst.startswith("OB5X") else S["ASML"] * g(inst, grid)
    off = pd.Series(pair_fair(inst, (100, 150), grid) - base).interpolate().bfill().values
    inv = inventory(inst)
    inv100, inv150 = inventory(inst, (100,)), inventory(inst, (150,))
    d60o, d60i = off[60:] - off[:-60], inv[60:] - inv[:-60]
    r = dict(inst=inst, inv_range=f"{inv.min():.0f}..{inv.max():.0f}",
             fills_lots_per_min=round(np.abs(np.diff(inv)).sum() / (len(grid) / 60)),
             corr_level=round(np.corrcoef(off, inv)[0, 1], 2))
    r["shift_per100_60s"], r["corr_60s"] = [round(v, 3) for v in slope(d60o, d60i)]
    bm = busy[60:]
    r["shift_per100_60s_busy"] = round(slope(d60o[bm], d60i[bm])[0], 3)
    r["shift_per100_60s_quiet"] = round(slope(d60o[~bm], d60i[~bm])[0], 3)
    r["shift_per100_60s_100lot"] = round(slope(d60o, inv100[60:] - inv100[:-60])[0], 3)
    r["shift_per100_60s_150lot"] = round(slope(d60o, inv150[60:] - inv150[:-60])[0], 3)
    w = WIN
    r["win_inv_change"] = int(inv[w][-1] - inv[w][0])
    r["win_off_change"] = round(off[w][-1] - off[w][0], 2)
    r["win_corr_level"] = round(np.corrcoef(off[w], inv[w])[0, 1], 2)
    r["win_shift_per100_60s"] = round(slope((off[60:] - off[:-60])[w[60:]], (inv[60:] - inv[:-60])[w[60:]])[0], 3)
    rows.append(r)
    # lead/lag of 10 s changes: corr(d_off(t), d_inv(t - lag)); lag > 0 = inventory moves first
    do, di = off[10:] - off[:-10], inv[10:] - inv[:-10]
    lead[inst] = {lag: round(np.corrcoef(do[max(lag, 0):len(do) + min(lag, 0)],
                                         di[max(-lag, 0):len(di) - max(lag, 0)])[0, 1], 3)
                  for lag in (-60, -30, -20, -10, -5, 0, 5, 10, 20, 30, 60)}

pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 30)
print(pd.DataFrame(rows).to_string(index=False))
print("\ncorr of 10 s changes, offset(t) vs inventory(t - lag); lag > 0: inventory first")
print(pd.DataFrame(lead).T.to_string())


# ---- own expiry vs whole group: does each expiry's offset follow the makers' total inventory? ----
def group_test(insts, base_of, h=60):
    inv = {i: inventory(i) for i in insts}
    off = {i: pd.Series(pair_fair(i, (100, 150), grid) - base_of(i)).interpolate().bfill().values for i in insts}
    tot = sum(inv.values())
    out = []
    for i in insts:
        dy = off[i][h:] - off[i][:-h]
        own, oth = inv[i][h:] - inv[i][:-h], (tot - inv[i])[h:] - (tot - inv[i])[:-h]
        A = np.column_stack([own, oth, np.ones_like(own)])
        coef, res, *_ = np.linalg.lstsq(A, dy, rcond=None)
        r2 = 1 - ((dy - A @ coef) ** 2).sum() / ((dy - dy.mean()) ** 2).sum()
        dt = tot[h:] - tot[:-h]
        b_tot = np.polyfit(dt, dy, 1)[0]
        r2_tot = np.corrcoef(dt, dy)[0, 1] ** 2
        b_own = np.polyfit(own, dy, 1)[0]
        r2_own = np.corrcoef(own, dy)[0, 1] ** 2
        w = WIN
        pred = b_tot * (tot[w][-1] - tot[w][0])
        out.append(dict(inst=i, own_per100=round(100 * coef[0], 3), others_per100=round(100 * coef[1], 3),
                        r2_both=round(r2, 3), r2_own_only=round(r2_own, 3), total_per100=round(100 * b_tot, 3),
                        r2_total_only=round(r2_tot, 3), corr_level_total=round(np.corrcoef(off[i], tot)[0, 1], 2),
                        win_total_inv_change=int(tot[w][-1] - tot[w][0]), win_pred=round(pred, 2),
                        win_actual=round(off[i][w][-1] - off[i][w][0], 2)))
    return pd.DataFrame(out)


print("\n60 s changes: offset on own-expiry and other-expiries maker inventory (per 100 lots)")
print(group_test(FUTS[:3], lambda i: X * g(i, grid)).to_string(index=False))
print(group_test(FUTS[3:], lambda i: S["ASML"] * g(i, grid)).to_string(index=False))


# ---- does it improve the quoting fair? predict the makers' mid 5 s ahead, fit < 10:00, test >= 10:00 ----
def ewma(x, hl):
    a, out, m = 1 - 0.5 ** (1 / hl), np.empty_like(x), x[0]
    for k, v in enumerate(x):
        m += a * (v - m)
        out[k] = m
    return out


ins = FUTS[:3]
inv = {i: inventory(i) for i in ins}
tot = sum(inv.values())
off = {i: pd.Series(pair_fair(i, (100, 150), grid) - X * g(i, grid)).interpolate().bfill().values for i in ins}
fit = t_grid.hour < 10
rows = []
for i in ins:
    dy = off[i][60:] - off[i][:-60]
    own, oth = inv[i][60:] - inv[i][:-60], (tot - inv[i])[60:] - (tot - inv[i])[:-60]
    m = fit[60:]
    k_own, k_oth = np.linalg.lstsq(np.column_stack([own[m], oth[m]]), dy[m], rcond=None)[0]
    skew = k_own * inv[i] + k_oth * (tot - inv[i])
    for hl in (10, 30, 120):
        plain = ewma(off[i], hl)
        withinv = ewma(off[i] - skew, hl) + skew
        tgt = np.r_[off[i][5:], [np.nan] * 5]          # offset 5 s ahead
        te = ~fit & ~np.isnan(tgt)
        rows.append(dict(inst=i, hl_s=hl, k_own_per100=round(100 * k_own, 3), k_oth_per100=round(100 * k_oth, 3),
                         mae_ewma=round(np.abs(plain - tgt)[te].mean(), 4),
                         mae_ewma_plus_inv=round(np.abs(withinv - tgt)[te].mean(), 4),
                         mae_now=round(np.abs(off[i] - tgt)[te].mean(), 4)))
print("\npredict the makers' offset 5 s ahead (test 10:00-15:49, coefficients fitted before 10:00)")
print(pd.DataFrame(rows).to_string(index=False))
