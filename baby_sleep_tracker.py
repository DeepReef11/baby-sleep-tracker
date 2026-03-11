#!/usr/bin/env python3
"""
Baby Sleep Tracker for Home Assistant.

Tracks baby nap/sleep sessions via an input_boolean toggle in HA.
Stores data in SQLite, pushes sensor states to HA via REST API.

Toggle ON = sleep start, Toggle OFF = sleep end.
Cancel button undoes the last toggle action.

Night sleep (starting after 19:00) counts toward the next day's total.

Runs as a systemd service on Odroid N2 alongside Home Assistant.

Dependencies: Python 3.11+ stdlib only (no pip packages required).
"""

import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse, parse_qs, parse_qsl
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LISTEN_PORT = 7201
DB_PATH = Path("/home/services/baby-sleep/baby_sleep.db")
POLL_INTERVAL = 5  # seconds between state checks
SENSOR_UPDATE_INTERVAL = 10  # seconds between current duration updates while sleeping

HA_URL = "http://localhost:8123"
HA_TOKEN_PATH = Path("/home/services/homeassistant/config/scripts/.ha_token")

# HA entities
TOGGLE_ENTITY = "input_boolean.baby_sleep_toggle"
CANCEL_ENTITY = "input_boolean.baby_sleep_cancel"
NAP_ALERT_ENTITY = "input_number.baby_nap_alert_hours"

EVENT_TYPES = {
    "poop": {"entity": "input_button.baby_poop", "emoji": "\U0001f4a9"},
    "bath": {"entity": "input_button.baby_bath", "emoji": "\U0001f6c1"},
}

# Sensors pushed by this service
SENSOR_STATUS = "sensor.baby_sleep_status"
SENSOR_CURRENT = "sensor.baby_sleep_current"
SENSOR_LAST = "sensor.baby_sleep_last"
SENSOR_AVERAGE = "sensor.baby_sleep_average"
SENSOR_START = "sensor.baby_sleep_start"
SENSOR_TODAY = "sensor.baby_sleep_today"
SENSOR_MANAGER = "sensor.baby_sleep_manager"

# Night sleep cutoff — sleep starting at or after this hour counts as next day
NIGHT_CUTOFF_HOUR = 19

# Filter threshold for average computation
MAX_DURATION_HOURS = 15
MAX_DURATION_SECONDS = MAX_DURATION_HOURS * 3600

# Nap alert: only for sleeps starting between these hours
NAP_ALERT_START_HOUR = 8
NAP_ALERT_END_HOUR = 19

# Notification targets
NOTIFY_TARGETS = ["mobile_app_pixel_8_jo", "mobile_app_pixel_9a"]

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("baby-sleep")

# ---------------------------------------------------------------------------
# Home Assistant API Client
# ---------------------------------------------------------------------------

_ha_token = None


def ha_token():
    global _ha_token
    if _ha_token is None:
        _ha_token = HA_TOKEN_PATH.read_text().strip()
    return _ha_token


def ha_request(method, path, data=None):
    """Make an authenticated request to the HA REST API."""
    url = f"{HA_URL}{path}"
    body = json.dumps(data).encode() if data else None
    req = Request(
        url, data=body, method=method,
        headers={
            "Authorization": f"Bearer {ha_token()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=15) as resp:
            return json.loads(resp.read()) if resp.status == 200 else None
    except HTTPError as e:
        error_body = ""
        try:
            error_body = e.read().decode()[:200]
        except Exception:
            pass
        log.error(f"HA API error {method} {path}: {e} — {error_body}")
        return None
    except (URLError, json.JSONDecodeError) as e:
        log.error(f"HA API error {method} {path}: {e}")
        return None


def wait_for_ha(timeout=300):
    """Block until HA API is reachable."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            req = Request(
                f"{HA_URL}/api/",
                headers={"Authorization": f"Bearer {ha_token()}"},
            )
            with urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    log.info("Home Assistant API is reachable")
                    return True
        except Exception:
            pass
        log.info("Waiting for Home Assistant API...")
        time.sleep(5)
    log.error("Timed out waiting for Home Assistant API")
    return False


def ha_get_state(entity_id):
    """Get the state of an HA entity. Returns state string or None."""
    result = ha_request("GET", f"/api/states/{entity_id}")
    if result:
        return result.get("state")
    return None


def ha_set_state(entity_id, state, attributes=None):
    """Set/create an HA entity state."""
    data = {"state": str(state)}
    if attributes:
        data["attributes"] = attributes
    return ha_request("POST", f"/api/states/{entity_id}", data)


def ha_call_service(domain, service, data=None):
    """Call an HA service."""
    path = f"/api/services/{domain}/{service}"
    return ha_request("POST", path, data or {})


def ha_notify(title, message):
    """Send notification to all configured devices."""
    for target in NOTIFY_TARGETS:
        ha_call_service("notify", target, {
            "title": title,
            "message": message,
        })


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

_db_lock = threading.Lock()


def get_db():
    """Get a thread-local database connection."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    """Create tables if they don't exist."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sleep_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                start_time TEXT NOT NULL,
                end_time TEXT,
                duration_seconds INTEGER,
                cancelled INTEGER DEFAULT 0
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sleep_start
            ON sleep_entries(start_time)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_sleep_active
            ON sleep_entries(cancelled, end_time)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                event_time TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_events_time
            ON events(event_time)
        """)
    log.info(f"Database initialized at {DB_PATH}")


def get_active_sleep():
    """Get the currently active (open) sleep entry, or None."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM sleep_entries
            WHERE end_time IS NULL AND cancelled = 0
            ORDER BY id DESC LIMIT 1
        """).fetchone()
    return dict(row) if row else None


def record_start(start_time=None):
    """Record a sleep start. Returns the new entry id."""
    if start_time is None:
        start_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        with get_db() as conn:
            cur = conn.execute(
                "INSERT INTO sleep_entries (start_time) VALUES (?)",
                (start_time,)
            )
            entry_id = cur.lastrowid
    log.info(f"Sleep started at {start_time} (id={entry_id})")
    return entry_id


def record_end(end_time=None):
    """Record sleep end for the active entry. Returns duration_seconds or None."""
    active = get_active_sleep()
    if not active:
        log.warning("No active sleep to end")
        return None

    if end_time is None:
        end_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    start_dt = datetime.strptime(active["start_time"], "%Y-%m-%d %H:%M:%S")
    end_dt = datetime.strptime(end_time, "%Y-%m-%d %H:%M:%S")
    duration = int((end_dt - start_dt).total_seconds())

    with _db_lock:
        with get_db() as conn:
            conn.execute("""
                UPDATE sleep_entries
                SET end_time = ?, duration_seconds = ?
                WHERE id = ?
            """, (end_time, duration, active["id"]))

    log.info(f"Sleep ended at {end_time} — duration {format_duration(duration)} (id={active['id']})")
    return duration


def cancel_last():
    """
    Cancel/undo the last toggle action.
    Returns ("cancelled_start", entry) or ("cancelled_end", entry) or None.
    """
    active = get_active_sleep()
    if active:
        # Last action was a start — cancel it (delete the open entry)
        with _db_lock:
            with get_db() as conn:
                conn.execute(
                    "UPDATE sleep_entries SET cancelled = 1 WHERE id = ?",
                    (active["id"],)
                )
        log.info(f"Cancelled sleep start (id={active['id']})")
        return "cancelled_start", active

    # Last action was an end — find the most recent completed entry and reopen it
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM sleep_entries
            WHERE end_time IS NOT NULL AND cancelled = 0
            ORDER BY id DESC LIMIT 1
        """).fetchone()

    if not row:
        log.warning("Nothing to cancel")
        return None

    entry = dict(row)
    with _db_lock:
        with get_db() as conn:
            conn.execute("""
                UPDATE sleep_entries
                SET end_time = NULL, duration_seconds = NULL
                WHERE id = ?
            """, (entry["id"],))

    log.info(f"Cancelled sleep end — reopened id={entry['id']}")
    return "cancelled_end", entry


def get_last_completed():
    """Get the most recent completed sleep entry."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT * FROM sleep_entries
            WHERE end_time IS NOT NULL AND cancelled = 0
            ORDER BY id DESC LIMIT 1
        """).fetchone()
    return dict(row) if row else None


