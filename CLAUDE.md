# Home Ventilation Automation

Automated control of bathroom exhaust fans (Ruck EC motors) based on CO2 levels, humidity, and manual wall switches. Runs as a Python daemon on "goldfinger" via user systemd unit.

## Architecture

- **CO2 data**: Tuya air quality sensors via local API (tinytuya, port 6668, protocol 3.5, AES-encrypted)
- **Humidity data**: Shelly H&T Gen3 webhook push (battery-powered, no polling)
- **Fan control**: Shelly 2PM Gen4 HTTP API (Gen2+ RPC, cover mode: `/rpc/Cover.Open`, `/rpc/Cover.Close`, `/rpc/Cover.Stop`)
- **Switch input**: Shelly 2PM webhook push (`/webhook/shelly?input_id=N&state=on|off`) — 4 actions per device (input × toggle_on/off, no variable substitution)
- **Config**: `config.toml` (thresholds, IPs, Tuya device keys)
- **Webhook allowlist**: switch events are accepted only from a configured `shelly_host`,
  humidity only from a configured `humidity_sensor_ips` entry (exact IP match, 403 otherwise).
  Humidity outside 0–100 or non-numeric → 400; a switch event with a state other than on/off
  or an input other than 0/1 → 400. A busy webhook port is logged and the daemon keeps
  running on CO2 + schedule, with switches still read every reconciliation
- **Device hardening** (every daemon start, fan Shellys and any awake H&T): Wi-Fi AP, BLE RPC,
  cloud and Matter off — writes only what differs, skips components the device lacks. **The
  daemon never reboots a Shelly**: a `restart_required` is logged; the reboot is your call

### Event-driven loop (three timing layers)
| Layer | Interval | Purpose |
|---|---|---|
| Webhook (instant) | Push from Shelly | Switch input changes + humidity updates |
| Sensor poll (30s) | `poll_interval_seconds` | CO2 from Tuya sensors (local API) |
| Reconciliation (60s) | `reconciliation_interval_seconds` | Re-issue cover command to prevent 300s auto-stop; read the wall-switch inputs (catches a lost webhook) |

The main loop awaits an `asyncio.Event` with reconciliation timeout — webhooks and sensor polls set the event to wake it immediately.

### Fan speed via Shelly 2PM cover mode
- OFF: `Cover.Stop` (both relays off)
- LOW: `Cover.Open` (relay 0)
- HIGH: `Cover.Close` (relay 1)
- **CRITICAL: Shelly MUST stay in cover mode — NEVER switch to relay/switch mode.** Cover mode enforces mutual exclusion (only one relay on at a time). If both relays energize simultaneously, both motor windings activate and the motor burns out.

### Decision priority (highest → lowest)
1. Manual switch ON → HIGH while held; cooldown timer starts on release (a release the
   webhook saw is kept until the next decision, so a quick ON/OFF still starts it)
2. Manual override (web/button) → HIGH for `manual_override_minutes`, then back to auto
3. Sensors — the **stronger** of the humidity and CO2 demands (capped by `max_speed` during
   the schedule window):
   - Humidity: >70% → HIGH, 60–70% → LOW
   - CO2: >1200 ppm → HIGH, 800–1200 ppm → LOW, <800 → OFF
4. Time-based schedule (per-fan, optional) → configurable speed, a floor under the sensor
   demand (`run_minutes=0` disables periodic runs)
5. Minimum run (per-fan `min_run_minutes`, default 0): once 3 or 4 starts the fan from OFF,
   an OFF decision is held at LOW until it has run that long. HIGH is never delayed; a
   switch/override run is not extended

Each decision records a `reason` (`switch`, `override`, `humidity`, `co2`, `schedule`,
`min_run`, `idle`), written to the status file per fan.

