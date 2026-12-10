"""Summarise a live log dir (guard + engine logs), e.g. logs5:

    python summarise_logs.py logs5 [--reversal-s 10]

pnl rate, per-module edge (engine modules.csv: edge vs fair at fill; hedge cost per group), % time best per
quoted instrument and bandit floors chosen (epochs.csv), react_us / exch_to_send_us percentiles
(actions.csv), max requests in any 1 s window and requests per instrument, hedge reversal rate (hedges.csv: share of hedges whose direction is opposite to the
previous hedge in the same group within --reversal-s seconds), the index makers' offset from the
stock-based fair over time (engine offsets.csv) with its jumps, and the social media posts (social.csv)
within --news-window-s of each jump; bot625_taker IOCs (taker.csv) and detections by outcome (detections.csv).
"""
import argparse
import os

import pandas as pd


def read(d, name):
    p = os.path.join(d, name)
    return pd.read_csv(p) if os.path.exists(p) and os.path.getsize(p) > 0 else None


def taker(d, name="bot625_taker", files=("taker.csv", "detections.csv")):
    """bot625_taker (or fut_bot_taker: fut_taker.csv, fut_detections.csv): per stock IOCs / lots / edge / markout /
    got_zero, detections by outcome (sent, or why not: log_only, cooldown, group, budget, limit, self_trade, refused)."""
    t, det = read(d, files[0]), read(d, files[1])
    if det is not None and len(det):
        det["outcome"] = det.outcome.str.split(" ").str[0]
        mins = max((det.time_ns.max() - det.time_ns.min()) / 6e10, 1e-9)
        print(f"\n{name} detections ({mins:.1f} min), by outcome:")
        out = det.pivot_table(index="stock", columns="outcome", values="time_ns", aggfunc="count").fillna(0).astype(int)
        out["per_min"] = (out.sum(axis=1) / mins).round(1)
        print(out.to_string())
    if t is not None and len(t):
        g = t.groupby("stock")
        print(f"\n{name} IOCs:")
        print(pd.DataFrame({"iocs": g.size(), "lots": g.filled.sum(), "edge": g.edge.sum().round(1),
                            "edge_per_lot": (g.edge.sum() / g.filled.sum()).round(4), "markout": g.markout.sum().round(1),
                            "got_zero": g.got_zero.mean().round(3)}).to_string())


def prepos(d):
    """bot625_preposition (prepos.csv, one row per resting order when it ended): per stock orders, share that
    filled, lots, edge and 2 s markout vs the non-625 fair, how they ended."""
    t = read(d, "prepos.csv")
    if t is None or not len(t):
        return
    mins = max((t.time_ns.max() - t.time_ns.min()) / 6e10, 1e-9)
    g = t.groupby("stock")
    print(f"\nbot625_preposition ({mins:.1f} min, X {sorted(t.X.unique())}):")
    out = pd.DataFrame({"orders": g.size(), "fill_rate": g.filled.apply(lambda x: (x > 0).mean()).round(3),
                        "lots": g.filled.sum(), "placed_lots": g["size"].sum(), "edge": g.edge.sum().round(1),
                        "edge_per_lot": (g.edge.sum() / g.filled.sum()).round(4), "markout": g.markout.sum().round(1),
                        "event_to_place_ms_p50": g.event_ms.median()})
    out.loc["all"] = [len(t), round((t.filled > 0).mean(), 3), t.filled.sum(), t["size"].sum(), round(t.edge.sum(), 1),
                      round(t.edge.sum() / max(t.filled.sum(), 1), 4), round(t.markout.sum(), 1), t.event_ms.median()]
    print(out.to_string())
    print("  ended:", t.end.value_counts().to_dict())