def get_average_duration():
    """Compute all-time average sleep duration, excluding >15h."""
    with get_db() as conn:
        row = conn.execute("""
            SELECT AVG(duration_seconds) as avg_dur, COUNT(*) as cnt
            FROM sleep_entries
            WHERE cancelled = 0
              AND duration_seconds IS NOT NULL
              AND duration_seconds <= ?
        """, (MAX_DURATION_SECONDS,)).fetchone()
    if row and row["avg_dur"] is not None:
        return int(row["avg_dur"]), row["cnt"]
    return None, 0


def get_history(days=7):
    """Get recent sleep entries."""
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM sleep_entries
            WHERE cancelled = 0 AND start_time >= ?
            ORDER BY start_time DESC
        """, (cutoff,)).fetchall()
    return [dict(r) for r in rows]


def get_entry_count():
    """Get total non-cancelled entry count."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) as cnt FROM sleep_entries WHERE cancelled = 0"
        ).fetchone()
    return row["cnt"] if row else 0


def sleep_day(start_time_str):
    """Determine which 'day' a sleep belongs to.
    Sleep starting at or after 19:00 counts as the next day."""
    dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S")
    if dt.hour >= NIGHT_CUTOFF_HOUR:
        return (dt + timedelta(days=1)).strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%d")


def is_night_sleep(start_time_str):
    """Check if a sleep started during night hours (>= 19:00 or < 8:00)."""
    dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S")
    return dt.hour >= NIGHT_CUTOFF_HOUR or dt.hour < NAP_ALERT_START_HOUR


def get_today_total():
    """Get total sleep seconds for today. Night sleep (started after 19:00 yesterday)
    counts toward today."""
    today = datetime.now().strftime("%Y-%m-%d")
    # Get all completed sleeps from yesterday 19:00 onward
    yesterday_cutoff = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d") + " 19:00:00"
    with get_db() as conn:
        rows = conn.execute("""
            SELECT start_time, duration_seconds FROM sleep_entries
            WHERE cancelled = 0
              AND duration_seconds IS NOT NULL
              AND duration_seconds > 0
              AND duration_seconds <= ?
              AND start_time >= ?
        """, (MAX_DURATION_SECONDS, yesterday_cutoff)).fetchall()

    total = 0
    for r in rows:
        if sleep_day(r["start_time"]) == today:
            total += r["duration_seconds"]

    # Add active sleep if it belongs to today
    active = get_active_sleep()
    if active and sleep_day(active["start_time"]) == today:
        start_dt = datetime.strptime(active["start_time"], "%Y-%m-%d %H:%M:%S")
        total += int((datetime.now() - start_dt).total_seconds())

    return total


