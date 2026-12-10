LIVE24 = live21a + order feed + bot625_preposition (X = 0.06, 625 taker levels unchanged)

Replay summary (comp4, 8 Dec, cold-start 10-min slices, 5 ms; INTERIM: 4 of 12 slices, the rest still running):
                               live21a + order feed     live24 (X 0.06)   live24 alt (X 0.07)
  PnL per slice, mean              7,962               10,805 (+2,843)    10,610 (+2,648)
  PnL per slice, worst             4,587                7,176              7,031
  wins vs live21a + order feed       -                    4/4                4/4
  preposition fills/h                -                   4,658 orders,      3,935 orders,
                                                       417k lots/h        329k lots/h
  preposition edge/lot (2 s markout) -                  ~0.063 (+0.006)    ~0.073 (+0.005)
  requests/s                        18.9                  19.6               19.6
  notices (hedged cuts, TSLA/NVDA)   1.2                   3.0                1.2
  futures-quoting (fut_mm) edge     6,275                 6,054              5,892
  625 taker edge/h                 26,217                12,802             13,684
The taker floor at 0.10 (the first spec) cost ~1k per slice vs leaving the taker's levels alone: not used.

What it does: the 625 bot sends a bid then an ask ~60 ms apart every ~1.3 s; one of the two is >= 0.05
through the non-625 fair in ~90% of cycles and that side alternates cycle to cycle (~92%, comp4 and comp3).
After a through-fair 625 order on side S we rest one order on S at fair -/+ 0.06 (S = bid: the next sweep is
a 625 ask selling into bids), in MU, PLTR, RDDT, SNDK, UBER, NVDA, sized to the room to the far limit by the
same checks as the taker (position + every working order within 95, the taker's 90 cap / MU-UBER and
PLTR-SNDK pair limits, the NVDA index limit, the hedged exposure). Kept until the prediction flips (the
rest is deleted, the other side placed) or fair moves > 0.03 against it. Sends rank after the taker's IOCs,
before quote updates. Log: logs/prepos.csv; summary.txt has a bot625_preposition section.

1. Drop live24.tar.gz into /home/workspace (the WORKSPACE folder) and run, in the course Bash terminal:

   cd /home/workspace && tar -xzf live24.tar.gz && bash live24/start.sh 30

   Other lengths:
     bash live24/start.sh 10       # one 10-minute round (the final)
     bash live24/start.sh 60       # one hour

2. The run is detached from the terminal: Ctrl+C or closing the tab only stops the view.
     bash live24/watch.sh   # watch the output again
     bash live24/stop.sh    # stop early (cancels orders, packages the logs)

3. When it ends, the logs are in /home/workspace/latest_logs.tar.gz (and logs_<time>.tar.gz),
   with a summary in /home/workspace/current_run/summary.txt.

Start flat with no other strategy running on the team account (cd live24 && python flatten.py). A stall
(3.5 s) restarts the engine automatically with orders cancelled and the same end time. Shutdown cancels
orders and hedges option delta; it may leave inventory open (PnL is marked at mid).
To switch preposition off: remove "--param prepos=true" from live24/loop.sh (the rest is live21a + order feed).
