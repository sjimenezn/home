#!/usr/bin/env python3
"""
Crew schedule and passenger list viewer. Data comes from uploads only.
The app makes no calls to Avianca.
"""

import os
import json
import uuid
import logging
import tempfile
import threading
import shutil
from datetime import datetime, timedelta, timezone
from flask import Flask, render_template, request, redirect, url_for, jsonify, make_response
from flask_cors import CORS

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)

SCHEDULE_STATE = {"scheduled": None, "assignments": None, "crew_id": None}
PAX_STATE = {"data": None}

DATA_DIR = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)

_file_lock = threading.Lock()
_id_map_lock = threading.Lock()
_fetch_ts_lock = threading.Lock()

PENDING = {}
_pending_lock = threading.Lock()

PENDING_TTL_MINUTES = 10
RECENT_FETCH_MINUTES = 30
MAC_HEARTBEAT_TTL_SECONDS = 30

MAC_STATE = {
    "ready": False,
    "url": "",
    "last_seen": None,
    "note": "",
}
_mac_lock = threading.Lock()


def utc_minus_5():
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=5)


def valid_crew_id(value):
    return bool(value) and str(value).isdigit() and 4 <= len(str(value)) <= 10


def colleague_path(crew_id):
    return os.path.join(DATA_DIR, f"{crew_id}.json")


def clean_entries(data):
    if not isinstance(data, list):
        return []
    return [a for a in data if isinstance(a, dict)]


