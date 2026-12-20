#include <ArduinoOTA.h>
#include <M5Unified.h>
#include <WiFi.h>
#include <esp_task_wdt.h>
#include <time.h>

#include "config.h"
#include "display.h"
#include "fan_logic.h"
#include "history.h"
#include "shelly_client.h"
#include "tuya_client.h"
#include "webhook_server.h"

static Config config;
static FanState fan_state;
static TuyaReading last_reading;
static WebhookState webhook_state;
static History history;

static unsigned long last_sensor_poll = 0;
static unsigned long last_command_time = 0;
static unsigned long last_history_record = 0;
static unsigned long last_wifi_check = 0;
static bool first_loop = true;

// Shelly command state: a failed command is retried at the reconciliation
// interval or when the desired speed changes, never in a tight loop.
static int last_attempted_speed = -1;  // FanSpeed of the last attempt, -1 = none
static bool shelly_reachable = true;   // for once-per-outage logging

// CO2 freshness (port of reading_cache.py). millis() timestamps.
static bool co2_ever_read = false;
static unsigned long co2_read_at = 0;     // last poll that contained CO2
static unsigned long co2_changed_at = 0;  // last time the CO2 value moved
static bool any_ever_read = false;
static unsigned long reading_at = 0;      // last poll that answered at all
static bool co2_stale = true;             // unreachable, frozen, or never read

static constexpr unsigned long WIFI_CHECK_INTERVAL_MS = 30000;
// A device not read in this many poll intervals is unreachable.
static constexpr unsigned long SENSOR_STALE_MULTIPLIER = 4;
// A CO2 value that has not moved in this long is treated as frozen.
static constexpr unsigned long CO2_FROZEN_MS = 1800UL * 1000UL;
static constexpr uint32_t WDT_TIMEOUT_S = 30;

// Button state for M5Stack physical button
static unsigned long btn_press_start = 0;
static bool btn_was_pressed = false;
static bool btn_long_fired = false;

static void connectWiFi() {
    Serial.printf("Connecting to %s", config.wifi_ssid);
    M5.Display.fillScreen(TFT_BLACK);
    M5.Display.setTextDatum(MC_DATUM);
    M5.Display.setTextSize(1);
    M5.Display.setTextColor(TFT_WHITE);
    M5.Display.drawString("Connecting...", 64, 55);

    WiFi.mode(WIFI_STA);
    WiFi.begin(config.wifi_ssid, config.wifi_password);

    int attempts = 0;
    while (WiFi.status() != WL_CONNECTED && attempts < 60) {
        delay(500);
        Serial.print(".");
        attempts++;
    }

    if (WiFi.status() == WL_CONNECTED) {
        Serial.printf("\nConnected: %s\n", WiFi.localIP().toString().c_str());
        M5.Display.fillScreen(TFT_BLACK);
        M5.Display.drawString(WiFi.localIP().toString().c_str(), 64, 55);
        delay(1000);
    } else {
        Serial.println("\nWiFi connection failed!");
        M5.Display.fillScreen(TFT_BLACK);
        M5.Display.setTextColor(TFT_RED);
        M5.Display.drawString("WiFi FAILED", 64, 55);
        delay(3000);
        ESP.restart();
    }
}

static void syncNTP() {
    configTzTime(config.timezone, "pool.ntp.org", "time.nist.gov");
    Serial.print("Waiting for NTP sync");
    struct tm timeinfo;
    int attempts = 0;
    while (!getLocalTime(&timeinfo) && attempts < 20) {
        delay(500);
        Serial.print(".");
        attempts++;
    }
    if (getLocalTime(&timeinfo)) {
        Serial.printf("\nTime: %02d:%02d:%02d\n",
                      timeinfo.tm_hour, timeinfo.tm_min, timeinfo.tm_sec);
    } else {
        Serial.println("\nNTP sync failed (schedule will be disabled until synced)");
    }
}

static void setupOTA() {
    ArduinoOTA.setHostname("ventilation");
    ArduinoOTA.onStart([]() {
        Serial.println("OTA update starting...");
        M5.Display.fillScreen(TFT_BLACK);
        M5.Display.setTextDatum(MC_DATUM);
        M5.Display.setTextSize(1);
        M5.Display.setTextColor(TFT_YELLOW);
        M5.Display.drawString("OTA UPDATE", 64, 55);
    });
    ArduinoOTA.onEnd([]() { Serial.println("\nOTA done"); });
    ArduinoOTA.onProgress([](unsigned int progress, unsigned int total) {
        Serial.printf("OTA: %u%%\r", (progress / (total / 100)));
    });
    ArduinoOTA.onError([](ota_error_t error) {
        Serial.printf("OTA error[%u]\n", error);
    });
    ArduinoOTA.begin();
}

