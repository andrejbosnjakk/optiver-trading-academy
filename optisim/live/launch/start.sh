#!/usr/bin/env bash
# Start a run, detached from the terminal (closing the tab does not stop it).
#   bash live23/start.sh [minutes=60] [rate=22] [gil_switch_ms=0.2]
# The final round:  bash live23/start.sh 10
HERE="$(cd "$(dirname "$0")" && pwd)"
MIN="${1:-60}"; RATE="${2:-22}"; SWITCH="${3:-0.2}"
PIDF=/home/workspace/.optibook_run.pid
if [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null; then
  echo "A run is already active (loop pid $(cat "$PIDF")). Stop it first: bash $HERE/stop.sh"; exit 1
fi
TS=$(date -u +%Y%m%d_%H%M%S)
RUN="/home/workspace/run_$TS"
mkdir -p "$RUN" && cp "$HERE"/*.py "$HERE"/loop.sh "$HERE"/*.json "$RUN"/ || exit 1
ln -sfn "$RUN" /home/workspace/current_run
if command -v setsid >/dev/null; then LAUNCH="setsid"; else LAUNCH=""; fi
nohup $LAUNCH bash "$RUN/loop.sh" "$RUN" "$MIN" "$RATE" "$TS" "$SWITCH" > "$RUN/run.out" 2>&1 < /dev/null &
echo $! > "$PIDF"
echo "Started: $MIN min at $RATE req/s (GIL switch $SWITCH ms) in $RUN"
echo "Ctrl+C only stops this view; trading continues. Watch again: bash $HERE/watch.sh   Stop: bash $HERE/stop.sh"
sleep 1
exec tail -n +1 -f "$RUN/run.out"
