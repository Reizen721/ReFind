from queue import Empty, Queue
import threading

import pytest

from refind.mobile_controller import QtSteamMobileController


class FakeBoard:
    def __init__(self, *, armed=True, stop_replies=True):
        self.armed = armed
        self.stop_replies = stop_replies
        self.output = Queue()
        self.commands = []
        self.active = None
        self.moving = threading.Event()

    def emit(self, message):
        for b in (message + "\r\n").encode("ascii"):
            self.output.put(bytes([b]))

    def write(self, command):
        op, session, sequence, *args = command.decode("ascii").split()
        self.commands.append((op, session, sequence, *args))
        calibration = "ARMED" if self.armed else "LOCKED"
        if op == "Q":
            self.emit(f"READY {session} {sequence} {calibration}")
        if op == "P":
            self.emit(f"STATUS {session} {sequence} {calibration}")
        if op == "D":
            self.active = (session, sequence)
            self.moving.set()
        if op == "S" and self.stop_replies:
            if self.active:
                active_session, active_sequence = self.active
                self.active = None
                self.emit(f"CANCELLED {active_session} {active_sequence}")
            self.emit(f"STOPPED {session} {sequence}")
        return len(command)

    def read(self, size):
        try:
            return self.output.get(timeout=0.02)
        except Empty:
            return b""

    def close(self):
        pass


def start_drive(controller, left, right, duration_ms):
    result = Queue()

    def run():
        try:
            controller.drive(left, right, duration_ms)
        except (OSError, RuntimeError, ValueError) as exc:
            result.put(exc)
        else:
            result.put(None)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return result


def test_waits_for_matching_movement_completion():
    board = FakeBoard()
    controller = QtSteamMobileController("COM11", _factory=lambda port: board)
    try:
        result = start_drive(controller, 0.16, -0.25, 240)
        assert board.moving.wait(0.5)
        _, session, sequence, *args = board.commands[-1]
        assert args == ["160", "-250", "240"]
        wrong_session = "00000000" if session == "ffffffff" else "ffffffff"
        board.emit(f"DONE {wrong_session} {sequence}")
        controller.status()
        assert result.empty()
        board.active = None
        board.emit(f"DONE {session} {sequence}")
        assert result.get(timeout=0.5) is None
    finally:
        controller.close()


def test_stop_cancels_inflight_and_cancelled_drive_does_not_write():
    board = FakeBoard()
    controller = QtSteamMobileController("COM11", _factory=lambda port: board)
    cancelled = threading.Event()
    try:
        result = start_drive(controller, 0.25, 0.25, 500)
        assert board.moving.wait(0.5)
        cancelled.set()
        controller.stop()
        assert isinstance(result.get(timeout=0.5), RuntimeError)
        with pytest.raises(RuntimeError, match="取消"):
            controller.drive(0.25, 0.25, 500, cancel=cancelled)
        assert [command[0] for command in board.commands] == ["Q", "D", "S"]
    finally:
        controller.close()


def test_locked_board_can_stop_and_report_status_but_cannot_drive():
    board = FakeBoard(armed=False)
    controller = QtSteamMobileController("COM11", _factory=lambda port: board)
    try:
        assert not controller.status()["ready"]
        with pytest.raises(RuntimeError, match="校准锁定"):
            controller.drive(0.4, 0.4, 300)
        controller.stop()
        assert [command[0] for command in board.commands] == ["Q", "P", "S"]
    finally:
        controller.close()


def test_unconfirmed_stop_prevents_further_movement():
    board = FakeBoard(stop_replies=False)
    controller = QtSteamMobileController("COM11", _factory=lambda port: board)
    try:
        with pytest.raises(TimeoutError):
            controller.stop()
        with pytest.raises(RuntimeError, match="停止状态未确认"):
            controller.drive(0.25, 0.25, 240)
        assert [command[0] for command in board.commands] == ["Q", "S"]
    finally:
        controller.close()
