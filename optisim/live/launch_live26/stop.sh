#!/usr/bin/env bash
# Stop the active run cleanly (cancels orders, same as Ctrl+C), then package the logs.
RUN=/home/workspace/current_run; PIDF=/home/workspace/.optibook_run.pid
[ -d "$RUN" ] || { echo "No run found."; exit 1; }
touch "$RUN/STOP"
if [ -f "$RUN/py.pid" ] && kill -0 "$(cat "$RUN/py.pid")" 2>/dev/null; then kill -TERM "$(cat "$RUN/py.pid")"; fi
echo "Stopping..."
for _ in $(seq 1 60); do
  [ -f "$PIDF" ] && kill -0 "$(cat "$PIDF")" 2>/dev/null || break
  sleep 1
done
tail -n 3 "$RUN/run.out"
