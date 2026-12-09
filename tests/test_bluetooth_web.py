from unittest.mock import Mock

from fastapi.testclient import TestClient

from refind.config import DEFAULTS
from refind.engine import Engine
from refind.qtsteam_feedback import QtSteamFeedback
from refind.web import create_app


def bluetooth_app(tmp_path, transport):
    settings = {
        **DEFAULTS,
        "data_dir": str(tmp_path),
        "source": "http",
        "model_mode": "api",
        "actuator": "qtsteam",
        "qtsteam_port": "COM11",
        "hardware_port": "COM11",
        "hardware_baud": 9600,
        "hardware_transport": transport,
        "ipad_token": "test-ipad-pairing-token",
    }
    controller = QtSteamFeedback(settings, factory=Mock(side_effect=AssertionError("test used a real port")))
    engine = Engine(settings, actuator=controller)
    engine.device = {"online": True, "lock_state": "LOCKED", "distance_cm": 33.2, "ultrasonic_state": "OK"}
    return create_app(engine=engine), engine


def test_bluetooth_status_requires_transport_and_calibration(tmp_path):
    for transport in ("usb", "bluetooth"):
        app, engine = bluetooth_app(tmp_path, transport)
        client = TestClient(app, base_url="http://127.0.0.1:8765")
        assert client.get("/?view=bluetooth", follow_redirects=False).headers["location"] == "/bluetooth"
        assert client.get("/bluetooth").headers["x-frame-options"] == "DENY"
        state = client.get("/api/bluetooth/status").json()
        assert state["online"] and state["distance_cm"] == 33.2 and not state["ready"]
        assert state["can_stop"] == (transport == "bluetooth")
        engine.device["lock_state"] = "ARMED"
        assert client.get("/api/bluetooth/status").json()["ready"] == (transport == "bluetooth")
        if transport == "usb":
            assert client.post("/api/bluetooth/move", json={"direction": "forward"}).status_code == 409
            assert client.post("/api/bluetooth/stop").status_code == 409


def test_bluetooth_motion_is_local_and_uses_fixed_command_schema(tmp_path):
    app, engine = bluetooth_app(tmp_path, "bluetooth")
    engine.actuator.manual_move = Mock(return_value={"ok": True, "detail": "短时点动完成"})
    engine.actuator.manual_stop = Mock(return_value={"ok": True, "detail": "已收到停车回执"})
    desktop = TestClient(app, base_url="http://127.0.0.1:8765")
    tablet = TestClient(app, base_url="http://192.168.0.10:8765", client=("192.168.0.11", 53000))
    command = {"direction": "left"}
    assert tablet.get("/bluetooth").status_code == 403
    assert tablet.post("/api/bluetooth/move", json=command).status_code == 403
    assert desktop.post("/api/bluetooth/move", json=command,
                        headers={"Origin": "https://example.com"}).status_code == 403
    assert desktop.post("/api/bluetooth/move", json={**command, "duration_ms": 500}).status_code == 422
    engine.actuator.manual_move.assert_not_called()
    assert desktop.post("/api/bluetooth/move", json=command).json()["ok"]
    engine.actuator.manual_move.assert_called_once_with("left")
    assert desktop.post("/api/bluetooth/stop").json()["ok"]
    engine.actuator.manual_stop.assert_called_once_with()
