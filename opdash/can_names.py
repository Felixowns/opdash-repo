"""Plain-English descriptions for CAN messages and signals.

DBC files from opendbc (https://github.com/commaai/opendbc) use the manufacturer's internal
codes. Hyundai/Kia names are built from the sending module (EMS = engine computer, CLU =
instrument cluster, ...) plus abbreviations. This module explains them:

1. CM_ comments from the DBC itself, when it has them (passed in as `comment`)
2. a curated table of signals worth knowing about
3. a word-by-word expansion of the abbreviation as a fallback
"""
from __future__ import annotations

import re

# ---------------------------------------------------------------- modules (message prefixes)
MODULES = [
    # longest prefix first wins
    ("EngFrzFrm", "Engine OBD freeze frame (standard OBD-II PIDs)"),
    ("EMS_H", "Engine computer (hybrid / start-stop)"),
    ("EMS", "Engine computer (EMS)"),
    ("TCU", "Transmission computer (TCU)"),
    ("LVR", "Gear selector lever"),
    ("CLU", "Instrument cluster"),
    ("CGW_USM", "Body gateway: user settings"),
    ("CGW", "Body gateway (doors, lights, wipers, belts)"),
    ("GW_", "Gateway"),
    ("BAT", "12 V battery sensor"),
    ("DATC", "Climate control (dual auto)"),
    ("FATC", "Climate control (full auto)"),
    ("TMU", "Telematics unit"),
    ("HU_", "Head unit (infotainment)"),
    ("TPMS", "Tire pressure monitor"),
    ("WHL_SPD", "Wheel speed sensors"),
    ("WHL_PUL", "Wheel speed pulse counters"),
    ("ESP", "Stability control (ESP)"),
    ("TCS", "Traction / ABS control"),
    ("VSM", "Vehicle stability management"),
    ("SAS", "Steering angle sensor"),
    ("MDPS", "Electric power steering"),
    ("EPB", "Electronic parking brake"),
    ("ACU", "Airbag control unit"),
    ("ODS", "Occupant detection (passenger seat)"),
    ("SCC", "Smart cruise control (radar)"),
    ("FCA", "Forward collision avoidance"),
    ("LKAS", "Lane keeping camera"),
    ("LFAHDA", "Lane following / highway assist"),
    ("LCA", "Blind spot / lane change assist"),
    ("PAS", "Parking sensors"),
    ("SPAS", "Smart parking assist"),
    ("AFLS", "Adaptive headlights"),
    ("ECS", "Electronic suspension"),
    ("EVP", "Electric vacuum pump (brakes)"),
    ("FPCM", "Fuel pump control"),
    ("MDPS", "Electric power steering"),
    ("ABS", "Anti-lock brakes"),
    ("SNV", "Night vision"),
    ("RADAR_TRACK", "LF radar: tracked object (bus 1)"),
    ("RADAR_DET", "LF radar: raw detection (bus 1)"),
    ("RADAR_UNK", "? LF radar: unknown layout"),
    ("RADAR", "Radar"),
]

