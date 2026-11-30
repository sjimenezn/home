#!/usr/bin/env python3
"""
Crew schedule and passenger list viewer. Data comes from uploads only.
The app makes no calls to Avianca.
"""

import os
import json
import logging
from datetime import datetime, timedelta
from flask import Flask, render_template, request, redirect, url_for

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
app = Flask(__name__)

SCHEDULE_STATE = {
    "scheduled": None,       # published roster (uploaded), list from GetAssignementsByUser
    "assignments": None,     # actual roster (uploaded), same format
    "crew_id": None,
}

PAX_STATE = {
    "data": None,            # response object from consulta_pasajeros
}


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


# ========== ROUTES ==========

@app.route('/')
def index():
    return redirect(url_for('calendar_view'))


@app.route('/upload', methods=['GET', 'POST'])
def upload():
    if request.method == 'GET':
        return render_template('upload.html')

    data, error = read_json_input('capture', 'pasted')
    if error:
        return error, 400
    if not isinstance(data, list):
        return "Expected the assignments list from GetAssignementsByUser", 400

    SCHEDULE_STATE["assignments"] = data
    SCHEDULE_STATE["crew_id"] = (request.form.get('crew_id') or '').strip() or None
    logger.info(f"Loaded {len(data)} actual assignments")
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

    has_actual = SCHEDULE_STATE["assignments"] is not None
    has_scheduled = SCHEDULE_STATE["scheduled"] is not None

    # view=actual|scheduled comes from the toggle button; default is actual when loaded
    view = request.args.get('view')
    if view not in ('actual', 'scheduled'):
        view = 'actual' if has_actual else 'scheduled'
    if view == 'actual' and not has_actual:
        view = 'scheduled'

    if view == 'actual':
        assignments = SCHEDULE_STATE["assignments"]
        banner = "Displaying actual roster"
    else:
        assignments = load_scheduled_roster()
        banner = ("Displaying scheduled roster" if has_scheduled
                  else "Displaying scheduled, no scheduled roster loaded")

    # Toggle button: switch to the other roster, keeping year and month
    toggle_url = toggle_label = None
    if has_actual:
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