def stock_mm(d, requests=None):
    """stock_mm (stock_mm.csv, one row per fill): per stock fills, lots, edge vs fair, 1 s / 5 s markouts; with the
    % of time at best and the bandit floors (epochs.csv)."""
    t = read(d, "stock_mm.csv")
    if t is None or not len(t):
        return
    mins = max((t.time_ns.max() - t.time_ns.min()) / 6e10, 1e-9)
    t["lots"] = t.q.abs()
    g = t.groupby("stock")
    out = pd.DataFrame({"fills": g.size(), "lots": g.lots.sum(), "lots_per_min": (g.lots.sum() / mins).round(0),
                        "edge": g.edge.sum().round(1), "edge_per_lot": (g.edge.sum() / g.lots.sum()).round(4),
                        "markout_1s": g.markout_1s.sum().round(1), "markout_5s": g.markout_5s.sum().round(1),
                        "net_5s_per_lot": ((g.edge.sum() + g.markout_5s.sum()) / g.lots.sum()).round(4)})
    e = read(d, "epochs.csv")
    if e is not None and len(e):
        e = e[e.instrument.isin(out.index)]
        out["pct_best"] = e.groupby("instrument").pct_best.mean().round(1)
        out["floor_last"] = e.groupby("instrument").floor.last()
        out["floor_mean"] = e.groupby("instrument").floor.mean().round(3)
    if requests is not None:
        out["requests"] = requests.reindex(out.index).fillna(0).astype(int)
        out["edge_per_request"] = (out.edge / out.requests.where(out.requests > 0)).round(3)
        out["requests_per_fill"] = (out.requests / out.fills).round(2)
    if "age_ms" in t:                    # queue age of the order at fill
        out["pct_fills_age_gt1s"] = (g.age_ms.apply(lambda a: (a > 1000).mean() * 100)).round(1)
        out["median_age_ms"] = g.age_ms.median().round(0)
    qd = read(d, "stock_mm_queue.csv")
    if qd is not None and len(qd):
        last = qd[qd.time_ns == qd.time_ns.max()].set_index("stock")
        out["danger_pulls"] = last.danger_pulls.reindex(out.index).fillna(0).astype(int)
        out["second_orders"] = last.second_orders.reindex(out.index).fillna(0).astype(int)
    out.loc["all"] = out.sum(numeric_only=True)
    for c in ("edge_per_lot", "net_5s_per_lot"):
        out.loc["all", c] = round(((t.edge.sum() + (t.markout_5s.sum() if c == "net_5s_per_lot" else 0)) / t.lots.sum()), 4)
    if "edge_per_request" in out:
        out.loc["all", "edge_per_request"] = round(t.edge.sum() / max(out.loc["all", "requests"], 1), 3)
    if "requests_per_fill" in out:
        out.loc["all", "requests_per_fill"] = round(out.loc["all", "requests"] / max(out.loc["all", "fills"], 1), 2)
    if "age_ms" in t:
        out.loc["all", "pct_fills_age_gt1s"] = round((t.age_ms > 1000).mean() * 100, 1)
        out.loc["all", "median_age_ms"] = t.age_ms.median()
    for c in ("pct_best", "floor_last", "floor_mean"):
        if c in out:
            out.loc["all", c] = None
    print(f"\nstock_mm ({mins:.1f} min):")
    print(out.to_string())


MODULE_NAMES = {"bot625_taker": "taker", "bot625_preposition": "prepos", "stock_mm": "stock_mm", "fut_mm": "fut_mm",
                "idx_mm": "idx_mm", "dual_arb": "dual", "hedges": "hedges"}


