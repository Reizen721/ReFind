"""Per-table geometry math and human-only turn recording; never opens BLE."""
from copy import deepcopy
import math
from types import SimpleNamespace
import threading
import time
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from refind.ble_serial import FIRMWARE, TURN_SCALE
from refind.teach import TeachConflict
from refind.turn_api import add_routes
from refind.turn_geometry import TurnGeometry


class Controller:
    generation = 7

    def __init__(self):
        self.state = {"firmware": FIRMWARE, "protocol_version": 3, "slow_step": True,
                      "step_timing": True, "online": True, "connected": True,
                      "telemetry_age_s": .1, "moving": False}
        self.commands = []

    def snapshot(self):
        return deepcopy(self.state)

    def command(self, command):
        self.commands.append(command)
        raise AssertionError("turn recording must not submit wheel commands")


class Manager:
    def cancel_autonomy(self, reason):
        return False

    def __init__(self):
        self._lock = threading.RLock()
        self._motion_lock = threading.Lock()
        self._owner = "server"
        self._lease_id = None
        self._permits = {}
        self._events = []
        self._calibration_job = None
        self._closed = False
        self.engine = SimpleNamespace(actuator=Controller())
        self._map = {"revision": 1, "active_table_id": "desk-a", "tables": [
            {"id": "desk-a"}, {"id": "desk-b"}]}

    def table_data(self, table_id):
        with self._lock:
            table = next((value for value in self._map["tables"] if value["id"] == table_id), None)
            if table is None:
                raise ValueError("桌子不存在")
            return deepcopy(table)

    def set_table_addon(self, table_id, key, value):
        with self._lock:
            assert key in {"geometry", "turn_calibration"}
            assert value["table_id"] == table_id
            table = next(value for value in self._map["tables"] if value["id"] == table_id)
            table[key] = deepcopy(value)
            self._map["revision"] += 1
            return deepcopy(table)

    def speed(self, table_id="desk-a", **changes):
        table = next(row for row in self._map["tables"] if row["id"] == table_id)
        table["calibration"] = {"id": uuid4().hex, "table_id": table_id,
                                "firmware": FIRMWARE, "protocol": 3,
                                "source": "ultrasonic_rolling_estimate", "mean_step_mm": 10.0,
                                "effective_speed_mm_s": 40.0, "wheel_diameter_mm": 70, **changes}

    def event(self, command="l", sequence=None, **changes):
        if sequence is None:
            sequence = len(self._events) + 1
        value = {"id": uuid4().hex, "at": "2026-11-28T08:00:00+00:00", "owner": self._owner,
                 "table_id": "desk-a", "command": command, "outcome": "completed",
                 "step": {"sequence": sequence, "total_us": 250000, "drive_us": 46000}, **changes}
        self._events.append(value)
        return value


@pytest.fixture
def recording():
    manager = Manager()
    service = TurnGeometry(manager, watch=False)
    yield manager, service
    service.close()
    assert manager.engine.actuator.commands == []


@pytest.mark.parametrize("old_firmware", ["OUT13_PERIPHERALS_3", "OUT13_PERIPHERALS_4", "OUT13_PERIPHERALS_5", "OUT13_PERIPHERALS_9", "OUT13_PERIPHERALS_10"])
def test_old_short_step_calibration_is_not_reused(recording, old_firmware):
    manager, service = recording
    manager.speed(firmware=old_firmware)
    assert service.geometry("desk-a")["derived"]["mean_step_mm"] is None
    manager.speed()
    session = service.start("desk-a", "left", True)
    manager.event("l")
    manager.event("l")
    assert service.status(session["session_id"])["can_confirm"]
    result = service.confirm(session["session_id"], 40, "人工量角参考")
    assert result["calibration"]["firmware"] == FIRMWARE
    manager._map["tables"][0]["turn_calibration"]["left"]["firmware"] = old_firmware
    assert not service.geometry("desk-a")["turn_calibration"]["left"]["valid_for_current_configuration"]


def test_known_geometry_defaults_do_not_invent_motion_calibration(recording):
    manager, service = recording
    before = deepcopy(manager._map)
    result = service.geometry("desk-a")
    assert result["geometry"] == {"table_id": "desk-a", "wheel_diameter_mm": 70.0,
        "track_width_mm": 153.0, "source": "user_provided_dimensions", "stored": False, "calibrated": False}
    assert result["derived"]["wheel_angular_speed_rad_s"] is None
    assert result["derived"]["kinematic_turn_deg_per_step"] == {"left": None, "right": None}
    assert manager._map == before


