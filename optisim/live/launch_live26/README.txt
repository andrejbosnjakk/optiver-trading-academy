LIVE26 = live25 (live24 + stock_mm; stock_futures and options off) with:
1. --switch-interval-ms 0.2: the console prints "GIL switch interval 0.2 ms" at start.
2. stock_mm request discipline. A quote's price changes only if:
   - the target is >= 1 tick away AND (fair moved >= floor/2 since the quote OR we are >= 1 tick worse than
     the best other price); or
   - after a fill; or
   - when forced (crossing, inside the floor, room/limit).
   Volume-only changes are amends: grow only after a fill, shrink when the room requires it. Never a delete +
   insert at the same price. Cap 5 requests/s.
3. Taker request priority: taker_request_reserve 4 (was 2). While a 625 detection is waiting for budget,
   stock_mm and preposition leave the last 3 requests of the rolling second to the taker.
4. stock_mm inventory skew -0.04 * position / 95 (was -0.02). MU/UBER, PLTR/SNDK and the index stocks
   (NVDA, TSLA): quotes leave 30 lots of the shared caps to the taker.
5. TSLA removed from the 625 taker's stocks; stock_mm still quotes TSLA.
6. summary.txt adds:
   - requests and edge per module (taker, prepos, stock_mm, fut_mm, idx_mm, dual, hedges) with edge per
     request;
   - stock_mm requests and edge per request per stock;
   - taker budget-blocks per minute.
   Logged to requests.csv every 10 s.
Sim check (comp4, 5 ms): crashes and limits only; stock_mm PnL is not modelled by the sim.

1. cd /home/workspace && tar -xzf live26.tar.gz && bash live26/start.sh 30
     bash live26/start.sh 10       # one 10-minute round (the final)
2. bash live26/watch.sh / bash live26/stop.sh
3. Logs: /home/workspace/latest_logs.tar.gz; summary: /home/workspace/current_run/summary.txt.
Start flat (cd live26 && python flatten.py). To drop stock_mm: remove ",stock_mm" from the modules line in
live26/loop.sh.
