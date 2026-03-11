# Baby Sleep Tracker for Home Assistant

A standalone Python service that tracks baby sleep sessions via Home Assistant toggle, stores data in SQLite, and provides charts with trend analysis.

## Features

- **Sleep tracking** via HA `input_boolean` toggle (ON = sleeping, OFF = awake)
- **Cancel/undo** last action (accidental toggle)
- **Event tracking** for poop and bath via `input_button` entities
- **Night sleep logic** — sleep starting after 19:00 counts toward the next day's total
- **Nap alert** — configurable notification when daytime nap exceeds threshold
- **Stacked bar chart** with dark bars for night sleep, color bars for day naps
- **7-day rolling trend line** overlay on chart
- **Add entry form** for manual data entry
- **REST API** for programmatic access
- **ICS import** for migrating from HA todo list-based tracking
- **Zero dependencies** — Python 3.11+ stdlib only

## Screenshots

Charts are rendered as static HTML files served from HA's `/local/` directory, with period buttons (7/14/30 days), tooltips, emoji event indicators, and auto-refresh.

## Setup

### 1. HA Configuration

Add to your `configuration.yaml`:

```yaml
input_boolean:
  baby_sleep_toggle:
    name: Baby Sleep
    icon: mdi:sleep
  baby_sleep_cancel:
    name: Cancel Last
    icon: mdi:undo

input_button:
  baby_poop:
    name: Poop
    icon: mdi:emoticon-poop
  baby_bath:
    name: Bath
    icon: mdi:bathtub
  baby_feed:
    name: Feed
    icon: mdi:baby-bottle-outline

input_number:
  baby_nap_alert_hours:
    name: Nap Alert (hours)
    min: 0
    max: 5
    step: 0.25
    initial: 3
    unit_of_measurement: h
    icon: mdi:alarm
    mode: slider
```

### 2. Install

```bash
# Create service directory
mkdir -p /home/services/baby-sleep

# Copy the script
cp baby_sleep_tracker.py /home/services/baby-sleep/

# Install systemd service
sudo cp baby-sleep-tracker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now baby-sleep-tracker.service
```

### 3. HA Token

The service reads the HA long-lived access token from:
```
/home/services/homeassistant/config/scripts/.ha_token
```

Create a long-lived token in HA (Profile > Security > Long-Lived Access Tokens) and save it to that file.

### 4. Import existing data (optional)

If you have sleep data in an HA todo list ICS file:

```bash
python3 baby_sleep_tracker.py --import /path/to/local_todo.babysleep.ics
```

## Configuration

Edit constants at the top of `baby_sleep_tracker.py`:

| Variable | Default | Description |
|----------|---------|-------------|
| `LISTEN_PORT` | 7201 | HTTP API port |
| `DB_PATH` | `/home/services/baby-sleep/baby_sleep.db` | SQLite database path |
| `HA_URL` | `http://localhost:8123` | Home Assistant URL |
| `NIGHT_CUTOFF_HOUR` | 19 | Hour after which sleep counts as next day |
| `NOTIFY_TARGETS` | `["mobile_app_pixel_8_jo", "mobile_app_pixel_9a"]` | HA notification targets |

## API

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/health` | Service health check |
| GET | `/api/status` | Current sleep state, stats |
| GET | `/api/history?days=7` | Recent sleep entries |
| GET | `/chart?days=7` | HTML chart page |
| GET | `/add` | HTML add-entry form |
| POST | `/api/sleep/start` | Start sleep |
| POST | `/api/sleep/stop` | Stop sleep |
| POST | `/api/sleep/cancel` | Cancel last action |
| POST | `/api/sleep/add` | Add manual entry `{"start": "...", "end": "..."}` |
| POST | `/api/event` | Record event `{"type": "poop"}` |
| POST | `/api/import` | Import from ICS file |

## HA Sensors

The service pushes these sensors to HA:

| Entity | Description |
|--------|-------------|
| `sensor.baby_sleep_status` | `sleeping` or `awake` |
| `sensor.baby_sleep_current` | Current sleep duration |
| `sensor.baby_sleep_start` | Current/last sleep start time |
| `sensor.baby_sleep_today` | Total sleep today (night sleep from 19:00 counts next day) |
| `sensor.baby_sleep_last` | Last completed sleep duration |
| `sensor.baby_sleep_average` | All-time average duration |
| `sensor.baby_sleep_manager` | Service status (`running`/`stopped`) |

## Dashboard

Add to your HA dashboard:

```yaml
- type: entities
  title: Sieste
  entities:
    - entity: sensor.baby_sleep_status
    - entity: sensor.baby_sleep_start
    - entity: sensor.baby_sleep_current
    - entity: sensor.baby_sleep_today
    - entity: sensor.baby_sleep_last
    - entity: sensor.baby_sleep_average

- type: entities
  entities:
    - entity: input_number.baby_nap_alert_hours

- type: iframe
  url: "/local/sleep_chart_7d_v3.html"
  aspect_ratio: "2/1"

- type: iframe
  url: "/local/sleep_add.html"
  aspect_ratio: "5/2"
```

## License

MIT
