"""comp3/: what does the 90+-lot IOC taker know? Features just before every 90+ IOC in the standalone stocks
(+ TSLA, NVDA), and how well they predict the IOC's direction and its 2 s mid markout.

Features (sgn = +1 for a buy IOC; "signed" versions are multiplied by sgn, so > 0 = in the taker's favour):
  a. bot_gap_<B> = sgn * (pair mid of the B-lot maker bot - best price hit): > 0 = the hit quote is cheap vs bot B.
     bot_med = median of the bots' pair mids; hit_bot = size of the order at the head of the hit level
     (625 / 200 / 300 / 500 = a maker bot, else another trader); upd_ms_<B> = time since bot B's last new order.
  b. hit_age_ms = age of the order at the head of the hit level.
  c. x_ret_<h> = sgn * mean log return of the 9 other stocks' mids over the last h = 100/250/500 ms;
     own_ret_<h> = the same for this stock (control).
  d. imb = sgn * (bid vol - ask vol) / (bid vol + ask vol) at the top.
  e. social feed: not in comp3 (no posts for 5 Dec) -> not measured.
Direction: logistic regression of buy (1) / sell (0) on the unsigned features (feature / sgn), numpy IRLS,
fit on the first 8 h, scored (accuracy, AUC) on the last 4 h. Markout: mean mo2 by quintile of each signed
feature, and the OLS R^2 out of sample.

    python -m optisim.experiments.ioc_features      -> runs/ioc_features/{features.parquet, report.txt}
"""
import os

import numpy as np
import pandas as pd

from optisim.book import Book
from optisim.data import BID, ASK
from optisim.experiments.stock_iocs import at

DATA = "comp3"
TARGET = ["MU", "PLTR", "RDDT", "SNDK", "UBER", "TSLA", "NVDA"]
ALL = TARGET + ["AAPL", "ASML", "SAP"]
BOTS = {s: (200, 625, 300) for s in ["MU", "PLTR", "RDDT", "SNDK", "UBER"]}
BOTS.update({s: (500, 200, 625) for s in ["TSLA", "NVDA", "AAPL", "ASML", "SAP"]})
HS_MS = (100, 250, 500)
OUT = "runs/ioc_features"


def rebuild(x, snap):
    """Mid series (ts, mid) per BBO change; for 'new' IOC rows with volume >= 90 (snap) a row of the state just
    before: best bid/ask (price, volume), head order of each best level (age, size when sent)."""
    b = Book(1)
    born = {}                     # order id -> (ns, size when sent)
    ts_out, mid_out, last, rows = [], [], None, []
    for t, oid, px, vol, side, action, otype in zip(x.timestamp_ns.values, x.order_id.values, x.price.values,
                                                    x.volume.values, x.side.values, x.action.values,
                                                    x.order_type.values):
        if otype != "limit":
            if snap and action == "new" and vol >= 90:
                bb, ba = b.best(0, BID), b.best(0, ASK)
                if bb and ba:
                    opp = ASK if side == "bid" else BID
                    key = ba[0] if opp == ASK else -bb[0]
                    head = next(iter(b.levels[0][opp][key].orders))
                    h_ns, h_size = born.get(head, (None, None))
                    rows.append((t, side, vol, px, bb[0] / 100, bb[1], ba[0] / 100, ba[1],
                                 None if h_ns is None else (t - h_ns) / 1e6, h_size))
            continue
        if action == "new":
            if vol > 0:
                b.add(oid, 0, BID if side == "bid" else ASK, int(round(px * 100)), int(vol))
                born[oid] = (t, int(vol))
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
    cols = ["t", "side", "vol", "ioc_px", "bb", "bbv", "ba", "bav", "hit_age_ms", "hit_bot"]
    return np.array(ts_out, dtype="int64"), np.array(mid_out), pd.DataFrame(rows, columns=cols)


def last_before(x, q):
    """price and time of the last row of x (sorted by timestamp_ns) strictly before each q."""
    i = np.searchsorted(x.timestamp_ns.values, q, side="left") - 1
    ok = i >= 0
    px = np.where(ok, x.price.values[np.clip(i, 0, None)], np.nan)
    tt = np.where(ok, x.timestamp_ns.values[np.clip(i, 0, None)], -1)
    return px, tt


def logit(X, y, iters=25, lam=1e-3):
    X = np.column_stack([np.ones(len(X)), X])
    w = np.zeros(X.shape[1])
    for _ in range(iters):
        p = 1 / (1 + np.exp(-X @ w))
        W = p * (1 - p)
        H = X.T @ (X * W[:, None]) + lam * np.eye(X.shape[1])
        w += np.linalg.solve(H, X.T @ (y - p) - lam * w)
    return w