### Web UI / button controls (firmware)
- **Auto mode**: press → starts HIGH with `manual_override_minutes` cooldown
- **Cooldown mode**: press → cancel cooldown, return to auto
- **Wall switch active**: web controls disabled (can't override physical switch state)
- Long press: ignored (no action)

Hysteresis: thresholds 2–3 have a dead band (`co2_hysteresis`, `humidity_hysteresis`) to prevent toggling when a sensor hovers near a boundary. The "turn on" threshold is unchanged; the "turn off" threshold is lowered by the hysteresis margin when the fan is already at/above the guarded speed (e.g. OFF→LOW at 800 ppm, LOW→OFF at 750 ppm with `co2_hysteresis=50`).

### Status file contract (version 2)

`/dev/shm/home-ventilation-status.json` is consumed by the meteo dashboard.

- `written_at` is **daemon liveness only**. It is rewritten every loop iteration,
  including webhook wakeups, so it says nothing about how fresh the readings are.
- Per-sensor `read_at` (last successful poll) and `changed_at` (last time the
  value actually moved) carry freshness. Both are needed: a sensor can answer on
  the network while its sensing element is dead, which keeps `read_at` current
  and only shows up in `changed_at`.
- A poll that comes back empty keeps serving the last reading (to the status
  file and to fan control) until the unreachable window expires. `read_at` is
  not advanced, so it still says when the device last actually answered.
- `stale` is the producer's verdict — unreachable, frozen, or never read.
  Consumers trust it rather than re-deriving thresholds they cannot see.
  CO2 has its own read/changed clock (`ReadingCache.co2_for_control`): a frozen
  or no-longer-reported CO2 makes the sensor stale even while temperature moves.
- **Fan control uses the same CO2 freshness**: a sensor's CO2 is left out once
  unreachable (4 poll intervals) or frozen (`frozen_stale_seconds`). A response
  with other values but no CO2 keeps the last CO2 without refreshing it — the
  "fan stops for 30 s with CO2=[None]" bug.
- Each fan carries `reason` (why it runs at `speed`), `speed_since` and `starts_24h`
  (OFF → running starts in the last 24 h; reset on daemon restart).
- **Every configured sensor is always emitted**, even with no data, so a dead
  sensor is distinguishable from one that was never configured.
- An absent value key means "no reading". A value is never emitted as `0` to
  mean missing — see the zero sentinel below.

### Tuya CO2 sensors
- Category `co2bj` (AIR_DETECTOR), protocol 3.5
- DP 2 = `co2_value` (ppm), DP 18 = `temperature` (°C), DP 19 = `humidity` (%), DP 101 = `pm25` (µg/m³)
- DP 13 = `alarm_switch`, DP 17 = `alarm_bright`, DP 108 = `screen_sleep`
- tinytuya is synchronous — all calls wrapped with `asyncio.to_thread()`
- On startup: alarm disabled (DP 13 → False, DP 17 → 0)
- Local key retrieved once from Tuya IoT Developer Platform, stored in `config.toml`
- **Zero sentinel**: these sensors report DP 18 and DP 19 as exactly `0` together when the
  sensing element is not measuring. Physically implausible indoors, so `_parse_dps` drops
  temperature, humidity and PM2.5 in that case rather than emitting zeros as data (PM2.5 fails
  the same way and would otherwise render as a healthy 0 µg/m³). CO2 is kept — it can still be
  plausible but frozen, which `reading_cache.py` catches instead.

## Commands

```bash
just dev               # install all deps (uv sync)
just lint              # ruff check + format check
just format            # ruff format + auto-fix
just test              # pytest
just deploy            # install systemd unit, enable service
just logs              # follow journald logs
just status            # systemctl status
just restart           # systemctl restart
just firmware-build    # build ESP32 firmware
just firmware-upload   # build and flash firmware via USB
just firmware-monitor  # open serial monitor (115200 baud)
just firmware-config   # generate firmware config from config.toml (optional fan name arg)
just firmware-uploadfs # upload LittleFS filesystem (config) to M5Stack
just firmware-dev      # run web UI dev server with mock data
just firmware-clean    # clean PlatformIO build artifacts
```

## Module Map

| Module | Responsibility |
|---|---|
| `config.py` | TOML loading → frozen dataclasses |
| `models.py` | `FanSpeed` enum, `FanState` dataclass |
| `fan.py` | Pure decision logic (no I/O) |
| `tuya.py` | Tuya local API client (sensor polling + device config) |
| `shelly.py` | Shelly Gen2+ RPC client (relays + inputs + cover refresh + device setup) |
| `webhook.py` | aiohttp webhook server (humidity + switch input from Shelly devices) |
| `reading_cache.py` | Per-device read/change timestamps for Tuya readings (freshness detection) |
| `status_writer.py` | Atomic JSON status snapshot for external consumers (dashboard) |
| `daemon.py` | Event-driven main loop, orchestration |
| `__main__.py` | CLI entry point |
| `shelly-scripts/cover-switch-override.js` | Standalone Shelly script — same decision logic, runs on-device |
| `firmware/` | ESP32 standalone controller (M5Stack AtomS3R) — full daemon port for apartments without a server |
| `firmware/src/fan_logic.cpp` | C++ port of `fan.py` decision logic (CO2 only, no humidity) |
| `firmware/src/tuya_client.cpp` | Tuya protocol 3.5 client (TCP + AES-GCM via Rhys Weatherley Crypto lib) |
| `firmware/src/shelly_client.cpp` | Shelly HTTP API client (cover control + device config + removal of the project script) |
| `firmware/src/display.cpp` | 128x128 IPS display — CO2 readout with sparkline, fan status, override countdown (sprite-buffered, flicker-free) |
| `firmware/src/history.cpp` | Circular buffer of sensor readings for display sparkline and web UI charts |
| `firmware/src/webhook_server.cpp` | HTTP server — serves web UI, `/status` JSON, `/api/control`, `/api/history`, Shelly webhooks |
| `firmware/web/index.html` | Single-page web UI (Catppuccin Mocha theme) — embedded into firmware at build time |
| `firmware/web/dev_server.py` | Dev server with mock data for web UI development (port 3000) |
| `firmware/scripts/embed_html.py` | PlatformIO pre-build script — embeds `web/index.html` as PROGMEM header |
| `firmware/scripts/toml2json.py` | Converts TOML config to ESP32 JSON config format |

## Conventions

- Python 3.12+, async/await with httpx
- Pure decision logic in `fan.py` (easy to test, no I/O)
- Ruff for linting/formatting, line-length 99
- Tests focus on `fan.py` decision logic
- When changing config options: update `config.example.toml`, `CLAUDE.md`, and decision priority list
- `config.py` validates values at load (`_validate`) — add a check for any new option with a range
- Shelly scripts must be ASCII-only (`Script.PutCode` rejects escaped non-ASCII)
- Shelly cover input isolation: use `in_mode: "detached"` + `in_locked: true` in **separate** `Cover.SetConfig` calls (firmware ignores `in_locked` when sent with `in_mode`)
- Wall toggle switches require Shelly input type `"switch"` (not `"button"`) to generate `"toggle"` events
- Shelly webhook URL template variables use `${token}` syntax (e.g. `${ev.rh}` for humidity). `$variable` shorthand (e.g. `$humidity`) does NOT work — it gets sent literally
- Firmware `FanSpeed` enum uses `SPEED_OFF`, `SPEED_LOW`, `SPEED_HIGH` — Arduino defines `LOW`/`HIGH` as macros, so bare names cause compilation errors
- Web UI lives in `firmware/web/index.html` (single source of truth) — `scripts/embed_html.py` auto-generates `src/html_page.h` at build time. Never edit the embedded HTML in C++ directly.
- Use `just firmware-dev` to develop the web UI with mock data (port 3000); changes are picked up on firmware build automatically
- Display uses `M5Canvas` sprite for flicker-free rendering — compose full frame off-screen, then `pushSprite()` once
