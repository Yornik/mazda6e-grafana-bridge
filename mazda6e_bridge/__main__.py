"""Entry point: `serve` (default) runs the exporter; `verify-device` confirms the device once."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import threading
import time
from contextlib import suppress
from typing import Any

from prometheus_client import start_http_server

from . import metrics
from .api import BASE_CA_EU, BASE_EU, DeviceNotVerified, MazdaAuthError, MazdaClient, MazdaError
from .mqtt import MazdaMqttError, MqttStatusUpdates, apply_status_patch, listen_updates

LOG = logging.getLogger("mazda6e-bridge")

# After a refused login, wait this long before trying the password again, so a
# wrong password or an unverified device cannot hammer the account into a lockout.
AUTH_BACKOFF_SECONDS = 3600
MQTT_RECONNECT_INITIAL_SECONDS = 5
MQTT_RECONNECT_MAX_SECONDS = 300


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


class Config:
    """Runtime configuration, sourced entirely from environment variables."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        env = os.environ if env is None else env
        self.email = env.get("MAZDA_EMAIL", "").strip()
        self.password = env.get("MAZDA_PASSWORD", "")
        self.device_id = env.get("MAZDA_DEVICE_ID", "").strip()
        self.base_url = env.get("MAZDA_API_BASE_URL", BASE_EU).strip() or BASE_EU
        self.ca_base_url = env.get("MAZDA_CA_API_BASE_URL", BASE_CA_EU).strip() or BASE_CA_EU
        self.poll_interval = int(env.get("POLL_INTERVAL_SECONDS", "300"))
        self.mqtt_reconcile_interval = int(env.get("MQTT_RECONCILE_INTERVAL_SECONDS", "900"))
        self.enable_mqtt = _bool(env.get("ENABLE_MQTT", "true"))
        self.listen_port = int(env.get("LISTEN_PORT", "9120"))
        self.export_location = _bool(env.get("EXPORT_LOCATION", "false"))
        self.timeout = float(env.get("REQUEST_TIMEOUT_SECONDS", "30"))

    def validate(self) -> None:
        missing = [
            name
            for name, value in (
                ("MAZDA_EMAIL", self.email),
                ("MAZDA_PASSWORD", self.password),
                ("MAZDA_DEVICE_ID", self.device_id),
            )
            if not value
        ]
        if missing:
            raise SystemExit(
                f"missing required environment variable(s): {', '.join(missing)}"
                + (
                    "\nMAZDA_DEVICE_ID can be any UUID you keep, e.g. the output of "
                    "`python -c 'import uuid; print(uuid.uuid4())'`"
                    if "MAZDA_DEVICE_ID" in missing
                    else ""
                )
            )
        if self.poll_interval < 60:
            raise SystemExit("POLL_INTERVAL_SECONDS below 60 is not allowed: be kind to the API")
        if self.mqtt_reconcile_interval < 60:
            raise SystemExit(
                "MQTT_RECONCILE_INTERVAL_SECONDS below 60 is not allowed: be kind to the API"
            )