# ---------------------------------------------------------------- curated signals
SIGNALS = {
    # engine
    "EMS11/N": "Engine RPM",
    "EMS11/VS": "Vehicle speed (engine computer)",
    "EMS11/TQI": "Engine torque, indicated (% of max)",
    "EMS11/TQI_ACOR": "Engine torque after corrections (%)",
    "EMS11/TQFR": "Engine friction torque (%)",
    "EMS11/SWI_IGK": "Ignition on",
    "EMS11/RLY_AC": "A/C compressor relay",
    "EMS12/TEMP_ENG": "Engine coolant temperature",
    "EMS12/TPS": "Throttle plate position",
    "EMS12/PV_AV_CAN": "Accelerator pedal position",
    "EMS12/BRAKE_ACT": "Brake pedal pressed (engine computer)",
    "EMS12/ENG_VOL": "Engine displacement",
    "EMS12/TQ_STND": "Engine torque, standard (Nm)",
    "EMS12/CONF_MIL_FMY": "Check-engine (MIL) configuration",
    "EMS14/VB": "Battery voltage (engine computer)",
    "EMS14/TEMP_FUEL": "Fuel temperature",
    "EMS14/AMP_CAN": "Barometric (ambient) pressure",
    "EMS14/L_MIL": "Check-engine light (MIL)",
    "EMS14/BAT_Alt_FR_Duty": "Alternator field duty (charging effort)",
    "EMS14/IMMO_LAMP_STAT": "Immobilizer lamp",
    "EMS15/IntAirTemp": "Intake air temperature",
    "EMS15/FA_PV_CAN": "Accelerator pedal (filtered)",
    "EMS16/ENG_STAT": "Engine state (stopped / cranking / running)",
    "EMS16/SOAK_TIME": "Engine-off soak time before this start",
    "EMS16/GLOW_STAT": "Glow plug state",
    "EMS16/TQI_TARGET": "Engine torque target (%)",
    "EMS16/PRE_FUEL_CUT_IN": "Fuel cut active (coasting)",
    "EMS19/CR_Ems_EngOilTemp": "Engine oil temperature",
    "EMS19/CF_Ems_ModeledAmbTemp": "Ambient temperature (engine model)",
    "EMS19/CR_Ems_BstPre": "Turbo boost pressure",
    "EMS19/BAT_LAMP_STAT": "Battery / charging warning lamp",
    "EMS20/FCO": "Fuel consumed (injector counter)",
    "EMS20/CF_Ems_PumpTPres": "Fuel pump pressure",
    "EMS_H12/CF_Ems_OilChg": "Oil change reminder",
    "EMS_H12/CF_Ems_IsgStat": "Idle stop & go state",
    "EMS_H12/R_NEngIdlTgC": "Target idle RPM",
    "FPCM11/CR_Fpcm_LPActPre": "Low-pressure fuel pump pressure",
    # OBD freeze frame
    "EngFrzFrm11/PID_04h": "OBD: calculated engine load",
    "EngFrzFrm11/PID_05h": "OBD: coolant temperature",
    "EngFrzFrm11/PID_0Ch": "OBD: engine RPM",
    "EngFrzFrm11/PID_0Dh": "OBD: vehicle speed",
    "EngFrzFrm11/PID_11h": "OBD: throttle position",
    "EngFrzFrm11/PID_03h": "OBD: fuel system status",
    "EngFrzFrm12/PID_06h": "OBD: short-term fuel trim, bank 1",
    "EngFrzFrm12/PID_07h": "OBD: long-term fuel trim, bank 1",
    "EngFrzFrm12/PID_08h": "OBD: short-term fuel trim, bank 2",
    "EngFrzFrm12/PID_09h": "OBD: long-term fuel trim, bank 2",
    "EngFrzFrm12/PID_0Bh": "OBD: intake manifold pressure",
    "EngFrzFrm12/PID_23h": "OBD: fuel rail pressure",
    # transmission
    "TCU11/TEMP_AT": "Transmission fluid temperature",
    "TCU11/G_SEL_DISP": "Gear selector shown (P/R/N/D)",
    "TCU11/N_TC": "Torque converter (turbine) RPM",
    "TCU11/GEAR_TYPE": "Transmission type",
    "TCU12/CUR_GR": "Current gear",
    "TCU12/VS_TCU": "Vehicle speed (transmission)",
    "TCU12/FUEL_CUT_TCU": "Fuel cut requested during shift",
    "TCU13/CF_Tcu_TarGr": "Target gear",
    "TCU13/SLOPE_TCU": "Road slope estimate",
    "TCU13/CF_Tcu_ShfPatt": "Shift pattern (eco/normal/sport)",
    # cluster
    "CLU11/CF_Clu_Vanz": "Speedometer speed",
    "CLU11/CF_Clu_CruiseSwState": "Cruise control button pressed",
    "CLU11/CF_Clu_CruiseSwMain": "Cruise main switch",
    "CLU11/CF_Clu_SPEED_UNIT": "Speed unit (km/h or mph)",
    "CLU11/CF_Clu_RheostatLevel": "Dash brightness",
    "CLU12/CF_Clu_Odometer": "Odometer",
    "CLU13/CF_Clu_FuelDispLvl": "Fuel level (gauge)",
    "CLU13/CF_Clu_DTE": "Distance to empty",
    "CLU13/CF_Clu_LowfuelWarn": "Low fuel warning",
    "CLU13/CF_Clu_AvgFCI": "Average fuel economy (integer part)",
    "CLU13/CF_Clu_AvgFCU": "Average fuel economy unit",
    "CLU13/CF_Clu_DrivingModeSwi": "Drive mode switch",
    "CLU13/CF_Clu_LdwsLkasSW": "Lane assist button",
    "CLU15/CF_Clu_VehicleSpeed": "Vehicle speed (cluster)",
    # battery sensor
    "BAT11/BAT_SNSR_V": "Battery voltage",
    "BAT11/BAT_SNSR_I": "Battery current (+ charging, − draining)",
    "BAT11/BAT_SNSR_Temp": "Battery temperature",
    "BAT11/BAT_SOC": "Battery state of charge",
    "BAT11/BAT_SOH": "Battery state of health",
    "BAT11/BAT_SOF": "Battery state of function (min. cranking voltage)",
    "BAT11/BAT_SNSR_Error": "Battery sensor error",
    # climate
    "DATC11/CR_Datc_OutTempC": "Outside temperature (°C)",
    "DATC11/CR_Datc_OutTempF": "Outside temperature (°F)",
    "DATC11/CF_Datc_IncarTemp": "Cabin temperature",
    "DATC12/CR_Datc_DrTempDispC": "Driver set temperature (°C)",
    "DATC12/CR_Datc_DrTempDispF": "Driver set temperature (°F)",
    "DATC12/CR_Datc_PsTempDispC": "Passenger set temperature (°C)",
    "DATC12/CR_Datc_PsTempDispF": "Passenger set temperature (°F)",
    "DATC13/CF_Datc_AcDisp": "A/C on",
    "DATC13/CF_Datc_AutoDisp": "Climate AUTO mode",
    "CGW3/C_MirOutTempSns": "Outside temperature (mirror sensor)",
    # tires & wheels
    "TPMS11/PRESSURE_FL": "Tire pressure, front left",
    "TPMS11/PRESSURE_FR": "Tire pressure, front right",
    "TPMS11/PRESSURE_RL": "Tire pressure, rear left",
    "TPMS11/PRESSURE_RR": "Tire pressure, rear right",
    "TPMS11/TPMS_W_LAMP": "Low tire pressure warning lamp",
    "TPMS11/UNIT": "Tire pressure unit",
    "WHL_SPD11/WHL_SPD_FL": "Wheel speed, front left",
    "WHL_SPD11/WHL_SPD_FR": "Wheel speed, front right",
    "WHL_SPD11/WHL_SPD_RL": "Wheel speed, rear left",
    "WHL_SPD11/WHL_SPD_RR": "Wheel speed, rear right",
    # chassis
    "ESP12/LAT_ACCEL": "Lateral acceleration",
    "ESP12/LONG_ACCEL": "Longitudinal acceleration",
    "ESP12/YAW_RATE": "Yaw rate",
    "ESP12/CYL_PRES": "Brake master cylinder pressure",
    "SAS11/SAS_Angle": "Steering wheel angle",
    "SAS11/SAS_Speed": "Steering wheel turning speed",
    "TCS15/ABS_W_LAMP": "ABS warning lamp",
    "TCS15/TCS_LAMP": "Traction control lamp",
    "TCS15/TCS_OFF_LAMP": "Traction control OFF lamp",
    "TCS15/EBD_W_LAMP": "Brake distribution warning lamp",
    "TCS13/ACCEnable": "Cruise allowed by brake system",
    "EPB11/EPB_STATUS": "Parking brake status",
    "EPB11/EPB_SWITCH": "Parking brake switch",
    "ACU14/CF_SWL_Ind": "Seatbelt warning light",
    # body (gateway)
    "CGW1/CF_Gway_DrvDrSw": "Driver door open",
    "CGW1/CF_Gway_AstDrSw": "Passenger door open",
    "CGW2/CF_Gway_RLDrSw": "Rear-left door open",
    "CGW2/CF_Gway_RRDrSw": "Rear-right door open",
    "CGW1/CF_Gway_TrunkTgSw": "Trunk open",
    "CGW1/CF_Gway_HoodSw": "Hood open",
    "CGW1/CF_Gway_DrvSeatBeltSw": "Driver seatbelt buckled",
    "CGW1/CF_Gway_AstSeatBeltSw": "Passenger seatbelt buckled",
    "CGW1/CF_Gway_TurnSigLh": "Left turn signal lamp",
    "CGW1/CF_Gway_TurnSigRh": "Right turn signal lamp",
    "CGW1/CF_Gway_TSigLHSw": "Left turn signal stalk",
    "CGW1/CF_Gway_TSigRHSw": "Right turn signal stalk",
    "CGW1/CF_Gway_HazardSw": "Hazard switch",
    "CGW1/CF_Gway_HeadLampLow": "Low beams on",
    "CGW1/CF_Gway_HeadLampHigh": "High beams on",
    "CGW1/CF_Gway_LightSwState": "Headlight switch position",
    "CGW1/CF_Gway_ParkBrakeSw": "Parking brake switch",
    "CGW1/CF_Gway_IGNSw": "Ignition switch position",
    "CGW1/CF_Gway_WiperLowSw": "Wipers low",
    "CGW1/CF_Gway_WiperHighSw": "Wipers high",
    "CGW1/CF_Gway_WiperIntSw": "Wipers intermittent",
    "CGW1/CF_Gway_WiperAutoSw": "Wipers auto",
    "CGW1/CF_Gway_RainSnsState": "Rain sensor state",
    "CGW1/C_SunRoofOpenState": "Sunroof open",
    "CGW1/CF_Gway_StarterRlyState": "Starter relay",
    "CGW2/CF_Gway_BrakeFluidSw": "Brake fluid low",
    "CGW2/CF_Gway_KeyBATDischargeWarn": "Key fob battery low",
    "CGW4/CF_Gway_DrvWdwStat": "Driver window open",
    "CGW4/CF_Gway_AstWdwStat": "Passenger window open",
    "CGW4/CF_Gway_RLWdwState": "Rear-left window open",
    "CGW4/CF_Gway_RRWdwState": "Rear-right window open",
    "CGW4/CF_Gway_StrgWhlHeatedState": "Heated steering wheel",
    "CGW4/CF_Gway_RLSeatBeltInd": "Rear-left seatbelt",
    "CGW4/CF_Gway_RRSeatBeltInd": "Rear-right seatbelt",
    "CGW4/CF_Gway_RCSeatBeltInd": "Rear-center seatbelt",
    # driver assistance (stock)
    "SCC11/ACC_ObjDist": "Radar: distance to lead car",
    "SCC11/ACC_ObjRelSpd": "Radar: lead car relative speed",
    "SCC11/ACC_ObjLatPos": "Radar: lead car lateral position",
    "SCC11/ACC_ObjStatus": "Radar: lead car detected",
    "SCC12/ACCMode": "Smart cruise mode",
    "LKAS11/CF_Lkas_FcwCollisionWarning": "Forward collision warning",
    "LCA11/CF_Lca_IndLeft": "Blind spot indicator, left",
    "LCA11/CF_Lca_IndRight": "Blind spot indicator, right",
}

