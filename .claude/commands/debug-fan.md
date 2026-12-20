Diagnose fan control issues. Walk through the decision logic for a specific fan.

1. Read the current `config.example.toml` (or `config.toml` if it exists) to understand the fan configuration
2. Trace through `home_ventilation/fan.py:decide_speed()` with the user's reported sensor values
3. Explain what speed the fan should be at and why, based on the priority rules:
   - Priority 1: Wall switch held → HIGH; on release HIGH for `manual_override_minutes`
   - Priority 2: Sensors — the stronger of humidity (>70% → HIGH, 60-70% → LOW) and
     CO2 (>1200 ppm → HIGH, 800-1200 ppm → LOW, <800 → OFF), capped by the schedule's `max_speed`
   - Priority 3: Schedule run (floor), then `min_run_minutes` (holds LOW after an automatic start)
4. Check the fan's `reason` in `/dev/shm/home-ventilation-status.json` on goldfinger and the
   `Speed change` lines in `just logs`; for device issues see `shelly.py` / `tuya.py`

Ask the user: Which fan is misbehaving, and what sensor values are you seeing?
