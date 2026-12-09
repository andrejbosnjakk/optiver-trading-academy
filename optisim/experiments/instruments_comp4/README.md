# Off-fair maker bots outside the stocks (comp4, 8 Dec 09:07-21:07 UTC)
deep.py: every maker size class per instrument vs fair (futures: non-625 ASML fair x e^(0.03 tau); duals: stock fair; ETF: 2.5+0.25X).
deep2.py: for bot orders >= 0.10/0.20 from fair: lots swept on arrival, taken later, left, lifetime, pool at 95 lots.
deep3.py: direction alternation of consecutive opportunities and the dual premium (edit the instrument list for futures).
Findings: each ASML future's 100/150-lot bots: ~1,270 orders/h >= 0.10 from fair, avg edge 0.29; ~85 lots swept on arrival,
~40-50 leftover taken by others within 9-35 ms; alternation 57%. Duals: ~670/h, rest 2-3 s, alternation 12-20%.
ETF 500/750 bots: ~410/h, edge 0.17. Index futures: nothing after removing the regime offset.
Run from this folder with comp4/ at the repo root. probe_latency.py (optisim/live) = the live feed/latency probes.

## The 625 sweep (sweep.py, sweep2.py) - the passive flow the top teams capture
When a 625 order (>= 0.05 off fair) arrives it fills ~520-625 lots on arrival (volume-limited). Per stock per hour ~410-800k of
those lots are other traders' resting orders (mostly 190/180/188/95 lots, placed ~0.65-1.0 s before) at ~0.07-0.09/lot; bot
quotes swept earn 0.01-0.03. Sweep reaches fair+-0.06/0.08/0.10 in ~73/55/40% of cases (MU; TSLA much less).
Strategy: after each 625 order, rest up to 190 lots on the side the next 625 order will hit (it alternates) at ~fair+-0.07.