static void configureDevices() {
    M5.Display.fillScreen(TFT_BLACK);
    M5.Display.setTextDatum(MC_DATUM);
    M5.Display.setTextSize(1);
    M5.Display.setTextColor(TFT_WHITE);
    M5.Display.drawString("Configuring...", 64, 55);

    if (config.shelly_host[0]) {
        // Remove this project's standalone script — two controllers must not
        // drive one fan. Unrelated scripts are kept.
        shellyRemoveProjectScript(config.shelly_host);

        // Configure cover mode
        shellyConfigureCover(config.shelly_host);
        shellyConfigureInputs(config.shelly_host);

        // Configure webhooks pointing to this ESP32
        String my_ip = WiFi.localIP().toString();
        shellyConfigureWebhooks(config.shelly_host, config.switch_inputs,
                                config.switch_input_count,
                                my_ip.c_str(), config.webhook_port);

        // Seed initial switch states (indexed by physical input ID)
        bool states[MAX_SWITCH_INPUTS] = {};
        bool read_ok[MAX_SWITCH_INPUTS] = {};
        shellyGetSwitchInputs(config.shelly_host, config.switch_inputs, states, read_ok,
                              config.switch_input_count);
        for (int i = 0; i < config.switch_input_count; i++) {
            int id = config.switch_inputs[i];
            if (read_ok[i] && id >= 0 && id < MAX_SWITCH_INPUTS) {
                webhook_state.switch_states[id] = states[i];
            }
        }
    }

    if (config.has_co2_sensor) {
        tuyaConfigureSensor(config.co2_sensor);
    }
}

void setup() {
    auto cfg = M5.config();
    M5.begin(cfg);

    Serial.begin(115200);
    Serial.println("\n=== Ventilation Controller ===");

    // Load config
    if (!loadConfig(config)) {
        Serial.println("FATAL: failed to load config");
        M5.Display.fillScreen(TFT_BLACK);
        M5.Display.setTextDatum(MC_DATUM);
        M5.Display.setTextColor(TFT_RED);
        M5.Display.setTextSize(1);
        M5.Display.drawString("CONFIG ERROR", 64, 55);
        while (true) delay(1000);
    }
    Serial.println("Config loaded");

    displaySetup(config.display_rotation);

    connectWiFi();
    syncNTP();
    setupOTA();
    configureDevices();

    // Start webhook server
    webhookServerSetup(config.webhook_port, &webhook_state,
                       &fan_state, &last_reading, &co2_stale, &history, &config);

    // Hardware watchdog — reboots if loop() hangs for WDT_TIMEOUT_S
    esp_task_wdt_init(WDT_TIMEOUT_S, true);
    esp_task_wdt_add(NULL);

    Serial.println("Ready");
}

