import asyncio
import logging
import signal
import time
from dataclasses import dataclass
from datetime import datetime

import httpx

from home_ventilation.config import Config, FanConfig, TuyaDeviceConfig
from home_ventilation.fan import decide_speed
from home_ventilation.models import FanSpeed, FanState, TuyaSensorReading
from home_ventilation.reading_cache import SENSOR_STALE_MULTIPLIER, ReadingCache
from home_ventilation.sensor_cache import SensorCache
from home_ventilation.shelly import (
    configure_humidity_sensor,
    configure_shelly_device,
    get_switch_inputs,
    refresh_fan_speed,
    set_fan_speed,
)
from home_ventilation.status_writer import write_status
from home_ventilation.tuya import configure_tuya_sensor, poll_tuya_sensor
from home_ventilation.webhook import create_webhook_app, start_webhook_server

logger = logging.getLogger(__name__)


_SHUTDOWN_TIMEOUT_SECONDS = 10


def _compute_wait_timeout(
    poll_interval: float,
    reconciliation_interval: float,
    last_sensor_poll: float,
    last_command_times: dict[str, float],
    now_monotonic: float,
) -> float:
    """Compute sleep duration until the next poll or reconciliation deadline."""
    time_to_next_poll = poll_interval - (now_monotonic - last_sensor_poll)
    time_to_next_reconciliation = reconciliation_interval
    for t in last_command_times.values():
        remaining = reconciliation_interval - (now_monotonic - t)
        time_to_next_reconciliation = min(time_to_next_reconciliation, remaining)
    return max(0.0, min(time_to_next_poll, time_to_next_reconciliation))


class _Reachability:
    """Log a Shelly going unreachable once, and its return once, instead of a traceback
    per retry (a breaker cycle used to leave ~500 of them in the journal)."""

    def __init__(self) -> None:
        self._down: set[str] = set()

    def failed(self, fan: str, host: str, error: httpx.HTTPError) -> None:
        if host not in self._down:
            self._down.add(host)
            logger.warning("[%s] Shelly %s unreachable: %s", fan, host, type(error).__name__)

    def ok(self, fan: str, host: str) -> None:
        if host in self._down:
            self._down.discard(host)
            logger.info("[%s] Shelly %s reachable again", fan, host)


@dataclass
class _Loop:
    """State shared by the per-fan control cycles."""

    config: Config
    shelly: httpx.AsyncClient
    sensor_cache: SensorCache
    reading_cache: ReadingCache
    switch_store: dict[str, dict[int, bool]]
    fan_states: dict[str, FanState]
    last_command_time: dict[str, float]
    cached_readings: dict[str, list[TuyaSensorReading | None]]
    reachability: _Reachability


async def _poll_sensors(
    sensors: list[TuyaDeviceConfig], reading_cache: ReadingCache, now: datetime
) -> list[TuyaSensorReading | None]:
    """Poll all sensors at once (each can take up to the 5 s socket timeout).

    An empty poll serves the last reading until the unreachable window expires.
    """
    polled = await asyncio.gather(
        *(poll_tuya_sensor(s.device_id, s.ip, s.local_key) for s in sensors)
    )
    readings: list[TuyaSensorReading | None] = []
    for sensor, reading in zip(sensors, polled, strict=True):
        reading_cache.observe(sensor.device_id, reading, now)
        readings.append(reading or reading_cache.recent(sensor.device_id, now))
    return readings


