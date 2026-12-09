"""Host tests use a local HTTP board double and a native build of the firmware gate."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs

from refind.actuator import Actuator


class TestActuator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, data, code=200):
                raw = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_GET(self):
                s = self.server
                if s.fault == "down":
                    return self.reply({}, 503)
                self.reply({"protocol": 1, "servo_ready": True, "boot_id": s.boot, "session": s.session,
                            "uptime_ms": int(time.monotonic() * 1000) & 0xffffffff})

            def do_POST(self):
                s = self.server
                fields = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
                if self.headers.get("X-ReFind-Token") != "test":
                    return self.reply({}, 403)
                if self.path == "/session":
                    s.session = f"s{s.sessions}"
                    s.sessions += 1
                    return self.reply({"boot_id": s.boot, "session": s.session})
                if fields.get("session") != s.session or fields.get("boot_id") != s.boot:
                    return self.reply({}, 409)
                s.commands.append(fields)
                cmd = fields["session"] + "-" + fields["seq"]
                if s.fault == "timeout":
                    time.sleep(.4)
                self.reply({"ok": True, "boot_id": s.boot, "session": s.session,
                            "command_id": "wrong" if s.fault == "wrong_ack" else cmd})

        cls.board = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.board.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.board.shutdown()
        cls.board.server_close()
        cls.thread.join(1)

    def setUp(self):
        b = self.board
        b.fault = None
        b.sessions, b.session, b.commands, b.boot = 0, "", [], "boot-a"
        self.client = Actuator({"actuator": "http", "actuator_url": f"http://127.0.0.1:{b.server_port}",
                                "actuator_token": "test", "actuator_timeout": .24})

    def test_ack_and_range(self):
        self.assertTrue(self.client.poll()["online"])
        for angle in (181, -1, float("nan")):
            self.assertFalse(self.client.point("center", angle)["ok"])
        self.assertTrue(self.client.point("center", 90)["ok"])
        self.assertEqual(len(self.board.commands), 1)

    def test_disconnect_no_replay(self):
        old = self.client.poll()["generation"]
        self.board.fault = "down"
        self.assertFalse(self.client.point("left", 60)["ok"])
        self.board.fault = None
        self.assertTrue(self.client.poll()["online"])
        self.assertFalse(self.client.point("left", 60, expected_generation=old)["ok"])
        self.assertEqual(self.board.commands, [])
        self.assertTrue(self.client.point("right", 120)["ok"])

    def test_boot_change_before_post(self):
        self.client.poll()
        self.board.boot = "boot-b"
        self.assertFalse(self.client.point("left", 60)["ok"])
        self.assertEqual(self.board.commands, [])
        self.assertTrue(self.client.point("idle", 90)["ok"])

    def test_guard_cancels_before_board_post(self):
        generation = self.client.poll()["generation"]
        result = self.client.point("left", 60, expected_generation=generation, guard=lambda: False)
        self.assertFalse(result["ok"])
        self.assertEqual(self.board.commands, [])

    def test_lost_and_wrong_ack_never_repeat(self):
        for fault in ("timeout", "wrong_ack"):
            self.client.poll()
            self.board.fault = fault
            count = len(self.board.commands)
            self.assertFalse(self.client.point("right", 120)["ok"])
            self.board.fault = None
            self.assertTrue(self.client.poll()["online"])
            self.assertEqual(len(self.board.commands), count + 1)

    def test_sim_identifies_itself(self):
        sim = Actuator({"actuator": "sim"})
        self.assertEqual(sim.point("idle", 80)["mode"], "sim")
        self.assertEqual(sim.poll()["last_angle"], 80)


class TestFirmwareGate(unittest.TestCase):
    def test_native_firmware_command_gate(self):
        compiler = shutil.which(os.getenv("CXX", "g++"))
        if not compiler:
            self.skipTest("native C++ compiler unavailable")
        try:
            subprocess.run([compiler, "--version"], capture_output=True, check=True)
        except (OSError, subprocess.CalledProcessError):
            self.skipTest("native C++ compiler cannot launch; set CXX to a working compiler")
        folder = Path(__file__).resolve().parents[1] / "firmware" / "ReFindNode"
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "gate.exe"
            program = r'''
#include "CommandGate.h"
#include <cassert>
int main() {
  assert(commandDecision(500,700,1,0,false) == Decision::apply);
  assert(commandDecision(500,400,2,1,false) == Decision::reject);
  assert(commandDecision(500,2501,2,1,false) == Decision::reject);
  assert(commandDecision(500,600,2,2,true) == Decision::acknowledgeOnly);
  assert(commandDecision(500,600,2,2,false) == Decision::reject);
  assert(commandDecision(500,600,1,2,true) == Decision::reject);
  assert(commandDecision(0xfffffff0u,0x20u,3,2,false) == Decision::apply);
}
'''
            subprocess.run([compiler, "-std=c++11", "-x", "c++", "-", "-I", str(folder), "-o", str(target)],
                           input=program, text=True, check=True)
            subprocess.run([str(target)], check=True)