void loop() {
    esp_task_wdt_reset();

    M5.update();
    ArduinoOTA.handle();
    webhookServerLoop();

    unsigned long now = millis();

    // Periodic WiFi reconnect check
    if ((now - last_wifi_check) >= WIFI_CHECK_INTERVAL_MS) {
        last_wifi_check = now;
        if (WiFi.status() != WL_CONNECTED) {
            Serial.println("WiFi disconnected, reconnecting...");
            WiFi.reconnect();
        }
    }

    // Physical button handling
    // Short press: OFF→ON, ON→off with cooldown
    // Long press (3s): ON→off immediately
    bool btn_down = M5.BtnA.isPressed();
    if (btn_down && !btn_was_pressed) {
        btn_press_start = now;
        btn_long_fired = false;
    }
    if (btn_down && !btn_long_fired && (now - btn_press_start) >= 3000) {
        // Long press — ignored (no action)
        btn_long_fired = true;
    }
    if (!btn_down && btn_was_pressed && !btn_long_fired) {
        // Short press: toggle between cooldown and auto
        if (fan_state.override_until_ms != 0) {
            webhook_state.pending_action = PendingAction::OFF_IMMEDIATE;
            Serial.println("Button: short press → cancel cooldown");
        } else {
            webhook_state.pending_action = PendingAction::OFF_COOLDOWN;
            Serial.println("Button: short press → on with cooldown");
        }
        webhook_state.reevaluate = true;
    }
    btn_was_pressed = btn_down;

    // Sensor poll
    bool sensor_updated = false;
    unsigned long poll_interval_ms = (unsigned long)config.poll_interval_seconds * 1000UL;
    if (first_loop || (now - last_sensor_poll) >= poll_interval_ms) {
        if (config.has_co2_sensor) {
            TuyaReading reading;
            if (tuyaPollSensor(config.co2_sensor, reading)) {
                last_reading.temperature = reading.temperature;
                last_reading.humidity = reading.humidity;
                last_reading.pm25 = reading.pm25;
                any_ever_read = true;
                reading_at = now;
                // A response without CO2 must not refresh the CO2 timestamps.
                if (reading.valid) {
                    if (!co2_ever_read || reading.co2 != last_reading.co2) {
                        co2_changed_at = now;
                    }
                    last_reading.co2 = reading.co2;
                    last_reading.valid = true;
                    co2_ever_read = true;
                    co2_read_at = now;
                }
                sensor_updated = true;
            }
        }
        last_sensor_poll = now;
    }

    // CO2 freshness — re-evaluated every loop, so a sensor that goes silent or
    // freezes drops out of control without needing a successful poll.
    unsigned long stale_after_ms = SENSOR_STALE_MULTIPLIER * poll_interval_ms;
    bool sensor_reachable = any_ever_read && (now - reading_at) <= stale_after_ms;
    bool co2_now_stale = !co2_ever_read || (now - co2_read_at) > stale_after_ms ||
                         (now - co2_changed_at) > CO2_FROZEN_MS;
    if (co2_now_stale != co2_stale) {
        if (config.has_co2_sensor) {
            Serial.printf("CO2: %s\n", co2_now_stale ? "stale (unreachable, frozen or never read)"
                                                     : "fresh");
        }
        co2_stale = co2_now_stale;
        webhook_state.reevaluate = true;
    }

    // What is shown and recorded: values from an unreachable sensor are blanked,
    // and stale CO2 is never presented as a current measurement.
    TuyaReading shown = last_reading;
    if (!sensor_reachable) {
        shown.temperature = -1;
        shown.humidity = -1;
        shown.pm25 = -1;
    }
    if (co2_stale) {
        shown.co2 = -1;
        shown.valid = false;
    }

    // Reconciliation check
    unsigned long reconciliation_ms = (unsigned long)config.reconciliation_interval_seconds * 1000UL;
    bool reconciliation_due = (now - last_command_time) >= reconciliation_ms;

    // Apply pending action from button or web control
    if (webhook_state.pending_action != PendingAction::NONE) {
        switch (webhook_state.pending_action) {
            case PendingAction::OFF_COOLDOWN:
                fan_state.override_until_ms =
                    now + (unsigned long)config.manual_override_minutes * 60UL * 1000UL;
                break;
            case PendingAction::OFF_IMMEDIATE:
                fan_state.override_until_ms = 0;
                break;
            default: break;
        }
        webhook_state.pending_action = PendingAction::NONE;
    }

    // Evaluate decision logic
    if (first_loop || sensor_updated || webhook_state.reevaluate || reconciliation_due) {
        // Non-blocking: without NTP sync there is no wall clock, and the
        // schedule (night cap + periodic run) is skipped rather than run as midnight.
        struct tm timeinfo;
        bool has_time = getLocalTime(&timeinfo, 0);

        // Build switch states array for the configured inputs
        bool switches[MAX_SWITCH_INPUTS] = {};
        for (int i = 0; i < config.switch_input_count; i++) {
            int id = config.switch_inputs[i];
            if (id >= 0 && id < MAX_SWITCH_INPUTS) {
                switches[i] = webhook_state.switch_states[id];
            }
        }

        if (!has_time) timeinfo = {};
        DecisionResult result = decideSpeed(
            co2_stale ? -1 : last_reading.co2,
            switches,
            config.switch_input_count,
            fan_state,
            config.thresholds,
            config.manual_override_minutes,
            now,
            timeinfo,
            (config.has_schedule && has_time) ? &config.schedule : nullptr,
            config.min_run_minutes
        );

        bool speed_changed = (result.speed != fan_state.current_speed);
        bool command_ok = true;

        // Retry a failed change only on the next reconciliation or a new target.
        bool new_target = speed_changed && (int)result.speed != last_attempted_speed;
        if (config.shelly_host[0] && (new_target || reconciliation_due)) {
            // Stamp the attempt before trying: a dead Shelly is retried per
            // reconciliation interval, not on every loop.
            last_command_time = now;
            last_attempted_speed = (int)result.speed;
            if (speed_changed) {
                if (new_target) {
                    Serial.printf("Speed: %s → %s\n",
                                  fanSpeedStr(fan_state.current_speed),
                                  fanSpeedStr(result.speed));
                }
                command_ok = shellySetFanSpeed(config.shelly_host, result.speed);
            } else {
                command_ok = shellyRefreshFanSpeed(config.shelly_host, result.speed);
            }
            if (!command_ok && shelly_reachable) {
                Serial.printf("Shelly: %s unreachable, retrying every %ds\n",
                              config.shelly_host, config.reconciliation_interval_seconds);
            } else if (command_ok && !shelly_reachable) {
                Serial.printf("Shelly: %s reachable again\n", config.shelly_host);
            }
            shelly_reachable = command_ok;
        } else if (config.shelly_host[0] && speed_changed) {
            command_ok = false;  // still waiting to retry the failed change
        }

        // Commit the new speed only once the Shelly has it; timers and switch
        // edges are committed regardless.
        FanSpeed committed_speed = fan_state.current_speed;
        fan_state = result.new_state;
        if (!command_ok) fan_state.current_speed = committed_speed;
        webhook_state.reevaluate = false;
        first_loop = false;
    }

    // Record history every HISTORY_INTERVAL_S seconds (fan speed always; sensor
    // values only while fresh)
    if (any_ever_read &&
        (last_history_record == 0 ||
         (now - last_history_record) >= (unsigned long)HISTORY_INTERVAL_S * 1000UL)) {
        history.record(shown, fan_state.current_speed, now / 1000UL);
        last_history_record = now;
    }

    // Update display
    int rssi = (WiFi.status() == WL_CONNECTED) ? WiFi.RSSI() : 0;
    displayUpdate(shown, fan_state, rssi, now, history);
}
