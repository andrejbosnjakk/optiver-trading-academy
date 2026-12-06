# Ten-minute live 625-taker test

The test adds the 625 taker to the four baseline modules. The taker trades MU, PLTR, RDDT, UBER, TSLA and NVDA with a 90-lot position cap and the existing index exposure caps. SNDK is omitted because it was cut in both controlled probe breaches. The taker listens for signals for the first 60 seconds. If the exchange reports a hedged-limit breach, subsequent taker orders can reduce existing stock positions to flat. The baseline modules continue running.

Finish the baseline run before starting this one. Stop other strategies on the team account and match the baseline run's starting inventory as closely as possible. The runner cancels resting orders at shutdown and leaves positions open.

Upload `deploy_live11` to WORKSPACE or upload its `live.tar.gz` there directly. Run in the course Bash terminal.

```bash
cd /home/workspace
archive=deploy_live11/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live11 &&
  tar -xzf "$archive" -C optibook_live11 &&
  cd optibook_live11/live &&
  mkdir logs11 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker \
      --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA --param taker_position_cap=90 \
      --param position_limit=95 --param max_actions_per_s=20 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs11 \
      --max-pos 100 --max-actions-per-s 20 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 2 --log-dir logs11 --duration-s 600 \
      2>&1 | tee logs11/console.log
    status=$?
    tar -czf /home/workspace/logs11.tar.gz logs11 || exit 1
    exit "$status"
  )
```

Download `/home/workspace/logs11.tar.gz`. Compare the marked PnL change with the baseline and check `limits.csv`, `events.csv`, taker fills and markouts. The simulator still uses its older delta penalty, so the first live run is the test of whether removing SNDK avoids the live cuts.
