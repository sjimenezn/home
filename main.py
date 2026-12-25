#!/usr/bin/env python3
"""
Crew schedule and passenger list viewer. Data comes from uploads only.
The app makes no calls to Avianca.
"""

import os
import json
import uuid
import time
import logging
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, redirect, url_for, jsonify, make_response, send_file
from flask_cors import CORS

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)

DEFAULT_OWN_FULL_ID = "1032385184"
OWN_UNIQUE_ID = "32385184"
DEFAULT_TARGET_FULL_ID = "1019043635"
OWN_HOLDING = "AV"
FLIGHT_TRIGGER_TTL_SECONDS = 180
ACTUAL_WINDOW_SECONDS = 10

DATA_DIR = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)
PDF_DIR = os.path.join(DATA_DIR, "pdf")
os.makedirs(PDF_DIR, exist_ok=True)

ID_MAP_PATH = os.path.join(DATA_DIR, "id_map.json")
LAST_FETCH_PATH = os.path.join(DATA_DIR, "last_fetch.json")
STATE_PATH = os.path.join(DATA_DIR, "state.json")
LAST_UPLOAD_PATH = os.path.join(DATA_DIR, "last_upload.json")
RESERVED_NAMES = {"id_map", "last_fetch", "state", "last_upload", "pdf"}

PAX_STATE = {"data": None}
SCHEDULE_STATE = {"scheduled": None}
TRIGGER_STATE = {
    "refresh": False,
    "crew_id": "",
    "unique_id": "",
    "year": "",
    "month": "",
    "type": "",
    "ts": "",
    "actual_until": "",
}

FLIGHT_SEARCH_STATE = {
    "holding": "",
    "commercialFlightNumber": "",
    "departureflightDate": "",
    "originAirportIATACode": "",
    "key": "",
}

FLIGHT_DETAILS_STATE = {
    "details": None,
    "members": None,
    "flight": "",
    "date": "",
    "origin": "",
}

_file_lock = threading.Lock()
_meta_lock = threading.Lock()
_flight_lock = threading.Lock()
_trigger_lock = threading.Lock()


def now_local():
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=5)


def valid_id(value):
    value = str(value or "")
    return value.isdigit() and 4 <= len(value) <= 10


def read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        logger.error(f"Could not read {path}: {e}")
        return None


def write_json(path, data):
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def clean_entries(data):
    if not isinstance(data, list):
        return []
    return [a for a in data if isinstance(a, dict)]


def normalize_assignment(item):
    """Return a list of flat assignment dicts. Accepts either a GetAssignementsByUser
    item (already flat) or an AC day wrapper ({StartDate, AssignementList: [...]}).
    For AC day wrappers, returns the inner assignments, patching the day's
    StartDate/StartDateLocal onto any child that lacks them."""
    if not isinstance(item, dict):
        return []
    inner = item.get('AssignementList')
    if isinstance(inner, list) and inner and isinstance(inner[0], dict):
        day_start = item.get('StartDate') or item.get('StartDateLocal') or ''
        day_local = item.get('StartDateLocal') or day_start
        out = []
        for child in inner:
            if not isinstance(child, dict):
                continue
            child = dict(child)
            if not child.get('StartDate'):
                child['StartDate'] = day_start
            if not child.get('StartDateLocal'):
                child['StartDateLocal'] = day_local
            out.append(child)
        return out
    return [item]


def flatten_assignments(data):
    flat = []
    for item in clean_entries(data):
        flat.extend(normalize_assignment(item))
    return flat


def record_upload(kind, crew_id, data, extra=None):
    """Persist the most recent upload so it can be inspected later."""
    with _meta_lock:
        snapshot = read_json(LAST_UPLOAD_PATH, {}) or {}
        flat = flatten_assignments(data)
        dates = [(a.get('StartDate') or '')[:10]
                 for a in flat if a.get('StartDate')]
        snapshot[kind] = {
            "crew_id": str(crew_id or ""),
            "saved_at": now_local().isoformat(),
            "count": len(flat),
            "first": min(dates) if dates else None,
            "last": max(dates) if dates else None,
            "extra": extra or {},
            "data": flat,
        }
        write_json(LAST_UPLOAD_PATH, snapshot)


def get_own_full_id():
    state = read_json(STATE_PATH, {}) or {}
    own = str(state.get("own_full_id") or "")
    return own if valid_id(own) else DEFAULT_OWN_FULL_ID


def set_own_full_id(full_id):
    with _meta_lock:
        state = read_json(STATE_PATH, {}) or {}
        state["own_full_id"] = full_id
        write_json(STATE_PATH, state)


def read_id_map():
    m = read_json(ID_MAP_PATH, {})
    return m if isinstance(m, dict) else {}


def remember_ids(full_id, unique_id):
    if not valid_id(unique_id):
        return
    with _meta_lock:
        m = read_id_map()
        if m.get(full_id) != unique_id:
            m[full_id] = unique_id
            write_json(ID_MAP_PATH, m)
            logger.info(f"Linked cedula {full_id} to unique ID {unique_id}")


def roster_path(full_id):
    return os.path.join(DATA_DIR, f"{full_id}.json")


def read_roster_meta(full_id):
    """Return the full stored roster object, or None. Handles both the current
    wrapped shape {"saved_at": ..., "assignments": [...]} and the legacy bare
    list shape ([...])."""
    raw = read_json(roster_path(full_id), None)
    if raw is None:
        return None
    if isinstance(raw, list):
        return {"saved_at": None, "assignments": raw}
    if isinstance(raw, dict):
        return {"saved_at": raw.get("saved_at"), "assignments": raw.get("assignments", [])}
    return None


def read_roster(full_id):
    meta = read_roster_meta(full_id)
    if meta is None:
        return None
    return meta["assignments"]


