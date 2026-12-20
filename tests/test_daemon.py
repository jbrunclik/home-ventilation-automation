import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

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


def _ok(request):
    return httpx.Response(200, json={})


class TestCo2ForControl:
    async def test_partial_response_does_not_stop_the_fan(
        self, tmp_path, monkeypatch, reading_cache
    ):
        """00:08:32 low -> off (CO2=[None]), 00:09:02 off -> low (CO2=[937])."""
        fan = FanConfig(name="shower", shelly_host=HOST, co2_sensors=[_sensor(1)])
        loop = _loop(tmp_path, reading_cache, _ok, fan)
        responses = iter(
            [TuyaSensorReading(co2=937, temperature=21.0), TuyaSensorReading(temperature=21.0)]
        )

        async def poll(device_id, ip, local_key):
            return next(responses)

        monkeypatch.setattr("home_ventilation.daemon.poll_tuya_sensor", poll)
        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=True)
        assert loop.fan_states["shower"].current_speed == FanSpeed.LOW

        await _control_fan(
            loop, fan, NOW + timedelta(seconds=30), monotonic_now=1030.0, read_sensors=True
        )
        assert loop.fan_states["shower"].current_speed == FanSpeed.LOW

    async def test_frozen_sensor_does_not_drive_the_fan(
        self, tmp_path, monkeypatch, reading_cache
    ):
        fan = FanConfig(name="bathroom", shelly_host=HOST, co2_sensors=[_sensor(1)])
        loop = _loop(tmp_path, reading_cache, _ok, fan)
        reading_cache.observe("dev1", TuyaSensorReading(co2=1500), NOW)

        async def poll(device_id, ip, local_key):
            return TuyaSensorReading(co2=1500)

        monkeypatch.setattr("home_ventilation.daemon.poll_tuya_sensor", poll)
        later = NOW + timedelta(seconds=1830)
        await _control_fan(loop, fan, later, monotonic_now=1000.0, read_sensors=True)

        assert loop.fan_states["bathroom"].current_speed == FanSpeed.OFF


def _switch_handler(states: dict[int, bool], on_read=None):
    """Shelly answering Input.GetStatus from `states`; cover commands succeed."""

    def handler(request):
        if request.url.path.endswith("Input.GetStatus"):
            if on_read:
                on_read()
            return httpx.Response(200, json={"state": states[int(request.url.params["id"])]})
        return httpx.Response(200, json={})

    return handler


class TestSwitchReconciliation:
    async def test_lost_release_is_caught_and_starts_the_cooldown(self, tmp_path, reading_cache):
        """The OFF webhook never arrived: HIGH would otherwise be re-sent forever."""
        fan = FanConfig(name="bathroom", shelly_host=HOST, switch_inputs=[0])
        loop = _loop(tmp_path, reading_cache, _switch_handler({0: False}), fan)
        loop.switch_store[HOST] = {0: True}
        loop.fan_states["bathroom"] = FanState(
            current_speed=FanSpeed.HIGH, previous_switch_states={0: True}
        )

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert loop.switch_store[HOST] == {0: False}
        state = loop.fan_states["bathroom"]
        assert state.current_speed == FanSpeed.HIGH
        assert state.override_until == NOW + timedelta(minutes=10)

    async def test_webhook_during_the_read_wins(self, tmp_path, reading_cache):
        fan = FanConfig(name="bathroom", shelly_host=HOST, switch_inputs=[0])
        loop = None

        def press():  # the ON webhook lands while the (older) read is in flight
            loop.switch_store[HOST][0] = True

        loop = _loop(tmp_path, reading_cache, _switch_handler({0: False}, on_read=press), fan)
        loop.switch_store[HOST] = {0: False}

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert loop.switch_store[HOST] == {0: True}
        assert loop.fan_states["bathroom"].current_speed == FanSpeed.HIGH

    async def test_failed_read_keeps_the_known_state(self, tmp_path, reading_cache):
        fan = FanConfig(name="bathroom", shelly_host=HOST, switch_inputs=[0])
        loop = _loop(tmp_path, reading_cache, _unreachable, fan)
        loop.switch_store[HOST] = {0: True}

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert loop.switch_store[HOST] == {0: True}

    async def test_inputs_are_not_read_between_reconciliations(self, tmp_path, reading_cache):
        """A webhook wakeup must not wait on an extra HTTP round trip."""
        fan = FanConfig(name="bathroom", shelly_host=HOST, switch_inputs=[0])
        paths = []

        def handler(request):
            paths.append(request.url.path)
            return httpx.Response(200, json={"state": False})

        loop = _loop(tmp_path, reading_cache, handler, fan)
        loop.last_command_time["bathroom"] = 990.0

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        assert not any(p.endswith("Input.GetStatus") for p in paths)


