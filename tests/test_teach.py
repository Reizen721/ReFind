"""Teaching persistence, bounded-motion receipts and browser transport leases."""
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import threading
import time
from unittest.mock import Mock

import numpy as np
from PIL import Image
import pytest
from fastapi.testclient import TestClient

from refind.ble_serial import BleSerialController, FIRMWARE
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.teach import IPadBLEProxy, TeachConflict, TeachManager
from refind.web import create_app


def raw_status(**changes):
    state = dict(firmware=FIRMWARE, protocol_version=3, slow_step=True, step_timing=True, mode="STANDBY",
                 command="0", moving=False, ultrasonic_state="OK", distance_mm=420,
                 distance_cm=42.0, sonar_sequence=3, proximity_event=0, sample_age_ms=20,
                 speaker=False, connected=True, telemetry_age_s=0.0,
                 motion_epoch=0, view_ready=True, settle_ms=1000, settle_remaining_ms=0,
                 continuous_forward=True, cruise_id=0, cruise_state="IDLE")
    state.update(changes)
    return state


class MemorySource:
    def read(self):
        raise AssertionError("test cannot access a real camera")

    def close(self):
        pass


class FakeController(BleSerialController):
    transport = "bluetooth"
    generation = 1
    mode = "qtsteam"
    port = "fake QT2595"

    def __init__(self, settings=None):
        self.state = {**raw_status(), "online": True, "connected": True, "telemetry_age_s": .1}
        self.commands = []
        self.closed = False
        self.started = False
        self.step_sequence = 0

    def snapshot(self):
        return self.state.copy()

    poll = snapshot

    def command(self, char):
        self.commands.append(char)
        if char in "01234fblrG":
            self.state["motion_epoch"] = (self.state["motion_epoch"] + 1) & 0xFFFFFFFF
            self.state.update(view_ready=True, settle_remaining_ms=0)
        if char == "G":
            self.state.update(cruise_id=(self.state["cruise_id"] + 1) & 0xFFFFFFFF,
                              cruise_state="RUNNING", command="G", moving=True,
                              view_ready=False, settle_remaining_ms=1000)
        elif char == "0":
            self.state.update(command="0", moving=False)
            if self.state["cruise_state"] == "RUNNING":
                self.state["cruise_state"] = "STOPPED"
                self.state["cruise_event"] = {"id": self.state["cruise_id"], "state": "STOPPED",
                                              "received_mono": time.monotonic()}
        result = {"ok": True, "ack": f"ACK {char}", "done": f"DONE {char}", "detail": "fake completion",
                  "completed_mono": time.monotonic()}
        if char in "fblr":
            self.step_sequence += 1
            result["step"] = {"sequence": self.step_sequence, "total_us": 253000, "drive_us": 46000}
        return result

    def close(self):
        self.closed = True

    def start(self):
        self.started = True
        return self


@pytest.fixture
def taught(tmp_path):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                "model_key": "test-no-network", "ipad_token": "test-pair-token"}
    controller = FakeController()
    engine = Engine(settings, source=MemorySource(), actuator=controller)
    app = create_app(engine=engine)
    manager = app.state.teach
    manager._factory = FakeController
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    body = {"revision": 0, "active_table_id": "desk-1", "tables": [
        {"id": "desk-1", "name": "工作桌", "boundary": [[.1, .1], [.9, .1], [.8, .9]],
         "notes": "示意参考", "checkpoints": []},
        {"id": "desk-2", "name": "旁边桌", "boundary": [], "notes": "", "checkpoints": []}]}
    assert client.put("/api/teach/map", json=body).status_code == 200
    yield engine, controller, manager, client
    manager.close()
    engine.close()


