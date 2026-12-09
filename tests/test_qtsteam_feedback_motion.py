from concurrent.futures import ThreadPoolExecutor
from queue import Empty, Queue
from threading import Event

import pytest

from refind.qtsteam_feedback import QtSteamFeedback


class SimulatedBoard:
    def __init__(self, lock_state="ARMED", *, hold_move=False):
        self.lock_state = lock_state
        self.hold_move = hold_move
        self.requests = []
        self.outgoing = Queue()
        self.drive_written = Event()
        self.held_move_identity = None

    def respond(self, line):
        for byte in (line + "\r\n").encode("ascii"):
            self.outgoing.put(bytes((byte,)))

    def write(self, request):
        command, session, sequence, *arguments = request.decode("ascii").split()
        self.requests.append((command, session, sequence, *arguments))
        identity = f"{session} {sequence}"
        if command == "Q":
            self.respond(f"READY {identity} {self.lock_state}")
        elif command == "H":
            self.respond(f"FEEDBACK {identity} STANDBY SPEAKER OK 332")
        elif command == "P":
            self.respond(f"STATUS {identity} {self.lock_state}")
        elif command == "D":
            if self.hold_move:
                self.held_move_identity = identity
            else:
                self.respond(f"DONE {identity}")
            self.drive_written.set()
        elif command == "S":
            if self.held_move_identity:
                self.respond(f"CANCELLED {self.held_move_identity}")
                self.held_move_identity = None
            self.respond(f"STOPPED {identity}")
        return len(request)

    def read(self, size):
        assert size == 1
        try:
            return self.outgoing.get(timeout=0.005)
        except Empty:
            return b""

    def close(self):
        pass


def adapter(board, transport="bluetooth"):
    settings = {
        "hardware_port": "COM1",
        "hardware_baud": 9600,
        "hardware_transport": transport,
        "actuator_timeout": 0.2,
    }
    return QtSteamFeedback(settings, factory=lambda *args: board)


@pytest.mark.parametrize("direction,wheels", [
    ("forward", ("200", "200")),
    ("backward", ("-200", "-200")),
    ("left", ("-200", "200")),
    ("right", ("200", "-200")),
])
def test_manual_motion_requires_fresh_status_and_sends_one_bounded_pulse(direction, wheels):
    board = SimulatedBoard()
    actuator = adapter(board)
    assert actuator.poll()["distance_cm"] == 33.2

    assert actuator.manual_move(direction)["ok"]

    assert [request[0] for request in board.requests] == ["Q", "H", "P", "D"]
    assert board.requests[-1][3:] == (*wheels, "180")
    assert len({request[1] for request in board.requests}) == 1
    assert [request[2] for request in board.requests] == ["1", "2", "3", "4"]


def test_usb_offline_and_locked_sessions_reject_motion():
    board = SimulatedBoard("LOCKED")
    usb = adapter(board, "usb")
    assert usb.manual_move("forward")["code"] == "bluetooth_required"
    assert usb.manual_stop()["code"] == "bluetooth_required"
    bluetooth = adapter(board)
    assert bluetooth.manual_move("forward")["code"] == "offline"
    assert bluetooth.manual_move("invalid")["code"] == "invalid_direction"
    assert bluetooth.poll()["lock_state"] == "LOCKED"
    assert bluetooth.manual_move("forward")["code"] == "locked"
    assert bluetooth.manual_stop()["ok"]
    assert [request[0] for request in board.requests] == ["Q", "H", "S"]


def test_fresh_locked_reply_disarms_an_armed_connection():
    board = SimulatedBoard()
    actuator = adapter(board)
    assert actuator.poll()["lock_state"] == "ARMED"
    board.lock_state = "LOCKED"

    assert actuator.manual_move("forward")["code"] == "locked"

    assert actuator.poll()["lock_state"] == "LOCKED"
    assert [request[0] for request in board.requests] == ["Q", "H", "P", "H"]


def test_stop_interrupts_move_and_rejects_overlapping_move_instead_of_queueing():
    board = SimulatedBoard(hold_move=True)
    actuator = adapter(board)
    assert actuator.poll()["online"]

    with ThreadPoolExecutor() as pool:
        move = pool.submit(actuator.manual_move, "forward")
        assert board.drive_written.wait(1)
        assert actuator.manual_move("left")["code"] == "busy"
        assert actuator.manual_stop()["code"] == "stopped"
        assert move.result(timeout=1)["code"] == "interrupted"

    assert [request[0] for request in board.requests] == ["Q", "H", "P", "D", "S"]


def test_missing_done_does_not_replay_motion():
    board = SimulatedBoard(hold_move=True)
    actuator = adapter(board)
    assert actuator.poll()["online"]

    assert actuator.manual_move("forward")["code"] == "unconfirmed"
    assert actuator.manual_move("forward")["code"] == "offline"

    assert [request[0] for request in board.requests] == ["Q", "H", "P", "D"]
