"""comp2/: how long does the index makers' offset from the stock-based fair persist?
offset(t) = makers' pair mid - stock-based fair (ETF: 2.5 + 0.25 X; future: X e^{r tau}), X from the
instruments.json weights (else the estimates), 1 s grid. Reports mean/sd by window, autocorrelation by lag, the AR(1) half-life,
and how long excursions beyond 0.2 / 0.3 last."""
import numpy as np, pandas as pd
from optisim.instruments import definitions
exec(open("optisim/experiments/verify_comp2.py").read().split("S = {s:")[0])   # loaders, grid, pair_fair, g
W = definitions(["OB5X_ETF"])["OB5X_ETF"].index_constituents   # real weights (instruments.json) if present
print("weights:", W)

S = {s: pair_fair(s, (500, 200, 625), grid) for s in STOCKS}
X = sum(W[s] * S[s] for s in STOCKS) / 1000
hour = pd.to_datetime(grid, utc=True).hour
busy = (hour >= 10) & (hour < 15)
rows = []
for inst, sizes in [("OB5X_ETF", (500, 750)), ("OB5X_202703_F", (100, 150)), ("OB5X_202706_F", (100, 150)),
                    ("OB5X_202709_F", (100, 150))]:
    base = 2.5 + 0.25 * X if inst == "OB5X_ETF" else X * g(inst, grid)
    off = pd.Series(pair_fair(inst, sizes, grid) - base).interpolate().bfill()
    dev = off - off.mean()
    ac = {k: dev.autocorr(k) for k in (10, 30, 60, 300, 1800)}
    rho = dev.autocorr(1)
    # half-life from the lag where the autocorrelation first falls below 0.5
    lags = np.arange(1, 1801)
    acs = np.array([dev.autocorr(int(k)) for k in lags[::5]])
    hl_emp = lags[::5][np.argmax(acs < 0.5)] if (acs < 0.5).any() else np.inf
    # excursions: runs where |offset| > thr (vs 0, i.e. vs the stock fair itself)
    runs = {}
    for thr in (0.2, 0.3):
        m = (off.abs() > thr).astype(int).values
        d = np.diff(np.r_[0, m, 0]); starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        L = ends - starts
        runs[thr] = (round(100 * m.mean(), 1), int(np.median(L)) if len(L) else 0, int(np.percentile(L, 90)) if len(L) else 0)
    rows.append(dict(inst=inst, mean=round(off.mean(), 3), mean_busy=round(off[busy].mean(), 3),
                     mean_quiet=round(off[~busy].mean(), 3), sd=round(off.std(), 3),
                     **{f"ac{k}s": round(v, 2) for k, v in ac.items()},
                     hl_ar1_s=round(np.log(0.5) / np.log(rho), 1), hl_ac_s=hl_emp,
                     **{f"pct>{t}": r[0] for t, r in runs.items()},
                     **{f"run>{t}_p50/p90_s": f"{r[1]}/{r[2]}" for t, r in runs.items()}))
    # persistence of the slow part: hourly means
    print(inst, "hourly mean offset:", off.groupby(hour).mean().round(2).to_dict())
pd.set_option("display.width", 250)
print(pd.DataFrame(rows).to_string(index=False))
