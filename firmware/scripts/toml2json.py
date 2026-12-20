#!/usr/bin/env python3
"""Convert a single-fan TOML config to ESP32 JSON config format.

Usage: python toml2json.py config.toml [fan_name] [--co2-sensor NAME] > firmware/data/config.json

If fan_name is omitted and there's only one fan, it's used automatically.
The firmware polls a single CO2 sensor: a fan with several needs --co2-sensor.
It has no humidity control, so humidity_sensor_ips are ignored (with a warning).
WiFi credentials are written as CHANGE_ME placeholders (not stored in TOML).
"""

import argparse
import json
import sys
import tomllib


def convert(
    toml_path: str, fan_name: str | None = None, co2_sensor_name: str | None = None
) -> dict:
    with open(toml_path, "rb") as f:
        raw = tomllib.load(f)

    fans = raw.get("fans", {})
    if not fans:
        raise SystemExit("No fans found in config")

    if fan_name is None:
        if len(fans) == 1:
            fan_name = next(iter(fans))
        else:
            names = ", ".join(fans.keys())
            raise SystemExit(f"Multiple fans found ({names}). Specify one as the second argument.")

    if fan_name not in fans:
        names = ", ".join(fans.keys())
        raise SystemExit(f"Fan '{fan_name}' not found (available: {names})")
    fan = fans[fan_name]

    # Thresholds (CO2 only for ESP32)
    thr = raw.get("thresholds", {})

    if fan.get("humidity_sensor_ips"):
        print(
            f"warning: fan '{fan_name}' has humidity_sensor_ips, but the firmware has no "
            "humidity control; they are ignored",
            file=sys.stderr,
        )

    # CO2 sensor: the firmware polls exactly one
    sensors = fan.get("co2_sensors", {})
    co2_sensor = None
    if co2_sensor_name is not None:
        if co2_sensor_name not in sensors:
            names = ", ".join(sensors.keys()) or "none"
            raise SystemExit(
                f"CO2 sensor '{co2_sensor_name}' not found in fan '{fan_name}' "
                f"(available: {names})"
            )
        data = sensors[co2_sensor_name]
    elif len(sensors) > 1:
        names = ", ".join(sensors.keys())
        raise SystemExit(
            f"Fan '{fan_name}' has {len(sensors)} CO2 sensors ({names}); the firmware polls "
            "one. Choose it with --co2-sensor NAME."
        )
    elif sensors:
        data = next(iter(sensors.values()))
    if sensors:
        co2_sensor = {
            "device_id": data["device_id"],
            "ip": data["ip"],
            "local_key": data["local_key"],
        }

    # Schedule
    sched_raw = fan.get("schedule")
    schedule = None
    if sched_raw:
        schedule = {
            "start_hour": sched_raw.get("start_hour", 22),
            "end_hour": sched_raw.get("end_hour", 7),
            "run_minutes": sched_raw.get("run_minutes", 10),
            "speed": sched_raw.get("speed", "low"),
            "max_speed": sched_raw.get("max_speed", ""),
        }

    result = {
        "wifi_ssid": "CHANGE_ME",
        "wifi_password": "CHANGE_ME",
        "timezone": "CET-1CEST,M3.5.0,M10.5.0/3",
        "poll_interval_seconds": raw.get("poll_interval_seconds", 30),
        "reconciliation_interval_seconds": raw.get("reconciliation_interval_seconds", 60),
        "manual_override_minutes": raw.get("manual_override_minutes", 15),
        "min_run_minutes": fan.get("min_run_minutes", 0),
        "webhook_port": raw.get("webhook_port", 8090),
        "thresholds": {
            "co2_low": thr.get("co2_low", 800),
            "co2_high": thr.get("co2_high", 1200),
            "co2_hysteresis": thr.get("co2_hysteresis", 50),
        },
        "shelly_host": fan.get("shelly_host", ""),
        "switch_inputs": fan.get("switch_inputs", []),
    }

    if co2_sensor:
        result["co2_sensor"] = co2_sensor
    if schedule:
        result["schedule"] = schedule

    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("toml_path", help="path to config.toml")
    parser.add_argument("fan_name", nargs="?", help="fan to convert (optional if only one)")
    parser.add_argument("--co2-sensor", help="CO2 sensor to use when the fan has several")
    args = parser.parse_args()

    result = convert(args.toml_path, args.fan_name, args.co2_sensor)
    print(json.dumps(result, indent=2))