def test_map_revision_atomic_persistence_and_no_pose(taught):
    engine, _, manager, client = taught
    state = client.get("/api/teach/map").json()
    assert state["revision"] == 1 and state["pose"] is None
    assert state["localization"] == "none" and not state["boundary_enforced"]
    assert list(engine.root.glob("teach-map.json.*.tmp")) == []
    persisted = json.loads(manager.path.read_text(encoding="utf-8"))
    assert persisted["tables"][0]["name"] == "工作桌"
    assert TeachManager(engine, controller_factory=FakeController).snapshot()["tables"] == state["tables"]
    values = {key: state[key] for key in ("revision", "active_table_id", "tables")}
    values["revision"] = 0
    assert client.put("/api/teach/map", json=values).status_code == 409
    values["revision"] = 1
    values["tables"][0]["boundary"][0] = [-.1, .1]
    assert client.put("/api/teach/map", json=values).status_code == 422
    assert client.get("/api/teach/map").json()["revision"] == 1


def test_checkpoint_is_frozen_image_with_manual_pose_only(taught):
    engine, _, manager, client = taught
    body = {"table_id": "desk-1", "label": "左边界参考", "kind": "boundary_reference", "expected_frame_id": 4}
    assert client.post("/api/teach/checkpoint", json=body).status_code == 409
    engine.latest = np.zeros((64, 96, 3), dtype=np.uint8)
    engine.frame_id, engine.stamp, engine.last_frame = 4, "2026-11-28T00:00:00+00:00", time.monotonic()
    engine.camera, engine.stable = {"online": True}, True
    result = client.post("/api/teach/checkpoint", json=body)
    assert result.status_code == 200, result.text
    point = result.json()["checkpoint"]
    assert point["pose"] is None and point["frame_id"] == 4
    assert (engine.root / "images" / point["image_url"].removeprefix("/media/")).is_file()
    reloaded = TeachManager(engine, controller_factory=FakeController).snapshot()
    assert reloaded["tables"][0]["checkpoints"][0] == point
    selected = client.post("/api/teach/select", json={"table_id": "desk-1", "checkpoint_id": point["id"]})
    assert selected.status_code == 200 and selected.json()["pose"] is None


@pytest.mark.parametrize("changes", [{"distance_mm": 149}, {"sample_age_ms": 351},
                                     {"ultrasonic_state": "NO_ECHO"}, {"telemetry_age_s": 4},
                                     {"firmware": "OUT13_PERIPHERALS_1"}, {"moving": True}])
def test_forward_requires_fresh_v2_sonar_and_stopped_state(taught, changes):
    _, controller, _, client = taught
    controller.state.update(changes)
    response = client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "forward"})
    assert response.status_code == 409
    assert controller.commands == []
    assert client.post("/api/teach/stop").status_code == 200
    assert controller.commands == ["0"]


def test_server_motion_uses_only_short_step_and_records_receipt(taught):
    _, controller, manager, client = taught
    for direction, command in (("forward", "f"), ("backward", "b"), ("left", "l"), ("right", "r")):
        manager._cooldown_until = 0
        result = client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": direction})
        assert result.status_code == 200 and result.json()["done"] == f"DONE {command}"
        assert result.json()["pose"] is None
    assert controller.commands == ["f", "b", "l", "r"]
    assert all(row["pose"] is None and row["position_known"] is False for row in manager.snapshot()["motion_log"])
    assert client.post("/api/teach/motion", json={"table_id": "desk-2", "direction": "forward"}).status_code == 409
    assert client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "1"}).status_code == 422


def test_stop_preempts_server_wait_without_manager_lock_deadlock(taught):
    _, controller, manager, _ = taught
    entered, stopped = threading.Event(), threading.Event()

    def command(char):
        if char == "f":
            entered.set()
            assert stopped.wait(1), "stop was blocked behind manager motion lock"
            return {"ok": False, "detail": "stopped"}
        stopped.set()
        return {"ok": True, "ack": "ACK 0"}

    controller.command = command
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(manager.motion, "forward", "desk-1")
        assert entered.wait(1)
        assert pool.submit(manager.stop).result(timeout=1)["ok"]
        assert not pending.result(timeout=1)["ok"]


