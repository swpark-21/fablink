"""FabLink 공통 설정: 장비가 보고하는 ID 정의 (장비와 Host가 같은 표를 공유)."""

HOST_ADDRESS = "127.0.0.1"
DB_PATH = "data/fablink.db"

# --- Tools: 이름 -> (HSMS 포트, 챔버, Lot) ---
# 장비 1대당 포트 1개. Host는 4개 포트에 각각 접속합니다.
TOOLS = {
    "ETCH-01": {"port": 5010, "chamber": "PM1", "lot": "LOT01"},
    "ETCH-02": {"port": 5001, "chamber": "PM2", "lot": "LOT02"},
    "ETCH-03": {"port": 5002, "chamber": "PM3", "lot": "LOT03"},
    "ETCH-04": {"port": 5003, "chamber": "PM4", "lot": "LOT04"},
}

# --- Data Values (DVID) : 이벤트 보고서에 실려 오는 값 ---
DV_WAFER_ID = 2001
DV_CHAMBER = 2002
DV_RECIPE = 2003
DV_PRESSURE_MTORR = 2004
DV_RF_POWER_W = 2005

# --- Collection Events (CEID) ---
CE_WAFER_START = 100
CE_WAFER_END = 101

# --- Status Variables (SVID) : S1F3/S1F4로 조회하는 현재 상태값 ---
SV_EQUIPMENT_STATE = 101
SV_CHAMBER_PRESSURE = 102
SV_RF_POWER = 103
SV_ACTIVE_ALARMS = 104

# SVID -> (이름, 단위) — Host가 STATUS를 칠 때 이 순서대로 물어봅니다.
SV_NAMES = {
    SV_EQUIPMENT_STATE: ("EquipmentState", ""),
    SV_CHAMBER_PRESSURE: ("ChamberPressure", "mTorr"),
    SV_RF_POWER: ("RFPower", "W"),
    SV_ACTIVE_ALARMS: ("ActiveAlarms", ""),
}

# --- Remote Commands (S2F41 RCMD) + 완료 이벤트 (CEID) ---
CE_CMD_START_COMPLETE = 201
CE_CMD_STOP_COMPLETE = 202

REMOTE_COMMANDS = ["START", "STOP"]

# --- HCACK: S2F42 응답 코드 (0이면 수락) ---
HCACK_TEXT = {
    0: "Accepted",
    1: "Invalid command",
    2: "Cannot perform now",
    3: "Parameter error",
    4: "Will complete later",
    5: "Already in desired state",
    6: "No such object",
}

# --- Alarms : ALID -> (이름, 설명, ALCD 카테고리, CE_ON, CE_OFF) ---
# ALCD 카테고리: 1=Personal safety, 2=Equipment safety, 4=Parameter control warning,
#                8=Parameter control error, 16=Irrecoverable error, 32=Equipment status warning
ALARMS = {
    1001: ("PRESSURE_HIGH", "Chamber pressure exceeded upper limit", 8, 301, 302),
    1002: ("RF_REFLECTED_HIGH", "RF reflected power too high", 8, 303, 304),
    1003: ("HE_BACKSIDE_LEAK", "ESC helium backside flow out of range", 4, 305, 306),
    1004: ("ROBOT_HANDOFF_FAIL", "Wafer handoff failed at transfer chamber", 16, 307, 308),
    1005: ("THROTTLE_VALVE_TIMEOUT", "Throttle valve did not reach position", 32, 309, 310),
}