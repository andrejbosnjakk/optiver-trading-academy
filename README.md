# Optibook trading engine: Optiver × TU Delft Trading Academy 2026

An automated market-making and arbitrage engine for **Optibook**, Optiver's simulated exchange, built
for the Optiver × TU Delft Trading Academy competition (Nov–Dec 2026).

**Result: 7th of 50 teams** in the final round (team *Hedge Hogs*).

<p>
  <img src="docs/img/final_standings.png" alt="Final standings: Hedge Hogs 7th" width="49%">
  <img src="docs/img/final_leaderboard.png" alt="Final round, competition view" width="49%">
</p>

The repo holds three parts:
1. **An order-by-order exchange simulator** that replays recorded market data, including our own queue position.
2. **One trading engine** made of strategy modules that share risk, position limits and the request budget.
3. **The live tooling** to run that same engine unchanged on the real exchange, with a safety guard,
   automatic restarts and per-run analytics.

---

## The game

Every team trades the same instruments on one shared exchange, against Optiver's bots and each other:

| Instruments | |
|---|---|
| Stocks | ASML, SAP, NVDA, TSLA, AAPL, MU, UBER, PLTR, SNDK, RDDT |
| Dual listings | ASML_DUAL, SAP_DUAL: the same company on a second exchange |
| Futures | 3 expiries on ASML and on the OB5X index |
| ETF | OB5X_ETF, which tracks the index |
| Options | on ASML and OB5X |

The binding constraints:
- **Positions:** ±100 per instrument, counting open orders. Breaching it disconnects you.
- **Risk groups:** limits on combined delta per underlying, with forced liquidation at a penalty.
- **Request rate:** 25 requests per second for the whole team, and only one login per team.

So the real problem is **allocation**: every opportunity competes for the same position room and the
same requests.

## How the engine works

```mermaid
flowchart LR
    F[Order book & trade feed] --> FV[Fair values<br/>bot quotes, index, futures carry]
    FV --> M[Strategy modules<br/>each proposes orders with an edge]
    M --> A[Allocator<br/>position room, risk groups, request budget]
    A --> G[Guard<br/>rate limit, worst-case limits, reconnects]
    G --> X[(Exchange)]
    X --> L[Logs: fills, edge, markouts,<br/>requests per module]
    L --> S[summary.txt per run]
```

**Fair values** come from the bots' own quotes. Each stock has a pair of maker bots whose mid is a
tight estimate of value. Duals equal their home stock. Futures are the stock plus carry. The ETF and
the index futures are the weighted basket of their stocks.

**Modules** each look for one kind of edge and report it. The allocator decides what gets sent:

| Module | What it does | Where the edge comes from |
|---|---|---|
| `bot625_taker` | Sends an IOC when a large bot order (625 lots) rests away from fair | The bot misprices for a moment; we take it |
| `bot625_preposition` | Rests an order where that bot will sweep next | The bot sweeps through resting orders on arrival |
| `stock_mm` | Quotes both sides of every stock at the inside, full position room | Taker bots that cross the spread both ways |
| `fut_mm` | Quotes ASML futures and duals relative to competitors, hedged in the stock | Futures bots trading off fair |
| `idx_mm` | Quotes the ETF against the index | Same idea, index side |
| `dual_arb` | Takes when a dual and its home stock cross | Pure arbitrage |

Each quoting module's distance from fair is tuned live by a **bandit** that tries several floors and
keeps the ones that earn most per minute. Every fill is logged with its edge versus fair, and its
markout 1 s and 5 s later, so each module's value can be measured.

## What we learned

### 1. Measure each strategy separately
Each live run produces a per-module breakdown. This is the one that told us where the money actually was:

![PnL by module](docs/img/pnl_by_module.png)

### 2. The rate limit is a budget
With 25 requests per second shared by everything, the question is the edge **per request**. Taking
earns about 5× more per request than resting quotes, but quotes catch far more volume. The allocator
spends requests where they earn the most.

![Edge per request](docs/img/edge_per_request.png)

### 3. Read the public tape
On the final morning the leaders were making ~2× our PnL. Reading their trades on the public ticker
showed why: equal buy and sell volume in every stock, almost all against bots, at a consistent spread.
They were passive market makers holding full-size quotes at the inside. We had been optimising what
our simulator could measure (taking), and it couldn't model this flow.

![Top team's spread capture](docs/img/competitor_spread.png)

### 4. Structural limits beat clever signals
The three ASML futures can hold ~285 lots, but the stock and the dual that hedge them only ~180. With
one-sided flow the hedges hit their limits within a minute, and futures quoting, our best module,
went one-sided for the rest of the run. Capping the futures position keeps the hedge legs free:

![ASML pin](docs/img/asml_pin.png)

### 5. Queue position is volume
Our quotes were cancelled and re-sent on every small fair-value move, so we kept losing our place in
the queue. Holding a quote while it's still safe and competitive (pull within 1 tick of fair, move
only when clearly behind) more than doubled our TSLA volume in the same busy market:

![Queue mode](docs/img/queue_mode.png)

### 6. Fair value alone is not enough
For ASML and OB5X options, we developed Black–Scholes valuation models, passive market-making
and active option-taking strategies, with inventory-aware quoting and dynamic delta hedging.

