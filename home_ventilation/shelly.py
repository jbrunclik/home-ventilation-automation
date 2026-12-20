import asyncio
import logging

import httpx

from home_ventilation.models import FanSpeed

logger = logging.getLogger(__name__)


async def read_switch_inputs(
    client: httpx.AsyncClient, host: str, input_ids: list[int]
) -> dict[int, bool]:
    """Read the given switch inputs; raises on failure, because unknown is not OFF."""
    results = {}
    for input_id in input_ids:
        resp = await client.get(
            f"http://{host}/rpc/Input.GetStatus", params={"id": input_id}, timeout=5.0
        )
        resp.raise_for_status()
        results[input_id] = bool(resp.json().get("state", False))
    return results


async def get_cover_status(client: httpx.AsyncClient, host: str) -> FanSpeed:
    """Read cover state from Shelly 2PM and derive fan speed.

    Cover mode is used to prevent both relays from being on simultaneously.
    Open = relay 0 (LOW), Close = relay 1 (HIGH), Stopped = OFF.
    """
    try:
        resp = await client.get(
            f"http://{host}/rpc/Cover.GetStatus",
            params={"id": 0},
            timeout=5.0,
        )
        resp.raise_for_status()
        state = resp.json().get("state", "stopped")
    except Exception:
        logger.exception("Failed to read cover status from %s", host)
        return FanSpeed.OFF

    if state == "opening":
        return FanSpeed.LOW
    if state == "closing":
        return FanSpeed.HIGH
    return FanSpeed.OFF


async def set_fan_speed(client: httpx.AsyncClient, host: str, speed: FanSpeed) -> None:
    """Set fan speed via Shelly 2PM Gen4 cover mode.

    Cover mode prevents both relays from being on simultaneously.
    OFF:  Cover.Stop
    LOW:  Cover.Open  (relay 0)
    HIGH: Cover.Close (relay 1)
    """
    rpc_method = {
        FanSpeed.OFF: "Cover.Stop",
        FanSpeed.LOW: "Cover.Open",
        FanSpeed.HIGH: "Cover.Close",
    }

    method = rpc_method[speed]

    async def _rpc(m: str) -> None:
        resp = await client.get(f"http://{host}/rpc/{m}", params={"id": 0}, timeout=5.0)
        resp.raise_for_status()

    # Stop first — cover can't switch directly between Open and Close.
    # Brief delay needed for the device to complete the stop transition.
    # Failures propagate unlogged: the caller logs an outage once, not per retry.
    await _rpc("Cover.Stop")
    if speed != FanSpeed.OFF:
        await asyncio.sleep(0.5)
        await _rpc(method)

    logger.debug("Set fan speed to %s on %s", speed.value, host)


async def refresh_fan_speed(client: httpx.AsyncClient, host: str, speed: FanSpeed) -> None:
    """Re-issue the current cover command to reset the auto-stop timer.

    Unlike set_fan_speed, this skips the Stop+sleep sequence — just re-sends
    the current command (Open/Close) as a single HTTP request. For OFF, issues
    Cover.Stop directly.
    """
    rpc_method = {
        FanSpeed.OFF: "Cover.Stop",
        FanSpeed.LOW: "Cover.Open",
        FanSpeed.HIGH: "Cover.Close",
    }
    method = rpc_method[speed]
    resp = await client.get(f"http://{host}/rpc/{method}", params={"id": 0}, timeout=5.0)
    resp.raise_for_status()
    logger.debug("Refreshed fan speed %s on %s", speed.value, host)


async def configure_shelly_device(
    client: httpx.AsyncClient,
    host: str,
    switch_inputs: list[int],
    webhook_host: str,
    webhook_port: int,
) -> None:
    """Configure a Shelly 2PM on daemon start: cover, inputs, and webhooks.

    Best-effort — logs and continues on failure so one unreachable device
    doesn't block the rest.
    """
    try:
        await _harden(client, host)
    except Exception:
        # Optional side doors (AP, BLE, cloud, Matter): must not skip the motor setup.
        logger.exception("Failed to harden Shelly device %s", host)
    try:
        await _configure_cover(client, host)
        await _configure_inputs(client, host)
        await _configure_webhooks(client, host, switch_inputs, webhook_host, webhook_port)
    except Exception:
        logger.exception("Failed to configure Shelly device %s", host)


