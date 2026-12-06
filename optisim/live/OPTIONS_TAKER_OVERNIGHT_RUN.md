# Eight-hour 625 recovery and options test

The test adds the 625 taker plus Aleksej's option taking and market making to the four baseline modules. The taker trades MU, PLTR, RDDT, UBER, TSLA and NVDA with a 90-lot position cap and the existing index exposure caps. SNDK is omitted because it was cut in both controlled probe breaches. The taker listens for signals for the first 60 seconds. A hedged-limit notice starts a 200 ms settlement pause for the stock taker. Unaffected stocks can reopen at normal cadence as soon as the pause expires. A stock named by the notice stays reduction-only for the session. If the notice names no eligible taker stock, the resumed taker uses a 45-lot cap. Every new hedged-limit notice restarts the settlement pause. The options and baseline modules continue running.

Start after other strategies on the account have stopped. Start flat for a comparison with logs14. At shutdown the runner cancels orders and attempts to hedge remaining option delta. It may leave inventory open.

Upload `deploy_live16` to WORKSPACE or upload its `live.tar.gz` there directly. Run in the course Bash terminal.

```bash
cd /home/workspace
archive=deploy_live16/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live16 &&
  tar -xzf "$archive" -C optibook_live16 &&
  cd optibook_live16/live &&
  mkdir logs16 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker,option_mm,option_take \
      --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA --param taker_position_cap=90 \
      --param position_limit=95 --param max_actions_per_s=20 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs16 \
      --max-pos 100 --max-actions-per-s 20 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 10 --log-dir logs16 --duration-s 28800 \
      2>&1 | tee logs16/console.log
    status=$?
    tar -czf /home/workspace/logs16.tar.gz logs16 || exit 1
    exit "$status"
  )
```

Download `/home/workspace/logs16.tar.gz` when the run stops. A 5,000 drawdown in the 20-second average or ten disconnects can stop the run early. Compare the marked PnL change with the baseline and check `limits.csv`, `events.csv`, taker fills and markouts. For a recovery event, compare the settlement pause, reported-stock quarantine and resumed orders against taker fills and marked PnL.
