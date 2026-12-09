"""Offline camera-to-DeepSeek-schema-to-QTSTEAM motion checks."""

import base64
import json
import tempfile
import unittest
from unittest.mock import patch

import cv2
import numpy as np
from fastapi.testclient import TestClient

from refind.config import DEFAULTS
from refind.engine import Engine
from refind.qtsteam import QtSteamActuator
from refind.web import create_app


class Camera:
    def __init__(self):
        self.object_x = 96

    def read(self):
        image = np.full((120, 192, 3), 175, np.uint8)
        object_x = self.object_x
        if object_x is not None:
            cv2.circle(image, (object_x, 64), 12, (30, 30, 230), -1)
        return image

    def close(self):
        pass


class SerialBoard:
    def __init__(self):
        self.commands = []
        self.reply = bytearray()
        self.challenge = None

    def write(self, data):
        action, nonce = data.rstrip(b"\n").split(b" ")
        if action == b"Q":
            self.challenge = nonce
            self.reply.extend(b"REFIND_QT 1 " + nonce + b"\n")
        elif action == b"F" and nonce == self.challenge:
            self.challenge = None
            self.commands.append("forward")
            self.reply.extend(b"DONE " + nonce + b"\n")
        return len(data)

    def read(self, size):
        fragment = bytes(self.reply[:size])
        del self.reply[:size]
        return fragment

    def close(self):
        pass


def model_completion(url, key, payload, timeout):
    parts = payload["messages"][0]["content"]
    image_url = parts[-1]["image_url"]["url"]
    encoded = base64.b64decode(image_url.split(",", 1)[1], validate=True)
    frame = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
    if frame is None or frame.shape != (120, 192, 3):
        raise ValueError("visual request is missing the source frame")
    ys, xs = np.nonzero((frame[:, :, 2] > 200) & (frame[:, :, 1] < 70))
    if len(parts) == 2:
        return {"objects": [{"name": "钥匙", "position": "中"}] if len(xs) else []}
    profile_text = parts[1]["text"]
    item_id = json.loads(profile_text[profile_text.index("{"):])["id"]
    if not len(xs):
        return {"observations": [{"item_id": item_id, "status": "absent", "center": None,
                                  "reason": "clear fixture frame contains no matching red object"}]}
    center = [float(xs.mean()) / frame.shape[1], float(ys.mean()) / frame.shape[0]]
    return {"observations": [{"item_id": item_id, "status": "visible",
                              "center": center, "reason": "matched red object fixture"}]}


class QTSteamPipelineTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.model = self.enterContext(patch("refind.vision._completion", side_effect=model_completion))
        self.camera = Camera()
        self.controller = SerialBoard()
        settings = {**DEFAULTS, "source": "http", "model_mode": "api",
                    "model_key": "offline-fixture", "actuator": "qtsteam",
                    "qtsteam_port": "COM11", "data_dir": folder, "capture_interval": 0.03,
                    "stable_s": 0.04, "model_min_interval": 0.05, "query_wait": 2.0}
        driver = QtSteamActuator(settings, factory=lambda *args: self.controller)
        self.engine = Engine(settings, source=self.camera, actuator=driver)
        self.client = self.enterContext(TestClient(create_app(engine=self.engine)))

    def wait_for(self, predicate):
        with self.engine.cv:
            self.assertTrue(self.engine.cv.wait_for(predicate, timeout=4), self.engine.status())

    def register_and_calibrate(self):
        valid, jpeg = cv2.imencode(".jpg", self.camera.read()[48:80, 80:112])
        self.assertTrue(valid)
        response = self.client.post("/api/items", data={"name": "钥匙"},
                                    files=[("photos", ("keys.jpg", jpeg.tobytes(), "image/jpeg"))])
        self.assertEqual(response.status_code, 201, response.text)
        self.item_id = response.json()["id"]
        calibration = self.client.get("/api/calibration").json()
        response = self.client.put("/api/calibration", json=calibration)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertGreater(response.json()["version"], 1)
        self.wait_for(lambda: self.engine.current is not None and self.engine.device["online"])

    def query(self):
        response = self.client.post("/api/query", json={"item_id": self.item_id})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def confirm(self, token):
        response = self.client.post("/api/move/confirm", json={"confirmation_id": token})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_current_center_evidence_requires_explicit_one_shot_confirmation(self):
        self.register_and_calibrate()
        result = self.query()
        self.assertEqual((result["state"], result["zone"]), ("current", "center"))
        self.assertGreater(self.model.call_count, 0)
        evidence = self.client.get(result["evidence"]["evidence_url"])
        self.assertEqual(evidence.headers["content-type"], "image/jpeg")
        action = result["action"]
        self.assertEqual((action["ok"], action["kind"], action["requires_confirmation"]),
                         (False, "forward", True))
        self.assertIsInstance(action["confirmation_id"], str)
        self.assertTrue(action["confirmation_id"])
        self.assertEqual(self.controller.commands, [])
        self.assertTrue(self.confirm(action["confirmation_id"])["ok"])
        self.assertFalse(self.confirm(action["confirmation_id"])["ok"])
        self.assertEqual(self.controller.commands, ["forward"])

    def test_new_scene_blocks_prior_confirmation_and_absence_only_returns_history(self):
        self.register_and_calibrate()
        token = self.query()["action"]["confirmation_id"]
        self.camera.object_x = None
        self.wait_for(lambda: self.engine.current is not None
                      and self.engine.current["observations"][0]["status"] == "absent")
        self.assertFalse(self.confirm(token)["ok"])
        result = self.query()
        self.assertEqual((result["state"], result["zone"]), ("history", "center"))
        self.assertFalse(result.get("action", {}).get("confirmation_id"))
        self.assertEqual(self.controller.commands, [])

    def test_side_target_remains_visible_without_forward_offer(self):
        self.register_and_calibrate()
        self.camera.object_x = 35
        self.wait_for(lambda: self.engine.current is not None
                      and self.engine.current["observations"][0]["zone"] == "left")
        result = self.query()
        self.assertEqual((result["state"], result["zone"]), ("current", "left"))
        self.assertFalse(result.get("action", {}).get("confirmation_id"))
        self.assertEqual(self.controller.commands, [])

    def test_expired_confirmation_never_reaches_the_board(self):
        self.register_and_calibrate()
        token = self.query()["action"]["confirmation_id"]
        with self.engine.cv:
            self.engine.pending_move["expires"] = 0.0
        self.assertFalse(self.confirm(token)["ok"])
        self.assertEqual(self.controller.commands, [])

    def test_diagnostic_recognition_without_catalog_never_moves_or_adds_evidence(self):
        self.wait_for(lambda: self.engine.camera["online"] and self.engine.stable)
        response = self.client.post("/api/camera/recognize")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["objects"], [{"name": "钥匙", "position": "中"}])
        self.assertEqual(response.json()["scene_version"], self.engine.scene)
        self.assertTrue(self.engine.model["online"])
        self.assertEqual(self.client.get("/api/timeline").json(), [])
        self.assertEqual(self.controller.commands, [])
