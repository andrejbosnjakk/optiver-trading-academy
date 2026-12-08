# Option bots on comp4 (8 Dec 09:07-21:07 UTC)

- bots_opt.py: maker bots per option (sizes 20/50/100; single-sided orders, the 100-lot bot alternates bid/ask ~1,200/h in every option).
- bs_opt.py: every maker order vs Black-Scholes (ASML sigma 3.0 on the non-625 ASML fair; OB5X sigma 1.5 on the basket index).
  ASML bots are symmetric around BS (half-width 0.15-0.30), never off fair. OB5X calls sit ~0.5 above / puts ~0.1 below:
  the bots use the futures-implied index (basket index ~0.65 too low).
- opt_takers.py: option taker IOCs. ASML options ~6,300 IOCs/h, ~303k lots/h; 70/53/36% reach fair +-0.10/0.20/0.30;
  pool if always best ~29-34k/h. OB5X options ~24k lots/h.
Conclusion: options = market making into the taker flow (like fut_mm), not a pickoff.
Run from this folder with comp4/ at the repo root.
