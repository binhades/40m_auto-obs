import json
import re
from pathlib import Path
from datetime import datetime

# Gain limits live with the hardware layer (roach_tools) - single source of truth.
from roach_tools import RF_GAIN_MIN_DB, RF_GAIN_MAX_DB

# --- VERSION CONTROL ---
UTILS_VERSION = "v0.3.15 (queue file + task uid)"
DATA_VERSION = "v0.2.1"  # v0.2.1: optional "trigger_only" field (None backend); v0.2.0: rfgain/dgain

# --- 1. GLOBAL PATHS ---
USER_HOME = Path.home()
SCHEDULE_DIR = USER_HOME / "schedule"
LOG_DIR = USER_HOME / "log"
SCRIPT_DIR = USER_HOME / "scripts"

# Script Locations
DRIVER_SCRIPT = USER_HOME / "observe/run_auto_obs.py"
WORKER_SCRIPT = SCRIPT_DIR / "run_data_recorder.sh"

# Log Files
ACTIVE_DRIVER_LOG = LOG_DIR / "active_driver_session.log"
# Live task queue: written by the GUI, watched by the driver engine.
QUEUE_FILE = SCHEDULE_DIR / ".active_queue.json"

SCHEDULE_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR.mkdir(parents=True, exist_ok=True)

# --- 2. HARDWARE DEFINITIONS ---
ACTIVE_ANTENNAS = ["CA01", "CA02", "CA03", "CA04"]
FUTURE_ANTENNAS = ["CA05", "CA06", "CA07"]
BACKEND_TYPES = ["spec", "psr", "bb"]

ANTENNA_HOST_MAP = {
    "CA01": "a01", "CA02": "a01",
    "CA03": "a02", "CA04": "a02"
}

ROACH_HOST_MAP = {
    "CA01": "r2170", "CA02": "r2171",
    "CA03": "r2172", "CA04": "r2173"
}

FPGA_CLK = 250000000 

# --- 3. VALIDATION RULES ---
VALID_MODES = ["Tracking", "Cross-Scan", "Drift-Scan", "OTF", "Position", "Test"]
VALID_RECEIVERS = ["A19", "L-Band", "W-Band"] 
VALID_SPEC_MODES = ["F", "W,N"]
VALID_SPEC_INTEG = ["0.1s", "1.0s"]
VALID_PSR_MODES = ["2-Pols", "Stokes"]
VALID_PSR_INTEG = ["50us", "100us", "200us"]

# --- 4. REGEX PATTERNS & SCHEMA ENFORCEMENT ---
RA_PATTERN = re.compile(r'^\d{1,2}:\d{1,2}:\d{1,2}(\.\d{1,3})?$')
DEC_PATTERN = re.compile(r'^[+-]?\d{1,2}:\d{1,2}:\d{1,2}(\.\d{1,3})?$')
# NEW: Strict duration pattern requiring digits followed by exactly one s, m, or h
DURATION_PATTERN = re.compile(r'^\d+[smh]$')
# Free-text fields are whitelisted (v0.2.x hardening): they end up on worker
# command lines and, for source, in a FITS filename. '+' must be allowed in
# source (pulsar designations: B0950+08); project_id/observer additionally
# allow ':'. This is belt-and-braces on top of the driver's shlex.quote —
# content that can't hurt even if quoting ever regresses.
ID_PATTERN = re.compile(r'^[A-Za-z0-9._:+-]{1,64}$')
SOURCE_PATTERN = re.compile(r'^[A-Za-z0-9._+-]{1,64}$')
# project_id is not free text: Core Array project code = 2 uppercase letters
# + year 2020..2039 + '_' + 2-digit serial (e.g. CA2026_09). Matches every
# id in the live queue as of 2026-09-15; free-form ids (P001, FRB2024,
# N2025_6) are rejected.
PROJECT_ID_PATTERN = re.compile(r'^[A-Z]{2}20[2-3][0-9]_[0-9]{2}$')

REQUIRED_FIELDS = [
    "project_id", "observer", "source", "ra", "dec",
    "receiver", "mode", "start_time_cst", "duration", "antennas",
    "rfgain"
]

ALLOWED_FIELDS = [
    "project_id", "observer", "source", "ra", "dec",
    "receiver", "mode", "start_time_cst", "duration", "antennas",
    "baseband_enabled", "spec_enabled", "psr_enabled",
    "spec_mode", "spec_integ", "psr_mode", "psr_integ",
    "cal_on", "cal_off",
    "rfgain", "dgain", "trigger_only"
]

# --- 5. SHARED LOGIC ---
def get_major_minor(version_str):
    clean = version_str.lstrip('v')
    parts = clean.split('.')
    if len(parts) >= 2: return f"{parts[0]}.{parts[1]}"
    return clean

def parse_duration(dur_str):
    dur_str = str(dur_str)
    val = int(dur_str[:-1])
    if dur_str.endswith('m'): val *= 60
    elif dur_str.endswith('h'): val *= 3600
    return val

