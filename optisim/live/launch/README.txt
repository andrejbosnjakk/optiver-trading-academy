LIVE22: one-command launch

1. Drop live22.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live22.tar.gz && bash live22/start.sh 10

   That starts a 10-minute run at 22 requests/s (at most 6 per 250 ms). Other lengths:
     bash live22/start.sh 5        # the 5-minute latency check
     bash live22/start.sh 60       # one hour
   A third argument sets the GIL switch interval in ms (default 0.5; Python's own default is 5):
     bash live22/start.sh 5 22 5   # the same run with Python's default, for a latency A/B

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live22/watch.sh   # watch the output again
     bash live22/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt. The summary now ends with the 625 IOC
   latency breakdown (ioc_latency.csv): exchange book -> our receive -> pass start -> detection -> send.

Changes from live21a:
__CHANGES__

Start flat with no other strategy running on the team account. A stall (3.5 s) restarts the engine
automatically with orders cancelled and the same end time. Shutdown cancels orders and hedges option
delta; it may leave inventory open (PnL is marked at mid).
