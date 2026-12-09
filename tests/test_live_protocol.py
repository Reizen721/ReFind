"""Local wire integration. The camera, model provider and board below are HTTP fixtures."""

import base64
import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import cv2
import numpy as np
from fastapi.testclient import TestClient

from refind.config import DEFAULTS
from refind.web import create_app


def jpeg(image):
    ok, encoded = cv2.imencode(".jpg", image)
    if not ok:
        raise ValueError("fixture JPEG encode failed")
    return encoded.tobytes()


def decode_part(part):
    url = part["image_url"]["url"]
    prefix = "data:image/jpeg;base64,"
    if not url.startswith(prefix):
        raise ValueError("expected JPEG data URL")
    data = base64.b64decode(url[len(prefix):], validate=True)
    frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        raise ValueError("fixture received unreadable JPEG")
    return frame


def locate_synthetic_items(parts):
    """Use the 5 reference tiles and current pixels; return the provider's normal JSON schema."""
    desktop = decode_part(parts[-1])
    height, width = desktop.shape[:2]
    if (height, width) != (200, 320):
        raise ValueError("expected camera desktop as final model input")
    evidence = {}
    rows = []
    for i in range(1, len(parts) - 2, 2):
        text = parts[i]["text"]
        profile = json.loads(text[text.index("{"):])
        board = decode_part(parts[i + 1])
        if board.shape[:2] != (480, 960):
            raise ValueError("expected three-column registration contact sheet")
        centers = [board[120 + (n // 3) * 240, 160 + (n % 3) * 320] for n in range(5)]
        channel = int(np.argmax(centers[0]))
        if not all(int(np.argmax(pixel)) == channel and int(np.ptp(pixel)) > 120 for pixel in centers):
            raise ValueError("all five submitted reference pictures must contribute")
        others = [n for n in range(3) if n != channel]
        mask = (desktop[:, :, channel] > 190) & np.all(desktop[:, :, others] < 85, axis=2)
        ys, xs = np.nonzero(mask)
        if len(xs) < 30:
            raise ValueError("registered color is missing from the actual camera payload")
        evidence[profile["id"]] = len(centers)
        rows.append({"item_id": profile["id"], "status": "visible",
                     "center": [float(xs.mean()/width), float(ys.mean()/height)],
                     "reason": "localhost fixture matched the five reference patches"})
    return evidence, rows


class ProtocolFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, raw, content_type="application/json", status=200):
        if not isinstance(raw, bytes):
            raw = json.dumps(raw).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        service = self.server
        if self.path == "/snapshot":
            service.frame_count += 1
            return self.reply(service.image, "image/jpeg")
        if self.path == "/health":
            return self.reply({"protocol": 1, "servo_ready": True, "boot_id": "board-fixture",
                               "session": service.session, "uptime_ms": int(time.monotonic()*1000) & 0xffffffff})
        self.reply({}, status=404)

    def do_POST(self):
        service = self.server
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/v1/chat/completions":
            if self.headers.get("Authorization") != "Bearer fixture-secret":
                return self.reply({}, status=401)
            try:
                payload = json.loads(body)
                if payload["model"] != "loopback-image-fixture":
                    raise ValueError("unexpected model name")
                evidence, rows = locate_synthetic_items(payload["messages"][0]["content"])
            except (KeyError, ValueError, IndexError) as exc:
                service.errors.append(str(exc))
                return self.reply({}, status=422)
            service.calls.append(evidence)
            content = json.dumps({"observations": rows})
            return self.reply({"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
        if self.headers.get("X-ReFind-Token") != "fixture-board-token":
            return self.reply({}, status=403)
        fields = {key: vals[0] for key, vals in parse_qs(body.decode()).items()}
        if fields.get("boot_id") != "board-fixture":
            return self.reply({}, status=409)
        if self.path == "/session":
            service.session = "session-local"
            return self.reply({"boot_id": "board-fixture", "session": service.session})
        if self.path == "/point" and fields.get("session") == service.session:
            service.commands.append(fields)
            command_id = f'{service.session}-{fields["seq"]}'
            return self.reply({"ok": True, "boot_id": "board-fixture", "session": service.session,
                               "command_id": command_id})
        self.reply({}, status=404)


class LiveProtocolTests(unittest.TestCase):
    def test_registered_photos_to_http_model_to_board_ack(self):
        profiles = [("钥匙", "家门的那串", "left", 38),
                    ("眼镜盒", "装眼镜的盒子", "center", 91),
                    ("转接头", "接显示器的那个", "right", 143)]
        frame = np.full((200, 320, 3), 183, np.uint8)
        uploads = []
        for channel, x in enumerate((42, 161, 277)):
            color = tuple(235 if c == channel else 30 for c in range(3))
            cv2.circle(frame, (x, 88), 14, color, -1)
            images = []
            for i in range(5):
                ref = np.full((82, 104, 3), 200, np.uint8)
                cv2.ellipse(ref, (52, 41), (20, 10), i*34, 0, 360, color, -1)
                images.append(("photos", (f"orientation-{i}.jpg", jpeg(ref), "image/jpeg")))
            uploads.append(images)
        service = ThreadingHTTPServer(("127.0.0.1", 0), ProtocolFixture)
        service.image = jpeg(frame)
        service.frame_count, service.session = 0, ""
        service.calls, service.commands, service.errors = [], [], []
        thread = threading.Thread(target=service.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(service.server_close)
        self.addCleanup(service.shutdown)
        base = f"http://127.0.0.1:{service.server_port}"
        with tempfile.TemporaryDirectory() as folder:
            settings = {
                **DEFAULTS, "source": "http", "snapshot_url": base + "/snapshot", "model_mode": "api",
                "model_url": base + "/v1/chat/completions", "model_key": "fixture-secret",
                "model_name": "loopback-image-fixture", "actuator": "http", "actuator_url": base,
                "actuator_token": "fixture-board-token", "data_dir": folder, "capture_interval": .05,
                "stable_s": .05, "retry_s": .15, "model_min_interval": .05, "query_wait": 4.,
            }
            with TestClient(create_app(settings)) as app:
                self.assertEqual(app.get("/api/items").json(), [])
                ids = []
                for (name, alias, *_), pictures in zip(profiles, uploads):
                    registered = app.post("/api/items", data={"name": name, "aliases": alias,
                                          "description": "本机协议夹具的彩色椭圆"}, files=pictures)
                    self.assertEqual(registered.status_code, 201, registered.text)
                    ids.append(registered.json()["id"])
                calibration = app.get("/api/calibration").json()
                calibration["angles"].update({p[2]: p[3] for p in profiles})
                saved = app.put("/api/calibration", json=calibration)
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertGreater(saved.json()["version"], 1)
                self.assertEqual(app.get("/api/status").json()["run_mode"], "live")
                self.assertFalse(service.commands)
                for i, (_, alias, zone, angle) in enumerate(profiles):
                    response = app.post("/api/query", json={"text": f"{alias}放哪了？"})
                    self.assertEqual(response.status_code, 200, response.text)
                    result = response.json()
                    self.assertEqual(result["state"], "current", (result, service.errors))
                    self.assertEqual((result["item"]["id"], result["zone"]), (ids[i], zone))
                    self.assertEqual(result["evidence"]["calibration_version"], saved.json()["version"])
                    self.assertEqual(result["evidence"]["source"], "http")
                    action = result["action"]
                    self.assertTrue(action["ok"], action)
                    self.assertEqual((action["mode"], action["command_id"]), ("http", f"session-local-{i+1}"))
                    self.assertEqual((service.commands[i]["zone"], float(service.commands[i]["angle"])), (zone, angle))
                    evidence = app.get(result["evidence"]["evidence_url"])
                    self.assertEqual(evidence.headers["content-type"], "image/jpeg")
                self.assertGreater(service.frame_count, 1)
                self.assertIn(dict.fromkeys(ids, 5), service.calls)
                self.assertEqual(service.errors, [])
                self.assertEqual(len(service.commands), 3)
