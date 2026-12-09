"""Exercise the USB protocol with an in-memory board, never a COM device."""

from collections import deque
import re
import time
import unittest
from unittest.mock import patch

from refind.qtsteam import QtSteamActuator


class BoardDouble:
    def __init__(self):
        self.replies = deque()
        self.writes = []
        self.identity = b"REFIND_QT 1 "
        self.ack = b"DONE "
        self.boot_on_probe = False
        self.closed = 0

    def open(self, port, baudrate, timeout):
        assert port == "COM_TEST"
        assert baudrate == 9600
        assert timeout > 0
        return self

    def write(self, data):
        assert re.fullmatch(rb"[QF] [a-su-z]{12}\n", data), data
        self.writes.append(data)
        cmd, nonce = data.split()
        if cmd == b"Q":
            if self.boot_on_probe:
                self.replies.append(b"REFIND_QT_BOOT 1\r\n")
                self.boot_on_probe = False
            if self.identity is not None:
                # Yield the reply across multiple reads, as a real driver can.
                self.replies.extend((self.identity, nonce + b"\r\n"))
        elif self.ack is not None:
            self.replies.append(self.ack + nonce + b"\r\n")
        return len(data)

    def read(self, size):
        if self.replies:
            current = self.replies.popleft()
            if len(current) > size:
                self.replies.appendleft(current[size:])
            return current[:size]
        time.sleep(0.001)
        return b""

    def close(self):
        self.closed += 1


class TestQtSteam(unittest.TestCase):
    def setUp(self):
        self.board = BoardDouble()
        self.qt = QtSteamActuator({"qtsteam_port": "COM_TEST", "actuator_timeout": 0.03},
                                  factory=self.board.open)

    def tearDown(self):
        self.qt.close()

    def test_only_handshake_in_poll_and_correlated_ack_in_forward(self):
        state = self.qt.poll()
        self.assertTrue(state["online"])
        self.assertEqual([line[:1] for line in self.board.writes], [b"Q"])
        result = self.qt.forward(expected_generation=state["generation"], guard=lambda: True)
        self.assertTrue(result["ok"], result)
        probe, forward = self.board.writes[-2:]
        self.assertEqual(probe[2:], forward[2:])
        self.assertEqual(result["command_id"], forward.split()[1].decode())
        self.assertFalse(any(re.search(rb"[0-9t]", packet) for packet in self.board.writes))

    def test_nonce_alphabet_omits_the_legacy_single_servo_trigger(self):
        def prefer_legacy_trigger(alphabet):
            self.assertNotIn("t", alphabet)
            return "x"

        with patch("refind.qtsteam.secrets.choice", side_effect=prefer_legacy_trigger):
            self.assertTrue(self.qt.poll()["online"])
        self.assertEqual(self.board.writes, [b"Q xxxxxxxxxxxx\n"])

    def test_wrong_firmware_never_receives_a_motion_command(self):
        self.board.identity = b"REFIND_QT 2 "
        state = self.qt.poll()
        self.assertFalse(state["online"])
        self.assertFalse(self.qt.forward(expected_generation=state["generation"], guard=lambda: True)["ok"])
        self.assertEqual([line[:1] for line in self.board.writes], [b"Q"])

    def test_failed_guard_never_sends_motion(self):
        generation = self.qt.poll()["generation"]
        result = self.qt.forward(expected_generation=generation, guard=lambda: False)
        self.assertFalse(result["ok"])
        self.assertEqual([line[:1] for line in self.board.writes], [b"Q", b"Q"])

    def test_expired_challenge_never_sends_motion(self):
        generation = self.qt.poll()["generation"]

        def late_guard():
            time.sleep(0.76)
            return True

        result = self.qt.forward(expected_generation=generation, guard=late_guard)
        self.assertFalse(result["ok"])
        self.assertIn("过期", result["detail"])
        self.assertEqual([line[:1] for line in self.board.writes], [b"Q", b"Q"])

    def test_reboot_during_probe_invalidates_generation(self):
        generation = self.qt.poll()["generation"]
        self.board.boot_on_probe = True
        result = self.qt.forward(expected_generation=generation, guard=lambda: True)
        self.assertFalse(result["ok"])
        self.assertNotEqual(self.qt.generation, generation)
        self.assertEqual([line[:1] for line in self.board.writes], [b"Q", b"Q"])

    def test_bad_or_missing_ack_never_retries_motion(self):
        for bad_ack in (None, b"WRONG "):
            with self.subTest(ack=bad_ack):
                generation = self.qt.poll()["generation"]
                count = sum(line.startswith(b"F ") for line in self.board.writes)
                self.board.ack = bad_ack
                result = self.qt.forward(expected_generation=generation, guard=lambda: True)
                self.assertFalse(result["ok"])
                self.assertIn("未获确认", result["detail"])
                self.assertTrue(self.qt.poll()["online"])
                self.assertFalse(self.qt.forward(expected_generation=generation, guard=lambda: True)["ok"])
                self.assertEqual(sum(line.startswith(b"F ") for line in self.board.writes), count + 1)
