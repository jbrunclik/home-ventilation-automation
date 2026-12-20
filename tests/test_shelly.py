"""Tests for the Shelly 2PM cover-mode fan control client.

Cover mode is what prevents both motor relays from energizing at once. The
sequencing assertions here are safety invariants, not style preferences — see
the motor-burnout warning in CLAUDE.md.
"""

import json
import logging

import httpx
import pytest

from home_ventilation.models import FanSpeed
from home_ventilation.shelly import (
    _configure_webhooks,
    _harden,
    configure_humidity_sensor,
    configure_shelly_device,
    get_cover_status,
    read_switch_inputs,
    refresh_fan_speed,
    set_fan_speed,
)

HOST = "10.0.0.53"


def _client(handler):
    """Build an AsyncClient backed by a recording mock transport."""
    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler)), calls


def _ok(payload=None):
    return lambda request: httpx.Response(200, json=payload or {})


def _paths(calls):
    return [c.url.path for c in calls]


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """The 0.5s stop-transition delay is asserted separately, not waited on."""
    slept = []

    async def _sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("home_ventilation.shelly.asyncio.sleep", _sleep)
    return slept


class TestSetFanSpeed:
    @pytest.mark.parametrize(
        ("speed", "expected"),
        [
            (FanSpeed.LOW, "/rpc/Cover.Open"),
            (FanSpeed.HIGH, "/rpc/Cover.Close"),
        ],
    )
    async def test_always_stops_before_switching(self, speed, expected):
        """Cover cannot move directly between Open and Close."""
        client, calls = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, speed)

        assert _paths(calls) == ["/rpc/Cover.Stop", expected]

    async def test_off_issues_stop_only(self):
        client, calls = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, FanSpeed.OFF)

        assert _paths(calls) == ["/rpc/Cover.Stop"]

    async def test_waits_between_stop_and_the_new_command(self, no_sleep):
        client, _ = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, FanSpeed.HIGH)

        assert no_sleep == [0.5]

    async def test_off_does_not_wait(self, no_sleep):
        client, _ = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, FanSpeed.OFF)

        assert no_sleep == []

    async def test_targets_cover_id_zero(self):
        client, calls = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, FanSpeed.LOW)

        assert all(c.url.params["id"] == "0" for c in calls)

    async def test_failure_propagates_to_the_caller(self):
        client, _ = _client(lambda r: httpx.Response(500))
        async with client:
            with pytest.raises(httpx.HTTPStatusError):
                await set_fan_speed(client, HOST, FanSpeed.LOW)

    async def test_never_opens_and_closes_in_one_call(self):
        """Both relays energizing together burns out the motor."""
        client, calls = _client(_ok())
        async with client:
            await set_fan_speed(client, HOST, FanSpeed.HIGH)

        paths = _paths(calls)
        assert not ("/rpc/Cover.Open" in paths and "/rpc/Cover.Close" in paths)


class TestRefreshFanSpeed:
    @pytest.mark.parametrize(
        ("speed", "expected"),
        [
            (FanSpeed.OFF, "/rpc/Cover.Stop"),
            (FanSpeed.LOW, "/rpc/Cover.Open"),
            (FanSpeed.HIGH, "/rpc/Cover.Close"),
        ],
    )
    async def test_reissues_a_single_command(self, speed, expected):
        """Refresh resets the 300s auto-stop; it must not stop the fan first."""
        client, calls = _client(_ok())
        async with client:
            await refresh_fan_speed(client, HOST, speed)

        assert _paths(calls) == [expected]

    async def test_does_not_sleep(self, no_sleep):
        client, _ = _client(_ok())
        async with client:
            await refresh_fan_speed(client, HOST, FanSpeed.LOW)

        assert no_sleep == []

    async def test_failure_propagates(self):
        client, _ = _client(lambda r: httpx.Response(503))
        async with client:
            with pytest.raises(httpx.HTTPStatusError):
                await refresh_fan_speed(client, HOST, FanSpeed.LOW)