# ---------------------------------------------------------------- abbreviation expansion
WORDS = {
    "Drv": "driver", "Ast": "passenger", "Dr": "door", "Sw": "switch", "SW": "switch", "Wdw": "window",
    "Ind": "indicator", "Lp": "lamp", "LAMP": "lamp", "Lamp": "lamp", "Stat": "status", "STAT": "status",
    "State": "state", "Temp": "temperature", "TEMP": "temperature", "Out": "outside", "Incar": "cabin",
    "Avg": "average", "Disp": "display", "Lvl": "level", "Warn": "warning", "W": "warning", "Req": "request",
    "Act": "active", "ACT": "active", "Sns": "sensor", "Snsr": "sensor", "SNSR": "sensor", "Rly": "relay",
    "Tq": "torque", "TQ": "torque", "TQI": "torque", "Spd": "speed", "SPD": "speed", "Vanz": "speed",
    "Gr": "gear", "GR": "gear", "Pres": "pressure", "PRES": "pressure", "Pre": "pressure", "Bst": "boost",
    "Eng": "engine", "ENG": "engine", "Bat": "battery", "BAT": "battery", "Fuel": "fuel", "FUEL": "fuel",
    "Clu": "cluster", "Gway": "gateway", "Ems": "engine", "Tcu": "transmission", "Datc": "climate",
    "Fatc": "climate", "Mdps": "steering", "Esc": "stability", "Lkas": "lane-keep", "Lca": "blind-spot",
    "Fcw": "forward-collision", "Aeb": "emergency-brake", "AEB": "emergency-brake",
    "Head": "head", "Tail": "tail", "Fog": "fog", "Frt": "front", "Rr": "rear", "Rear": "rear",
    "Lh": "left", "LH": "left", "Rh": "right", "RH": "right", "FL": "front-left", "FR": "front-right",
    "RL": "rear-left", "RR": "rear-right", "RC": "rear-center", "Seat": "seat", "Belt": "belt",
    "Wiper": "wiper", "Hood": "hood", "Trunk": "trunk", "Tg": "tailgate", "Key": "key", "Lock": "lock",
    "Unlock": "unlock", "Ign": "ignition", "IGN": "ignition", "Alive": "alive", "Cnt": "counter",
    "Chksum": "checksum", "ChkSum": "checksum", "Checksum": "checksum", "Counter": "counter",
    "Fail": "failure", "Flt": "fault", "Err": "error", "Diag": "diagnostic", "DIAG": "diagnostic",
    "Opt": "option", "Option": "option", "Set": "setting", "Cmd": "command", "Max": "max", "Min": "min",
    "Cur": "current", "CUR": "current", "Tgt": "target", "Tar": "target", "Oil": "oil", "Air": "air",
    "Int": "intake", "Amb": "ambient", "Heated": "heated", "Strg": "steering", "Whl": "wheel",
    "Sun": "sun", "Roof": "roof", "Open": "open", "Rain": "rain", "Light": "light", "High": "high",
    "Low": "low", "Hazard": "hazard", "Sig": "signal", "TSig": "turn signal", "Turn": "turn",
    "HL": "headlamp", "Isg": "idle-stop", "ISG": "idle-stop", "Occ": "occupant", "Aqs": "air quality",
    "Cruise": "cruise", "Inhib": "inhibit", "Inh": "inhibit", "Def": "defect", "Rly": "relay",
    "Mode": "mode", "Ctrl": "control", "Ctr": "control", "Eco": "eco", "Blink": "blink",
}
_SPLIT = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_PREFIX = {"CF": "", "CR": "", "C": ""}