def _get(config: dict, path: tuple[str, ...]):
    for key in path:
        if not isinstance(config, dict) or key not in config:
            return None
        config = config[key]
    return config


def _hardening(config: dict) -> list[tuple[tuple[str, ...], str, dict]]:
    """(config path that must be False, method, params) for each side door to close.

    The fan Shellys are LAN-only: an open access point or a cloud/Matter/BLE controller
    could switch the device out of cover mode, which burns out the motor (see CLAUDE.md).
    """
    settings = [
        (("wifi", "ap", "enable"), "WiFi.SetConfig", {"config": {"ap": {"enable": False}}}),
        (("ble", "rpc", "enable"), "BLE.SetConfig", {"config": {"rpc": {"enable": False}}}),
        (("cloud", "enable"), "Cloud.SetConfig", {"config": {"enable": False}}),
        (("matter", "enable"), "Matter.SetConfig", {"config": {"enable": False}}),
    ]
    # A device without the component (no Matter on Gen3, say) has nothing to close.
    return [s for s in settings if s[0][0] in config]


async def _harden(client: httpx.AsyncClient, host: str) -> None:
    """Turn off AP, BLE RPC, cloud and Matter; write only what differs.

    Never reboots: a setting that needs a restart is logged, the reboot is the user's call.
    """
    resp = await client.get(f"http://{host}/rpc/Shelly.GetConfig", timeout=5.0)
    resp.raise_for_status()
    config = resp.json()
    for path, method, params in _hardening(config):
        if _get(config, path) is False:
            continue
        resp = await client.post(f"http://{host}/rpc/{method}", json=params, timeout=5.0)
        resp.raise_for_status()
        setting = ".".join(path)
        if resp.json().get("restart_required"):
            logger.warning("Turned off %s on %s — takes effect after a reboot", setting, host)
        else:
            logger.info("Turned off %s on %s", setting, host)


async def _configure_cover(client: httpx.AsyncClient, host: str, maxtime: float = 300.0) -> None:
    """Set cover to detached + locked with max timeouts.

    Stops the cover first — firmware rejects SetConfig while running.
    in_locked is set in a separate call — firmware ignores it when sent
    together with in_mode (see CLAUDE.md).
    """
    resp = await client.get(f"http://{host}/rpc/Cover.Stop", params={"id": 0}, timeout=5.0)
    resp.raise_for_status()
    resp = await client.post(
        f"http://{host}/rpc/Cover.SetConfig",
        json={
            "id": 0,
            "config": {
                "maxtime_open": maxtime,
                "maxtime_close": maxtime,
                "in_mode": "detached",
            },
        },
        timeout=5.0,
    )
    resp.raise_for_status()
    resp = await client.post(
        f"http://{host}/rpc/Cover.SetConfig",
        json={"id": 0, "config": {"in_locked": True}},
        timeout=5.0,
    )
    resp.raise_for_status()
    logger.info("Configured cover (detached + locked) on %s", host)