def test_ipad_transport_lease_telemetry_and_single_use_completion(taught):
    engine, controller, manager, client = taught
    grant = client.post("/api/teach/transport", json={"owner": "ipad"}).json()
    lease = grant["lease_id"]
    assert controller.closed and isinstance(engine.actuator, IPadBLEProxy)
    assert not engine.actuator.snapshot()["online"]
    telemetry = {"lease_id": lease, "state": raw_status()}
    assert client.post("/api/teach/telemetry", json=telemetry).status_code == 200
    request = {"table_id": "desk-1", "direction": "forward"}
    permit = client.post("/api/teach/motion", json=request).json()
    assert permit["external_command"] == "f" and permit["lease_id"] == lease
    assert controller.commands == []
    assert client.post("/api/teach/motion", json=request).status_code == 409
    receipt = {"permit_id": permit["permit_id"], "lease_id": lease, "ack": "ACK f", "done": "DONE f",
               "step": {"sequence": 1, "total_us": 253000, "drive_us": 46000}}
    assert client.post("/api/teach/ack", json=receipt).json()["ok"]
    assert client.post("/api/teach/ack", json=receipt).status_code == 409
    reclaim = client.post("/api/teach/transport", json={"owner": "server"})
    assert reclaim.status_code == 200 and isinstance(engine.actuator, FakeController) and engine.actuator.started
    assert client.post("/api/teach/telemetry", json=telemetry).status_code == 409


@pytest.mark.parametrize("change", [{"firmware": "OUT13_PERIPHERALS_1"}, {"pose": [1, 2, 3]},
                                   {"telemetry_age_s": 3.6}, {"distance_cm": 500}, {"moving": "false"}])
def test_ipad_telemetry_cannot_fabricate_schema_or_position(taught, change):
    _, _, _, client = taught
    lease = client.post("/api/teach/transport", json={"owner": "ipad"}).json()["lease_id"]
    assert client.post("/api/teach/telemetry", json={"lease_id": lease, "state": raw_status(**change)}).status_code == 422


@pytest.mark.parametrize("missing", ["connected", "telemetry_age_s"])
def test_ipad_telemetry_requires_native_connection_and_original_age(taught, missing):
    _, _, _, client = taught
    lease = client.post("/api/teach/transport", json={"owner": "ipad"}).json()["lease_id"]
    state = raw_status()
    state.pop(missing)
    response = client.post("/api/teach/telemetry", json={"lease_id": lease, "state": state})
    assert response.status_code == 422 and "缓存" in response.json()["detail"]


def test_external_permit_expiry_mismatched_done_and_stop_cancellation(taught):
    _, _, manager, client = taught
    lease = client.post("/api/teach/transport", json={"owner": "ipad"}).json()["lease_id"]
    client.post("/api/teach/telemetry", json={"lease_id": lease, "state": raw_status()})
    permit = client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "left"}).json()
    manager._permits[permit["permit_id"]]["deadline"] = time.monotonic() - 1
    receipt = {"permit_id": permit["permit_id"], "lease_id": lease, "ack": "ACK l", "done": "DONE l"}
    assert client.post("/api/teach/ack", json=receipt).status_code == 409
    permit = client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "left"}).json()
    receipt.update(permit_id=permit["permit_id"], done="DONE r")
    assert client.post("/api/teach/ack", json=receipt).status_code == 409
    manager._cooldown_until = 0
    permit = client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "right"}).json()
    stop = client.post("/api/teach/stop").json()
    assert stop["external_command"] == "0"
    receipt.update(permit_id=permit["permit_id"], ack="ACK r", done="DONE r")
    assert client.post("/api/teach/ack", json=receipt).status_code == 409


