"""FabLink 가상 Etch 장비 (HSMS Passive / GEM Equipment).

웨이퍼를 처리하며 WaferStart/WaferEnd 이벤트를 보내고, 가끔 알람을 발생/해제합니다.
Host의 원격 명령(S2F41) START/STOP을 받아 웨이퍼 처리를 재개/일시정지합니다.
Host가 S1F3으로 상태 변수를 물으면 on_sv_value_request가 현재 값을 답합니다 (S1F4).
실행: python equipment_sim.py --tool ETCH-02   (포트·챔버·Lot은 config.py의 TOOLS에서 가져옵니다)
"""
import argparse
import logging
import random
import socket
import sys
import time

import secsgem.common
import secsgem.gem
import secsgem.hsms
import secsgem.secs.variables as sv

import config as cfg
from logging.handlers import RotatingFileHandler
from pathlib import Path

log = logging.getLogger("equipment")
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

def setup_sml_logging(log_file):
    """secsgem의 SML(메시지 원문)을 전용 파일에 기록합니다.

    SML은 "communication" 로거로 나옵니다 (보낸 메시지는 >, 받은 메시지는 <).
    secsgem 내부 경고는 터미널에 계속 보여줍니다.
    """
    log_dir = Path(__file__).resolve().parent / "logs"
    log_dir.mkdir(exist_ok=True)

    comm_logger = logging.getLogger("communication")
    comm_logger.setLevel(logging.INFO)
    comm_logger.propagate = False
    file_handler = RotatingFileHandler(log_dir / log_file, maxBytes=5 * 1024 * 1024,
                                       backupCount=5, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(port)s] %(message)s"))
    comm_logger.addHandler(file_handler)

    secsgem_logger = logging.getLogger("secsgem")
    secsgem_logger.setLevel(logging.WARNING)
    secsgem_logger.propagate = False
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.WARNING)
    console_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    secsgem_logger.addHandler(console_handler)

log.setLevel(logging.INFO)

