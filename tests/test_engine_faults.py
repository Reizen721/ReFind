"""Drive the real observation threads and SQLite through deterministic device faults."""

import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from refind.config import DEFAULTS
from refind.engine import Engine


class Gate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self):
        self.entered.set()
        if not self.release.wait(5):
            raise TimeoutError("test gate did not receive the release signal")


class Camera:
    def __init__(self):
        self.offline = threading.Event()
        self.level = 40
        self.next_gate = None

    def read(self):
        gate, self.next_gate = self.next_gate, None
        if gate:
            gate.pause()
        if self.offline.is_set():
            raise OSError("camera disconnected")
        return np.full((96, 160, 3), self.level, np.uint8)

    def close(self):
        pass


class Recognizer:
    def __init__(self):
        self.next_gate = None
        self.timeout = threading.Event()

    def __call__(self, image, items, calibration, settings):
        gate, self.next_gate = self.next_gate, None
        if gate:
            gate.pause()
        if self.timeout.is_set():
            raise TimeoutError("model timed out")
        # The two controlled pixel intensities stand for two independently observable scenes.
        zone = "left" if int(image[0, 0, 0]) < 100 else "right"
        return [dict(item_id=item["id"], status="visible", zone=zone) for item in items]


class Pointer:
    def __init__(self):
        self.generation = 1
        self.online = True
        self.commands = []
        self.next_gate = None

    def poll(self):
        return {"online": self.online, "generation": self.generation}

    def point(self, zone, angle, *, expected_generation, guard):
        gate, self.next_gate = self.next_gate, None
        if gate:
            gate.pause()
        if not self.online or expected_generation != self.generation or not guard():
            return {"ok": False, "detail": "stale or disconnected"}
        self.commands.append((zone, angle))
        return {"ok": True, "command_id": len(self.commands)}


