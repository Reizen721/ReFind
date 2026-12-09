"""Ignoring picture changes must not disable acquisition or freshness checks."""
import time
from unittest.mock import Mock

import numpy as np
import pytest

from refind.capture import SceneDetector, SourceError
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.geometry import default_calibration


def changing_frames():
    """Independent frames include exposure extremes, content and size changes."""
    black = np.zeros((80, 100, 3), dtype=np.uint8)
    white = np.full_like(black, 255)
    pattern = black.copy()
    pattern[12:65, 50:90] = (12, 220, 80)
    resized = np.full((64, 120, 3), (255, 8, 130), dtype=np.uint8)
    return [black, white, pattern, resized]


def test_ignore_policy_accepts_new_content_exposure_and_dimensions_immediately():
    detector = SceneDetector({"ignore_scene_changes": True, "stable_s": 99})
    cal = default_calibration()
    for frame in changing_frames():
        assert detector.update(frame, cal) == (False, True)
    detector.reset()
    assert detector.update(changing_frames()[-1], cal) == (False, True)


@pytest.mark.parametrize("frame", [None, np.empty((0, 0, 3), dtype=np.uint8),
                                  np.zeros((8, 8), dtype=np.uint8)])
def test_ignore_policy_still_rejects_missing_or_invalid_camera_images(frame):
    detector = SceneDetector({"ignore_scene_changes": True})
    with pytest.raises(ValueError):
        detector.update(frame, default_calibration())


def test_default_policy_still_detects_a_real_picture_change():
    detector = SceneDetector({"stable_s": 1})
    clock = [10.0]
    detector.clock = lambda: clock[0]
    cal = default_calibration()
    black, white = changing_frames()[:2]
    assert detector.update(black, cal) == (True, False)
    clock[0] += 2
    assert detector.update(black, cal) == (False, True)
    assert detector.update(white, cal) == (True, False)


class FiniteSource:
    def __init__(self, values):
        self.values = values
        self.calls = 0
        self.engine = None

    def read(self):
        value = self.values[self.calls]
        self.calls += 1
        if self.calls == len(self.values):
            self.engine.quit.set()
        if isinstance(value, Exception):
            raise value
        return value.copy()

    def close(self):
        pass


def make_engine(tmp_path, source):
    actuator = Mock()
    actuator.generation = 1
    recognizer = Mock(side_effect=AssertionError("no model calls in acquisition tests"))
    settings = {**DEFAULTS, "source": "http", "model_mode": "api", "model_key": "test-only",
                "data_dir": str(tmp_path), "capture_interval": .001,
                "ignore_scene_changes": True, "frame_max_age": 8}
    engine = Engine(settings, source=source, actuator=actuator, recognizer=recognizer)
    source.engine = engine
    return engine, actuator, recognizer


def test_capture_advances_frame_ids_without_invalidating_for_changed_pixels(tmp_path):
    frames = changing_frames()
    source = FiniteSource(frames)
    engine, actuator, recognizer = make_engine(tmp_path, source)
    evidence = {"id": "existing-observation"}
    engine.scene = 7
    engine.assist_observation = evidence
    try:
        engine._capture()
        assert source.calls == len(frames) == engine.frame_id
        assert engine.scene == 7
        assert engine.assist_observation is evidence
        assert engine.stable and engine.camera["online"] and engine._fresh()
        np.testing.assert_array_equal(engine.latest, frames[-1])
        assert engine.snapshot_meta["frame_id"] == len(frames)
        actuator.command.assert_not_called()
        actuator.forward.assert_not_called()
        actuator.poll.assert_not_called()
        recognizer.assert_not_called()
    finally:
        engine.close()


def test_capture_disconnect_still_invalidates_and_reports_offline(tmp_path):
    source = FiniteSource([changing_frames()[0], SourceError("test camera disconnected")])
    engine, actuator, recognizer = make_engine(tmp_path, source)
    engine.scene = 7
    engine.assist_observation = {"id": "old-observation"}
    try:
        engine._capture()
        assert engine.frame_id == 1
        assert engine.scene == 8
        assert not engine.stable and not engine.camera["online"]
        assert "test camera disconnected" in engine.camera["detail"]
        assert engine.latest is None and engine.assist_observation is None
        assert not engine._fresh()
        actuator.command.assert_not_called()
        actuator.poll.assert_not_called()
        recognizer.assert_not_called()
    finally:
        engine.close()


def test_ignore_policy_cannot_turn_stale_camera_data_into_a_motion_permit(tmp_path):
    engine, actuator, recognizer = make_engine(tmp_path, FiniteSource([]))
    engine.camera = {"online": True}
    engine.stable = True
    engine.last_frame = time.monotonic() - 10
    engine.assist_observation = {"id": "stale", "status": "visible", "centered": True,
                                 "expires": time.monotonic() + 12, "scene": engine.scene,
                                 "generation": actuator.generation, "intent": engine.intent,
                                 "captured_mono": engine.last_frame}
    try:
        assert not engine.assist_step_valid("stale")["ok"]
        actuator.command.assert_not_called()
        actuator.forward.assert_not_called()
        recognizer.assert_not_called()
    finally:
        engine.close()


def test_zero_stability_wait_configuration_can_boot(tmp_path, monkeypatch):
    from refind.config import load_settings
    config = tmp_path / "config.toml"
    config.write_text('ignore_scene_changes = true\nstable_s = 0.0\ncapture_interval = 3.0\nmodel_key = "test-only-no-network"\n', encoding="utf-8")
    monkeypatch.setenv("REFIND_CONFIG", str(config))
    actual = load_settings()
    assert actual["ignore_scene_changes"] is True
    assert actual["stable_s"] == 0 and actual["capture_interval"] == 3
