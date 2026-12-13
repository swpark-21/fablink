#!/usr/bin/env python3
"""FabLink control panel: start/stop the equipment simulators, the host,
and the dashboard from one window.

This controls the *processes* (for testing: kill one equipment, restart
it, watch the host reconnect). It is not the SECS/GEM remote commands —
those live in the host window (START/STOP buttons) and host terminal.

Shares the PID file with start_all.sh/stop_all.sh, so the scripts and
this panel always agree on what is running.

Run from the fablink folder:  .venv/bin/python control_panel.py
"""

import os
import signal
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path

import config as cfg

FABLINK_DIR = Path(__file__).resolve().parent
DASHBOARD_DIR = Path.home() / "fab-dashboard"
PID_FILE = FABLINK_DIR / ".fablink.pids"
VENV_PY = FABLINK_DIR / ".venv" / "bin" / "python3"
STREAMLIT = DASHBOARD_DIR / "venv" / "bin" / "streamlit"

TOOLS = list(cfg.TOOLS)  # ETCH-01 .. ETCH-04
PORTS = {tool: cfg.TOOLS[tool]["port"] for tool in TOOLS}


# ---------------------------------------------------------------------------
# Process management (shared state: the PID file)
# ---------------------------------------------------------------------------

def read_pids():
    """Return {label: pid} from the PID file ({} if none)."""
    pids = {}
    try:
        for line in PID_FILE.read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                pids[parts[1]] = int(parts[0])
    except FileNotFoundError:
        pass
    return pids


def write_pids(pids):
    if pids:
        PID_FILE.write_text("".join(f"{pid} {label}\n" for label, pid in pids.items()))
    else:
        PID_FILE.unlink(missing_ok=True)


