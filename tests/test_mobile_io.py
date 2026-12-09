"""Exercise camera-to-drive freshness without opening a physical serial port."""

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from refind.mobile_io import LiveMobileIO


class CameraFrames:
    def __init__(self):
        self.cv = threading.Condition()
        self.latest = None
        self.last_frame = 0.0
        self.frame_id = 0
        self.stable = False

    def _fresh(self):
        return self.latest is not None

    def publish(self, *, stable=True, after=0.0):
        while time.monotonic() <= after:
            time.sleep(0.002)
        with self.cv:
            self.latest = np.zeros((24, 24, 3), dtype=np.uint8)
            self.frame_id += 1
            self.stable = stable
            self.last_frame = time.monotonic()
            self.cv.notify_all()


class Localizer:
    def __init__(self, config):
        self.result = SimpleNamespace(x=1.0, y=2.0, heading=0.0, marker_ids=(2,))

    def estimate_image(self, frame, *, pose_hint=None):
        assert isinstance(frame, np.ndarray)
        return self.result


class Wheels:
    def __init__(self, port):
        self.moves = []

    def drive(self, left, right, duration_ms, *, cancel):
        assert not cancel.is_set()
        self.moves.append((left, right, duration_ms))


@pytest.fixture
def live_mobile(monkeypatch):
    monkeypatch.setattr("refind.mobile_vision.MarkerLocalizer", Localizer)
    monkeypatch.setattr("refind.mobile_controller.QtSteamMobileController", Wheels)
    camera = CameraFrames()
    io = LiveMobileIO(camera, {
        "port": "mock",
        "vision": {"markers": {"7": []}},
        "home_marker_id": 7,
        "locate_timeout_s": 0.12,
        "settle_s": 0.01,
    })
    return io, camera, threading.Event()


def test_rejects_drive_without_fresh_localization_after_a_pulse(live_mobile):
    io, camera, cancel = live_mobile
    with pytest.raises(RuntimeError):
        io.drive(0.2, 0.2, 100, cancel)

    camera.publish()
    io.locate(cancel)
    completed = io.drive(0.2, 0.2, 100, cancel)
    with pytest.raises(RuntimeError):
        io.drive(0.2, 0.2, 100, cancel)
    with pytest.raises(RuntimeError):
        io.locate(cancel, newer_than=completed)

    camera.publish(after=completed)
    io.localizer.result.x = 5.0
    with pytest.raises(RuntimeError):
        io.locate(cancel)

    camera.publish(after=camera.last_frame)
    io.localizer.result.x = 1.01
    pose, captured, _ = io.locate(cancel)
    assert pose.x == 1.01
    assert captured > completed
    cancel.set()
    with pytest.raises(RuntimeError):
        io.drive(0.2, 0.2, 100, cancel)
    assert io.controller.moves == [(0.2, 0.2, 100)]


def test_home_confirmation_requires_stable_view_and_home_marker(live_mobile):
    io, camera, cancel = live_mobile
    io.localizer.result.marker_ids = (7,)
    camera.publish(stable=False)
    with pytest.raises(RuntimeError):
        io.observation("home", cancel)

    io.localizer.result.marker_ids = (2,)
    camera.publish()
    with pytest.raises(RuntimeError):
        io.observation("home", cancel)

    io.localizer.result.marker_ids = (2, 7)
    camera.publish()
    pose, captured, frame = io.observation("home", cancel)
    assert pose.x == 1.0
    assert captured == camera.last_frame
    assert frame is camera.latest
