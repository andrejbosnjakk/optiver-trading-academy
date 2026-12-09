LIVE22: one-command launch

1. Drop live22.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live22.tar.gz && bash live22/start.sh 10

   That starts a 10-minute run at 22 requests/s (at most 6 per 250 ms). Other lengths:
     bash live22/start.sh 60       # one hour
   A third argument sets the GIL switch interval in ms (default 0.2; Python's own default is 5).

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live22/watch.sh   # watch the output again
     bash live22/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt. The summary now ends with the 625 IOC
   latency breakdown (ioc_latency.csv): exchange book -> our receive -> pass start -> detection -> send.

Changes from live21a:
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
