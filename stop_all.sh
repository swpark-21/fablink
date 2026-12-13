#!/bin/bash
# FabLink: stop everything that start_all.sh started.
# Usage: ./stop_all.sh

FABLINK_DIR="$HOME/fablink"
PID_FILE="$FABLINK_DIR/.fablink.pids"

if [ ! -f "$PID_FILE" ]; then
    echo "No pid file ($PID_FILE) — nothing to stop."
    exit 0
fi

# Reverse order: dashboard, host, then equipment.
awk '{a[NR]=$0} END{for(i=NR;i>=1;i--)print a[i]}' "$PID_FILE" | while read -r pid label; do
    if kill -0 "$pid" 2>/dev/null; then
        echo "stopping $label (pid $pid)"
        kill "$pid" 2>/dev/null
    fi
done

sleep 2

# Anything still alive gets force-killed.
while read -r pid label; do
    if kill -0 "$pid" 2>/dev/null; then
        echo "force-killing $label (pid $pid)"
        kill -9 "$pid" 2>/dev/null
    fi
done < "$PID_FILE"

rm -f "$PID_FILE"
echo "All stopped."
