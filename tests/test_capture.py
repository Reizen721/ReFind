import math
import random
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import cv2
import numpy as np

from refind.capture import SceneDetector, SourceError, make_source, seed_demo
from refind.geometry import default_calibration, validate_calibration, zone_at
from refind.vision import recognize


class GeometryTests(unittest.TestCase):
    def test_sector_and_boundary(self):
        cal = validate_calibration(default_calibration())
        self.assertEqual([zone_at(x, 0.5, cal) for x in (0.15, 0.5, 0.85)], ["left", "center", "right"])
        boundary = cal["origin_x"] + (cal["origin_y"] - 0.5) * math.tan(math.radians(cal["left_deg"]))
        for x, y in ((boundary, 0.5), (0.5, 0.89), (0.5, 0.99), (1.1, 0.4)):
            self.assertIsNone(zone_at(x, y, cal))

    def test_invalid_calibration(self):
        for update in ({"mask": [0.8, 0, 0.1, 1]}, {"left_deg": 40}, {"origin_x": float("nan")}, {"angles": {}}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                validate_calibration({**default_calibration(), **update})


class CaptureTests(unittest.TestCase):
    def test_five_objects_at_shared_zones(self):
        rng = random.Random(11)
        options = ("left", "center", "right", "hidden", "duplicate")
        src = make_source({"source": "demo"})
        calibration = default_calibration()
        with tempfile.TemporaryDirectory() as folder:
            items = seed_demo(Path(folder))
            for _ in range(80):
                scene = dict(zip((item["id"] for item in items), rng.choices(options, k=5)))
                src.set_scene(scene)
                observations = recognize(src.read(), items, calibration, {"model_mode": "demo"})
                for row in observations:
                    target = scene[row["item_id"]]
                    expected = {"duplicate": "uncertain", "hidden": "absent"}.get(target, "visible")
                    self.assertEqual(row["status"], expected, scene)
                    if expected == "visible":
                        self.assertEqual(row["zone"], target, scene)

    def test_reference_photos_and_duplicate_scene(self):
        with tempfile.TemporaryDirectory() as td:
            items = seed_demo(Path(td))
            self.assertEqual(len(items), 5)
            self.assertEqual(len(list(Path(td).glob("*.jpg"))), 25)
            for item in items:
                self.assertEqual(len(item["photos"]), 5)
                self.assertIsNotNone(cv2.imdecode(np.fromfile(item["photos"][0], np.uint8), cv2.IMREAD_COLOR))
        demo = make_source({"source": "demo"})
        before = demo.read()
        demo.set_scene({"keys": "duplicate", "glasses": "hidden"})
        self.assertTrue(np.any(before != demo.read()))
        with self.assertRaises(ValueError):
            demo.set_scene({"xx": "right"})

    def test_stability_mask_and_slow_accumulation(self):
        detector = SceneDetector({"stable_s": 0.5})
        t = [0.0]
        detector.clock = lambda: t[0]
        frame = np.full((200, 320, 3), 45, np.uint8)
        cal = default_calibration()
        self.assertEqual(detector.update(frame, cal), (True, False))
        t[0] += 0.6
        frame[180:190, 150:160] = 255
        self.assertEqual(detector.update(frame, cal), (False, True))
        self.assertFalse(detector.update(frame.copy(), cal)[0])
        # Each 5-level color step is below threshold. The cumulative change must eventually invalidate.
        changes = []
        for val in (50, 55, 60, 65, 70):
            frame[24:48, 50:85] = val
            t[0] += 0.04
            changes.append(detector.update(frame, cal)[0])
        self.assertIn(True, changes)
        self.assertFalse(detector.update(frame, cal)[1])
        t[0] += 0.6
        self.assertEqual(detector.update(frame, cal), (False, True))
        detector.reset()
        self.assertEqual(detector.update(frame, cal), (True, False))

    def test_small_object_motion_detected(self):
        demo = make_source({"source": "demo"})
        detector = SceneDetector({"stable_s": 0.15})
        cal = default_calibration()
        detector.update(demo.read(), cal)
        for updates in ({"adapter": "left"}, {"keys": "hidden"}, {"keys": "right"}, {"keys": "duplicate"}):
            demo.set_scene(updates)
            self.assertTrue(detector.update(demo.read(), cal)[0], updates)

    def test_http_snapshot_fault_and_recovery(self):
        _, jpg = cv2.imencode(".jpg", np.zeros((24, 40, 3), np.uint8))
        payload = [jpg.tobytes()]

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(payload[0])

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            src = make_source({"source": "http", "snapshot_url": f"http://127.0.0.1:{server.server_port}/capture"})
            self.assertEqual(src.read().shape, (24, 40, 3))
            payload[0] = b"<html>device is rebooting</html>"
            with self.assertRaises(SourceError):
                src.read()
            payload[0] = jpg.tobytes()
            self.assertEqual(src.read().shape, (24, 40, 3))
            src.close()
        finally:
            server.shutdown()
            server.server_close()
            worker.join()

    def test_factory_mjpeg_first_part_without_waiting_for_stream_end(self):
        _, jpg = cv2.imencode(".jpg", np.full((30, 42, 3), 145, np.uint8))
        encoded = jpg.tobytes()
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", 'multipart/x-mixed-replace; boundary="abc123"')
                self.end_headers()
                self.wfile.write(b"\r\n--abc123\r\nContent-Type: image/jpeg\r\n")
                if self.path == "/oversize":
                    self.wfile.write(b"Content-Length: 8000000\r\n\r\n")
                elif self.path == "/incomplete":
                    self.wfile.write(b"Content-Length: 20000\r\n\r\n" + encoded[:50])
                else:
                    if self.path != "/no-length":
                        self.wfile.write(f"Content-Length: {len(encoded)}\r\n".encode("ascii"))
                    self.wfile.write(b"\r\n" + encoded)
                    if self.path == "/no-length":
                        self.wfile.write(b"\r\n--abc123\r\n")
                self.wfile.flush()
                release.wait(4)  # Emulate an open, continuous feed.
                self.close_connection = True

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            for path in ("/stream", "/no-length", "/oversize", "/incomplete"):
                with self.subTest(path=path):
                    src = make_source({"source": "http", "snapshot_url": base + path, "camera_timeout": 0.35})
                    try:
                        if path in ("/oversize", "/incomplete"):
                            with self.assertRaises(SourceError):
                                src.read()
                        else:
                            frame = src.read()
                            self.assertEqual(frame.shape, (30, 42, 3))
                            self.assertAlmostEqual(frame.mean(), 145., delta=3.)
                    finally:
                        src.close()
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            worker.join()

    def test_mjpeg_skips_older_frames_and_reconnects(self):
        later = threading.Event()
        disconnect = threading.Event()
        finish = threading.Event()
        connections = []

        def jpeg(value):
            _, encoded = cv2.imencode(".jpg", np.full((24, 40, 3), value, np.uint8))
            return encoded.tobytes()

        def part(value):
            data = jpeg(value)
            return (b"\r\n--feed\r\nContent-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                connections.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=feed")
                self.end_headers()
                if len(connections) == 1:
                    self.wfile.write(part(10))
                    self.wfile.flush()
                    later.wait(4)
                    self.wfile.write(part(50) + part(90))
                    self.wfile.flush()
                    disconnect.wait(4)
                else:
                    self.wfile.write(part(130))
                    self.wfile.flush()
                    finish.wait(4)
                self.close_connection = True

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        src = make_source({"source": "http",
                           "snapshot_url": f"http://127.0.0.1:{server.server_port}/stream",
                           "camera_timeout": 2})
        try:
            self.assertAlmostEqual(src.read().mean(), 10., delta=3.)
            feed = src.stream.latest
            later.set()
            with feed.condition:
                self.assertTrue(feed.condition.wait_for(lambda: feed.sequence >= 3, 2))
            self.assertEqual(connections, ["/stream"])
            self.assertAlmostEqual(src.read().mean(), 90., delta=3.)
            disconnect.set()
            with feed.condition:
                self.assertTrue(feed.condition.wait_for(lambda: feed.sequence >= 4, 2))
            self.assertEqual(connections, ["/stream", "/stream"])
            self.assertAlmostEqual(src.read().mean(), 130., delta=3.)
        finally:
            later.set()
            disconnect.set()
            finish.set()
            src.close()
            server.shutdown()
            server.server_close()
            worker.join()

    def test_video_advances_at_recorded_rate_and_loops(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "sample.avi")
            video = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), 5., (48, 32))
            self.assertTrue(video.isOpened())
            for value in (20, 100, 180):
                video.write(np.full((32,48,3), value, np.uint8))
            video.release()
            src = make_source({"source": "video", "video_path": path})
            try:
                with patch("refind.capture.time.monotonic", side_effect=[10, 10, 10.45, 10.68]):
                    self.assertAlmostEqual(float(src.read().mean()), 20, delta=3)
                    self.assertAlmostEqual(float(src.read().mean()), 180, delta=3)
                    self.assertAlmostEqual(float(src.read().mean()), 20, delta=3)
            finally:
                src.close()
