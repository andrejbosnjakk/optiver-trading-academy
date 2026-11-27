# Optiver x TU Delft Trading Academy — optisim

A local, order-by-order backtester for the Optibook exchange, the strategies we built on it, and the
live tooling (guard, runner, flatten) that runs the same strategy code unchanged in the course cloud.

This README is the living record of **why** things are built the way they are. It is updated with
every change that alters behaviour or produces new results.

```
optisim/
  sim_exchange.py      SimExchange: same interface as optibook.synchronous_client.Exchange
  book.py              historical limit order book rebuilt from the feed
  data.py              parquet loading (dictionary-encoded), datasets, tick conversion
  instruments.py       instrument definitions (instruments.json, else derived from names)
  backtest.py          run_backtest + CLI, parquet logs under runs/<run_name>/
  convert_dump.py      optibook_dump -> dump/, and dump + fut -> combined/
  strategies/          do_nothing, ioc_roundtrip, rest_best_bid, dual_arb, dual_mm, fv_engine
  live/                live_runner, guard, flatten, dump_instruments, pull_data
  analysis/            dual_crossings, dual_arb_sweep, busy_sweep, fv_sweep
  tests/               rebuild, queue position, limits, live path (fake optibook)
```

Usage details: [optisim/README.md](optisim/README.md). Market data, run output, live logs and the
course workspace are **not** in git (see `.gitignore`).

---

## 1. The simulator

### 1.1 Rebuilding the book
The historical feed has one row per order event. Only **limit** rows can rest; IOC rows never enter
the book. Prices are kept as integer ticks to avoid float drift. Each side keeps a sorted list of
price keys (`-tick` for bids, `+tick` for asks) so on both sides "smaller key = better price" and the
best level is index 0.

Validation: the rebuilt book matches the recorded snapshots exactly — lean 18,927/18,927, dump
557,439/557,439 sampled snapshots over all 31 instruments. Where datasets overlap (lean vs dump,
fut vs dump) they are identical event for event.

### 1.2 Our orders in a historical market
We cannot change history, so our impact is modelled explicitly:

* **Consumed counters.** When our IOC takes liquidity from a historical order, that order gets a
  `consumed` count; its effective volume is `remaining - consumed`. Nobody else can trade that
  liquidity again, so we never get filled twice on the same lots.
* **Latency (blocking model).** Every action replays history up to `now + latency` before it takes
  effect, so we act on a book that has moved on — the main source of missed arbs.
* **Queue position.** When our limit order joins a level, we record the ids of the historical orders
  already resting there. Volume ahead of us = their current effective remaining. They leave the
  queue by cancels or trades; new historical orders join behind us.
* **Passive fills.** A historical aggressive trade of volume V at our price fills us by
  `max(0, V - better-priced volume - volume ahead - our own higher-priority volume)`, capped at our
  remaining. Conservative: we only get what would provably have reached us.

### 1.3 Exchange rules
Reproduced because breaking them disconnects us (all orders deleted):
worst-case position ±100 per instrument (position + all open orders on that side), 200 lots of open
orders, 25 actions per rolling second. **Delta penalty**: |delta| ≥ 100 in an instrument group for
10 s → 10% of the position closed at mid ±2%. Delta per lot: stock/dual 1, futures `e^{rτ}`,
ETF 0.25, options Black–Scholes delta at vol 0.3; r = 0.03.

PnL is reported both at mid and at last traded price; mid is the honest one for inventory.

---

## 2. The opportunities and the theory behind each

| Module | Fair value | Hedge |
|---|---|---|
| `dual_arb` | X_DUAL and X are the same asset → their prices should match | X, 1:1 |
| `dual_mm` | quote X_DUAL around mid(X), skewed by position, never crossing fair | X, 1:1 |
| `stock_futures` | F = S·e^{rτ} (no dividends, r = 0.03) | X / X_DUAL, ratio e^{rτ}; or an opposite-held other expiry |
| `etf_futures` | ETF = 2.5 + 0.25·X, X = F·e^{-rτ} | index futures (ratio 0.25·e^{-rτ}) or the stocks |
| `index_basket` | OB5X future = e^{rτ}·Σwᵢ·Sᵢ/1000 | the five constituents |
| `pcp` | C − P = S − K·e^{-rτ} | put 1:1 (opposite side) and the underlying |
| `small_mm` | unhedged quotes in MU/PLTR/RDDT/SNDK/UBER | none |

OB5X weights are **estimated** by regression (AAPL 119.27, ASML 933.31, NVDA 912.14, SAP 170.06,
TSLA 2171.23) until `live/dump_instruments.py` fetches the real ones from the exchange.

### Why duals first
The dual crossing analysis: each direction is crossed ~31–35% of the time with a median edge of 0.08.
In busy hours (26 Nov 14:00–18:46) crossings last only 11–29 ms, so latency decides who wins.
Unhedged dual_arb over 26 h: 64.7k at 1 ms, 57.9k at 5 ms, 42–49k at 20 ms, 36–46k at 50 ms; the
share of one-legged misses grows from 2.5% to 29% with latency. Hedged dual_arb on the busy hours:
17.2k at 5 ms, 11.1k at 20 ms, zero delta penalties.

