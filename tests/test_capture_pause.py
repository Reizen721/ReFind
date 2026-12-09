"""Capture is stopped during cruise, including reads already in flight."""
from io import BytesIO
from email.message import Message
from queue import Queue
import threading
import time
from unittest.mock import Mock
from urllib.error import URLError

import cv2
import numpy as np
import pytest

from refind.capture import HttpSource, SourceError
from refind.config import DEFAULTS
from refind.engine import Engine


class ControlledSource:
    def __init__(self):
        self.requests, self.frames = Queue(), Queue()
        self.reads = self.pauses = self.resumes = 0

    def read(self):
        self.reads += 1
        self.requests.put(self.reads)
        value = self.frames.get(timeout=2)
        if isinstance(value, Exception):
            raise value
        return np.full((48, 64, 3), value, np.uint8)

    def pause(self):
        self.pauses += 1

    def resume(self):
        self.resumes += 1

    def close(self):
        self.frames.put(SourceError("test closed"))


@pytest.fixture
def capture_engine(tmp_path):
    source = ControlledSource()
    engine = Engine({**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "stable_s": 0,
                     "capture_interval": .01, "ignore_scene_changes": True},
                    source=source, actuator=Mock())
    worker = threading.Thread(target=engine._capture, name="test-only-capture")
    engine.threads.append(worker)
    yield engine, source, worker
    engine.close()


def wait_frame(engine, expected):
    with engine.cv:
        assert engine.cv.wait_for(lambda: engine.frame_id >= expected, timeout=1)


def test_preview_labels_the_encoded_frame_even_when_a_new_one_arrives(capture_engine, monkeypatch):
    engine, source, worker = capture_engine
    worker.start()
    source.frames.put(42)
    wait_frame(engine, 1)
    encode = cv2.imencode

    def encode_during_capture(*args):
        source.frames.put(170)
        wait_frame(engine, 2)
        return encode(*args)

    monkeypatch.setattr(cv2, "imencode", encode_during_capture)
    jpeg, frame_id, remaining_ms = engine.preview_jpeg()
    assert frame_id == 1 and 0 < remaining_ms <= engine.s["frame_max_age"] * 1000
    assert np.all(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR) == 42)
    engine.pause_images()
    assert engine.preview_jpeg() is None


def test_paused_engine_does_not_read_until_resumed(capture_engine):
    engine, source, worker = capture_engine
    engine.pause_images()
    assert engine.capture_paused and source.pauses == 1
    worker.start()
    # Give the producer multiple opportunities to call read if the gate fails.
    time.sleep(.04)
    assert source.reads == 0 and engine.frame_id == 0
    assert engine.camera["paused"] and not engine.camera["online"]
    engine.resume_images()
    assert source.resumes == 1
    assert source.requests.get(timeout=1) == 1
    source.frames.put(42)
    wait_frame(engine, 1)
    assert not engine.capture_paused and engine.camera["online"]
    assert np.all(engine.latest == 42)


def test_inflight_frame_returned_after_pause_is_discarded_and_resume_uses_new_frame(capture_engine, monkeypatch):
    engine, source, worker = capture_engine
    paused_loop = threading.Event()
    original_wait = engine.cv.wait

    def wait(timeout=None):
        if threading.current_thread() is worker and engine.capture_paused:
            paused_loop.set()
        return original_wait(timeout)

    monkeypatch.setattr(engine.cv, "wait", wait)
    worker.start()
    assert source.requests.get(timeout=1) == 1
    engine.pause_images()
    source.frames.put(111)
    assert paused_loop.wait(1), "producer must discard its in-flight image and enter the pause gate"
    assert engine.frame_id == 0 and engine.latest is None and engine.snapshot_frame is None
    assert source.reads == 1
    engine.resume_images()
    assert source.requests.get(timeout=1) == 2
    source.frames.put(222)
    wait_frame(engine, 1)
    assert np.all(engine.latest == 222)


def test_pre_pause_inflight_image_is_still_discarded_if_it_returns_after_resume(capture_engine):
    engine, source, worker = capture_engine
    worker.start()
    assert source.requests.get(timeout=1) == 1
    engine.pause_images()
    engine.resume_images()
    source.frames.put(111)
    assert source.requests.get(timeout=1) == 2
    assert engine.frame_id == 0 and engine.latest is None
    source.frames.put(222)
    wait_frame(engine, 1)
    assert np.all(engine.latest == 222)


class StillResponse(BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.headers = Message()
        self.headers["Content-Type"] = "image/png"


def test_http_pause_closes_stream_and_prevents_network_reads_then_resume_reopens():
    source = HttpSource({"snapshot_url": "http://camera.invalid/stream", "camera_timeout": .2})
    response, stream = Mock(), Mock()
    response.fp = None
    stream.thread.is_alive.return_value = False
    source.response, source.stream = response, stream
    source.client.open = Mock(side_effect=AssertionError("paused source must not open a network connection"))
    source.pause()
    response.close.assert_called_once()
    stream.close.assert_called_once()
    assert source.stream is None and source.response is None
    with pytest.raises(SourceError, match="暂停"):
        source.read()
    source.client.open.assert_not_called()
    ok, encoded = cv2.imencode(".png", np.full((16, 24, 3), 87, np.uint8))
    assert ok
    resumed = StillResponse(encoded.tobytes())
    source.client.open = Mock(return_value=resumed)
    source.resume()
    assert np.all(source.read() == 87)
    source.client.open.assert_called_once()
    source.close()


def test_http_response_opened_concurrently_with_pause_is_closed_without_a_frame():
    source = HttpSource({"snapshot_url": "http://camera.invalid/stream", "camera_timeout": .2})
    entered, released = threading.Event(), threading.Event()
    response = StillResponse(b"unused")
    errors = []

    def open_response(*args, **kwargs):
        entered.set()
        assert released.wait(1)
        return response

    def read():
        try:
            source.read()
        except Exception as exc:
            errors.append(exc)

    source.client.open = Mock(side_effect=open_response)
    worker = threading.Thread(target=read)
    worker.start()
    try:
        assert entered.wait(1)
        source.pause()
        released.set()
        worker.join(1)
        assert not worker.is_alive() and response.closed
        assert len(errors) == 1 and isinstance(errors[0], SourceError)
        assert source.stream is None and source.response is None
    finally:
        released.set()
        worker.join(1)
        source.close()


@pytest.mark.parametrize(("exception", "detail"), [
    (URLError(TimeoutError()), "相机 192.168.200.152:81 连接超时"),
    (TimeoutError(), "等待相机 HTTP 响应头超时"),
])
def test_camera_diagnostics_distinguish_connect_and_response_timeouts(exception, detail):
    source = HttpSource({"snapshot_url": "http://192.168.200.152:81/stream"})
    source.client.open = Mock(side_effect=exception)
    with pytest.raises(SourceError, match=detail):
        source.read()
