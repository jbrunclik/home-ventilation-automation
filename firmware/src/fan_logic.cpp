#include "fan_logic.h"

#include <cstring>

const char* fanSpeedStr(FanSpeed speed) {
    switch (speed) {
        case FanSpeed::SPEED_OFF: return "off";
        case FanSpeed::SPEED_LOW: return "low";
        case FanSpeed::SPEED_HIGH: return "high";
    }
    return "off";
}

static FanSpeed speedFromStr(const char* s) {
    if (strcmp(s, "high") == 0) return FanSpeed::SPEED_HIGH;
    if (strcmp(s, "low") == 0) return FanSpeed::SPEED_LOW;
    return FanSpeed::SPEED_OFF;
}

// Check if current hour falls within schedule window (handles midnight wrap).
static bool inScheduleWindow(const ScheduleConfig& sched, int hour) {
    if (sched.start_hour > sched.end_hour) {
        return hour >= sched.start_hour || hour < sched.end_hour;
    }
    return hour >= sched.start_hour && hour < sched.end_hour;
}

// Check if periodic run is active (inside window AND within run_minutes).
static bool isScheduleActive(const ScheduleConfig& sched, int hour, int minute) {
    return sched.run_minutes > 0 && inScheduleWindow(sched, hour) && minute < sched.run_minutes;
}

// Cap speed to schedule.max_speed when inside the schedule window.
static FanSpeed applyMaxSpeed(FanSpeed speed, const ScheduleConfig* sched, int hour) {
    if (!sched || sched->max_speed[0] == '\0') return speed;
    if (!inScheduleWindow(*sched, hour)) return speed;
    FanSpeed cap = speedFromStr(sched->max_speed);
    if (speed == FanSpeed::SPEED_HIGH && cap == FanSpeed::SPEED_LOW) return FanSpeed::SPEED_LOW;
    return speed;
}

// Unsigned millis() comparison that handles 49-day rollover.
static bool millisBefore(unsigned long a, unsigned long b) {
    return (long)(a - b) < 0;
}

// Automatic demand: CO2 thresholds (with hysteresis), then periodic schedule.
static FanSpeed automaticSpeed(int co2_value, FanSpeed current_speed,
                               const ThresholdsConfig& thresholds,
                               const struct tm& now_time, const ScheduleConfig* schedule) {
    // CO2 check with hysteresis
    if (co2_value >= 0) {
        int eff_co2_high = thresholds.co2_high;
        int eff_co2_low = thresholds.co2_low;
        if (current_speed == FanSpeed::SPEED_HIGH) {
            eff_co2_high -= thresholds.co2_hysteresis;
        }
        if (current_speed == FanSpeed::SPEED_LOW || current_speed == FanSpeed::SPEED_HIGH) {
            eff_co2_low -= thresholds.co2_hysteresis;
        }

        if (co2_value > eff_co2_high) {
            return applyMaxSpeed(FanSpeed::SPEED_HIGH, schedule, now_time.tm_hour);
        }
        if (co2_value >= eff_co2_low) {
            return applyMaxSpeed(FanSpeed::SPEED_LOW, schedule, now_time.tm_hour);
        }
    }

    // Time-based schedule
    if (schedule && isScheduleActive(*schedule, now_time.tm_hour, now_time.tm_min)) {
        return speedFromStr(schedule->speed);
    }

    return FanSpeed::SPEED_OFF;
}

DecisionResult decideSpeed(
    int co2_value,
    const bool* switch_states,
    int switch_count,
    const FanState& current_state,
    const ThresholdsConfig& thresholds,
    int override_minutes,
    unsigned long now_ms,
    const struct tm& now_time,
    const ScheduleConfig* schedule,
    int min_run_minutes
) {
    FanState ns;
    ns.has_previous = true;
    for (int i = 0; i < switch_count && i < MAX_SWITCHES; i++) {
        ns.previous_switch_states[i] = switch_states[i];
    }
    // Manual paths carry the automatic run start through unchanged.
    ns.auto_run_since_ms = current_state.auto_run_since_ms;
    ns.has_auto_run = current_state.has_auto_run;

    unsigned long override_until = current_state.override_until_ms;

    // 1a. Any switch currently ON → HIGH (no timer)
    bool any_on = false;
    for (int i = 0; i < switch_count; i++) {
        if (switch_states[i]) { any_on = true; break; }
    }
    if (any_on) {
        ns.current_speed = FanSpeed::SPEED_HIGH;
        ns.override_until_ms = 0;
        return {FanSpeed::SPEED_HIGH, ns};
    }

    // 1b. Detect switch release (falling edge) → start cooldown timer
    if (current_state.has_previous) {
        for (int i = 0; i < switch_count && i < MAX_SWITCHES; i++) {
            if (current_state.previous_switch_states[i] && !switch_states[i]) {
                override_until = now_ms + (unsigned long)override_minutes * 60UL * 1000UL;
                break;
            }
        }
    }

    // Override still active?
    if (override_until != 0 && millisBefore(now_ms, override_until)) {
        ns.current_speed = FanSpeed::SPEED_HIGH;
        ns.override_until_ms = override_until;
        return {FanSpeed::SPEED_HIGH, ns};
    }

    // Clear expired override
    ns.override_until_ms = 0;

    // 2–3. Automatic demand: CO2, then schedule
    FanSpeed current_speed = current_state.current_speed;
    FanSpeed speed = automaticSpeed(co2_value, current_speed, thresholds, now_time, schedule);

    if (speed != FanSpeed::SPEED_OFF) {
        if (current_speed == FanSpeed::SPEED_OFF) {
            ns.auto_run_since_ms = now_ms;
            ns.has_auto_run = true;
        }
    } else if (current_speed != FanSpeed::SPEED_OFF && current_state.has_auto_run &&
               millisBefore(now_ms, current_state.auto_run_since_ms +
                                        (unsigned long)min_run_minutes * 60UL * 1000UL)) {
        // 4. Minimum run time: hold LOW instead of stopping early
        speed = FanSpeed::SPEED_LOW;
    }

    if (speed == FanSpeed::SPEED_OFF) {
        ns.auto_run_since_ms = 0;
        ns.has_auto_run = false;
    }
    ns.current_speed = speed;
    return {speed, ns};
}
