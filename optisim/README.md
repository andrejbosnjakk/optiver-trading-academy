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

### Competition practice profile (opt-in)

The current practice setup can be selected explicitly without changing the ordinary `FVEngine`
defaults:

```powershell
python -m optisim.backtest --strategy optisim.strategies.competition_engine:CompetitionEngine `
    --run-name competition --data-dir comp --start "2026-11-27 10:12" --end "2026-11-27 10:22" `
    --tick-ms 25 --latency-ms 2 --guard --max-pos 100 --max-actions-per-s 22 --duration-s 590
```

This composes `dual_arb`, `stock_futures`, the ASML/SAP and ETF makers, stock reversion
(PLTR/UBER/RDDT), OB5X option taking, and selective ASML and OB5X option quoting. The stock
strategy uses a reference from before the book update, takes dislocated quotes, and works or
takes exits against its remaining inventory. Adjust stock instruments, order sizes and price
thresholds with `--param`, for example
`--param stock_instruments=PLTR,UBER --param stock_size=1 --param option_min_edge=0.20`.
The profile defaults option quoting to five lots per side and selects up to three sides across both
chains. It nets filled option delta by hedge instrument with a 0.5-lot rebalance band. Urgent hedges
go first. At the action limit, a higher-scoring quote can reserve up to two updates over a lower-scoring
take. The guard also closes the standalone stocks at shutdown. The example uses all instruments in
the Nov 27 recording so quotes and their hedge legs are available.

For live use, upload `fv_engine.py`, `competition_engine.py`, `option_valuation.py`,
`live_runner.py`, and `guard.py` to the same folder (plus the normal exchange client), then run
`python live_runner.py competition_engine:CompetitionEngine --max-pos 100 --max-actions-per-s 22 --duration-s 180 --log-dir logs_competition`.

Output goes to `runs/<run_name>/`:

| file | contents |
|---|---|
| `ticks.parquet` | per tick and instrument: position, cash, market best bid/ask and volume, our best bid/ask and volume, our open orders/volume |
| `pnl.parquet` | per tick: pnl marked at mid, pnl marked at last traded price (what Optibook uses), cash |
| `fills.parquet` | each of our fills: time, instrument, side, price, volume, `liquidity` (passive / aggressive / penalty), our order id, `cause_order_id` (the historical order we traded with), position after |
| `actions.parquet` | each order action: sent time, effective time, type, params, success, error |
| `summary.json` | final pnl, positions, fill counts, violations, events/second |

Replay speed: about 1.6M events/s with a strategy that does nothing, so the full 26h runs in about 4s plus 2s to load.

## Option valuation

Read-only CSV snapshot from an order feed, using the supplied UTC replay time:

```
python -m optisim.analysis.option_values comp --at "2026-11-27 08:15Z" > options.csv
python -m unittest optisim.tests.test_option_valuation
```

Pass `--definitions instruments.json` with an export from the same instance to cover the
entire listed universe, including options with no feed rows. Otherwise the snapshot uses
the instrument IDs observed in the orders file and the simulator's instrument definitions.
Each option has its reference instrument, pricing inputs, market bid/ask and model marks,
or a reason for a missing mark.

The stock reference is its two-sided midpoint after removing our displayed volume. An
index uses a future on the same index with identical expiry, discounted to implied spot.
The snapshot uses the last available book as of the timestamp, with no age cutoff.
Volatility defaults to the course exercise value of 3.0 (300%) and can be changed with
`--volatility`. An explicit index-option volatility in contract metadata takes priority.
Rates use contract metadata when present and otherwise default to 0.03. Delta and gamma
are with respect to spot. Vega is per unit of decimal volatility (divide by 100 for one
volatility point). Hedge delta is the option price sensitivity per unit move of the
reference instrument. At exact expiry the model returns intrinsic value, half-delta
at the strike and undefined gamma there. Past expiry it reports an expired contract.

For in-process use, `FVEngine(modules=[], value_options=True)` is valuation only.
After each tick, read `engine.option_valuation.rows` for the latest snapshot. With trading
modules configured, the same flag additionally observes their run. For flat uploads
using this flag, include `option_valuation.py` next to `fv_engine.py`.

The regression fixture covers the course notebook's 31-instrument inventory and all 12
listed options. At team baseline `f7639eb`, the default modules on its synthetic
one-second tape (100 ms decision interval, 5 ms latency, position limit 30, 20 actions/s)
produced 23 actions, 23 fills, mid P&L -17.50 and zero violations.

## Running live

Copy `live_runner.py` and your strategy file to the cloud environment, then:
`python live_runner.py my_strategy:MyStrategy --tick-ms 100`. It only needs `optibook`. It
calls `on_tick` on the same tick grid as the sim and reconnects after a forced disconnect.

