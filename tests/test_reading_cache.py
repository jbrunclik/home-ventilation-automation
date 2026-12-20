from datetime import UTC, datetime, timedelta

from home_ventilation.models import TuyaSensorReading
from home_ventilation.reading_cache import ReadingCache

NOW = datetime(2026, 9, 6, 10, 0, 0, tzinfo=UTC)

STALE_AFTER = 120
FROZEN_AFTER = 1800


def _cache(tmp_path, name="readings.json"):
    return ReadingCache(str(tmp_path / name), STALE_AFTER, FROZEN_AFTER)


def test_first_observation_sets_both_timestamps(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)

    assert cache.read_at("dev1") == NOW
    assert cache.changed_at("dev1") == NOW
    assert cache.is_stale("dev1", NOW) is False


def test_changed_value_advances_both(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)
    later = NOW + timedelta(seconds=30)
    cache.observe("dev1", TuyaSensorReading(co2=815), later)

    assert cache.read_at("dev1") == later
    assert cache.changed_at("dev1") == later


def test_unchanged_value_advances_read_only(tmp_path):
    """The Bibi case: the device answers, but the value never moves."""
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=511), NOW)
    later = NOW + timedelta(seconds=30)
    cache.observe("dev1", TuyaSensorReading(co2=511), later)

    assert cache.read_at("dev1") == later
    assert cache.changed_at("dev1") == NOW


def test_none_reading_advances_neither(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)
    cache.observe("dev1", None, NOW + timedelta(seconds=30))

    assert cache.read_at("dev1") == NOW
    assert cache.changed_at("dev1") == NOW


def test_never_read_is_stale(tmp_path):
    cache = _cache(tmp_path)
    assert cache.is_stale("unknown", NOW) is True
    assert cache.read_at("unknown") is None
    assert cache.changed_at("unknown") is None


def test_unreachable_device_is_stale(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)

    assert cache.is_stale("dev1", NOW + timedelta(seconds=STALE_AFTER - 1)) is False
    assert cache.is_stale("dev1", NOW + timedelta(seconds=STALE_AFTER + 1)) is True


def test_frozen_device_is_stale_while_still_answering(tmp_path):
    """Polled continuously, value never changes -> stale once past the frozen window."""
    cache = _cache(tmp_path)
    reading = TuyaSensorReading(co2=511)
    for offset in range(0, FROZEN_AFTER + 60, 30):
        cache.observe("dev1", reading, NOW + timedelta(seconds=offset))

    end = NOW + timedelta(seconds=FROZEN_AFTER + 60)
    # read_at is current — only changed_at reveals the failure
    assert (end - cache.read_at("dev1")).total_seconds() <= 30
    assert cache.is_stale("dev1", end) is True


def test_frozen_window_is_not_hit_by_normal_stability(tmp_path):
    cache = _cache(tmp_path)
    reading = TuyaSensorReading(co2=511)
    cache.observe("dev1", reading, NOW)
    cache.observe("dev1", reading, NOW + timedelta(seconds=300))

    assert cache.is_stale("dev1", NOW + timedelta(seconds=300)) is False


def test_survives_restart(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=511), NOW)
    cache.observe("dev1", TuyaSensorReading(co2=511), NOW + timedelta(seconds=30))

    reloaded = _cache(tmp_path)
    assert reloaded.read_at("dev1") == NOW + timedelta(seconds=30)
    assert reloaded.changed_at("dev1") == NOW


def test_restart_does_not_reset_a_frozen_sensor(tmp_path):
    """A sensor that died while the daemon was down must still read as stale."""
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=511), NOW)

    reloaded = _cache(tmp_path)
    assert reloaded.is_stale("dev1", NOW + timedelta(seconds=FROZEN_AFTER + 1)) is True


def test_corrupt_file_starts_fresh(tmp_path):
    path = tmp_path / "readings.json"
    path.write_text("{ this is not json")

    cache = ReadingCache(str(path), STALE_AFTER, FROZEN_AFTER)
    assert cache.read_at("dev1") is None

    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)
    assert cache.read_at("dev1") == NOW


def test_missing_file_starts_fresh(tmp_path):
    cache = ReadingCache(str(tmp_path / "nope.json"), STALE_AFTER, FROZEN_AFTER)
    assert cache.read_at("dev1") is None


def test_tracks_devices_independently(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)
    cache.observe("dev2", TuyaSensorReading(co2=511), NOW)

    later = NOW + timedelta(seconds=30)
    cache.observe("dev1", TuyaSensorReading(co2=830), later)
    cache.observe("dev2", TuyaSensorReading(co2=511), later)

    assert cache.changed_at("dev1") == later
    assert cache.changed_at("dev2") == NOW


