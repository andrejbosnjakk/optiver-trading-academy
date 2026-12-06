# Ten-minute Optibook baseline run

The test uses `dual_arb`, `stock_futures`, `fut_mm` and `idx_mm` with the existing short-round bandit settings. The engine includes the verified stock and TSLA/NVDA ETF exposure caps. The 625 taker remains disabled in live mode, and the quote scorer is an offline experiment under `optisim/experiments/`.

Upload `deploy_live10` to the course workspace, or upload its `live.tar.gz` directly to WORKSPACE. Start from an idle team account and coordinate existing orders and inventory with the team. The runner deletes resting orders at shutdown and leaves positions open.

Run this in the course Bash terminal. Use a fresh extraction directory for each run.

```bash
cd /home/workspace
archive=deploy_live10/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live10 &&
  tar -xzf "$archive" -C optibook_live10 &&
  cd optibook_live10/live &&
  mkdir logs10 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm \
      --param position_limit=95 --param max_actions_per_s=20 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs10 \
      --max-pos 100 --max-actions-per-s 20 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 2 --log-dir logs10 --duration-s 600 \
      2>&1 | tee logs10/console.log
    status=$?
    tar -czf /home/workspace/logs10.tar.gz logs10
    exit "$status"
  )
```

Download `/home/workspace/logs10.tar.gz`. Verify that `events.csv` ends with a duration stop and clean shutdown. Use the PnL change from the first to last snapshot and check risk notifications, disconnects, order refusals, and latency percentiles.
