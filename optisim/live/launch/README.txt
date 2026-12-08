LIVE20: one-command launch

1. Drop live20.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live20.tar.gz && bash live20/start.sh

   That starts a 60-minute run at 24 requests/s. Other lengths/rates:
     bash live20/start.sh 10        # the final: one 10-minute round
     bash live20/start.sh 480       # overnight
     bash live20/start.sh 60 22     # fall back to 22 req/s if rate-limit disconnects appear

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live20/watch.sh   # watch the output again
     bash live20/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt.

Start flat with no other strategy running on the team account. A stall (3.5 s) restarts the engine
automatically with orders cancelled and the same end time. Shutdown cancels orders and hedges option
delta; it may leave inventory open (PnL is marked at mid).
