#!/bin/bash
# FabLink: start the 4 equipment simulators, the host, and the dashboard.
# Usage: ./start_all.sh     Stop everything with ./stop_all.sh

FABLINK_DIR="$HOME/fablink"
DASHBOARD_DIR="$HOME/fab-dashboard"
PID_FILE="$FABLINK_DIR/.fablink.pids"
cd "$FABLINK_DIR" || exit 1
mkdir -p logs data

# Tool names and ports come from config.py so a port change there
# (e.g. ETCH-01 moved off 5000) needs no script edit.
TOOLS=$("$FABLINK_DIR/.venv/bin/python3" -c "import config; print(' '.join(config.TOOLS))") || exit 1
PORTS=$("$FABLINK_DIR/.venv/bin/python3" -c "import config; print(' '.join(str(t['port']) for t in config.TOOLS.values()))") || exit 1

# --- Guard 1: a previous start_all.sh run is still alive ---
if [ -f "$PID_FILE" ]; then
    alive=0
    while read -r pid label; do
        kill -0 "$pid" 2>/dev/null && alive=1
    done < "$PID_FILE"
    if [ "$alive" = "1" ]; then
        echo "FabLink is already running. Run ./stop_all.sh first."
        exit 1
    fi
    rm -f "$PID_FILE"  # stale pid file from a crashed run
fi

# --- Guard 2: something already listens on the equipment ports ---
# lsof only inspects; never probe with a real TCP connect (nc -z): the
# equipment server handles one connection at a time, and a probe
# connect/disconnect can leave its accept loop wedged.
for port in $PORTS; do
    if lsof -i :"$port" -sTCP:LISTEN >/dev/null 2>&1; then
        echo "Port $port is already in use — is an equipment already running?"
        echo "Check with: lsof -i :$port"
        exit 1
    fi
done

# --- 1) Equipment first: the host needs them listening ---
for tool in $TOOLS; do
    nohup "$FABLINK_DIR/.venv/bin/python3" equipment_sim.py --tool "$tool" \
        > "logs/console-$tool.log" 2>&1 < /dev/null &
    echo "$! equipment-$tool" >> "$PID_FILE"
    echo "started equipment $tool (pid $!)"
done

# --- 2) Wait until every equipment port is actually listening ---
# lsof verifies the bind itself (the sim prints "listening" even if its
# bind failed in a thread) without opening a TCP connection.
for port in $PORTS; do
    tries=0
    until lsof -i :"$port" -sTCP:LISTEN >/dev/null 2>&1; do
        tries=$((tries + 1))
        if [ "$tries" -ge 30 ]; then
            echo "ERROR: port $port not listening within 30s — check logs/console-ETCH-*.log"
            exit 1
        fi
        sleep 1
    done
    echo "port $port listening"
done

# --- 3) Host with the button window ---
nohup "$FABLINK_DIR/.venv/bin/python3" host.py --gui \
    > logs/console-host.log 2>&1 < /dev/null &
echo "$! host" >> "$PID_FILE"
echo "started host (pid $!)"

# --- 4) Dashboard ---
cd "$DASHBOARD_DIR" || exit 1
nohup "$DASHBOARD_DIR/venv/bin/streamlit" run app.py --server.headless true \
    > "$FABLINK_DIR/logs/console-dashboard.log" 2>&1 < /dev/null &
echo "$! dashboard" >> "$PID_FILE"
echo "started dashboard (pid $!) — open http://localhost:8501"
echo "Done. Stop everything with: $FABLINK_DIR/stop_all.sh"