def merge_window(existing, incoming, start, end):
    kept = [a for a in flatten_assignments(existing)
            if not (start <= (a.get('StartDate') or '')[:10] <= end)]
    merged = kept + incoming
    merged.sort(key=lambda a: a.get('StartDate') or '')
    return merged


def plan_roster_window(full_id, data):
    entries = flatten_assignments(data)
    dates = [(a.get('StartDate') or '')[:10] for a in entries if a.get('StartDate')]
    if not dates:
        raise ValueError(f"No dated entries for {full_id}")
    start, end = min(dates), max(dates)
    incoming = [a for a in entries if start <= (a.get('StartDate') or '')[:10] <= end]
    existing = []
    if os.path.exists(roster_path(full_id)):
        existing = read_roster(full_id)
        if existing is None:
            raise RuntimeError(f"Saved roster for {full_id} is unreadable. Fix or delete it.")
    merged = merge_window(existing, incoming, start, end)
    return {'full_id': full_id, 'start': start, 'end': end,
            'merged': merged, 'saved_in_window': len(incoming)}


def commit_roster_plans(plans):
    with _file_lock:
        for p in plans:
            write_json(roster_path(p['full_id']), {
                "saved_at": now_local().isoformat(),
                "assignments": p['merged'],
            })
    for p in plans:
        logger.info(f"Saved {p['saved_in_window']} records in {p['start']}..{p['end']} "
                    f"for {p['full_id']}; total {len(p['merged'])}")


def save_roster_window(full_id, data):
    plan = plan_roster_window(full_id, data)
    commit_roster_plans([plan])
    return {'window': [plan['start'], plan['end']],
            'saved_in_window': plan['saved_in_window'], 'total': len(plan['merged'])}


def load_own_roster():
    return read_roster(get_own_full_id())


def record_fetch(full_id, month_key):
    with _meta_lock:
        m = read_json(LAST_FETCH_PATH, {}) or {}
        m.setdefault(full_id, {})[month_key] = now_local().isoformat()
        write_json(LAST_FETCH_PATH, m)


def last_fetch_iso(full_id, month_key):
    m = read_json(LAST_FETCH_PATH, {}) or {}
    return (m.get(full_id) or {}).get(month_key)


def format_acquired(full_id, month_key):
    ts = last_fetch_iso(full_id, month_key)
    if not ts:
        return "Last saved: never"
    try:
        dt = datetime.fromisoformat(ts)
        saved = dt.strftime('%Y-%m-%d %H:%M')
        diff = now_local() - dt
        total_min = int(diff.total_seconds() // 60)
        if total_min < 0:
            total_min = 0
        if total_min < 60:
            age = f"{total_min} mins ago"
        elif total_min < 1440:
            age = f"{total_min // 60} h {total_min % 60} mins ago"
        else:
            age = f"{total_min // 1440} d {total_min % 1440 // 60} h ago"
        return f"Last saved: {saved} ({age})"
    except ValueError:
        return "Last saved: never"


def month_key(year, month):
    return f"{year:04d}-{month:02d}"


def month_has_data(assignments, year, month):
    want = month_key(year, month)
    return any((a.get('StartDate') or '')[:7] == want for a in flatten_assignments(assignments))


def get_month_name(year, month):
    return datetime(year, month, 1).strftime('%B %Y')


def month_bounds(year, month):
    first = datetime(year, month, 1)
    last = (datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)) - timedelta(days=1)
    return first, last


def create_empty_month_data(year, month):
    first, last = month_bounds(year, month)
    out, cur = [], first
    while cur <= last:
        out.append({'StartDate': cur.strftime('%Y-%m-%d') + 'T00:00:00Z', 'Dem': '', 'AssignementList': []})
        cur += timedelta(days=1)
    return [out]


def transform_assignments_to_calendar_data(assignments_data, year, month):
    entries = clean_entries(assignments_data)
    if not entries:
        return create_empty_month_data(year, month)
    first, last = month_bounds(year, month)
    days = {}
    for raw in entries:
        for a in normalize_assignment(raw):
            s = a.get('StartDate')
            if not s:
                continue
            date_str = s[:10]
            try:
                d = datetime.strptime(date_str, '%Y-%m-%d')
            except ValueError:
                continue
            if d.year == year and d.month == month:
                if date_str not in days:
                    days[date_str] = {'StartDate': s, 'Dem': '', 'AssignementList': []}
                days[date_str]['AssignementList'].append(a)
    out, cur = [], first
    while cur <= last:
        ds = cur.strftime('%Y-%m-%d')
        out.append(days.get(ds, {'StartDate': ds + 'T00:00:00Z', 'Dem': '', 'AssignementList': []}))
        cur += timedelta(days=1)
    return [out]


