# optisim: SimExchange backtester for Optibook

SimExchange replays the historical Optibook order feed (`lean/`) one order event at a time. It
exposes the same methods as `optibook.synchronous_client.Exchange`, so a strategy runs unchanged
in the sim and live.

Run every command from the folder that contains `optisim/` and `lean/` (Python 3, pandas, pyarrow).

## Writing a strategy

A strategy is any object with `on_tick(exchange)`. It uses only the normal Exchange methods:
`insert_order`, `amend_order`, `delete_order`, `delete_orders`, `get_outstanding_orders`,
`get_last_price_book`, `get_positions`, `get_positions_and_cash`, `get_cash`, `get_pnl`,
`poll_new_trades`, `get_trade_history`, `poll_new_trade_ticks`, `get_trade_tick_history`.
Keep strategy files free of optisim imports so the same file can be uploaded to the cloud.
If a strategy needs the time, use the pattern in `strategies/ioc_roundtrip.py`:
`exchange.sim_time_ns()` in the sim, `time.time_ns()` live.

## Running a backtest

```
python -m optisim.backtest --strategy optisim.strategies.ioc_roundtrip:IocRoundTrip ^
    --run-name my_run --start "2026-11-25 17:00" --end "2026-11-25 18:00" ^
    --instruments ASML --tick-ms 100 --latency-ms 5
```

Times are UTC. Leave out `--start`/`--end` to run over all ~26h. Leave out `--instruments` to load all four.
From Python: `from optisim.backtest import run_backtest; ex, summary = run_backtest(MyStrategy(), "name", start, end, ["ASML", "ASML_DUAL"])`.
Pass `events=load_events(...)` to reuse loaded data across many runs (parameter sweeps).

Output goes to `runs/<run_name>/`:

| file | contents |
|---|---|
| `ticks.parquet` | per tick and instrument: position, cash, market best bid/ask and volume, our best bid/ask and volume, our open orders/volume |
| `pnl.parquet` | per tick: pnl marked at mid, pnl marked at last traded price (what Optibook uses), cash |
| `fills.parquet` | each of our fills: time, instrument, side, price, volume, `liquidity` (passive / aggressive / penalty), our order id, `cause_order_id` (the historical order we traded with), position after |
| `actions.parquet` | each order action: sent time, effective time, type, params, success, error |
| `summary.json` | final pnl, positions, fill counts, violations, events/second |

Replay speed: about 1.6M events/s with a strategy that does nothing, so the full 26h runs in about 4s plus 2s to load.

## Running live

Copy `live_runner.py` and your strategy file to the cloud environment, then:
`python live_runner.py my_strategy:MyStrategy --tick-ms 100`. It only needs `optibook`. It
calls `on_tick` on the same tick grid as the sim and reconnects after a forced disconnect.

## Model (what the sim assumes)

* **Book**: rebuilt from limit-order rows only (IOC rows never rest), prices in 0.01 ticks. It matches 100% of the exchange snapshots (`test_rebuild`).
* **Time and latency**: order actions block like the synchronous client. Each call first replays history up to `now + latency_ms` (events in between apply first), then takes effect, then returns. Each blocking call therefore costs `latency_ms` of simulated time. Getters are free. If `on_tick` overruns, the next tick is the next grid point after the current time.
* **Queue position**: when our order starts resting at price q, the ids of the historical orders already at q on our side are recorded. Volume ahead = their current remaining volume, so cancels and fills ahead of us move us up. Orders that arrive later queue behind us.
* **Passive fills**: only an incoming historical `new` order (limit or IOC) on the other side that crosses q fills us. Fill = `max(0, its volume - historical volume at better prices - volume ahead of us at q - our own higher-priority volume)`, capped at our remaining volume. History itself is never modified. The trades feed is not used for fills.
* **Aggressive fills** (IOC, or a limit that crosses): match the historical book at the effective time, best price then time priority, one fill per historical order. Each historical order keeps a `consumed` counter so the same liquidity can't be taken twice. When our passive fill comes from an incoming limit order, that order's consumed counter is increased too. The book returned by `get_last_price_book` is history minus consumed, plus our own orders.
* **Limits**: these are checked when an action takes effect. Breaking one rejects the order, disconnects you and deletes all your orders.
  * Worst-case position: `position + open orders on that side + new` must stay within ±100.
  * Open volume: at most 200 lots per instrument.
  * Order actions: at most 25 per rolling second (insert, amend, delete and `delete_orders` each count as one).

  The sim reconnects at the next tick. Calls made while disconnected raise the same AssertionError as the real client, and the driver counts them.
* **Delta penalty**: delta = position(X) + position(X_DUAL). If |delta| ≥ 100 for 10s, 10% of the delta (rounded down) is closed at mid ∓2%. The closing comes from the instrument with the largest same-sign position. It is booked like Optibook's single-sided booking: it changes position and cash, is logged in fills as `penalty`, and is not one of your trades. If |delta| is still ≥ 100, the 10s clock restarts.
* **PnL**: cash + position × market mid (from the historical book), and cash + position × last traded price. Our own fills also count as public trade ticks.

Choices where the real exchange's behaviour is unknown (change them in `sim_exchange.py` if you learn otherwise):
* `amend_order` must keep volume > 0 and keeps priority even when the volume goes up.
* A price that is not on the 0.01 tick is rejected without a disconnect.
* Our orders never trade with each other.

Known optimism: history does not react to our orders, so we can be filled when the real crowd might have moved first.

## Tests and analysis

```
python -m optisim.tests.test_rebuild          # book vs all 18,927 pricebook snapshots
python -m optisim.tests.test_do_nothing       # full 26h: pnl 0, no fills
python -m optisim.tests.test_ioc_roundtrip    # IOC buy/sell vs an independent naive book; cash and positions by hand
python -m optisim.tests.test_queue_position   # queue position over time and the event behind a passive fill
python -m optisim.tests.test_limits           # position / open volume / rate limits, delta penalty
python -m optisim.analysis.dual_crossings     # X vs X_DUAL crossing frequency, edge, lots, duration; overall and per UTC hour
python -m optisim.analysis.dual_arb_sweep     # strategies/dual_arb.py over 26h for latency x min_edge (10 ms ticks, 4 runs in parallel)
python -m optisim.analysis.busy_sweep         # hedged dual_arb.py and dual_mm.py on the busy hours (26th 14:00-18:46): pnl, markouts, penalties
```
