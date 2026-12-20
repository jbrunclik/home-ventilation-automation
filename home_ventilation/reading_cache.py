import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from home_ventilation.models import TuyaSensorReading

logger = logging.getLogger(__name__)

# A device not read in this many poll intervals is unreachable.
SENSOR_STALE_MULTIPLIER = 4


@dataclass
class ReadingEntry:
    reading: TuyaSensorReading
    read_at: datetime
    changed_at: datetime


@dataclass
class Co2Entry:
    """CO2 on its own clock: a response can carry other values but no CO2."""

    ppm: int
    read_at: datetime
    changed_at: datetime


class ReadingCache:
    """Track when each Tuya sensor was last read and last actually changed.

    Two timestamps, because they catch different failures. ``read_at`` catches a
    device that stopped answering. ``changed_at`` catches a device that still
    answers while its sensing element is dead — observed in the field as a
    sensor frozen at a fixed ppm while every other sensor moved.

    CO2 also gets its own pair, because it alone drives the fans: a response
    with temperature but no CO2 must neither blank it nor keep it fresh, and a
    frozen CO2 must not be masked by a temperature that still moves.
    """

    def __init__(self, cache_path: str, stale_after_seconds: int, frozen_after_seconds: int):
        self._path = Path(cache_path)
        self._stale_after_seconds = stale_after_seconds
        self._frozen_after_seconds = frozen_after_seconds
        self._entries: dict[str, ReadingEntry] = {}
        self._co2: dict[str, Co2Entry] = {}
        self._load()

    def observe(self, device_id: str, reading: TuyaSensorReading | None, now: datetime) -> None:
        """Record a poll result. A ``None`` reading advances neither timestamp."""
        if reading is None:
            return

        previous = self._entries.get(device_id)
        changed_at = now
        if previous is not None and previous.reading == reading:
            changed_at = previous.changed_at

        self._entries[device_id] = ReadingEntry(
            reading=reading,
            read_at=now,
            changed_at=changed_at,
        )
        if reading.co2 is not None:
            co2 = self._co2.get(device_id)
            co2_changed_at = co2.changed_at if co2 is not None and co2.ppm == reading.co2 else now
            self._co2[device_id] = Co2Entry(reading.co2, read_at=now, changed_at=co2_changed_at)
        self._save()

    def read_at(self, device_id: str) -> datetime | None:
        entry = self._entries.get(device_id)
        return entry.read_at if entry else None

    def changed_at(self, device_id: str) -> datetime | None:
        entry = self._entries.get(device_id)
        return entry.changed_at if entry else None

    def recent(self, device_id: str, now: datetime) -> TuyaSensorReading | None:
        """The last reading, while it is inside the unreachable window.

        Stands in for a poll that came back empty. A single failed poll is
        routine for these sensors; without this, it blanked the dashboard and
        dropped the sensor from fan control for a cycle. Past the window the
        device counts as unreachable and this returns None, as before.
        """
        entry = self._entries.get(device_id)
        if entry is None:
            return None
        if (now - entry.read_at).total_seconds() > self._stale_after_seconds:
            return None
        return entry.reading

    def co2_for_control(self, device_id: str, now: datetime) -> int | None:
        """The CO2 a fan may act on: the last one read, unless unreachable or frozen.

        A response without CO2 neither replaces nor refreshes it, so it bridges
        a partial poll the way ``recent`` bridges an empty one. A frozen value
        is dropped: a sensor stuck at 1500 ppm would otherwise hold a fan HIGH.
        """
        co2 = self._co2.get(device_id)
        if co2 is None:
            return None
        if (now - co2.read_at).total_seconds() > self._stale_after_seconds:
            return None
        if (now - co2.changed_at).total_seconds() > self._frozen_after_seconds:
            return None
        return co2.ppm

    def is_stale(self, device_id: str, now: datetime) -> bool:
        """True when the device is unreachable, frozen, or has never been read."""
        entry = self._entries.get(device_id)
        if entry is None:
            return True
        if (now - entry.read_at).total_seconds() > self._stale_after_seconds:
            return True
        if (now - entry.changed_at).total_seconds() > self._frozen_after_seconds:
            return True
        # CO2 frozen or no longer reported while other values still move: fan control
        # has dropped it, so the sensor is not healthy either.
        return device_id in self._co2 and self.co2_for_control(device_id, now) is None

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text())
            for device_id, entry in data.items():
                cached = ReadingEntry(
                    reading=TuyaSensorReading(**entry["reading"]),
                    read_at=datetime.fromisoformat(entry["read_at"]),
                    changed_at=datetime.fromisoformat(entry["changed_at"]),
                )
                self._entries[device_id] = cached
                if "co2" in entry:
                    self._co2[device_id] = Co2Entry(
                        ppm=int(entry["co2"]["ppm"]),
                        read_at=datetime.fromisoformat(entry["co2"]["read_at"]),
                        changed_at=datetime.fromisoformat(entry["co2"]["changed_at"]),
                    )
                elif cached.reading.co2 is not None:
                    # Written before CO2 had its own clock: the reading's is the best guess.
                    self._co2[device_id] = Co2Entry(
                        cached.reading.co2, cached.read_at, cached.changed_at
                    )
            logger.info("Loaded %d cached readings from %s", len(self._entries), self._path)
        # Unreadable, not JSON, wrong shape, or a bad timestamp: start fresh.
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._entries = {}
            self._co2 = {}
            logger.warning("Failed to load reading cache from %s, starting fresh", self._path)

    def _save(self) -> None:
        data = {}
        for device_id, entry in self._entries.items():
            data[device_id] = {
                "reading": {
                    "co2": entry.reading.co2,
                    "temperature": entry.reading.temperature,
                    "humidity": entry.reading.humidity,
                    "pm25": entry.reading.pm25,
                },
                "read_at": entry.read_at.isoformat(),
                "changed_at": entry.changed_at.isoformat(),
            }
            co2 = self._co2.get(device_id)
            if co2 is not None:
                data[device_id]["co2"] = {
                    "ppm": co2.ppm,
                    "read_at": co2.read_at.isoformat(),
                    "changed_at": co2.changed_at.isoformat(),
                }
        try:
            self._path.write_text(json.dumps(data, indent=2) + "\n")
        except OSError:
            logger.warning("Failed to save reading cache to %s", self._path)
