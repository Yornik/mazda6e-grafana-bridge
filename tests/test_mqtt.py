"""Tests for the read-only MQTT 5 push client, normalizer and state reconciliation."""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import struct
from typing import Any

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from mazda6e_bridge import mqtt


def _encrypt_services_for_test(services: list[dict[str, Any]], key: str, request_id: str) -> str:
    compressed = base64.b64encode(
        gzip.compress(json.dumps(services, separators=(",", ":")).encode())
    )
    padder = padding.PKCS7(128).padder()
    padded = padder.update(compressed) + padder.finalize()
    iv = hashlib.md5(request_id.encode(), usedforsecurity=False).digest()
    encryptor = Cipher(algorithms.AES(key.encode()), modes.CBC(iv)).encryptor()
    return base64.b64encode(encryptor.update(padded) + encryptor.finalize()).decode()


def _server_publish_packet(
    topic: str,
    payload: dict[str, Any],
    *,
    qos: int = 0,
    retain: bool = False,
    packet_id: int = 7,
) -> bytes:
    first = 0x30 | ((qos & 0x03) << 1) | (0x01 if retain else 0)
    body = mqtt._mqtt_string(topic)
    if qos:
        body += struct.pack("!H", packet_id)
    body += b"\x00" + json.dumps(payload, separators=(",", ":")).encode()
    return bytes((first,)) + mqtt._remaining_length(len(body)) + body


def _sample_config(device: str = "device-one") -> dict[str, Any]:
    return {
        "mqttConnectionInfos": [
            {
                "clusterInfos": [{"brokerUrl": "ssl://broker.example", "brokerPort": "8883"}],
                "topicInfos": [
                    {
                        "msgType": "loginout",
                        "pubTopics": ["$vdp/login-dev/loginout/req"],
                        "subTopics": ["$vdp/login-dev/loginout/res"],
                    },
                    {
                        "msgType": "properties",
                        "subTopics": [f"$vdp/{device}/properties/report"],
                    },
                    {
                        "msgType": "events",
                        "subTopics": [f"$vdp/{device}/events/up"],
                    },
                ],
            }
        ]
    }


def test_partial_report_preserves_missing_fields_and_array_positions():
    original = {
        "vehicleStatus": {"soc": 70, "drvMileage": 300},
        "door": {"doors": [0, 0, 1, 0], "driverLock": 0},
        "tire": {"leftFront": {"pressure": 250, "status": 0}},
    }
    patch = mqtt.status_patch({"soc": 0, "passengerDoor": 1, "lfTyrePressure": 244.8})
    result = mqtt.apply_status_patch(original, patch)
    assert result["vehicleStatus"] == {"soc": 0, "drvMileage": 300}
    assert result["door"] == {"doors": [0, 1, 1, 0], "driverLock": 0}
    assert result["tire"] == {"leftFront": {"pressure": 244, "status": 0}}
    assert original["door"]["doors"] == [0, 0, 1, 0]


@pytest.mark.parametrize(
    ("raw_values", "expected_charge_status"),
    [
        ({"batteryChargeStatus": 0}, 0),
        ({"batteryChargeStatus": 1}, 6),
        ({"batteryChargeStatus": 2}, 4),
        ({"batteryChargeStatus": 3}, 7),
        ({"batteryChargeStatus": 4}, 1),
        ({"chargeStatus": 1}, 6),
        ({"batteryChargeStatus": 2, "chargeStatus": 1}, 4),
    ],
)
def test_charge_status_mappings(raw_values, expected_charge_status):
    patch = mqtt.status_patch(raw_values)
    assert patch["charge"]["chargeStatus"] == expected_charge_status


