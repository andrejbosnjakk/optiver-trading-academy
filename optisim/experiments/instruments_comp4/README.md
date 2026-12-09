# Off-fair maker bots outside the stocks (comp4, 8 Dec 09:07-21:07 UTC)
deep.py: every maker size class per instrument vs fair (futures: non-625 ASML fair x e^(0.03 tau); duals: stock fair; ETF: 2.5+0.25X).
deep2.py: for bot orders >= 0.10/0.20 from fair: lots swept on arrival, taken later, left, lifetime, pool at 95 lots.
deep3.py: direction alternation of consecutive opportunities and the dual premium (edit the instrument list for futures).
Findings: each ASML future's 100/150-lot bots: ~1,270 orders/h >= 0.10 from fair, avg edge 0.29; ~85 lots swept on arrival,
~40-50 leftover taken by others within 9-35 ms; alternation 57%. Duals: ~670/h, rest 2-3 s, alternation 12-20%.
ETF 500/750 bots: ~410/h, edge 0.17. Index futures: nothing after removing the regime offset.
Run from this folder with comp4/ at the repo root. probe_latency.py (optisim/live) = the live feed/latency probes.