def get_chart_data(days=7):
    """Get sleep entries grouped by logical day for charting.
    Night sleep (>= 19:00) counts toward the next day."""
    # Need extra day of data to capture previous night's sleep
    cutoff = (datetime.now() - timedelta(days=days + 1)).strftime("%Y-%m-%d 19:00:00")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT * FROM sleep_entries
            WHERE cancelled = 0
              AND duration_seconds IS NOT NULL
              AND duration_seconds > 0
              AND duration_seconds <= ?
              AND start_time >= ?
            ORDER BY start_time ASC
        """, (MAX_DURATION_SECONDS, cutoff)).fetchall()

    by_day = {}
    for r in rows:
        day = sleep_day(r["start_time"])
        entry = dict(r)
        entry["is_night"] = is_night_sleep(r["start_time"])
        by_day.setdefault(day, []).append(entry)
    return by_day


def add_event(event_type, event_time=None):
    """Record a poop/bath event."""
    if event_time is None:
        event_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO events (event_type, event_time) VALUES (?, ?)",
                (event_type, event_time)
            )
    log.info(f"Event recorded: {event_type} at {event_time}")


def get_events_by_day(days=7):
    """Get events grouped by day. Returns {date: {type: count}}."""
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with get_db() as conn:
        rows = conn.execute("""
            SELECT event_type, event_time FROM events
            WHERE event_time >= ?
            ORDER BY event_time ASC
        """, (cutoff,)).fetchall()
    by_day = {}
    for r in rows:
        day = r["event_time"][:10]
        by_day.setdefault(day, {})
        by_day[day].setdefault(r["event_type"], 0)
        by_day[day][r["event_type"]] += 1
    return by_day


# ---------------------------------------------------------------------------
# ICS Import
# ---------------------------------------------------------------------------

def import_ics(ics_path):
    """Import historical sleep data from HA's babysleep ICS file."""
    path = Path(ics_path)
    if not path.exists():
        log.error(f"ICS file not found: {ics_path}")
        return 0

    content = path.read_text()
    summaries = re.findall(r"SUMMARY:(.+)", content)

    events = []
    for s in summaries:
        parts = s.strip().split("|")
        if len(parts) < 2:
            continue
        dt_str = parts[0].strip()
        label = parts[1].strip()
        duration_str = parts[2].strip() if len(parts) > 2 else None
        events.append((dt_str, label, duration_str))

    ends = []
    for dt_str, label, dur_str in events:
        try:
            dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        if "in" in label.lower():  # Fin
            dur_seconds = None
            if dur_str:
                m = re.match(r"(\d+)h(\d+)", dur_str)
                if m:
                    dur_seconds = int(m.group(1)) * 3600 + int(m.group(2)) * 60
            ends.append((dt, dur_seconds))

    imported = 0
    existing_starts = set()
    with get_db() as conn:
        rows = conn.execute("SELECT start_time FROM sleep_entries").fetchall()
        existing_starts = {r["start_time"] for r in rows}

    with _db_lock:
        with get_db() as conn:
            for end_dt, dur_seconds in ends:
                if dur_seconds is None or dur_seconds <= 0:
                    continue
                start_dt = end_dt - timedelta(seconds=dur_seconds)
                start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
                end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")

                if start_str in existing_starts:
                    continue

                conn.execute("""
                    INSERT INTO sleep_entries (start_time, end_time, duration_seconds, cancelled)
                    VALUES (?, ?, ?, 0)
                """, (start_str, end_str, dur_seconds))
                existing_starts.add(start_str)
                imported += 1

    log.info(f"Imported {imported} sleep entries from ICS")
    return imported


# ---------------------------------------------------------------------------
# Duration Formatting
# ---------------------------------------------------------------------------

def format_duration(seconds):
    """Format seconds into human-readable duration like '1h30m'."""
    if seconds is None or seconds < 0:
        return "—"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    if hours > 0:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m"


def current_duration_seconds():
    """Get duration in seconds of the active sleep, or None."""
    active = get_active_sleep()
    if not active:
        return None
    start_dt = datetime.strptime(active["start_time"], "%Y-%m-%d %H:%M:%S")
    return int((datetime.now() - start_dt).total_seconds())


HA_WWW_DIR = Path("/home/services/homeassistant/config/www")


# ---------------------------------------------------------------------------
# Chart Generation
# ---------------------------------------------------------------------------

CHART_COLORS_DAY = [
    "#5B9BD5",  # blue
    "#FFC000",  # yellow/amber
    "#ED7D31",  # orange
    "#70AD47",  # green
    "#A855F7",  # purple
    "#F87171",  # red/coral
]

CHART_COLOR_NIGHT = "#3B4F6B"  # dark blue-grey for night sleep

WEEKDAY_FR = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]


