// Shelly 2PM Fan Controller (cover mode)
// home-ventilation-automation: cover-switch-override
//
// Standalone script running on the Shelly - no external server required.
// It controls the fan from the wall switch and a time schedule only; it has
// no CO2 or humidity input. (The ESP32 controller finds this script by the
// header above and removes it, so two controllers never drive one fan.)
//
// Fan speed via cover mode:
//   OFF  -> Cover.Stop  (both relays off)
//   LOW  -> Cover.Open  (relay 0)
//   HIGH -> Cover.Close (relay 1)
//
// Decision priority (highest -> lowest):
//   1. Wall switch toggle -> HIGH for OVERRIDE_MINUTES
//   2. Time-based schedule -> LOW for the first SCHEDULE_RUN_MINUTES of each hour
//   3. Off
//
// Setup: Shelly web UI -> Scripts -> add this script, enable "Run on startup".
//        Set both inputs to type "switch" if using wall toggle switches.

// --- Configuration ---
let OVERRIDE_MINUTES = 10;
let REFRESH_SECONDS = 60;   // re-issue cover command to prevent 300s auto-stop
let INPUT_ID = 0;           // which input triggers the override (0 or 1)
let SETTLE_MS = 500;        // pause after Cover.Stop before the next command

// Schedule: run LOW for first RUN_MINUTES of each hour within the time window.
// A window may wrap past midnight (e.g. START 22, END 7). With weekday filters
// the after-midnight part belongs to the day the window started: a Friday
// 22:00-07:00 window continues into Saturday morning.
let SCHEDULE_START_HOUR = 8;
let SCHEDULE_END_HOUR = 18;
let SCHEDULE_RUN_MINUTES = 10;
let SCHEDULE_DAYS = [1, 2, 3, 4, 5]; // 0=Sun .. 6=Sat

// --- Cached state (updated by events and the schedule poller) ---
let overrideActive = false;
let scheduleActive = false;

// --- Actuation state ---
let currentSpeed = null; // confirmed by the device: "off", "low", "high", null = unknown
let targetSpeed = null;  // newest desired speed, applied once the device is free
let busy = false;        // a command sequence is in flight
let failing = false;     // for once-per-outage logging
let overrideTimer = null;

// ---------------------------------------------------------------------------
// Decision logic (pure - no I/O, no side effects)
// ---------------------------------------------------------------------------

function desiredSpeed() {
  if (overrideActive) return "high";
  if (scheduleActive) return "low";
  return "off";
}

// ---------------------------------------------------------------------------
// Actuation - serialized; currentSpeed changes only when the device confirms
// ---------------------------------------------------------------------------

let SPEED_CMD = { off: "Cover.Stop", low: "Cover.Open", high: "Cover.Close" };

function reportResult(cmd, err, msg) {
  if (err !== 0 && !failing) {
    failing = true;
    print("Fan: " + cmd + " failed (" + JSON.stringify(err) + " " + msg + "), will retry");
  } else if (err === 0 && failing) {
    failing = false;
    print("Fan: device accepting commands again");
  }
}

function actuate() {
  if (busy) return;
  let speed = targetSpeed;
  if (speed === null || speed === currentSpeed) return;
  busy = true;

  if (currentSpeed !== "off") {
    // Leaving a direction (or unknown state): stop first and let it settle.
    // The newest target is picked up after the pause.
    Shelly.call("Cover.Stop", { id: 0 }, function (res, err, msg) {
      reportResult("Cover.Stop", err, msg);
      if (err !== 0) {
        busy = false; // retried on the next evaluate()
        return;
      }
      currentSpeed = "off";
      Timer.set(SETTLE_MS, false, function () {
        busy = false;
        actuate();
      });
    });
    return;
  }

  let cmd = SPEED_CMD[speed];
  Shelly.call(cmd, { id: 0 }, function (res, err, msg) {
    reportResult(cmd, err, msg);
    busy = false;
    if (err !== 0) return; // retried on the next evaluate()
    currentSpeed = speed;
    actuate(); // demand may have changed while the command was in flight
  });
}

function applySpeed(speed) {
  targetSpeed = speed;
  actuate();
}

// Central evaluation - call after any state change
function evaluate() {
  applySpeed(desiredSpeed());
}

