# Final option quoting

The optional quoter competes one tick inside displayed external quotes while keeping a Black–Scholes floor. The request scores are seeded from the 8 December comp4 recording from 10:50 to 13:45 Amsterdam time, then updated from attributed option fill edge and requests. At startup the 0.50 score hurdle qualifies the ASML March 50P, 75P, 100P and 100C. Each starts at a 0.10 floor. All OB5X contracts are below the hurdle. The ASML 100C clears it in training only, scoring 0.314 on the full recording.

- ASML uses the engine's non-625 fair with σ=3.0 and r=0.03. OB5X uses the same-expiry futures-maker fair and slow offset, discounted to index spot, with σ=1.5. The price-only feed uses observed 100/150-lot futures-maker levels when labelled maker pairs are unavailable.
- The initial 50-lot quotes use a 0.10/0.15/0.20 floor bandit and a half-tick fair-move threshold, with repricing when a competitor is strictly better. Unsafe quotes can be withdrawn immediately subject to the shared rate limit. A reducing quote is sized back toward flat. Gross positions and working orders share the 200-option-lot cap per underlying. Working orders and hedge debt enter the worst-case delta calculation, with an 85-unit admission cap and a five-unit buffer toward 90. The existing 40/70 group band handles option delta.
- [Calibration for all 12 contracts](final_calibration.csv) includes fitted vol, residuals, volume-weighted 1/2/5 s taker markouts, maker order intervals, virtual best-quote lifetime and request economics for all three floors. The virtual quote score uses one-second markout per insert/delete and no artificial queue priority when joining an existing touch. The score excludes the portfolio's actual hedge and cross-strategy opportunity costs.
- The recorded pricebook snapshots cover the first ten minutes only. Both measurement and replay reconstruct order books from the full order feed and reset at the 10:44 Amsterdam exchange restart. Replay seeds after the restart use only that session's events.

## Comp4 holdouts

Three ten-minute rounds starting 14:15, 18:15 and 21:45 Amsterdam time on 8 December. Simulated order latency is 5 or 25 ms and decisions run on a 25 ms grid. The base keeps the five-lot option taker and turns the option maker off. Risk-only keeps the same maker score profile and group controls as the quote arm and suppresses its passive opportunities for attribution. The ASML/OB5X immediate cut model uses simulated group delta and 2% execution penalties. Brief one-sided reference books keep the last valid option delta. Shared hedge cost includes the rest of the bot's hedges.

| Latency | Profile | Total P&L | Option edge/h | Maker edge/h | Shared hedge cost/h | Requests/s (options) | Maker fills | ASML notices | Peak ASML delta | Clean shutdowns |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 5 ms | Base | 24,488 | 698 | 0 | 17,459 | 18.09 (0.09) | 0 | 223 | 166.64 | 2/3 |
| 5 ms | Risk controls only | 29,684 | 699 | 0 | 5,737 | 17.15 (0.09) | 0 | 0 | 84.95 | 2/3 |
| 5 ms | Risk controls + quoting | 30,336 | 2,072 | 1,478 | 4,522 | 17.29 (0.62) | 369 | 0 | 84.54 | 2/3 |
| 25 ms | Base | 18,073 | 647 | 0 | 17,678 | 17.95 (0.08) | 0 | 264 | 164.12 | 2/3 |
| 25 ms | Risk controls only | 26,000 | 661 | 0 | 5,747 | 16.77 (0.08) | 0 | 0 | 84.91 | 2/3 |
| 25 ms | Risk controls + quoting | 25,666 | 1,395 | 800 | 4,911 | 17.04 (0.53) | 270 | 0 | 84.68 | 3/3 |

Quoting added +651 at 5 ms and -334 at 25 ms against risk controls alone. The comparison with the unmodified risk path also includes the value of avoiding forced ASML reductions. The cap restricted 11,407/78,947 quote sizing checks at 5 ms and 6,609/38,476 at 25 ms. These are repeated decisions. The quote arm's OB5X peaks were 70.92 and 69.98. The breakdown of rate, position, outstanding-volume and other linked-limit outcomes is in the [per-round replay CSV](final_replay.csv).

## Flags

Add these parameters to the existing runner command for an opt-in trial from the repo root.

```bash
--param option_quote=true --param option_scores=optisim/experiments/options_comp4/final_option_scores.json --param option_cap=200 --param option_min_score=0.50
```

Choose the passive contracts with the score file.

| Preset | Score file | ASML March contracts |
|---|---|---|
| Four contracts | [final_option_scores.json](final_option_scores.json) | 50P, 75P, 100P, 100C |
| Two puts | [two_put_option_scores.json](two_put_option_scores.json) | 50P, 75P |

For the two-put preset, set the same argument to the path below.

```bash
--param option_scores=optisim/experiments/options_comp4/two_put_option_scores.json
```

On the same three ten-minute holdouts, the two-put preset gained 629 P&L at 5 ms and 438 at 25 ms versus four contracts. It used 566 versus 979 maker requests at 5 ms and 484 versus 816 at 25 ms. Each preset won at least one round at both latencies.

Omit `option_floor` for the seeded bandit, or use `--param option_floor=0.10` to fix the floor. `--param option_quote=false` disables the maker while preserving any separately enabled option taker. Keep the existing 22/s shared limit and the 2/s option request allowance.

The engine wiring for request scoring and group exposure is in its own commit. The live guard and launch scripts are from the upstream integration branch. The book snapshots are too short to independently verify the late-window reconstruction against a second data source.
