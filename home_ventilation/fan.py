from datetime import datetime, timedelta

from home_ventilation.config import ScheduleConfig, ThresholdsConfig
from home_ventilation.models import FanSpeed, FanState


def _in_schedule_window(schedule: ScheduleConfig, now: datetime) -> bool:
    """Check if the current time falls within the schedule's time window."""
    hour = now.hour
    if schedule.start_hour > schedule.end_hour:
        return hour >= schedule.start_hour or hour < schedule.end_hour
    return schedule.start_hour <= hour < schedule.end_hour


def _is_schedule_active(schedule: ScheduleConfig, now: datetime) -> bool:
    """Check if the periodic run is active (inside window AND within run_minutes)."""
    return (
        schedule.run_minutes > 0
        and _in_schedule_window(schedule, now)
        and now.minute < schedule.run_minutes
    )


def _apply_max_speed(speed: FanSpeed, schedule: ScheduleConfig | None, now: datetime) -> FanSpeed:
    """Cap speed to schedule.max_speed when inside the schedule window."""
    if schedule and schedule.max_speed and _in_schedule_window(schedule, now):
        cap = FanSpeed(schedule.max_speed)
        if speed.value == "high" and cap.value == "low":
            return cap
    return speed


_RANK = {FanSpeed.OFF: 0, FanSpeed.LOW: 1, FanSpeed.HIGH: 2}


def _threshold_demand(
    value: float, low: float, high: float, hysteresis: float, current_speed: FanSpeed
) -> FanSpeed:
    """Map a reading to a speed. The turn-off side of each threshold drops by the
    hysteresis while the fan is already at/above that speed, so a reading hovering
    at a boundary does not toggle the fan."""
    eff_high = high - hysteresis if current_speed == FanSpeed.HIGH else high
    eff_low = low - hysteresis if current_speed in (FanSpeed.LOW, FanSpeed.HIGH) else low
    if value > eff_high:
        return FanSpeed.HIGH
    if value >= eff_low:
        return FanSpeed.LOW
    return FanSpeed.OFF


def decide_speed(
    co2_values: list[int | None],
    humidity_values: list[float | None],
    switch_states: dict[int, bool],
    current_state: FanState,
    thresholds: ThresholdsConfig,
    override_minutes: int,
    now: datetime,
    schedule: ScheduleConfig | None = None,
    min_run_minutes: int = 0,
) -> tuple[FanSpeed, FanState]:
    """Decide fan speed based on sensor readings and switch state.

    Priority (highest to lowest):
    1a. Any switch currently ON -> HIGH
    1b. Switch released -> HIGH for override_minutes cooldown
    2.  Sensors: the stronger of the humidity and CO2 demands (capped by the
        schedule's max_speed inside its window)
    3.  Time-based schedule run (a floor under the sensor demand)
    4.  Minimum run: an automatic start keeps at least LOW for min_run_minutes
    """
    override_until = current_state.override_until
    new_switch_states = dict(switch_states)
    auto_run_since = current_state.auto_run_since

    def _result(speed: FanSpeed, reason: str, since: datetime | None) -> tuple[FanSpeed, FanState]:
        return speed, FanState(
            current_speed=speed,
            override_until=override_until,
            previous_switch_states=new_switch_states,
            auto_run_since=since,
            reason=reason,
        )

    # 1a. Any switch currently ON → HIGH (no timer needed)
    if switch_states and any(switch_states.values()):
        override_until = None
        return _result(FanSpeed.HIGH, "switch", auto_run_since)

    # 1b. Detect switch release (falling edge) → start cooldown timer
    prev = current_state.previous_switch_states
    if prev is not None:
        for input_id, was_on in prev.items():
            if was_on and not switch_states.get(input_id, False):
                override_until = now + timedelta(minutes=override_minutes)
                break

    if override_until and now < override_until:
        return _result(FanSpeed.HIGH, "override", auto_run_since)

    # Clear expired override
    override_until = None
    current_speed = current_state.current_speed

    # 2. Sensors (max of each kind); the stronger demand wins, humidity on a tie
    valid_humidity = [h for h in humidity_values if h is not None]
    valid_co2 = [c for c in co2_values if c is not None]
    humidity_demand = FanSpeed.OFF
    if valid_humidity:
        humidity_demand = _threshold_demand(
            max(valid_humidity),
            thresholds.humidity_low,
            thresholds.humidity_high,
            thresholds.humidity_hysteresis,
            current_speed,
        )
    co2_demand = FanSpeed.OFF
    if valid_co2:
        co2_demand = _threshold_demand(
            max(valid_co2),
            thresholds.co2_low,
            thresholds.co2_high,
            thresholds.co2_hysteresis,
            current_speed,
        )
    if _RANK[co2_demand] > _RANK[humidity_demand]:
        speed, reason = co2_demand, "co2"
    else:
        speed, reason = humidity_demand, "humidity"
    speed = _apply_max_speed(speed, schedule, now)

    # 3. Time-based schedule run: a floor, never lowers the sensor demand
    if schedule and _is_schedule_active(schedule, now):
        scheduled = FanSpeed(schedule.speed)
        if _RANK[scheduled] > _RANK[speed]:
            speed, reason = scheduled, "schedule"

    # 4. Minimum run: hold LOW until an automatic start has run min_run_minutes
    if (
        speed == FanSpeed.OFF
        and current_speed != FanSpeed.OFF
        and auto_run_since is not None
        and now < auto_run_since + timedelta(minutes=min_run_minutes)
    ):
        return _result(FanSpeed.LOW, "min_run", auto_run_since)

    if speed == FanSpeed.OFF:
        return _result(FanSpeed.OFF, "idle", None)
    if current_speed == FanSpeed.OFF:
        auto_run_since = now  # an automatic start
    return _result(speed, reason, auto_run_since)
