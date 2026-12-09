"""Manual frozen-picture fallback stays separate from live scene evidence."""
import base64
import time
from unittest.mock import Mock

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from refind.config import DEFAULTS
from refind.engine import Engine
from refind.vision import VisionError
from refind.web import create_app


class MemorySource:
    def read(self):
        raise AssertionError("snapshot tests cannot read a real camera")

    def close(self):
        pass


@pytest.fixture
def snapshot_engine(tmp_path):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                "model_key": "test-only-no-network", "model_min_interval": .1}
    actuator = Mock(spec=["close", "command", "point", "forward", "poll"])
    engine = Engine(settings, source=MemorySource(), actuator=actuator)
    engine.snapshot_frame = np.full((96, 160, 3), (20, 80, 140), dtype=np.uint8)
    engine.snapshot_at = time.monotonic() - 10
    engine.snapshot_meta = {"frame_id": 12, "captured_at": "2026-11-28T09:00:00+00:00"}
    engine.camera = {"online": False, "detail": "camera disconnected"}
    yield engine
    engine.close()
    for method in (actuator.command, actuator.point, actuator.forward, actuator.poll):
        method.assert_not_called()


def test_snapshot_status_uses_60_second_age_independent_of_camera(snapshot_engine):
    engine = snapshot_engine
    state = engine.status()
    assert not state["camera"]["online"]
    assert state["snapshot"]["available"]
    assert state["snapshot"]["frame_id"] == 12 and 9 <= state["snapshot"]["age_s"] <= 11
    engine.snapshot_at = time.monotonic() - 61
    engine.camera["online"] = True
    engine.last_frame = time.monotonic()
    state = engine.status()
    assert state["camera"]["online"] and not state["snapshot"]["available"]
    engine.snapshot_frame = None
    assert engine.status()["snapshot"]["age_s"] is None


@pytest.mark.parametrize("condition", ["no_frame", "expired", "no_key", "busy", "cooldown", "demo"])
def test_snapshot_rejects_unavailable_requests_before_model(snapshot_engine, monkeypatch, condition):
    engine = snapshot_engine
    model = Mock(side_effect=AssertionError("invalid snapshot reached model"))
    monkeypatch.setattr("refind.engine.describe_objects", model)
    if condition == "no_frame":
        engine.snapshot_frame = None
    elif condition == "expired":
        engine.snapshot_at -= 60
    elif condition == "no_key":
        engine.missing_key = True
    elif condition == "busy":
        engine.busy = True
    elif condition == "cooldown":
        engine.next_run = time.monotonic() + 10
    else:
        engine.s["model_mode"] = "demo"
    with pytest.raises(ValueError):
        engine.analyze_snapshot()
    model.assert_not_called()
    assert engine.store.timeline() == []


def test_snapshot_returns_original_picture_and_time_despite_live_scene_changes(snapshot_engine, monkeypatch):
    engine = snapshot_engine
    original_frame = engine.snapshot_frame.copy()
    original_meta = engine.snapshot_meta.copy()
    existing = {"id": "previous-live-observation"}
    engine.current = existing
    engine.found_until = 123
    engine.pending_move = {"confirmation_id": "existing"}
    before_intent = engine.intent

    def describe(frame, settings):
        assert np.array_equal(frame, original_frame)
        # Simulate newer camera data and movement during the model request.
        with engine.cv:
            engine.snapshot_frame[:] = 255
            engine.latest = engine.snapshot_frame
            engine.snapshot_meta = {"frame_id": 99, "captured_at": "2026-11-28T09:00:10+00:00"}
            engine.frame_id = 99
            engine.scene += 1
            engine.camera["online"] = False
            engine.stable = False
        return {"objects": [{"name": "杯子", "zone": "left"}], "summary": "frozen picture"}

    model = Mock(side_effect=describe)
    monkeypatch.setattr("refind.engine.describe_objects", model)
    result = engine.analyze_snapshot()
    assert result["kind"] == "snapshot" and result["frame_id"] == original_meta["frame_id"]
    assert result["captured_at"] == original_meta["captured_at"]
    assert result["image_url"].startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(result["image_url"].split(",", 1)[1])
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == original_frame.shape
    assert np.max(np.abs(image.mean(axis=(0, 1)) - original_frame.mean(axis=(0, 1)))) <= 3
    assert engine.current is existing and engine.store.timeline() == []
    assert engine.found_until == 123 and engine.indicator_mode == "Y"
    assert engine.pending_move == {"confirmation_id": "existing"} and engine.intent == before_intent
    assert engine.model["online"] and not engine.busy and engine.next_run > time.monotonic()
    model.assert_called_once()


def test_snapshot_model_failure_updates_health_and_releases_busy(snapshot_engine, monkeypatch):
    engine = snapshot_engine
    model = Mock(side_effect=VisionError("test provider unavailable"))
    monkeypatch.setattr("refind.engine.describe_objects", model)
    with pytest.raises(VisionError, match="test provider unavailable"):
        engine.analyze_snapshot()
    assert not engine.model["online"] and not engine.busy
    assert "test provider unavailable" in engine.model["detail"]
    assert engine.next_run > time.monotonic()
    assert engine.current is None and engine.store.timeline() == [] and engine.found_until == 0


def test_snapshot_route_is_local_same_origin_and_marks_picture_response(snapshot_engine, monkeypatch):
    engine = snapshot_engine
    model = Mock(return_value={"objects": [], "summary": "test"})
    monkeypatch.setattr("refind.engine.describe_objects", model)
    app = create_app(engine=engine)
    desktop = TestClient(app, base_url="http://127.0.0.1:8765")
    remote = TestClient(app, base_url="http://192.168.0.10:8765", client=("192.168.0.11", 50000))
    path = "/api/camera/analyze-snapshot"
    assert remote.post(path).status_code == 403
    assert desktop.post(path, headers={"Origin": "https://example.com"}).status_code == 403
    assert desktop.post(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    model.assert_not_called()
    response = desktop.post(path)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["kind"] == "snapshot" and response.json()["frame_id"] == 12
    assert engine.store.timeline() == []


def test_snapshot_route_translates_vision_error_to_502(snapshot_engine, monkeypatch):
    model = Mock(side_effect=VisionError("test snapshot provider failure"))
    monkeypatch.setattr("refind.engine.describe_objects", model)
    client = TestClient(create_app(engine=snapshot_engine), base_url="http://127.0.0.1:8765")
    response = client.post("/api/camera/analyze-snapshot")
    assert response.status_code == 502 and "test snapshot provider failure" in response.json()["detail"]
    assert not snapshot_engine.model["online"] and not snapshot_engine.busy