def read_roster_file(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.error(f"Could not read {path}: {e}")
        return None


def write_roster_file(path, data):
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


# ---- id_map: FULL_ID -> UNIQUE_ID ----

ID_MAP_PATH = os.path.join(DATA_DIR, "id_map.json")


def read_id_map():
    try:
        with open(ID_MAP_PATH, encoding='utf-8') as f:
            m = json.load(f)
            return m if isinstance(m, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        logger.error(f"id_map unreadable: {e}")
        return {}


def write_id_map(m):
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(m, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, ID_MAP_PATH)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def remember_ids(full_id, unique_id):
    if not valid_crew_id(full_id):
        return
    unique_id = str(unique_id or "").strip()
    if not (unique_id.isdigit() and 4 <= len(unique_id) <= 10):
        return

    with _id_map_lock:
        m = read_id_map()
        if m.get(full_id) != unique_id:
            m[full_id] = unique_id
            write_id_map(m)

    # Copy the unique file to the full file so both exist
    old_path = colleague_path(unique_id)
    new_path = colleague_path(full_id)
    
    if os.path.exists(old_path) and not os.path.exists(new_path):
        try:
            shutil.copy2(old_path, new_path)
            logger.info(f"Copied roster {unique_id}.json -> {full_id}.json")
        except OSError as e:
            logger.error(f"Copy failed {old_path} -> {new_path}: {e}")


def read_roster_with_fallback(full_id):
    saved = read_roster_file(colleague_path(full_id))
    if saved is not None:
        return saved
    alt = read_id_map().get(full_id)
    if not alt:
        return None
    saved = read_roster_file(colleague_path(alt))
    if saved is None:
        return None
    try:
        write_roster_file(colleague_path(full_id), saved)
        os.replace(colleague_path(alt), colleague_path(alt) + ".bak")
        logger.info(f"Read-migration: {alt}.json -> {full_id}.json")
    except OSError as e:
        logger.error(f"Read-migration failed: {e}")
    return saved


def load_actual():
    # 1. Try the 8-digit unique ID first (where the bookmarklet saves the fresh data)
    id_map = read_id_map()
    for full_id, unique_id in id_map.items():
        saved_unique = read_roster_file(colleague_path(unique_id))
        if saved_unique is not None:
            return clean_entries(saved_unique)

    # 2. Fallback to the memory state
    return SCHEDULE_STATE["assignments"]


# ---- last_fetch: FULL_ID -> { "YYYY-MM": iso_ts } ----

LAST_FETCH_PATH = os.path.join(DATA_DIR, "last_fetch.json")


def read_last_fetch():
    try:
        with open(LAST_FETCH_PATH, encoding='utf-8') as f:
            m = json.load(f)
            return m if isinstance(m, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {}


def write_last_fetch(m):
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(m, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, LAST_FETCH_PATH)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def record_fetch(full_id, month_start):
    ym = month_start[:7]
    with _fetch_ts_lock:
        m = read_last_fetch()
        m.setdefault(full_id, {})[ym] = utc_minus_5().isoformat()
        write_last_fetch(m)


def fetched_recently(full_id, month_start, minutes=RECENT_FETCH_MINUTES):
    ym = month_start[:7]
    with _fetch_ts_lock:
        m = read_last_fetch()
    ts = (m.get(full_id) or {}).get(ym)
    if not ts:
        return False
    try:
        when = datetime.fromisoformat(ts)
    except ValueError:
        return False
    return (utc_minus_5() - when) < timedelta(minutes=minutes)


# ---- MAC_STATE ----

def mac_is_ready():
    with _mac_lock:
        if not MAC_STATE["ready"] or not MAC_STATE["last_seen"]:
            return False
        try:
            last = datetime.fromisoformat(MAC_STATE["last_seen"])
        except ValueError:
            return False
        return (utc_minus_5() - last).total_seconds() < MAC_HEARTBEAT_TTL_SECONDS


def mac_snapshot():
    with _mac_lock:
        return dict(MAC_STATE)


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


def load_scheduled_roster():
    return SCHEDULE_STATE["scheduled"] or []


def create_empty_month_data(year, month):
    first_day = datetime(year, month, 1)
    last_day = (datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)) - timedelta(days=1)
    month_data = []
    current_date = first_day
    while current_date <= last_day:
        date_str = current_date.strftime('%Y-%m-%d')
        month_data.append({'StartDate': date_str + 'T00:00:00Z', 'Dem': '', 'AssignementList': []})
        current_date += timedelta(days=1)
    return [month_data]


def transform_assignments_to_calendar_data(assignments_data, year, month):
    if not assignments_data or not isinstance(assignments_data, list):
        return create_empty_month_data(year, month)

    first_day = datetime(year, month, 1)
    last_day = (datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)) - timedelta(days=1)

    days_dict = {}
    for assignment in clean_entries(assignments_data):
        if assignment.get('StartDate'):
            try:
                date_str = assignment['StartDate'][:10]
                date_obj = datetime.strptime(date_str, '%Y-%m-%d')
                if date_obj.year == year and date_obj.month == month:
                    if date_str not in days_dict:
                        days_dict[date_str] = {'StartDate': assignment['StartDate'], 'Dem': '', 'AssignementList': []}
                    days_dict[date_str]['AssignementList'].append(assignment)
            except (ValueError, KeyError, TypeError):
                continue

    month_data = []
    current_date = first_day
    while current_date <= last_day:
        date_str = current_date.strftime('%Y-%m-%d')
        month_data.append(days_dict.get(date_str, {
            'StartDate': date_str + 'T00:00:00Z', 'Dem': '', 'AssignementList': []
        }))
        current_date += timedelta(days=1)
    return [month_data]


def create_calendar_view_data(month_data):
    if not month_data or not isinstance(month_data, list):
        return []

    first_day = None
    for day in month_data:
        if day and day.get('StartDate'):
            try:
                first_day = datetime.strptime(day['StartDate'][:10], '%Y-%m-%d').replace(day=1)
                break
            except (ValueError, KeyError):
                continue
    if not first_day:
        return []

    calendar_start = first_day - timedelta(days=first_day.weekday())
    calendar_days = []

    for i in range(42):
        current_date = calendar_start + timedelta(days=i)
        date_str = current_date.strftime('%Y-%m-%d')
        calendar_day = None

        for day_data in month_data:
            if day_data and (day_data.get('StartDate') or '').startswith(date_str):
                assignments = []
                for assignment in clean_entries(day_data.get('AssignementList', [])):
                    flight_data = assignment.get('FlighAssignement')
                    if flight_data and flight_data.get('CommercialFlightNumber') != "XXX":
                        raw_stand = flight_data.get('DepartureStand')
                        stand = '' if raw_stand is None else str(raw_stand).strip()
                        if stand.lower() in ('null', 'none', 'undefined', 'nan'):
                            stand = ''

                        assignments.append({
                            'is_flight': True,
                            'flight_number': flight_data.get('CommercialFlightNumber', ''),
                            'origin': (flight_data.get('OriginAirportIATACode') or '').strip(),
                            'destination': (flight_data.get('FinalAirportIATACode') or '').strip(),
                            'departure_stand': stand,
                            'departure_time': (flight_data.get('ScheduledDepartureDate') or '')[11:16] or 'N/A',
                            'arrival_time': (flight_data.get('ScheduledArrivalDate') or '')[11:16] or 'N/A',
                            'time_advanced': flight_data.get('TimeAdvanced', False),
                            'time_delayed': flight_data.get('TimeDelayed', False),
                            'aircraft_registration': (assignment.get('AircraftRegistrationNumber') or '').strip(),
                            'operational_number': flight_data.get('OperationalNumber', ''),
                            'local_date': (assignment.get('StartDateLocal') or '')[:10],
                            'gate_key': f"{flight_data.get('CommercialFlightNumber', '')}_{flight_data.get('OperationalNumber', '')}_{flight_data.get('ScheduledDepartureDate', '')}"
                        })
                    else:
                        assignments.append({
                            'is_flight': False,
                            'activity_code': (assignment.get('ActivityCode') or '').strip() or 'DUTY',
                            'start_time': (assignment.get('StartDateLocal') or '')[11:16] or 'N/A',
                            'end_time': (assignment.get('EndDateLocal') or '')[11:16] or 'N/A'
                        })

                calendar_day = {
                    'date': date_str,
                    'day_number': current_date.day,
                    'weekend': current_date.weekday() >= 5,
                    'assignments': assignments
                }
                break

        if not calendar_day and current_date.month == first_day.month:
            calendar_day = {
                'date': date_str,
                'day_number': current_date.day,
                'weekend': current_date.weekday() >= 5,
                'assignments': []
            }
        calendar_days.append(calendar_day)

    return calendar_days


def get_month_name(year, month):
    return datetime(year, month, 1).strftime('%B %Y')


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


def merge_actual(existing, incoming, start, end):
    kept = [a for a in clean_entries(existing) if not (start <= (a.get('StartDate') or '')[:10] <= end)]
    merged = kept + incoming
    merged.sort(key=lambda a: a.get('StartDate') or '')
    return merged


def save_actual_window(full_id, data, start, end):
    if start > end:
        raise ValueError("start is after end")
    incoming = [a for a in clean_entries(data) if start <= (a.get('StartDate') or '')[:10] <= end]
    path = colleague_path(full_id)
    with _file_lock:
        existing = []
        if os.path.exists(path):
            existing = read_roster_file(path)
            if existing is None:
                raise RuntimeError(f"Saved roster for {full_id} is unreadable. Fix or delete {path}.")
        merged = merge_actual(existing, incoming, start, end)
        write_roster_file(path, merged)
    logger.info(f"Saved {len(incoming)} records in {start}..{end} for {full_id}; total {len(merged)}")
    return {'window': [start, end], 'saved_in_window': len(incoming), 'total': len(merged)}


# ---- Request queue ----

def month_has_data(assignments, year, month):
    if not assignments:
        return False
    want = f"{year:04d}-{month:02d}"
    for a in clean_entries(assignments):
        if (a.get('StartDate') or '')[:7] == want:
            return True
    return False


def should_request(full_id, assignments, year, month, now):
    month_start = f"{year:04d}-{month:02d}-01"
    current_month_start = now.strftime('%Y-%m-01')
    if month_start >= current_month_start:
        return True
    if fetched_recently(full_id, month_start):
        return False
    if month_has_data(assignments, year, month):
        return False
    return True


def enqueue_request(full_id, month_start):
    now_iso = utc_minus_5().isoformat()
    cutoff = (utc_minus_5() - timedelta(minutes=PENDING_TTL_MINUTES)).isoformat()
    with _pending_lock:
        for j in list(PENDING.values()):
            if j["status"] == "pending" and j["created"] < cutoff:
                j["status"] = "expired"
                logger.info(f"Expired pending job {j['id']} for {j['crew_id']} {j['date']}")

        for job in PENDING.values():
            if (job["crew_id"] == full_id
                    and job["date"] == month_start
                    and job["status"] in ("pending", "claimed")):
                return job

        for j in PENDING.values():
            if (j["crew_id"] == full_id
                    and j["date"] != month_start
                    and j["status"] == "pending"):
                j["status"] = "cancelled"
                logger.info(f"Cancelled pending {j['id']} for {j['crew_id']} {j['date']} (superseded by {month_start})")

        job = {
            "id": uuid.uuid4().hex,
            "crew_id": full_id,
            "date": month_start,
            "status": "pending",
            "created": now_iso,
            "claimed_at": None,
        }
        PENDING[job["id"]] = job
        logger.info(f"Queued request {job['id']} FULL_ID={full_id} month={month_start}")
        return job


def find_active_job(full_id):
    with _pending_lock:
        for j in PENDING.values():
            if j["crew_id"] == full_id and j["status"] in ("pending", "claimed"):
                return j
    return None


def close_request(request_id):
    if not request_id:
        return
    with _pending_lock:
        job = PENDING.get(request_id)
        if job:
            job["status"] = "done"


# ========== ROUTES ==========

@app.route('/')
def index():
    return redirect(url_for('calendar_view'))


@app.route('/mac/heartbeat', methods=['POST'])
def mac_heartbeat():
    body = request.get_json(silent=True) or {}
    with _mac_lock:
        MAC_STATE["ready"] = bool(body.get("ready"))
        MAC_STATE["url"] = str(body.get("url") or "")
        MAC_STATE["note"] = str(body.get("note") or "")
        MAC_STATE["last_seen"] = utc_minus_5().isoformat()
    return jsonify({"success": True})


@app.route('/mac/status')
def mac_status():
    snap = mac_snapshot()
    snap["is_fresh"] = mac_is_ready()
    return jsonify({"success": True, **snap})


@app.route('/upload', methods=['GET', 'POST'])
def upload():
    if request.method == 'GET':
        return render_template('upload.html')

    request_id = None
    unique_id = None
    if request.is_json:
        req_data = request.get_json(silent=True)
        if not isinstance(req_data, dict):
            return jsonify({"success": False, "error": "Invalid JSON payload"}), 400
            
        data = req_data.get('data')
        full_id = req_data.get('crew_id') # This is the FULL ID (e.g. 1032385184)
        if not full_id:
            return jsonify({"success": False, "error": "Missing crew_id"}), 400
        full_id = str(full_id)
        
        unique_id = req_data.get('unique_id') # This is the UNIQUE ID (e.g. 32385184)
        request_id = req_data.get('request_id')
        error = None
    else:
        data, error = read_json_input('capture', 'pasted')
        full_id = (request.form.get('crew_id') or '').strip()
        if not full_id:
            return "Missing crew ID", 400

    if error:
        logger.error(f"Error reading input: {error}")
        return error, 400
    if not valid_crew_id(full_id):
        return "Invalid crew ID", 400
    if not isinstance(data, list):
        return "Expected the assignments list from GetAssignementsByUser", 400

    remember_ids(full_id, unique_id)

    SCHEDULE_STATE["assignments"] = data
    SCHEDULE_STATE["crew_id"] = full_id

    dates = [(a.get('StartDate') or '')[:10] for a in clean_entries(data) if a.get('StartDate')]
    if dates:
        try:
            result = save_actual_window(full_id, data, min(dates), max(dates))
            logger.info(f"Upload saved for FULL_ID {full_id}: {result}")
            
            current_month_start = utc_minus_5().strftime('%Y-%m-01')
            for ym in {(d[:7] + "-01") for d in dates}:
                if ym < current_month_start:
                    record_fetch(full_id, ym)
                else:
                    logger.info(f"Ignoring cache record for {ym} (present/future)")
                    
        except (ValueError, RuntimeError) as e:
            logger.error(f"Upload failed for FULL_ID {full_id}: {e}")
            if request.is_json:
                return jsonify({"success": False, "error": str(e)}), 500
            return str(e), 500

    close_request(request_id)

    if request.is_json:
        return jsonify({"success": True, "message": f"Saved {len(data)} assignments for {full_id}"})
    return redirect(url_for('calendar_view'))


@app.route('/upload/scheduled', methods=['POST'])
def upload_scheduled():
    data, error = read_json_input('scheduled_file', 'scheduled_pasted')
    if error:
        return error, 400
    if not isinstance(data, list):
        return "Expected the assignments list from GetAssignementsByUser", 400
    SCHEDULE_STATE["scheduled"] = data
    logger.info(f"Loaded scheduled roster ({len(data)} assignments)")
    return redirect(url_for('calendar_view'))


@app.route('/requests/pending')
def requests_pending():
    with _pending_lock:
        pending = sorted(
            (j for j in PENDING.values() if j["status"] == "pending"),
            key=lambda j: j["created"],
        )
        if not pending:
            return jsonify({"request": None})
        job = pending[0]
        job["status"] = "claimed"
        job["claimed_at"] = utc_minus_5().isoformat()
        return jsonify({"request": {
            "id": job["id"], "crew_id": job["crew_id"], "date": job["date"]
        }})


@app.route('/requests/<req_id>')
def request_status(req_id):
    with _pending_lock:
        job = PENDING.get(req_id)
        if not job:
            return jsonify({"success": False, "error": "unknown"}), 404
        now = utc_minus_5()
        created = datetime.fromisoformat(job["created"]) if job.get("created") else now
        claimed = datetime.fromisoformat(job["claimed_at"]) if job.get("claimed_at") else None
        return jsonify({
            "success": True,
            "status": job["status"],
            "age_seconds": int((now - created).total_seconds()),
            "claimed_seconds_ago": int((now - claimed).total_seconds()) if claimed else None,
        })


@app.route('/requests/<req_id>/complete', methods=['POST'])
def requests_complete(req_id):
    with _pending_lock:
        job = PENDING.get(req_id)
        if not job:
            return jsonify({"success": False, "error": "unknown request"}), 404
        body = request.get_json(silent=True) or {}
        job["status"] = "error" if body.get("error") else "done"
    return jsonify({"success": True})


@app.route('/requests/<req_id>/requeue', methods=['POST'])
def requests_requeue(req_id):
    with _pending_lock:
        job = PENDING.get(req_id)
        if not job:
            return jsonify({"success": False, "error": "unknown request"}), 404
        job["status"] = "pending"
        job["claimed_at"] = None
    return jsonify({"success": True})


@app.route('/refresh')
def refresh_month():
    now = utc_minus_5()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)
    crew = request.args.get('crew')

    if crew is not None:
        if not valid_crew_id(crew):
            return "Invalid crew ID", 400
        full_id = crew
    else:
        full_id = SCHEDULE_STATE["crew_id"]
        if not full_id:
            return "No default crew ID set", 400

    if mac_is_ready():
        job = enqueue_request(full_id, f"{year:04d}-{month:02d}-01")
        logger.info(f"Force-refresh {job['id']} FULL_ID={full_id} {year}-{month:02d}")
    else:
        logger.info(f"Force-refresh skipped for {full_id} {year}-{month:02d} — Mac not ready")

    args = {'year': year, 'month': month}
    if crew is not None:
        args['crew'] = crew
    return redirect(url_for('calendar_view', **args))


