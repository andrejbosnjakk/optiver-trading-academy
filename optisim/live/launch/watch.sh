#!/usr/bin/env bash
# Show the live output of the active run (Ctrl+C leaves the view, trading continues).
exec tail -n 40 -f /home/workspace/current_run/run.out
