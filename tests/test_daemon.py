import asyncio
import logging
import time
from datetime import UTC, datetime

import httpx
import pytest

from home_ventilation.config import Config, FanConfig, TuyaDeviceConfig
from home_ventilation.daemon import (
    _compute_wait_timeout,
    _control_fan,
    _Loop,
    _poll_sensors,
    _Reachability,
)
from home_ventilation.models import FanSpeed, FanState, TuyaSensorReading
from home_ventilation.reading_cache import ReadingCache
from home_ventilation.sensor_cache import SensorCache
from tests.conftest import DEFAULT_THRESHOLDS


def test_poll_wakes_before_reconciliation():
    """poll_interval=30 should wake loop before reconciliation_interval=60."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=100.0,
        last_command_times={"fan1": 100.0},
        now_monotonic=100.0,
    )
    assert timeout == 30.0


def test_reconciliation_sooner_than_poll():
    """When reconciliation is due sooner, it should win."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=95.0,  # 5s ago, next poll in 25s
        last_command_times={"fan1": 50.0},  # 50s ago, next reconciliation in 10s
        now_monotonic=100.0,
    )
    assert timeout == 10.0


def test_overdue_deadlines_clamp_to_zero():
    """Overdue deadlines should result in 0, not negative."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=50.0,  # 50s ago, overdue
        last_command_times={"fan1": 30.0},  # 70s ago, overdue
        now_monotonic=100.0,
    )
    assert timeout == 0.0


def test_multiple_fans_soonest_reconciliation_wins():
    """With multiple fans, the soonest reconciliation deadline wins."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=100.0,  # just polled, next in 30s
        last_command_times={"fan1": 100.0, "fan2": 55.0},  # fan2 due in 15s
        now_monotonic=100.0,
    )
    assert timeout == 15.0


def test_initial_state_forces_immediate():
    """last_sensor_poll=0 means first poll is immediate."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=0.0,
        last_command_times={"fan1": 0.0},
        now_monotonic=100.0,
    )
    assert timeout == 0.0


def test_no_fans_uses_poll_interval():
    """With no fans, only poll interval matters."""
    timeout = _compute_wait_timeout(
        poll_interval=30,
        reconciliation_interval=60,
        last_sensor_poll=100.0,
        last_command_times={},
        now_monotonic=100.0,
    )
    assert timeout == 30.0


# --- Per-fan control cycle ---
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
HOST = "10.0.0.53"


def _sensor(n: int) -> TuyaDeviceConfig:
    return TuyaDeviceConfig(device_id=f"dev{n}", ip=f"10.0.0.{60 + n}", local_key="k")


@pytest.fixture
def reading_cache(tmp_path):
    return ReadingCache(
        str(tmp_path / "r.json"), stale_after_seconds=90, frozen_after_seconds=1800
    )


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    async def _sleep(_):
        pass

    monkeypatch.setattr("home_ventilation.shelly.asyncio.sleep", _sleep)


def _loop(tmp_path, reading_cache, handler, fan: FanConfig) -> _Loop:
    config = Config(
        poll_interval_seconds=30,
        reconciliation_interval_seconds=60,
        manual_override_minutes=10,
        thresholds=DEFAULT_THRESHOLDS,
        fans=[fan],
        webhook_host="10.0.0.1",
    )
    return _Loop(
        config=config,
        shelly=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        sensor_cache=SensorCache(str(tmp_path / "s.json"), stale_minutes=120),
        reading_cache=reading_cache,
        switch_store={},
        fan_states={fan.name: FanState()},
        last_command_time={fan.name: 0.0},
        cached_readings={fan.name: []},
        reachability=_Reachability(),
    )


def _unreachable(request):
    raise httpx.ConnectTimeout("timed out", request=request)


class TestPollSensors:
    async def test_sensors_are_polled_concurrently(self, monkeypatch, reading_cache):
        """One slow sensor must not hold up the others (or a wall switch press)."""

        async def slow_poll(device_id, ip, local_key):
            # Blocks a worker thread like tinytuya does (asyncio.sleep is patched out here).
            await asyncio.to_thread(time.sleep, 0.2)
            return TuyaSensorReading(co2=int(device_id[3:]))

        monkeypatch.setattr("home_ventilation.daemon.poll_tuya_sensor", slow_poll)
        start = time.monotonic()
        readings = await _poll_sensors([_sensor(1), _sensor(2), _sensor(3)], reading_cache, NOW)

        assert time.monotonic() - start < 0.4
        assert [r.co2 for r in readings] == [1, 2, 3]

    async def test_empty_poll_serves_the_last_reading(self, monkeypatch, reading_cache):
        reading_cache.observe("dev1", TuyaSensorReading(co2=900), NOW)

        async def empty_poll(device_id, ip, local_key):
            return None

        monkeypatch.setattr("home_ventilation.daemon.poll_tuya_sensor", empty_poll)
        readings = await _poll_sensors([_sensor(1)], reading_cache, NOW)

        assert readings == [TuyaSensorReading(co2=900)]


class TestUnreachableShelly:
    async def test_failed_refresh_waits_for_the_next_reconciliation(self, tmp_path, reading_cache):
        """A dead Shelly must not be retried in a tight loop (each try blocks up to 5 s)."""
        fan = FanConfig(name="bathroom", shelly_host=HOST)
        loop = _loop(tmp_path, reading_cache, _unreachable, fan)

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert loop.last_command_time["bathroom"] == 1000.0

    async def test_failed_speed_change_is_retried(self, tmp_path, reading_cache):
        """The fan state keeps the old speed, so the next wake tries the change again."""
        fan = FanConfig(name="bathroom", shelly_host=HOST)
        loop = _loop(tmp_path, reading_cache, _unreachable, fan)
        loop.fan_states["bathroom"] = FanState(current_speed=FanSpeed.LOW)

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert loop.fan_states["bathroom"].current_speed == FanSpeed.LOW

    async def test_outage_is_logged_once_without_traceback(self, tmp_path, reading_cache, caplog):
        fan = FanConfig(name="bathroom", shelly_host=HOST)
        loop = _loop(tmp_path, reading_cache, _unreachable, fan)

        with caplog.at_level(logging.DEBUG):
            for t in (1000.0, 1060.0, 1120.0):
                await _control_fan(loop, fan, NOW, monotonic_now=t, read_sensors=False)

        problems = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert len(problems) == 1
        assert HOST in problems[0].getMessage()
        assert problems[0].exc_info is None

    async def test_recovery_is_logged(self, tmp_path, reading_cache, caplog):
        fan = FanConfig(name="bathroom", shelly_host=HOST)
        up = False

        def handler(request):
            if not up:
                raise httpx.ConnectTimeout("timed out", request=request)
            return httpx.Response(200, json={})

        loop = _loop(tmp_path, reading_cache, handler, fan)
        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)
        up = True
        with caplog.at_level(logging.INFO, logger="home_ventilation.daemon"):
            await _control_fan(loop, fan, NOW, monotonic_now=1060.0, read_sensors=False)

        assert any("reachable again" in r.getMessage() for r in caplog.records)

    async def test_healthy_shelly_logs_no_recovery(self, tmp_path, reading_cache, caplog):
        fan = FanConfig(name="bathroom", shelly_host=HOST)
        loop = _loop(tmp_path, reading_cache, lambda r: httpx.Response(200, json={}), fan)

        with caplog.at_level(logging.INFO, logger="home_ventilation.daemon"):
            await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert not any("reachable" in r.getMessage() for r in caplog.records)