class TestSwitchReleases:
    async def test_quick_press_between_decisions_still_starts_the_cooldown(
        self, tmp_path, reading_cache
    ):
        fan = FanConfig(name="bathroom", shelly_host=HOST, switch_inputs=[0])
        loop = _loop(tmp_path, reading_cache, _ok, fan)
        loop.last_command_time["bathroom"] = 990.0  # no reconciliation read
        loop.switch_store[HOST] = {0: False}  # ON then OFF, both already applied
        loop.switch_releases[HOST] = {0}

        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

        state = loop.fan_states["bathroom"]
        assert state.current_speed == FanSpeed.HIGH
        assert state.override_until == NOW + timedelta(minutes=10)
        assert loop.switch_releases.get(HOST, set()) == set()


async def test_failed_speed_change_is_not_logged_as_a_change(tmp_path, reading_cache, caplog):
    """During an outage the change was logged on every retry (~120 lines an hour)."""
    fan = FanConfig(name="bathroom", shelly_host=HOST)
    loop = _loop(tmp_path, reading_cache, _unreachable, fan)
    loop.fan_states["bathroom"] = FanState(current_speed=FanSpeed.LOW)

    with caplog.at_level(logging.INFO, logger="home_ventilation.daemon"):
        await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

    assert not any("Speed change" in r.getMessage() for r in caplog.records)


async def test_fan_without_shelly_does_not_spin_the_loop(tmp_path, reading_cache):
    """No command is ever sent, so its reconciliation deadline must still move on."""
    fan = FanConfig(name="sensors_only")
    loop = _loop(tmp_path, reading_cache, _ok, fan)

    await _control_fan(loop, fan, NOW, monotonic_now=1000.0, read_sensors=False)

    assert loop.last_command_time["sensors_only"] == 1000.0


async def test_devices_are_configured_concurrently(monkeypatch):
    """Sequential setup took ~22 s (asleep H&Ts, a dead Tuya), all of it with the fans off."""
    from home_ventilation.daemon import _configure_devices

    done = []

    async def slow(*args, **kwargs):
        await asyncio.to_thread(time.sleep, 0.2)
        done.append(args)

    for name in ("configure_shelly_device", "configure_humidity_sensor", "configure_tuya_sensor"):
        monkeypatch.setattr(f"home_ventilation.daemon.{name}", slow)
    fans = [
        FanConfig(
            name="shower",
            shelly_host="10.0.0.51",
            humidity_sensor_ips=["10.0.0.50"],
            co2_sensors=[_sensor(1)],
        ),
        FanConfig(name="bathroom", shelly_host=HOST, co2_sensors=[_sensor(2), _sensor(3)]),
    ]
    config = Config(
        poll_interval_seconds=30,
        reconciliation_interval_seconds=60,
        manual_override_minutes=10,
        thresholds=DEFAULT_THRESHOLDS,
        fans=fans,
        webhook_host="10.0.0.1",
    )

    start = time.monotonic()
    await _configure_devices(config, httpx.AsyncClient())

    assert len(done) == 6
    assert time.monotonic() - start < 0.5


class TestRunCounters:
    async def _cycle(self, loop, fan, co2, t, mono):
        loop.reading_cache.observe("dev1", TuyaSensorReading(co2=co2), t)
        await _control_fan(loop, fan, t, monotonic_now=mono, read_sensors=False)

    async def test_start_is_counted_and_speed_since_set(self, tmp_path, reading_cache):
        fan = FanConfig(name="shower", shelly_host=HOST, co2_sensors=[_sensor(1)])
        loop = _loop(tmp_path, reading_cache, _ok, fan)

        await self._cycle(loop, fan, 900, NOW, 1000.0)

        state = loop.fan_states["shower"]
        assert state.speed_since == NOW
        assert state.starts == [NOW]

    async def test_unchanged_speed_keeps_its_counters(self, tmp_path, reading_cache):
        fan = FanConfig(name="shower", shelly_host=HOST, co2_sensors=[_sensor(1)])
        loop = _loop(tmp_path, reading_cache, _ok, fan)
        await self._cycle(loop, fan, 900, NOW, 1000.0)

        later = NOW + timedelta(seconds=30)
        await self._cycle(loop, fan, 905, later, 1030.0)

        state = loop.fan_states["shower"]
        assert state.speed_since == NOW
        assert state.starts == [NOW]

    async def test_only_starts_from_off_count_and_old_ones_drop(self, tmp_path, reading_cache):
        fan = FanConfig(name="shower", shelly_host=HOST, co2_sensors=[_sensor(1)])
        loop = _loop(tmp_path, reading_cache, _ok, fan)
        old = NOW - timedelta(hours=25)
        loop.fan_states["shower"] = FanState(
            current_speed=FanSpeed.LOW, starts=[old], speed_since=old
        )

        await self._cycle(loop, fan, 1300, NOW, 1000.0)  # LOW -> HIGH: not a start

        state = loop.fan_states["shower"]
        assert state.speed_since == NOW
        assert state.starts == []