def build_flight_cell(a):
    fd = a.get('FlighAssignement') or {}
    flight_number = str(fd.get('CommercialFlightNumber') or '').strip()

    # Real flight: non-empty, non-"XXX" commercial number
    if flight_number and flight_number != "XXX":
        stand = '' if fd.get('DepartureStand') is None else str(fd.get('DepartureStand')).strip()
        if stand.lower() in ('null', 'none', 'undefined', 'nan'):
            stand = ''
        sched_dep = fd.get('ScheduledDepartureDate') or ''
        sched_arr = fd.get('ScheduledArrivalDate') or ''
        flight_key = OWN_HOLDING + flight_number
        departure_date = sched_dep[:10] if sched_dep else ((a.get('StartDateLocal') or '')[:10])
        return {
            'is_flight': True,
            'flight_number': flight_number,
            'holding': OWN_HOLDING,
            'flight_key': flight_key,
            'origin': (fd.get('OriginAirportIATACode') or '').strip(),
            'destination': (fd.get('FinalAirportIATACode') or '').strip(),
            'departure_stand': stand,
            'departure_time': sched_dep[11:16] or 'N/A',
            'arrival_time': sched_arr[11:16] or 'N/A',
            'departure_date': departure_date,
            'time_advanced': fd.get('TimeAdvanced', False),
            'time_delayed': fd.get('TimeDelayed', False),
            'aircraft_registration': (a.get('AircraftRegistrationNumber') or '').strip(),
            'operational_number': fd.get('OperationalNumber', ''),
            'local_date': (a.get('StartDateLocal') or '')[:10],
            'gate_key': f"{flight_number}_{fd.get('OperationalNumber', '')}_{sched_dep}",
        }

    # Non-flight: prefer the human-readable description, fall back to code
    code = (a.get('ActivityCode') or '').strip()
    desc = (a.get('ActivityDesc') or '').strip()

    # No activity info at all -> nothing to show for this day (blank cell)
    if not code and not desc:
        return None

    label = desc or code
    sched_start = a.get('ScheduledStartDateLocal') or a.get('StartDateLocal') or ''
    sched_end = a.get('ScheduledEndDateLocal') or a.get('EndDateLocal') or ''
    st = sched_start[11:16] if sched_start else ''
    et = sched_end[11:16] if sched_end else ''

    return {
        'is_flight': False,
        'activity_code': label,
        'start_time': st or 'N/A',
        'end_time': et or 'N/A',
    }


def create_calendar_view_data(month_data):
    if not month_data:
        return []
    first_day = None
    for day in month_data:
        if day and day.get('StartDate'):
            try:
                first_day = datetime.strptime(day['StartDate'][:10], '%Y-%m-%d').replace(day=1)
                break
            except ValueError:
                continue
    if not first_day:
        return []

    by_date = {}
    for day in month_data:
        if day and day.get('StartDate'):
            by_date.setdefault(day['StartDate'][:10], []).append(day)

    calendar_start = first_day - timedelta(days=first_day.weekday())
    cells = []
    for i in range(42):
        cur = calendar_start + timedelta(days=i)
        ds = cur.strftime('%Y-%m-%d')
        assignments = []
        for day in by_date.get(ds, []):
            for a in clean_entries(day.get('AssignementList', [])):
                cell = build_flight_cell(a)
                if cell is not None:
                    assignments.append(cell)
        if assignments or cur.month == first_day.month:
            cells.append({
                'date': ds,
                'day_number': cur.day,
                'weekend': cur.weekday() >= 5,
                'assignments': assignments,
            })
        else:
            cells.append(None)
    return cells


def load_crew_names():
    try:
        if os.path.exists('name_list.txt'):
            with open('name_list.txt', 'r', encoding='utf-8') as f:
                return [
                    f"{line.split(';')[0].strip()} {line.split(';')[2].strip()}"
                    if ';' in line and len(line.split(';')) >= 3
                    else line.replace(';', ' ').strip()
                    for line in f if line.strip() and not line.startswith('#')
                ]
    except Exception as e:
        logger.error(f"Error loading names: {e}")
    return []


crew_names = load_crew_names()


def read_json_input(file_field, text_field):
    pasted = (request.form.get(text_field) or '').strip()
    file = request.files.get(file_field)
    if pasted:
        raw = pasted
    elif file and file.filename:
        raw = file.read().decode('utf-8', errors='replace').strip()
    else:
        return None, "Paste the JSON or choose a file"
    try:
        return json.loads(raw), None
    except ValueError:
        return None, "Not valid JSON. Paste only the JSON part."


def validate_pair(body):
    errors = []
    own = body.get('own') or {}
    target = body.get('target') or {}

    own_cedula = str(own.get('crew_id') or '').strip()
    own_unique = str(own.get('unique_id') or '').strip()
    if own_cedula != get_own_full_id():
        errors.append(f"own.crew_id must be your cedula {get_own_full_id()}, got '{own_cedula}'")
    if own_unique != OWN_UNIQUE_ID:
        errors.append(f"own.unique_id must be {OWN_UNIQUE_ID}, got '{own_unique}'")
    if not isinstance(own.get('data'), list) or not own.get('data'):
        errors.append("own.data is empty")

    t_cedula = str(target.get('crew_id') or '').strip()
    t_unique = str(target.get('unique_id') or '').strip()
    if not valid_id(t_cedula):
        errors.append(f"target.crew_id is not a valid cedula: '{t_cedula}'")
    if not valid_id(t_unique):
        errors.append(f"target.unique_id is not valid: '{t_unique}'")
    if not isinstance(target.get('data'), list) or not target.get('data'):
        errors.append("target.data is empty")

    return errors, own, target


def save_pair(own, target):
    own_plan = plan_roster_window(own['crew_id'], own['data'])
    target_plan = plan_roster_window(target['crew_id'], target['data'])
    commit_roster_plans([own_plan, target_plan])
    remember_ids(own['crew_id'], own['unique_id'])
    remember_ids(target['crew_id'], target['unique_id'])
    for plan, data in ((own_plan, own['data']), (target_plan, target['data'])):
        months = {(a.get('StartDate') or '')[:7] for a in flatten_assignments(data) if a.get('StartDate')}
        for mk in months:
            record_fetch(plan['full_id'], mk)
    return own_plan, target_plan


# --------------------------- PDF storage / endpoints ---------------------------

def pdf_dir(typ):
    return os.path.join(PDF_DIR, typ)


def pdf_path(typ, crew_id, year, month):
    return os.path.join(pdf_dir(typ), f"{crew_id}_{year}_{month}.pdf")


def ensure_pdf_dirs():
    for t in ('actual', 'scheduled'):
        os.makedirs(pdf_dir(t), exist_ok=True)


