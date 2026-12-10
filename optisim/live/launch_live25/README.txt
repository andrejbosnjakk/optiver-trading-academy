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

1. Drop live25.tar.gz into /home/workspace and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live25.tar.gz && bash live25/start.sh 30

     bash live25/start.sh 10       # one 10-minute round (the final)

2. The run is detached: Ctrl+C or closing the tab only stops the view.
     bash live25/watch.sh   # watch again
     bash live25/stop.sh    # stop early (cancels orders, packages the logs)

3. Logs: /home/workspace/latest_logs.tar.gz; summary: /home/workspace/current_run/summary.txt.

Start flat (cd live25 && python flatten.py). To drop stock_mm, remove ",stock_mm" from the modules line in
live25/loop.sh (the rest is then live24 without stock_futures / options).