def build_chart_html(days=7):
    """Build an HTML page with a stacked bar chart of sleep by day."""
    chart_data = get_chart_data(days)
    events_data = get_events_by_day(days)

    today = datetime.now().date()
    all_days = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        all_days.append(d.strftime("%Y-%m-%d"))

    # Find max total hours for Y-axis scaling
    max_hours = 0
    for day in all_days:
        entries = chart_data.get(day, [])
        total = sum(e["duration_seconds"] for e in entries)
        h = total / 3600
        if h > max_hours:
            max_hours = h
    max_hours = max(max_hours, 1)
    if max_hours <= 2:
        y_max = 2
    elif max_hours <= 4:
        y_max = 4
    elif max_hours <= 6:
        y_max = 6
    elif max_hours <= 8:
        y_max = 8
    elif max_hours <= 10:
        y_max = 10
    elif max_hours <= 14:
        y_max = 14
    else:
        y_max = int(max_hours) + 1

    # Build chart data as JSON for JS rendering
    chart_days = []
    # Compute rolling 7-day average for trend line
    day_totals = {}
    for day in all_days:
        entries = chart_data.get(day, [])
        day_totals[day] = sum(e["duration_seconds"] for e in entries) / 3600

    for idx, day in enumerate(all_days):
        d = datetime.strptime(day, "%Y-%m-%d")
        weekday = WEEKDAY_FR[d.weekday()]
        label = f"{weekday} {d.day}"
        entries = chart_data.get(day, [])
        naps = []
        day_color_idx = 0
        for e in entries:
            h = e["duration_seconds"] / 3600
            start = e["start_time"][11:16]
            dur_fmt = format_duration(e["duration_seconds"])
            if e.get("is_night"):
                color = CHART_COLOR_NIGHT
                nap_label = f"{start} ({dur_fmt}) nuit"
            else:
                color = CHART_COLORS_DAY[day_color_idx % len(CHART_COLORS_DAY)]
                day_color_idx += 1
                nap_label = f"{start} ({dur_fmt})"
            naps.append({
                "hours": round(h, 2),
                "color": color,
                "label": nap_label,
            })

        day_events = events_data.get(day, {})
        emojis = ""
        for evt_type, info in EVENT_TYPES.items():
            count = day_events.get(evt_type, 0)
            emojis += info["emoji"] * count

        # 7-day rolling average for trend
        window_start = max(0, idx - 6)
        window_days = all_days[window_start:idx + 1]
        window_vals = [day_totals.get(wd, 0) for wd in window_days if day_totals.get(wd, 0) > 0]
        trend = round(sum(window_vals) / len(window_vals), 2) if window_vals else None

        chart_days.append({
            "label": label,
            "naps": naps,
            "emojis": emojis,
            "trend": trend,
        })

    avg_dur, _ = get_average_duration()
    avg_hours = round(avg_dur / 3600, 2) if avg_dur else None

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="cache-control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="pragma" content="no-cache">
<meta http-equiv="expires" content="0">
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    background: #1c1c1e;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    color: #e0e0e0;
    padding: 12px 16px;
    height: 100vh;
    display: flex;
    flex-direction: column;
  }}
  .header {{
    display: flex;
    justify-content: center;
    gap: 8px;
    margin-bottom: 12px;
    flex-shrink: 0;
  }}
  .period-btn {{
    background: #2c2c2e;
    border: 1px solid #3a3a3c;
    color: #8e8e93;
    padding: 4px 14px;
    border-radius: 8px;
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.15s;
  }}
  .period-btn:hover {{ background: #3a3a3c; }}
  .period-btn.active {{
    background: #0a84ff22;
    border-color: #0a84ff;
    color: #0a84ff;
  }}
  .chart-container {{
    flex: 1;
    display: flex;
    align-items: flex-end;
    gap: 3px;
    border-bottom: 1px solid #3a3a3c;
    border-left: 1px solid #3a3a3c;
    padding-left: 30px;
    position: relative;
    min-height: 0;
  }}
  .y-axis {{
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    width: 28px;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    font-size: 10px;
    color: #636366;
    padding: 0 2px 16px 0;
    text-align: right;
  }}
  .y-axis span {{ display: block; line-height: 1; }}
  .bar-group {{
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    min-width: 0;
  }}
  .bar-stack {{
    width: 100%;
    max-width: 40px;
    display: flex;
    flex-direction: column-reverse;
    gap: 1px;
  }}
  .bar-segment {{
    width: 100%;
    border-radius: 3px;
    min-height: 0;
    position: relative;
    cursor: default;
    opacity: 0.9;
    transition: opacity 0.15s;
  }}
  .bar-segment:hover {{ opacity: 1; }}
  .bar-label {{
    font-size: 10px;
    color: #636366;
    margin-top: 4px;
    text-align: center;
    white-space: nowrap;
    font-weight: 500;
  }}
  .tooltip {{
    display: none;
    position: absolute;
    bottom: calc(100% + 4px);
    left: 50%;
    transform: translateX(-50%);
    background: #48484a;
    color: #f2f2f7;
    padding: 4px 8px;
    border-radius: 6px;
    font-size: 11px;
    white-space: nowrap;
    z-index: 10;
    pointer-events: none;
    box-shadow: 0 2px 8px rgba(0,0,0,0.4);
  }}
  .bar-segment:hover .tooltip {{ display: block; }}
  .avg-line {{
    position: absolute;
    left: 30px;
    right: 0;
    border-top: 1.5px dashed #ff9f0a66;
    pointer-events: none;
  }}
  .avg-label {{
    position: absolute;
    right: 4px;
    top: -14px;
    font-size: 9px;
    color: #ff9f0a;
    font-weight: 600;
  }}
  .emoji-row {{
    font-size: 13px;
    text-align: center;
    line-height: 1.1;
    margin-bottom: 2px;
    display: flex;
    flex-direction: column;
    align-items: center;
  }}
  .total-label {{
    font-size: 10px;
    color: #8e8e93;
    margin-bottom: 3px;
    text-align: center;
    font-weight: 500;
  }}
  .trend-canvas {{
    position: absolute;
    left: 30px;
    top: 0;
    right: 0;
    bottom: 16px;
    pointer-events: none;
  }}
</style>
</head>
<body>
<div class="header">
  <button class="period-btn{' active' if days == 7 else ''}" onclick="go(7)">7j</button>
  <button class="period-btn{' active' if days == 14 else ''}" onclick="go(14)">14j</button>
  <button class="period-btn{' active' if days == 30 else ''}" onclick="go(30)">30j</button>
</div>
<div class="chart-container" id="chart">
  <div class="y-axis" id="yaxis"></div>
  <canvas class="trend-canvas" id="trend"></canvas>
</div>
<script>
const DATA = {json.dumps(chart_days)};
const Y_MAX = {y_max};
const AVG_HOURS = {json.dumps(avg_hours)};
const CHART_H = document.getElementById('chart').clientHeight - 20;

function go(d) {{ window.location.href = '/local/sleep_chart_' + d + 'd_v3.html?t=' + Date.now(); }}
setTimeout(function() {{ window.location.reload(); }}, 300000);

const chart = document.getElementById('chart');
const yaxis = document.getElementById('yaxis');

// Y-axis labels
const steps = Y_MAX <= 4 ? Y_MAX : (Y_MAX <= 8 ? Y_MAX / 2 : Math.ceil(Y_MAX / 3));
const stepSize = Y_MAX / steps;
for (let i = steps; i >= 0; i--) {{
  const span = document.createElement('span');
  const val = i * stepSize;
  span.textContent = val % 1 === 0 ? val + 'h' : val.toFixed(1) + 'h';
  yaxis.appendChild(span);
}}

// Average line
if (AVG_HOURS !== null && AVG_HOURS <= Y_MAX) {{
  const pct = (AVG_HOURS / Y_MAX) * 100;
  const line = document.createElement('div');
  line.className = 'avg-line';
  line.style.bottom = pct + '%';
  const label = document.createElement('span');
  label.className = 'avg-label';
  label.textContent = 'moy';
  line.appendChild(label);
  chart.appendChild(line);
}}

// Bars
DATA.forEach(day => {{
  if (day.emojis) {{
    const emojiRow = document.createElement('div');
    emojiRow.className = 'emoji-row';
    emojiRow.textContent = day.emojis;
    chart.appendChild(emojiRow);
  }}

  const group = document.createElement('div');
  group.className = 'bar-group';

  const totalH = day.naps.reduce((s, n) => s + n.hours, 0);

  if (totalH > 0) {{
    const totalLabel = document.createElement('div');
    totalLabel.className = 'total-label';
    const th = Math.floor(totalH);
    const tm = Math.round((totalH - th) * 60);
    totalLabel.textContent = th > 0 ? th + 'h' + String(tm).padStart(2, '0') : tm + 'm';
    group.appendChild(totalLabel);
  }}

  const stack = document.createElement('div');
  stack.className = 'bar-stack';

  day.naps.forEach(nap => {{
    const seg = document.createElement('div');
    seg.className = 'bar-segment';
    const h = (nap.hours / Y_MAX) * CHART_H;
    seg.style.height = Math.max(h, 2) + 'px';
    seg.style.background = nap.color;

    const tip = document.createElement('span');
    tip.className = 'tooltip';
    tip.textContent = nap.label;
    seg.appendChild(tip);

    stack.appendChild(seg);
  }});

  group.appendChild(stack);

  const label = document.createElement('div');
  label.className = 'bar-label';
  label.textContent = day.label;
  group.appendChild(label);

  chart.appendChild(group);
}});

// Trend line on canvas
requestAnimationFrame(function() {{
  const canvas = document.getElementById('trend');
  const container = canvas.parentElement;
  const rect = canvas.getBoundingClientRect();
  canvas.width = rect.width;
  canvas.height = rect.height;
  const ctx = canvas.getContext('2d');
  const groups = container.querySelectorAll('.bar-group');
  if (groups.length === 0) return;

  const points = [];
  DATA.forEach((day, i) => {{
    if (day.trend !== null && i < groups.length) {{
      const g = groups[i];
      const gRect = g.getBoundingClientRect();
      const cRect = container.getBoundingClientRect();
      const x = (gRect.left + gRect.width / 2) - cRect.left - 30;
      const y = canvas.height - (day.trend / Y_MAX) * canvas.height;
      points.push({{x, y}});
    }}
  }});

  if (points.length > 1) {{
    ctx.beginPath();
    ctx.strokeStyle = '#30d158';
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.setLineDash([4, 3]);
    ctx.moveTo(points[0].x, points[0].y);
    for (let i = 1; i < points.length; i++) {{
      ctx.lineTo(points[i].x, points[i].y);
    }}
    ctx.stroke();
  }}
}});
</script>
</body>
</html>"""


def write_chart_files():
    """Write chart HTML files to HA's www dir for HTTPS-safe iframe access."""
    try:
        for days in (7, 14, 30):
            html = build_chart_html(days)
            path = HA_WWW_DIR / f"sleep_chart_{days}d_v3.html"
            path.write_text(html)
        log.info("Chart files updated in HA www dir")
    except Exception:
        log.exception("Failed to write chart files")


# ---------------------------------------------------------------------------
# Add Entry Form
# ---------------------------------------------------------------------------

def build_add_form_html():
    """Build an HTML form to add sleep entries manually."""
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    background: #1c1c1e;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    color: #e0e0e0;
    padding: 16px;
    display: flex;
    flex-direction: column;
    align-items: center;
  }}
  h2 {{ font-size: 16px; margin-bottom: 16px; font-weight: 600; color: #f2f2f7; }}
  .form-group {{
    margin-bottom: 12px;
    width: 100%;
    max-width: 280px;
  }}
  label {{
    display: block;
    font-size: 12px;
    color: #8e8e93;
    margin-bottom: 4px;
    font-weight: 500;
  }}
  input[type="date"], input[type="time"] {{
    width: 100%;
    padding: 8px 12px;
    background: #2c2c2e;
    border: 1px solid #3a3a3c;
    border-radius: 8px;
    color: #f2f2f7;
    font-size: 14px;
    -webkit-appearance: none;
  }}
  input:focus {{ outline: none; border-color: #0a84ff; }}
  .btn {{
    width: 100%;
    max-width: 280px;
    padding: 10px;
    background: #0a84ff;
    border: none;
    border-radius: 8px;
    color: white;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    margin-top: 8px;
    transition: background 0.15s;
  }}
  .btn:hover {{ background: #0070e0; }}
  .btn:disabled {{ background: #3a3a3c; color: #636366; cursor: not-allowed; }}
  .msg {{
    margin-top: 12px;
    font-size: 13px;
    text-align: center;
    min-height: 20px;
  }}
  .msg.ok {{ color: #30d158; }}
  .msg.err {{ color: #ff453a; }}
</style>
</head>
<body>
<h2>Ajouter une sieste</h2>
<div class="form-group">
  <label>Date</label>
  <input type="date" id="date" value="{today}">
</div>
<div class="form-group">
  <label>Heure de debut</label>
  <input type="time" id="start" value="13:00">
</div>
<div class="form-group">
  <label>Heure de fin</label>
  <input type="time" id="end" value="14:30">
</div>
<button class="btn" id="submit" onclick="submit()">Ajouter</button>
<div class="msg" id="msg"></div>
<script>
function submit() {{
  const date = document.getElementById('date').value;
  const start = document.getElementById('start').value;
  const end = document.getElementById('end').value;
  const msg = document.getElementById('msg');
  const btn = document.getElementById('submit');

  if (!date || !start || !end) {{
    msg.className = 'msg err';
    msg.textContent = 'Remplir tous les champs';
    return;
  }}

  const startDt = new Date(date + 'T' + start);
  const endDt = new Date(date + 'T' + end);
  if (endDt <= startDt) {{
    msg.className = 'msg err';
    msg.textContent = 'La fin doit etre apres le debut';
    return;
  }}

  btn.disabled = true;
  btn.textContent = '...';

  fetch('http://' + window.location.hostname + ':{LISTEN_PORT}/api/sleep/add', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{
      start: date + ' ' + start + ':00',
      end: date + ' ' + end + ':00'
    }})
  }})
  .then(r => r.json())
  .then(d => {{
    if (d.ok) {{
      msg.className = 'msg ok';
      msg.textContent = 'Ajoute: ' + d.duration;
      btn.disabled = false;
      btn.textContent = 'Ajouter';
    }} else {{
      msg.className = 'msg err';
      msg.textContent = d.error || 'Erreur';
      btn.disabled = false;
      btn.textContent = 'Ajouter';
    }}
  }})
  .catch(e => {{
    msg.className = 'msg err';
    msg.textContent = 'Erreur reseau';
    btn.disabled = false;
    btn.textContent = 'Ajouter';
  }});
}}
</script>
</body>
</html>"""


def write_form_file():
    """Write the add-entry form to HA's www dir."""
    try:
        path = HA_WWW_DIR / "sleep_add.html"
        path.write_text(build_add_form_html())
    except Exception:
        log.exception("Failed to write form file")


# ---------------------------------------------------------------------------
# Sensor Updates
# ---------------------------------------------------------------------------

def update_all_sensors():
    """Push all sensor states to HA."""
    active = get_active_sleep()
    last = get_last_completed()
    avg_dur, avg_count = get_average_duration()
    today_total = get_today_total()

    # Status sensor
    if active:
        start_dt = datetime.strptime(active["start_time"], "%Y-%m-%d %H:%M:%S")
        dur = int((datetime.now() - start_dt).total_seconds())
        start_time_fmt = active["start_time"][11:16]
        ha_set_state(SENSOR_STATUS, "sleeping", {
            "friendly_name": "Sieste",
            "icon": "mdi:sleep",
            "start_time": active["start_time"],
        })
        ha_set_state(SENSOR_CURRENT, format_duration(dur), {
            "friendly_name": "Sieste en cours",
            "icon": "mdi:timer-sand",
            "seconds": dur,
            "start_time": active["start_time"],
        })
        ha_set_state(SENSOR_START, start_time_fmt, {
            "friendly_name": "Debut sieste",
            "icon": "mdi:clock-start",
        })
    else:
        ha_set_state(SENSOR_STATUS, "awake", {
            "friendly_name": "Sieste",
            "icon": "mdi:baby-face-outline",
        })
        ha_set_state(SENSOR_CURRENT, "—", {
            "friendly_name": "Sieste en cours",
            "icon": "mdi:timer-sand-empty",
        })
        # Show last sleep's start time when not sleeping
        if last:
            ha_set_state(SENSOR_START, last["start_time"][11:16], {
                "friendly_name": "Derniere sieste",
                "icon": "mdi:clock-check-outline",
            })
        else:
            ha_set_state(SENSOR_START, "—", {
                "friendly_name": "Derniere sieste",
                "icon": "mdi:clock-check-outline",
            })

    # Last sleep sensor
    if last:
        ha_set_state(SENSOR_LAST, format_duration(last["duration_seconds"]), {
            "friendly_name": "Derniere sieste",
            "icon": "mdi:history",
            "start_time": last["start_time"],
            "end_time": last["end_time"],
            "seconds": last["duration_seconds"],
        })
    else:
        ha_set_state(SENSOR_LAST, "—", {
            "friendly_name": "Derniere sieste",
            "icon": "mdi:history",
        })

    # Average sensor
    if avg_dur is not None:
        ha_set_state(SENSOR_AVERAGE, format_duration(avg_dur), {
            "friendly_name": "Sieste moyenne",
            "icon": "mdi:chart-line",
            "seconds": avg_dur,
            "count": avg_count,
        })
    else:
        ha_set_state(SENSOR_AVERAGE, "—", {
            "friendly_name": "Sieste moyenne",
            "icon": "mdi:chart-line",
        })

    # Today total sensor
    ha_set_state(SENSOR_TODAY, format_duration(today_total), {
        "friendly_name": "Sommeil aujourd'hui",
        "icon": "mdi:sigma",
        "seconds": today_total,
    })

    # Regenerate chart files + form
    write_chart_files()
    write_form_file()


def update_current_sensor_only():
    """Update just the current duration sensor (called frequently during sleep)."""
    dur = current_duration_seconds()
    if dur is not None:
        ha_set_state(SENSOR_CURRENT, format_duration(dur), {
            "friendly_name": "Sieste en cours",
            "icon": "mdi:timer-sand",
            "seconds": dur,
        })
        # Also update today total with live sleep
        today_total = get_today_total()
        ha_set_state(SENSOR_TODAY, format_duration(today_total), {
            "friendly_name": "Sommeil aujourd'hui",
            "icon": "mdi:sigma",
            "seconds": today_total,
        })


# ---------------------------------------------------------------------------
# Nap Alert
# ---------------------------------------------------------------------------

_nap_alert_sent = False  # reset when sleep ends


def check_nap_alert():
    """Check if current nap exceeds alert threshold and send notification."""
    global _nap_alert_sent
    if _nap_alert_sent:
        return

    active = get_active_sleep()
    if not active:
        return

    # Only alert for daytime naps
    start_dt = datetime.strptime(active["start_time"], "%Y-%m-%d %H:%M:%S")
    if start_dt.hour < NAP_ALERT_START_HOUR or start_dt.hour >= NAP_ALERT_END_HOUR:
        return

    # Get threshold from HA slider
    threshold_str = ha_get_state(NAP_ALERT_ENTITY)
    if not threshold_str:
        return
    try:
        threshold_hours = float(threshold_str)
    except (ValueError, TypeError):
        return
    if threshold_hours <= 0:
        return

    threshold_seconds = int(threshold_hours * 3600)
    dur = int((datetime.now() - start_dt).total_seconds())

    if dur >= threshold_seconds:
        dur_fmt = format_duration(dur)
        ha_notify("Sieste longue", f"La sieste dure {dur_fmt} (seuil: {threshold_hours}h)")
        _nap_alert_sent = True
        log.info(f"Nap alert sent: {dur_fmt} >= {threshold_hours}h")


# ---------------------------------------------------------------------------
# Monitor Loop
# ---------------------------------------------------------------------------

_shutdown = threading.Event()
_last_toggle_state = None
_last_cancel_ts = None
_last_event_states = {}


def monitor_loop():
    """Main loop: polls toggle state, updates sensors."""
    global _last_toggle_state, _last_cancel_ts, _nap_alert_sent

    # Set manager sensor
    ha_set_state(SENSOR_MANAGER, "running", {
        "friendly_name": "Sleep Tracker",
        "icon": "mdi:heart-pulse",
    })

    # Sync initial state
    active = get_active_sleep()
    toggle = ha_get_state(TOGGLE_ENTITY)
    _last_toggle_state = toggle

    # Reconcile toggle vs DB on startup
    if active and toggle == "off":
        log.warning("Toggle is off but DB has active sleep — ending stale sleep")
        record_end()
    elif not active and toggle == "on":
        log.warning("Toggle is on but no active sleep in DB — starting new sleep")
        record_start()

    # Init event button states
    for evt_type, info in EVENT_TYPES.items():
        _last_event_states[evt_type] = ha_get_state(info["entity"])

    update_all_sensors()
    last_sensor_update = time.time()

    while not _shutdown.is_set():
        try:
            # Poll toggle
            toggle = ha_get_state(TOGGLE_ENTITY)
            if toggle is None:
                time.sleep(POLL_INTERVAL)
                continue

            if toggle != _last_toggle_state:
                if toggle == "on" and _last_toggle_state == "off":
                    record_start()
                    _nap_alert_sent = False
                    update_all_sensors()
                elif toggle == "off" and _last_toggle_state == "on":
                    record_end()
                    _nap_alert_sent = False
                    update_all_sensors()
                _last_toggle_state = toggle

            # Poll cancel button
            cancel_state = ha_get_state(CANCEL_ENTITY)
            if cancel_state == "on":
                result = cancel_last()
                if result:
                    action, entry = result
                    if action == "cancelled_start":
                        ha_call_service("input_boolean", "turn_off",
                                        {"entity_id": TOGGLE_ENTITY})
                        _last_toggle_state = "off"
                    elif action == "cancelled_end":
                        ha_call_service("input_boolean", "turn_on",
                                        {"entity_id": TOGGLE_ENTITY})
                        _last_toggle_state = "on"
                    _nap_alert_sent = False
                    update_all_sensors()
                ha_call_service("input_boolean", "turn_off",
                                {"entity_id": CANCEL_ENTITY})

            # Poll event buttons (poop/bath)
            for evt_type, info in EVENT_TYPES.items():
                btn_state = ha_get_state(info["entity"])
                if btn_state and btn_state != _last_event_states.get(evt_type):
                    if _last_event_states.get(evt_type) is not None:
                        add_event(evt_type)
                        write_chart_files()
                    _last_event_states[evt_type] = btn_state

            # Update current duration sensor while sleeping
            now = time.time()
            if get_active_sleep() and now - last_sensor_update >= SENSOR_UPDATE_INTERVAL:
                update_current_sensor_only()
                check_nap_alert()
                last_sensor_update = now

        except Exception:
            log.exception("Error in monitor loop")

        _shutdown.wait(POLL_INTERVAL)

    # Shutting down
    ha_set_state(SENSOR_MANAGER, "stopped", {
        "friendly_name": "Sleep Tracker",
        "icon": "mdi:heart-pulse",
    })


# ---------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------

class SleepHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the sleep tracker API."""

    def log_message(self, fmt, *args):
        log.info(f"HTTP {args[0]}")

    def _json_response(self, code, data):
        body = json.dumps(data, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _html_response(self, code, html):
        body = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        """Handle CORS preflight."""
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/api/health":
            self._json_response(200, {
                "status": "ok",
                "entries": get_entry_count(),
            })

        elif path == "/api/status":
            active = get_active_sleep()
            last = get_last_completed()
            avg_dur, avg_count = get_average_duration()
            dur = current_duration_seconds()

            self._json_response(200, {
                "sleeping": active is not None,
                "current_duration": format_duration(dur) if dur else None,
                "current_seconds": dur,
                "active_entry": active,
                "last_sleep": last,
                "last_duration": format_duration(last["duration_seconds"]) if last else None,
                "average_duration": format_duration(avg_dur) if avg_dur else None,
                "average_seconds": avg_dur,
                "average_count": avg_count,
                "today_total": format_duration(get_today_total()),
                "today_seconds": get_today_total(),
            })

        elif path == "/api/history":
            days = int(params.get("days", ["7"])[0])
            entries = get_history(days)
            for e in entries:
                if e["duration_seconds"]:
                    e["duration_formatted"] = format_duration(e["duration_seconds"])
            self._json_response(200, {"entries": entries, "count": len(entries)})

        elif path == "/chart":
            days = int(params.get("days", ["7"])[0])
            self._html_response(200, build_chart_html(days))

        elif path == "/add":
            self._html_response(200, build_add_form_html())

        else:
            self._json_response(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len) if content_len > 0 else b""
        try:
            data = json.loads(body) if body else {}
        except json.JSONDecodeError:
            data = {}

        if path == "/api/sleep/start":
            active = get_active_sleep()
            if active:
                self._json_response(409, {"error": "already sleeping", "entry": active})
                return
            entry_id = record_start()
            update_all_sensors()
            ha_call_service("input_boolean", "turn_on", {"entity_id": TOGGLE_ENTITY})
            self._json_response(200, {"ok": True, "id": entry_id})

        elif path == "/api/sleep/stop":
            active = get_active_sleep()
            if not active:
                self._json_response(409, {"error": "not sleeping"})
                return
            duration = record_end()
            update_all_sensors()
            ha_call_service("input_boolean", "turn_off", {"entity_id": TOGGLE_ENTITY})
            self._json_response(200, {
                "ok": True,
                "duration": format_duration(duration),
                "seconds": duration,
            })

        elif path == "/api/sleep/cancel":
            result = cancel_last()
            if not result:
                self._json_response(409, {"error": "nothing to cancel"})
                return
            action, entry = result
            if action == "cancelled_start":
                ha_call_service("input_boolean", "turn_off", {"entity_id": TOGGLE_ENTITY})
            elif action == "cancelled_end":
                ha_call_service("input_boolean", "turn_on", {"entity_id": TOGGLE_ENTITY})
            update_all_sensors()
            self._json_response(200, {"ok": True, "action": action, "entry_id": entry["id"]})

        elif path == "/api/sleep/add":
            start = data.get("start")
            end = data.get("end")
            if not start or not end:
                self._json_response(400, {"error": "start and end required"})
                return
            try:
                start_dt = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
                end_dt = datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
            except ValueError:
                self._json_response(400, {"error": "invalid datetime format"})
                return
            if end_dt <= start_dt:
                self._json_response(400, {"error": "end must be after start"})
                return
            duration = int((end_dt - start_dt).total_seconds())
            with _db_lock:
                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO sleep_entries (start_time, end_time, duration_seconds, cancelled)
                        VALUES (?, ?, ?, 0)
                    """, (start, end, duration))
            log.info(f"Manual entry added: {start} -> {end} ({format_duration(duration)})")
            update_all_sensors()
            self._json_response(200, {"ok": True, "duration": format_duration(duration)})

        elif path == "/api/import":
            ics_path = data.get("path",
                "/home/services/homeassistant/config/.storage/local_todo.babysleep.ics")
            count = import_ics(ics_path)
            update_all_sensors()
            self._json_response(200, {"ok": True, "imported": count})

        elif path == "/api/event":
            event_type = data.get("type")
            if event_type not in EVENT_TYPES:
                self._json_response(400, {"error": f"unknown type, use: {list(EVENT_TYPES)}"})
                return
            add_event(event_type, data.get("time"))
            write_chart_files()
            self._json_response(200, {"ok": True, "type": event_type})

        else:
            self._json_response(404, {"error": "not found"})


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    # Handle --import flag for one-time import
    if len(sys.argv) > 1 and sys.argv[1] == "--import":
        ics_path = sys.argv[2] if len(sys.argv) > 2 else \
            "/home/services/homeassistant/config/.storage/local_todo.babysleep.ics"
        init_db()
        count = import_ics(ics_path)
        print(f"Imported {count} entries")
        return

    # Signal handling
    def shutdown(signum, frame):
        log.info(f"Received signal {signum}, shutting down...")
        _shutdown.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    # Initialize
    init_db()

    if not wait_for_ha():
        sys.exit(1)

    # Start monitor thread
    monitor_thread = threading.Thread(target=monitor_loop, daemon=True)
    monitor_thread.start()

    # Start HTTP server
    server = HTTPServer(("0.0.0.0", LISTEN_PORT), SleepHandler)
    server.timeout = 1
    log.info(f"HTTP server listening on port {LISTEN_PORT}")

    while not _shutdown.is_set():
        server.handle_request()

    log.info("Shutdown complete")


if __name__ == "__main__":
    main()