def test_change_in_any_field_counts(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800, pm25=2.0), NOW)
    later = NOW + timedelta(seconds=30)
    cache.observe("dev1", TuyaSensorReading(co2=800, pm25=3.0), later)

    assert cache.changed_at("dev1") == later


def test_recent_bridges_a_failed_poll(tmp_path):
    """One empty poll used to blank the dashboard and drop the sensor from
    fan control for a cycle, although the last reading was seconds old."""
    cache = _cache(tmp_path)
    reading = TuyaSensorReading(co2=1329, pm25=7.0)
    cache.observe("dev1", reading, NOW)
    cache.observe("dev1", None, NOW + timedelta(seconds=30))

    assert cache.recent("dev1", NOW + timedelta(seconds=30)) == reading


def test_recent_expires_with_the_unreachable_window(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=800), NOW)

    assert cache.recent("dev1", NOW + timedelta(seconds=STALE_AFTER)) is not None
    assert cache.recent("dev1", NOW + timedelta(seconds=STALE_AFTER + 1)) is None


def test_recent_of_never_read_device_is_none(tmp_path):
    assert _cache(tmp_path).recent("unknown", NOW) is None


# --- CO2 for fan control: tracked on its own, so a partial response can't blank it ---


def test_co2_for_control_serves_a_fresh_value(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=937), NOW)

    assert cache.co2_for_control("dev1", NOW) == 937


def test_co2_for_control_of_never_read_device_is_none(tmp_path):
    assert _cache(tmp_path).co2_for_control("unknown", NOW) is None


def test_partial_response_keeps_the_last_co2(tmp_path):
    """The 00:08 incident: a response with temperature but no CO2 stopped the fan."""
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=937, temperature=21.0), NOW)
    later = NOW + timedelta(seconds=30)
    cache.observe("dev1", TuyaSensorReading(temperature=21.0), later)

    assert cache.co2_for_control("dev1", later) == 937


def test_partial_responses_do_not_keep_co2_fresh(tmp_path):
    """A CO2 channel that stopped reporting must expire, even though the device answers."""
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=937, temperature=21.0), NOW)
    for s in range(30, STALE_AFTER + 60, 30):
        cache.observe(
            "dev1", TuyaSensorReading(temperature=21.0 + s / 100), NOW + timedelta(seconds=s)
        )

    assert cache.co2_for_control("dev1", NOW + timedelta(seconds=STALE_AFTER + 1)) is None


def test_unreachable_co2_expires(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=937), NOW)

    assert cache.co2_for_control("dev1", NOW + timedelta(seconds=STALE_AFTER)) == 937
    assert cache.co2_for_control("dev1", NOW + timedelta(seconds=STALE_AFTER + 1)) is None


def test_frozen_co2_is_dropped_even_while_temperature_moves(tmp_path):
    """A sensor stuck at 1500 ppm would otherwise hold a fan HIGH for good."""
    cache = _cache(tmp_path)
    t = NOW
    while t <= NOW + timedelta(seconds=FROZEN_AFTER + 60):
        cache.observe("dev1", TuyaSensorReading(co2=1500, temperature=t.second / 10), t)
        t += timedelta(seconds=30)
    last = t - timedelta(seconds=30)

    assert cache.co2_for_control("dev1", last) is None


def test_co2_tracking_survives_restart(tmp_path):
    cache = _cache(tmp_path)
    cache.observe("dev1", TuyaSensorReading(co2=1500), NOW)
    cache.observe("dev1", TuyaSensorReading(temperature=20.0), NOW + timedelta(seconds=30))

    reloaded = _cache(tmp_path)
    assert reloaded.co2_for_control("dev1", NOW + timedelta(seconds=60)) == 1500
    assert reloaded.co2_for_control("dev1", NOW + timedelta(seconds=FROZEN_AFTER + 1)) is None


def test_cache_file_from_before_co2_tracking_still_loads(tmp_path):
    path = tmp_path / "readings.json"
    path.write_text(
        '{"dev1": {"reading": {"co2": 900, "temperature": null, "humidity": null, "pm25": null},'
        ' "read_at": "2026-09-06T10:00:00+00:00", "changed_at": "2026-09-06T10:00:00+00:00"}}'
    )
    cache = ReadingCache(str(path), STALE_AFTER, FROZEN_AFTER)

    assert cache.co2_for_control("dev1", NOW + timedelta(seconds=30)) == 900