class Poller:
    def __init__(self, client: MazdaClient, export_location: bool = False) -> None:
        self.client = client
        self.export_location = export_location
        self.auth_blocked_until = 0.0
        self._lock = threading.Lock()
        self._vehicles: dict[int | str, Any] = {}
        self._statuses: dict[int | str, dict[str, Any]] = {}
        self._mqtt_updates: dict[int | str, MqttStatusUpdates] = {}
        self._inflight_patches: dict[int | str, list[dict[str, Any]]] | None = None

    def vehicle_ids(self) -> tuple[int | str, ...]:
        with self._lock:
            return tuple(self._vehicles)

    def in_auth_backoff(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            return now < self.auth_blocked_until

    def record_auth_failure(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self.auth_blocked_until = now + AUTH_BACKOFF_SECONDS

    def apply_mqtt_patch(
        self,
        vehicle_id: int | str,
        patch: dict[str, Any],
        *,
        now: float | None = None,
    ) -> bool:
        """Merge a partial MQTT push into the cached vehicle state and metrics."""
        now = time.time() if now is None else now
        with self._lock:
            vehicle = self._vehicles.get(vehicle_id)
            if vehicle is None:
                return False
            current = self._statuses.get(vehicle_id, {})
            updated = apply_status_patch(current, patch)
            if updated != current:
                self._mqtt_updates.setdefault(vehicle_id, MqttStatusUpdates()).record(patch)
                self._statuses[vehicle_id] = updated
                metrics.update_vehicle(vehicle, updated, export_location=self.export_location)
            if self._inflight_patches is not None:
                self._inflight_patches.setdefault(vehicle_id, []).append(patch)
            metrics.MQTT_REPORTS_TOTAL.inc()
            metrics.MQTT_LAST_REPORT.set(now)
            return True

    def poll_once(self, now: float | None = None) -> int | None:
        """Poll every vehicle once. Returns how many were read, or None on failure.

        Never raises: errors become scrape_success=0 and a log line.
        """
        now = time.time() if now is None else now
        if self.in_auth_backoff(now):
            LOG.warning("skipping poll: login refused earlier, retrying after backoff")
            metrics.SCRAPE_SUCCESS.set(0)
            return None

        with self._lock:
            self._inflight_patches = {}

        try:
            try:
                vehicles = self.client.get_vehicles()
            except MazdaAuthError as exc:
                self.record_auth_failure(now)
                metrics.SCRAPE_SUCCESS.set(0)
                LOG.error("%s (next attempt in %ds)", exc, AUTH_BACKOFF_SECONDS)
                return None
            except MazdaError as exc:
                metrics.SCRAPE_SUCCESS.set(0)
                LOG.error("failed to list vehicles: %s", exc)
                return None

            metrics.VEHICLES.set(len(vehicles))
            read = 0
            known_ids = {vehicle.vehicle_id for vehicle in vehicles}
            for vehicle in vehicles:
                try:
                    snapshot = self.client.get_status(vehicle.vehicle_id)
                except Exception as exc:  # noqa: BLE001 - one bad reply must not stop the others
                    metrics.VEHICLE_SCRAPE_SUCCESS.labels(vehicle.vin).set(0)
                    LOG.error("failed to read vehicle %s: %s", vehicle.vin[-6:], exc)
                    continue

                with self._lock:
                    merged = dict(snapshot)
                    for patch in (self._inflight_patches or {}).get(vehicle.vehicle_id, ()):
                        merged = apply_status_patch(merged, patch)
                    updates = self._mqtt_updates.get(vehicle.vehicle_id)
                    status = updates.reconcile(snapshot, current=merged) if updates else merged
                    # EU HTTPS snapshots omit rear defrost, which arrives over MQTT.
                    previous = self._statuses.get(vehicle.vehicle_id) or {}
                    rear_defrost = (previous.get("hvac") or {}).get("rearDefrostStatus")
                    hvac = status.get("hvac") or {}
                    if rear_defrost is not None and hvac.get("rearDefrostStatus") is None:
                        status = {**status, "hvac": {**hvac, "rearDefrostStatus": rear_defrost}}
                    self._vehicles[vehicle.vehicle_id] = vehicle
                    self._statuses[vehicle.vehicle_id] = status
                    metrics.update_vehicle(vehicle, status, export_location=self.export_location)

                metrics.VEHICLE_SCRAPE_SUCCESS.labels(vehicle.vin).set(1)
                read += 1

            with self._lock:
                self._vehicles = {
                    vid: veh for vid, veh in self._vehicles.items() if vid in known_ids
                }
                self._statuses = {vid: st for vid, st in self._statuses.items() if vid in known_ids}
                self._mqtt_updates = {
                    vid: upd for vid, upd in self._mqtt_updates.items() if vid in known_ids
                }

            ok = read == len(vehicles)
            metrics.SCRAPE_SUCCESS.set(1 if ok else 0)
            if ok:
                metrics.LAST_SUCCESS.set(now)
            LOG.info("polled %d of %d vehicle(s)", read, len(vehicles))
            return read if ok else None
        finally:
            with self._lock:
                self._inflight_patches = None


class MqttSupervisor:
    """Keeps the read-only MQTT push connection alive with backoff and HTTPS fallback."""

    def __init__(
        self,
        client: MazdaClient,
        poller: Poller,
        *,
        on_reconnect: asyncio.Event | None = None,
        on_disconnect: asyncio.Event | None = None,
        initial_delay: float = MQTT_RECONNECT_INITIAL_SECONDS,
        max_delay: float = MQTT_RECONNECT_MAX_SECONDS,
    ) -> None:
        self.client = client
        self.poller = poller
        self.connected = False
        self._had_session = False
        self._on_reconnect = on_reconnect
        self._on_disconnect = on_disconnect
        self._initial_delay = initial_delay
        self._max_delay = max_delay
        self._restart = asyncio.Event()

    def notify_vehicles_changed(self) -> None:
        self._restart.set()

    async def run(self) -> None:  # pragma: no cover - long-running loop wired by serve
        delay = self._initial_delay
        while True:
            vehicle_ids = self.poller.vehicle_ids()
            if not vehicle_ids or self.poller.in_auth_backoff():
                metrics.MQTT_CONNECTED.set(0)
                self.connected = False
                self._restart.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._restart.wait(), timeout=5.0)
                continue

            started = asyncio.get_running_loop().time()
            self._restart.clear()
            restarted = False
            try:
                configs = {}
                for vehicle_id in vehicle_ids:
                    configs[vehicle_id] = await asyncio.to_thread(
                        self.client.get_mqtt_config, vehicle_id
                    )

                def on_ready(vehicle_count: int = len(configs)) -> None:
                    self.connected = True
                    metrics.MQTT_CONNECTED.set(1)
                    LOG.info("MQTT push connected for %d vehicle(s)", vehicle_count)
                    if self._had_session and self._on_reconnect is not None:
                        self._on_reconnect.set()
                    self._had_session = True

                listener = asyncio.create_task(
                    listen_updates(configs, self.poller.apply_mqtt_patch, on_ready)
                )
                changed = asyncio.create_task(self._restart.wait())
                try:
                    done, _ = await asyncio.wait(
                        {listener, changed}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if changed in done:
                        restarted = True
                        delay = self._initial_delay
                        continue
                    await listener
                finally:
                    for task in (listener, changed):
                        task.cancel()
                    for task in (listener, changed):
                        with suppress(asyncio.CancelledError, Exception):
                            await task
            except asyncio.CancelledError:
                raise
            except MazdaAuthError as exc:
                LOG.warning(
                    "MQTT auth failed (%s); keeping HTTPS polling and backing off MQTT for %ds",
                    exc,
                    AUTH_BACKOFF_SECONDS,
                )
                delay = AUTH_BACKOFF_SECONDS
            except (MazdaError, MazdaMqttError, OSError) as exc:
                LOG.warning(
                    "MQTT unavailable (%s); falling back to HTTPS polling",
                    exc.__class__.__name__,
                )
            finally:
                was_connected = self.connected
                self.connected = False
                metrics.MQTT_CONNECTED.set(0)
                if was_connected and not restarted and self._on_disconnect is not None:
                    self._on_disconnect.set()

            if restarted:
                continue
            if delay != AUTH_BACKOFF_SECONDS and asyncio.get_running_loop().time() - started >= 60:
                delay = self._initial_delay
            await asyncio.sleep(delay)
            if delay == AUTH_BACKOFF_SECONDS:
                delay = self._initial_delay
            else:
                delay = min(delay * 2, self._max_delay)


async def _serve_async(config: Config) -> None:  # pragma: no cover - process wiring
    metrics.SCRAPE_SUCCESS.set(0)
    metrics.MQTT_CONNECTED.set(0)
    start_http_server(config.listen_port)
    LOG.info(
        "serving metrics on :%d, polling every %ds (mqtt %s, reconcile every %ds, location %s)",
        config.listen_port,
        config.poll_interval,
        "enabled" if config.enable_mqtt else "disabled",
        config.mqtt_reconcile_interval,
        "exported" if config.export_location else "not exported",
    )
    client = MazdaClient(
        config.email,
        config.password,
        config.device_id,
        base_url=config.base_url,
        ca_base_url=config.ca_base_url,
        timeout=config.timeout,
    )
    poller = Poller(client, export_location=config.export_location)
    poll_now = asyncio.Event()
    supervisor: MqttSupervisor | None = None
    mqtt_task: asyncio.Task[None] | None = None

    if config.enable_mqtt:
        supervisor = MqttSupervisor(client, poller, on_reconnect=poll_now, on_disconnect=poll_now)
        mqtt_task = asyncio.create_task(supervisor.run())

    last_vehicle_ids: tuple[int | str, ...] = ()
    last_poll_at = 0.0
    try:
        while True:
            poll_now.clear()
            last_poll_at = asyncio.get_running_loop().time()
            result = await asyncio.to_thread(poller.poll_once)
            current_ids = poller.vehicle_ids()
            if supervisor is not None and current_ids != last_vehicle_ids:
                last_vehicle_ids = current_ids
                supervisor.notify_vehicles_changed()
            mqtt_active = supervisor is not None and supervisor.connected
            interval = (
                config.mqtt_reconcile_interval
                if mqtt_active and result is not None
                else config.poll_interval
            )
            with suppress(TimeoutError):
                await asyncio.wait_for(poll_now.wait(), timeout=interval)
            # Never poll HTTPS more often than once per 60 s even if MQTT flaps.
            if poll_now.is_set():
                elapsed = asyncio.get_running_loop().time() - last_poll_at
                if elapsed < 60:
                    await asyncio.sleep(60 - elapsed)
    finally:
        if mqtt_task is not None:
            mqtt_task.cancel()
            with suppress(asyncio.CancelledError):
                await mqtt_task


def serve(config: Config) -> None:  # pragma: no cover - process wiring
    asyncio.run(_serve_async(config))


def verify_device(config: Config, read_code=input) -> int:
    """Log in once interactively and confirm MAZDA_DEVICE_ID with the emailed code."""
    client = MazdaClient(
        config.email,
        config.password,
        config.device_id,
        base_url=config.base_url,
        ca_base_url=config.ca_base_url,
        timeout=config.timeout,
    )
    try:
        if not client.start_login():
            print("This device ID is already verified; the exporter can log in on its own.")
            return 0
        client.send_verification_email()
        code = read_code("Mazda emailed a verification code. Enter it: ")
        client.verify_device(code)
    except MazdaError as exc:
        print(f"verification failed: {exc}", file=sys.stderr)
        return 1
    print("Device verified. Keep MAZDA_DEVICE_ID unchanged from now on.")
    return 0


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - process wiring
    parser = argparse.ArgumentParser(
        prog="mazda6e-bridge", description="Prometheus exporter for the Mazda 6e cloud API."
    )
    parser.add_argument("command", nargs="?", default="serve", choices=("serve", "verify-device"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )
    config = Config()
    config.validate()
    if args.command == "verify-device":
        return verify_device(config)
    try:
        serve(config)
    except DeviceNotVerified as exc:
        LOG.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
