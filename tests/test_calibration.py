"""Speed calibration uses simulated range samples and firmware timing only."""
import json
import math
import threading
import time

import pytest
from fastapi.testclient import TestClient

from refind.ble_serial import validate_step_timing
from refind.calibration import (CalibrationError, CalibrationJob, build_record,
                                build_result, summarize_window)
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.teach import TeachManager
from refind.web import create_app
from test_teach import FakeController, MemorySource, raw_status


class RangeController(FakeController):
    def __init__(self, settings=None):
        super().__init__(settings)
        self.guard = threading.RLock()
        self.distance = 800
        self.state.update(distance_mm=800, distance_cm=80.0, telemetry_source_mono=time.monotonic())
        self.shutdown = threading.Event()
        self.pump = threading.Thread(target=self._pump, daemon=True)
        self.pump.start()

    def _pump(self):
        while not self.shutdown.wait(.02):
            with self.guard:
                self.state.update(distance_mm=self.distance, distance_cm=self.distance / 10,
                                  telemetry_source_mono=time.monotonic(), telemetry_age_s=0)
                self.state["sonar_sequence"] += 1

    def snapshot(self):
        with self.guard:
            return self.state.copy()

    def command(self, char):
        with self.guard:
            result = super().command(char)
            if char == "f":
                self.distance -= self.step_sequence * 10
                result["step"] = {"sequence": self.step_sequence,
                                  "total_us": 200000 + self.step_sequence * 50000,
                                  "drive_us": 40000 + self.step_sequence * 10000}
        # A host delay is deliberately separate from firmware timing.
        if char == "f":
            threading.Event().wait(.015)
            result["completed_mono"] = time.monotonic()
        return result

    def close(self):
        self.shutdown.set()
        self.pump.join(timeout=1)
        super().close()


@pytest.fixture
def calibration_app(tmp_path):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                "model_key": "test-no-network", "ipad_token": "test-pair-token"}
    controller = RangeController()
    engine = Engine(settings, source=MemorySource(), actuator=controller)
    app = create_app(engine=engine)
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    manager = app.state.teach
    manager._factory = RangeController
    manager.put_map({"revision": 0, "active_table_id": "desk-a", "tables": [
        {"id": "desk-a", "name": "A", "boundary": [], "checkpoints": []},
        {"id": "desk-b", "name": "B", "boundary": [], "checkpoints": []}]})
    yield engine, controller, manager, client
    manager.close()
    engine.close()


def wait_job(manager, session_id, timeout=6, heartbeat=True):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = manager.calibration_status(session_id) if heartbeat else manager._job(session_id).snapshot()
        if state["phase"] in CalibrationJob.TERMINAL:
            return state
        threading.Event().wait(.02)
    pytest.fail(f"fake calibration timed out: {state}")


def test_complete_repeated_calibration_weighted_speed_and_map_binding(calibration_app):
    engine, controller, manager, client = calibration_app
    response = client.post("/api/teach/calibration/start", json={
        "table_id": "desk-a", "repetitions": 3, "samples": 3, "operator_confirmed": True})
    assert response.status_code == 200, response.text
    state = wait_job(manager, response.json()["session_id"])
    assert state["phase"] == "completed", state
    result = state["result"]
    assert result["table_id"] == "desk-a" and result["source"] == "ultrasonic_rolling_estimate"
    assert result["mean_step_mm"] == pytest.approx(20)
    assert result["effective_speed_mm_s"] == pytest.approx(60 / .9)
    assert result["drive_speed_mm_s"] == pytest.approx(60 / .18)
    assert result["wheel_angular_speed_rad_s"] == pytest.approx((60 / .9) / 35)
    assert result["wheel_rpm"] == pytest.approx(result["wheel_angular_speed_rad_s"] * 60 / math.tau)
    assert result["wheel_angle_per_step_rad"] == pytest.approx(20 / 35)
    assert not result["encoder_measured"] and result["wheel_diameter_mm"] == 70
    assert result["counts"] == {"repetitions": 3, "before_samples": 9, "after_samples": 9}
    sequences = [s["sonar_sequence"] for r in result["records"] for window in (r["before"], r["after"])
                 for s in window["samples"]]
    assert len(sequences) == len(set(sequences)) == 18
    assert all(sample["source_mono"] > record["completed_mono"] + .35
               for record in result["records"] for sample in record["after"]["samples"])
    assert controller.commands.count("f") == 3
    assert manager.table_data("desk-a")["calibration"]["id"] == result["id"]
    assert "calibration" not in manager.table_data("desk-b")
    loaded = TeachManager(engine, controller_factory=RangeController)
    assert loaded.table_data("desk-a")["calibration"] == result
    state = manager.snapshot()
    editable = {key: state[key] for key in ("revision", "active_table_id", "tables")}
    editable["tables"][0]["name"] = "重命名 A"
    assert client.put("/api/teach/map", json=editable).status_code == 200
    assert manager.table_data("desk-a")["calibration"] == result
    editable = {key: manager.snapshot()[key] for key in ("revision", "active_table_id", "tables")}
    editable["tables"][1]["calibration"] = result
    assert client.put("/api/teach/map", json=editable).status_code == 422
    manager._cooldown_until = 0
    estimate = manager.motion("forward", "desk-a")
    assert estimate["calibration_id"] == result["id"] and estimate["estimated_distance_mm"] > 0
    event = manager._events[-1]
    assert event["id"] and event["step"] == estimate["step"] and event["pose"] is None
    assert event["estimated_distance_mm"] == estimate["estimated_distance_mm"]
    manager.set_table_addon("desk-a", "geometry", {"table_id": "desk-a", "wheel_diameter_mm": 140})
    manager._cooldown_until = 0
    mismatched = manager.motion("forward", "desk-a")
    assert "estimated_distance_mm" not in mismatched and "calibration_id" not in mismatched
    manager.select("desk-b")
    manager._cooldown_until = 0
    assert "estimated_distance_mm" not in manager.motion("forward", "desk-b")