def auc(score, y):
    r = pd.Series(score).rank().values
    n1 = y.sum()
    n0 = len(y) - n1
    return (r[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)


def main():
    os.makedirs(OUT, exist_ok=True)
    o = pd.read_parquet(f"{DATA}/orders.parquet", filters=[("instrument_id", "in", ALL)],
                        columns=["timestamp_ns", "instrument_id", "order_id", "price", "volume", "side", "action",
                                 "order_type"])
    t_start, t_end = o.timestamp_ns.min() + 60 * 10**9, o.timestamp_ns.max() - 10 * 10**9
    mids, feats = {}, []
    for s in ALL:
        x = o[o.instrument_id == s].sort_values("timestamp_ns", kind="stable")
        ts, mid, f = rebuild(x, s in TARGET)
        mids[s] = (ts, mid)
        if s not in TARGET:
            continue
        f = f[(f.t >= t_start) & (f.t < t_end)].reset_index(drop=True)
        new = x[(x.action == "new") & (x.order_type == "limit")]
        for B in BOTS[s]:
            px = {}
            for sd in ("bid", "ask"):
                px[sd] = last_before(new[(new.volume == B) & (new.side == sd)], f.t.values)
            f[f"bot_mid_{B}"] = (px["bid"][0] + px["ask"][0]) / 2
            f[f"upd_ms_{B}"] = (f.t.values - np.maximum(px["bid"][1], px["ask"][1])) / 1e6
            later = [last_before(new[(new.volume == B) & (new.side == sd)], f.t.values + 2 * 10**9)[0]
                     for sd in ("bid", "ask")]
            f[f"bot_mid2_{B}"] = (later[0] + later[1]) / 2       # the bot's pair mid 2 s later
        f["stock"] = s
        f["sgn"] = np.where(f.side == "bid", 1.0, -1.0)
        f["m0"] = at(ts, mid, f.t.values, True)
        f["mo2"] = f.sgn * (at(ts, mid, f.t.values + 2 * 10**9, False) - f.m0)
        f["mo5"] = f.sgn * (at(ts, mid, f.t.values + 5 * 10**9, False) - f.m0)
        feats.append(f)
        print(s, len(f), flush=True)
    f = pd.concat(feats, ignore_index=True)
    for s in TARGET:            # cross-stock and own returns
        k = f.stock == s
        t = f.t.values[k]
        for h in HS_MS:
            rets = []
            for o_s in ALL:
                ts, mid = mids[o_s]
                r = np.log(at(ts, mid, t, True) / at(ts, mid, t - h * 10**6, True))
                if o_s == s:
                    f.loc[k, f"own_ret_{h}"] = r
                else:
                    rets.append(r)
            f.loc[k, f"x_ret_{h}"] = np.nanmean(np.vstack(rets), axis=0)
    hit = np.where(f.sgn > 0, f.ba, f.bb)
    f["hit_px"] = hit
    bots = sorted({B for s in TARGET for B in BOTS[s]})
    for B in bots:
        f[f"bot_gap_{B}"] = f.sgn * (f[f"bot_mid_{B}"] - hit)
    f["bot_med"] = np.nanmedian(np.column_stack([f[f"bot_mid_{B}"] for B in bots]), axis=1)
    f["bot_gap_med"] = f.sgn * (f.bot_med - hit)
    f["mid_dev"] = f.sgn * (f.bot_med - f.m0)         # bot median vs book mid, signed
    f["bot_med2"] = np.nanmedian(np.column_stack([f[f"bot_mid2_{B}"] for B in bots]), axis=1)
    f["mo2_bot"] = f.sgn * (f.bot_med2 - f.bot_med)  # does the bots' fair itself move the taker's way?
    ex = [B for B in bots if B != 625]
    f["bot_x625"] = np.nanmean(np.column_stack([f[f"bot_mid_{B}"] for B in ex]), axis=1)    # fair without the 625 bot
    f["mo2_x625"] = f.sgn * (np.nanmean(np.column_stack([f[f"bot_mid2_{B}"] for B in ex]), axis=1) - f.bot_x625)
    f["edge_x625"] = f.sgn * (f.bot_x625 - f.hit_px)   # the taker's edge vs that fair at the hit price
    f["imb"] = f.sgn * (f.bbv - f.bav) / (f.bbv + f.bav)
    for h in HS_MS:
        f[f"x_ret_{h}"] *= f.sgn
        f[f"own_ret_{h}"] *= f.sgn
    f.to_parquet(f"{OUT}/features.parquet")
    report(f, bots)


def report(f, bots):
    lines = []
    p = lines.append
    signed = ["bot_gap_med", "mid_dev", "hit_age_ms", "imb"] + [f"x_ret_{h}" for h in HS_MS] + \
             [f"own_ret_{h}" for h in HS_MS] + [f"bot_gap_{B}" for B in bots]
    p(f"90+ IOCs: {len(f)}  ({dict(f.stock.value_counts())})")
    p(f"mean 2 s markout {f.mo2.mean():.4f}, 5 s {f.mo5.mean():.4f}")
    p("\nwho owns the order at the head of the hit level (size when sent):")
    hb = f.hit_bot.where(f.hit_bot.isin(bots), other=-1)
    p(f"2 s move in the taker's direction: book mid {f.mo2.mean():.4f}, bots' median fair {f.mo2_bot.mean():.4f}, "
      f"fair without the 625 bot {f.mo2_x625.mean():.4f}; taker's edge at the hit price vs that fair "
      f"{f.edge_x625.mean():.4f}")
    p(f.assign(hit=hb).groupby("hit").agg(n=("mo2", "size"), mo2=("mo2", "mean"), mo2_bot=("mo2_bot", "mean"),
                                           mo2_x625=("mo2_x625", "mean"), edge_x625=("edge_x625", "mean"),
                                           age_ms=("hit_age_ms", "median"), gap_med=("bot_gap_med", "mean")
                                           ).round(4).to_string())
    p("(-1 = not a maker-bot size)")
    p("\nmean 2 s markout by quintile of each signed feature (q1 = lowest):")
    tab = {}
    for c in signed:
        v = f[c]
        ok = v.notna() & f.mo2.notna()
        q = pd.qcut(v[ok].rank(method="first"), 5, labels=False)
        g = f.mo2[ok].groupby(q)
        tab[c] = list(g.mean().round(4)) + [round(float(v[ok].quantile(.2)), 4), round(float(v[ok].quantile(.8)), 4)]
    p(pd.DataFrame(tab, index=["q1", "q2", "q3", "q4", "q5", "p20", "p80"]).T.to_string())
    # direction from unsigned features; markout OLS; train first 8 h, test last 4 h
    cut = f.t.min() + 8 * 3600 * 10**9
    use = ["mid_dev", "imb"] + [f"x_ret_{h}" for h in HS_MS] + [f"own_ret_{h}" for h in HS_MS]
    # (bot_gap_med is left out: together with mid_dev it gives the half spread's sign, i.e. the side)
    g = f.dropna(subset=use + ["mo2"])
    tr, te = g[g.t < cut], g[g.t >= cut]
    y_tr, y_te = (tr.sgn > 0).astype(float).values, (te.sgn > 0).astype(float).values
    mu, sd = None, None
    p("\ndirection (buy=1), logistic on unsigned features, standardised; test = last 4 h:")
    for name, cols in [("all", use), ("mid_dev only", ["mid_dev"]), ("bot_gap_med only", ["bot_gap_med"]),
                       ("x_ret only", [f"x_ret_{h}" for h in HS_MS]), ("own_ret only", [f"own_ret_{h}" for h in HS_MS]),
                       ("imb only", ["imb"])]:
        Xtr = (tr[cols].values * tr.sgn.values[:, None])
        Xte = (te[cols].values * te.sgn.values[:, None])
        mu, sd = Xtr.mean(0), Xtr.std(0) + 1e-12
        w = logit((Xtr - mu) / sd, y_tr)
        s_te = np.column_stack([np.ones(len(Xte)), (Xte - mu) / sd]) @ w
        p(f"  {name:18s} acc {np.mean((s_te > 0) == y_te):.3f}  AUC {auc(s_te, y_te):.3f}  "
          f"coef {dict(zip(cols, np.round(w[1:], 3)))}")
    p(f"  (base rate buys in test {y_te.mean():.3f})")
    p("\n2 s markout, OLS on signed features; R^2 on the last 4 h:")
    for name, cols in [("all", use), ("mid_dev", ["mid_dev"]), ("bot_gap_med", ["bot_gap_med"]),
                       ("x_ret", [f"x_ret_{h}" for h in HS_MS]), ("own_ret", [f"own_ret_{h}" for h in HS_MS]),
                       ("imb", ["imb"])]:
        A = np.column_stack([np.ones(len(tr)), tr[cols].values])
        w, *_ = np.linalg.lstsq(A, tr.mo2.values, rcond=None)
        pred = np.column_stack([np.ones(len(te)), te[cols].values]) @ w
        r2 = 1 - np.sum((te.mo2.values - pred) ** 2) / np.sum((te.mo2.values - te.mo2.mean()) ** 2)
        p(f"  {name:12s} R^2 {r2:.3f}  coef {dict(zip(['const'] + cols, np.round(w, 4)))}")
    txt = "\n".join(lines)
    print(txt)
    open(f"{OUT}/report.txt", "w").write(txt)


if __name__ == "__main__":
    main()