def module_of(msg: str) -> str | None:
    for prefix, desc in MODULES:
        if msg.startswith(prefix):
            return desc
    return None


def _expand(sig: str) -> str | None:
    parts = [p for chunk in sig.split("_") for p in (_SPLIT.findall(chunk) or [chunk])]
    if parts and parts[0] in _PREFIX:
        parts = parts[1:]
    # drop the module tag that repeats the message name (CF_Gway_..., CF_Clu_...)
    if parts and parts[0] in ("Gway", "Clu", "Ems", "Tcu", "Datc", "Fatc", "Mdps", "Esc", "Lkas", "Lca"):
        parts = parts[1:]
    words, known = [], 0
    for p in parts:
        w = WORDS.get(p) or WORDS.get(p.capitalize())
        if not w and p.isupper() and len(p) > 3 and p.isalpha():
            w = p.lower()
            known += 1
            words.append(w)
        else:
            words.append(p)
    if not words or known == 0:
        return None
    text = " ".join(words)
    return text[0].upper() + text[1:]


def describe(msg: str, sig: str | None = None, comment: str | None = None) -> str | None:
    if sig is None:
        return module_of(msg)
    if comment:
        return comment
    if msg.startswith("0x"):
        return None
    return SIGNALS.get(f"{msg}/{sig}") or _expand(sig)