@pytest.mark.parametrize("field,value", [("repetitions", 1), ("samples", 2), ("operator_confirmed", False),
                                         ("operator_confirmed", 1)])
def test_start_schema_rejects_before_sending_any_step(calibration_app, field, value):
    _, controller, _, client = calibration_app
    body = {"table_id": "desk-a", "repetitions": 3, "samples": 3, "operator_confirmed": True, field: value}
    assert client.post("/api/teach/calibration/start", json=body).status_code == 422
    assert controller.commands == []


def test_initial_fixed_target_requires_50_cm(calibration_app):
    _, controller, _, client = calibration_app
    with controller.guard:
        controller.distance = 450
        controller.state.update(distance_mm=450, distance_cm=45)
    response = client.post("/api/teach/calibration/start", json={"table_id": "desk-a", "operator_confirmed": True})
    assert response.status_code == 409 and controller.commands == []


def test_job_uses_current_table_wheel_diameter(calibration_app):
    _, _, manager, _ = calibration_app
    manager.set_table_addon("desk-a", "geometry", {"table_id": "desk-a", "wheel_diameter_mm": 140})
    started = manager.calibration_start("desk-a", 2, 3)
    state = wait_job(manager, started["session_id"])
    assert state["phase"] == "completed", state
    result = state["result"]
    assert result["wheel_diameter_mm"] == 140
    assert result["wheel_angular_speed_rad_s"] == pytest.approx(result["effective_speed_mm_s"] / 70)
    assert result["wheel_angle_per_step_rad"] == pytest.approx(result["mean_step_mm"] / 70)


def test_short_step_without_measured_timing_never_produces_calibration(calibration_app):
    _, controller, manager, _ = calibration_app
    original = controller.command

    def no_timing(char):
        result = original(char)
        result.pop("step", None)
        return result

    controller.command = no_timing
    started = manager.calibration_start("desk-a", 2, 3)
    state = wait_job(manager, started["session_id"])
    assert state["phase"] == "failed" and state["result"] is None
    assert controller.commands.count("f") == 1 and "0" in controller.commands
    assert "calibration" not in manager.table_data("desk-a")


def test_cancel_and_watchdog_stop_and_never_save_partial_results(calibration_app):
    _, controller, manager, client = calibration_app
    started = manager.calibration_start("desk-a", 3, 3)
    cancelled = client.post("/api/teach/calibration/cancel", json={"session_id": started["session_id"]})
    assert cancelled.status_code == 200
    state = wait_job(manager, started["session_id"])
    assert state["phase"] == "cancelled" and "calibration" not in manager.table_data("desk-a")
    assert "0" in controller.commands
    manager._cooldown_until = 0
    started = manager.calibration_start("desk-a", 3, 3)
    manager._job(started["session_id"]).heartbeat_timeout = .10
    state = wait_job(manager, started["session_id"], heartbeat=False)
    assert state["phase"] == "cancelled" and "心跳" in state["error"]
    assert "calibration" not in manager.table_data("desk-a")
    before = controller.commands.count("f")
    threading.Event().wait(.1)
    assert controller.commands.count("f") == before


@pytest.mark.parametrize("change", ["revision", "generation", "echo", "stop"])
def test_map_connection_echo_or_stop_invalidates_job(calibration_app, change):
    _, controller, manager, _ = calibration_app
    started = manager.calibration_start("desk-a", 3, 3)
    if change == "revision":
        manager.set_table_addon("desk-a", "geometry", {"table_id": "desk-a", "track_width_mm": 153})
    elif change == "generation":
        controller.generation += 1
    elif change == "echo":
        with controller.guard:
            controller.state["ultrasonic_state"] = "NO_ECHO"
    else:
        manager.stop()
    state = wait_job(manager, started["session_id"])
    assert state["phase"] == "cancelled", state
    assert "calibration" not in manager.table_data("desk-a")
    assert "0" in controller.commands


