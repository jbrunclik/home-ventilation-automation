import asyncio
import socket
from datetime import UTC, datetime

import pytest

from home_ventilation.sensor_cache import SensorCache
from home_ventilation.webhook import create_webhook_app, start_webhook_server

LOCAL = "127.0.0.1"  # the test client's address: the configured device in most tests


@pytest.fixture
def sensor_cache(tmp_path):
    return SensorCache(str(tmp_path / "cache.json"), stale_minutes=120)


@pytest.fixture
def switch_store():
    return {}


@pytest.fixture
def reevaluate():
    return asyncio.Event()


@pytest.fixture
def webhook_client(sensor_cache, switch_store, reevaluate, aiohttp_client):
    app = create_webhook_app(
        sensor_cache, switch_store, reevaluate, switch_hosts={LOCAL}, humidity_hosts={LOCAL}
    )
    return aiohttp_client(app)


@pytest.fixture
def stranger_client(sensor_cache, switch_store, reevaluate, aiohttp_client):
    """The test client is not a configured device."""
    app = create_webhook_app(
        sensor_cache,
        switch_store,
        reevaluate,
        switch_hosts={"10.0.0.53"},
        humidity_hosts={"10.0.0.52"},
    )
    return aiohttp_client(app)


# --- Humidity webhook tests ---


async def test_valid_humidity_param(webhook_client, sensor_cache, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"hum": "65.2"})
    assert resp.status == 200

    result = sensor_cache.get_humidity("127.0.0.1", datetime.now(UTC))
    assert result == 65.2
    assert reevaluate.is_set()


async def test_no_recognized_param(webhook_client, sensor_cache, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly")
    assert resp.status == 200

    result = sensor_cache.get_humidity("127.0.0.1", datetime.now(UTC))
    assert result is None
    assert not reevaluate.is_set()


# --- Switch input webhook tests ---


async def test_valid_input_params(webhook_client, switch_store, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"input_id": "0", "state": "on"})
    assert resp.status == 200
    assert switch_store["127.0.0.1"] == {0: True}
    assert reevaluate.is_set()


async def test_input_state_off(webhook_client, switch_store, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"input_id": "1", "state": "off"})
    assert resp.status == 200
    assert switch_store["127.0.0.1"] == {1: False}
    assert reevaluate.is_set()


async def test_input_missing_state(webhook_client, switch_store, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"input_id": "0"})
    assert resp.status == 400
    assert "127.0.0.1" not in switch_store
    assert not reevaluate.is_set()


async def test_input_invalid_input_id(webhook_client, switch_store, reevaluate):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"input_id": "abc", "state": "on"})
    assert resp.status == 400
    assert "127.0.0.1" not in switch_store
    assert not reevaluate.is_set()


async def test_multiple_inputs_same_host(webhook_client, switch_store):
    client = await webhook_client
    await client.get("/webhook/shelly", params={"input_id": "0", "state": "on"})
    await client.get("/webhook/shelly", params={"input_id": "1", "state": "off"})
    assert switch_store["127.0.0.1"] == {0: True, 1: False}


# --- Source allowlist ---


async def test_switch_from_unknown_host_rejected(stranger_client, switch_store, reevaluate):
    client = await stranger_client
    resp = await client.get("/webhook/shelly", params={"input_id": "0", "state": "on"})
    assert resp.status == 403
    assert switch_store == {}
    assert not reevaluate.is_set()


async def test_humidity_from_unknown_host_rejected(stranger_client, sensor_cache, reevaluate):
    client = await stranger_client
    resp = await client.get("/webhook/shelly", params={"hum": "95"})
    assert resp.status == 403
    assert sensor_cache.get_humidity(LOCAL, datetime.now(UTC)) is None
    assert not reevaluate.is_set()


async def test_humidity_sensor_cannot_press_switch(
    sensor_cache, switch_store, reevaluate, aiohttp_client
):
    """Each kind of event has its own allowlist."""
    app = create_webhook_app(
        sensor_cache, switch_store, reevaluate, switch_hosts=set(), humidity_hosts={LOCAL}
    )
    client = await aiohttp_client(app)
    resp = await client.get("/webhook/shelly", params={"input_id": "0", "state": "on"})
    assert resp.status == 403
    assert switch_store == {}


async def test_fan_shelly_cannot_report_humidity(
    sensor_cache, switch_store, reevaluate, aiohttp_client
):
    app = create_webhook_app(
        sensor_cache, switch_store, reevaluate, switch_hosts={LOCAL}, humidity_hosts=set()
    )
    client = await aiohttp_client(app)
    resp = await client.get("/webhook/shelly", params={"hum": "95"})
    assert resp.status == 403
    assert sensor_cache.get_humidity(LOCAL, datetime.now(UTC)) is None


# --- Humidity validation ---


@pytest.mark.parametrize("hum", ["abc", "", "nan", "inf", "-1", "100.1", "${ev.rh}"])
async def test_invalid_humidity_rejected(webhook_client, sensor_cache, reevaluate, hum):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"hum": hum})
    assert resp.status == 400
    assert sensor_cache.get_humidity(LOCAL, datetime.now(UTC)) is None
    assert not reevaluate.is_set()


@pytest.mark.parametrize("hum", ["0", "100"])
async def test_humidity_bounds_accepted(webhook_client, sensor_cache, hum):
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params={"hum": hum})
    assert resp.status == 200
    assert sensor_cache.get_humidity(LOCAL, datetime.now(UTC)) == float(hum)


# --- Server start ---


async def test_busy_port_returns_none(sensor_cache, switch_store, reevaluate):
    """A taken port must not stop the daemon: CO2 control goes on without webhooks."""
    app = create_webhook_app(
        sensor_cache, switch_store, reevaluate, switch_hosts=set(), humidity_hosts=set()
    )
    with socket.socket() as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert await start_webhook_server(app, port) is None


@pytest.mark.parametrize(
    "params",
    [
        {"input_id": "0", "state": "maybe"},
        {"input_id": "2", "state": "on"},
        {"input_id": "-1", "state": "off"},
    ],
)
async def test_malformed_switch_event_rejected(webhook_client, switch_store, reevaluate, params):
    """Anything but on/off used to read as OFF, which could start a bogus cooldown."""
    client = await webhook_client
    resp = await client.get("/webhook/shelly", params=params)
    assert resp.status == 400
    assert switch_store == {}
    assert not reevaluate.is_set()


async def test_release_is_recorded(sensor_cache, switch_store, reevaluate, aiohttp_client):
    """ON and OFF can both land between two decisions; the release must not vanish."""
    releases: dict[str, set[int]] = {}
    app = create_webhook_app(
        sensor_cache,
        switch_store,
        reevaluate,
        switch_hosts={LOCAL},
        humidity_hosts=set(),
        switch_releases=releases,
    )
    client = await aiohttp_client(app)
    await client.get("/webhook/shelly", params={"input_id": "0", "state": "on"})
    await client.get("/webhook/shelly", params={"input_id": "0", "state": "off"})

    assert releases == {LOCAL: {0}}


async def test_off_without_on_is_no_release(
    sensor_cache, switch_store, reevaluate, aiohttp_client
):
    releases: dict[str, set[int]] = {}
    app = create_webhook_app(
        sensor_cache,
        switch_store,
        reevaluate,
        switch_hosts={LOCAL},
        humidity_hosts=set(),
        switch_releases=releases,
    )
    client = await aiohttp_client(app)
    await client.get("/webhook/shelly", params={"input_id": "0", "state": "off"})

    assert releases == {}
