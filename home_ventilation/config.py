import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ThresholdsConfig:
    co2_low: int = 800
    co2_high: int = 1200
    humidity_low: float = 60.0
    humidity_high: float = 70.0
    co2_hysteresis: int = 50
    humidity_hysteresis: float = 3.0


@dataclass(frozen=True)
class TuyaDeviceConfig:
    device_id: str
    ip: str
    local_key: str
    name: str = ""
    label: str = ""


@dataclass(frozen=True)
class ScheduleConfig:
    start_hour: int = 22
    end_hour: int = 7
    run_minutes: int = 10
    speed: str = "low"
    max_speed: str = ""


@dataclass(frozen=True)
class FanConfig:
    name: str
    label: str = ""
    shelly_host: str = ""
    co2_sensors: list[TuyaDeviceConfig] = field(default_factory=list)
    switch_inputs: list[int] = field(default_factory=list)
    humidity_sensor_ips: list[str] = field(default_factory=list)
    schedule: ScheduleConfig | None = None
    min_run_minutes: int = 0  # an automatic start keeps at least LOW this long (0 = off)


@dataclass(frozen=True)
class Config:
    poll_interval_seconds: int
    reconciliation_interval_seconds: int
    manual_override_minutes: int
    thresholds: ThresholdsConfig
    fans: list[FanConfig]
    webhook_host: str
    webhook_port: int = 8090
    sensor_cache_path: str = "/dev/shm/home-ventilation-sensor-cache.json"
    reading_cache_path: str = "/dev/shm/home-ventilation-reading-cache.json"
    status_file_path: str = "/dev/shm/home-ventilation-status.json"
    humidity_stale_minutes: int = 120
    # A sensor value that has not moved in this long is treated as frozen, even
    # when the device is still answering. Deliberately far larger than the poll
    # interval: not changing for a minute is normal, for half an hour is not.
    frozen_stale_seconds: int = 1800


def load_config(path: Path) -> Config:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with open(path, "rb") as f:
        raw = tomllib.load(f)

    thresholds = ThresholdsConfig(**raw.get("thresholds", {}))

    fans_raw = raw.get("fans", {})
    if not fans_raw:
        raise ValueError("At least one fan must be configured in [fans.*]")

    fans = []
    for name, fan_data in fans_raw.items():
        sched_raw = fan_data.get("schedule")

        co2_sensors = []
        for sensor_name, sensor_data in fan_data.get("co2_sensors", {}).items():
            sensor_label = sensor_data.get("label", sensor_name.replace("_", " ").title())
            co2_sensors.append(
                TuyaDeviceConfig(
                    device_id=sensor_data["device_id"],
                    ip=sensor_data["ip"],
                    local_key=sensor_data["local_key"],
                    name=sensor_name,
                    label=sensor_label,
                )
            )

        fan_label = fan_data.get("label", name.replace("_", " ").title())
        fans.append(
            FanConfig(
                name=name,
                label=fan_label,
                shelly_host=fan_data.get("shelly_host", ""),
                co2_sensors=co2_sensors,
                switch_inputs=fan_data.get("switch_inputs", []),
                humidity_sensor_ips=fan_data.get("humidity_sensor_ips", []),
                schedule=ScheduleConfig(**sched_raw) if sched_raw else None,
                min_run_minutes=fan_data.get("min_run_minutes", 0),
            )
        )

    # Resolve sensor_cache_path: use absolute as-is, resolve relative to config dir
    cache_path_raw = raw.get("sensor_cache_path", "/dev/shm/home-ventilation-sensor-cache.json")
    cache_path = Path(cache_path_raw)
    if not cache_path.is_absolute():
        cache_path = path.parent / cache_path

    webhook_host = raw.get("webhook_host")
    if not webhook_host:
        raise ValueError("webhook_host is required in config")

    # Resolve status_file_path the same way as sensor_cache_path
    status_path_raw = raw.get("status_file_path", "/dev/shm/home-ventilation-status.json")
    status_path = Path(status_path_raw)
    if not status_path.is_absolute():
        status_path = path.parent / status_path

    reading_cache_raw = raw.get(
        "reading_cache_path", "/dev/shm/home-ventilation-reading-cache.json"
    )
    reading_cache_path = Path(reading_cache_raw)
    if not reading_cache_path.is_absolute():
        reading_cache_path = path.parent / reading_cache_path

    config = Config(
        poll_interval_seconds=raw.get("poll_interval_seconds", 30),
        reconciliation_interval_seconds=raw.get("reconciliation_interval_seconds", 60),
        manual_override_minutes=raw.get("manual_override_minutes", 15),
        thresholds=thresholds,
        fans=fans,
        webhook_host=webhook_host,
        webhook_port=raw.get("webhook_port", 8090),
        sensor_cache_path=str(cache_path),
        reading_cache_path=str(reading_cache_path),
        status_file_path=str(status_path),
        humidity_stale_minutes=raw.get("humidity_stale_minutes", 120),
        frozen_stale_seconds=raw.get("frozen_stale_seconds", 1800),
    )
    _validate(config)
    return config


# The Shelly stops a cover command after this long; reconciliation must beat it.
_SHELLY_AUTO_STOP_SECONDS = 300
_SPEEDS = ("off", "low", "high")


def _validate(config: Config) -> None:
    """Refuse values that would misbehave quietly, before any device is touched."""
    problems = []
    if config.poll_interval_seconds <= 0:
        problems.append("poll_interval_seconds must be positive")
    if not 0 < config.reconciliation_interval_seconds < _SHELLY_AUTO_STOP_SECONDS:
        problems.append(
            f"reconciliation_interval_seconds must be between 0 and {_SHELLY_AUTO_STOP_SECONDS}"
            " (the Shelly auto-stops a cover command after that)"
        )
    t = config.thresholds
    if t.co2_low >= t.co2_high:
        problems.append("thresholds: co2_low must be below co2_high")
    if t.humidity_low >= t.humidity_high:
        problems.append("thresholds: humidity_low must be below humidity_high")
    if t.co2_hysteresis < 0 or t.humidity_hysteresis < 0:
        problems.append("thresholds: hysteresis must not be negative")
    for fan in config.fans:
        if not set(fan.switch_inputs) <= {0, 1}:
            problems.append(f"fans.{fan.name}: switch_inputs must be 0 and/or 1")
        if fan.min_run_minutes < 0:
            problems.append(f"fans.{fan.name}: min_run_minutes must not be negative")
        s = fan.schedule
        if s is None:
            continue
        if not (0 <= s.start_hour <= 23 and 0 <= s.end_hour <= 23):
            problems.append(f"fans.{fan.name}.schedule: hours must be 0-23")
        if s.start_hour == s.end_hour:
            problems.append(f"fans.{fan.name}.schedule: an equal start and end is an empty window")
        if not 0 <= s.run_minutes <= 60:
            problems.append(f"fans.{fan.name}.schedule: run_minutes must be 0-60")
        if s.speed not in _SPEEDS:
            problems.append(f"fans.{fan.name}.schedule: speed must be one of {_SPEEDS}")
        if s.max_speed not in ("", *_SPEEDS):
            problems.append(f"fans.{fan.name}.schedule: max_speed must be one of {_SPEEDS}")
    if problems:
        raise ValueError("Invalid config: " + "; ".join(problems))