def test_rear_defrost_tire_warnings_and_seat_levels():
    patch = mqtt.status_patch(
        {
            "rearDefrosterSwitch": 1,
            "lfPressureWarning": 2,
            "rfPressureWarning": 1,
            "driverSeatHeatStatus": 3,
            "driverSeatAirStatus": 0,
            "passengerSeatHeatStatus": 0,
            "passengerSeatAirStatus": 2,
            "leftBackSeatHeatStatus": 0,
            "leftBackSeatVentilateStatus": 0,
        }
    )
    assert patch["hvac"]["rearDefrostStatus"] == 1
    assert patch["tire"]["leftFront"]["status"] == 2
    assert patch["tire"]["rightFront"]["status"] == 1
    assert patch["seat"]["leftFront"]["mode"] == 1
    assert patch["seat"]["leftFront"]["level"] == 3
    assert patch["seat"]["rightFront"]["mode"] == 2
    assert patch["seat"]["rightFront"]["level"] == 2
    assert patch["seat"]["leftBack"]["mode"] == 0
    assert patch["seat"]["leftBack"]["level"] == 0


def test_connect_status_only_report_strips_timestamp():
    patch = mqtt.status_patch({"latestDate": "2026-12-20T12:00:00Z", "connectStatus": 1})
    assert patch == {"vehicleStatus": {"connectStatus": 1}}


def test_old_dated_report_is_ignored():
    current = {"lastUpdatedAt": 2000, "vehicleStatus": {"soc": 70}}
    assert (
        mqtt.apply_status_patch(current, {"lastUpdatedAt": 1000, "vehicleStatus": {"soc": 60}})
        == current
    )


def test_mqtt_status_updates_reconcile_against_older_and_newer_snapshots():
    tracker = mqtt.MqttStatusUpdates()
    tracker.record({"lastUpdatedAt": 2000, "vehicleStatus": {"soc": 85}})
    older = {"lastUpdatedAt": 1500, "vehicleStatus": {"soc": 80, "drvMileage": 300}}
    reconciled = tracker.reconcile(older)
    assert reconciled["vehicleStatus"] == {"soc": 85, "drvMileage": 300}
    assert reconciled["lastUpdatedAt"] == 2000

    newer = {"lastUpdatedAt": 2500, "vehicleStatus": {"soc": 88, "drvMileage": 310}}
    assert tracker.reconcile(newer) == newer


def test_broker_endpoint_rejects_non_8883_port():
    bad = _sample_config()
    bad["mqttConnectionInfos"][0]["clusterInfos"][0]["brokerPort"] = "1883"
    with pytest.raises(mqtt.MazdaMqttError, match="broker"):
        mqtt.broker_endpoint(bad)


def test_encrypted_service_payload_decrypts():
    key = "0123456789abcdef"
    req_id = "dev_12345"
    encoded = _encrypt_services_for_test(
        [{"success": True, "data": {"soc": 76, "rearDefrosterSwitch": 1}}], key, req_id
    )
    values = mqtt._params({"r": req_id, "sers": encoded}, key)
    assert values == {"soc": 76, "rearDefrosterSwitch": 1}


class _FakeWriter:
    def __init__(self, on_write):
        self.sent: list[bytes] = []
        self._on_write = on_write
        self.closed = False

    def write(self, data: bytes) -> None:
        self.sent.append(data)
        self._on_write(data)

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


