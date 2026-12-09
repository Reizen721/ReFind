"""Fresh-frame vision guarantees, with no network models or real devices."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import threading
import time
from unittest.mock import Mock

import numpy as np
import pytest

from refind.config import DEFAULTS, namespace
from refind.engine import Engine


class MemoryCamera:
    def read(self):
        raise AssertionError("tests publish in-memory frames explicitly")

    def close(self):
        pass


def publish_frame(engine, *, stale=False):
    with engine.cv:
        engine.frame_id += 1
        engine.latest = np.zeros((96, 160, 3), dtype=np.uint8)
        engine.last_frame = time.monotonic() - (engine.s["frame_max_age"] + 1 if stale else 0)
        engine.camera = {"online": True, "detail": "in-memory test frame"}
        engine.stamp = "2026-11-28T00:00:00+00:00"
        engine.stable = True
        engine.cv.notify_all()


@contextmanager
def frame_publisher(engine, *, stale=False):
    stop = threading.Event()

    def run():
        while not stop.wait(.005):
            publish_frame(engine, stale=stale)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
        assert not worker.is_alive()


@pytest.fixture
def engine_factory(tmp_path):
    engines = []

    def make(**overrides):
        settings = {
            **DEFAULTS, "data_dir": str(tmp_path / str(len(engines))),
            "source": "http", "model_mode": "api", "actuator": "sim",
            "model_key": "test-placeholder-no-network", "frame_max_age": .4,
            "model_min_interval": .1, "observation_max_age": 20.0,
            **overrides,
        }
        engine = Engine(settings, source=MemoryCamera())
        publish_frame(engine)
        engines.append(engine)
        return engine

    yield make
    for engine in engines:
        engine.close()


def test_probe_rejects_concurrent_request_and_success_needs_later_frame(engine_factory, monkeypatch):
    engine = engine_factory()
    entered, release = threading.Event(), threading.Event()

    def describe(image, settings):
        entered.set()
        assert release.wait(2), "test did not release the model gate"
        return {"objects": [{"name": "杯子", "zone": "left"}], "summary": "test description"}

    model = Mock(side_effect=describe)
    monkeypatch.setattr("refind.engine.describe_objects", model)
    original_id = engine.frame_id
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(engine.probe_objects)
        try:
            assert entered.wait(1)
            with pytest.raises(ValueError, match="已有视觉请求"):
                engine.probe_objects()
        finally:
            release.set()
        with frame_publisher(engine):
            result = pending.result(timeout=2)
    assert result["frame_id"] == original_id
    assert result["objects"][0]["name"] == "杯子"
    assert engine.frame_id > original_id
    assert not engine.busy and engine.next_run > time.monotonic()
    assert engine.store.timeline() == [] and engine.current is None
    model.assert_called_once()


@pytest.mark.parametrize("invalid", ["unstable", "stale", "offline"])
def test_probe_rejects_unusable_input_before_model(engine_factory, monkeypatch, invalid):
    engine = engine_factory()
    model = Mock(side_effect=AssertionError("invalid camera state reached model"))
    monkeypatch.setattr("refind.engine.describe_objects", model)
    if invalid == "unstable":
        engine.stable = False
    elif invalid == "stale":
        engine.last_frame -= engine.s["frame_max_age"] + 1
    else:
        engine.camera["online"] = False
    with pytest.raises(ValueError):
        engine.probe_objects()
    assert not engine.busy
    model.assert_not_called()


def test_probe_discards_changed_scene_without_history(engine_factory, monkeypatch):
    engine = engine_factory()

    def describe(image, settings):
        engine.invalidate_motion()
        return {"objects": [{"name": "杯子", "zone": "left"}]}

    model = Mock(side_effect=describe)
    monkeypatch.setattr("refind.engine.describe_objects", model)
    with pytest.raises(ValueError, match="已丢弃"):
        engine.probe_objects()
    assert engine.dropped == 1 and engine.current is None and not engine.busy
    assert engine.store.timeline() == []
    model.assert_called_once()


def test_probe_requires_new_frame_after_model(engine_factory, monkeypatch):
    engine = engine_factory(frame_max_age=.03)
    model = Mock(return_value={"objects": []})
    monkeypatch.setattr("refind.engine.describe_objects", model)
    with pytest.raises(ValueError, match="已丢弃"):
        engine.probe_objects()
    assert engine.dropped == 1 and engine.current is None
    assert engine.store.timeline() == []
    model.assert_called_once()


def test_probe_rejects_new_frame_when_timestamp_is_stale(engine_factory, monkeypatch):
    engine = engine_factory()
    entered, release = threading.Event(), threading.Event()

    def describe(image, settings):
        entered.set()
        assert release.wait(2)
        return {"objects": []}

    monkeypatch.setattr("refind.engine.describe_objects", Mock(side_effect=describe))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(engine.probe_objects)
        try:
            assert entered.wait(1)
        finally:
            release.set()
        with frame_publisher(engine, stale=True):
            with pytest.raises(ValueError, match="已丢弃"):
                pending.result(timeout=2)
    assert engine.dropped == 1 and engine.store.timeline() == []


def test_probe_ttl_starts_at_input_capture_even_when_new_camera_frame_is_fresh(engine_factory, monkeypatch):
    engine = engine_factory(observation_max_age=.02)

    def describe(image, settings):
        # The result is slow enough to outlive this deliberately tiny test TTL.
        threading.Event().wait(.04)
        return {"objects": []}

    model = Mock(side_effect=describe)
    monkeypatch.setattr("refind.engine.describe_objects", model)
    with frame_publisher(engine):
        with pytest.raises(ValueError, match="已丢弃"):
            engine.probe_objects()
    assert engine._fresh() and engine.dropped == 1
    assert engine.store.timeline() == []
    model.assert_called_once()


def test_cached_observation_time_is_original_capture_time(engine_factory):
    # Exercise the real local demo recognizer and Store commit. It uses color
    # features from generated references and cannot call a remote model.
    engine = engine_factory(source="demo", model_mode="demo", observation_max_age=.1)
    captured = time.monotonic() - .2
    engine.last_frame = captured
    worker = threading.Thread(target=engine._infer, daemon=True)
    engine.threads.append(worker)
    worker.start()
    with engine.cv:
        assert engine.cv.wait_for(lambda: engine.busy, timeout=2)
    with frame_publisher(engine):
        with engine.cv:
            assert engine.cv.wait_for(lambda: engine.current is not None, timeout=3), engine.model
            assert engine.current_at == captured
            assert engine._fresh()
            assert not engine._current_valid()
    assert not engine.status()["vision_strategy"]["current_valid"]


@pytest.mark.parametrize("source", ["http", "usb"])
def test_camera_orientation_uses_separate_evidence_namespace(tmp_path, source):
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": source, "model_mode": "api"}
    mode, normal = namespace({**settings, "camera_mirror": False})
    mirrored_mode, mirrored = namespace({**settings, "camera_mirror": True})
    assert mode == mirrored_mode == "live"
    assert normal != mirrored
    assert namespace(settings)[1] == normal