@app.route('/calendar')
def calendar_view():
    now = utc_minus_5()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)

    crew = request.args.get('crew')
    if crew is not None:
        if not valid_crew_id(crew):
            return "Invalid crew ID", 400
        saved = read_roster_with_fallback(crew)
        if saved is None:
            return f"No readable saved roster for {crew}", 404
        assignments = clean_entries(saved)
        banner = f"Displaying saved roster for {crew}"
        view = 'colleague'
    else:
        assignments = None
        banner = None
        view = None

    actual_data = load_actual()
    has_actual = actual_data is not None
    has_scheduled = SCHEDULE_STATE["scheduled"] is not None

    if view != 'colleague':
        view = request.args.get('view')
        if view not in ('actual', 'scheduled'):
            view = 'actual' if has_actual else 'scheduled'
        if view == 'actual' and not has_actual:
            view = 'scheduled'

    if view == 'colleague':
        pass
    elif view == 'actual':
        assignments = actual_data
        banner = "Displaying actual roster"
    else:
        assignments = load_scheduled_roster()
        banner = ("Displaying scheduled roster" if has_scheduled
                  else "Displaying scheduled, no scheduled roster loaded")

    toggle_url = toggle_label = None
    if has_actual and view != 'colleague':
        target = 'scheduled' if view == 'actual' else 'actual'
        args = request.args.to_dict()
        args['view'] = target
        toggle_url = url_for('calendar_view', **args)
        toggle_label = "Show scheduled" if target == 'scheduled' else "Show actual"

    schedule_data = transform_assignments_to_calendar_data(assignments, year, month)
    month_calendars = [create_calendar_view_data(schedule_data[0])]

    total_days = len(schedule_data[0])
    total_assignments = sum(len(day.get('AssignementList', [])) for day in schedule_data[0])

    actual_minutes = 0
    scheduled_minutes = 0
    for day in schedule_data[0]:
        for assignment in clean_entries(day.get('AssignementList', [])):
            fd = assignment.get('FlighAssignement') or {}
            if fd and fd.get('CommercialFlightNumber') != "XXX":
                actual_minutes += fd.get('Duration') or 0
                scheduled_minutes += fd.get('ScheduledDuration') or 0

    # ---- Fetch banner ----
    data_in_month = month_has_data(assignments, year, month)
    req_full_id = crew if view == 'colleague' else (SCHEDULE_STATE["crew_id"] or "")
    month_start = f"{year:04d}-{month:02d}-01"

    mac_ready = mac_is_ready()
    active_job = find_active_job(req_full_id) if req_full_id else None

    pending_request_id = None
    pending_status = None
    pending_age = None
    fetch_banner = None
    fetch_is_live = False
    mac_not_ready = False

    if not mac_ready:
        mac_not_ready = True
        fetch_banner = "MAC NOT READY — open the Mac poller and log in"
    elif active_job and active_job["date"] == month_start:
        pending_request_id = active_job["id"]
        pending_status = active_job["status"]
        pending_age = int((now - datetime.fromisoformat(active_job["created"])).total_seconds())
        fetch_is_live = True
        fetch_banner = (f"Refreshing {get_month_name(year, month)} from the Mac…"
                        if data_in_month else
                        f"Fetching {get_month_name(year, month)} from the Mac…")
    elif req_full_id and should_request(req_full_id, assignments, year, month, now):
        job = enqueue_request(req_full_id, month_start)
        pending_request_id = job["id"]
        pending_status = job["status"]
        pending_age = 0
        fetch_is_live = True
        fetch_banner = (f"Refreshing {get_month_name(year, month)} from the Mac…"
                        if data_in_month else
                        f"Fetching {get_month_name(year, month)} from the Mac…")
    elif active_job:
        fetch_banner = f"Showing saved (cached) data for {get_month_name(year, month)} (Mac busy with another month)"
    else:
        fetch_banner = f"Showing saved (cached) data for {get_month_name(year, month)}"

    html = render_template('calendar_view.html',
        schedule_data=schedule_data,
        last_fetch=None,
        total_days=total_days,
        total_assignments=total_assignments,
        refresh_message=banner,
        current_crew_id=SCHEDULE_STATE["crew_id"] or "",
        month_names=[get_month_name(year, month)],
        month_calendars=month_calendars,
        current_date=now.strftime('%Y-%m-%d'),
        current_month_index=0,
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
        fetch_banner=fetch_banner,
        fetch_is_live=fetch_is_live,
        mac_not_ready=mac_not_ready,
        pending_request_id=pending_request_id or "",
        pending_status=pending_status or "",
        pending_age=pending_age or 0,
    )
    
    response = make_response(html)
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/colleague/<crew_id>/actual', methods=['POST'])
def save_colleague_actual(crew_id):
    if not valid_crew_id(crew_id):
        return jsonify({'success': False, 'error': 'Invalid crew ID'}), 400
    start = request.args.get('start', '')
    end = request.args.get('end', '')
    try:
        datetime.strptime(start, '%Y-%m-%d')
        datetime.strptime(end, '%Y-%m-%d')
    except ValueError:
        return jsonify({'success': False, 'error': 'start and end must be YYYY-MM-DD'}), 400
    if start > end:
        return jsonify({'success': False, 'error': 'start is after end'}), 400
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({'success': False, 'error': 'Expected the assignments list'}), 400
    try:
        result = save_actual_window(crew_id, data, start, end)
    except (ValueError, RuntimeError) as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    return jsonify({'success': True, 'crew_id': crew_id, **result})


@app.route('/colleague/<crew_id>')
def read_colleague(crew_id):
    if not valid_crew_id(crew_id):
        return jsonify({'success': False, 'error': 'Invalid crew ID'}), 400
    saved = read_roster_with_fallback(crew_id)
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
                 if name.endswith('.json') and name[:-5] != 'id_map' and valid_crew_id(name[:-5]))
    return jsonify({'crew_ids': ids})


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