class EngineFaultTests(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory()
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.gates = []
        self.camera = Camera()
        self.model = Recognizer()
        self.pointer = Pointer()
        config = {
            **DEFAULTS, "data_dir": self.files.name, "capture_interval": 0.02,
            "stable_s": 0.02, "model_min_interval": 0.02, "retry_s": 0.20,
            "query_wait": 2.5, "frame_max_age": 0.4,
        }
        self.engine = Engine(config, source=self.camera, recognizer=self.model, actuator=self.pointer)

    def tearDown(self):
        for gate in self.gates:
            gate.release.set()
        self.engine.close()
        self.pool.shutdown(wait=True)
        self.files.cleanup()

    def gate_next(self, component):
        gate = Gate()
        self.gates.append(gate)
        component.next_gate = gate
        return gate

    def until(self, predicate):
        with self.engine.cv:
            self.assertTrue(self.engine.cv.wait_for(predicate, timeout=3), self.engine.status())

    def stable_current(self):
        self.until(lambda: self.engine.current is not None and self.engine.device["online"])
        return self.engine.current

    def query(self):
        return self.engine.query("我的钥匙在哪里？")

    def start_pending_query(self):
        with self.engine.cv:
            before = self.engine.intent
            response = self.pool.submit(self.query)
            self.assertTrue(self.engine.cv.wait_for(lambda: self.engine.intent > before, timeout=2))
        return response

    def test_move_during_inference_rejects_old_write_and_direction(self):
        gate = self.gate_next(self.model)
        self.engine.start()
        self.assertTrue(gate.entered.wait(2))
        original = self.engine.status()["scene_version"]
        response = self.start_pending_query()
        self.camera.level = 210
        self.until(lambda: self.engine.scene > original)
        gate.release.set()
        result = response.result(3)
        self.assertEqual((result["state"], result["zone"]), ("current", "right"))
        self.assertEqual(self.pointer.commands, [("right", 135)])
        self.assertGreaterEqual(self.engine.status()["discarded"], 1)
        self.assertTrue(all(row["scene_version"] > original for row in self.engine.store.timeline()))

    def test_disconnect_preserves_evidence_and_reconnect_requires_new_action(self):
        self.engine.start()
        evidence = self.stable_current()
        self.camera.offline.set()
        self.until(lambda: not self.engine.camera["online"])
        reply = self.query()
        self.assertEqual(reply["state"], "history")
        self.assertEqual(reply["evidence"]["id"], evidence["id"])
        self.assertEqual(reply["evidence"]["captured_at"], evidence["captured_at"])
        self.assertFalse(reply["action"]["ok"])
        self.camera.level = 210
        self.camera.offline.clear()
        self.assertNotEqual(self.stable_current()["id"], evidence["id"])
        self.assertEqual(self.pointer.commands, [])
        self.assertTrue(self.query()["action"]["ok"])
        self.assertEqual(self.pointer.commands, [("right", 135)])

    def test_silent_camera_stall_requires_new_observation_after_resume(self):
        self.engine.start()
        previous = self.stable_current()
        frame = self.gate_next(self.camera)
        self.assertTrue(frame.entered.wait(2))
        # No exception / empty packet; camera is merely too slow to provide the next snapshot.
        expire = self.engine.last_frame + self.engine.s["frame_max_age"] - time.monotonic() + .03
        threading.Event().wait(max(0., expire))
        self.assertFalse(self.engine.status()["camera"]["online"])
        self.assertEqual(self.query()["state"], "history")
        model = self.gate_next(self.model)
        frame.release.set()
        self.assertTrue(model.entered.wait(2), "camera resumed but old evidence was reused without inference")
        self.assertIsNone(self.engine.current)
        model.release.set()
        self.assertNotEqual(self.stable_current()["id"], previous["id"])
        self.assertFalse(self.pointer.commands)

    def test_model_timeout_serves_history_then_reacquires_without_pointing(self):
        self.engine.start()
        previous = self.stable_current()
        self.model.timeout.set()
        self.camera.level = 210
        self.until(lambda: not self.engine.model["online"] and self.engine.error_at > 0)
        reply = self.query()
        self.assertEqual(reply["state"], "history")
        self.assertEqual(reply["evidence"]["id"], previous["id"])
        self.assertFalse(reply["action"]["ok"])
        self.model.timeout.clear()
        updated = self.stable_current()
        self.assertGreater(updated["scene_version"], previous["scene_version"])
        self.assertEqual(self.engine.store.last_seen("keys")["zone"], "right")
        self.assertFalse(self.pointer.commands)

    def test_recalibration_discards_running_inference(self):
        gate = self.gate_next(self.model)
        self.engine.start()
        self.assertTrue(gate.entered.wait(2))
        old = self.engine.cal
        new = self.engine.calibrate({**old, "left_deg": -30, "angles": {**old["angles"], "left": 36}})
        gate.release.set()
        current = self.stable_current()
        self.assertEqual(current["calibration_version"], new["version"])
        self.assertGreaterEqual(self.engine.status()["discarded"], 1)
        self.assertTrue(all(row["calibration_version"] == new["version"] for row in self.engine.store.timeline()))
        self.assertTrue(self.query()["action"]["ok"])
        self.assertEqual(self.pointer.commands, [("left", 36)])

    def test_pointer_guard_checks_scene_after_network_handshake(self):
        self.engine.start()
        evidence = self.stable_current()
        gate = self.gate_next(self.pointer)
        reply = self.pool.submit(self.query)
        self.assertTrue(gate.entered.wait(2))
        self.camera.level = 210
        self.until(lambda: self.engine.scene > evidence["scene_version"])
        gate.release.set()
        result = reply.result(2)
        self.assertNotEqual(result["state"], "current")
        self.assertFalse(result["action"]["ok"])
        self.assertEqual(self.pointer.commands, [])
        self.assertEqual(self.query()["zone"], "right")

    def test_new_actuator_session_requires_fresh_query(self):
        self.engine.start()
        self.stable_current()
        gate = self.gate_next(self.pointer)
        pending = self.pool.submit(self.query)
        self.assertTrue(gate.entered.wait(2))
        self.pointer.online = False
        self.pointer.generation += 1
        self.until(lambda: not self.engine.device["online"])
        gate.release.set()
        self.assertFalse(pending.result(2)["action"]["ok"])
        self.pointer.online = True
        self.pointer.generation += 1
        self.until(lambda: self.engine.device["online"])
        self.assertFalse(self.pointer.commands)
        self.assertTrue(self.query()["action"]["ok"])
        self.assertEqual(self.pointer.commands, [("left", 45)])

    def test_found_cancels_pending_query(self):
        gate = self.gate_next(self.model)
        self.engine.start()
        self.assertTrue(gate.entered.wait(2))
        self.until(lambda: self.engine.device["online"])
        reply = self.start_pending_query()
        self.assertTrue(self.engine.found()["action"]["ok"])
        self.assertEqual(reply.result(2)["state"], "uncertain")
        gate.release.set()
        self.stable_current()
        self.assertEqual(self.pointer.commands, [("idle", 90)])