def requests_by_module(d):
    """Requests and edge per module (requests.csv, cumulative, last snapshot): edge per request. Hedges: edge = -cost."""
    t = read(d, "requests.csv")
    if t is None or not len(t):
        return None
    last = t[t.time_ns == t.time_ns.max()]
    req = last[last.instrument != "edge"].groupby("module").requests.sum()
    e = last[last.instrument == "edge"].set_index("module")
    rows = {}
    for mod, name in MODULE_NAMES.items():
        if mod == "hedges":
            edge = -e[e.index.str.startswith("hedge_")].cost.sum()
        else:
            edge = e.edge.get(mod, 0.0)
        n = int(req.get(mod, 0))
        rows[name] = dict(requests=n, edge=round(edge, 1), edge_per_request=round(edge / n, 3) if n else None)
    rows["other"] = dict(requests=int(req.get("other", 0)), edge=None, edge_per_request=None)
    mins = max((t.time_ns.max() - t.time_ns.min()) / 6e10, 1e-9)
    out = pd.DataFrame(rows).T
    out["requests_per_s"] = (out.requests.astype(float) / (mins * 60)).round(2)
    print(f"\nrequests and edge per module (requests.csv, first..last snapshot {mins:.1f} min; requests cumulative):")
    print(out.to_string())
    return last[(last.module == "stock_mm") & (last.instrument != "edge")].set_index("instrument").requests


def taker_budget_blocks(d):
    det = read(d, "detections.csv")
    if det is None or not len(det):
        return
    b = det[det.outcome.astype(str).str.startswith("budget")]
    mins = max((det.time_ns.max() - det.time_ns.min()) / 6e10, 1e-9)
    print(f"\ntaker budget-blocks: {len(b)} ({len(b) / mins:.1f}/min); per minute:")
    if len(b):
        print(pd.to_datetime(b.time_ns, utc=True).dt.floor("1min").value_counts().sort_index().to_string())


def asml_positions(d):
    """ASML complex (stock, dual, futures) positions and group delta, every minute (asml_positions.csv)."""
    t = read(d, "asml_positions.csv")
    if t is None or not len(t):
        return
    p = t.pivot_table(index="time_utc", columns="instrument", values="position", aggfunc="last")
    p["group_delta"] = t.groupby("time_utc").group_delta.last()
    print("\nASML complex positions, every minute:")
    print(p.to_string())