def test_mqtt_connection_handshake_acks_qos1_skips_retained_and_delivers_push(monkeypatch):
    async def scenario():
        reader = asyncio.StreamReader()
        aes_key = "0123456789abcdef"
        received: list[tuple[str, dict[str, Any]]] = []
        pubacks: list[bytes] = []
        done = asyncio.Event()

        def on_client_write(packet: bytes) -> None:
            pkt_type = packet[0] >> 4
            if pkt_type == 1:  # CONNECT -> CONNACK
                reader.feed_data(b"\x20\x03\x00\x00\x00")
            elif pkt_type == 8:  # SUBSCRIBE -> SUBACK (3 topics: login_res + report + events)
                reader.feed_data(b"\x90\x06\x00\x01\x00\x01\x01\x01")
            elif pkt_type == 3:  # PUBLISH loginout/req -> send loginout/res + retained + live QoS1
                (
                    _,
                    _,
                    _,
                ) = packet[0], None, None
                # Parse client publish body (QoS 0, remaining length > 127 possible)
                pos = 1
                while packet[pos] & 0x80:
                    pos += 1
                pos += 1
                topic, body, _ = mqtt._parse_publish(packet[0], packet[pos:])
                assert topic == "$vdp/login-dev/loginout/req"
                req_id = body["r"]
                reader.feed_data(
                    _server_publish_packet(
                        "$vdp/login-dev/loginout/res",
                        {"r": req_id, "rs": [{"params": {"secretKey": aes_key}}]},
                    )
                )
                # Retained push must be ignored.
                retained_sers = _encrypt_services_for_test(
                    [{"data": {"soc": 11}}], aes_key, "ret_1"
                )
                reader.feed_data(
                    _server_publish_packet(
                        "$vdp/device-one/properties/report",
                        {"r": "ret_1", "sers": retained_sers},
                        qos=1,
                        retain=True,
                        packet_id=41,
                    )
                )
                # Live QoS 1 push must be decrypted, delivered and ACKed.
                live_sers = _encrypt_services_for_test(
                    [{"data": {"soc": 78, "rearDefrosterSwitch": 1}}], aes_key, "live_1"
                )
                reader.feed_data(
                    _server_publish_packet(
                        "$vdp/device-one/properties/report",
                        {"r": "live_1", "sers": live_sers},
                        qos=1,
                        retain=False,
                        packet_id=42,
                    )
                )
            elif pkt_type == 4:  # PUBACK
                pubacks.append(packet)

        writer = _FakeWriter(on_client_write)

        async def fake_open_connection(host, port, **kwargs):
            assert host == "broker.example"
            assert port == 8883
            return reader, writer

        monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)

        def on_notification(topic: str, patch: dict[str, Any]) -> None:
            received.append((topic, patch))
            done.set()

        conn = mqtt.MazdaMqttConnection(_sample_config(), "mqtt-pass", on_notification)
        await conn.async_connect()
        try:
            await asyncio.wait_for(done.wait(), timeout=2.0)
        finally:
            await conn.async_close()

        assert received == [
            (
                "$vdp/device-one/properties/report",
                {"vehicleStatus": {"soc": 78}, "hvac": {"rearDefrostStatus": 1}},
            )
        ]
        # Both QoS 1 messages (41 retained, 42 live) were acknowledged.
        acked_ids = [struct.unpack("!H", p[2:4])[0] for p in pubacks]
        assert acked_ids == [41, 42]

    asyncio.run(scenario())


def test_listen_updates_groups_shared_broker_and_routes_per_vehicle():
    async def scenario():
        created = []
        updates = []
        ready_called = []

        class FakeConnection:
            def __init__(self, config, password, on_notification):
                self.config = config
                self.password = password
                self.on_notification = on_notification
                self.closed = False
                created.append(self)

            async def async_connect(self):
                pass

            async def async_wait_disconnected(self):
                self.on_notification("$vdp/car-a/properties/report", {"vehicleStatus": {"soc": 55}})
                self.on_notification("$vdp/car-b/properties/report", {"vehicleStatus": {"soc": 66}})

            async def async_close(self):
                self.closed = True

        configs = {
            1: (_sample_config("car-a"), "pw1"),
            2: (_sample_config("car-b"), "pw2"),
        }
        with pytest.raises(mqtt.MazdaMqttError):
            await mqtt.listen_updates(
                configs,
                lambda vid, patch: updates.append((vid, patch)),
                lambda: ready_called.append(True),
                connection_factory=FakeConnection,
            )

        assert len(created) == 1
        assert created[0].closed is True
        assert ready_called == [True]
        assert updates == [
            (1, {"vehicleStatus": {"soc": 55}}),
            (2, {"vehicleStatus": {"soc": 66}}),
        ]

    asyncio.run(scenario())