def is_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def port_listening(port):
    """True if something listens on the port. lsof only inspects the
    socket table — never probe with a real TCP connect: the equipment
    server handles one connection at a time and a probe can wedge it."""
    try:
        r = subprocess.run(["lsof", "-i", f":{port}", "-sTCP:LISTEN"],
                           capture_output=True, timeout=5)
        return r.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def spawn(label, argv, cwd, log_name):
    """Start a detached process, record it in the PID file, return pid.

    Raises OSError with a readable message if the executable or working
    directory is missing, so callers can show it instead of crashing.
    """
    if not Path(argv[0]).exists():
        raise OSError(f"not found: {argv[0]}")
    if not Path(cwd).is_dir():
        raise OSError(f"folder not found: {cwd}")
    (FABLINK_DIR / "logs").mkdir(exist_ok=True)
    logf = open(FABLINK_DIR / "logs" / log_name, "ab")
    proc = subprocess.Popen(argv, cwd=cwd, stdout=logf, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    pids = read_pids()
    pids[label] = proc.pid
    write_pids(pids)
    return proc.pid


def stop_label(label, grace=4.0):
    """SIGTERM the recorded process; SIGKILL if it is still alive."""
    pids = read_pids()
    pid = pids.pop(label, None)
    write_pids(pids)
    if not pid or not is_alive(pid):
        return False
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + grace
    while time.time() < deadline and is_alive(pid):
        time.sleep(0.2)
    if is_alive(pid):
        os.kill(pid, signal.SIGKILL)
    return True


def equipment_label(tool):
    return f"equipment-{tool}"


def start_equipment(tool):
    """Start one equipment simulator. Returns (ok, message)."""
    label = equipment_label(tool)
    pids = read_pids()
    if is_alive(pids.get(label)):
        return False, f"{tool} equipment already running"
    if port_listening(PORTS[tool]):
        return False, (f"port {PORTS[tool]} already in use — "
                       f"check: lsof -i :{PORTS[tool]}")
    try:
        pid = spawn(label, [str(VENV_PY), "equipment_sim.py", "--tool", tool],
                    FABLINK_DIR, f"console-{tool}.log")
    except OSError as exc:
        return False, f"{tool} equipment failed to start: {exc}"
    return True, f"{tool} equipment started (pid {pid})"


def stop_equipment(tool):
    if stop_label(equipment_label(tool)):
        return True, f"{tool} equipment stopped"
    return False, f"{tool} equipment was not running"


def start_host():
    pids = read_pids()
    if is_alive(pids.get("host")):
        return False, "host already running"
    try:
        pid = spawn("host", [str(VENV_PY), "host.py", "--gui"],
                    FABLINK_DIR, "console-host.log")
    except OSError as exc:
        return False, f"host failed to start: {exc}"
    return True, f"host started (pid {pid})"


def stop_host():
    if stop_label("host"):
        return True, "host stopped"
    return False, "host was not running"


def start_dashboard():
    pids = read_pids()
    if is_alive(pids.get("dashboard")):
        return False, "dashboard already running"
    try:
        pid = spawn("dashboard",
                    [str(STREAMLIT), "run", "app.py", "--server.headless", "true"],
                    DASHBOARD_DIR, "console-dashboard.log")
    except OSError as exc:
        return False, f"dashboard failed to start: {exc}"
    return True, f"dashboard started (pid {pid}) — http://localhost:8501"


def stop_dashboard():
    if stop_label("dashboard"):
        return True, "dashboard stopped"
    return False, "dashboard was not running"


def start_all(log):
    """Equipment first, wait for ports, then host and dashboard."""
    for tool in TOOLS:
        ok, msg = start_equipment(tool)
        log(msg)
    for tool in TOOLS:
        for _ in range(30):
            if port_listening(PORTS[tool]):
                break
            time.sleep(1)
        else:
            log(f"ERROR: {tool} port {PORTS[tool]} not listening in 30s "
                f"— check logs/console-{tool}.log")
            return
        log(f"{tool} port {PORTS[tool]} listening")
    log(start_host()[1])
    log(start_dashboard()[1])
    log("All started. Dashboard: http://localhost:8501")


def stop_all(log):
    """Reverse order: dashboard, host, then equipment."""
    log(stop_dashboard()[1])
    log(stop_host()[1])
    for tool in reversed(TOOLS):
        log(stop_equipment(tool)[1])
    log("All stopped.")


def status_snapshot():
    """{label: pid-or-None} for every controllable process."""
    pids = read_pids()
    snap = {}
    for label in [equipment_label(t) for t in TOOLS] + ["host", "dashboard"]:
        pid = pids.get(label)
        snap[label] = pid if is_alive(pid) else None
    return snap


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

class ControlPanel:
    def __init__(self, root):
        self.root = root
        root.title("FabLink Control Panel")
        root.resizable(False, False)

        # All start/stop
        top = tk.Frame(root, padx=12, pady=10)
        top.pack(fill="x")
        tk.Button(top, text="Start All", width=14,
                  command=lambda: self.run_bg(start_all)).pack(side="left", padx=4)
        tk.Button(top, text="Stop All", width=14,
                  command=lambda: self.run_bg(stop_all)).pack(side="left", padx=4)

        # Per-process rows
        self.rows = {}
        frame = tk.Frame(root, padx=12, pady=4)
        frame.pack(fill="x")
        entries = [(equipment_label(t), f"{t} equipment (port {PORTS[t]})",
                    (lambda t=t: start_equipment(t)),
                    (lambda t=t: stop_equipment(t))) for t in TOOLS]
        entries += [
            ("host", "Host (SECS/GEM, button window)", start_host, stop_host),
            ("dashboard", "Dashboard (Streamlit :8501)",
             start_dashboard, stop_dashboard),
        ]
        for label, title, do_start, do_stop in entries:
            row = tk.Frame(frame, pady=3)
            row.pack(fill="x")
            dot = tk.Label(row, text="●", fg="gray", width=2)
            dot.pack(side="left")
            tk.Label(row, text=title, width=34, anchor="w").pack(side="left")
            state = tk.Label(row, text="Stopped", width=16, anchor="w")
            state.pack(side="left")
            tk.Button(row, text="Start", width=8,
                      command=lambda f=do_start: self.run_bg(
                          lambda log: log(f()[1]))).pack(side="left", padx=2)
            tk.Button(row, text="Stop", width=8,
                      command=lambda f=do_stop: self.run_bg(
                          lambda log: log(f()[1]))).pack(side="left", padx=2)
            self.rows[label] = (dot, state)

        # Event log
        log_frame = tk.Frame(root, padx=12, pady=10)
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(log_frame, width=72, height=10, state="disabled")
        self.log_text.pack(fill="both", expand=True)
        self.log("Panel ready. Buttons control processes (not RCMD).")

        self.refresh()

    def log(self, msg):
        def _write():
            self.log_text.config(state="normal")
            self.log_text.insert("end", msg + "\n")
            self.log_text.see("end")
            self.log_text.config(state="disabled")
        self.root.after(0, _write)

    def run_bg(self, fn):
        threading.Thread(target=fn, args=(self.log,), daemon=True).start()

    def refresh(self):
        snap = status_snapshot()
        for label, (dot, state) in self.rows.items():
            pid = snap[label]
            if pid:
                dot.config(fg="#22c55e")
                state.config(text=f"Running (pid {pid})")
            else:
                dot.config(fg="gray")
                state.config(text="Stopped")
        self.root.after(2000, self.refresh)


def main():
    root = tk.Tk()
    ControlPanel(root)
    root.mainloop()


if __name__ == "__main__":
    main()
