from home_ventilation.models import TuyaSensorReading
from home_ventilation.tuya import _has_zero_sentinel, _parse_dps


def test_all_dps_present():
    dps = {"2": 850, "18": 22, "19": 48, "101": 12}
    assert _parse_dps(dps) == TuyaSensorReading(
        co2=850, temperature=22.0, humidity=48.0, pm25=12.0
    )


def test_co2_only():
    dps = {"2": 750, "13": False, "17": 0}
    assert _parse_dps(dps) == TuyaSensorReading(co2=750)


def test_no_sensor_dps():
    dps = {"13": False, "17": 0, "108": False}
    assert _parse_dps(dps) is None


def test_empty_dps():
    assert _parse_dps({}) is None


def test_partial_dps():
    dps = {"18": 20, "101": 30}
    assert _parse_dps(dps) == TuyaSensorReading(temperature=20.0, pm25=30.0)


def test_zero_temperature_and_humidity_dropped():
    """Observed sentinel: the sensing element is dead but the device answers.

    Zeros previously reached the dashboard, rendering PM2.5 0.0 as a healthy
    reading. CO2 is kept — the reading cache catches it being frozen.
    """
    dps = {"2": 511, "18": 0, "19": 0, "101": 0}
    assert _parse_dps(dps) == TuyaSensorReading(co2=511)


def test_zero_temperature_with_plausible_humidity_is_kept():
    dps = {"2": 800, "18": 0, "19": 45}
    assert _parse_dps(dps) == TuyaSensorReading(co2=800, temperature=0.0, humidity=45.0)


def test_zero_humidity_with_plausible_temperature_is_kept():
    dps = {"2": 800, "18": 21, "19": 0}
    assert _parse_dps(dps) == TuyaSensorReading(co2=800, temperature=21.0, humidity=0.0)


def test_zero_sentinel_with_no_co2_yields_no_reading():
    dps = {"18": 0, "19": 0, "101": 0}
    assert _parse_dps(dps) is None


def test_zero_sentinel_detection():
    assert _has_zero_sentinel({"18": 0, "19": 0}) is True
    assert _has_zero_sentinel({"18": 0, "19": 45}) is False
    assert _has_zero_sentinel({"2": 800}) is False


def test_unreachable_sensor_fails_fast():
    """tinytuya's default 5 attempts x 5 s delay held every control cycle ~35 s per dead sensor
    (wall switches included). The reading cache bridges a missed poll, so one try is enough."""
    import time

    from home_ventilation.tuya import _poll_sensor_sync

    start = time.monotonic()
    reading = _poll_sensor_sync("dev1", "127.0.0.1", "0123456789abcdef")  # nothing on 6668

    assert reading is None
    assert time.monotonic() - start < 3


class _FakeDevice:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def set_value(self, dp, value):
        self.calls.append((dp, value))
        return self.result


def test_unreachable_sensor_is_not_reported_as_configured(monkeypatch, caplog):
    """tinytuya returns {"Error": ...} rather than raising; "Configured" was logged anyway."""
    import logging

    from home_ventilation import tuya

    device = _FakeDevice({"Error": "Network Error: Unable to Connect", "Err": "901"})
    monkeypatch.setattr(tuya, "_connect", lambda *a: device)

    with caplog.at_level(logging.INFO, logger="home_ventilation.tuya"):
        tuya._configure_sync("dev1", "10.0.0.81", "k")

    messages = [r.getMessage() for r in caplog.records]
    assert not any("Configured Tuya sensor" in m for m in messages)
    assert any("Unable to Connect" in m for m in messages)
    assert len(device.calls) == 1  # no point sending the rest to a dead device


def test_reachable_sensor_is_configured(monkeypatch, caplog):
    import logging

    from home_ventilation import tuya

    device = _FakeDevice({"dps": {}})
    monkeypatch.setattr(tuya, "_connect", lambda *a: device)

    with caplog.at_level(logging.INFO, logger="home_ventilation.tuya"):
        tuya._configure_sync("dev1", "10.0.0.61", "k")

    assert len(device.calls) == 3
    assert any("Configured Tuya sensor" in r.getMessage() for r in caplog.records)
