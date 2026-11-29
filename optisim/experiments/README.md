# Experiments behind the README tables

Run from the repo root with the repo on PYTHONPATH (e.g. `PYTHONPATH=. python optisim/experiments/cmp_comp.py ...`).

* `fv_engine_old.py` — the engine that ran live in logs2 (deploy_live / deploy_live3 / deploy_live4).
* `cmp.py` — old vs new engine variants (old/new/noexit/nocal/nosplit/safe/util/cap/utilcap) on the
  combined data; windows smoke/tune/test/hour. Usage: `cmp.py <windows> <latencies> <max_positions> <jobs> <versions>`, e.g. `cmp.py tune,test 5 30,100 2 safe,utilcap`.
* `cmp_comp.py` — old engine vs fut_mm + band configs (`mm_eXXX_bLLHH`, e.g. `mm_e015_b4070`) on comp/.
  Usage: `cmp_comp.py "<start>" "<end>" <latencies> <jobs> <configs> <tag>`; results in runs/comp_<tag>.csv.
* `verify_bots.py` — checks of the ASML bot pairs, fair value vs BBO mid, and the 50-lot taker on comp/.