ensure_pdf_dirs()


@app.route('/upload_pdf', methods=['POST', 'OPTIONS'])
def upload_pdf():
    if request.method == 'OPTIONS':
        resp = make_response("", 200)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return resp

    crew = (request.args.get('crew') or '').strip()
    year = (request.args.get('year') or '').strip()
    month = (request.args.get('month') or '').strip()
    typ = (request.args.get('type') or '').strip().lower()
    if typ not in ('actual', 'scheduled'):
        return jsonify({"success": False, "error": "bad type"}), 400
    if not valid_id(crew):
        return jsonify({"success": False, "error": "bad crew"}), 400
    if not (year.isdigit() and month.isdigit()):
        return jsonify({"success": False, "error": "bad year/month"}), 400

    data = request.get_data(cache=False)
    if not data or not data.startswith(b'%PDF'):
        return jsonify({"success": False, "error": "body is not a PDF"}), 400

    ensure_pdf_dirs()
    path = pdf_path(typ, crew, year, month)
    with _file_lock:
        fd, tmp = tempfile.mkstemp(dir=pdf_dir(typ), suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.remove(tmp)
            raise
    logger.info(f"PDF uploaded type={typ} crew={crew} {year}/{month} bytes={len(data)} -> {path}")
    resp = jsonify({"success": True, "bytes": len(data)})
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/pdf_status', methods=['GET', 'OPTIONS'])
def pdf_status():
    if request.method == 'OPTIONS':
        resp = make_response("", 200)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        return resp

    crew = (request.args.get('crew') or '').strip()
    year = (request.args.get('year') or '').strip()
    month = (request.args.get('month') or '').strip()
    typ = (request.args.get('type') or '').strip().lower()
    fresh = (request.args.get('fresh') or '').strip() in ('1', 'true', 'yes')
    if typ not in ('actual', 'scheduled') or not valid_id(crew) or not (year.isdigit() and month.isdigit()):
        return jsonify({"success": False, "error": "bad params"}), 400

    path = pdf_path(typ, crew, year, month)
    exists = os.path.exists(path)
    ready = exists
    if exists and fresh:
        trig_ts = TRIGGER_STATE.get("ts", "")
        if trig_ts:
            try:
                trig_dt = datetime.fromisoformat(trig_ts)
                mtime = datetime.fromtimestamp(os.path.getmtime(path))
                ready = mtime > trig_dt
            except Exception:
                ready = exists

    payload = {"success": True, "exists": exists, "ready": ready, "type": typ,
               "crew_id": crew, "year": year, "month": month}
    if exists:
        payload["saved_at"] = datetime.fromtimestamp(os.path.getmtime(path)).isoformat()
        payload["size"] = os.path.getsize(path)
    resp = jsonify(payload)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/pdf_file', methods=['GET'])
def pdf_file():
    crew = (request.args.get('crew') or '').strip()
    year = (request.args.get('year') or '').strip()
    month = (request.args.get('month') or '').strip()
    typ = (request.args.get('type') or '').strip().lower()
    if typ not in ('actual', 'scheduled') or not valid_id(crew) or not (year.isdigit() and month.isdigit()):
        return "Bad params", 400
    path = pdf_path(typ, crew, year, month)
    if not os.path.exists(path):
        return "No PDF stored", 404
    return send_file(path, mimetype='application/pdf', as_attachment=False,
                     download_name=f"Calendario_{typ}_{crew}_{year}_{month}.pdf")


# --------------------------- existing routes ---------------------------

@app.route('/')
def index():
    return redirect(url_for('calendar_view'))


@app.route('/set_own', methods=['POST', 'GET'])
def set_own():
    cedula = (request.values.get('cedula') or '').strip()
    if not valid_id(cedula):
        return "Invalid cedula", 400
    set_own_full_id(cedula)
    logger.info(f"Own cedula set to {cedula}")
    return redirect(url_for('calendar_view'))


@app.route('/clear')
def clear():
    full_id = request.args.get('crew', '').strip()
    if not valid_id(full_id):
        return "Use /clear?crew=CEDULA", 400
    with _file_lock:
        path = roster_path(full_id)
        if not os.path.exists(path):
            return f"No saved roster for {full_id}", 404
        os.remove(path)
    logger.info(f"Cleared entire roster for {full_id}")
    return f"Removed roster for {full_id}"


@app.route('/trigger', methods=['POST', 'GET'])
def trigger_bookmarklet():
    crew = (request.args.get('crew') or '').strip()
    year = (request.args.get('year') or '').strip()
    month = (request.args.get('month') or '').strip()
    typ = (request.args.get('type') or '').strip().lower()
    if not crew or not valid_id(crew):
        crew = DEFAULT_TARGET_FULL_ID
    unique_id = read_id_map().get(crew, "")
    is_pdf = bool(year and month and typ in ('actual', 'scheduled'))
    with _trigger_lock:
        TRIGGER_STATE["refresh"] = True
        TRIGGER_STATE["crew_id"] = crew
        TRIGGER_STATE["unique_id"] = unique_id
        if is_pdf:
            TRIGGER_STATE["year"] = year
            TRIGGER_STATE["month"] = month
            TRIGGER_STATE["type"] = typ
            TRIGGER_STATE["ts"] = now_local().isoformat()
            if typ == "actual":
                TRIGGER_STATE["actual_until"] = (now_local() + timedelta(seconds=ACTUAL_WINDOW_SECONDS)).isoformat()
            else:
                TRIGGER_STATE["actual_until"] = ""
        else:
            TRIGGER_STATE["year"] = ""
            TRIGGER_STATE["month"] = ""
            TRIGGER_STATE["type"] = ""
            TRIGGER_STATE["ts"] = ""
            TRIGGER_STATE["actual_until"] = ""
        expected_crew = crew

    ttl = 60 if is_pdf else 5

    def reset():
        time.sleep(ttl)
        with _trigger_lock:
            if TRIGGER_STATE.get("crew_id") == expected_crew:
                TRIGGER_STATE["refresh"] = False
                TRIGGER_STATE["crew_id"] = ""
                TRIGGER_STATE["unique_id"] = ""
                TRIGGER_STATE["year"] = ""
                TRIGGER_STATE["month"] = ""
                TRIGGER_STATE["type"] = ""
                TRIGGER_STATE["ts"] = ""
                TRIGGER_STATE["actual_until"] = ""
    threading.Thread(target=reset, daemon=True).start()
    logger.info(f"Trigger set for crew={crew} unique={unique_id or '<unknown>'} "
                f"pdf={'yes ' + typ + ' ' + year + '/' + month if is_pdf else 'no'}"
                + (f" actual_window={ACTUAL_WINDOW_SECONDS}s" if typ == "actual" else ""))
    return "Triggered", 200


@app.route('/check_trigger', methods=['GET'])
def check_trigger():
    with _trigger_lock:
        snap = dict(TRIGGER_STATE)
        au = snap.get("actual_until") or ""
        expired = False
        if au:
            try:
                until = datetime.fromisoformat(au)
                if now_local() < until:
                    snap["type"] = "actual"
                else:
                    snap["type"] = "scheduled"
                    expired = True
            except Exception:
                snap["type"] = "scheduled"
        else:
            snap["type"] = "scheduled"
        if expired:
            # actual window over → the trigger is done; clear so it doesn't re-fire as scheduled
            TRIGGER_STATE["refresh"] = False
            TRIGGER_STATE["crew_id"] = ""
            TRIGGER_STATE["unique_id"] = ""
            TRIGGER_STATE["year"] = ""
            TRIGGER_STATE["month"] = ""
            TRIGGER_STATE["type"] = ""
            TRIGGER_STATE["ts"] = ""
            TRIGGER_STATE["actual_until"] = ""
            snap = dict(TRIGGER_STATE)
            snap["type"] = "scheduled"
    return jsonify(snap)


@app.route('/trigger_flight_search', methods=['POST', 'GET'])
def trigger_flight_search():
    holding = (request.args.get('holding') or '').strip().upper()
    number = (request.args.get('commercialFlightNumber') or '').strip().upper()
    dep_date = (request.args.get('departureflightDate') or '').strip()
    origin = (request.args.get('originAirportIATACode') or '').strip().upper()

    if not number:
        legacy_number = (request.args.get('flight') or '').strip().upper()
        digits = ''.join(ch for ch in legacy_number if ch.isdigit())
        if digits:
            number = digits
            if not holding:
                holding = ''.join(ch for ch in legacy_number if ch.isalpha()) or OWN_HOLDING
    if not dep_date:
        dep_date = (request.args.get('date') or '').strip()
    if not origin:
        origin = (request.args.get('origin') or '').strip().upper()
    if not holding:
        holding = OWN_HOLDING

    key = holding + number

    with _flight_lock:
        FLIGHT_SEARCH_STATE["holding"] = holding
        FLIGHT_SEARCH_STATE["commercialFlightNumber"] = number
        FLIGHT_SEARCH_STATE["departureflightDate"] = dep_date
        FLIGHT_SEARCH_STATE["originAirportIATACode"] = origin
        FLIGHT_SEARCH_STATE["key"] = key

        FLIGHT_DETAILS_STATE["details"] = None
        FLIGHT_DETAILS_STATE["members"] = None
        FLIGHT_DETAILS_STATE["flight"] = ""
        FLIGHT_DETAILS_STATE["date"] = ""
        FLIGHT_DETAILS_STATE["origin"] = ""

    logger.info(f"Flight trigger: key={key} date={dep_date} origin={origin}")

    def reset(expected_key):
        time.sleep(FLIGHT_TRIGGER_TTL_SECONDS)
        with _flight_lock:
            if FLIGHT_SEARCH_STATE["key"] == expected_key:
                for k in FLIGHT_SEARCH_STATE:
                    FLIGHT_SEARCH_STATE[k] = ""
    threading.Thread(target=reset, args=(key,), daemon=True).start()

    return "Flight search triggered", 200


@app.route('/trigger_manual_search', methods=['POST'])
def trigger_manual_search():
    body = request.get_json(silent=True) or {}
    number = str(body.get('flight_number') or '').strip().upper()
    dep_date = str(body.get('departure_date') or '').strip()
    origin = str(body.get('origin') or '').strip().upper()

    holding = "AV"
    key = holding + number

    with _flight_lock:
        FLIGHT_SEARCH_STATE["holding"] = holding
        FLIGHT_SEARCH_STATE["commercialFlightNumber"] = number
        FLIGHT_SEARCH_STATE["departureflightDate"] = dep_date
        FLIGHT_SEARCH_STATE["originAirportIATACode"] = origin
        FLIGHT_SEARCH_STATE["key"] = key

        FLIGHT_DETAILS_STATE["details"] = None
        FLIGHT_DETAILS_STATE["members"] = None
        FLIGHT_DETAILS_STATE["flight"] = ""
        FLIGHT_DETAILS_STATE["date"] = ""
        FLIGHT_DETAILS_STATE["origin"] = ""

    logger.info(f"Manual flight trigger: key={key} date={dep_date} origin={origin}")

    def reset(expected_key):
        time.sleep(FLIGHT_TRIGGER_TTL_SECONDS)
        with _flight_lock:
            if FLIGHT_SEARCH_STATE["key"] == expected_key:
                for k in FLIGHT_SEARCH_STATE:
                    FLIGHT_SEARCH_STATE[k] = ""
    threading.Thread(target=reset, args=(key,), daemon=True).start()

    return jsonify({"success": True, "key": key})


@app.route('/check_flight_search', methods=['GET', 'OPTIONS'])
def check_flight_search():
    if request.method == 'OPTIONS':
        resp = make_response("", 200)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
        return resp

    with _flight_lock:
        snap = dict(FLIGHT_SEARCH_STATE)
    resp = jsonify(snap)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/upload_flight_details', methods=['POST', 'OPTIONS'])
def upload_flight_details():
    if request.method == 'OPTIONS':
        resp = make_response("", 200)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        resp.headers['Access-Control-Allow-Methods'] = 'POST, OPTIONS'
        resp.headers['Access-Control-Allow-Headers'] = 'Content-Type'
        return resp

    body = request.get_json(silent=True) or {}
    key = str(body.get("flight") or "").strip().upper()
    with _flight_lock:
        FLIGHT_DETAILS_STATE["details"] = body.get("details")
        FLIGHT_DETAILS_STATE["members"] = body.get("members")
        FLIGHT_DETAILS_STATE["flight"] = key
        FLIGHT_DETAILS_STATE["date"] = body.get("date", "")
        FLIGHT_DETAILS_STATE["origin"] = body.get("origin", "")
        if FLIGHT_SEARCH_STATE["key"] == key:
            for k in FLIGHT_SEARCH_STATE:
                FLIGHT_SEARCH_STATE[k] = ""
    logger.info(
        f"Stored flight details for {key} {body.get('date')} (trigger cleared) "
        f"details={'SET' if body.get('details') else 'NONE'} "
        f"members={len(body.get('members') or [])} "
        f"details_keys={list((body.get('details') or {}).keys())[:8]}"
    )

    resp = jsonify({"success": True})
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/check_flight_status', methods=['GET', 'OPTIONS'])
def check_flight_status():
    if request.method == 'OPTIONS':
        resp = make_response("", 200)
        resp.headers['Access-Control-Allow-Origin'] = '*'
        return resp

    flight = (request.args.get('flight', '') or '').strip().upper()
    with _flight_lock:
        have_match = (
            FLIGHT_DETAILS_STATE["details"] is not None
            and FLIGHT_DETAILS_STATE["flight"] == flight
        )
        if have_match:
            payload = {
                "success": True,
                "details": FLIGHT_DETAILS_STATE["details"],
                "members": FLIGHT_DETAILS_STATE["members"],
            }
        else:
            logger.warning(
                f"check_flight_status miss: asked={flight!r} "
                f"stored={FLIGHT_DETAILS_STATE['flight']!r} "
                f"details={'SET' if FLIGHT_DETAILS_STATE['details'] else 'NONE'}"
            )
            payload = {"success": False}
    resp = jsonify(payload)
    resp.headers['Access-Control-Allow-Origin'] = '*'
    return resp


@app.route('/flight_details')
def flight_details():
    flight_number = (request.args.get('flight_number', '') or '').strip().upper()
    local_date = (request.args.get('local_date', '') or '').strip()
    origin_airport = (request.args.get('origin_airport', '') or '').strip().upper()

    with _flight_lock:
        snap_details = FLIGHT_DETAILS_STATE["details"]
        snap_members = FLIGHT_DETAILS_STATE["members"]
        snap_flight = FLIGHT_DETAILS_STATE["flight"]
        snap_date = FLIGHT_DETAILS_STATE["date"]
        snap_origin = FLIGHT_DETAILS_STATE["origin"]

    if not flight_number and snap_details:
        flight_number = snap_flight
        local_date = snap_date
        origin_airport = snap_origin

    details = snap_details if (flight_number and snap_flight == flight_number) else None
    members = snap_members if details else None

    return render_template(
        'flight_details.html',
        flight_number=flight_number,
        local_date=local_date,
        origin_airport=origin_airport,
        details=details,
        members=members,
        current_crew_id=get_own_full_id(),
    )


@app.route('/upload', methods=['GET', 'POST'])
def upload():
    if request.method == 'GET':
        return render_template('upload.html')

    if request.is_json:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"success": False, "error": "Invalid JSON payload"}), 400

        if 'assignmentsCompleteRaw' in body:
            ac = body['assignmentsCompleteRaw'] or {}
            ac_id = str(ac.get('crew_id') or '').strip()
            if not valid_id(ac_id):
                return jsonify({"success": False, "error": "Bad assignmentsCompleteRaw.crew_id"}), 400
            if not isinstance(ac.get('data'), list):
                return jsonify({"success": False, "error": "assignmentsCompleteRaw.data must be a list"}), 400

            flat = flatten_assignments(ac['data'])

            with _file_lock:
                write_json(os.path.join(DATA_DIR, f"{ac_id}_ac.json"),
                           {"unique_id": str(ac.get('unique_id') or ''),
                            "saved_at": now_local().isoformat(),
                            "data": flat})

            try:
                result = save_roster_window(ac_id, flat)
                logger.info(f"AC upload merged into roster for {ac_id}: {result}")
            except (ValueError, RuntimeError) as e:
                logger.error(f"AC upload merge failed for {ac_id}: {e}")
                return jsonify({"success": False, "error": str(e)}), 500

            dates = [(a.get('StartDate') or '')[:10] for a in flat if a.get('StartDate')]
            for mk in {d[:7] for d in dates}:
                record_fetch(ac_id, mk)

            logger.info(f"Stored AC summary for {ac_id}: {len(flat)} assignments")
            record_upload("ac_raw", ac_id, flat,
                          extra={"unique_id": str(ac.get('unique_id') or '')})
            return jsonify({"success": True, "stored": "assignmentsCompleteRaw",
                            "count": len(flat), "merged_total": result['total']})

        if 'own' in body and 'target' in body:
            errors, own, target = validate_pair(body)
            if errors:
                logger.error(f"Pair rejected: {errors}")
                return jsonify({"success": False, "error": "Pair rejected", "details": errors}), 400
            try:
                own_plan, target_plan = save_pair(own, target)
            except (ValueError, RuntimeError) as e:
                logger.error(f"Pair save failed: {e}")
                return jsonify({"success": False, "error": str(e)}), 500
            record_upload("own", own.get('crew_id'), own.get('data'),
                          extra={"unique_id": own.get('unique_id')})
            record_upload("target", target.get('crew_id'), target.get('data'),
                          extra={"unique_id": target.get('unique_id')})
            return jsonify({
                "success": True,
                "saved": {
                    own_plan['full_id']: len(own_plan['merged']),
                    target_plan['full_id']: len(target_plan['merged']),
                },
            })

        full_id = str(body.get('crew_id') or '').strip()
        unique_id = str(body.get('unique_id') or '').strip()
        data = body.get('data')
        error = None
    else:
        data, error = read_json_input('capture', 'pasted')
        full_id = (request.form.get('crew_id') or '').strip()
        unique_id = (request.form.get('unique_id') or '').strip()

    if error:
        logger.error(f"Error reading input: {error}")
        return error, 400
    if not valid_id(full_id):
        return "Invalid cedula (crew_id)", 400
    if not isinstance(data, list):
        return "Expected the assignments list from GetAssignementsByUser", 400

    try:
        remember_ids(full_id, unique_id)
        result = save_roster_window(full_id, data)
        dates = [(a.get('StartDate') or '')[:10] for a in flatten_assignments(data) if a.get('StartDate')]
        for mk in {d[:7] for d in dates}:
            record_fetch(full_id, mk)
        logger.info(f"Upload saved for {full_id}: {result}")
        record_upload("single", full_id, data, extra={"unique_id": unique_id})
    except (ValueError, RuntimeError) as e:
        logger.error(f"Upload failed for {full_id}: {e}")
        if request.is_json:
            return jsonify({"success": False, "error": str(e)}), 500
        return str(e), 500

    if request.is_json:
        return jsonify({"success": True, "message": f"Saved {result['total']} assignments for {full_id}"})
    return redirect(url_for('calendar_view'))