def test_rolling_geometry_and_turn_suggestion_are_estimates_per_map(recording):
    manager, service = recording
    manager.speed()
    result = service.geometry("desk-a")
    derived = result["derived"]
    assert derived["wheel_angular_speed_rad_s"] == pytest.approx(40 / 35)
    assert derived["wheel_rpm"] == pytest.approx(40 / 35 * 60 / (2 * math.pi))
    assert derived["wheel_angle_per_step_rad"] == pytest.approx(10 / 35)
    expected = math.degrees(2 * 10 * TURN_SCALE / 153)
    assert derived["kinematic_turn_deg_per_step"] == pytest.approx({"left": expected, "right": -expected})
    assert derived["turn_source"] == "kinematic_estimate"
    assert result["suggestions"]["left"]["suggested_steps"] == 23
    assert not result["suggestions"]["left"]["auto_execute"]
    assert service.geometry("desk-b")["derived"]["mean_step_mm"] is None
    manager._map["tables"][1]["calibration"] = manager.table_data("desk-a")["calibration"]
    assert service.geometry("desk-b")["derived"]["mean_step_mm"] is None


def test_put_geometry_is_table_local_and_width_may_be_explicitly_unknown(recording):
    manager, service = recording
    manager.speed()
    service.set_geometry("desk-a", 80, None)
    result = service.geometry("desk-a")
    assert result["geometry"]["stored"]
    assert result["derived"]["wheel_angular_speed_rad_s"] is None
    assert result["derived"]["speed_calibration_status"] == "configuration_mismatch"
    manager.speed(wheel_diameter_mm=80)
    assert service.geometry("desk-a")["derived"]["wheel_angular_speed_rad_s"] == 1
    assert result["derived"]["kinematic_turn_deg_per_step"]["left"] is None
    assert service.geometry("desk-b")["geometry"]["track_width_mm"] == 153
    for value in (True, "70", float("nan"), 0):
        with pytest.raises(ValueError):
            service.set_geometry("desk-a", value, 153)


def test_manual_confirmation_needs_two_new_same_direction_successes(recording):
    manager, service = recording
    manager.event(sequence=1)  # old movement cannot enter the new session
    session = service.start("desk-a", "left", True)
    assert session["count"] == 0 and not session["can_confirm"]
    manager.event(sequence=2, outcome="started")
    manager.event(sequence=2)
    assert service.status(session["session_id"])["count"] == 1
    with pytest.raises(TeachConflict):
        service.confirm(session["session_id"], 30, "量角器实测")
    manager.event(sequence=3, step={"sequence": 3, "total_us": 350000, "drive_us": 46000})
    state = service.status(session["session_id"])
    assert state["phase"] == "ready_for_measurement" and state["count"] == 2
    assert service.status(session["session_id"])["count"] == 2
    result = service.confirm(session["session_id"], 30, "对齐量角器后人工读取累计 30 度")
    measured = result["calibration"]
    assert result["phase"] == "completed"
    assert measured["source"] == "user_measured" and not measured["sensor_confirmed"]
    assert measured["mean_deg_per_step"] == 15 and measured["effective_deg_s"] == 50
    assert len(set(measured["event_ids"])) == 2
    assert service.geometry("desk-a")["suggestions"]["left"]["suggested_steps"] == 6
    assert service.geometry("desk-a")["suggestions"]["left"]["source"] == "user_measured"
    assert service.geometry("desk-b")["turn_calibration"]["left"] is None
    with pytest.raises(TeachConflict):
        service.confirm(session["session_id"], 30, "重复提交")


@pytest.mark.parametrize("command,outcome", [("0", "completed"), ("1", "started"), ("4", "completed"),
    ("f", "permit_issued"), ("b", "completed"), ("r", "started"), ("manual_override", "manual_override")])
def test_stop_mixed_directions_full_speed_and_override_invalidate(recording, command, outcome):
    manager, service = recording
    session = service.start("desk-a", "left", True)
    manager.event(command=command, outcome=outcome)
    result = service.status(session["session_id"])
    assert result["phase"] == "invalidated" and not result["can_confirm"]


@pytest.mark.parametrize("change", ["disconnect", "generation", "owner", "active", "revision", "calibration"])
def test_recording_invalidates_on_changed_context(recording, change):
    manager, service = recording
    session = service.start("desk-a", "right", True)
    if change == "disconnect": manager.engine.actuator.state["online"] = False
    if change == "generation": manager.engine.actuator.generation += 1
    if change == "owner": manager._owner = "ipad"
    if change == "active": manager._map["active_table_id"] = "desk-b"
    if change == "revision": manager._map["revision"] += 1
    if change == "calibration": manager.speed()
    assert service.status(session["session_id"])["phase"] == "invalidated"


@pytest.mark.parametrize("bad", ["missing", "duplicate", "failed", "foreign", "event_id"])
def test_untrustworthy_completion_is_never_counted_as_turn_measurement(recording, bad):
    manager, service = recording
    session = service.start("desk-a", "left", True)
    first = manager.event(sequence=1)
    if bad == "missing": first.pop("step")
    if bad == "failed": first["outcome"] = "failed"
    if bad == "foreign": first["table_id"] = "desk-b"
    if bad == "duplicate": manager.event(sequence=1)
    if bad == "event_id": manager.event(sequence=2, id=first["id"])
    assert service.status(session["session_id"])["phase"] == "invalidated"


