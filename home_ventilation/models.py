from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class FanSpeed(Enum):
    OFF = "off"
    LOW = "low"
    HIGH = "high"


@dataclass(frozen=True)
class TuyaSensorReading:
    co2: int | None = None
    temperature: float | None = None
    humidity: float | None = None
    pm25: float | None = None


@dataclass
class FanState:
    current_speed: FanSpeed = FanSpeed.OFF
    override_until: datetime | None = None
    previous_switch_states: dict[int, bool] | None = None
    # When automatic demand (sensors or schedule) last started the fan from OFF
    auto_run_since: datetime | None = None
    # Why the fan runs at current_speed: switch, override, humidity, co2, schedule,
    # min_run or idle
    reason: str = ""
    # Run counters, kept by the daemon (not decide_speed): when current_speed began,
    # and the OFF -> running starts of the last 24 h (short-cycling shows up here)
    speed_since: datetime | None = None
    starts: list[datetime] = field(default_factory=list)
