"""BLE web controls with a real adapter type and no hardware/network I/O."""
import time
from unittest.mock import Mock

from fastapi.testclient import TestClient
import pytest

from refind.ble_serial import BleSerialController, FIRMWARE
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.web import create_app


@pytest.fixture
def ble_app(tmp_path):
    settings = {
        **DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
        "actuator": "qtsteam", "qtsteam_port": "BLE QT2595", "hardware_transport": "ble",
        "model_key": "", "ipad_token": "test-ipad-pairing-token",
    }
    scanner = Mock(side_effect=AssertionError("test attempted BLE discovery"))
    client_factory = Mock(side_effect=AssertionError("test attempted BLE connection"))
    controller = BleSerialController(settings, scanner=scanner, client_factory=client_factory)
    controller.command = Mock(return_value={"ok": True, "code": "ok", "detail": "ACK confirmed"})
    state = {
        "online": True, "connected": True, "lock_state": "ARMED", "firmware": FIRMWARE,
        "peripherals_ready": True, "feedback_state": "STANDBY", "speaker": False,
        "ultrasonic_state": "OK", "distance_cm": 42.0, "sonar_sequence": 12,
        "telemetry_age_s": .1, "detail": "fake BLE feedback",
        "motion_epoch": 0, "view_ready": True, "settle_ms": 1000, "settle_remaining_ms": 0,
        "continuous_forward": True, "cruise_id": 0, "cruise_state": "IDLE",
    }
    controller.snapshot = Mock(side_effect=lambda: state.copy())
    source = Mock()
    engine = Engine(settings, source=source, actuator=controller)
    # TestClient is deliberately used without a lifespan context. HTTP routing
    # is tested independently of capture, inference, and BLE worker startup.
    client = TestClient(create_app(engine=engine), base_url="http://127.0.0.1:8765")
    yield client, engine, controller, state
    controller.snapshot = lambda: {"connected": False}
    engine.close()
    scanner.assert_not_called()
    client_factory.assert_not_called()
    source.read.assert_not_called()


def test_ble_status_exposes_telemetry_and_stale_connection_can_stop(ble_app):
    client, _, _, state = ble_app
    response = client.get("/api/bluetooth/status")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["ready"] and data["can_stop"] and data["peripherals_ready"]
    assert data["firmware"] == FIRMWARE and data["distance_cm"] == 42.0
    assert data["sonar_sequence"] == 12 and data["transport"] == "bluetooth"
    state.update(online=False, peripherals_ready=False, lock_state=None)
    data = client.get("/api/bluetooth/status").json()
    assert not data["ready"] and data["can_stop"]


def test_ble_direction_mapping_and_motion_invalidation(ble_app):
    client, engine, controller, _ = ble_app
    for direction, digit in (("forward", "1"), ("backward", "2"), ("left", "3"), ("right", "4")):
        engine.current = {"observations": []}
        engine.pending_move = {"confirmation_id": "old"}
        engine.stable = True
        scene = engine.scene
        response = client.post("/api/bluetooth/move", json={"direction": direction})
        assert response.status_code == 200 and response.json()["ok"]
        controller.command.assert_called_with(digit)
        assert engine.current is None and engine.pending_move is None
        assert not engine.stable and engine.scene == scene + 1
    assert client.post("/api/bluetooth/stop").status_code == 200
    controller.command.assert_called_with("0")


def test_ble_controls_reject_remote_and_cross_origin_requests(ble_app):
    client, engine, controller, _ = ble_app
    tablet = TestClient(create_app(engine=engine), base_url="http://192.168.0.10:8765",
                        client=("192.168.0.11", 53000))
    assert tablet.get("/bluetooth").status_code == 403
    assert tablet.get("/api/bluetooth/status").status_code == 403
    for endpoint, body in (("move", {"direction": "forward"}), ("stop", None),
                           ("peripheral", {"command": "F"})):
        assert tablet.post("/api/bluetooth/" + endpoint, json=body).status_code == 403
        assert client.post("/api/bluetooth/" + endpoint, json=body,
                           headers={"Origin": "https://example.com"}).status_code == 403
    controller.command.assert_not_called()


def test_ble_fixed_command_schema_rejects_arbitrary_inputs(ble_app):
    client, _, controller, _ = ble_app
    for body in ({"direction": "1"}, {"direction": "F"}, {"direction": "forward", "duration_ms": 999},
                 {"direction": 1}, {"command": "1"}):
        assert client.post("/api/bluetooth/move", json=body).status_code == 422
    for body in ({"command": "1"}, {"command": "f"}, {"command": "T", "duration_ms": 999},
                 {"command": "F\n1"}):
        assert client.post("/api/bluetooth/peripheral", json=body).status_code == 422
    controller.command.assert_not_called()


def test_ble_peripherals_use_firmware_commands_and_preserve_receipt_failure(ble_app):
    client, engine, controller, _ = ble_app
    for char in "YWFMT":
        before = time.monotonic()
        response = client.post("/api/bluetooth/peripheral", json={"command": char})
        assert response.status_code == 200 and response.json()["ok"]
        controller.command.assert_called_with(char)
        if char in "YWF":
            assert engine.indicator_mode == char
            assert engine.indicator_until >= before + 9
    engine.indicator_mode = "Y"
    controller.command.return_value = {"ok": False, "code": "timeout", "detail": "unknown result"}
    response = client.post("/api/bluetooth/peripheral", json={"command": "F"})
    assert response.status_code == 409 and response.json()["code"] == "timeout"
    assert engine.indicator_mode == "Y"
    assert client.post("/api/bluetooth/move", json={"direction": "forward"}).status_code == 409
    assert client.post("/api/bluetooth/stop").status_code == 409