def uid_for(task):
    """Stable task identity from (start_time, source): '20260907120000_B0950+08'.
    Deterministic, so GUI and driver derive identical uids independently.
    Callers that build a uid set for a task list apply the '-2'/'-3' dedupe suffix
    themselves (order-dependent, so it lives with the list, not the task)."""
    digits = re.sub(r"\D", "", str(task.get("start_time_cst", "")))
    src = re.sub(r"[^A-Za-z0-9_.+-]", "", str(task.get("source", "")))
    return f"{digits}_{src}"

def uid_map(tasks):
    """uid -> task list index, with '-2'/'-3' suffixes on duplicate
    (start_time, source) pairs, ordered by list position."""
    seen = {}
    out = {}
    for i, task in enumerate(tasks):
        base = uid_for(task)
        seen[base] = seen.get(base, 0) + 1
        out[base if seen[base] == 1 else f"{base}-{seen[base]}"] = i
    return out

def verify_schedule(data, check_past=True):
    warnings = []
    errors = {} 

    def add_error(idx, msg):
        if idx not in errors: errors[idx] = []
        errors[idx].append(msg)

    try:
        if "version" not in data: 
            add_error('global', "Missing 'version' field.")
            return False, errors
            
        file_ver = data["version"]
        if get_major_minor(DATA_VERSION) != get_major_minor(file_ver):
            add_error('global', f"Version Mismatch! Expected {get_major_minor(DATA_VERSION)}.x, got {file_ver}")
            return False, errors

        if "schedule" not in data:
            add_error('global', "Missing 'schedule' array.")
            return False, errors
        
        validated_tasks = []
        
        for idx, task in enumerate(data["schedule"]):
            
            # --- 1. DATA SANITIZATION ---
            for field in ["project_id", "observer", "source", "ra", "dec", "receiver", "mode", "start_time_cst"]:
                if field in task and isinstance(task[field], str):
                    task[field] = task[field].strip()
                    
            # Handle duration separately as it could be submitted as an int
            if "duration" in task:
                task["duration"] = str(task["duration"]).strip()
            
            # --- 2. STRICT SCHEMA ENFORCEMENT ---
            unexpected_keys = [key for key in task.keys() if key not in ALLOWED_FIELDS]
            if unexpected_keys:
                add_error(idx, f"Unexpected keys found: {', '.join(unexpected_keys)}.")

            # --- 3. REQUIRED FIELDS CHECK ---
            for field in REQUIRED_FIELDS:
                if field not in task or str(task[field]) == "":
                    add_error(idx, f"Missing '{field}'.")
            
            if idx in errors: continue 

            # --- 4. STRICT VALUE CHECKING ---
            # Source name becomes a FITS filename on the workers; whitespace breaks
            # filename parsing downstream. These three free-text fields also land
            # on worker command lines — whitelist them (v0.2.x hardening; the
            # driver additionally shlex.quotes everything).
            for field, pattern in (("project_id", PROJECT_ID_PATTERN),
                                   ("observer", ID_PATTERN),
                                   ("source", SOURCE_PATTERN)):
                if not isinstance(task[field], str) or not pattern.match(task[field]):
                    if pattern is PROJECT_ID_PATTERN:
                        add_error(idx, f"Invalid {field} '{task[field]}'. Must match "
                                       f"{pattern.pattern} (e.g. CA2026_01).")
                    else:
                        add_error(idx, f"Invalid {field} '{task[field]}'. Must match "
                                       f"{pattern.pattern} (letters/digits/. _ + -"
                                       f"{', :' if pattern is ID_PATTERN else ''}, max 64).")

            if task["mode"] not in VALID_MODES:
                add_error(idx, f"Invalid mode '{task['mode']}'. Allowed: {', '.join(VALID_MODES)}")
                
            if task["receiver"] not in VALID_RECEIVERS:
                add_error(idx, f"Invalid receiver '{task['receiver']}'. Allowed: {', '.join(VALID_RECEIVERS)}")

            # --- 5. PATTERN CHECKING ---
            if not RA_PATTERN.match(task["ra"]):
                add_error(idx, f"Invalid RA format '{task['ra']}'. Max 3 decimal digits.")
            
            if not DEC_PATTERN.match(task["dec"]):
                add_error(idx, f"Invalid DEC format '{task['dec']}'. Max 3 decimal digits.")

            if not task["antennas"]: 
                add_error(idx, "Antenna list empty.")
            else:
                for ant in task["antennas"]:
                    if ant not in ACTIVE_ANTENNAS: add_error(idx, f"Invalid Antenna {ant}.")

            # --- 6. BACKEND VALIDATION ---
            bb_en = task.get("baseband_enabled", False)
            spec_en = task.get("spec_enabled", False)
            psr_en = task.get("psr_enabled", False)
            trig_en = task.get("trigger_only", False)

            if "trigger_only" in task and not isinstance(task["trigger_only"], bool):
                add_error(idx, "'trigger_only' must be a boolean.")
                trig_en = False

            if trig_en:
                if bb_en or spec_en or psr_en:
                    add_error(idx, "Trigger-only is exclusive (no other backend).")
            elif bb_en:
                if spec_en or psr_en: add_error(idx, "Baseband is exclusive.")
            else:
                if not spec_en and not psr_en: add_error(idx, "No backend enabled.")

            if spec_en:
                if "spec_mode" not in task: add_error(idx, "Missing 'spec_mode'.")
                elif task["spec_mode"] not in VALID_SPEC_MODES: add_error(idx, "Invalid Spec Mode.")
                if "spec_integ" not in task: add_error(idx, "Missing 'spec_integ'.")
                elif task["spec_integ"] not in VALID_SPEC_INTEG: add_error(idx, "Invalid Spec Integ.")
            
            if psr_en:
                if "psr_mode" not in task: add_error(idx, "Missing 'psr_mode'.")
                elif task["psr_mode"] not in VALID_PSR_MODES: add_error(idx, "Invalid PSR Mode.")
                if "psr_integ" not in task: add_error(idx, "Missing 'psr_integ'.")
                elif task["psr_integ"] not in VALID_PSR_INTEG: add_error(idx, "Invalid PSR Integ.")

            # --- 6b. GAIN VALIDATION ---
            # rfgain is in REQUIRED_FIELDS, but the required-check stringifies, so a
            # JSON null slips past it - re-check None here.
            rfg = task.get("rfgain")
            if rfg is None:
                add_error(idx, "Missing 'rfgain'.")
            else:
                try:
                    g = float(rfg)
                    if g < RF_GAIN_MIN_DB or g > RF_GAIN_MAX_DB:
                        add_error(idx, f"rfgain {g} dB out of range "
                                       f"({RF_GAIN_MIN_DB} to +{RF_GAIN_MAX_DB} dB).")
                    elif abs(g * 2 - round(g * 2)) > 1e-6:
                        add_error(idx, f"rfgain {g} dB must be a multiple of 0.5 dB.")
                except (TypeError, ValueError):
                    add_error(idx, f"Invalid rfgain '{rfg}' (must be a number in dB).")

            dgain = task.get("dgain")
            if psr_en and dgain is None:
                add_error(idx, "Missing 'dgain' (required when PSR backend is enabled).")
            elif dgain is not None:
                # dgain present without PSR is accepted but ignored downstream.
                try:
                    if isinstance(dgain, float) and not dgain.is_integer():
                        raise ValueError
                    d = int(str(dgain), 16) if str(dgain).lower().startswith("0x") else int(dgain)
                    if d < 0 or d > 0xFFFF:
                        add_error(idx, f"dgain {d} out of range (0-65535).")
                except (TypeError, ValueError):
                    add_error(idx, f"Invalid dgain '{dgain}' (integer, or hex like 0x0E60).")

            # --- 7. TIME & DURATION PARSING ---
            start_ts = None
            end_ts = None
            
            # 7a. Validate Start Time
            try:
                start_dt = datetime.strptime(task["start_time_cst"], "%Y-%m-%dT%H:%M:%S")
                start_ts = start_dt.timestamp()
                if check_past and start_ts < datetime.now().timestamp():
                    add_error(idx, "Starts in the past.")
            except ValueError: 
                add_error(idx, f"Invalid Date Format '{task['start_time_cst']}'. Expected YYYY-MM-DDThh:mm:ss.")

            # 7b. Validate Duration Strict Pattern
            dur_str = task["duration"]
            if not DURATION_PATTERN.match(dur_str):
                add_error(idx, f"Invalid duration '{dur_str}'. Must end with 's', 'm', or 'h' (e.g., '3600s').")
            else:
                duration = parse_duration(dur_str)
                if start_ts is not None:
                    end_ts = start_ts + duration

            # Only add to collision checking if time parameters passed
            if start_ts is not None and end_ts is not None:
                validated_tasks.append({
                    "id": idx,
                    "start": start_ts,
                    "end": end_ts,
                    "ants": set(task["antennas"])
                })

        # --- 8. COLLISION CHECK ---
        if not errors: 
            for i in range(len(validated_tasks)):
                for j in range(i + 1, len(validated_tasks)):
                    t1 = validated_tasks[i]
                    t2 = validated_tasks[j]
                    if (t1['start'] < t2['end']) and (t2['start'] < t1['end']):
                        intersection = t1['ants'].intersection(t2['ants'])
                        if intersection:
                            add_error('global', f"Conflict! Tasks {t1['id']+1} and {t2['id']+1} overlap on {intersection}.")

        if errors:
            return False, errors

        msg = "Valid"
        if warnings: msg += f" (Warnings: {'; '.join(warnings)})"
        return True, msg

    except Exception as e:
        return False, {"global": [f"JSON Error: {str(e)}"]}