@app.route('/upload/scheduled', methods=['POST'])
def upload_scheduled():
    data, error = read_json_input('scheduled_file', 'scheduled_pasted')
    if error:
        return error, 400
    if not isinstance(data, list):
        return "Expected the assignments list from GetAssignementsByUser", 400
    SCHEDULE_STATE["scheduled"] = data
    logger.info(f"Loaded scheduled roster ({len(flatten_assignments(data))} assignments)")
    return redirect(url_for('calendar_view'))


@app.route('/refresh')
def refresh_month():
    now = now_local()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)
    crew = request.args.get('crew')
    full_id = crew if crew is not None else get_own_full_id()
    if not valid_id(full_id):
        return "Invalid crew ID", 400

    args = {'year': year, 'month': month}
    if crew is not None:
        args['crew'] = crew
    args['trigger_bookmarklet'] = '1'
    return redirect(url_for('calendar_view', **args))


@app.route('/calendar')
def calendar_view():
    now = now_local()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)
    own_id = get_own_full_id()

    crew = request.args.get('crew')
    if crew is not None:
        if not valid_id(crew):
            return "Invalid crew ID", 400
        saved = read_roster(crew)
        if saved is None:
            return f"No saved roster for {crew}", 404
        view = 'colleague'
        assignments = clean_entries(saved)
        active_id = crew
        banner = f"Displaying saved roster for {crew}"
    else:
        view = request.args.get('view')
        own_roster = load_own_roster()
        has_actual = own_roster is not None
        if view not in ('actual', 'scheduled'):
            view = 'actual' if has_actual else 'scheduled'
        if view == 'actual' and not has_actual:
            view = 'scheduled'
        active_id = own_id
        if view == 'actual':
            assignments = clean_entries(own_roster)
            banner = "Displaying actual roster"
        else:
            assignments = clean_entries(SCHEDULE_STATE["scheduled"])
            banner = ("Displaying scheduled roster" if SCHEDULE_STATE["scheduled"] is not None
                      else "Displaying scheduled, no scheduled roster loaded")

    toggle_url = toggle_label = None
    if view != 'colleague' and load_own_roster() is not None:
        target = 'scheduled' if view == 'actual' else 'actual'
        args = request.args.to_dict()
        args['view'] = target
        toggle_url = url_for('calendar_view', **args)
        toggle_label = "Show scheduled" if target == 'scheduled' else "Show actual"

    schedule_data = transform_assignments_to_calendar_data(assignments, year, month)
    month_calendars = [create_calendar_view_data(schedule_data[0])]
    total_assignments = sum(len(d.get('AssignementList', [])) for d in schedule_data[0])

    actual_minutes = scheduled_minutes = 0
    for d in schedule_data[0]:
        for a in clean_entries(d.get('AssignementList', [])):
            fd = a.get('FlighAssignement') or {}
            if fd and fd.get('CommercialFlightNumber') != "XXX":
                actual_minutes += fd.get('Duration') or 0
                scheduled_minutes += fd.get('ScheduledDuration') or 0

    mk = month_key(year, month)
    acquired_text = format_acquired(active_id, mk) if view != 'scheduled' else ""

    trigger_bookmarklet = request.args.get('trigger_bookmarklet') == '1'

    html = render_template('calendar_view.html',
        schedule_data=schedule_data,
        total_assignments=total_assignments,
        refresh_message=banner,
        current_crew_id=active_id,
        own_crew_id=own_id,
        month_names=[get_month_name(year, month)],
        month_calendars=month_calendars,
        current_date=now.strftime('%Y-%m-%d'),
        current_calendar_year=year,
        current_calendar_month=month,
        total_actual_hours=actual_minutes // 60,
        total_actual_minutes=actual_minutes % 60,
        total_scheduled_hours=scheduled_minutes // 60,
        total_scheduled_minutes=scheduled_minutes % 60,
        crew_names=crew_names,
        lazy_gate_flights=[],
        toggle_url=toggle_url,
        toggle_label=toggle_label,
        acquired_text=acquired_text,
        trigger_bookmarklet=trigger_bookmarklet
    )
    response = make_response(html)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/minimal')
