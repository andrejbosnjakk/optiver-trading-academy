LIVE22: one-command launch

1. Drop live23.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live23.tar.gz && bash live23/start.sh 10

   That starts a 10-minute run at 22 requests/s (at most 6 per 250 ms). Other lengths:
     bash live23/start.sh 60       # one hour
   A third argument sets the GIL switch interval in ms (default 0.2; Python's own default is 5).

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live23/watch.sh   # watch the output again
     bash live23/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt. The summary now ends with the 625 IOC
   latency breakdown (ioc_latency.csv): exchange book -> our receive -> pass start -> detection -> send.

Changes from live22:
- Fast path (--fast-path): a new 625-lot order through the engine's limit (fair -+ X) gets its IOC from
  optibook's network thread at once, without waiting for the engine's pass. The engine publishes limits and
  room every pass and books the replies. ioc_latency.csv rows with trigger "fast"; the summary's "fast: order
  exch -> send" line is the number to watch (target p50 < 3 ms, p90 < 6 ms).
- Option-aware group risk (Aleksej): ASML / OB5X group delta counts working orders and hedge debt, admits up
  to 85, buffer to 90; option quoting stays off. comp4 replay: +3.2k per 10 min, ASML notices 94 -> 0,
  hedge cost 18.4k -> 6.7k per hour, worst slice 1.9k -> 5.3k.
- TSLA / NVDA limit (per_underlying) now counts OB5X futures (0.25 a lot) and OB5X options (0.25 x delta),
  fitted on live22's 19 TSLA notices; every module's pre-trade check uses it.
- A forced disconnect ("someone else logged in") reconnects and resumes instead of exiting.
- The mid-pass 625 recheck also runs between modules.
- In the code but off (comp4 replay on top of group risk, no clear gain): futures-bot pickoff (fut_bot_taker,
  +2.4k edge/h but -58 / -37 PnL per slice at 5 / 25 ms), request selector (select_tiers), delete_orders
  requotes (requote_delete_all).

Changes in live22 (from live21a):
- The 625 taker gets every request it can use (taker_strict): while a 625 detection waits for budget no quote
  is inserted, amended or moved; otherwise quotes leave free as many slots as the taker used in the last
  second (at least 2) plus one in the 250 ms burst window. comp4 replay: budget-blocked detections ~39 -> ~21/min.
- Futures and duals keep a resting quote until fair moves a full tick (was half a tick): fewer requote requests.
- 625 detection from the per-order feed (InfoClient subscribed to price + order events): a new 625-lot order
  X from the bots' fair -> IOC at its price for its remaining volume (capped by room), once per order id.
  The aggregated-book detector stays as the fallback.
- GIL switch interval 0.2 ms (Python's default 5 ms delayed feed delivery and order round trips).
- ioc_latency.csv: per 625 IOC, exchange book time, our receive, pass start, detection, send, reply, budget
  wait, trigger (order event or book) and the order-event -> book-detection gap for the same order.

Start flat with no other strategy running on the team account. A stall (3.5 s) restarts the engine
automatically with orders cancelled and the same end time. Shutdown cancels orders and hedges option
delta; it may leave inventory open (PnL is marked at mid).
