import base64
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np

from refind.vision import VisionError, _interpret, recognize


CAL = {"origin_x": .5, "origin_y": .96, "left_deg": -23, "right_deg": 23}


class VisionTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.image = np.full((240, 400, 3), 170, np.uint8)
        cv2.circle(self.image, (60, 100), 14, (30, 100, 220), -1)
        ref = Path(folder.name) / "参考01.jpg"
        cv2.imencode(".jpg", self.image[80:120, 40:80])[1].tofile(ref)
        self.item = {"id": "keys", "name": "钥匙", "aliases": ["铜钥匙"],
                     "description": "橙色挂绳", "photos": [str(ref)] * 5}

    def test_motion_cover_and_duplicate(self):
        def read(image):
            row, = recognize(image, [self.item], CAL, {"model_mode": "demo"})
            return row["status"], row["zone"]

        self.assertEqual(read(self.image), ("visible", "left"))
        other_side = cv2.flip(self.image, 1)
        self.assertEqual(read(other_side), ("visible", "right"))
        combined = self.image.copy()
        combined[:, 200:] = other_side[:, 200:]
        self.assertEqual(read(combined), ("uncertain", None))
        covered = np.full_like(self.image, 170)
        self.assertEqual(read(covered), ("absent", None))

    def test_real_client_sends_photos_and_scene_to_http_fixture(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                captured.update(json.loads(data))
                rows = [{"item_id": "keys", "status": "visible", "center": [.15, .42],
                         "reason": "橙色挂绳形状一致"}]
                completion = {"choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps({"observations": rows})}}]}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(completion).encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        settings = {"model_mode": "api", "model_key": "fixture-key",
                    "model_url": f"http://127.0.0.1:{server.server_port}/chat/completions",
                    "model_name": "test-multimodal-model"}
        visible, = recognize(self.image, [self.item], CAL, settings)
        self.assertEqual((visible["status"], visible["zone"]), ("visible", "left"))
        self.assertEqual(captured["model"], settings["model_name"])
        parts = captured["messages"][0]["content"]
        self.assertTrue(any("铜钥匙" in part.get("text", "") for part in parts))
        jpgs = [part["image_url"]["url"].split(",", 1)[1] for part in parts if part["type"] == "image_url"]
        decoded = [cv2.imdecode(np.frombuffer(base64.b64decode(jpg), np.uint8), cv2.IMREAD_COLOR) for jpg in jpgs]
        self.assertEqual([image.shape[:2] for image in decoded], [(480, 960), (240, 400)])

    def test_provider_response_is_conservative(self):
        def parse(row):
            return _interpret({"observations": [row]}, [self.item], CAL)[0]

        for center in ([], [True, .1], [1.01, .5], [float("nan"), .5], ["0.5", .6]):
            with self.subTest(center=center):
                row = parse({"item_id": "keys", "status": "visible", "reason": "可疑", "center": center})
                self.assertEqual((row["status"], row["zone"]), ("uncertain", None))
        contradictory = parse({"item_id": "keys", "status": "absent", "center": [.4, .5]})
        self.assertEqual(contradictory["status"], "uncertain")
        for reason in (None, "", "   ", 12):
            with self.subTest(absent_reason=reason):
                row = parse({"item_id": "keys", "status": "absent", "center": None, "reason": reason})
                self.assertEqual((row["status"], row["zone"]), ("uncertain", None))
        absent = parse({"item_id": "keys", "status": "absent", "center": None,
                        "reason": "当前清晰画面内未见对应形状及橙色挂绳"})
        self.assertEqual((absent["status"], absent["zone"]), ("absent", None))
        missing, = _interpret({"observations": []}, [self.item], CAL)
        self.assertEqual(missing["status"], "uncertain")
        entry = {"item_id": "keys", "status": "absent", "center": None}
        for rows in ([dict(entry, item_id="unknown")], [entry, entry], [dict(entry, status="maybe")]):
            with self.subTest(rows=rows), self.assertRaises(VisionError):
                _interpret({"observations": rows}, [self.item], CAL)

    def test_missing_key_and_missing_refs(self):
        with self.assertRaisesRegex(VisionError, "密钥"):
            recognize(self.image, [self.item], CAL, {"model_mode": "api"})
        row, = recognize(self.image, [dict(self.item, photos=[])], CAL, {"model_mode": "api"})
        self.assertEqual((row["status"], row["zone"]), ("uncertain", None))

    def test_http_error_and_timeout(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/slow":
                    time.sleep(.35)
                self.send_response(503)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        settings = {"model_mode": "api", "model_key": "fixture-key", "model_timeout": .12,
                    "model_url": f"http://127.0.0.1:{server.server_port}/slow"}
        with self.assertRaisesRegex(VisionError, "超时"):
            recognize(self.image, [self.item], CAL, settings)
        settings["model_url"] = f"http://127.0.0.1:{server.server_port}/unavailable"
        with self.assertRaisesRegex(VisionError, "503"):
            recognize(self.image, [self.item], CAL, settings)


if __name__ == "__main__":
    unittest.main()
