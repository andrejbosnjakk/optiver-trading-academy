# One-hour guarded 625 and options test

The test uses the four baseline modules, the six-stock 625 taker, and the options market maker and taker. The 625 taker observes signals for five seconds before arming. Its scheduler ranks competing IOCs by executable edge and keeps two rolling-second request slots free of routine quotes. The engine and Guard each cap requests at 22 per second. The taker trades MU, PLTR, RDDT, UBER, TSLA and NVDA with a 90-lot position cap.

A hedged-limit notice starts a 200 ms settlement pause for the stock taker. Afterward, stocks named in the notice stay reduction-only and the others resume. A notice without an eligible stock caps resumed stocks at 45 lots. The baseline and options modules continue running.

Start flat with other strategies stopped on the team account. At shutdown the runner cancels orders and attempts to hedge remaining option delta. It may leave inventory open.

Upload `deploy_live17` to WORKSPACE, or upload its `live.tar.gz` directly to WORKSPACE. Run in the course Bash terminal. Use a fresh extraction directory for each run.

```bash
cd /home/workspace
archive=deploy_live17/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live17 &&
  tar -xzf "$archive" -C optibook_live17 &&
  cd optibook_live17/live &&
  mkdir logs17 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker,option_mm,option_take \
      --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA --param taker_position_cap=90 \
      --param taker_arm_after_s=5 --param taker_request_reserve=2 --param taker_rank_value=true \
      --param position_limit=95 --param max_actions_per_s=22 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs17 \
      --max-pos 100 --max-actions-per-s 22 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 10 --log-dir logs17 --duration-s 3600 \
      2>&1 | tee logs17/console.log
    status=$?
    tar -czf /home/workspace/logs17.tar.gz logs17 || exit 1
    exit "$status"
  )
```

Download `/home/workspace/logs17.tar.gz`. Check the duration and cleanup events, marked PnL change, request peaks, 625 IOC fills and markouts, option fills, and risk notices.
