"""Is the 625-lot bot off-fair in every stock? comp2 + comp3, 1 s grid.

dev = 625 bot's pair mid - fair_x625 (mean of the other bots' pair mids). If the 625 bot is noise, dev closes
by the 625 bot moving (slope of its 5 s change on dev ~ -1) while fair_x625 stays (slope ~ 0). The reverse means the
625 bot leads. Also: sd of dev, and its half-life (autocorrelation at 1 s).

    python -m optisim.experiments.bot625_offfair
"""
import numpy as np
import pandas as pd

STOCKS = ["ASML", "SAP", "AAPL", "NVDA", "TSLA", "MU", "PLTR", "RDDT", "SNDK", "UBER"]
OTHERS = {s: (200, 500) for s in ["ASML", "SAP", "AAPL", "NVDA", "TSLA"]}
OTHERS.update({s: (200, 300) for s in ["MU", "PLTR", "RDDT", "SNDK", "UBER"]})
H = 5


def pair_mid(lim, size, grid):
    m = []
    for sd in ("bid", "ask"):
        x = lim[(lim.volume == size) & (lim.side == sd)][["timestamp_ns", "price"]].drop_duplicates("timestamp_ns", keep="last")
        m.append(pd.merge_asof(pd.DataFrame({"timestamp_ns": grid}), x, on="timestamp_ns").price.values)
    return (m[0] + m[1]) / 2


def main():
    rows = []
    for data in ("comp2", "comp3"):
        o = pd.read_parquet(f"{data}/orders.parquet", filters=[("instrument_id", "in", STOCKS), ("action", "==", "new"),
                                                               ("order_type", "==", "limit")],
                            columns=["timestamp_ns", "instrument_id", "price", "volume", "side"])
        grid = np.arange(o.timestamp_ns.min() + 60 * 10**9, o.timestamp_ns.max() - 10 * 10**9, 10**9, dtype="int64")
        for s in STOCKS:
            lim = o[o.instrument_id == s].sort_values("timestamp_ns")
            m625 = pair_mid(lim, 625, grid)
            fx = np.nanmean(np.vstack([pair_mid(lim, b, grid) for b in OTHERS[s]]), axis=0)
            dev = m625 - fx
            ok = ~np.isnan(dev[:-H]) & ~np.isnan(dev[H:])
            d0 = dev[:-H][ok]
            d625 = (m625[H:] - m625[:-H])[ok]
            dfx = (fx[H:] - fx[:-H])[ok]
            b625 = np.polyfit(d0, d625, 1)[0]
            bfx = np.polyfit(d0, dfx, 1)[0]
            ac1 = np.corrcoef(dev[:-1][~np.isnan(dev[:-1]) & ~np.isnan(dev[1:])],
                              dev[1:][~np.isnan(dev[:-1]) & ~np.isnan(dev[1:])])[0, 1]
            rows.append(dict(data=data, stock=s, dev_mean=np.nanmean(dev), dev_sd=np.nanstd(dev),
                             abs_dev_p90=np.nanpercentile(np.abs(dev), 90), ac_1s=ac1,
                             slope_625_5s=b625, slope_fair_x625_5s=bfx))
    r = pd.DataFrame(rows)
    pd.set_option("display.width", 200)
    print(r.round(4).to_string(index=False))
    r.to_csv("runs/bot625_offfair.csv", index=False)


if __name__ == "__main__":
    main()
