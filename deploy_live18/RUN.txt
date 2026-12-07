# One-hour guarded 625 recovery and options test

The test uses the four baseline modules, the six-stock 625 taker, and the options market maker and taker. The 625 taker observes signals for five seconds before arming. Its scheduler ranks competing IOCs by executable edge and keeps two rolling-second request slots free of routine quotes. The engine and Guard each cap requests at 22 per second. The taker trades MU, PLTR, RDDT, UBER, TSLA and NVDA with a 90-lot position cap.

Every hedged-limit notice starts a 200 ms settlement pause for the stock taker. After settlement, a reported eligible stock has a 45-lot cap for five seconds. A repeat for that stock within 30 seconds extends its cap to 30 seconds after the latest settlement. At expiry its normal cap returns. While held inventory exceeds the applicable cap, taker orders can only reduce it without flipping. Notices that name only recognized non-taker instruments such as ASML trigger settlement alone. Empty or entirely unknown reports apply the same temporary cap and repeat rule to all taker stocks.

The baseline and options modules continue running with their existing risk checks. The modeled pre-trade ASML exposure check remains separate research. Use `events.csv` to see the settlement pauses, applied caps and releases.

Start flat with other strategies stopped on the team account. At shutdown the runner cancels orders and attempts to hedge remaining option delta. It may leave inventory open.

Upload `deploy_live18` to WORKSPACE, or upload its `live.tar.gz` directly to WORKSPACE. Run in the course Bash terminal. Use a fresh extraction directory for each run.

```bash
cd /home/workspace
archive=deploy_live18/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live18 &&
  tar -xzf "$archive" -C optibook_live18 &&
  cd optibook_live18/live &&
  mkdir logs18 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker,option_mm,option_take \
      --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA --param taker_position_cap=90 \
      --param taker_arm_after_s=5 --param taker_request_reserve=2 --param taker_rank_value=true \
      --param position_limit=95 --param max_actions_per_s=22 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs18 \
      --max-pos 100 --max-actions-per-s 22 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 10 --log-dir logs18 --duration-s 3600 \
      2>&1 | tee logs18/console.log
    status=$?
    tar -czf /home/workspace/logs18.tar.gz logs18 || exit 1
    exit "$status"
  )
```

Download `/home/workspace/logs18.tar.gz`. Check the duration and cleanup events, marked PnL change, request peaks, 625 IOC fills and markouts, option fills, and risk notices.
