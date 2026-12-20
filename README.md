# Home Ventilation Automation

Automated control of bathroom exhaust fans (Ruck EC motors) based on CO2 levels, humidity, and manual wall switches. Monitors 3 bedrooms and 3 bathrooms, controlling 2 Shelly 2PM Gen4 devices.

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- [just](https://just.systems/) command runner
- Tuya CO2 sensors (local API — device ID + local key from [iot.tuya.com](https://iot.tuya.com))
- Shelly 2PM Gen4 devices controlling the Ruck fans
- Shelly H&T Gen3 sensors for humidity (optional)

## Quick Start

```bash
# Install dependencies
just dev

# Copy and edit config
cp config.example.toml config.toml
# Edit config.toml with your device IPs, Tuya keys, etc.

# Run tests
just test

# Run locally
uv run home-ventilation --config config.toml

# Deploy as systemd user service on target machine
just deploy
```

## Status File

`status_file_path` holds a JSON snapshot for external consumers (the meteo
dashboard). Contract **version 2**:

```json
{
  "version": 2,
  "written_at": "2026-09-06T05:46:43+00:00",
  "sensors": [
    {"label": "Bedroom", "stale": false, "read_at": "...", "changed_at": "...",
     "ppm": 891, "temperature": 26.0, "humidity": 46.0, "pm25": 2.0},
    {"label": "Bibi", "stale": true, "read_at": "...", "changed_at": "..."}
  ],
  "fans": [
    {"label": "Shower", "speed": "low", "reason": "co2", "speed_since": "...",
     "starts_24h": 6, "humidity": 51.2,
     "humidity_updated_at": "...", "humidity_stale": false}
  ]
}
```

- `written_at` is **daemon liveness only** — it is rewritten every loop
  iteration, including webhook wakeups, so it says nothing about reading
  freshness.
- `read_at` is the last successful poll; `changed_at` the last time the value
  actually moved. Both are needed: a sensor can answer on the network while its
  sensing element is dead, which keeps `read_at` current and shows up only in
  `changed_at`.
- `stale` is the daemon's verdict — unreachable, frozen, or never read. CO2
  counts on its own: a sensor whose CO2 is frozen or no longer reported is
  stale even while its temperature still moves, because fan control has
  dropped that CO2. Consumers trust it rather than re-deriving thresholds they
  cannot see.
- A fan's `reason` says why it runs at `speed`: `switch`, `override`,
  `humidity`, `co2`, `schedule`, `min_run` or `idle`.
- `speed_since` is when the fan last changed speed; `starts_24h` counts OFF →
  running starts in the last 24 h (a high count means short-cycling). Both reset
  when the daemon restarts.
- **Every configured sensor is always emitted**, even with no data, so a dead
  sensor is distinguishable from one that was never configured.
- An absent value key means "no reading". A value is never emitted as `0` to
  mean missing.
- `updated_at` is kept as a deprecated alias for `written_at` so a consumer
  still running v1 logic degrades cleanly.

See `docs/superpowers/specs/2026-09-06-status-freshness-contract-design.md`.

## Configuration

### `config.toml`

| Key | Description | Default |
|---|---|---|
| `poll_interval_seconds` | Sensor polling interval | 30 |
| `reconciliation_interval_seconds` | Re-issue cover command to prevent 300s auto-stop | 60 |
| `manual_override_minutes` | Duration of manual override | 15 |
| `webhook_host` | Daemon IP for Shelly webhook URLs (required) | — |
| `webhook_port` | HTTP port for Shelly webhooks (humidity + switch inputs) | 8090 |
| `sensor_cache_path` | Path for cached webhook sensor data | `/dev/shm/home-ventilation-sensor-cache.json` |
| `reading_cache_path` | Path for per-sensor read/change timestamps | `/dev/shm/home-ventilation-reading-cache.json` |
| `status_file_path` | Path for the JSON status snapshot consumers read | `/dev/shm/home-ventilation-status.json` |
| `humidity_stale_minutes` | Ignore webhook readings older than this | 120 |
| `frozen_stale_seconds` | Mark a sensor stale when its value has not changed for this long | 1800 |
| `thresholds.co2_low` | CO2 ppm threshold for LOW speed | 800 |
| `thresholds.co2_high` | CO2 ppm threshold for HIGH speed | 1200 |
| `thresholds.humidity_low` | Humidity % threshold for LOW speed | 60.0 |
| `thresholds.humidity_high` | Humidity % threshold for HIGH speed | 70.0 |
| `thresholds.co2_hysteresis` | CO2 ppm dead band to prevent toggling near threshold | 50 |
| `thresholds.humidity_hysteresis` | Humidity % dead band to prevent toggling near threshold | 3.0 |

Each fan section (`[fans.<name>]`) specifies:
- `shelly_host` — IP of the Shelly 2PM Gen4
- `humidity_sensor_ips` — Shelly H&T Gen3 IPs for webhook humidity (identified by source IP)
- `switch_inputs` — Shelly input IDs for wall switches (0 and/or 1)
- `min_run_minutes` — once sensors or the schedule start the fan, keep at least LOW
  this long (default 0 = off). Stops the fan short-cycling when its own airflow
  pulls a room across the CO2 dead band within minutes. HIGH is never delayed,
  and a wall-switch run is not extended.

Out-of-range values (thresholds low ≥ high, schedule hours outside 0–23,
`reconciliation_interval_seconds` ≥ 300, unknown speeds, …) are refused at startup.

CO2 sensors are configured as named sub-tables under each fan:
```toml
[fans.master_bathroom.co2_sensors.bedroom]
device_id = "abc123def456"
ip = "10.0.0.60"
local_key = "your_local_key"
```

Multiple sensors per fan are supported — the daemon uses the max reading across all sensors.
A sensor's CO2 is left out of that max once it has not been read for 4 poll intervals or has
not changed for `frozen_stale_seconds`; a response that carries other values but no CO2
keeps the last CO2 without refreshing it.

### Tuya local keys

To get device IDs and local keys for your Tuya CO2 sensors:

1. Create an account at [iot.tuya.com](https://iot.tuya.com)
2. Create a Cloud Project → link your Smart Life account
3. Find each device → copy Device ID and Local Key
4. Or run `uv run python -m tinytuya wizard` with your API credentials

Local keys persist even after unlinking from the IoT platform (they only change if you re-pair the device in Smart Life).

## Fan Speed Mapping

The Shelly 2PM Gen4 controls fan speed via two relays connected to the Ruck EC motor:

| Speed | Relay 0 | Relay 1 |
|---|---|---|
| OFF | off | off |
| LOW | on | off |
| HIGH | off | on |

## Webhook Setup

The daemon runs an HTTP server on `webhook_port` (default 8090) at `/webhook/shelly`. Both Shelly H&T humidity sensors and Shelly 2PM switch inputs push to the same endpoint, distinguished by query parameters.

**All webhook configuration is automated on daemon startup** — the daemon reconciles webhooks, input types, and cover config on each Shelly device based on `config.toml`. Manual setup is only needed if the automation can't reach a device (e.g. battery-powered H&T sensors that are asleep).

### Shelly H&T Gen3 (humidity)

Battery-powered sensors that can't be polled — they wake periodically, push sensor data via webhook, and go back to sleep.

1. When a Shelly H&T wakes, it hits `http://<daemon-ip>:<port>/webhook/shelly?hum=<value>`
2. The daemon caches the humidity to disk
3. On each cycle, cached webhook humidity is used for fan decisions
4. If a sensor hasn't reported within `humidity_stale_minutes`, its reading is ignored (returns `None`)

On startup, the daemon configures each H&T listed in `humidity_sensor_ips`: sets the `humidity.change` webhook URL and lowers the report threshold to 1.0%. If the sensor is asleep, it logs a warning and skips — put the sensor in config mode and restart the daemon to configure it.

#### Manual setup (if needed)

**Webhook** — via Shelly web UI → Actions → add a `humidity.change` action with URL:
```
http://<daemon-ip>:<port>/webhook/shelly?hum=${ev.rh}
```

**Report threshold** — lower from default 5% for faster response:
```bash
curl -s "http://<shelly-ip>/rpc/Humidity.SetConfig" \
  -d '{"id":0,"config":{"report_thr":1.0}}'
```

### Shelly 2PM Gen4 (switch inputs)

Wall switch presses are pushed via webhook; the daemon also reads the configured inputs
every reconciliation (60 s), so a lost webhook can't hold a fan on HIGH, and a webhook
that arrives during that read wins. On startup, the daemon configures each 2PM: sets cover mode to detached + locked, ensures inputs are type "switch", and reconciles webhooks (creates missing, fixes wrong URLs, deletes stale) based on `switch_inputs` in `config.toml`.

#### Manual setup (if needed)

In the Shelly web UI → Actions, create these actions:

| Event | URL |
|---|---|
| Input 0 `toggle_on` | `http://<daemon-ip>:<port>/webhook/shelly?input_id=0&state=on` |
| Input 0 `toggle_off` | `http://<daemon-ip>:<port>/webhook/shelly?input_id=0&state=off` |
| Input 1 `toggle_on` | `http://<daemon-ip>:<port>/webhook/shelly?input_id=1&state=on` |
| Input 1 `toggle_off` | `http://<daemon-ip>:<port>/webhook/shelly?input_id=1&state=off` |

Only configure the inputs listed in `switch_inputs` for that fan.

#### Testing

Events are accepted only from the fan's configured `shelly_host` (403 otherwise), so
test from the Shelly itself — flip the wall switch and watch `just logs` — rather than
with curl from another machine. Malformed events (state other than on/off, input other
than 0/1) get 400.

## Standalone Shelly Script (no daemon needed)

If you can't run the Python daemon, [`shelly-scripts/cover-switch-override.js`](shelly-scripts/cover-switch-override.js) runs directly on the Shelly 2PM Gen2+ device — no external server required. Wall switch + schedule only (no CO2 or humidity): cached state → pure decision logic (`desiredSpeed()`) → serialized actuation.

**Features (priority order):**
1. **Switch override** — toggle → fan runs HIGH for `OVERRIDE_MINUTES` (default 10), then seamlessly transitions to schedule or off
2. **Time-based schedule** — run LOW for first `SCHEDULE_RUN_MINUTES` of each hour during a configurable window (hours + weekdays)
3. Auto-refreshes cover command every 60s to work around 300s auto-stop
4. Direction changes always go Stop → 500 ms → Open/Close, one command at a time; the speed is
   committed only once the Shelly accepts the command, and the newest target wins mid-sequence
5. Detaches physical inputs on startup (Stop, then `in_mode: "detached"`, then `in_locked: true`
   in a separate call) so only the script controls the cover

**Setup:**
1. Set wall switch inputs to type **"switch"** (not "button") — required for `"toggle"` events:
   ```bash
   curl "http://<shelly-ip>/rpc/Input.SetConfig" -d '{"id":0,"config":{"type":"switch"}}'
   ```
2. Shelly web UI → Scripts → create new script, paste the contents, enable "Run on startup"
3. Configure the variables at the top:

| Variable | Default | Description |
|---|---|---|
| `OVERRIDE_MINUTES` | 10 | Duration of switch override (HIGH) |
| `INPUT_ID` | 0 | Which input triggers the override (0 or 1) |
| `SCHEDULE_START_HOUR` | 8 | Schedule window start (inclusive) |
| `SCHEDULE_END_HOUR` | 18 | Schedule window end (exclusive); below the start it wraps past midnight (22 → 7) |
| `SCHEDULE_RUN_MINUTES` | 10 | Run first N minutes of each hour |
| `SCHEDULE_DAYS` | `[1,2,3,4,5]` | Active days (0=Sun, 1=Mon, ..., 6=Sat); after midnight a wrapping window counts as the day it started |

Local time and DST are handled automatically via the device's configured timezone (Settings → Location).

**Limitations:** no sensor-based control (CO2/humidity) — use the daemon or the ESP32 for that.

**Note:** If switching to the ESP32 controller (see below), the ESP32 removes this script from the Shelly on boot (matched by name or its header comment; other scripts are left alone), so two controllers never drive one fan.

## ESP32 Standalone Controller

For apartments without a server, the [`firmware/`](firmware/) directory contains a complete ventilation controller that runs on an **M5Stack AtomS3R** (ESP32-S3, 128x128 IPS display, USB-C). It replicates the Python daemon for a single fan — CO2-based control, switch override, schedule, hysteresis — all running locally on a $15 device.

### Features

- **Tuya CO2 sensor** — polls via local TCP protocol 3.5 (AES-GCM encrypted, no cloud)
- **Shelly 2PM control** — same cover mode API as the Python daemon
- **Switch webhooks** — Shelly pushes toggle events to the ESP32's HTTP server
- **128x128 display** — CO2 ppm with sparkline chart (Garmin Edge style), fan speed, live override countdown, Catppuccin Mocha accent colors on black background, flicker-free sprite rendering
- **Web UI** — single-page dashboard at `http://ventilation.local:8090/` with Catppuccin Mocha theme: live CO2/temp/humidity/PM2.5, fan control toggle, 12h trend charts, fan activity timeline (low=blue, high=red). Controls auto-disable when wall switch is active.
- **Schedule + hysteresis** — same logic as the Python daemon
- **OTA updates** — `pio run -t upload --upload-port ventilation.local`
- **Auto-configures Shelly on boot** — removes this project's standalone script, sets cover mode, configures webhooks
- **Sensor freshness** — CO2 counts for control only if read within 4 poll intervals and changed within 30 min (frozen sensor); `/status` reports `co2_stale`
- **Minimum run** — `min_run_minutes`, same rule as the daemon

### Hardware

- [M5Stack AtomS3R](https://shop.m5stack.com/products/atoms3r-dev-kit) (~$15) — ESP32-S3, 8MB flash, 8MB PSRAM, 0.85" IPS display
- Tuya CO2 sensor (WiFi, protocol 3.5, category `co2bj`)
- Shelly 2PM Gen4 (cover mode)
- USB-C power supply

### Quick Start

```bash
# Install PlatformIO (if not already)
pip install platformio

# Create config from TOML (or copy and edit the example)
just firmware-config shower
# A fan with several CO2 sensors: pick the one the ESP32 polls
#   just firmware-config bathroom --co2-sensor living_room
# Edit firmware/data/config.json — set wifi_ssid, wifi_password

# Build and flash firmware + config
just firmware-upload
just firmware-uploadfs

# Monitor serial output
just firmware-monitor

# Develop the web UI with mock data
just firmware-dev  # opens http://localhost:3000
```

### Configuration

Config is a JSON file on the ESP32's LittleFS filesystem. See [`config.example.json`](firmware/config.example.json) for the full schema. Key fields:

| Key | Description | Default |
|---|---|---|
| `wifi_ssid` / `wifi_password` | WiFi credentials | — |
| `timezone` | POSIX TZ string for schedule | `CET-1CEST,M3.5.0,M10.5.0/3` |
| `poll_interval_seconds` | CO2 sensor polling interval | 30 |
| `reconciliation_interval_seconds` | Re-issue cover command interval | 60 |
| `manual_override_minutes` | Duration of switch override | 15 |
| `min_run_minutes` | Minimum automatic run (0 = off) | 0 |
| `shelly_host` | Shelly 2PM IP address | — |
| `co2_sensor.device_id` / `ip` / `local_key` | Tuya sensor credentials | — |

Use `scripts/toml2json.py` to convert an existing TOML config for a single fan. It refuses a fan
with several CO2 sensors unless `--co2-sensor NAME` picks one, and warns that humidity sensors are
ignored (the firmware has no humidity control).

### Endpoints

| Endpoint | Method | Description |
|---|---|---|
| `/` | GET | Web UI dashboard |
| `/status` | GET | JSON status (CO2 + `co2_stale`, temperature, humidity, PM2.5, fan speed, switch state) |
| `/api/control?action=on\|cancel` | POST | Manual fan control (on = HIGH with cooldown, cancel = return to auto) |
| `/api/history` | GET | JSON history for trend charts |
| `/webhook/shelly` | GET | Shelly switch input webhooks |

## Deployment

The daemon runs as a user systemd service. `just deploy` installs the systemd unit (templated with the repo path) — config stays in the repo directory.

```bash
just deploy   # install and start
just status   # check status
just logs     # follow logs
just restart  # restart after config change
```
