LIVE21A: one-command launch (overnight)

1. Drop live21a.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live21a.tar.gz && bash live21a/start.sh 480

   That starts a 480-minute run at 22 requests/s (at most 6 per 250 ms). Other lengths:
     bash live21a/start.sh 10       # one 10-minute round
     bash live21a/start.sh 60       # one hour

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live21a/watch.sh   # watch the output again
     bash live21a/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt.

Changes from live20:
- 22 requests/s by default, with at most 6 per 250 ms.
- 625 taker IOCs are priced at the detected off-fair level, so they fill only there or better. X arms are
  unchanged: {0.03, 0.05, 0.08} (raising the minimum to 0.08 cost ~19% in replay).
- taker_ioc_resolution now reports send -> release (reply + 5 ms) separately from the lag to the next room
  check, and counts snapshot timeouts.

Start flat with no other strategy running on the team account. A stall (3.5 s) restarts the engine
automatically with orders cancelled and the same end time. Shutdown cancels orders and hedges option
delta; it may leave inventory open (PnL is marked at mid).