def minimal_view():
    now = now_local()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)
    crew = request.args.get('crew', default='1019043635')
    if not valid_id(crew):
        return "Invalid crew ID", 400
    saved = read_roster(crew)
    if saved is None:
        return f"No saved roster for {crew}", 404
    schedule = transform_assignments_to_calendar_data(clean_entries(saved), year, month)
    month_calendar = create_calendar_view_data(schedule[0])
    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
    return render_template('minimal.html',
        month_name=get_month_name(year, month),
        month_calendar=month_calendar,
        current_date=now.strftime('%Y-%m-%d'),
        lazy_gate_flights=[],
        crew=crew,
        prev_url=url_for('minimal_view', crew=crew, year=prev_y, month=prev_m),
        next_url=url_for('minimal_view', crew=crew, year=next_y, month=next_m))


@app.route('/last_upload')
def last_upload_view():
    kind = request.args.get('kind', default='target')
    snapshot = read_json(LAST_UPLOAD_PATH, {}) or {}
    entry = snapshot.get(kind)

    now = now_local()
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    if not year or not month:
        if entry and entry.get('first'):
            try:
                d = datetime.strptime(entry['first'][:10], '%Y-%m-%d')
                year, month = d.year, d.month
            except ValueError:
                year, month = now.year, now.month
        else:
            year, month = now.year, now.month

    assignments = clean_entries(entry['data']) if entry else []
    schedule_data = transform_assignments_to_calendar_data(assignments, year, month)
    month_calendar = create_calendar_view_data(schedule_data[0])

    prev_y, prev_m = (year - 1, 12) if month == 1 else (year, month - 1)
    next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)

    kinds = list(snapshot.keys())

    return render_template('last_upload.html',
        kind=kind,
        kinds=kinds,
        entry=entry,
        month_name=get_month_name(year, month),
        month_calendar=month_calendar,
        current_date=now.strftime('%Y-%m-%d'),
        year=year,
        month=month,
        prev_url=url_for('last_upload_view', kind=kind, year=prev_y, month=prev_m),
        next_url=url_for('last_upload_view', kind=kind, year=next_y, month=next_m),
    )