async def _control_fan(
    loop: _Loop, fan_cfg: FanConfig, now: datetime, monotonic_now: float, read_sensors: bool
) -> None:
    """One control cycle for one fan: read inputs, decide, command the Shelly."""
    state = loop.fan_states[fan_cfg.name]

    # Poll Tuya sensors on the slow cadence (network I/O)
    if read_sensors:
        loop.cached_readings[fan_cfg.name] = await _poll_sensors(
            fan_cfg.co2_sensors, loop.reading_cache, now
        )

    # Webhook humidity: read fresh every cycle (in-memory lookup)
    humidity_values = [
        loop.sensor_cache.get_humidity(ip, now) for ip in fan_cfg.humidity_sensor_ips
    ]

    # Read switch states from webhook store (no HTTP)
    if fan_cfg.shelly_host:
        all_switches = loop.switch_store.get(fan_cfg.shelly_host, {})
        relevant_switches = {k: v for k, v in all_switches.items() if k in fan_cfg.switch_inputs}
    else:
        relevant_switches = {}

    # Extract CO2 values for fan control (other readings are display-only)
    co2_values = [r.co2 if r else None for r in loop.cached_readings[fan_cfg.name]]

    # Decide speed
    new_speed, new_state = decide_speed(
        co2_values=co2_values,
        humidity_values=humidity_values,
        switch_states=relevant_switches,
        current_state=state,
        thresholds=loop.config.thresholds,
        override_minutes=loop.config.manual_override_minutes,
        now=now,
        schedule=fan_cfg.schedule,
    )

    speed_changed = new_speed != state.current_speed
    elapsed = monotonic_now - loop.last_command_time[fan_cfg.name]
    needs_reconciliation = elapsed >= loop.config.reconciliation_interval_seconds

    if fan_cfg.shelly_host and (speed_changed or needs_reconciliation):
        # Stamped before trying: a dead Shelly is retried at the reconciliation interval
        # (or on the next wake, for a speed change), not in a tight loop.
        loop.last_command_time[fan_cfg.name] = monotonic_now
        try:
            if speed_changed:
                logger.info(
                    "[%s] Speed change: %s -> %s (CO2=%s, humidity=%s)",
                    fan_cfg.name,
                    state.current_speed.value,
                    new_speed.value,
                    co2_values,
                    humidity_values,
                )
                await set_fan_speed(loop.shelly, fan_cfg.shelly_host, new_speed)
            else:
                logger.debug("[%s] Reconciliation: re-issuing %s", fan_cfg.name, new_speed.value)
                await refresh_fan_speed(loop.shelly, fan_cfg.shelly_host, new_speed)
        except httpx.HTTPError as e:
            # Keep the old state: a failed speed change is tried again next wake.
            loop.reachability.failed(fan_cfg.name, fan_cfg.shelly_host, e)
            return
        loop.reachability.ok(fan_cfg.name, fan_cfg.shelly_host)
    elif read_sensors:
        logger.debug(
            "[%s] Speed unchanged: %s (CO2=%s, humidity=%s)",
            fan_cfg.name,
            new_speed.value,
            co2_values,
            humidity_values,
        )

    loop.fan_states[fan_cfg.name] = new_state


async def _control_fan_logged(
    loop: _Loop, fan_cfg: FanConfig, now: datetime, monotonic_now: float, read_sensors: bool
) -> None:
    """_control_fan that never raises, so one fan's bug can't stop the other's cycle."""
    try:
        await _control_fan(loop, fan_cfg, now, monotonic_now, read_sensors)
    except Exception:
        logger.exception("[%s] Error in control cycle", fan_cfg.name)


