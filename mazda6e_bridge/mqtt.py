"""Read-only MQTT 5 push client and normalizer for the Mazda 6e (Europe backend).

Adapted from fano0001/home-assistant-mazda-6e (mqtt.py, Apache-2.0).
Only listens to broker-pushed vehicle status reports and events. The single
publish this client performs is the loginout/req handshake that requests the
session AES key needed to decrypt incoming reports; publishing to any other
topic raises ReadOnlyViolation before any bytes leave the process.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import math
import ssl
import struct
import zlib
from collections.abc import Callable, Mapping
from contextlib import suppress
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .api import ReadOnlyViolation

# Only the session login handshake may ever be published over MQTT.
# Checked at runtime in _publish_packet and pinned in scripts/check_read_only.py.
ALLOWED_MQTT_PUBLISH_SUFFIXES = frozenset({"/loginout/req"})


class MazdaMqttError(Exception):
    """Raised when the read-only MQTT push connection fails."""


def _mqtt_string(value: str) -> bytes:
    encoded = value.encode()
    return struct.pack("!H", len(encoded)) + encoded


def _remaining_length(length: int) -> bytes:
    result = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length:
            byte |= 0x80
        result.append(byte)
        if not length:
            return bytes(result)


def _connect_packet(client_id: str, username: str, password: str) -> bytes:
    payload = _mqtt_string(client_id) + _mqtt_string(username) + _mqtt_string(password)
    variable = _mqtt_string("MQTT") + bytes((5, 0xC2)) + struct.pack("!H", 60) + b"\x00"
    body = variable + payload
    return b"\x10" + _remaining_length(len(body)) + body


def _subscribe_packet(packet_id: int, topics: list[str]) -> bytes:
    payload = b"".join(_mqtt_string(topic) + b"\x01" for topic in topics)
    body = struct.pack("!H", packet_id) + b"\x00" + payload
    return b"\x82" + _remaining_length(len(body)) + body


def _publish_packet(topic: str, payload: Mapping[str, Any]) -> bytes:
    if not any(topic.endswith(suffix) for suffix in ALLOWED_MQTT_PUBLISH_SUFFIXES):
        raise ReadOnlyViolation(f"refusing to publish to MQTT topic {topic}: read-only client")
    body = (
        _mqtt_string(topic)
        + b"\x00"
        + json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    )
    return b"\x30" + _remaining_length(len(body)) + body


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = (await reader.readexactly(1))[0]
    multiplier = 1
    length = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        length += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            break
        multiplier *= 128
        if multiplier > 128**3:
            raise MazdaMqttError("Invalid MQTT packet length")
    if length > 4 * 1024 * 1024:
        raise MazdaMqttError("MQTT packet is too large")
    return first, await reader.readexactly(length)


def _variable_integer(data: bytes, pos: int) -> tuple[int, int]:
    multiplier = 1
    value = 0
    while pos < len(data):
        byte = data[pos]
        pos += 1
        value += (byte & 0x7F) * multiplier
        if not byte & 0x80:
            return value, pos
        multiplier *= 128
        if multiplier > 128**3:
            raise MazdaMqttError("Invalid MQTT property length")
    raise MazdaMqttError("Truncated MQTT property length")


def _parse_publish(first: int, body: bytes) -> tuple[str, dict[str, Any], int | None]:
    if len(body) < 2:
        raise MazdaMqttError("Invalid MQTT publish packet")
    topic_length = struct.unpack("!H", body[:2])[0]
    qos = (first >> 1) & 0x03
    if not topic_length or qos > 1 or 2 + topic_length >= len(body):
        raise MazdaMqttError("Invalid MQTT publish header")
    pos = 2
    topic = body[pos : pos + topic_length].decode()
    pos += topic_length
    packet_id = None
    if qos:
        if pos + 2 >= len(body):
            raise MazdaMqttError("Truncated MQTT packet identifier")
        packet_id = struct.unpack("!H", body[pos : pos + 2])[0]
        if packet_id == 0:
            raise MazdaMqttError("Invalid MQTT packet identifier")
        pos += 2
    property_length, pos = _variable_integer(body, pos)
    pos += property_length
    if pos >= len(body):
        raise MazdaMqttError("Truncated MQTT payload")
    value = json.loads(body[pos:].decode())
    if not isinstance(value, dict):
        raise MazdaMqttError("Invalid MQTT payload")
    return topic, value, packet_id


def _topic_device_id(topic: str) -> str | None:
    parts = topic.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "$vdp" else None


def login_topics(config: Mapping[str, Any]) -> tuple[str, str]:
    """Return the loginout request and response topics from broker config."""
    infos = config.get("mqttConnectionInfos")
    if not isinstance(infos, list) or not infos or not isinstance(infos[0], dict):
        raise MazdaMqttError("MQTT configuration is incomplete")
    topic_infos = infos[0].get("topicInfos")
    if not isinstance(topic_infos, list):
        raise MazdaMqttError("MQTT topics are missing")

    login_publish = login_subscribe = None
    for entry in topic_infos:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("msgType", "")).lower() != "loginout":
            continue
        pubs = [item for item in entry.get("pubTopics") or [] if isinstance(item, str)]
        subs = [item for item in entry.get("subTopics") or [] if isinstance(item, str)]
        login_publish = next((t for t in pubs if t.endswith("/loginout/req")), None)
        login_subscribe = next((t for t in subs if t.endswith("/loginout/res")), None)

    if not login_publish or not login_subscribe:
        raise MazdaMqttError("MQTT login topics are missing")
    return login_publish, login_subscribe


def broker_endpoint(config: Mapping[str, Any]) -> tuple[str, int]:
    """Extract and validate the TLS broker host and port (8883 only)."""
    infos = config.get("mqttConnectionInfos")
    info = infos[0] if isinstance(infos, list) and infos else None
    clusters = info.get("clusterInfos") if isinstance(info, dict) else None
    cluster = clusters[0] if isinstance(clusters, list) and clusters else None
    if not isinstance(cluster, dict):
        raise MazdaMqttError("MQTT broker configuration is missing")
    host = str(cluster.get("brokerUrl") or "").removeprefix("ssl://")
    try:
        port = int(cluster.get("brokerPort") or 8883)
    except (TypeError, ValueError) as err:
        raise MazdaMqttError("Invalid MQTT broker port") from err
    if not host or port != 8883:
        raise MazdaMqttError("Invalid MQTT broker configuration")
    return host, port


def notification_topics(config: Mapping[str, Any]) -> list[str]:
    """Return report/event subscriptions supplied by Mazda."""
    infos = config.get("mqttConnectionInfos") or []
    if not infos or not isinstance(infos[0], dict):
        return []
    return list(
        dict.fromkeys(
            topic
            for entry in infos[0].get("topicInfos") or []
            if isinstance(entry, dict) and entry.get("msgType") in ("properties", "events")
            for topic in entry.get("subTopics") or []
            if isinstance(topic, str) and topic.endswith(("/properties/report", "/events/up"))
        )
    )


def _request_id(device_id: str) -> str:
    return f"{device_id}_{datetime.now(UTC).timestamp() * 1_000_000:.0f}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _login_payload(device_id: str, request_id: str) -> dict[str, Any]:
    return {
        "did": device_id,
        "r": request_id,
        "v": "v1.0.0",
        "mt": "loginout",
        "e": 0,
        "z": "unzip",
        "tf": 0,
        "dt": _now_iso(),
        "sers": [
            {
                "service_code": "login",
                "params": {
                    "encryptEnable": 1,
                    "zipType": "gzip",
                    "ts": int(datetime.now(UTC).timestamp() * 1000),
                },
            }
        ],
        "b": {"ruid": device_id},
    }


def _decode_base64(value: str) -> bytes:
    return base64.b64decode(value + "=" * ((4 - len(value) % 4) % 4))


def _decrypt_services(value: str, key: str, request_id: str) -> list[dict[str, Any]]:
    iv = hashlib.md5(request_id.encode(), usedforsecurity=False).digest()
    decryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(iv)).decryptor()
    padded = decryptor.update(_decode_base64(value)) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    compressed = _decode_base64((unpadder.update(padded) + unpadder.finalize()).decode())
    decoded = json.loads(gzip.decompress(compressed).decode())
    return decoded if isinstance(decoded, list) else []


def _secret(payload: Mapping[str, Any]) -> str | None:
    for item in payload.get("rs") or []:
        if not isinstance(item, dict):
            continue
        for field in ("params", "data"):
            value = item.get(field)
            if isinstance(value, dict) and isinstance(value.get("secretKey"), str):
                return value["secretKey"]
    return None


def _params(payload: Mapping[str, Any], key: str) -> dict[str, Any]:
    request_id = payload.get("r")
    if not isinstance(request_id, str):
        return {}
    result: dict[str, Any] = {}
    for field in ("rs", "sers"):
        encoded = payload.get(field)
        if isinstance(encoded, list):
            services = encoded
        elif isinstance(encoded, str):
            try:
                services = _decrypt_services(encoded, key, request_id)
            except (ValueError, OSError, EOFError, zlib.error, json.JSONDecodeError):
                continue
        else:
            continue
        for service in services:
            if not isinstance(service, dict) or service.get("success") is False:
                continue
            for name in ("data", "params"):
                values = service.get(name)
                if isinstance(values, dict):
                    result.update(values)
    return result


def _number(value: Any) -> int | float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _first(values: Mapping[str, Any], *keys: str) -> Any:
    return next((values[key] for key in keys if values.get(key) is not None), None)


def _enum(value: Any, mapping: Mapping[int, int]) -> int | None:
    number = _number(value)
    return mapping.get(number) if isinstance(number, int) else None


def normalize_status(values: Mapping[str, Any]) -> dict[str, Any]:
    """Map supported EU MQTT fields to the HTTPS vehicle-condition shape."""
    updated = _first(values, "lastUpdatedTime", "lastUpdatedAt", "latestDate")
    if isinstance(updated, str):
        numeric = _number(updated)
        if numeric is not None:
            updated = numeric
        else:
            try:
                parsed = datetime.fromisoformat(updated.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                updated = int(parsed.timestamp() * 1000)
            except ValueError:
                updated = None

    charge_minutes = _number(values.get("chargDeltMins"))
    inside = _number(values.get("vehicleTemperature"))
    target = _number(values.get("airConditioningSetTemperature"))
    humidity = _number(values.get("innerHumidity"))
    defrost = _enum(values.get("frontDefrostStatus"), {1: 0, 2: 1})
    if values.get("frontDefrosterSwitch") is not None:
        switch = _enum(values["frontDefrosterSwitch"], {0: 0, 1: 1})
        defrost = switch if defrost is None or switch == defrost else None

    tires = {}
    for position, field, warning in (
        ("leftFront", "lfTyrePressure", "lfPressureWarning"),
        ("rightFront", "rfTyrePressure", "rfPressureWarning"),
        ("leftBack", "lrTyrePressure", "lrPressureWarning"),
        ("rightBack", "rrTyrePressure", "rrPressureWarning"),
    ):
        pressure = _number(values.get(field))
        tires[position] = {
            "pressure": int(pressure) if pressure is not None else None,
            "status": _enum(values.get(warning), {0: 0, 1: 1, 2: 2}),
        }

    seats = {}
    for position, heat_field, vent_field in (
        ("leftFront", "driverSeatHeatStatus", "driverSeatAirStatus"),
        ("rightFront", "passengerSeatHeatStatus", "passengerSeatAirStatus"),
        ("leftBack", "leftBackSeatHeatStatus", "leftBackSeatVentilateStatus"),
        ("rightBack", "rightBackSeatHeatStatus", "rightBackSeatVentilateStatus"),
    ):
        heat = _enum(values.get(heat_field), {0: 0, 1: 1, 2: 2, 3: 3})
        vent = _enum(values.get(vent_field), {0: 0, 1: 1, 2: 2, 3: 3})
        mode: int | None = None
        level: int | None = None
        if heat == 0 and vent == 0:
            mode = 0
            level = 0
        elif heat is not None and heat > 0 and (vent is None or vent == 0):
            mode = 1
            level = heat
        elif vent is not None and vent > 0 and (heat is None or heat == 0):
            mode = 2
            level = vent
        seats[position] = {
            "heatStatus": heat,
            "ventStatus": vent,
            "mode": mode,
            "level": level,
        }

    charge_status = _enum(values.get("batteryChargeStatus"), {0: 0, 1: 6, 2: 4, 3: 7, 4: 1})
    if values.get("batteryChargeStatus") is None:
        charge_status = _enum(values.get("chargeStatus"), {1: 6})
    ac_plug = _enum(values.get("acChargeGunConnectionState"), {0: 0, 1: 1})
    dc_plug = _enum(values.get("dcDhargeGunConnectionState"), {0: 0, 1: 1})

    return {
        "lastUpdatedAt": _number(updated),
        "vehicleStatus": {
            "connectStatus": _enum(values.get("connectStatus"), {0: 0, 1: 1}),
            "soc": _number(_first(values, "soc", "socDsp", "remainPower")),
            "drvMileage": _number(_first(values, "remainedPowerMile", "totalResidualMileage")),
            "totalMileage": _number(values.get("totalOdometer")),
            "powerStatus": _enum(values.get("powerStatusFeedBack"), {0: 0, 2: 2}),
            "steeringWheelHeater": _enum(values.get("steeringWheelHeating"), {1: 0, 2: 1}),
            "status": _enum(values.get("carStatus"), {1: 1, 2: 2}),
        },
        "door": {
            "doors": [
                _number(values.get("driverDoor")),
                _number(values.get("passengerDoor")),
                _number(values.get("leftRearDoor")),
                _number(values.get("rightRearDoor")),
            ],
            "trunk": _number(values.get("trunk")),
            "driverLock": _enum(values.get("driverDoorLock"), {0: 0, 1: 1}),
            "passengerLock": _enum(values.get("passengerDoorLock"), {0: 0, 1: 1}),
        },
        "window": {
            "windows": [
                _number(values.get("diverWindow")),
                _number(values.get("passengerWindow")),
                _number(values.get("leftRearWindow")),
                _number(values.get("rightRearWindow")),
            ],
            "openDegree": [
                _number(values.get("leftAnteriorWindowDegree")),
                _number(values.get("rightAnteriorWindowDegree")),
                _number(values.get("leftRearWindowDegree")),
                _number(values.get("rightRearWindowDegree")),
            ],
        },
        "tire": tires,
        "seat": seats,
        "lamp": {
            target_key: _enum(values.get(source_key), {0: 0, 1: 1})
            for target_key, source_key in (
                ("lowBeam", "lowBeam"),
                ("highBeam", "highBeam"),
                ("positionLamp", "positionLamp"),
                ("leftTurn", "turnLndicatorLeft"),
                ("rightTurn", "turnLndicatorRight"),
            )
        },
        "hvac": {
            "insideTemp": inside * 10 if inside is not None else None,
            "remoteTemp": target * 10 if target is not None else None,
            "acStatus": _number(values.get("airStatus")),
            "defrostStatus": defrost,
            "rearDefrostStatus": _enum(values.get("rearDefrosterSwitch"), {0: 0, 1: 1}),
            "insideHumidity": int(humidity) if humidity is not None else None,
            "insidePm25": _number(values.get("pm25")),
        },
        "charge": {
            "chargeStatus": charge_status,
            "maxSocPercent": _number(values.get("chargeSoc")),
            "chargeConStatus": (
                1 if ac_plug == 1 or dc_plug == 1 else 0 if ac_plug == 0 and dc_plug == 0 else None
            ),
            "chargeCurrent": _number(values.get("chargeCurrentVal")),
            "dcChargeGunConnectStatus": dc_plug,
            "acChargeCurrent": _number(_first(values, "BattACChrgInCurr", "battACChrgInCurr")),
            "dcChargeCurrent": _number(
                _first(values, "BattDCChrgInCurr", "battDCChrgInCurr", "totalCurrent")
            ),
            "remainChargeTime": charge_minutes,
        },
    }


def status_patch(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return only mapped values present in a partial MQTT report.

    Null, invalid and unknown fields do not overwrite the previous snapshot.
    A scheduled full HTTPS snapshot remains authoritative for omitted values.
    """

    def present(value: Any) -> Any:
        if isinstance(value, dict):
            cleaned_dict = {
                key: cleaned
                for key, item in value.items()
                if (cleaned := present(item)) is not None
            }
            return cleaned_dict or None
        if isinstance(value, list):
            return value if any(item is not None for item in value) else None
        return value

    patch = {
        key: value
        for key, item in normalize_status(values).items()
        if (value := present(item)) is not None and value != {}
    }
    if not any(isinstance(value, dict) and value for value in patch.values()):
        return {}
    # A connection-only push carries latestDate + connectStatus. Do not let it
    # make stale vehicle telemetry appear fresh.
    fields = {key: value for key, value in patch.items() if key != "lastUpdatedAt"}
    if fields.keys() == {"vehicleStatus"} and fields["vehicleStatus"].keys() == {"connectStatus"}:
        patch.pop("lastUpdatedAt", None)
    return patch


