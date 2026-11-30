#!/usr/bin/env python3
"""
Crew schedule and passenger list viewer. Data comes from uploads only.
The app makes no calls to Avianca.
"""

import os
import json
import logging
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for, jsonify
from flask_cors import CORS

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
app = Flask(__name__)
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)

SCHEDULE_STATE = {
    "scheduled": None,       # published roster (uploaded), list from GetAssignementsByUser
    "assignments": None,     # actual roster (uploaded), same format
    "crew_id": None,
}

PAX_STATE = {
    "data": None,            # response object from consulta_pasajeros
}

# Colleague rosters are saved as <crew_id>.json. On Koyeb, point DATA_DIR at a
# persistent volume mount so the files survive redeploys.
DATA_DIR = os.environ.get("DATA_DIR", "data")
os.makedirs(DATA_DIR, exist_ok=True)

OWN_CREW_ID = "32385184"


def valid_crew_id(value):
    return bool(value) and value.isdigit() and 4 <= len(value) <= 10


def colleague_path(crew_id):
    return os.path.join(DATA_DIR, f"{crew_id}.json")


def load_actual():
    """Your actual roster: the saved file if the backfill made one, else the manual upload."""
    if os.path.exists(colleague_path(OWN_CREW_ID)):
        with open(colleague_path(OWN_CREW_ID), encoding='utf-8') as f:
            return json.load(f)
    return SCHEDULE_STATE["assignments"]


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


def get_utc_minus_5():
    return datetime.utcnow() - timedelta(hours=5)


def actual_cutoff():
    """Latest date that counts as actual: yesterday, in Colombia time."""
    return (get_utc_minus_5() - timedelta(days=1)).strftime('%Y-%m-%d')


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
    for assignment in assignments_data:
        if assignment and assignment.get('StartDate'):
            try:
                date_str = assignment['StartDate'][:10]
                date_obj = datetime.strptime(date_str, '%Y-%m-%d')
                if date_obj.year == year and date_obj.month == month:
                    if date_str not in days_dict:
                        days_dict[date_str] = {'StartDate': assignment['StartDate'], 'Dem': '', 'AssignementList': []}
                    days_dict[date_str]['AssignementList'].append(assignment)
            except (ValueError, KeyError):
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
            if day_data and day_data.get('StartDate', '').startswith(date_str):
                assignments = []
                for assignment in day_data.get('AssignementList', []):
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
    """Returns (data, error). Uses pasted text if present, otherwise the file."""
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
    """Replace the entries dated start..end with incoming ones, keep the rest, sort by date."""
    kept = [a for a in existing if not (start <= (a.get('StartDate') or '')[:10] <= end)]
    merged = kept + incoming
    merged.sort(key=lambda a: a.get('StartDate') or '')
    return merged


def save_actual_window(crew_id, data, start, end):
    """Shared by the backfill route and the upload: same filter, merge, write."""
    logger.info(f"DEBUG: save_actual_window called for {crew_id}, window {start} to {end}")
    if start > end:
        logger.warning(f"DEBUG: start date {start} is after end date {end}")
        return None
    
    incoming = [a for a in data if start <= (a.get('StartDate') or '')[:10] <= end]
    logger.info(f"DEBUG: Found {len(incoming)} incoming records matching the window")
    
    path = colleague_path(crew_id)
    existing = []
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            existing = json.load(f)
        logger.info(f"DEBUG: Found existing file with {len(existing)} records")
    else:
        logger.info(f"DEBUG: No existing file found at {path}. Creating new.")
        
    merged = merge_actual(existing, incoming, start, end)
    
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump(merged, f)
        logger.info(f"DEBUG: Successfully wrote {len(merged)} total records to {path}")
    except Exception as e:
        logger.error(f"DEBUG: Failed to write file: {e}")
        return None
        
    return {'window': [start, end], 'saved_in_window': len(incoming), 'total': len(merged)}


# ========== ROUTES ==========

@app.route('/')
def index():
    return redirect(url_for('calendar_view'))