async def run(config: Config) -> None:
    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()

    def _request_shutdown():
        if main_task and not main_task.done():
            main_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _request_shutdown)

    shelly_client = httpx.AsyncClient(timeout=10.0)

    # Shared state for webhook-driven switch inputs
    switch_store: dict[str, dict[int, bool]] = {}
    reevaluate = asyncio.Event()

    sensor_cache = SensorCache(config.sensor_cache_path, config.humidity_stale_minutes)
    reading_cache = ReadingCache(
        config.reading_cache_path,
        stale_after_seconds=SENSOR_STALE_MULTIPLIER * config.poll_interval_seconds,
        frozen_after_seconds=config.frozen_stale_seconds,
    )
    webhook_app = create_webhook_app(
        sensor_cache,
        switch_store,
        reevaluate,
        switch_hosts={fan.shelly_host for fan in config.fans if fan.shelly_host},
        humidity_hosts={ip for fan in config.fans for ip in fan.humidity_sensor_ips},
    )
    webhook_runner = await start_webhook_server(webhook_app, config.webhook_port)

    # Per-fan state
    fan_states: dict[str, FanState] = {fan.name: FanState() for fan in config.fans}

    # Track last command time per fan for reconciliation
    last_command_time: dict[str, float] = {fan.name: 0.0 for fan in config.fans}

    # Cached sensor readings per fan
    cached_readings: dict[str, list[TuyaSensorReading | None]] = {
        fan.name: [] for fan in config.fans
    }
    last_sensor_poll = 0.0  # force immediate first sensor read

    # Configure devices on startup
    for fan_cfg in config.fans:
        if fan_cfg.shelly_host:
            await configure_shelly_device(
                shelly_client,
                fan_cfg.shelly_host,
                fan_cfg.switch_inputs,
                config.webhook_host,
                config.webhook_port,
            )
            if webhook_runner is None:
                # No webhooks to report the release: a seeded ON would hold HIGH for good.
                switch_store[fan_cfg.shelly_host] = {}
            else:
                try:
                    initial_switches = await get_switch_inputs(shelly_client, fan_cfg.shelly_host)
                    switch_store[fan_cfg.shelly_host] = initial_switches
                    logger.info("[%s] Seeded switch state: %s", fan_cfg.name, initial_switches)
                except Exception:
                    logger.exception("[%s] Failed to seed switch state", fan_cfg.name)
                    switch_store[fan_cfg.shelly_host] = {}
        for sensor_ip in fan_cfg.humidity_sensor_ips:
            await configure_humidity_sensor(
                shelly_client, sensor_ip, config.webhook_host, config.webhook_port
            )
        for sensor in fan_cfg.co2_sensors:
            await configure_tuya_sensor(sensor.device_id, sensor.ip, sensor.local_key)

    ctl = _Loop(
        config=config,
        shelly=shelly_client,
        sensor_cache=sensor_cache,
        reading_cache=reading_cache,
        switch_store=switch_store,
        fan_states=fan_states,
        last_command_time=last_command_time,
        cached_readings=cached_readings,
        reachability=_Reachability(),
    )

    logger.info(
        "Starting ventilation daemon (sensors every %ds, reconciliation every %ds,"
        " webhook port %d), %d fan(s)",
        config.poll_interval_seconds,
        config.reconciliation_interval_seconds,
        config.webhook_port,
        len(config.fans),
    )

    try:
        while True:
            now = datetime.now().astimezone()  # aware local time for schedule checks
            monotonic_now = time.monotonic()

            # Read sensors if enough time has passed
            read_sensors = (monotonic_now - last_sensor_poll) >= config.poll_interval_seconds
            if read_sensors:
                last_sensor_poll = monotonic_now

            # Fans run concurrently: a slow sensor or a dead Shelly on one fan must not
            # hold up the other.
            await asyncio.gather(
                *(
                    _control_fan_logged(ctl, fan_cfg, now, monotonic_now, read_sensors)
                    for fan_cfg in config.fans
                )
            )

            # Write status snapshot for external consumers (best-effort)
            write_status(
                config.status_file_path,
                config.fans,
                fan_states,
                cached_readings,
                sensor_cache,
                reading_cache,
                now,
            )

            # Wait for webhook event or next scheduled action (poll / reconciliation)
            timeout = _compute_wait_timeout(
                config.poll_interval_seconds,
                config.reconciliation_interval_seconds,
                last_sensor_poll,
                last_command_time,
                time.monotonic(),
            )
            try:
                await asyncio.wait_for(reevaluate.wait(), timeout=timeout)
            except TimeoutError:
                pass  # scheduled tick (poll or reconciliation)
            reevaluate.clear()

    except asyncio.CancelledError:
        pass
    finally:
        logger.info("Shutting down")
        # Remove signal handlers so a second signal force-kills immediately
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)

        if webhook_runner is not None:
            await webhook_runner.cleanup()
        await shelly_client.aclose()

        # Turn off all fans on shutdown (with timeout)
        try:
            async with asyncio.timeout(_SHUTDOWN_TIMEOUT_SECONDS):
                async with httpx.AsyncClient(timeout=5.0) as client:
                    for fan_cfg in config.fans:
                        if not fan_cfg.shelly_host:
                            continue
                        try:
                            await set_fan_speed(client, fan_cfg.shelly_host, FanSpeed.OFF)
                            logger.info("[%s] Turned off on shutdown", fan_cfg.name)
                        except Exception:
                            logger.exception("[%s] Failed to turn off on shutdown", fan_cfg.name)
        except TimeoutError:
            logger.warning("Timed out turning off fans during shutdown")