def ioc_latency(d):
    """625 IOC reaction path (ioc_latency.csv, wall ns on our box; the exchange's clock may be offset by a
    constant): exchange book -> our receive -> pass start -> detection -> send call -> reply, budget wait."""
    t = read(d, "ioc_latency.csv")
    if t is None or not len(t):
        return
    stages = {
        "book exch -> recv": t.book_recv_ns - t.book_exch_ns,
        "recv -> pass start": t.pass_start_ns - t.book_recv_ns,
        "pass start -> detect": t.detect_ns - t.pass_start_ns,
        "detect -> send": t.send_ns - t.detect_ns,
        "book exch -> send": t.send_ns - t.book_exch_ns,
        "recv -> send": t.send_ns - t.book_recv_ns,
        "send -> reply": t.reply_ns - t.send_ns,
        "budget wait (waited only)": t.budget_wait_ns,
    }
    print(f"\n625 IOC latency (ioc_latency.csv, {len(t)} IOCs, book receive matched {t.book_recv_ns.notna().mean():.0%}; "
          f"paths {t.path.value_counts().to_dict()}), us:")
    rows = {k: (v.dropna() / 1e3).quantile([.1, .5, .9, .99]).round(0).tolist() + [int(v.notna().sum())]
            for k, v in stages.items()}
    print(pd.DataFrame(rows, index=["p10", "p50", "p90", "p99", "n"]).T.to_string())
    if "trigger" in t and t.trigger.notna().any():
        print(f"\nby trigger (order = per-order feed, book = aggregated book): {t.trigger.value_counts().to_dict()}")
        rows = {}
        for trig, g in t.groupby("trigger"):
            rows[f"{trig}: book exch -> send"] = g.send_ns - g.book_exch_ns
            rows[f"{trig}: order exch -> send"] = g.send_ns - g.order_exch_ns
            rows[f"{trig}: order seen -> send"] = g.send_ns - g.order_seen_ns
        rows["order seen -> book detect (same 625 order; < 0: book first)"] = t.book_seen_ns - t.order_seen_ns
        rows = {k: (v.dropna() / 1e3).quantile([.1, .5, .9, .99]).round(0).tolist() + [int(v.notna().sum())]
                for k, v in rows.items()}
        print(pd.DataFrame(rows, index=["p10", "p50", "p90", "p99", "n"]).T.to_string())


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("log_dir")
    ap.add_argument("--reversal-s", type=float, default=10.0)
    ap.add_argument("--jump", type=float, default=0.2,
                    help="offset jump: mean of the next W min minus the previous W min (index futures average)")
    ap.add_argument("--jump-window-min", type=int, default=10,
                    help="W; the 3 Dec 12:00 move was a staircase over ~12 min, not one step")
    ap.add_argument("--news-window-s", type=float, default=600.0)
    a = ap.parse_args(argv)
    d = a.log_dir
    pd.set_option("display.width", 200)

    pnl = read(d, "pnl.csv")
    if pnl is not None and len(pnl) > 1:
        hours = (pnl.time_ns.iloc[-1] - pnl.time_ns.iloc[0]) / 3.6e12
        dp = pnl.pnl_mid.iloc[-1] - pnl.pnl_mid.iloc[0]
        print(f"pnl: {pnl.pnl_mid.iloc[-1]:.0f} at mid (peak {pnl.peak_pnl.max():.0f}), {dp:.0f} over "
              f"{hours * 60:.1f} min = {dp / hours:.0f}/h")

    mods = read(d, "modules.csv")
    if mods is not None:
        last = mods.groupby("key").last()
        print("\nper module (edge vs fair at fill; hedge_<group>: cost paid vs fair):")
        print(last[["fills", "lots", "edge", "cost"]].to_string())

    ep = read(d, "epochs.csv")
    if ep is not None and len(ep):
        print("\nper quoted instrument (epochs):")
        g = ep.groupby("instrument")
        out = pd.DataFrame({"pct_best": g.pct_best.mean().round(1), "fills": g.fills.sum(), "lots": g.lots.sum(),
                            "edge": g.edge.sum().round(0), "hedge_cost": g.hedge_cost.sum().round(0),
                            "markout": g.markout.sum().round(0), "reward_per_min": g.reward_per_min.mean().round(1)})
        print(out.to_string())
        if ep.level.notna().any():
            print("\nbandit floors chosen (share of epochs):")
            print(ep.pivot_table(index="instrument", columns="floor", values="time_ns", aggfunc="count")
                  .fillna(0).pipe(lambda x: x.div(x.sum(axis=1), axis=0)).round(2).to_string())

    act = read(d, "actions.csv")
    if act is not None:
        sent = act[act.success.astype(str) == "True"]
        print(f"\nactions: {len(sent)} sent, {len(act) - len(sent)} refused/failed")
        q = [0.5, 0.9, 0.99]
        for c in ("react_us", "exch_to_send_us", "call_ms"):
            x = pd.to_numeric(sent[c], errors="coerce").dropna()
            if len(x):
                print(f"  {c}: " + ", ".join(f"p{int(p * 100)} {x.quantile(p):.0f}" for p in q))
        # requests that reached the exchange: everything not refused locally (failed ones were sent too),
        # plus login + subscriptions per reconnect (RECONNECT_REQUESTS in guard.py)
        out = act[~act.error.fillna("").astype(str).str.startswith("refused")]
        t = out.time_ns.astype("int64").tolist()
        ev = read(d, "events.csv")
        if ev is not None:
            t += [int(x) for x in ev[ev.event == "reconnected"].time_ns for _ in range(3)]
        t = pd.Series(sorted(t)).values
        if len(t):
            n = t.searchsorted(t, side="right") - t.searchsorted(t - 1_000_000_000, side="left")
            print(f"  requests: max {n.max()} in any 1 s window (all calls incl. reconnects); "
                  f"windows at >= 20: {(n >= 20).sum()}, > 25: {(n > 25).sum()}")
        kind = out.action.where(out.order_type.fillna("") != "ioc", "ioc")
        print("\nrequests per instrument:")
        print(pd.crosstab(out.instrument_id.fillna("-"), kind, margins=True, margins_name="all").to_string())
        st = act.error.fillna("").astype(str)
        print(f"  refused: rate {st.str.startswith('refused: local rate').sum()}, "
              f"self-trade {st.str.contains('self-trade').sum()}, worst case {st.str.contains('worst case').sum()}")

    h = read(d, "hedges.csv")
    if h is not None and len(h):
        h = h.sort_values("time_ns")
        h["dir"] = h.side.map({"bid": 1, "ask": -1})
        print(f"\nhedges (reversal = opposite direction within {a.reversal_s:.0f} s of the previous one in the group):")
        for grp, x in h.groupby(h.group.fillna("")):
            prev_dir, prev_t = x.dir.shift(), x.time_ns.shift()
            rev = (x.dir != prev_dir) & prev_dir.notna() & (x.time_ns - prev_t <= a.reversal_s * 1e9)
            print(f"  {grp or '-'}: {len(x)} hedges, {x.volume.sum()} lots, reversal rate {100 * rev.mean():.1f}%")

    taker(d)
    taker(d, "fut_bot_taker", ("fut_taker.csv", "fut_detections.csv"))
    prepos(d)
    smm_req = requests_by_module(d)
    stock_mm(d, smm_req)
    taker_budget_blocks(d)
    asml_positions(d)
    ioc_latency(d)
    offsets(d, a.jump, a.jump_window_min, a.news_window_s)