def merge_status(current: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Merge partial reports without clearing omitted fields or list items."""
    result = dict(current)
    for key, value in patch.items():
        old = result.get(key)
        if isinstance(value, dict):
            result[key] = merge_status(old if isinstance(old, dict) else {}, value)
        elif isinstance(value, list):
            previous = old if isinstance(old, list) else []
            result[key] = [
                value[index]
                if index < len(value) and value[index] is not None
                else previous[index]
                if index < len(previous)
                else None
                for index in range(max(len(value), len(previous)))
            ]
        elif value is not None:
            result[key] = value
    return result


def apply_status_patch(current: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Discard a report older than the current vehicle snapshot, when dated."""
    previous, updated = current.get("lastUpdatedAt"), patch.get("lastUpdatedAt")
    try:
        if previous is not None and updated is not None and float(updated) < float(previous):
            return dict(current)
    except (TypeError, ValueError):
        pass
    return merge_status(current, patch)


class MqttStatusUpdates:
    """Keep the latest dated MQTT value per field until an HTTPS snapshot catches up."""

    def __init__(self) -> None:
        self._fields: dict[tuple[str | int, ...], tuple[int | float, Any]] = {}

    def record(self, patch: Mapping[str, Any]) -> None:
        updated = _number(patch.get("lastUpdatedAt"))

        def walk(value: Any, path: tuple[str | int, ...] = ()) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key != "lastUpdatedAt":
                        walk(item, (*path, key))
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    walk(item, (*path, index))
            elif value is not None:
                if updated is None:
                    self._fields.pop(path, None)
                else:
                    previous = self._fields.get(path)
                    if previous is None or updated >= previous[0]:
                        self._fields[path] = (updated, value)

        walk(patch)

    def reconcile(
        self,
        snapshot: Mapping[str, Any],
        *,
        current: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        updated = _number(snapshot.get("lastUpdatedAt"))
        result = dict(snapshot if current is None else current)
        if updated is None:
            self._fields.clear()
            return result
        self._fields = {path: field for path, field in self._fields.items() if field[0] > updated}
        for path, (timestamp, value) in self._fields.items():
            nested: Any = value
            for part in reversed(path):
                nested = [None] * part + [nested] if isinstance(part, int) else {part: nested}
            result = merge_status(result, nested)
            existing_ts = _number(result.get("lastUpdatedAt"))
            result["lastUpdatedAt"] = (
                timestamp if existing_ts is None else max(existing_ts, timestamp)
            )
        return result


class MazdaMqttConnection:
    """Authenticated read-only MQTT 5 TLS session for push reports."""

    HEARTBEAT_INTERVAL = 20

    def __init__(
        self,
        config: Mapping[str, Any],
        password: str,
        on_notification: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self.config = config
        self._password = password
        self._on_notification = on_notification
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None
        self._secret_key: str | None = None
        self._write_lock = asyncio.Lock()
        self._notifications = set(notification_topics(config))
        self._ping_sent: float | None = None

    @property
    def connected(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _write(self, packet: bytes) -> None:
        if self._writer is None:
            raise MazdaMqttError("MQTT socket is closed")
        async with self._write_lock:
            self._writer.write(packet)
            await self._writer.drain()

    async def _receive(self) -> tuple[int, bytes, tuple[str, dict[str, Any]] | None]:
        if self._reader is None:
            raise MazdaMqttError("MQTT socket is closed")
        first, body = await _read_packet(self._reader)
        if first >> 4 == 14:
            raise MazdaMqttError("MQTT broker disconnected")
        if first >> 4 != 3:
            return first, body, None
        topic, payload, packet_id = _parse_publish(first, body)
        if packet_id is not None:
            await self._write(b"\x40\x04" + struct.pack("!H", packet_id) + b"\x00\x00")
        return first, body, (topic, payload)

    async def async_connect(self) -> None:
        """Open TLS socket, subscribe to read topics and obtain the session AES key."""
        try:
            async with asyncio.timeout(25):
                host, port = broker_endpoint(self.config)
                login_pub, login_sub = login_topics(self.config)
                login_id = _topic_device_id(login_pub)
                if not login_id or not self._notifications:
                    raise MazdaMqttError("MQTT notification topics are missing")
                context = await asyncio.to_thread(ssl.create_default_context)
                self._reader, self._writer = await asyncio.open_connection(
                    host, port, ssl=context, server_hostname=host
                )
                await self._write(_connect_packet(login_id, login_id, self._password))
                first, body = await _read_packet(self._reader)
                if first != 0x20 or len(body) < 3 or body[1] != 0:
                    raise MazdaMqttError("MQTT connection was rejected")
                topics = list(dict.fromkeys([login_sub, *sorted(self._notifications)]))
                await self._write(_subscribe_packet(1, topics))
                while True:
                    first, body, _ = await self._receive()
                    if first == 0x90:
                        break
                if len(body) < 4 or body[:2] != b"\x00\x01":
                    raise MazdaMqttError("Invalid MQTT subscription acknowledgement")
                length, pos = _variable_integer(body, 2)
                reasons = body[pos + length :]
                if len(reasons) != len(topics) or any(code not in (0, 1) for code in reasons):
                    raise MazdaMqttError("MQTT subscriptions were rejected")
                request_id = _request_id(login_id)
                await self._write(_publish_packet(login_pub, _login_payload(login_id, request_id)))
                while self._secret_key is None:
                    _, _, message = await self._receive()
                    if message is not None and message[0] == login_sub:
                        payload = message[1]
                        if payload.get("r") == request_id:
                            self._secret_key = _secret(payload)
                            if self._secret_key is None:
                                raise MazdaMqttError("MQTT application login was rejected")
                self._task = asyncio.create_task(self._async_read_loop())
        except BaseException:
            await self.async_close()
            raise

    async def _async_heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self.HEARTBEAT_INTERVAL)
            if self._ping_sent is not None:
                raise MazdaMqttError("MQTT heartbeat timed out")
            self._ping_sent = asyncio.get_running_loop().time()
            await self._write(b"\xc0\x00")

    async def _async_read_loop(self) -> None:
        heartbeat = asyncio.create_task(self._async_heartbeat())
        read_task = asyncio.create_task(self._receive())
        try:
            while True:
                done, _ = await asyncio.wait(
                    {read_task, heartbeat}, return_when=asyncio.FIRST_COMPLETED
                )
                if heartbeat in done:
                    await heartbeat
                first, _, message = await read_task
                read_task = asyncio.create_task(self._receive())
                if first == 0xD0:
                    self._ping_sent = None
                if message is None:
                    continue
                topic, payload = message
                # Skip retained messages: full HTTPS reconciliation owns initial state.
                if topic in self._notifications and not first & 0x01 and self._secret_key:
                    values = _params(payload, self._secret_key)
                    patch = status_patch(values)
                    if patch:
                        self._on_notification(topic, patch)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            raise MazdaMqttError("MQTT notification connection failed") from err
        finally:
            for task in (read_task, heartbeat):
                task.cancel()
            for task in (read_task, heartbeat):
                with suppress(asyncio.CancelledError, Exception):
                    await task

    async def async_wait_disconnected(self) -> None:
        if self._task is not None:
            await self._task

    async def async_close(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()
            with suppress(OSError, ssl.SSLError, TimeoutError):
                async with asyncio.timeout(5):
                    await writer.wait_closed()


async def listen_updates(
    vehicle_configs: Mapping[int | str, tuple[Mapping[str, Any], str]],
    on_update: Callable[[int | str, dict[str, Any]], None],
    on_ready: Callable[[], None],
    *,
    connection_factory: type[MazdaMqttConnection] = MazdaMqttConnection,
) -> None:
    """Connect and listen until any broker session ends.

    Vehicles sharing a broker and login identity share one physical MQTT
    session, with notifications routed by topic back to each vehicle ID.
    """
    connections: list[MazdaMqttConnection] = []
    waiters: list[asyncio.Task[None]] = []
    try:
        groups: dict[tuple[str, int, str], dict[str, Any]] = {}
        for vehicle_id, (config, password) in vehicle_configs.items():
            topics = notification_topics(config)
            if not topics:
                raise MazdaMqttError("MQTT notification topics are missing")
            login_pub, _ = login_topics(config)
            group_key = (*broker_endpoint(config), login_pub)
            group = groups.setdefault(
                group_key,
                {"config": deepcopy(dict(config)), "password": password, "topics": {}, "count": 0},
            )
            group["password"] = password
            group["count"] += 1
            for topic in topics:
                group["topics"].setdefault(topic, set()).add(vehicle_id)
            if group["count"] > 1:
                group["config"]["mqttConnectionInfos"][0]["topicInfos"].extend(
                    config["mqttConnectionInfos"][0]["topicInfos"]
                )

        if not groups:
            raise MazdaMqttError("No vehicles available for MQTT")

        for group in groups.values():

            def notify(
                topic: str,
                patch: dict[str, Any],
                routing: dict[str, set[int | str]] = group["topics"],
            ) -> None:
                for vid in routing.get(topic, ()):
                    on_update(vid, patch)

            conn = connection_factory(group["config"], group["password"], notify)
            connections.append(conn)
            await conn.async_connect()

        on_ready()
        waiters = [asyncio.create_task(conn.async_wait_disconnected()) for conn in connections]
        done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        raise MazdaMqttError("MQTT notification connection ended")
    finally:
        for conn in connections:
            await conn.async_close()
        for task in waiters:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