class TestGetCoverStatus:
    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            ("opening", FanSpeed.LOW),
            ("closing", FanSpeed.HIGH),
            ("stopped", FanSpeed.OFF),
            ("open", FanSpeed.OFF),
            ("unknown-state", FanSpeed.OFF),
        ],
    )
    async def test_maps_cover_state_to_speed(self, state, expected):
        client, _ = _client(_ok({"state": state}))
        async with client:
            assert await get_cover_status(client, HOST) == expected

    async def test_unreachable_device_reads_as_off(self):
        client, _ = _client(lambda r: httpx.Response(500))
        async with client:
            assert await get_cover_status(client, HOST) == FanSpeed.OFF

    async def test_missing_state_key_reads_as_off(self):
        client, _ = _client(_ok({}))
        async with client:
            assert await get_cover_status(client, HOST) == FanSpeed.OFF


class TestReadSwitchInputs:
    async def test_reads_only_the_configured_inputs(self):
        client, calls = _client(lambda r: httpx.Response(200, json={"state": True}))
        async with client:
            assert await read_switch_inputs(client, HOST, [1]) == {1: True}

        assert [c.url.params["id"] for c in calls] == ["1"]

    async def test_failure_propagates(self):
        """Unknown is not OFF: the caller keeps the state it had."""
        client, _ = _client(lambda r: httpx.Response(500))
        async with client:
            with pytest.raises(httpx.HTTPError):
                await read_switch_inputs(client, HOST, [0])


def _device(config, restart_required=False):
    """Serve Shelly.GetConfig; acknowledge every SetConfig."""

    def handler(request):
        if request.url.path == "/rpc/Shelly.GetConfig":
            return httpx.Response(200, json=config)
        return httpx.Response(200, json={"restart_required": restart_required})

    return handler


HARDENED = {
    "wifi": {"ap": {"enable": False}},
    "ble": {"enable": False, "rpc": {"enable": False}},
    "cloud": {"enable": False},
    "matter": {"enable": False},
}


class TestHarden:
    async def test_hardened_device_gets_no_writes(self):
        client, calls = _client(_device(HARDENED))
        async with client:
            await _harden(client, HOST)

        assert _paths(calls) == ["/rpc/Shelly.GetConfig"]

    async def test_turns_off_every_open_side_door(self):
        config = {
            "wifi": {"ap": {"enable": True}},
            "ble": {"enable": True, "rpc": {"enable": True}},
            "cloud": {"enable": True},
            "matter": {"enable": True},
        }
        client, calls = _client(_device(config))
        async with client:
            await _harden(client, HOST)

        writes = {c.url.path: json.loads(c.content) for c in calls[1:]}
        assert writes == {
            "/rpc/WiFi.SetConfig": {"config": {"ap": {"enable": False}}},
            "/rpc/BLE.SetConfig": {"config": {"rpc": {"enable": False}}},
            "/rpc/Cloud.SetConfig": {"config": {"enable": False}},
            "/rpc/Matter.SetConfig": {"config": {"enable": False}},
        }

    async def test_writes_only_what_differs(self):
        """The live fan Shellys: everything off except Matter."""
        config = {**HARDENED, "matter": {"enable": True}}
        client, calls = _client(_device(config))
        async with client:
            await _harden(client, HOST)

        assert _paths(calls) == ["/rpc/Shelly.GetConfig", "/rpc/Matter.SetConfig"]

    async def test_absent_component_is_skipped(self):
        """A device without Matter (H&T Gen3) has no Matter.SetConfig to call."""
        config = {k: v for k, v in HARDENED.items() if k != "matter"}
        config["cloud"] = {"enable": True}
        client, calls = _client(_device(config))
        async with client:
            await _harden(client, HOST)

        assert _paths(calls) == ["/rpc/Shelly.GetConfig", "/rpc/Cloud.SetConfig"]

    async def test_never_reboots(self):
        config = {**HARDENED, "matter": {"enable": True}}
        client, calls = _client(_device(config, restart_required=True))
        async with client:
            await _harden(client, HOST)

        assert "/rpc/Shelly.Reboot" not in _paths(calls)

    async def test_failed_read_propagates(self):
        client, _ = _client(lambda r: httpx.Response(500))
        async with client:
            with pytest.raises(httpx.HTTPStatusError):
                await _harden(client, HOST)


class TestFailureLogging:
    @pytest.mark.parametrize("command", [set_fan_speed, refresh_fan_speed])
    async def test_command_failure_is_left_to_the_caller(self, command, caplog):
        """The daemon logs an outage once; a traceback here per retry floods the journal."""
        client, _ = _client(lambda r: httpx.Response(503))
        async with client:
            with pytest.raises(httpx.HTTPStatusError):
                await command(client, HOST, FanSpeed.LOW)

        assert caplog.records == []


