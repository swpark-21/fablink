"""FabLink Host (HSMS Active / GEM Host).

4대의 장비(ETCH-01~04, 포트 5000~5003)에 각각 접속해 알람을 enable 하고
이벤트를 구독한 뒤, 받은 메시지를 SQLite에 기록합니다 (tool 컬럼으로 구분).
터미널에 명령을 입력하면 장비에 원격 명령(S2F41)을 보내거나 상태 변수(S1F3)를 조회합니다.
    STOP / START        -> ETCH-01에만
    ETCH-02 STOP        -> ETCH-02에만
    ALL STOP            -> 4대 모두에
    STATUS / ETCH-02 STATUS / ALL STATUS -> S1F3 상태 변수 조회 (결과는 DB status_values에 저장)
버튼 창을 쓰려면: python host.py --gui
실행: python host.py   (equipment_sim.py를 4대 먼저 실행)
"""
import logging
import os
import signal
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import secsgem.common
import secsgem.gem
import secsgem.hsms

import config as cfg
from logging.handlers import RotatingFileHandler

import sys

# --sml 옵션: 주고받는 SECS 메시지 원문(SML)까지 출력
SHOW_SML = "--sml" in sys.argv

def setup_logging(logger_name, log_file):
    """파일에는 전부(DEBUG) 남기고, 터미널에는 INFO 이상만 보여줍니다."""
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(exist_ok=True)
    logger = logging.getLogger(logger_name)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False

    file_handler = RotatingFileHandler(log_dir / log_file, maxBytes=5 * 1024 * 1024,
                                       backupCount=5, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger

class _PortFilter(logging.Filter):
    """특정 포트(툴)의 SML만 통과시킵니다."""
    def __init__(self, port):
        super().__init__()
        self.port = str(port)

    def filter(self, record):
        return str(getattr(record, "port", "")) == self.port


def setup_sml_logging():
    """secsgem의 SML(메시지 원문)을 툴별 파일에 기록합니다.

    SML은 "communication" 로거로 나옵니다 (보낸 메시지는 >, 받은 메시지는 <).
    포트(5000~5003)로 툴을 구분해 파일 4개로 나눕니다.
    secsgem 내부 경고는 터미널에 계속 보여줍니다.
    """
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(exist_ok=True)

    comm_logger = logging.getLogger("communication")
    comm_logger.setLevel(logging.INFO)
    comm_logger.propagate = False
    for tool, info in cfg.TOOLS.items():
        handler = RotatingFileHandler(log_dir / f"sml-host-{tool}.log",
                                      maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        handler.addFilter(_PortFilter(info["port"]))
        comm_logger.addHandler(handler)

    secsgem_logger = logging.getLogger("secsgem")
    secsgem_logger.setLevel(logging.WARNING)
    secsgem_logger.propagate = False
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.WARNING)
    console_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    secsgem_logger.addHandler(console_handler)

log = setup_logging("host", "host.log")
setup_sml_logging()

DV_NAMES = {
    cfg.DV_WAFER_ID: "wafer_id", cfg.DV_CHAMBER: "chamber", cfg.DV_RECIPE: "recipe",
    cfg.DV_PRESSURE_MTORR: "pressure_mtorr", cfg.DV_RF_POWER_W: "rf_power_w",
}


class EventStore:
    """알람/이벤트 로그 저장소 (4주차 대시보드가 이 DB를 읽습니다)."""

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        try:
            self._create_tables()
        except sqlite3.Error as exc:
            raise SystemExit(f"Cannot open database {path}: {exc} "
                             "(check the file/directory is writable)")

    def _run(self, fn):
        """Run a DB write under the lock, committing on success.

        sqlite errors are logged and swallowed: a database hiccup must
        never break SECS/GEM connection handling or host shutdown.
        """
        with self.lock:
            try:
                fn()
                self.conn.commit()
            except sqlite3.Error as exc:
                log.error("database write failed: %s", exc)
                try:
                    self.conn.rollback()
                except sqlite3.Error:
                    pass

    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS alarms(
                ts TEXT, tool TEXT, alid INTEGER, name TEXT, state TEXT, alcd INTEGER, text TEXT);
            CREATE TABLE IF NOT EXISTS wafer_events(
                ts TEXT, tool TEXT, ceid INTEGER, event TEXT, wafer_id TEXT, chamber TEXT,
                recipe TEXT, pressure_mtorr REAL, rf_power_w INTEGER);
            CREATE TABLE IF NOT EXISTS remote_commands(
                ts TEXT, tool TEXT, rcmd TEXT, hcack INTEGER, result TEXT);
            CREATE TABLE IF NOT EXISTS status_values(
                ts TEXT, tool TEXT, svid INTEGER, name TEXT, value TEXT);
            CREATE TABLE IF NOT EXISTS connection_events(
                ts TEXT, tool TEXT, event TEXT, downtime_seconds REAL);
            CREATE TABLE IF NOT EXISTS heartbeats(
                ts TEXT, tool TEXT);
            CREATE TABLE IF NOT EXISTS process_programs(
                ts TEXT, tool TEXT, ppid TEXT);
            CREATE TABLE IF NOT EXISTS recipe_bodies(
                ts TEXT, tool TEXT, ppid TEXT, ppbody TEXT);
            CREATE TABLE IF NOT EXISTS recipe_downloads(
                ts TEXT, tool TEXT, ppid TEXT, ackc7 INTEGER);
            CREATE TABLE IF NOT EXISTS recipe_deletes(
                ts TEXT, tool TEXT, ppids TEXT, ackc7 INTEGER);
        """)
        self._ensure_tool_column()

    def _ensure_tool_column(self):
        """예전 DB(tool 컬럼이 없는)에도 tool 컬럼을 추가합니다. 기존 행은 ETCH-01로 채워집니다."""
        for table in ("alarms", "wafer_events", "remote_commands"):
            try:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN tool TEXT DEFAULT 'ETCH-01'")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc):
                    raise
        self.conn.commit()

    def add_alarm(self, tool, alid, alcd, text):
        state = "SET" if alcd & 0x80 else "CLEAR"
        name = cfg.ALARMS.get(alid, ("UNKNOWN",))[0]
        self._run(lambda: self.conn.execute(
            "INSERT INTO alarms(ts, tool, alid, name, state, alcd, text) VALUES(?,?,?,?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), tool, alid, name, state, alcd, text)))
        return name, state

    def add_wafer_event(self, tool, ceid, values):
        event = {cfg.CE_WAFER_START: "WaferStart", cfg.CE_WAFER_END: "WaferEnd"}.get(ceid, str(ceid))
        self._run(lambda: self.conn.execute(
            "INSERT INTO wafer_events(ts, tool, ceid, event, wafer_id, chamber, recipe, pressure_mtorr, rf_power_w) VALUES(?,?,?,?,?,?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), tool, ceid, event,
             values.get("wafer_id"), values.get("chamber"), values.get("recipe"),
             values.get("pressure_mtorr"), values.get("rf_power_w"))))
        return event

    def add_remote_command(self, tool, rcmd, hcack):
        result = cfg.HCACK_TEXT.get(hcack, "unknown")
        self._run(lambda: self.conn.execute(
            "INSERT INTO remote_commands(ts, tool, rcmd, hcack, result) VALUES(?,?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), tool, rcmd, hcack, result)))
        return result

    def add_status_values(self, tool, values):
        """S1F4로 받은 상태 변수 값들을 기록합니다. values는 (svid, 이름, 값) 목록입니다."""
        ts = datetime.now().isoformat(timespec="seconds")
        self._run(lambda: self.conn.executemany(
            "INSERT INTO status_values(ts, tool, svid, name, value) VALUES(?,?,?,?,?)",
            [(ts, tool, svid, name, str(value)) for svid, name, value in values]))
        return ts
    def add_process_programs(self, tool, ppids):
        """S7F20으로 받은 레시피 목록을 기록합니다. 이전 목록은 지우고 새로 저장합니다."""
        ts = datetime.now().isoformat(timespec="seconds")
        def _write():
            self.conn.execute("DELETE FROM process_programs WHERE tool = ?", (tool,))
            self.conn.executemany(
                "INSERT INTO process_programs(ts, tool, ppid) VALUES(?,?,?)",
                [(ts, tool, ppid) for ppid in ppids])
        self._run(_write)
        return ts
    def add_recipe_body(self, tool, ppid, ppbody):
        """S7F6으로 받은 레시피 내용을 기록합니다. 같은 (tool, ppid)는 새로 저장합니다."""
        ts = datetime.now().isoformat(timespec="seconds")
        def _write():
            self.conn.execute("DELETE FROM recipe_bodies WHERE tool = ? AND ppid = ?", (tool, ppid))
            self.conn.execute(
                "INSERT INTO recipe_bodies(ts, tool, ppid, ppbody) VALUES(?,?,?,?)",
                (ts, tool, ppid, str(ppbody)))
        self._run(_write)
        return ts
    def add_recipe_download(self, tool, ppid, ackc7):
        """S7F3 다운로드 결과를 기록합니다. ackc7 0이면 장비가 저장한 거예요."""
        ts = datetime.now().isoformat(timespec="seconds")
        self._run(lambda: self.conn.execute(
            "INSERT INTO recipe_downloads(ts, tool, ppid, ackc7) VALUES(?,?,?,?)",
            (ts, tool, ppid, ackc7)))
        return ts
    def add_recipe_delete(self, tool, ppids, ackc7):
        """S7F17 삭제 결과를 기록합니다. ackc7 0이면 전부 지워진 거예요."""
        ts = datetime.now().isoformat(timespec="seconds")
        self._run(lambda: self.conn.execute(
            "INSERT INTO recipe_deletes(ts, tool, ppids, ackc7) VALUES(?,?,?,?)",
            (ts, tool, ", ".join(ppids), ackc7)))
        return ts

    def delete_recipe_bodies(self, tool, ppids):
        """삭제된 레시피의 본문 기록을 DB에서도 지웁니다 (대시보드가 옛 본문을 보여주지 않게)."""
        def _write():
            for ppid in ppids:
                self.conn.execute(
                    "DELETE FROM recipe_bodies WHERE tool = ? AND UPPER(ppid) = UPPER(?)",
                    (tool, ppid))
        self._run(_write)

    def add_connection_event(self, tool, event, downtime_seconds):
        """Record a connect/disconnect. downtime_seconds is set on reconnect."""
        self._run(lambda: self.conn.execute(
            "INSERT INTO connection_events(ts, tool, event, downtime_seconds) VALUES(?,?,?,?)",
            (datetime.now().isoformat(timespec="seconds"), tool, event, downtime_seconds)))

    def add_heartbeat(self, tool):
        """Record that this tool is connected right now (dashboard freshness)."""
        self._run(lambda: self.conn.execute(
            "INSERT INTO heartbeats(ts, tool) VALUES(?,?)",
            (datetime.now().isoformat(timespec="seconds"), tool)))


class ConnTracker:
    """Per-tool connection state (connected flag + when it went down).

    Callbacks arrive from secsgem threads, so every access takes the lock.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {}  # tool -> {"connected": bool, "down_since": float | None}

    def mark_connected(self, tool):
        """Mark connected; return downtime in seconds (None on first connect)."""
        with self.lock:
            entry = self.state.setdefault(tool, {"connected": False, "down_since": None})
            downtime = None
            if entry["down_since"] is not None:
                downtime = round(time.time() - entry["down_since"], 1)
            entry["connected"] = True
            entry["down_since"] = None
            return downtime

    def mark_disconnected(self, tool):
        """Mark disconnected; return True only if it had been connected."""
        with self.lock:
            entry = self.state.setdefault(tool, {"connected": False, "down_since": None})
            was_connected = entry["connected"]
            if was_connected:
                entry["down_since"] = time.time()
            entry["connected"] = False
            return was_connected

    def is_connected(self, tool):
        with self.lock:
            return self.state.get(tool, {}).get("connected", False)

    def down_since(self, tool):
        """When the tool went down (None if connected or never connected)."""
        with self.lock:
            return self.state.get(tool, {}).get("down_since")


_setup_locks = {tool: threading.Lock() for tool in cfg.TOOLS}


def setup_tool(host, store, tool):
    """Run the GEM setup for one tool: enable alarms, subscribe to events.

    Called on every (re)connect from a worker thread. It must not run inside
    the handler_communicating callback itself: that callback fires on
    secsgem's dispatcher thread, and send_and_waitfor_response needs that
    same thread to deliver responses (it would deadlock until T3).
    """
    if not _setup_locks[tool].acquire(blocking=False):
        log.info("%s setup already running — skipping duplicate", tool)
        return
    try:
        # Probe first: S1F1 must answer before the real setup makes sense.
        for attempt in range(3):
            if host.send_and_waitfor_response(host.stream_function(1, 1)()) is not None:
                break
            log.warning("%s setup probe (S1F1) failed, attempt %d/3", tool, attempt + 1)
            time.sleep(2)
        else:
            log.error("%s setup aborted — equipment not answering S1F1", tool)
            return
        for alid in cfg.ALARMS:                       # S5F3 Enable alarm
            host.enable_alarm(alid)
        host.clear_collection_events()                # S2F37 / S2F35 / S2F33 reset
        dvs = list(DV_NAMES)
        host.subscribe_collection_event(cfg.CE_WAFER_START, dvs, report_id=1)
        host.subscribe_collection_event(cfg.CE_WAFER_END, dvs, report_id=2)
        log.info("%s setup done (alarms enabled, events subscribed)", tool)
    except Exception as exc:
        log.error("%s setup failed: %s", tool, exc)
    finally:
        _setup_locks[tool].release()


def heartbeat(handlers, tracker, store):
    """Write a heartbeat row per connected tool every 30 seconds.

    The dashboard reads DB rows only, so without this it cannot tell
    "host stopped" from "tool quiet": stale heartbeats (>75s) mean the
    tool is not connected anymore. Runs in a daemon thread.
    """
    while True:
        for tool, host in handlers.items():
            if not tracker.is_connected(tool):
                continue
            try:
                state = host.communication_state.current.name
            except Exception:
                state = None
            if state == "COMMUNICATING":
                store.add_heartbeat(tool)
        time.sleep(30)


def _call_bounded(fn, timeout):
    """Run fn() in a daemon thread; return True if it finished in time.

    secsgem's TcpClientConnection.disable() waits on a flag that only its
    connect thread clears inside __idle(). If a (re)connect succeeds while
    disable() is waiting, the connect thread exits without clearing the
    flag and disable() loops forever. Bounding the call keeps one wedged
    disable from hanging the watchdog or the whole host shutdown.
    """
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(timeout)
    return not t.is_alive()


def watchdog(handlers, tracker, started_at):
    """Restart a tool's handler if it stays disconnected too long.

    secsgem's communication state machine can wedge after a mid-handshake
    drop (e.g. stuck in WAIT_CRA with a dead timer, so select() on the
    next reconnect raises WrongSourceStateError and nothing retries).
    disable()/enable() rebuilds the protocol and state machine, which
    clears any such wedge. Runs in a daemon thread.
    """
    last_restart = {}
    while True:
        time.sleep(5)
        now = time.time()
        for tool, host in handlers.items():
            if tracker.is_connected(tool):
                continue
            # Establish nudge: if HSMS is selected but GEM communications
            # never completed (both sides' first S1F13 can be dropped when
            # they cross before WAIT_CRA, leaving a 45s T3 + 10s delay
            # cycle), re-drive the S1F13/S1F14 exchange right away.
            try:
                selected = host.protocol.connection_state.current.name == "CONNECTED_SELECTED"
                comm = host.communication_state.current.name
                if selected and comm == "NOT_COMMUNICATING":
                    host.communication_state.select()
                elif selected and comm in ("WAIT_CRA", "WAIT_DELAY"):
                    host.send_stream_function(host.stream_function(1, 13)())
            except Exception as exc:
                log.debug("%s establish nudge skipped: %s", tool, exc)
            down_since = tracker.down_since(tool) or started_at
            if now - down_since < 90:
                continue
            if now - last_restart.get(tool, 0) < 90:
                continue
            log.warning("%s not connected for %.0fs — restarting its handler (watchdog)",
                        tool, now - down_since)
            def _restart(host=host):
                host.disable()
                time.sleep(1)
                host.enable()
            if not _call_bounded(_restart, timeout=15):
                log.error("%s watchdog restart timed out (secsgem disable wedge); will retry", tool)
            last_restart[tool] = now


def send_remote_command(host, store, tool, rcmd):
    """S2F41을 보내고, 돌아온 S2F42의 HCACK을 DB에 기록합니다."""
    resp = host.send_remote_command(rcmd, [])
    hcack = resp.HCACK.get()
    if isinstance(hcack, (bytes, list, tuple)):
        hcack = hcack[0]
    hcack = int(hcack)
    result = store.add_remote_command(tool, rcmd, hcack)
    log.info("S2F42 %-8s %-5s -> HCACK=%d (%s)", tool, rcmd, hcack, result)


def query_status(host, store, tool):
    """S1F3을 보내 상태 변수 값들을 조회하고, 돌아온 S1F4 값들을 DB에 기록합니다."""
    values = []
    for svid, (name, unit) in cfg.SV_NAMES.items():
        value = host.request_sv(svid)
        # request_sv는 SECS 변수 객체를 돌려줍니다. .get()으로 파이썬 값으로 풀어야 합니다.
        if hasattr(value, "get"):
            value = value.get()
        if isinstance(value, float):
            value = round(value, 2)
        values.append((svid, name, value))
        log.debug("S1F4 %-8s %s (%d) = %s %s", tool, name, svid, value, unit)
    store.add_status_values(tool, values)
    return values

def query_recipes(handler, store, tool):
    """S7F19로 레시피 목록을 조회하고, 돌아온 S7F20 목록을 DB에 기록합니다. PPID 목록을 돌려줍니다."""
    try:
        ppids = handler.get_process_program_list()
    except Exception as exc:
        log.warning("S7F19 %s failed: %s", tool, exc)
        return None
    log.info("S7F20 %s recipes: %s", tool, ppids)
    store.add_process_programs(tool, ppids)
    return ppids

def query_recipe(handler, store, tool, ppid):
    """S7F5로 레시피 하나를 요청하고, 돌아온 S7F6 내용을 DB에 기록합니다. (PPID, PPBODY)를 돌려줍니다."""
    try:
        result = handler.request_process_program(ppid)
    except Exception as exc:
        log.warning("S7F5 %s %s failed: %s", tool, ppid, exc)
        return None
    if not result:
        log.warning("S7F6 %s %s: empty reply (unknown PPID?)", tool, ppid)
        return None
    ppid_out, ppbody = result
    log.info("S7F6 %s %s: %s", tool, ppid_out, ppbody)
    store.add_recipe_body(tool, ppid_out, ppbody)
    return ppid_out, ppbody

def _ackc7_value(ack):
    """ACKC7 답장을 숫자로 바꿉니다. Binary 타입이라 1바이트 바이트로 오면 숫자로 풀고, 그 외(중단 등)는 None을 돌려줍니다."""
    if isinstance(ack, bytes):
        return ack[0] if len(ack) == 1 else None
    return ack

def download_recipe(handler, store, tool, ppid, ppbody):
    """S7F3으로 레시피를 장비에 보내고, 돌아온 S7F4 ACKC7을 DB에 기록합니다. ACKC7을 돌려줍니다."""
    try:
        ack = handler.send_process_program(ppid, ppbody)
    except Exception as exc:
        log.warning("S7F3 %s %s failed: %s", tool, ppid, exc)
        return None
    # ACKC7은 Binary 타입이라 바이트로 돌아옵니다. 숫자로 바꿉니다.
    raw_ack = ack
    ack = _ackc7_value(ack)
    if ack is None:
        log.warning("S7F3 %s %s: equipment aborted the message (reply was %r)", tool, ppid, raw_ack)
        return None
    log.info("S7F4 %s %s: ACKC7=%s", tool, ppid, ack)
    store.add_recipe_download(tool, ppid, ack)
    return ack

def delete_recipes(handler, store, tool, ppids):
    """S7F17로 장비의 레시피를 삭제하고, 돌아온 S7F18 ACKC7을 DB에 기록합니다. ACKC7을 돌려줍니다."""
    try:
        ack = handler.delete_process_programs(ppids)
    except Exception as exc:
        log.warning("S7F17 %s %s failed: %s", tool, ppids, exc)
        return None
    raw_ack = ack
    ack = _ackc7_value(ack)
    if ack is None:
        log.warning("S7F17 %s %s: equipment aborted the message (reply was %r)", tool, ppids, raw_ack)
        return None
    log.info("S7F18 %s %s: ACKC7=%s", tool, ppids, ack)
    store.add_recipe_delete(tool, ppids, ack)
    if ack in (0, 4):
        store.delete_recipe_bodies(tool, ppids)
    return ack

def run_terminal(handlers, store, tracker):
    """터미널 명령 입력창 (기본 모드)."""
    print("Commands: START / STOP (ETCH-01), ETCH-02 STOP, ALL STOP, STATUS (ETCH-01), ETCH-02 STATUS, ALL STATUS, QUIT to exit.")
    print("Tip: run 'python host.py --gui' for a control window with buttons.")
    try:
        while True:
            line = input("host> ").strip().upper()
            if line == "QUIT":
                break
            if line == "":
                continue
            parts = line.split()
            # STATUS query (S1F3): STATUS / ETCH-02 STATUS / ALL STATUS
            if parts[-1] == "STATUS" and len(parts) in (1, 2):
                if len(parts) == 1:
                    targets = ["ETCH-01"]
                elif parts[0] == "ALL":
                    targets = list(handlers)
                elif parts[0] in cfg.TOOLS:
                    targets = [parts[0]]
                else:
                    print(f"Unknown command: {line}. Available: START, STOP, STATUS, RECIPES, RECIPE <PPID>, DOWNLOAD <PPID> <BODY>, DELETE <PPID>, QUIT (prefix with ETCH-0X or ALL).")
                    continue
                for target in targets:
                    if not tracker.is_connected(target):
                        print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                        continue
                    try:
                        query_status(handlers[target], store, target)
                    except Exception as exc:
                        log.error("Status query to %s failed: %s", target, exc)
                continue
            # Recipe list (S7F19): RECIPES / ETCH-02 RECIPES / ALL RECIPES
            if parts[-1] == "RECIPES" and len(parts) in (1, 2):
                if len(parts) == 1:
                    targets = ["ETCH-01"]
                elif parts[0] == "ALL":
                    targets = list(handlers)
                elif parts[0] in cfg.TOOLS:
                    targets = [parts[0]]
                else:
                    print(f"Unknown command: {line}. Available: START, STOP, STATUS, RECIPES, RECIPE <PPID>, DOWNLOAD <PPID> <BODY>, DELETE <PPID>, QUIT (prefix with ETCH-0X or ALL).")
                    continue
                for target in targets:
                    if not tracker.is_connected(target):
                        print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                        continue
                    try:
                        ppids = query_recipes(handlers[target], store, target)
                        if ppids:
                            print(f"{target} recipes: {', '.join(ppids)}")
                    except Exception as exc:
                        log.error("Recipe query to %s failed: %s", target, exc)
                continue

            # Recipe body (S7F5): RECIPE <PPID> / ETCH-02 RECIPE <PPID> / ALL RECIPE <PPID>
            if len(parts) in (2, 3) and parts[-2] == "RECIPE":
                ppid = parts[-1]
                if len(parts) == 2:
                    targets = ["ETCH-01"]
                elif parts[0] == "ALL":
                    targets = list(handlers)
                elif parts[0] in cfg.TOOLS:
                    targets = [parts[0]]
                else:
                    print(f"Unknown command: {line}. Available: START, STOP, STATUS, RECIPES, RECIPE <PPID>, DOWNLOAD <PPID> <BODY>, DELETE <PPID>, QUIT (prefix with ETCH-0X or ALL).")
                    continue
                for target in targets:
                    if not tracker.is_connected(target):
                        print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                        continue
                    try:
                        result = query_recipe(handlers[target], store, target, ppid)
                        if result:
                            print(f"{target} {result[0]}: {result[1]}")
                    except Exception as exc:
                        log.error("Recipe query to %s failed: %s", target, exc)
                continue
            # Recipe download (S7F3): DOWNLOAD <PPID> <BODY> / ETCH-02 DOWNLOAD <PPID> <BODY> / ALL DOWNLOAD <PPID> <BODY>
            if "DOWNLOAD" in parts:
                idx = parts.index("DOWNLOAD")
                if idx == 0:
                    targets = ["ETCH-01"]
                elif parts[0] == "ALL":
                    targets = list(handlers)
                elif parts[0] in cfg.TOOLS:
                    targets = [parts[0]]
                else:
                    targets = []
                if not targets or len(parts) < idx + 3:
                    print("Usage: [ETCH-02|ALL] DOWNLOAD <PPID> <BODY>")
                    continue
                ppid = parts[idx + 1]
                ppbody = " ".join(parts[idx + 2:])
                for target in targets:
                    if not tracker.is_connected(target):
                        print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                        continue
                    try:
                        ack = download_recipe(handlers[target], store, target, ppid, ppbody)
                        if ack is not None:
                            print(f"{target} {ppid}: ACKC7={ack}" + (" (accepted)" if ack == 0 else ""))
                    except Exception as exc:
                        log.error("Recipe download to %s failed: %s", target, exc)
                continue
            # Recipe delete (S7F17): DELETE <PPID>... / ETCH-02 DELETE <PPID>... / ALL DELETE <PPID>...
            if "DELETE" in parts:
                idx = parts.index("DELETE")
                if idx == 0:
                    targets = ["ETCH-01"]
                elif parts[0] == "ALL":
                    targets = list(handlers)
                elif parts[0] in cfg.TOOLS:
                    targets = [parts[0]]
                else:
                    targets = []
                if not targets or len(parts) < idx + 2:
                    print("Usage: [ETCH-02|ALL] DELETE <PPID> [<PPID> ...]")
                    continue
                ppids = parts[idx + 1:]
                for target in targets:
                    if not tracker.is_connected(target):
                        print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                        continue
                    try:
                        ack = delete_recipes(handlers[target], store, target, ppids)
                        if ack is not None:
                            print(f"{target} {', '.join(ppids)}: ACKC7={ack}" + (" (deleted)" if ack == 0 else ""))
                    except Exception as exc:
                        log.error("Recipe delete on %s failed: %s", target, exc)
                continue

            if len(parts) == 1 and parts[0] in cfg.REMOTE_COMMANDS:
                targets, rcmd = ["ETCH-01"], parts[0]
            elif len(parts) == 2 and parts[0] in cfg.TOOLS and parts[1] in cfg.REMOTE_COMMANDS:
                targets, rcmd = [parts[0]], parts[1]
            elif len(parts) == 2 and parts[0] == "ALL" and parts[1] in cfg.REMOTE_COMMANDS:
                targets, rcmd = list(handlers), parts[1]
            else:
                print(f"Unknown command: {line}. Available: START, STOP, STATUS, RECIPES, RECIPE <PPID>, DOWNLOAD <PPID> <BODY>, DELETE <PPID>, QUIT (prefix with ETCH-0X or ALL).")
                continue
            for target in targets:
                if not tracker.is_connected(target):
                    print(f"{target} is not connected yet (auto-reconnecting) — skipping.")
                    continue
                try:
                    send_remote_command(handlers[target], store, target, rcmd)
                except Exception as exc:  # 장비 응답이 없을 때 등
                    log.error("Remote command %s to %s failed: %s", rcmd, target, exc)
    except (KeyboardInterrupt, EOFError):
        pass


def run_gui(handlers, store, tracker):
    """Host 제어 창 (tkinter): 명령을 치는 대신 버튼을 누릅니다.

    실행: python host.py --gui
    터미널은 그대로 두고, 로그는 터미널에 계속 나옵니다.
    """
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("FabLink Host Control")
    root.resizable(True, False)

    status = tk.StringVar(value="Ready.")

    def do_command(tool, command):
        """버튼 명령을 백그라운드 스레드에서 실행해 창이 안 얼게 합니다."""
        def _run():
            if not tracker.is_connected(tool):
                root.after(0, lambda: status.set(f"{tool} is not connected yet (auto-reconnecting)."))
                return
            try:
                if command == "STATUS":
                    query_status(handlers[tool], store, tool)
                    result = f"{tool} STATUS done — see the Current Status tab."
                elif command == "RECIPES":
                    ppids = query_recipes(handlers[tool], store, tool)
                    if ppids:
                        result = f"{tool} recipes: {', '.join(ppids)}"
                    else:
                        result = f"{tool} RECIPES failed — see the log."
                elif command == "BODIES":
                    ppids = query_recipes(handlers[tool], store, tool)
                    if ppids:
                        for p in ppids:
                            query_recipe(handlers[tool], store, tool, p)
                        result = f"{tool} recipe bodies loaded: {', '.join(ppids)}"
                    else:
                        result = f"{tool} RECIPES failed — see the log."
                elif command == "DOWNLOAD":
                    ppid = f"Demo_Etch_{tool[-2:]}"
                    ppbody = "Pressure=32mTorr, RF=1250W, Time=90s (downloaded by host)"
                    ack = download_recipe(handlers[tool], store, tool, ppid, ppbody)
                    if ack == 0:
                        result = f"{tool} {ppid} downloaded (ACKC7=0). Click RECIPES, then BODIES."
                    elif ack is None:
                        result = f"{tool} DOWNLOAD failed — see the log."
                    else:
                        result = f"{tool} {ppid}: ACKC7={ack} (not accepted)"
                elif command == "DELETE":
                    ppid = f"Demo_Etch_{tool[-2:]}"
                    ack = delete_recipes(handlers[tool], store, tool, [ppid])
                    if ack == 0:
                        result = f"{tool} {ppid} deleted (ACKC7=0). Click RECIPES to confirm."
                    elif ack == 4:
                        result = f"{tool} {ppid} not found (ACKC7=4) — download it first."
                    elif ack is None:
                        result = f"{tool} DELETE failed — see the log."
                    else:
                        result = f"{tool} {ppid}: ACKC7={ack} (not deleted)"
                else:
                    send_remote_command(handlers[tool], store, tool, command)
                    result = f"{tool} {command} sent."
            except Exception as exc:
                result = f"{tool} {command} failed: {exc}"
            root.after(0, lambda: status.set(result))
        threading.Thread(target=_run, daemon=True).start()

    def do_all(command):
        for tool in list(handlers):
            do_command(tool, command)

    conn_labels = {}
    tool_buttons = {}

    for tool in cfg.TOOLS:
        row = ttk.Frame(root, padding=6)
        row.pack(fill="x")
        ttk.Label(row, text=tool, width=10).pack(side="left")
        conn_label = ttk.Label(row, text="", width=13)
        conn_label.pack(side="left")
        conn_labels[tool] = conn_label
        tool_buttons[tool] = []
        for command in ("START", "STOP", "STATUS", "RECIPES", "BODIES", "DOWNLOAD", "DELETE"):
            btn = ttk.Button(row, text=command, width=10,
                             command=lambda t=tool, c=command: do_command(t, c))
            btn.pack(side="left", padx=2)
            tool_buttons[tool].append(btn)

    all_row = ttk.Frame(root, padding=6)
    all_row.pack(fill="x")
    ttk.Label(all_row, text="ALL", width=10).pack(side="left")
    for command in ("START", "STOP", "STATUS", "RECIPES", "BODIES", "DOWNLOAD", "DELETE"):
        ttk.Button(all_row, text=command, width=10,
                   command=lambda c=command: do_all(c)).pack(side="left", padx=2)

    def refresh_conn_labels():
        for tool, lbl in conn_labels.items():
            up = tracker.is_connected(tool)
            lbl.config(text="Connected" if up else "Disconnected")
            for btn in tool_buttons[tool]:
                btn.state(["!disabled"] if up else ["disabled"])
        root.after(1000, refresh_conn_labels)

    refresh_conn_labels()
    ttk.Label(root, textvariable=status, padding=8, wraplength=420).pack(fill="x")
    root.mainloop()


def main():
    store = EventStore(cfg.DB_PATH)
    handlers = {}
    tracker = ConnTracker()

    # stop_all.sh sends SIGTERM; turn it into KeyboardInterrupt so the
    # finally block records the shutdown disconnects (even mid-startup).
    def _sigterm(_sig, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _sigterm)

    try:
        for tool, info in cfg.TOOLS.items():
            settings = secsgem.hsms.HsmsSettings(
                address=cfg.HOST_ADDRESS,
                port=info["port"],
                connect_mode=secsgem.hsms.HsmsConnectMode.ACTIVE,
                device_type=secsgem.common.DeviceType.HOST,
            )
            host = secsgem.gem.GemHostHandler(settings)

            def on_alarm(data, tool=tool):
                alid, alcd = data["alid"].get(), data["code"].get()
                alcd = alcd[0] if isinstance(alcd, (list, tuple, bytes)) else alcd
                name, state = store.add_alarm(tool, alid, alcd, data["text"].get())
                (log.warning if state == "SET" else log.info)(
                    "S5F1 %-8s ALARM %-5s %s %s", tool, state, alid, name)

            def on_event(data, tool=tool):
                ceid = data["ceid"].get()
                values = {DV_NAMES[v["dvid"]]: v["value"] for v in data["values"]}
                if values.get("pressure_mtorr") is not None:
                    values["pressure_mtorr"] = round(values["pressure_mtorr"], 2)
                event = store.add_wafer_event(tool, ceid, values)
                log.debug("S6F11 %-8s %-10s %s recipe=%s P=%s RF=%s", tool, event, values.get("wafer_id"),
                         values.get("recipe"), values.get("pressure_mtorr"), values.get("rf_power_w"))

            def on_disconnected(data, tool=tool, host=host):
                if not tracker.mark_disconnected(tool):
                    return
                store.add_connection_event(tool, "disconnected", None)
                # secsgem 0.3.0 never wires GemHandler.on_connection_closed to the
                # protocol events, so the communication state would stay
                # COMMUNICATING and the next select() would fail with
                # WrongSourceStateError. Reset it ourselves so the normal
                # select -> S1F13/S1F14 -> COMMUNICATING cycle runs on reconnect.
                try:
                    if host.communication_state.current.name == "COMMUNICATING":
                        host.communication_state.communicationfail()
                except Exception as exc:
                    log.debug("%s communicationfail skipped: %s", tool, exc)
                log.warning("%s disconnected — host retries every 10s (T5)", tool)

            def on_communicating(data, tool=tool, host=host):
                downtime = tracker.mark_connected(tool)
                store.add_connection_event(tool, "connected", downtime)
                if downtime is None:
                    log.info("%s connected", tool)
                else:
                    log.info("%s reconnected after %.1fs downtime", tool, downtime)
                # Setup blocks on responses, so it runs in its own thread.
                threading.Thread(target=setup_tool, args=(host, store, tool), daemon=True).start()

            host.events.alarm_received += on_alarm
            host.events.collection_event_received += on_event
            host.events.disconnected += on_disconnected
            host.events.handler_communicating += on_communicating

            host.enable()
            handlers[tool] = host
            log.info("Connecting to %s %s:%s ...", tool, cfg.HOST_ADDRESS, info["port"])
            if host.waitfor_communicating(10):
                log.info("%s COMMUNICATING (S1F13/S1F14 done)", tool)
            else:
                log.warning("%s not up yet — host keeps retrying; start equipment_sim.py --tool %s", tool, tool)

        connected = [t for t in handlers if tracker.is_connected(t)]
        log.info("Tools connected now: %s (the rest auto-connect when their equipment starts). Logging to %s",
                 ", ".join(connected) or "none", cfg.DB_PATH)
        threading.Thread(target=watchdog, args=(handlers, tracker, time.time()), daemon=True).start()
        threading.Thread(target=heartbeat, args=(handlers, tracker, store), daemon=True).start()

        if "--gui" in sys.argv:
            try:
                run_gui(handlers, store, tracker)
            except ImportError:
                print("tkinter is not available in this Python. Falling back to terminal mode.")
                run_terminal(handlers, store, tracker)
        else:
            run_terminal(handlers, store, tracker)
    finally:
        try:
            # Record clean shutdowns so the dashboard shows Disconnected at
            # once instead of waiting for heartbeats to go stale.
            for tool in handlers:
                if tracker.is_connected(tool):
                    store.add_connection_event(tool, "disconnected", None)
                    tracker.mark_disconnected(tool)
            # Bound the disable calls (secsgem disable can wedge, see
            # _call_bounded) so shutdown cannot hang.
            def _disable_all():
                for host in handlers.values():
                    host.disable()
            _call_bounded(_disable_all, timeout=5)
        finally:
            # Exit hard: secsgem's non-daemon threads would otherwise keep
            # the interpreter alive, and nothing above may skip this.
            for handler in log.handlers:
                try:
                    handler.flush()
                except Exception:
                    pass
            os._exit(0)


if __name__ == "__main__":
    main()