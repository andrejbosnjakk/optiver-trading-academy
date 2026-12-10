FINAL BUILD (run in the 10 Dec final): live29 with AAPL removed from stock_mm_stocks (AAPL stays in taker_stocks).

LIVE29 = live28 + stock_mm queue-holding mode (stock_mm_queue=true). Only stock_mm's requote decision changes;
edge per side vs the skewed fair (fair - 0.02 * position / 95):
1. edge < 1 tick: pull at once (a withdrawal is never rate-capped or deferred), re-quote at the target.
2. 1 tick <= edge <= floor + 2 ticks: keep (fair moves, joiners, skew, bandit floor changes: no request).
3. edge > floor + 2 ticks and someone is better: move to max(fair + floor, best other ask - tick) (bid mirrored).
4. Never requote because someone joined our price.
5. Partial fill: the rest stays; when the room comes back, a second order at the same price restores the size
   (max 2 orders a side); the second takes over when the first is gone. Size cuts are amends (also when the
   in-flight-fill check would have deleted). The taker and prepos pull both orders.
Size, skew 0.02, floor bandit, 8 req/s, prepos side rule, ASML caps 55/150, AAPL: as live28.
summary.txt stock_mm table adds requests_per_fill, pct_fills_age_gt1s, median_age_ms, danger_pulls, second_orders
(stock_mm.csv age_ms, stock_mm_queue.csv).
Switches (loop.sh): queue off: stock_mm_queue=false; caps off: fut_mm_pos_cap=0 fut_mm_sum_cap=0;
AAPL off: remove ,AAPL from taker_stocks and stock_mm_stocks.

live28 = live25 (exact) + fut_mm position caps on the ASML futures:
- per future (ASML_202703_F / 06 / 09): fut_mm does not quote more on a side than would take |position|
  above 55 (the quote shrinks to the room left; at 0 it is pulled);
- sum of the three futures: likewise above 150, counting our other resting orders on that side of the
  other two futures, so stock + dual (max ~180) can always hedge. ASML_DUAL quotes and hedging unchanged.
loop.sh: fut_mm_pos_cap=55 fut_mm_sum_cap=150 (set both to 0 to switch the caps off).
+ AAPL in taker_stocks and stock_mm's stocks (same parameters as the others). AAPL is an OB5X stock: same
index-group limits as TSLA / NVDA / SAP; its ETF weight in the hedged-exposure check is 0.129 x 0.0625 (weight
~119-129 / 1000, upper end; no exchange notices for AAPL yet). AAPL is not a preposition stock.
To drop AAPL: remove ",AAPL" from taker_stocks and stock_mm_stocks in loop.sh.
live25 exactness: the engine is the live27 code; loop.sh sets stock_mm back to live25 (8 req/s, skew 0.02,
live25 requote rule, no shared-cap reserve) and taker_defer=false (no live26 taker-priority deferral); with
the caps at 0 and without AAPL it reproduces live25's sim PnL and requests exactly. live25 runner flags (no GIL switch flag), TSLA in the
taker, reserve 2. summary.txt also has live26's requests/edge tables; asml_positions.csv every minute.

LIVE25 = live24 (live21a + order feed + bot625_preposition X 0.06) + stock_mm; stock_futures, option_mm, option_take OFF

Morning live tests (10 Dec): live24 41.8k/h vs live21a 23.4k/h, so preposition stays.
stock_mm has NOT been measured for PnL: the sim does not model the bots that cross the stock spreads. The sim
check covers crashes and limits only (see the commit). The live test is the measurement.

stock_mm (TSLA, SAP, UBER, MU, RDDT, PLTR, SNDK, NVDA):
- bid = min(best other bid + tick, ref - floor), ask = max(best other ask - tick, ref + floor), never through
  the other side; ref = stock fair - 0.02 * position / 95.
- Size = the full room on that side: position + every working order within 95, the hedged exposure /
  per_underlying (TSLA, NVDA), the MU-UBER and PLTR-SNDK pair limits, the taker's 90 cap, the SAP band.
- Floor per stock: bandit over {0.02, 0.03, 0.04, 0.05}, 10 s epochs, starting at 0.03.
- Kept until fair moves >= 1 tick, or someone is at or better than it; volume changes are amends.
- At most 8 requests/s. Request order: taker IOCs, then preposition, then stock_mm, then the other quotes.
- The 625 taker has priority on room: it pulls our quote on that side when the quote is in the way.
- No stock_mm quote on a side where preposition has a live order (preposition pulls it).
Logs: stock_mm.csv (per fill: edge vs fair, 1 s / 5 s markouts), epochs.csv (pct at best, floors),
asml_positions.csv (ASML complex positions every minute). summary.txt has a stock_mm section and the ASML
positions table.

1. Drop live29.tar.gz into /home/workspace and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live29.tar.gz && bash live29/start.sh 30

     bash live29/start.sh 10       # one 10-minute round (the final)

2. The run is detached: Ctrl+C or closing the tab only stops the view.
     bash live29/watch.sh   # watch again
     bash live29/stop.sh    # stop early (cancels orders, packages the logs)

3. Logs: /home/workspace/latest_logs.tar.gz; summary: /home/workspace/current_run/summary.txt.

Start flat (cd live29 && python flatten.py). To drop stock_mm, remove ",stock_mm" from the modules line in
live29/loop.sh (the rest is then live24 without stock_futures / options).