def test_assist_upload_decode_confirmation_and_single_observation(taught):
    engine, controller, manager, client = taught
    engine.assist_observe = Mock(return_value={"observation_id": "once", "centered": True, "status": "visible"})
    engine.assist_step_valid = Mock(side_effect=[{"ok": True, "command": "f"}, {"ok": False, "detail": "consumed"}])
    photo = BytesIO()
    Image.new("RGB", (40, 30), (255, 0, 0)).save(photo, "JPEG")
    result = client.post("/api/assist/observe", data={"table_id": "desk-1", "text": "红杯子"},
                         files={"photo": ("target.jpg", photo.getvalue(), "image/jpeg")})
    assert result.status_code == 200, result.text
    args = engine.assist_observe.call_args.args
    assert args[0] == "红杯子" and args[1].shape == (30, 40, 3)
    assert args[1][0, 0, 2] > 240 and args[1][0, 0, 0] < 10
    body = {"table_id": "desk-1", "observation_id": "once"}
    for confirmation in (None, False, 1):
        invalid = body if confirmation is None else {**body, "operator_confirmed": confirmation}
        assert client.post("/api/assist/step", json=invalid).status_code == 422
    engine.assist_step_valid.assert_not_called()
    assert client.post("/api/assist/step", json={**body, "operator_confirmed": True}).status_code == 200
    assert controller.commands == ["f"]
    manager._cooldown_until = 0
    assert client.post("/api/assist/step", json={**body, "operator_confirmed": True}).status_code == 409
    assert client.post("/api/assist/observe", data={"table_id": "desk-1"}).status_code == 422
    assert client.post("/api/assist/observe", data={"table_id": "desk-1", "text": "目标"},
                       files={"photo": ("bad.jpg", b"invalid", "image/jpeg")}).status_code == 422


def test_teach_routes_require_local_or_paired_same_origin(taught):
    engine, controller, _, desktop = taught
    tablet = TestClient(desktop.app, base_url="http://192.168.0.10:8765", client=("192.168.0.11", 50000))
    headers = {"x-refind-ipad": "1"}
    assert tablet.get("/api/teach/map", headers=headers).status_code == 401
    assert tablet.post("/api/ipad/pair", json={"token": engine.s["ipad_token"]}, headers=headers).status_code == 200
    assert tablet.get("/api/teach/map", headers=headers).status_code == 200
    assert tablet.post("/api/teach/stop").status_code == 403
    assert tablet.post("/api/teach/stop", headers={**headers, "Origin": "https://example.com"}).status_code == 403
    assert desktop.post("/api/teach/stop", headers={"Origin": "https://example.com"}).status_code == 403
    assert tablet.post("/api/teach/stop", headers=headers).status_code == 200
    assert controller.commands == ["0"]


def test_simulator_cannot_create_a_bluetooth_lease_and_close_is_optional(tmp_path):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api"}
    engine = Engine(settings, source=MemorySource())
    original = engine.actuator
    app = create_app(engine=engine)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    response = client.post("/api/teach/transport", json={"owner": "ipad"})
    assert response.status_code == 409 and engine.actuator is original
    app.state.teach.close()
    engine.close()


def test_ipad_status_expires_and_emergency_stop_still_gets_permission(taught):
    engine, _, _, client = taught
    lease = client.post("/api/teach/transport", json={"owner": "ipad"}).json()["lease_id"]
    client.post("/api/teach/telemetry", json={"lease_id": lease, "state": raw_status()})
    engine.actuator._received -= 4
    assert not engine.actuator.snapshot()["online"]
    assert client.post("/api/teach/motion", json={"table_id": "desk-1", "direction": "forward"}).status_code == 409
    stop = client.post("/api/teach/stop")
    assert stop.status_code == 200 and stop.json()["external_command"] == "0"


def test_paused_bluetooth_boot_never_starts_controller_until_explicit_resume(tmp_path):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                "model_key": "test-only", "bluetooth_paused": True}
    original = FakeController()
    engine = Engine(settings, source=MemorySource(), actuator=original)
    app = create_app(engine=engine)
    app.state.teach._factory = FakeController
    assert original.closed and not original.started and original.commands == []
    assert isinstance(engine.actuator, IPadBLEProxy)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/teach/map").json()["transport"]["owner"] == "ipad"
        assert not original.started and original.commands == []
        result = client.post("/api/teach/transport", json={"owner": "server"})
        assert result.status_code == 200 and result.json()["owner"] == "server"
        assert isinstance(engine.actuator, FakeController) and engine.actuator.started