@app.route('/upload', methods=['GET', 'POST'])
def upload():
    if request.method == 'GET':
        return render_template('upload.html')

    if request.is_json:
        logger.info("DEBUG: Received JSON request from bookmarklet")
        req_data = request.get_json()
        data = req_data.get('data')
        crew_id = req_data.get('crew_id', OWN_CREW_ID)
        error = None
        
        if data and len(data) > 0:
            logger.info(f"DEBUG: Payload contains {len(data)} items.")
            logger.info(f"DEBUG: First item StartDate: {data[0].get('StartDate')}")
        else:
            logger.warning("DEBUG: Payload is empty or not a list")
            
    else:
        logger.info("DEBUG: Received Form request (manual upload)")
        data, error = read_json_input('capture', 'pasted')
        crew_id = (request.form.get('crew_id') or '').strip() or OWN_CREW_ID

    if error:
        logger.error(f"DEBUG: Error reading input: {error}")
        return error, 400
    if not isinstance(data, list):
        logger.error("DEBUG: Data is not a list")
        return "Expected the assignments list from GetAssignementsByUser", 400

    SCHEDULE_STATE["assignments"] = data
    SCHEDULE_STATE["crew_id"] = crew_id

    if data:
        dates = [(a.get('StartDate') or '')[:10] for a in data if a and a.get('StartDate')]
        logger.info(f"DEBUG: Extracted {len(dates)} valid date strings. Sample: {dates[:3]}")
        
        if dates:
            start_date = min(dates)
            end_date = max(dates)
            logger.info(f"DEBUG: Calculated save window: {start_date} to {end_date}")
            
            result = save_actual_window(crew_id, data, start_date, end_date)
            if result:
                logger.info(f"Upload saved to history for crew {crew_id}: {result}")
            else:
                logger.warning("DEBUG: save_actual_window returned None (check logs above)")
        else:
            logger.warning("DEBUG: No valid dates found in the payload")

    logger.info(f"Loaded {len(data)} actual assignments for crew {crew_id}")

    if request.is_json:
        return jsonify({"success": True, "message": f"Saved {len(data)} assignments for {crew_id}"})
        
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


@app.route('/calendar')
def calendar_view():
    now = get_utc_minus_5()
    year = request.args.get('year', type=int, default=now.year)
    month = request.args.get('month', type=int, default=now.month)

    # ?crew=<id> shows a saved colleague roster instead of your own
    crew = request.args.get('crew')
    if crew is not None:
        if not valid_crew_id(crew):
            return "Invalid crew ID", 400
        if not os.path.exists(colleague_path(crew)):
            return f"No saved roster for {crew}", 404
        with open(colleague_path(crew), encoding='utf-8') as f:
            colleague_assignments = json.load(f)
        assignments = colleague_assignments
        banner = f"Displaying saved roster for {crew}"
        view = 'colleague'
    else:
        assignments = None
        banner = None
        view = None

    actual_data = load_actual()
    has_actual = actual_data is not None
    has_scheduled = SCHEDULE_STATE["scheduled"] is not None

    # view=actual|scheduled comes from the toggle button; default is actual when loaded
    if view != 'colleague':
        view = request.args.get('view')
        if view not in ('actual', 'scheduled'):
            view = 'actual' if has_actual else 'scheduled'
        if view == 'actual' and not has_actual:
            view = 'scheduled'

    if view == 'colleague':
        pass  # assignments and banner already set above
    elif view == 'actual':
        assignments = actual_data
        banner = "Displaying actual roster"
    else:
        assignments = load_scheduled_roster()
        banner = ("Displaying scheduled roster" if has_scheduled
                  else "Displaying scheduled, no scheduled roster loaded")

    # Toggle button: switch to the other roster, keeping year and month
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
        for assignment in day.get('AssignementList', []):
            fd = assignment.get('FlighAssignement') or {}
            if fd and fd.get('CommercialFlightNumber') != "XXX":
                actual_minutes += fd.get('Duration') or 0
                scheduled_minutes += fd.get('ScheduledDuration') or 0

    return render_template('calendar_view.html',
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
    )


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

    result = save_actual_window(crew_id, data, start, end)
    if result is None:
        return jsonify({'success': False, 'error': 'Window is entirely in the future'}), 400
    return jsonify({'success': True, 'crew_id': crew_id, **result})


@app.route('/colleague/<crew_id>')
def read_colleague(crew_id):
    if not valid_crew_id(crew_id):
        return jsonify({'success': False, 'error': 'Invalid crew ID'}), 400
    path = colleague_path(crew_id)
    if not os.path.exists(path):
        return jsonify({'success': False, 'error': 'No saved roster'}), 404
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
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
                 if name.endswith('.json') and valid_crew_id(name[:-5]))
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