@app.route('/last_upload/raw')
def last_upload_raw():
    kind = request.args.get('kind')
    snapshot = read_json(LAST_UPLOAD_PATH, {}) or {}
    if kind:
        entry = snapshot.get(kind)
        if not entry:
            return jsonify({"success": False, "error": f"no upload recorded for kind '{kind}'"}), 404
        return jsonify(entry)
    summary = {
        k: {kk: vv for kk, vv in v.items() if kk != 'data'}
        for k, v in snapshot.items()
    }
    return jsonify({"success": True, "kinds": list(snapshot.keys()), "summary": summary})


@app.route('/last_fetch/<crew_id>/<mk>')
def last_fetch_ts(crew_id, mk):
    if not valid_id(crew_id):
        return jsonify({"success": False, "error": "invalid crew id"}), 400
    ts = last_fetch_iso(crew_id, mk)
    return jsonify({"success": True, "ts": ts, "crew_id": crew_id, "month": mk})


@app.route('/colleague/<crew_id>')
def read_colleague(crew_id):
    if not valid_id(crew_id):
        return jsonify({'success': False, 'error': 'Invalid crew ID'}), 400
    saved = read_roster(crew_id)
    if saved is None:
        return jsonify({'success': False, 'error': 'No readable saved roster'}), 404
    data = clean_entries(saved)
    dates = [(a.get('StartDate') or '')[:10] for a in data if a.get('StartDate')]
    return jsonify({
        'success': True,
        'crew_id': crew_id,
        'count': len(data),
        'first': min(dates) if dates else None,
        'last': max(dates) if dates else None,
        'assignments': data,
    })


@app.route('/colleagues')
def list_colleagues():
    ids = sorted(name[:-5] for name in os.listdir(DATA_DIR)
                 if name.endswith('.json') and name[:-5] not in RESERVED_NAMES
                 and valid_id(name[:-5]))
    return jsonify({'crew_ids': ids, 'own_crew_id': get_own_full_id()})


@app.route('/paxlist')
def paxlist_page():
    pretty = json.dumps(PAX_STATE["data"], indent=2, ensure_ascii=False) if PAX_STATE["data"] else None
    return render_template('passengers.html', pretty=pretty, crew_names=crew_names)


@app.route('/paxlist/upload', methods=['POST'])
def paxlist_upload():
    data, error = read_json_input('pax_file', 'pax_pasted')
    if error:
        return error, 400
    if not isinstance(data, dict):
        return "Expected the passenger list object", 400
    PAX_STATE["data"] = data
    logger.info(f"Loaded passenger list ({len(data.get('passengers', []))} passengers)")
    return redirect(url_for('paxlist_page'))


if __name__ == "__main__":
    logger.info("Starting schedule and passenger viewer (uploads only)")
    app.run(host='0.0.0.0', port=8000, debug=False)