// Keep the cover moving (it auto-stops after 300s): re-issue the current command.
function refresh() {
  if (busy || currentSpeed === null || currentSpeed === "off") return;
  if (currentSpeed !== targetSpeed) return;
  let cmd = SPEED_CMD[currentSpeed];
  Shelly.call(cmd, { id: 0 }, function (res, err, msg) {
    reportResult(cmd, err, msg);
  });
}

// ---------------------------------------------------------------------------
// Switch override
// ---------------------------------------------------------------------------

function startOverride() {
  overrideActive = true;
  if (overrideTimer) Timer.clear(overrideTimer);
  overrideTimer = Timer.set(OVERRIDE_MINUTES * 60 * 1000, false, function () {
    overrideTimer = null;
    overrideActive = false;
    evaluate(); // seamlessly transitions to schedule/off
  });
  evaluate();
}

// ---------------------------------------------------------------------------
// Schedule poller - updates scheduleActive, then re-evaluates
// ---------------------------------------------------------------------------

function dayMatches(day) {
  for (let i = 0; i < SCHEDULE_DAYS.length; i++) {
    if (SCHEDULE_DAYS[i] === day) return true;
  }
  return false;
}

function inScheduleWindow(day, hour) {
  if (SCHEDULE_START_HOUR < SCHEDULE_END_HOUR) {
    return dayMatches(day) && hour >= SCHEDULE_START_HOUR && hour < SCHEDULE_END_HOUR;
  }
  if (SCHEDULE_START_HOUR > SCHEDULE_END_HOUR) {
    if (hour >= SCHEDULE_START_HOUR) return dayMatches(day);
    if (hour < SCHEDULE_END_HOUR) return dayMatches((day + 6) % 7); // previous day's window
  }
  return false; // outside the window, or START == END (empty window)
}

function updateSchedule() {
  Shelly.call("Sys.GetStatus", {}, function (res) {
    if (!res || !res.unixtime || !res.time) return;

    let hour = parseInt(res.time.slice(0, 2), 10);
    let minute = parseInt(res.time.slice(3, 5), 10);

    // Derive local weekday from UTC offset
    let utcHour = Math.floor((res.unixtime % 86400) / 3600);
    let offsetHours = hour - utcHour;
    if (offsetHours > 12) offsetHours -= 24;
    if (offsetHours < -12) offsetHours += 24;
    let localUnix = res.unixtime + offsetHours * 3600;
    let day = (Math.floor(localUnix / 86400) + 4) % 7;

    scheduleActive = inScheduleWindow(day, hour) && minute < SCHEDULE_RUN_MINUTES;
    evaluate(); // override still wins in desiredSpeed()
  });
}

// ---------------------------------------------------------------------------
// Startup: stop, detach inputs, then start control
// ---------------------------------------------------------------------------

// An event without info would throw here, and an uncaught throw stops the script.
Shelly.addEventHandler(function (ev) {
  if (!ev || !ev.info) return;
  if (
    ev.component === "input:" + JSON.stringify(INPUT_ID) &&
    ev.info.event === "toggle"
  ) {
    startOverride();
  }
});

function start() {
  Timer.set(REFRESH_SECONDS * 1000, true, refresh);
  Timer.set(30 * 1000, true, updateSchedule);
  updateSchedule(); // check on startup
}

// Cover.SetConfig is rejected while the cover runs, so stop first. Detach the
// inputs so only this script controls the cover; in_locked is set in a separate
// call because the firmware ignores it when sent together with in_mode.
Shelly.call("Cover.Stop", { id: 0 }, function (res, err, msg) {
  if (err === 0) currentSpeed = "off";
  else print("Fan: initial Cover.Stop failed: " + msg);
  Shelly.call(
    "Cover.SetConfig",
    { id: 0, config: { maxtime_open: 300, maxtime_close: 300, in_mode: "detached" } },
    function (res2, err2, msg2) {
      if (err2 !== 0) print("Fan: setting in_mode failed: " + msg2);
      Shelly.call("Cover.SetConfig", { id: 0, config: { in_locked: true } }, function (res3, err3, msg3) {
        if (err3 !== 0) print("Fan: setting in_locked failed: " + msg3);
        Timer.set(SETTLE_MS, false, start);
      });
    }
  );
});
