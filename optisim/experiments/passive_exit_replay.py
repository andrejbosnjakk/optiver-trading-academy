"""Pair guarded 625 replays with and without passive exits on explicit UTC windows."""
import argparse
import copy
import json
import math
from pathlib import Path

from optisim.backtest import run_backtest
from optisim.data import load_events, to_ns
from optisim.live.guard import Guard
from optisim.sim_exchange import SimExchange
from optisim.strategies.fv_engine import Bot625Taker, FVEngine, PassiveExit


MODULES = "dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker"
TAKER_STOCKS = "MU,PLTR,RDDT,UBER,TSLA,NVDA"


def replay(base, start, end, latency, output, label, with_exits):
    exchange = copy.deepcopy(base, {id(base._ev): base._ev, id(base.defs): base.defs})
    exchange.latency_ns = int(round(latency * 1e6))
    modules = f"{MODULES},{PassiveExit.name}" if with_exits else MODULES
    log_dir = output / label
    engine = FVEngine(modules=modules, taker_stocks=TAKER_STOCKS, taker_position_cap=90, position_limit=95,
                      max_actions_per_s=20, band="40,70", idx_band="40,70", bandit=True, epoch_s=10,
                      bandit_hl=6, log_dir=str(log_dir))
    guard = Guard(engine, max_pos=100, max_actions_per_s=20, max_loss=5000, loss_avg_s=20,
                  max_disconnects=2, log_dir=str(log_dir))
    _, summary = run_backtest(guard, label, start, end, tick_ms=10, latency_ms=latency, events=base._ev,
                              runs_dir=output, verbose=False, log_ms=1000, exchange=exchange)
    if guard.kill_reason and guard.kill_reason.startswith("strategy raised"):
        raise RuntimeError(guard.kill_reason)
    engine._process_fills(guard.safe, engine.names)

    taker = engine.stats[Bot625Taker.name]
    maker = {}
    if with_exits:
        exit_module = engine._mods[PassiveExit.name]
        maker = {stock: {"lots": 0, "fills": 0, "edge": 0.0, "edge_lots": 0,
                         "markout_2s": 0.0, "markout_lots": 0} for stock in exit_module.inputs}
        with (log_dir / "passive_fills.jsonl").open("w", encoding="utf-8") as file:
            for time_ns, instrument, side, price, volume, liquidity, oid, trade_id, _, after in exchange.fills_log:
                if engine._take_plans.get(oid, ("",))[0] != PassiveExit.name:
                    continue
                if liquidity != "passive" or (after < 0 if side == "ask" else after > 0):
                    raise RuntimeError(f"invalid exit fill for {instrument}: {liquidity}, {side}, position {after}")
                fill = exit_module.fills.get(trade_id, {"time_ns": time_ns, "instrument": instrument,
                                                        "order_id": oid, "trade_id": trade_id, "price": price,
                                                        "signed_lots": volume if side == "bid" else -volume})
                file.write(json.dumps({**fill, "liquidity": liquidity, "position_after": after}) + "\n")
                row = maker[instrument]
                row["fills"] += 1
                row["lots"] += volume
                for metric, coverage in (("edge", "edge_lots"), ("markout_2s", "markout_lots")):
                    if fill.get(metric) is not None:
                        row[metric] += fill[metric]
                        row[coverage] += volume

    return {"pnl_mid": summary["pnl_mid"], "actions": summary["order_actions"], "violations": summary["violations"],
            "stop": guard.kill_reason, "taker_iocs": taker["takes"], "taker_lots": taker["lots"],
            "taker_fill_edge": taker["edge_lots"], "maker_by_stock": maker}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True, help="directory with orders.parquet and trades.parquet")
    parser.add_argument("--window", nargs=2, action="append", required=True, metavar=("START", "END"),
                        help="UTC timestamps, repeat for each cold-start window")
    parser.add_argument("--latency-ms", type=float, nargs="+", default=[5, 25])
    parser.add_argument("--out", type=Path, required=True, help="new directory for paired.json and per-arm logs")
    args = parser.parse_args(argv)
    windows = [(to_ns(start), to_ns(end)) for start, end in args.window]
    if any(start >= end for start, end in windows):
        parser.error("window end must be after start")
    if any(not math.isfinite(latency) or latency < 0 for latency in args.latency_ms):
        parser.error("latency must be finite and nonnegative")
    if len(set(args.latency_ms)) != len(args.latency_ms):
        parser.error("latencies must be unique")
    args.out.mkdir(parents=True)
    events = load_events(args.data_dir, end_ns=max(end for _, end in windows))
    pairs = []
    for index, (start, end) in enumerate(windows):
        if not len(events["ts"]) or not events["ts"][0] <= start < events["ts"][-1]:
            parser.error(f"window {index + 1} starts outside available data")
        base = SimExchange(events)
        base._advance_to(start - 1)
        for latency in args.latency_ms:
            prefix = f"{index + 1:02d}_{latency:g}ms"
            baseline = replay(base, start, end, latency, args.out, f"{prefix}_taker", False)
            treatment = replay(base, start, end, latency, args.out, f"{prefix}_passive_exit", True)
            pair = {"window": args.window[index], "latency_ms": latency, "baseline": baseline, "treatment": treatment}
            pair["delta_pnl_mid"] = treatment["pnl_mid"] - baseline["pnl_mid"]
            pair["delta_taker_lots"] = treatment["taker_lots"] - baseline["taker_lots"]
            pair["delta_actions"] = treatment["actions"] - baseline["actions"]
            pairs.append(pair)
            (args.out / "paired.json").write_text(json.dumps(pairs, indent=2) + "\n", encoding="utf-8")
            print(f"{prefix}: paired mid PnL change {pair['delta_pnl_mid']:+.2f}", flush=True)


if __name__ == "__main__":
    main()