class EtchToolSimulator(secsgem.gem.GemEquipmentHandler):
    def __init__(self, settings, tool):
        super().__init__(settings)
        self.tool = tool
        self.chamber = cfg.TOOLS[tool]["chamber"]
        self.lot = cfg.TOOLS[tool]["lot"]
        # False면 STOP 상태: 현재 웨이퍼가 끝난 뒤 대기 (START가 올 때까지)
        self.running = True
        # 현재 활성 알람 (SVID 104용)
        self.active_alarms = set()
        # Per-tool character: makes the 4 tools behave visibly differently.
        # ETCH-03: RF alarms are frequent. ETCH-04: chamber pressure drifts up.
        self.alarm_probability = 0.20
        self.alarm_weights = None  # None = every alarm equally likely
        self.pressure_drift_per_wafer = 0.0  # mTorr added to the pressure baseline per wafer
        self.pressure_offset = 0.0
        if tool == "ETCH-03":
            self.alarm_probability = 0.35
            self.alarm_weights = {1002: 6}  # RF_REFLECTED_HIGH is 6x as likely as each other alarm
        elif tool == "ETCH-04":
            self.pressure_drift_per_wafer = 0.15
        self.state = {
            cfg.DV_WAFER_ID: "",
            cfg.DV_CHAMBER: self.chamber,
            cfg.DV_RECIPE: "",
            cfg.DV_PRESSURE_MTORR: 0.0,
            cfg.DV_RF_POWER_W: 0,
        }

        self.data_values.update({
            cfg.DV_WAFER_ID: secsgem.gem.DataValue(cfg.DV_WAFER_ID, "WaferID", sv.String),
            cfg.DV_CHAMBER: secsgem.gem.DataValue(cfg.DV_CHAMBER, "Chamber", sv.String),
            cfg.DV_RECIPE: secsgem.gem.DataValue(cfg.DV_RECIPE, "Recipe", sv.String),
            cfg.DV_PRESSURE_MTORR: secsgem.gem.DataValue(cfg.DV_PRESSURE_MTORR, "PressureMTorr", sv.F4),
            cfg.DV_RF_POWER_W: secsgem.gem.DataValue(cfg.DV_RF_POWER_W, "RFPowerW", sv.U4),
        })

        all_dvs = list(self.state.keys())
        self.collection_events.update({
            cfg.CE_WAFER_START: secsgem.gem.CollectionEvent(cfg.CE_WAFER_START, "WaferStart", all_dvs),
            cfg.CE_WAFER_END: secsgem.gem.CollectionEvent(cfg.CE_WAFER_END, "WaferEnd", all_dvs),
        })

        for alid, (name, text, code, ce_on, ce_off) in cfg.ALARMS.items():
            self.collection_events[ce_on] = secsgem.gem.CollectionEvent(ce_on, f"{name}_SET", [])
            self.collection_events[ce_off] = secsgem.gem.CollectionEvent(ce_off, f"{name}_CLEAR", [])
            self.alarms[alid] = secsgem.gem.Alarm(alid, name, text, code, ce_on, ce_off)

        # Remote commands (S2F41): START / STOP
        self.collection_events.update({
            cfg.CE_CMD_START_COMPLETE: secsgem.gem.CollectionEvent(cfg.CE_CMD_START_COMPLETE, "START complete", []),
            cfg.CE_CMD_STOP_COMPLETE: secsgem.gem.CollectionEvent(cfg.CE_CMD_STOP_COMPLETE, "STOP complete", []),
        })
        self.remote_commands.update({
            "START": secsgem.gem.RemoteCommand("START", "Start wafer processing", [], cfg.CE_CMD_START_COMPLETE),
            "STOP": secsgem.gem.RemoteCommand("STOP", "Stop wafer processing at next safe point", [], cfg.CE_CMD_STOP_COMPLETE),
        })
        # Process programs (S7): 툴별 레시피. 이름(101~104)과 내용(압력·RF) 모두 툴마다 다릅니다.
        self.events.disconnected += self._on_host_disconnected

        n = int(tool[-1])  # "ETCH-01" -> 1, "ETCH-02" -> 2 ...
        self.process_programs = {
            f"Poly_Etch_10{n}": f"Poly_Etch_10{n}: pressure={29 + n}mTorr, RF={1480 + n * 20}W",
            f"Oxide_Etch_10{n}": f"Oxide_Etch_10{n}: pressure={27 + n}mTorr, RF={1380 + n * 20}W",
            f"Metal_Etch_10{n}": f"Metal_Etch_10{n}: pressure={31 + n}mTorr, RF={1580 + n * 20}W",
        }

        # Status variables (S1F3/S1F4): Host가 물으면 on_sv_value_request가 현재 값을 답합니다.
        self.status_variables.update({
            cfg.SV_EQUIPMENT_STATE: secsgem.gem.StatusVariable(cfg.SV_EQUIPMENT_STATE, "EquipmentState", "", sv.String, use_callback=True),
            cfg.SV_CHAMBER_PRESSURE: secsgem.gem.StatusVariable(cfg.SV_CHAMBER_PRESSURE, "ChamberPressure", "mTorr", sv.F4, use_callback=True),
            cfg.SV_RF_POWER: secsgem.gem.StatusVariable(cfg.SV_RF_POWER, "RFPower", "W", sv.U4, use_callback=True),
            cfg.SV_ACTIVE_ALARMS: secsgem.gem.StatusVariable(cfg.SV_ACTIVE_ALARMS, "ActiveAlarms", "", sv.U4, use_callback=True),
        })

    def on_dv_value_request(self, data_value_id, data_value):
        return data_value.value_type(self.state[data_value.dvid])

    # ---- Status variables (S1F3/S1F4) ----
    # Host가 S1F3으로 값을 물으면 secsgem이 이 콜백을 부릅니다. 현재 상태값을 돌려줍니다.
    def on_sv_value_request(self, svid, sv):
        if svid == cfg.SV_EQUIPMENT_STATE:
            return "Running" if self.running else "Stopped"
        if svid == cfg.SV_CHAMBER_PRESSURE:
            return self.state[cfg.DV_PRESSURE_MTORR]
        if svid == cfg.SV_RF_POWER:
            return self.state[cfg.DV_RF_POWER_W]
        if svid == cfg.SV_ACTIVE_ALARMS:
            return len(self.active_alarms)
        return sv.value

    # ---- Remote commands (S2F41) ----
    # secsgem이 S2F41을 받으면 on_rcmd_<명령>을 부르고, 끝나면 S2F42(HCACK=0)로 답합니다.
 
    def _on_rcmd_START(self):
        log.info("RCMD START received — resuming wafer processing")
        self.running = True

    def _on_rcmd_STOP(self):
        log.info("RCMD STOP received — pausing after current wafer")
        self.running = False
        
    # ---- Process programs (S7F19/S7F20) ----
    # secsgem은 장비 쪽 S7을 구현하지 않아서 직접 만듭니다.
    # Host가 S7F19를 보내면 PPID 목록을 S7F20으로 답합니다.
    def _on_s07f19(self, handler, message):
        del handler, message  # unused parameters
        log.info("S7F19 received — returning recipe list")
        return self.stream_function(7, 20)(list(self.process_programs.keys()))

    # ---- Process program request (S7F5/S7F6) ----
    # Host가 S7F5로 레시피 하나를 요청하면 (PPID, PPBODY)를 S7F6으로 답합니다.
    # 없는 PPID면 빈 리스트를 답합니다.
    def _on_s07f05(self, handler, message):
        del handler  # unused parameter
        function = self.settings.streams_functions.decode(message)
        ppid = function.get()
        if hasattr(ppid, "get"):
            ppid = ppid.get()
        # 터미널 입력은 대문자로 바뀌므로, 대소문자 구분 없이 찾습니다.
        match = next((k for k in self.process_programs if k.upper() == ppid.upper()), None)
        if match is None:
            log.warning("S7F5 received — unknown PPID: %s", ppid)
            return self.stream_function(7, 6)([])
        log.info("S7F5 received — returning %s", match)
        return self.stream_function(7, 6)({"PPID": match, "PPBODY": self.process_programs[match]})
    # ---- Process program download (S7F3/S7F4) ----
    # Host가 S7F3으로 레시피를 보내면 저장소에 넣고, S7F4 ACKC7로 답합니다.
    # ACKC7 0 = Accepted (저장 완료), 2 = Length error (PPID가 비어 있음).
    def _on_s07f03(self, handler, message):
        del handler  # unused parameter
        function = self.settings.streams_functions.decode(message)
        ppid = function.PPID.get()
        ppbody = function.PPBODY.get()
        if isinstance(ppbody, bytes):
            ppbody = ppbody.decode("ascii", errors="replace")
        if not ppid:
            log.warning("S7F3 received — empty PPID")
            return self.stream_function(7, 4)(self.settings.data_items.ACKC7.LENGTH_ERROR)
        # 터미널 입력은 대문자로 바뀌므로, 같은 이름이 대소문자만 다르게 있으면 교체합니다.
        match = next((k for k in self.process_programs if k.upper() == ppid.upper()), None)
        if match is not None and match != ppid:
            del self.process_programs[match]
        self.process_programs[ppid] = ppbody
        log.info("S7F3 received — %s %s", "updated" if match else "stored", ppid)
        return self.stream_function(7, 4)(self.settings.data_items.ACKC7.ACCEPTED)
    # ---- Process program delete (S7F17/S7F18) ----
    # Host가 S7F17로 PPID 목록을 보내면 저장소에서 지우고, S7F18 ACKC7로 답합니다.
    # 빈 목록이면 전부 삭제 (표준). ACKC7 0 = 전부 삭제, 4 = 없는 PPID가 있음 (있는 건 지움).
    def _on_s07f17(self, handler, message):
        del handler  # unused parameter
        function = self.settings.streams_functions.decode(message)
        raw = function.get() or []
        ppids = [p.get() if hasattr(p, "get") else p for p in raw]
        if not ppids:
            self.process_programs.clear()
            log.info("S7F17 received — deleted all recipes")
            return self.stream_function(7, 18)(self.settings.data_items.ACKC7.ACCEPTED)
        missing = []
        for ppid in ppids:
            match = next((k for k in self.process_programs if k.upper() == ppid.upper()), None)
            if match is None:
                missing.append(ppid)
            else:
                del self.process_programs[match]
        if missing:
            log.warning("S7F17 received — PPID not found: %s", ", ".join(missing))
            return self.stream_function(7, 18)(self.settings.data_items.ACKC7.PPID_NOT_FOUND)
        log.info("S7F17 received — deleted %s", ", ".join(ppids))
        return self.stream_function(7, 18)(self.settings.data_items.ACKC7.ACCEPTED)
    
    # ---- 시뮬레이션 ----
    def _on_host_disconnected(self, _data):
        """Reset communication + alarm state when the host goes away.

        secsgem never wires GemHandler.on_connection_closed to the protocol
        events, so without this the communication state stays COMMUNICATING
        and the next host select() fails with WrongSourceStateError (the
        host then waits in WAIT_CRA forever). Resetting here lets the next
        connection run the normal select -> S1F13/S1F14 cycle. Alarm states
        reset too, so a new host session starts from a clean alarm picture.
        """
        try:
            if self.communication_state.current.name == "COMMUNICATING":
                self.communication_state.communicationfail()
        except Exception:
            pass
        self.active_alarms.clear()
        for alarm in self.alarms.values():
            alarm.set = False
        log.warning("%s host disconnected — waiting for host to reconnect", self.tool)

    def process_wafer(self, n: int):
        self.state[cfg.DV_WAFER_ID] = f"{self.lot}-W{n:03d}"
        self.state[cfg.DV_RECIPE] = random.choice(list(self.process_programs.keys()))
        self.pressure_offset += self.pressure_drift_per_wafer
        pressure = random.gauss(30.0, 1.5) + self.pressure_offset
        self.state[cfg.DV_PRESSURE_MTORR] = round(pressure, 2)
        self.state[cfg.DV_RF_POWER_W] = int(random.gauss(1500, 40))

        log.debug("Wafer start  %s  recipe=%s", self.state[cfg.DV_WAFER_ID], self.state[cfg.DV_RECIPE])
        self.trigger_collection_events([cfg.CE_WAFER_START])
        time.sleep(random.uniform(1.5, 3.0))  # 공정 시간 (축약)

        # 약 20% 확률로 알람 발생 -> 잠시 후 해제 (복구 시간 = MTTR 계산용)
        # Alarm occurs -> clears after a while (the clear time feeds MTTR).
        # ETCH-04: once the drift passes the limit, PRESSURE_HIGH fires because of it.
        drift_alarm = self.pressure_offset >= 4.0
        if drift_alarm or random.random() < self.alarm_probability:
            if drift_alarm:
                alid = 1001  # PRESSURE_HIGH, caused by the pressure drift
            elif self.alarm_weights:
                alids = list(cfg.ALARMS)
                weights = [self.alarm_weights.get(a, 1) for a in alids]
                alid = random.choices(alids, weights=weights)[0]
            else:
                alid = random.choice(list(cfg.ALARMS))
            log.warning("ALARM SET   %s %s", alid, cfg.ALARMS[alid][0])
            self.set_alarm(alid)
            self.active_alarms.add(alid)
            time.sleep(random.uniform(2, 6))
            self.clear_alarm(alid)
            self.active_alarms.discard(alid)
            log.debug("ALARM CLEAR %s", alid)
            if drift_alarm:
                # Maintenance after the drift alarm: pressure baseline back to normal.
                self.pressure_offset = 0.0
                log.info("Pressure drift reset after PRESSURE_HIGH (maintenance)")

        self.trigger_collection_events([cfg.CE_WAFER_END])
        log.debug("Wafer end    %s", self.state[cfg.DV_WAFER_ID])


