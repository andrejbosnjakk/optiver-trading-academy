# Two-hour live guarded 625 and options test

The test adds the 625 taker plus Aleksej?s option taking and market making to the four baseline modules. The taker trades MU, PLTR, RDDT, UBER, TSLA and NVDA with a 90-lot position cap and the existing index exposure caps. SNDK is omitted because it was cut in both controlled probe breaches. The taker listens for signals for the first 60 seconds. If the exchange reports a hedged-limit breach, subsequent taker orders can reduce existing stock positions to flat. The baseline modules continue running.

Finish the baseline run before starting this one. Stop other strategies on the team account and match the baseline run's starting inventory as closely as possible. At shutdown the runner cancels orders and attempts to hedge remaining option delta. It may leave inventory open.

Upload `deploy_live14` to WORKSPACE or upload its `live.tar.gz` there directly. Run in the course Bash terminal.

```bash
cd /home/workspace
archive=deploy_live14/live.tar.gz
if [ ! -f "$archive" ]; then archive=live.tar.gz; fi
mkdir optibook_live14 &&
  tar -xzf "$archive" -C optibook_live14 &&
  cd optibook_live14/live &&
  mkdir logs14 &&
  (
    set -o pipefail
    python -u live_runner.py fv_engine:FVEngine \
      --param modules=dual_arb,stock_futures,fut_mm,idx_mm,bot625_taker,option_mm,option_take \
      --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA --param taker_position_cap=90 \
      --param position_limit=95 --param max_actions_per_s=20 \
      --param band=40,70 --param idx_band=40,70 --param bandit=true \
      --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs14 \
      --max-pos 100 --max-actions-per-s 20 --max-loss 5000 \
      --loss-avg-s 20 --max-disconnects 2 --log-dir logs14 --duration-s 7200 \
      2>&1 | tee logs14/console.log
    status=$?
    tar -czf /home/workspace/logs14.tar.gz logs14 || exit 1
    exit "$status"
  )
```

Download `/home/workspace/logs14.tar.gz` when the run stops. A 5,000 drawdown in the 20-second average or two disconnects can stop the run early. Compare the marked PnL change with the baseline and check `limits.csv`, `events.csv`, taker fills and markouts. Check the options activity and hedges separately from the taker. The passive stock exit experiment is evaluated separately.