def test_ipad_job_uses_external_permits_and_actual_timing_callback(calibration_app):
    _, controller, manager, _ = calibration_app
    lease = manager.transport("ipad")["lease_id"]
    distance, sequence = 800, 0
    stop = threading.Event()

    def pump():
        nonlocal sequence
        while not stop.wait(.02):
            sequence += 1
            manager.telemetry(lease, raw_status(distance_mm=distance, distance_cm=distance / 10,
                                                sonar_sequence=sequence))

    manager.telemetry(lease, raw_status(distance_mm=800, distance_cm=80))
    worker = threading.Thread(target=pump, daemon=True)
    worker.start()
    try:
        started = manager.calibration_start("desk-a", 2, 3)
        processed, moves = set(), 0
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            state = manager.calibration_status(started["session_id"])
            pending = state["pending_command"]
            if pending and pending["permit_id"] not in processed:
                processed.add(pending["permit_id"])
                char = pending["external_command"]
                timing = None
                if char == "f":
                    moves += 1
                    distance -= 15
                    timing = {"sequence": moves, "total_us": 300000, "drive_us": 60000}
                result = manager.ack(pending["permit_id"], lease, f"ACK {char}", f"DONE {char}", timing)
                assert result["ok"], result
            if state["phase"] in CalibrationJob.TERMINAL:
                break
            threading.Event().wait(.02)
        assert state["phase"] == "completed", state
        assert moves == 2 and controller.commands == []
        assert state["result"]["effective_speed_mm_s"] == pytest.approx(50)
        assert manager.table_data("desk-a")["calibration"]["source"] == "ultrasonic_rolling_estimate"
    finally:
        stop.set()
        worker.join(timeout=1)


def _window(values):
    return summarize_window([{"distance_mm": value, "sonar_sequence": i, "sample_age_ms": 20,
                               "source_mono": float(i)} for i, value in enumerate(values)])


@pytest.mark.parametrize("before,after", [([800, 800, 800], [799, 799, 799]),
                                         ([800, 800, 800], [810, 810, 810]),
                                         ([800, 800, 800], [600, 600, 600])])
def test_no_negative_noisy_or_implausible_velocity(before, after):
    with pytest.raises(CalibrationError):
        build_record(1, _window(before), _window(after), {"sequence": 1, "total_us": 253000, "drive_us": 46000})


def test_sample_spread_and_weighted_firmware_time():
    with pytest.raises(CalibrationError, match="不稳定"):
        _window([800, 820, 800])
    records = [build_record(1, _window([800] * 3), _window([790] * 3),
                            {"sequence": 1, "total_us": 100000, "drive_us": 20000}),
               build_record(2, _window([790] * 3), _window([770] * 3),
                            {"sequence": 2, "total_us": 300000, "drive_us": 60000})]
    result = build_result("desk-a", 2, 3, records)
    assert result["effective_speed_mm_s"] == 75
    assert result["drive_speed_mm_s"] == 375


@pytest.mark.parametrize("timing", [None, {}, {"sequence": 0, "total_us": 100, "drive_us": 20},
                                  {"sequence": True, "total_us": 100, "drive_us": 20},
                                  {"sequence": 1, "total_us": 100, "drive_us": 200},
                                  {"sequence": 1, "total_us": 0, "drive_us": 1},
                                  {"sequence": 1, "total_us": 100, "drive_us": 20, "host_latency": 1}])
def test_malformed_device_timing_is_rejected(timing):
    with pytest.raises(ValueError):
        validate_step_timing(timing)


@pytest.mark.parametrize("old_source", [False, True])
def test_sample_windows_reject_repeated_sequence_and_pre_done_receipts(old_source):
    state = {**raw_status(distance_mm=800, distance_cm=80), "online": True, "connected": True,
             "telemetry_age_s": 0}
    sequence = 10
    before = time.monotonic() - 1

    def context():
        nonlocal sequence
        if old_source:
            sequence += 1
        return {"table_id": "desk-a", "revision": 1, "owner": "server", "generation": 1,
                "state": {**state, "sonar_sequence": sequence,
                          "telemetry_source_mono": before if old_source else time.monotonic()}}

    never = lambda *args: pytest.fail("sampling-only test attempted a motion or commit")
    job = CalibrationJob("desk-a", 2, 3, context=context, execute=never, stop=never, commit=never,
                         window_timeout=.08)
    with pytest.raises(CalibrationError, match="独立新鲜"):
        job._window(time.monotonic() if old_source else 0)