def offsets(d, thr, w, window_s):
    """Index makers' pair mid minus the stock-based fair: 10-min means, jumps, social posts around them."""
    off, soc = read(d, "offsets.csv"), read(d, "social.csv")
    if soc is not None:
        soc["t"] = pd.to_datetime(soc.exch_ns.fillna(soc.recv_ns).astype("int64"), utc=True)
        print(f"\nsocial posts: {len(soc)}")
    if off is None or not len(off):
        return
    off["t"] = pd.to_datetime(off.time_ns, utc=True)
    m = off.pivot_table(index=off.t.dt.floor("1min"), columns="instrument", values="offset", aggfunc="mean")
    print("\nindex makers' mid - stock-based fair, 10-min means:")
    print(m.resample("10min").mean().round(3).to_string())
    futs = [c for c in m.columns if c != "OB5X_ETF"]
    if not futs:
        return
    x = m[futs].mean(axis=1).asfreq("1min")
    before = x.rolling(w, min_periods=w // 2).mean().shift(1)            # t-w .. t-1
    after = x[::-1].rolling(w, min_periods=w // 2).mean()[::-1]          # t .. t+w-1
    step = (after - before).dropna()
    jumps = []
    for t, v in step.abs().sort_values(ascending=False).items():
        if v < thr:
            break
        if all(abs((t - j).total_seconds()) > 2 * w * 60 for j, _ in jumps):
            jumps.append((t, step[t]))
    print(f"\noffset jumps (index futures average, |step| >= {thr}):" + ("" if jumps else " none"))
    for t, v in sorted(jumps):
        print(f"  {t:%Y-%m-%d %H:%M} UTC  step {v:+.2f}")
        if soc is not None:
            near = soc[(soc.t - t).abs() <= pd.Timedelta(seconds=window_s)]
            for _, r in near.iterrows():
                print(f"     {r.t:%H:%M:%S} ({(r.t - t).total_seconds():+.0f} s): {str(r.post).replace(chr(10), ' / ')[:160]}")
            if near.empty:
                print(f"     no social post within {window_s:.0f} s")
    if soc is not None and len(soc):   # the other direction: does the offset move after each post?
        print("\nper social post: index futures offset, mean of the 5 min before vs the 10 min after")
        for _, r in soc.sort_values("t").iterrows():
            b, a = x[r.t - pd.Timedelta(minutes=5):r.t].mean(), x[r.t:r.t + pd.Timedelta(minutes=10)].mean()
            print(f"  {r.t:%Y-%m-%d %H:%M:%S}  {b:+.2f} -> {a:+.2f} ({a - b:+.2f})  {str(r.post).replace(chr(10), ' / ')[:120]}")


if __name__ == "__main__":
    main()
