#!/usr/bin/env bash
# Internal: started by start.sh. Runs the engine until the end time, restarting after a stall (exit 75).
RUN="$1"; MIN="$2"; RATE="$3"; TS="$4"
cd "$RUN" || exit 1
mkdir -p logs
END=$(( $(date +%s) + MIN * 60 ))
restart=""
while :; do
  python -u live_runner.py fv_engine:FVEngine \
    --param modules=dual_arb,fut_mm,idx_mm,bot625_taker,stock_mm \
    --param taker_stocks=MU,PLTR,RDDT,UBER,TSLA,NVDA,SAP,SNDK,AAPL --param taker_position_cap=90 \
    --param mu_uber_shared_cap=true --param allow_live_sap_taker=true --param pltr_sndk_shared_cap=true \
    --param taker_arm_after_s=0 --param taker_request_reserve=2 --param taker_rank_value=true \
    --param option_budget_per_s=2 --param fast_taker=true \
    --param taker_price_at_level=true \
    --param taker_order_feed=true --param prepos=true --param prepos_x=0.06 --param prepos_taker_min_x=0 \
    --param stock_mm_req_per_s=8 --param stock_mm_skew=0.02 --param stock_mm_strict=false --param stock_mm_taker_room=0 --param taker_defer=false \
    --param fut_mm_pos_cap=55 --param fut_mm_sum_cap=150 --param stock_mm_stocks=TSLA,SAP,UBER,MU,RDDT,PLTR,SNDK,NVDA,AAPL --param stock_mm_queue=true \
    --param position_limit=95 --param max_actions_per_s="$RATE" \
    --param band=40,70 --param idx_band=40,70 --param bandit=true \
    --param epoch_s=10 --param bandit_hl=6 --param log_dir=logs \
    --max-pos 100 --max-actions-per-s "$RATE" --max-loss 5000 \
    --loss-avg-s 20 --max-disconnects 10 --log-dir logs --duration-s $(( MIN * 60 )) \
    --end-at "$END" --order-feed $restart &
  echo $! > py.pid
  wait $!
  status=$?
  if [ -f STOP ] || [ "$status" -ne 75 ] || [ "$(date +%s)" -ge "$END" ]; then break; fi
  echo "restarting after exit 75 (stall or strategy error)" | tee -a logs/console.log
  restart=--cancel-on-start
done
python summarise_logs.py logs > summary.txt 2>&1
tar -czf "/home/workspace/logs_$TS.tar.gz" logs summary.txt
cp "/home/workspace/logs_$TS.tar.gz" /home/workspace/latest_logs.tar.gz
rm -f /home/workspace/.optibook_run.pid
echo "DONE (exit $status). Logs: /home/workspace/logs_$TS.tar.gz (also latest_logs.tar.gz). Summary: $RUN/summary.txt"