def test_cancel_records_no_measurement_and_zero_observed_angle_is_honest(recording):
    manager, service = recording
    cancelled = service.start("desk-a", "left", True)
    assert service.cancel(cancelled["session_id"])["phase"] == "cancelled"
    session = service.start("desk-a", "right", True)
    manager.event("r", 1); manager.event("r", 2)
    result = service.confirm(session["session_id"], 0, "人工观察车体未转动，可能打滑")
    assert result["calibration"]["mean_deg_per_step"] == 0
    assert service.geometry("desk-a")["suggestions"]["right"] is None


def test_read_only_watchdog_latches_disconnect_before_reconnection():
    manager = Manager()
    service = TurnGeometry(manager)
    try:
        session = service.start("desk-a", "left", True)
        manager.engine.actuator.state["online"] = False
        deadline = time.monotonic() + 1
        while service._sessions[session["session_id"]].phase != "invalidated" and time.monotonic() < deadline:
            time.sleep(.02)
        manager.engine.actuator.state["online"] = True
        assert service.status(session["session_id"])["phase"] == "invalidated"
        assert manager.engine.actuator.commands == []
    finally:
        service.close()


def test_routes_auth_strict_inputs_and_human_measurement(recording):
    manager, service = recording
    app = FastAPI()
    add_routes(app, manager, service=service)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    assert client.get("/api/teach/geometry", params={"table_id": "desk-a"}).status_code == 200
    assert client.put("/api/teach/geometry", json={"table_id": "desk-a", "wheel_diameter_mm": True,
        "track_width_mm": 153}).status_code == 422
    assert client.put("/api/teach/geometry", json={"table_id": "desk-a", "wheel_diameter_mm": 70,
        "track_width_mm": 153, "source": "sensor_confirmed"}).status_code == 422
    assert client.post("/api/teach/turn/start", json={"table_id": "desk-a", "direction": "left",
        "operator_confirmed": False}).status_code == 422
    result = client.post("/api/teach/turn/start", json={"table_id": "desk-a", "direction": "left",
        "operator_confirmed": True})
    assert result.status_code == 200
    session_id = result.json()["session_id"]
    manager.event(sequence=1); manager.event(sequence=2)
    assert client.get("/api/teach/turn/status", params={"session_id": session_id}).json()["count"] == 2
    assert client.post("/api/teach/turn/confirm", json={"session_id": session_id,
        "measured_angle_deg": True, "measurement_note": "量角器"}).status_code == 422
    assert client.post("/api/teach/turn/confirm", json={"session_id": session_id,
        "measured_angle_deg": 20, "measurement_note": "人工对齐量角器"}).json()["phase"] == "completed"
    remote = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.168.202.11", 55000))
    assert remote.get("/api/teach/geometry", params={"table_id": "desk-a"}).status_code == 403


def test_real_teach_manager_persists_trusted_addons_and_rejects_cross_map_copy(tmp_path):
    from refind.config import DEFAULTS
    from refind.engine import Engine
    from refind.teach import TeachManager

    class NoCamera:
        def read(self):
            raise AssertionError("camera must not be read")

        def close(self):
            pass

    controller = Controller()
    engine = Engine({**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                     "model_key": "test-no-network"}, source=NoCamera(), actuator=controller)
    manager = TeachManager(engine)
    service = TurnGeometry(manager, watch=False)
    try:
        manager.put_map({"revision": 0, "active_table_id": "desk-a", "tables": [
            {"id": "desk-a", "name": "桌 A", "checkpoints": []},
            {"id": "desk-b", "name": "桌 B", "checkpoints": []}]})
        service.set_geometry("desk-a", 70, 153)
        session = service.start("desk-a", "left", True)
        for sequence in (1, 2):
            manager._log(command="l", table_id="desk-a", outcome="completed", ack="ACK l", done="DONE l",
                         step={"sequence": sequence, "total_us": 250000, "drive_us": 46000})
        measured = service.confirm(session["session_id"], 20, "人工量角器对齐后的累计读数")["calibration"]
        reloaded = TeachManager(engine)
        assert reloaded.table_data("desk-a")["turn_calibration"]["left"]["id"] == measured["id"]
        assert reloaded.table_data("desk-a")["geometry"]["track_width_mm"] == 153
        assert "turn_calibration" not in reloaded.table_data("desk-b")
        copied = manager.snapshot()
        copied["tables"][1]["turn_calibration"] = copied["tables"][0]["turn_calibration"]
        with pytest.raises(ValueError, match="不能由客户端修改或复制"):
            manager.put_map({key: copied[key] for key in ("revision", "active_table_id", "tables")})
        assert controller.commands == []
    finally:
        service.close()
        manager.close()
        engine.close()
