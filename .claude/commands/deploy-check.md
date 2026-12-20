Verify deployment readiness:

1. Run `just lint && just test` to ensure code quality
2. Check that `config.toml` exists (not just `config.example.toml`)
3. Check that `config.toml` loads: `uv run python -c "from pathlib import Path; from home_ventilation.config import load_config; load_config(Path('config.toml'))"`
4. Verify the systemd service file is correct
5. Show the user what `just deploy` will do before they run it

Report status of each check.
