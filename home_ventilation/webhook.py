import asyncio
import logging
import math

from aiohttp import web
from aiohttp.abc import AbstractAccessLogger

from home_ventilation.sensor_cache import SensorCache

logger = logging.getLogger(__name__)

_SWITCH_INPUTS = ("0", "1")  # a Shelly 2PM has two inputs


class _AccessLogger(AbstractAccessLogger):
    """Log HTTP 2xx at DEBUG, 4xx at WARNING, 5xx at ERROR."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        status = response.status
        if status >= 500:
            level = logging.ERROR
        elif status >= 400:
            level = logging.WARNING
        else:
            level = logging.DEBUG
        self.logger.log(
            level,
            '%s "%s %s" %s %.0fms',
            request.remote,
            request.method,
            request.path_qs,
            status,
            time * 1000,
        )


async def _handle_shelly_webhook(request: web.Request) -> web.Response:
    sensor_cache: SensorCache = request.app["sensor_cache"]
    switch_store: dict[str, dict[int, bool]] = request.app["switch_store"]
    switch_releases: dict[str, set[int]] = request.app["switch_releases"]
    reevaluate: asyncio.Event = request.app["reevaluate"]
    src_ip = request.remote

    # Dispatch by query params: humidity vs switch input
    hum = request.query.get("hum")
    input_id_raw = request.query.get("input_id")

    # Only configured devices may report: any other LAN host could otherwise fake a wall
    # switch or a humidity reading and hold a fan on HIGH.
    if hum is not None and src_ip not in request.app["humidity_hosts"]:
        logger.warning("Webhook: humidity from %s rejected: not a configured H&T sensor", src_ip)
        return web.Response(status=403, text="not a configured humidity sensor\n")
    if hum is None and input_id_raw is not None and src_ip not in request.app["switch_hosts"]:
        logger.warning(
            "Webhook: switch input from %s rejected: not a configured fan Shelly", src_ip
        )
        return web.Response(status=403, text="not a configured fan Shelly\n")

    if hum is not None:
        try:
            humidity = float(hum)
        except ValueError:
            humidity = math.nan
        if not 0.0 <= humidity <= 100.0:  # also rejects nan
            logger.warning("Webhook: %s invalid humidity %r", src_ip, hum)
            return web.Response(status=400, text="invalid humidity\n")
        sensor_cache.update(src_ip, humidity)
        logger.debug("Webhook: %s humidity=%.1f%%", src_ip, humidity)
        reevaluate.set()
    elif input_id_raw is not None:
        state_raw = (request.query.get("state") or "").lower()
        if input_id_raw not in _SWITCH_INPUTS or state_raw not in ("on", "off"):
            # Anything but on/off used to read as OFF, which could fake a release.
            logger.warning(
                "Webhook: %s invalid switch event input_id=%r state=%r",
                src_ip,
                input_id_raw,
                request.query.get("state"),
            )
            return web.Response(status=400, text="invalid switch event\n")

        input_id = int(input_id_raw)
        state = state_raw == "on"
        inputs = switch_store.setdefault(src_ip, {})
        if inputs.get(input_id) and not state:
            # Kept until the control cycle consumes it: ON and OFF can both land
            # before the next decision, and the cooldown must still start.
            switch_releases.setdefault(src_ip, set()).add(input_id)
        inputs[input_id] = state

        logger.info("Webhook: %s input_id=%d state=%s", src_ip, input_id, state)
        reevaluate.set()
    else:
        logger.info("Webhook: %s unrecognized params: %s", src_ip, dict(request.query))

    return web.Response(text="OK")


def create_webhook_app(
    sensor_cache: SensorCache,
    switch_store: dict[str, dict[int, bool]],
    reevaluate: asyncio.Event,
    switch_hosts: set[str],
    humidity_hosts: set[str],
    switch_releases: dict[str, set[int]] | None = None,
) -> web.Application:
    """switch_hosts / humidity_hosts: the IPs allowed to report each kind of event.

    switch_releases collects ON -> OFF transitions per host for the control cycle.
    """
    app = web.Application()
    app["switch_hosts"] = frozenset(switch_hosts)
    app["humidity_hosts"] = frozenset(humidity_hosts)
    app["sensor_cache"] = sensor_cache
    app["switch_store"] = switch_store
    app["switch_releases"] = switch_releases if switch_releases is not None else {}
    app["reevaluate"] = reevaluate
    app.router.add_route("*", "/webhook/shelly", _handle_shelly_webhook)
    return app


async def start_webhook_server(app: web.Application, port: int) -> web.AppRunner | None:
    """None if the port can't be bound: CO2 control and the schedule go on without the
    wall switches and humidity, rather than the whole daemon stopping."""
    runner = web.AppRunner(app, access_log_class=_AccessLogger)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", port).start()
    except OSError as e:
        logger.error(
            "Webhook server can't listen on port %d: %s (no wall switches or humidity)", port, e
        )
        await runner.cleanup()
        return None
    return runner