async def _configure_inputs(client: httpx.AsyncClient, host: str) -> None:
    """Ensure both inputs are type 'switch' (required for toggle events)."""
    for input_id in (0, 1):
        resp = await client.get(
            f"http://{host}/rpc/Input.GetConfig",
            params={"id": input_id},
            timeout=5.0,
        )
        resp.raise_for_status()
        if resp.json().get("type") != "switch":
            resp = await client.post(
                f"http://{host}/rpc/Input.SetConfig",
                json={"id": input_id, "config": {"type": "switch"}},
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Set input:%d to switch type on %s", input_id, host)


async def _configure_webhooks(
    client: httpx.AsyncClient,
    host: str,
    switch_inputs: list[int],
    webhook_host: str,
    webhook_port: int,
) -> None:
    """Reconcile webhooks: create missing, fix wrong URLs, delete stale."""
    base_url = f"http://{webhook_host}:{webhook_port}/webhook/shelly"

    # Build desired webhook set
    desired: dict[tuple[int, str], dict] = {}
    for input_id in switch_inputs:
        for state, event in [("on", "input.toggle_on"), ("off", "input.toggle_off")]:
            desired[(input_id, event)] = {
                "cid": input_id,
                "event": event,
                "url": f"{base_url}?input_id={input_id}&state={state}",
                "name": f"Input ({input_id}) {'On' if state == 'on' else 'Off'}",
            }

    # Fetch current webhooks
    resp = await client.get(f"http://{host}/rpc/Webhook.List", timeout=5.0)
    resp.raise_for_status()
    current_hooks = resp.json().get("hooks", [])
    current: dict[tuple[int, str], dict] = {(h["cid"], h["event"]): h for h in current_hooks}

    changes = 0

    # Create missing
    for key, d in desired.items():
        if key not in current:
            resp = await client.post(
                f"http://{host}/rpc/Webhook.Create",
                json={
                    "cid": d["cid"],
                    "enable": True,
                    "event": d["event"],
                    "urls": [d["url"]],
                    "name": d["name"],
                },
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Created webhook %s cid=%d on %s", d["event"], d["cid"], host)
            changes += 1

    # Fix wrong URLs, and re-enable disabled hooks (a disabled hook never fires)
    for key, d in desired.items():
        if key in current and (
            current[key]["urls"] != [d["url"]] or not current[key].get("enable", True)
        ):
            resp = await client.post(
                f"http://{host}/rpc/Webhook.Update",
                json={"id": current[key]["id"], "enable": True, "urls": [d["url"]]},
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Updated webhook %s cid=%d on %s", d["event"], d["cid"], host)
            changes += 1

    # Delete stale
    for key, c in current.items():
        if key not in desired:
            resp = await client.post(
                f"http://{host}/rpc/Webhook.Delete",
                json={"id": c["id"]},
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Deleted stale webhook %s cid=%d on %s", c["event"], c["cid"], host)
            changes += 1

    if changes == 0:
        logger.info("Webhooks already configured on %s", host)


async def configure_humidity_sensor(
    client: httpx.AsyncClient,
    host: str,
    webhook_host: str,
    webhook_port: int,
    report_thr: float = 1.0,
) -> None:
    """Configure a Shelly H&T sensor on daemon start (best-effort).

    Battery-powered devices sleep most of the time. If unreachable, logs a
    warning and returns — the device will be configured on next wakeup if
    the user manually triggers config mode.
    """
    desired_url = f"http://{webhook_host}:{webhook_port}/webhook/shelly?hum=${{ev.rh}}"

    try:
        # Check reachability
        resp = await client.get(f"http://{host}/rpc/Shelly.GetDeviceInfo", timeout=3.0)
        resp.raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL):
        logger.warning("H&T sensor %s unreachable (likely asleep) — skipping", host)
        return

    try:
        await _harden(client, host)

        # Humidity report threshold
        resp = await client.get(
            f"http://{host}/rpc/Humidity.GetConfig", params={"id": 0}, timeout=5.0
        )
        resp.raise_for_status()
        if resp.json().get("report_thr") != report_thr:
            resp = await client.post(
                f"http://{host}/rpc/Humidity.SetConfig",
                json={"id": 0, "config": {"report_thr": report_thr}},
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Set humidity report_thr=%.1f on %s", report_thr, host)

        # Webhook: humidity.change
        resp = await client.get(f"http://{host}/rpc/Webhook.List", timeout=5.0)
        resp.raise_for_status()
        current_hooks = resp.json().get("hooks", [])

        # Find existing humidity.change webhook
        hum_hook = None
        for h in current_hooks:
            if h["event"] == "humidity.change":
                hum_hook = h
                break

        if hum_hook is None:
            resp = await client.post(
                f"http://{host}/rpc/Webhook.Create",
                json={
                    "cid": 0,
                    "enable": True,
                    "event": "humidity.change",
                    "urls": [desired_url],
                    "name": "Humidity Change",
                },
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Created humidity webhook on %s", host)
        elif hum_hook["urls"] != [desired_url] or not hum_hook.get("enable", True):
            resp = await client.post(
                f"http://{host}/rpc/Webhook.Update",
                json={"id": hum_hook["id"], "enable": True, "urls": [desired_url]},
                timeout=5.0,
            )
            resp.raise_for_status()
            logger.info("Updated humidity webhook (URL, enabled) on %s", host)
        else:
            logger.info("H&T sensor %s already configured", host)
    except Exception:
        logger.exception("Failed to configure H&T sensor %s", host)