def main():
    parser = argparse.ArgumentParser(description="FabLink virtual Etch equipment")
    parser.add_argument("--tool", default="ETCH-01", choices=list(cfg.TOOLS),
                        help="Tool name (default: ETCH-01)")
    parser.add_argument("--port", type=int, default=None,
                        help="HSMS port (default: the tool's port in config.py)")
    parser.add_argument("--sml", action="store_true",
                        help="Print raw SECS messages (SML) too")
    args = parser.parse_args()

    tool = args.tool
    port = args.port if args.port is not None else cfg.TOOLS[tool]["port"]

    global log
    log = setup_logging("equipment", f"equipment-{tool}.log")
    setup_sml_logging(f"sml-{tool}.log")

    # secsgem binds its server socket inside a thread, so a failed bind
    # (port already in use) would still print "listening" below and then
    # silently accept nothing. Probe the port first and fail loudly.
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        probe.bind((cfg.HOST_ADDRESS, port))
    except OSError as exc:
        log.error("Cannot listen on %s:%s — %s", cfg.HOST_ADDRESS, port, exc)
        log.error("Another process already uses port %s (on macOS, port 5000 is "
                  "often the AirPlay Receiver / ControlCenter). Find it with "
                  "`lsof -i :%s`, stop it, or change this tool's port in config.py.",
                  port, port)
        sys.exit(1)
    probe.close()

    settings = secsgem.hsms.HsmsSettings(
        address=cfg.HOST_ADDRESS,
        port=port,
        connect_mode=secsgem.hsms.HsmsConnectMode.PASSIVE,
        device_type=secsgem.common.DeviceType.EQUIPMENT,
    )
    equipment = EtchToolSimulator(settings, tool)
    equipment.enable()
    log.info("%s listening on %s:%s (chamber %s) — waiting for host...",
             tool, cfg.HOST_ADDRESS, port, cfg.TOOLS[tool]["chamber"])

    try:
        equipment.waitfor_communicating()
        log.info("Host connected (COMMUNICATING). Starting wafer processing.")
        time.sleep(2)  # Host가 이벤트 구독을 마칠 시간
        n = 1
        while True:
            if equipment.running:
                equipment.process_wafer(n)
                n += 1
                time.sleep(1)
            else:
                # STOP 상태: START 명령이 올 때까지 대기
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        equipment.disable()


if __name__ == "__main__":
    main()