def _hooks_handler(hooks, fail_writes=False):
    """Shelly with the given Webhook.List; records writes, optionally failing them."""

    def handler(request):
        path = request.url.path
        if path.endswith("Webhook.List"):
            return httpx.Response(200, json={"hooks": hooks})
        if path.endswith(("Shelly.GetDeviceInfo", "Shelly.GetConfig")):
            return httpx.Response(200, json={})
        if path.endswith("Humidity.GetConfig"):
            return httpx.Response(200, json={"report_thr": 1.0})
        if fail_writes and request.method == "POST":
            return httpx.Response(500)
        return httpx.Response(200, json={})

    return handler


SWITCH_URL = "http://10.0.0.1:8002/webhook/shelly?input_id=0&state="


def _switch_hooks(enable=True):
    return [
        {
            "id": 1,
            "cid": 0,
            "event": "input.toggle_on",
            "urls": [SWITCH_URL + "on"],
            "enable": enable,
        },
        {
            "id": 2,
            "cid": 0,
            "event": "input.toggle_off",
            "urls": [SWITCH_URL + "off"],
            "enable": True,
        },
    ]


class TestConfigureWebhooks:
    async def test_disabled_webhook_is_re_enabled(self):
        """A disabled hook with the right URL used to count as configured."""
        client, calls = _client(_hooks_handler(_switch_hooks(enable=False)))
        async with client:
            await _configure_webhooks(client, HOST, [0], "10.0.0.1", 8002)

        updates = [json.loads(c.content) for c in calls if c.url.path.endswith("Webhook.Update")]
        assert updates == [{"id": 1, "enable": True, "urls": [SWITCH_URL + "on"]}]

    async def test_configured_webhooks_are_left_alone(self):
        client, calls = _client(_hooks_handler(_switch_hooks()))
        async with client:
            await _configure_webhooks(client, HOST, [0], "10.0.0.1", 8002)

        assert [c for c in calls if c.method == "POST"] == []

    async def test_failed_write_is_not_reported_as_done(self, caplog):
        client, _ = _client(_hooks_handler([], fail_writes=True))
        async with client:
            with caplog.at_level(logging.INFO), pytest.raises(httpx.HTTPError):
                await _configure_webhooks(client, HOST, [0], "10.0.0.1", 8002)

        assert not any("Created webhook" in r.getMessage() for r in caplog.records)


HUM_URL = "http://10.0.0.1:8002/webhook/shelly?hum=${ev.rh}"


class TestConfigureHumiditySensor:
    async def test_disabled_humidity_webhook_is_re_enabled(self):
        hooks = [
            {"id": 3, "cid": 0, "event": "humidity.change", "urls": [HUM_URL], "enable": False}
        ]
        client, calls = _client(_hooks_handler(hooks))
        async with client:
            await configure_humidity_sensor(client, "10.0.0.50", "10.0.0.1", 8002)

        updates = [json.loads(c.content) for c in calls if c.url.path.endswith("Webhook.Update")]
        assert updates == [{"id": 3, "enable": True, "urls": [HUM_URL]}]

    async def test_failed_write_is_logged_as_failure(self, caplog):
        client, _ = _client(_hooks_handler([], fail_writes=True))
        async with client:
            with caplog.at_level(logging.INFO, logger="home_ventilation.shelly"):
                await configure_humidity_sensor(client, "10.0.0.50", "10.0.0.1", 8002)

        messages = [r.getMessage() for r in caplog.records]
        assert not any("Created humidity webhook" in m for m in messages)
        assert any("Failed to configure H&T sensor" in m for m in messages)


async def test_failed_hardening_does_not_skip_the_motor_setup():
    """Cloud/BLE settings are optional; detached + locked inputs and webhooks are not."""

    def handler(request):
        path = request.url.path
        if path.endswith("Shelly.GetConfig"):
            return httpx.Response(500)
        if path.endswith("Input.GetConfig"):
            return httpx.Response(200, json={"type": "switch"})
        if path.endswith("Webhook.List"):
            return httpx.Response(200, json={"hooks": []})
        return httpx.Response(200, json={})

    client, calls = _client(handler)
    async with client:
        await configure_shelly_device(client, HOST, [0], "10.0.0.1", 8002)

    paths = [c.url.path for c in calls]
    assert any(p.endswith("Cover.SetConfig") for p in paths)
    assert any(p.endswith("Webhook.Create") for p in paths)