Historical order-flow analysis showed that identifying theoretical mispricing was not sufficient
to guarantee profitable execution. Adverse selection, execution latency, hedging costs and the
shared request budget all influenced the realised edge.

We also developed option-aware portfolio risk controls that account for outstanding orders,
hedge obligations and combined underlying exposure. Across three ten-minute simulated holdout
rounds, these controls substantially improved portfolio performance relative to the baseline:

| Metric | Baseline | Improved risk controls |
|---|---:|---:|
| P&L at 5 ms latency | 24,488 | 29,684 (+21.2%) |
| P&L at 25 ms latency | 18,073 | 26,000 (+43.9%) |
| ASML risk notices at 5 ms | 223 | 0 |
| ASML risk notices at 25 ms | 264 | 0 |

The incremental profitability of passive option quoting was sensitive to latency, adding
approximately 651 in simulated P&L at 5 ms but reducing it by 334 at 25 ms relative to the
risk-only configuration.

Although option-aware risk controls were integrated into earlier launch configurations, the
final build prioritised other trading strategies, leaving dedicated options trading and its
specialised risk controls disabled. General exposure calculations retained support for index
option positions.

The valuation models, strategies, risk controls, calibration results and replay experiments
remain available in the repository.

[Detailed options calibration and replay results](optisim/experiments/options_comp4/FINAL_QUOTING.md)

### The final day, build by build
Each build was a 15–30 minute live test, judged module by module. The exchange reset at 11:17 brought
a busier, more competitive market, so only runs on the same side of the line compare directly.

![PnL by build](docs/img/pnl_by_build.png)

| Build | Change | Kept? |
|---|---|---|
| live21a | Baseline: taker + futures/dual/ETF quoting | — |
| live24 | Prepositioning ahead of the 625 bot's sweeps | ✓ |
| live25 | Stock market making at the inside, full room | ✓ |
| live26 | Request reallocation, latency tweaks | ✗ (volume fell) |
| live27 | live26 with live25's stock market making | ✗ (no gain) |
| live28 | ASML futures position caps, AAPL | merged into live29 |
| **live29** | **+ queue-holding quotes (final build)** | ✓ |

## Repository layout

```
optisim/
  sim_exchange.py, book.py     exchange simulator: rebuilds the book from the feed, models latency,
                               queue position and the exchange's limits
  backtest.py, data.py         backtest runner and data loading
  strategies/fv_engine.py      the trading engine (all modules, allocator, bandit)
  live/                        live runner, guard, flatten, log summariser, probes
  live/launch_live29/          the final build's launch scripts and parameters
  experiments/, analysis/      the studies behind each decision (bot behaviour, sweeps, replays)
  tests/                       109 tests: book rebuild, queue position, limits, live path, modules
docs/
  ENGINEERING_LOG.md           detailed notes kept during the competition
  Optibook_Strategy_Playbook.pdf   our write-up of the exchange and strategies
  runbooks/                    live-run procedures
  img/                         charts (make_figures.py) and screenshots
legacy/                        the first standalone algorithm (dual-listing arbitrage)
```

## Running it

Python 3.11+ with `numpy`, `pandas` and `pyarrow`. Run the tests with `python -m pytest optisim/tests`
(109 pass without data; `test_live.py` needs recorded market data).

- **Backtests** need recorded exchange data, which isn't included because it's the course's. With
  your own data in the same format:
  `python -m optisim.backtest --strategy optisim.strategies.fv_engine:FVEngine --data-dir <dir> --start ... --end ...`
- **Live** needs Optiver's `optibook` client and a course account. `optisim/live/launch_live29/start.sh <minutes>`
  starts a detached run that restarts itself after a stall. Logs and `summary.txt` are packaged at the end.

## Team and credits

**Andrej Bosnjak ([@andrejbosnjakk](https://github.com/andrejbosnjakk))** — Core trading engine, exchange simulation and live execution infrastructure.
- **Simulator:** The order-by-order exchange simulator, including queue position, latency and exchange limits.
- **Engine:** The trading engine with its allocator and bandit, and every module in the final build (taker, prepositioning, stock, futures and ETF market making, dual arbitrage, hedging).
- **Live tooling:** The live runner, safety guard, launch scripts and log analytics.
- **Research and testing:** Market-data studies supporting the final-build strategies and live testing, including the final-day iterations from live21a to live29.

**Aleksej Leon Gajica ([@AleksejLeonG](https://github.com/AleksejLeonG))** — Options strategy development, quantitative research and portfolio risk management.
- **Options valuation:** Implemented Black–Scholes pricing and Greeks for stock and index options using live market data.
- **Strategy development:** Developed passive market-making and active mispricing strategies, including inventory-aware quoting and dynamic delta hedging.
- **Risk management:** Developed option-aware portfolio exposure controls accounting for outstanding orders, hedge obligations and combined underlying exposure.
- **Quantitative research and testing:** Analysed order flow, adverse selection, execution latency and profitability through historical market replays, strategy calibration and automated tests. In simulated holdout tests, the risk controls improved portfolio P&L by 21–44% while eliminating ASML risk-limit notices.
- **Strategy evaluation:** Assessed the viability of options trading under shared execution and request constraints, informing final strategy selection.

Built during the Optiver × TU Delft Trading Academy. Not affiliated with or endorsed by Optiver. No
course material, exchange data or credentials are included.