## Option quoting

To run the team's default modules together with option quoting in a replay, construct
`FVEngine(modules="dual_arb,stock_futures,etf_futures,pcp,option_mm")`.
For an isolated replay, use `FVEngine(modules="option_mm")`. The module discovers calls
and puts from the same contract definitions as the valuation snapshot.

The starting settings quote up to three lots per side. Each price sits at least 0.15
price units from model fair value. The module adds half the reference spread times
absolute hedge delta and widens the side that would increase existing option inventory.
It caps size using displayed hedge depth and the shared allocator's available room.
These settings are starting assumptions for replay experiments. For a fixed-spread
comparison, use `FVEngine(modules={"option_mm": {"dynamic": False}})`.

Set `underlying="ASML"` to quote only ASML options. An optional
`sweep_window_ms=[start, end]` restricts those quotes to the next contract in the
same-expiry call/put sequence after a public 40–59-lot IOC. The window uses the
observed order timestamp. Quote prices, hedges and limits use the existing paths.
At expiry the module withdraws the quote through the order manager.

Quotes are passive against the visible book when priced. The market can move during
submission. A missing, one-sided or stale reference (one second by default) triggers
withdrawal through the shared action budget. Outstanding orders remain exposed until
cancellation succeeds.

The engine revalues the delta of inventory filled by `option_mm` and nets it across
strikes sharing a hedge instrument. Stock options hedge in their stock and OB5X
options in their same-expiry future. The default `rebalance_band=0.5` targets the
nearest whole lot. Set a larger band to tolerate more residual delta and trade less.
Target changes go through the shared hedge IOC path. Partial fills leave the remaining
lots owed for a later pass, subject to available liquidity and the existing limits.
The module holds the last usable delta when a reference goes stale. It tracks fills
from the current engine session, so pre-existing option inventory and parity trades
are outside its hedge targets. Option hedge targets stay outside the stock and index
makers' group delta so their band hedgers do not undo them.

Run `python -m unittest -v optisim.tests.test_option_quotes optisim.tests.test_option_valuation`
for the synthetic all-contract replay and valuation checks.

## OB5X option taking

Add `option_take` to the team's module list to enable this strategy, for example
`FVEngine(modules="dual_arb,stock_futures,etf_futures,pcp,option_take")`.
It discovers OB5X options by their instrument metadata and values them from the
same-expiry future. It proposes up to five lots at the visible opposite price.
An optional `max_size` allows larger trades at `large_edge` when both displayed books
can cover the trade and its hedge. `recheck_ms` reprices delayed IOC candidates before sending.
Set `"cross_strike_size": 15` or `"cross_strike_size": 20` in the `option_take`
module settings to enable an additional size tier. It requires a fresh same-expiry,
same-type quote at another strike confirming a vertical bound violation by at least
one tick. The take also requires sufficient visible option and hedge depth, a future
spread of at most 2.00 and at least 1.00 of edge per option after hedging and a
10-volatility-point move against the trade. The other strike supplies a price check.
The take and its matching-future hedge still use the shared allocator.
The estimated edge deducts the delta-weighted half-spread of the hedge. The
allocator applies its inventory adjustment to the base edge floor of 0.25,
ranks these opportunities alongside the team's other takes and sends IOC orders
using its existing position, hedge capacity and rate checks.

The option delta tracker nets fills by hedge future and rebalances via the
shared hedge orders on the next pass. Hedging and taking reuse the valuation
when they read the same book context in a pass. References older than one second or
without a usable two-sided book suspend new takes. To use the module in a flat
deployment, include `option_valuation.py` next to `fv_engine.py`.
On shutdown the guard includes open option delta in its existing stock and index group hedges.
During a strategy pass, successful IOC fills update hedge debt before the next order is sized.
The engine nets option fills from the pass before sending their hedge. Option entries also account
for working option quotes and the exposure cap that applies to their hedge instrument.

Run `python -m unittest optisim.tests.test_option_take` for the targeted replay checks.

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
* **Delta penalty**. The sim nets delta by instrument group. Options use spot/index delta from the trading valuation, including a same-index, same-expiry future for index options, metadata volatility where available (150% for the listed OB5X contracts) and a 300% stock-option default. The `option_vol` constructor argument overrides the default when metadata has no volatility. A missing usable valuation falls back to ±0.5. When a fill puts |delta| at 100 or more, the sim starts a 10 s timer. It rechecks groups carrying options before charging and closes 10% of delta when the penalty applies from same-sign linear positions at mid ∓2% and logs a `penalty` booking. If |delta| is still ≥ 100, the timer restarts.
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
