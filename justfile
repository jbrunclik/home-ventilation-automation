# List available recipes
default:
    @just --list --unsorted

# Install all deps (uv sync)
dev:
    uv sync

# Install production deps only
install:
    uv sync --no-dev

# Run ruff check + format check
lint:
    uv run ruff check .
    uv run ruff format --check .

# Auto-format and fix lint issues
format:
    uv run ruff format .
    uv run ruff check --fix .

# Run pytest
test:
    uv run pytest tests/ -v

# Deploy systemd unit (config stays in repo), enable service
deploy:
    mkdir -p ~/.config/systemd/user
    sed 's|@REPO_DIR@|{{ justfile_directory() }}|g' systemd/home-ventilation.service > ~/.config/systemd/user/home-ventilation.service
    systemctl --user daemon-reload
    systemctl --user enable home-ventilation
    systemctl --user restart home-ventilation  # `enable --now` would leave old code running

# Follow journald logs
logs:
    journalctl --user -u home-ventilation -f

# Show systemctl status
status:
    systemctl --user status home-ventilation

# Restart the service
restart:
    systemctl --user restart home-ventilation

# --- Firmware (M5Stack AtomS3R) ---

# Run web UI dev server with mock data
firmware-dev:
    uv run python firmware/web/dev_server.py

# Build ESP32 firmware
[working-directory: 'firmware']
firmware-build:
    pio run

# Build and flash firmware to M5Stack via USB
[working-directory: 'firmware']
firmware-upload:
    pio run --target upload

# Open serial monitor (115200 baud)
[working-directory: 'firmware']
firmware-monitor:
    pio device monitor

# Generate firmware config from config.toml (optionally for one fan)
firmware-config *fan:
    # Via a temp file: a failed run (e.g. a fan with several CO2 sensors) keeps the old config
    uv run python firmware/scripts/toml2json.py config.toml {{ fan }} > firmware/data/config.json.tmp || { rm -f firmware/data/config.json.tmp; exit 1; }
    mv firmware/data/config.json.tmp firmware/data/config.json
    @echo "Written firmware/data/config.json — edit wifi_ssid/wifi_password before uploading"

# Upload LittleFS filesystem (config) to M5Stack
[working-directory: 'firmware']
firmware-uploadfs:
    pio run --target uploadfs

# Clean PlatformIO build artifacts
[working-directory: 'firmware']
firmware-clean:
    pio run --target clean