### Market making in the dual and the fair guard
Skew moves both quotes by `skew · position` to lean inventory back to zero, but **a quote may never
cross fair** (ask ≥ fair + margin, bid ≤ fair − margin): otherwise a large position makes us pay
edge to unwind. Best on busy hours: min_edge 0.08, skew 0.001–0.003, size 20 → ~15.1k at 5 ms.

---

## 3. FV engine: modules report, one allocator decides

All modules share one position limit, one action budget and the same hedge instruments (ASML is a
hedge for duals, futures, the index basket and options). Letting each strategy size itself
independently double-books that capacity. So modules only report `Opp` objects (instrument, side,
price, size, edge per lot, hedge plans), and one allocator, every tick:

1. turns new fills into **owed hedges** (fractional ratios accumulate, go out as whole lots);
2. sends owed hedges first (IOC at best ± `hedge_slack`), never past the position limit;
3. ranks takes by edge; requires `edge > min_edge·(1 + unwind·p/max_pos)` where p is the position in
   the trade's direction — adding to a position needs more edge, reducing needs less;
4. sizes by the **worst case** (position + owed hedges that add risk + open orders) on the instrument
   and every hedge leg, with fresh positions after every trade, so the best edges get capacity first;
5. spends the remaining action budget (20/s, below the exchange's 25) on quotes.

**Worst case for owed hedges.** An owed hedge counts only when it adds to the risk on that side. An
unsent hedge in the opposite direction is not room — counting it as room caused limit breaches.

### Delta groups (27 Nov)
ASML, ASML_DUAL and the three ASML futures form one delta group: delta = X + X_DUAL + Σ e^{rτ}·F.
The engine tracks our own group delta (other modules' hedges in the same stocks are excluded) and if
a residual ≥ 1 lot lasts longer than `hedge_wait_ms` (refused or missed hedge, partial fill) it is
owed on the stock leg with most room. The guard's kill switch closes this **group** delta — it used
to close only X + X_DUAL, which undid the futures hedge on a kill.

### Futures changes after the first live run (27 Nov)
Live (8.6 min, +5.8k): stock futures earned ~85%; ASML capacity was the binding constraint while
only 4.5 of 20 actions/s were used. Changes tested in the sim (16:00–17:00, 5 ms):

| variant | max_pos 30 | max_pos 100 (delta penalties) |
|---|---|---|
| old engine | 9,951 | 23,538 (26) |
| split hedge over X/X_DUAL by capacity | 9,386 | 21,923 (9) |
| same, no zero-edge exit | 9,311 | 22,173 (12) |
| same, no calendar netting | 9,306 | 22,070 (10) |
| **price-ordered legs, no split (default)** | **9,985** | **23,206 (12)** |

* **Routing hedges by capacity loses money**: X_DUAL is wider, so hedging there costs more than the
  extra capacity earns (~7k over the 4.8 h tune window at max_pos 30). Default: hedge at the better
  price, the other leg only if the first is full (`split=False`).
* **Calendar netting** (hedge with another expiry we hold the opposite way, when it's at or better
  than fair) is roughly neutral; kept on because it frees stock capacity.
* **Exit at ~0 edge** (`exit_edge=0.0`, capped at the current position so it never flips) is
  roughly neutral; kept on.
* Fewer delta penalties at max_pos 100 (26 → 12) because of group-delta reconciliation.
* `dual_mm` is off by default; it competes with futures hedges for ASML capacity.

Full tune window (26 Nov 14:00–18:47, 5 ms) — the 1-hour result did **not** hold up:

| variant | max_pos 30 | max_pos 100 (delta penalties) |
|---|---|---|
| old engine | 32,084 | 89,967 (55) |
| new default (no split, calendar + exit on) | 30,101 | 83,455 (51) |

| safety fixes only (calendar off, exit off) | 31,971 | 89,621 (47) |

Stock-futures pnl fell from 33.4k to 30.0k (max_pos 30) and from 95.6k to 90.1k (max_pos 100) with
calendar netting and the ~0-edge exit on: they look neutral over one hour but cost money over 4.8 h.
The safety fixes alone (no hedge past the limit, worst-case owed hedges, group-delta reconciliation)
cost nothing measurable. Old engine at 1 ms: 33.5k / 94.7k.

### Where the delta penalties come from
All 55 penalties of the old engine on the tune window (max_pos 100) are in **TSLA**. One OB5X future
needs ~2.17 TSLA as a hedge (weight 2171/1000), so `index_basket` hedges fill TSLA first; TSLA is the
only instrument in its delta group, nothing offsets it, and sitting at ±100 for 10 s is a penalty
(10% closed at mid ±2%). Example: buy 33 OB5X_202706_F → sell 73 TSLA → TSLA −100 → penalty 10 s
later. Fix: `delta_limit=95` caps stocks that are alone in their group below the threshold.

### Exit threshold by utilisation
`util_exit=True`: a trade that reduces the future position needs `min_edge·(1 − 2|p|/max_pos)` —
about min_edge when nearly flat, 0 at half full, negative near the limit (pay a little to free
capacity), capped at |p| so it never flips.

Tune window, 5 ms (baseline = safety fixes only):

| variant | max_pos 30 | max_pos 100 (delta penalties) |
|---|---|---|
| old engine | 32,084 | 89,967 (55) |
| safety fixes only | 31,971 | 89,621 (47) |
| + utilisation exit | **35,327** | **90,557** (46) |
| + delta_limit 95 | – | 89,104 (**0**) |

The utilisation exit is the first futures change that beats the old engine (+10% at max_pos 30,
where capacity binds hardest; +1% at 100). A fixed exit at 0 edge recycles capacity too eagerly;
scaling the threshold with utilisation only gives up edge when capacity is actually scarce.
The TSLA cap removes every penalty for ~0.5k.

Out of sample (test window 26 Nov 18:47 – 27 Nov 08:30, no retuning), utilisation exit + delta_limit 95:

| 5 ms | safety fixes only | + util exit + delta_limit 95 |
|---|---|---|
| tune, max_pos 100 | 89,621 (47 penalties) | 90,402 (0) |
| test, max_pos 30 | **158,280** | 150,625 |
| test, max_pos 100 | 347,281 (**455** penalties) | **354,756** (0) |

* `delta_limit=95` is kept: it removes every delta penalty (455 on the test window) at no visible cost.
* `util_exit` did **not** hold out of sample at max_pos 30 (−5%, futures pnl 177.7k → 161.7k after
  +10% on the tune window); at max_pos 100 the combination is +2%. It stays an option, off by default.

---

## 4. Live

`live/live_runner.py` wraps any strategy in `Guard`:
* loop without sleep; local rate limit 20 actions/s;
* refuses any order whose worst case passes `max_pos` (run the engine's `position_limit` below the
  guard's `max_pos`, e.g. 80 vs 100, so hedges always have room);
* kill switch: pnl `max_loss` below its peak, or 2 disconnects → cancel all, close group deltas, stop;
* reconnect with a **fresh `Exchange()`** each time (a dropped client can keep stale state); if the
  login error mentions a blacklist/ban, stop for good instead of retrying; other failures retry with
  backoff 1, 2, 4 … 30 s;
* CSV logs of every action (with round-trip `call_ms`), fill, pnl snapshot and event.

`live/flatten.py` cancels everything and closes all positions.

### Speed: event-driven loop and batched actions
optibook runs all network I/O on a background asyncio thread; every sync call (`insert_order`, ...)
schedules a coroutine there and blocks for the reply — one round trip (2–4 ms live) per action.

* **Event-driven.** `InfoClient.add_message_callback` is called on the network thread for every info
  message (book, order event, trade tick). The callback only stores (exchange timestamp, receive time)
  and sets a `threading.Event`; the main loop blocks on it and runs one pass on the latest state. No
  polling or sleep; messages that arrive during a pass coalesce into the next one; a 50 ms idle
  wake-up keeps timers running in a quiet market.
* **Batched actions.** `SafeExchange.batch()` schedules each insert/amend/delete coroutine on the loop at
  once (in call order, so a delete goes out before the insert that replaces it) and collects the replies
  at `flush()`: a batch of N costs ~1 round trip instead of N. The engine batches hedges and quote
  updates; a take stays synchronous because its hedge depends on the fill. A replacing quote is sized as
  if the old one could still fill completely, since both are in flight together.
* **Light per-event path.** No pandas; fill logging and the pnl check run after the strategy, at most
  every 100 ms; positions are cached within a pass and dropped after every action.
* **Measured.** Fake optibook client (real asyncio loop thread): event → first order sent 66–106 µs
  median; 5 batched inserts ≈ 1 round trip vs 5 sync ≈ 5. Engine pass on comp (all modules + fut_mm):
  0.33 ms median, 2.7 ms p99. Every action logs `react_us` (receive → send) and `exch_to_send_us`
  (exchange timestamp → send) to check this live.

```
python -u live_runner.py fv_engine:FVEngine --param modules=dual_arb,stock_futures,etf_futures,pcp     --param position_limit=100 --param max_actions_per_s=24 --max-pos 100 --max-actions-per-s 24     --max-loss 1500 --log-dir logs3
```

With ~190 futures lots on, pnl at mid can swing several hundred in seconds; a 500 `max_loss` may kill
a healthy run. Pick it consciously.

---

## 5. Data and windows
* `lean/` 4 instruments; `dump/` all 31 (25 Nov 16:08 – 26 Nov 18:46); `fut/` 26 Nov 14:00 – 27 Nov
  08:30 without the book before 14:00; `combined/` = dump + fut tail (use past 18:46).
* Tuning window 26 Nov 14:00–18:47; test window 26 Nov 18:47 – 27 Nov 08:30, no retuning.

## 6. Next
Bot-pair fair values per instrument (vs BBO mid, 1 s / 5 s markouts), implied vol from bot mids,
passive futures market making with requotes on the underlying's fair, event-driven callbacks, and the
full per-module tune/test report at 1 and 5 ms.
