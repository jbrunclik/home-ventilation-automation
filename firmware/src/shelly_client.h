#pragma once

#include "config.h"
#include "fan_logic.h"

// Set fan speed via Shelly 2PM cover mode (Stop first, 500ms delay, then Open/Close).
// Does not log failures — the caller logs once per outage.
bool shellySetFanSpeed(const char* host, FanSpeed speed);

// Re-issue current cover command without Stop (reconciliation).
bool shellyRefreshFanSpeed(const char* host, FanSpeed speed);

// Read the states of the given physical input IDs into states[i] (same order).
// ok[i] is set to whether input_ids[i] was read. Returns count of states read.
int shellyGetSwitchInputs(const char* host, const int* input_ids, bool* states, bool* ok,
                          int count);

// Configure cover: detached + locked, maxtime 300s.
bool shellyConfigureCover(const char* host);

// Ensure both inputs are type "switch" for toggle events.
bool shellyConfigureInputs(const char* host);

// Reconcile webhooks: create missing, fix wrong URLs, delete stale.
bool shellyConfigureWebhooks(const char* host, const int* switch_inputs,
                             int input_count, const char* esp_ip, int port);

// Stop and delete this project's standalone script (shelly-scripts/cover-switch-override.js)
// so two controllers never drive one fan. Other scripts are left alone.
bool shellyRemoveProjectScript(const char* host);
