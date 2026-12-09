"""Poll the unified QTSTEAM firmware and handle manual Bluetooth wheel pulses."""

import secrets
import threading
import time

from .qtsteam import _open_serial


# A click sends one firmware-timed pulse at 20% of the calibrated wheel range.
MANUAL_PULSE_MS = 180
_MANUAL_WHEEL_SPEED = 200
_MANUAL_WHEELS = {
    "forward": (_MANUAL_WHEEL_SPEED, _MANUAL_WHEEL_SPEED),
    "backward": (-_MANUAL_WHEEL_SPEED, -_MANUAL_WHEEL_SPEED),
    "left": (-_MANUAL_WHEEL_SPEED, _MANUAL_WHEEL_SPEED),
    "right": (_MANUAL_WHEEL_SPEED, -_MANUAL_WHEEL_SPEED),
}


class _StopRequested(Exception):
    """Let a waiting stop request take the serial lock."""


def _manual_result(ok, code, detail):
    return {"ok": ok, "code": code, "detail": detail}


class QtSteamFeedback:
    mode = "qtsteam"

    def __init__(self, settings, factory=_open_serial):
        self.port = settings["hardware_port"]
        self.baud = settings["hardware_baud"]
        self.transport = settings["hardware_transport"]
        self.timeout = float(settings.get("actuator_timeout", 1.5))
        self._factory = factory
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._device = None
        self._session = ""
        self._sequence = 0
        self._lock_state = None
        self._online = False
        self._generation = 0
        self._last_poll = None

    @property
    def generation(self):
        return self._generation

    def _offline(self, *, disconnect):
        if self._online:
            self._generation += 1
        self._online = False
        self._session = ""
        self._lock_state = None
        if disconnect and self._device is not None:
            device, self._device = self._device, None
            try:
                device.close()
            except OSError:
                pass

    def close(self):
        with self._lock:
            self._offline(disconnect=True)

    def _exchange(self, command, reply_type, arguments="", *, cancel_on_stop=False, action_s=0.0):
        if cancel_on_stop and self._stop_requested.is_set():
            raise _StopRequested
        self._sequence += 1
        identity = f"{self._session} {self._sequence}"
        request = f"{command} {identity}{arguments}\n".encode("ascii")
        if self._device.write(request) != len(request):
            raise OSError("QTSTEAM 串口写入不完整")

        matching_reply = f"{reply_type} {identity}".encode("ascii")
        matching_error = f"ERR {identity}".encode("ascii")
        deadline = time.monotonic() + self.timeout + action_s
        line = bytearray()
        while time.monotonic() < deadline:
            if cancel_on_stop and self._stop_requested.is_set():
                raise _StopRequested
            fragment = self._device.read(1)
            if fragment != b"\n":
                line.extend(fragment)
                if len(line) > 96:
                    raise ValueError("QTSTEAM 串口响应过长")
                continue
            response = bytes(line).rstrip(b"\r")
            line.clear()
            if response == b"MOBILE BOOT 1" and self._online:
                raise ValueError("QTSTEAM 已重启，正在重新握手")
            if response == matching_reply:
                return []
            if response.startswith(matching_reply + b" "):
                return response[len(matching_reply):].decode("ascii").split()
            if response.startswith(matching_error + b" "):
                reason = response[len(matching_error):].decode("ascii", "replace").strip()
                raise ValueError(f"QTSTEAM 拒绝 {command}（{reason}）")
        raise TimeoutError(f"QTSTEAM 未返回匹配的 {reply_type} 回执")

    def poll(self):
        state = {
            "mode": self.mode, "port": self.port, "baud": self.baud, "transport": self.transport,
            "lock_state": None, "feedback_state": None, "speaker_available": None,
            "ultrasonic_state": None, "distance_mm": None, "distance_cm": None,
        }
        with self._lock:
            if self._stop_requested.is_set():
                if self._online and self._last_poll:
                    return self._last_poll
                return {**state, "online": False, "connected": self._device is not None,
                        "generation": self.generation, "detail": "正在处理停车请求",
                        "boot_id": ""}
            try:
                if self._device is None:
                    self._device = self._factory(self.port, self.baud, self.timeout)
                if not self._session:
                    self._session = secrets.token_hex(4)
                    self._sequence = 0
                    ready = self._exchange("Q", "READY")
                    if ready not in (["LOCKED"], ["ARMED"]):
                        raise ValueError("QTSTEAM READY 回执缺少有效轮组状态")
                    self._lock_state = ready[0]

                feedback = self._exchange("H", "FEEDBACK", " STANDBY NONE")
                if len(feedback) != 4:
                    raise ValueError("QTSTEAM FEEDBACK 回执字段不完整")
                indicator, speaker, ultrasonic, raw_distance = feedback
                if (indicator != "STANDBY" or speaker not in ("SPEAKER", "NO_SPEAKER")
                        or ultrasonic not in ("OK", "NO_ECHO", "OUT_OF_RANGE")):
                    raise ValueError("QTSTEAM FEEDBACK 回执字段异常")
                reported_distance = int(raw_distance)
                if ((ultrasonic == "OK" and not 20 <= reported_distance <= 4000)
                        or (ultrasonic != "OK" and reported_distance != -1)):
                    raise ValueError("QTSTEAM FEEDBACK 回执距离异常")
                distance = reported_distance if ultrasonic == "OK" else None
                if not self._online:
                    self._generation += 1
                    self._online = True
                state.update(lock_state=self._lock_state, feedback_state=indicator,
                             speaker_available=speaker == "SPEAKER", ultrasonic_state=ultrasonic,
                             distance_mm=distance, distance_cm=None if distance is None else distance / 10)
                wheel_status = "轮组锁定" if self._lock_state == "LOCKED" else "轮组已校准"
                detail = f"QTSTEAM 反馈在线，{wheel_status}"
            except (OSError, ValueError) as exc:
                self._offline(disconnect=isinstance(exc, OSError) and not isinstance(exc, TimeoutError))
                detail = str(exc)
            self._last_poll = {**state, "online": self._online, "connected": self._device is not None,
                               "generation": self.generation, "detail": detail,
                               "boot_id": f"qtsteam-{self.generation}" if self._online else ""}
            return self._last_poll

    def manual_move(self, direction):
        if not isinstance(direction, str) or direction not in _MANUAL_WHEELS:
            return _manual_result(False, "invalid_direction", "请选择有效的运动方向")
        if self.transport != "bluetooth":
            return _manual_result(False, "bluetooth_required", "运动调试需要蓝牙出站串口")
        if self._stop_requested.is_set() or not self._lock.acquire(blocking=False):
            return _manual_result(False, "busy", "串口正在处理请求，请稍后重试")
        try:
            if not self._online:
                return _manual_result(False, "offline", "蓝牙未建立有效的 QTSTEAM 会话")
            if self._lock_state != "ARMED":
                return _manual_result(False, "locked", "固件报告轮组锁定")
            status = self._exchange("P", "STATUS", cancel_on_stop=True)
            if status not in (["ARMED"], ["LOCKED"]):
                raise ValueError("QTSTEAM STATUS 回执缺少有效轮组状态")
            self._lock_state = status[0]
            if self._lock_state == "LOCKED":
                return _manual_result(False, "locked", "固件报告轮组锁定")
            left, right = _MANUAL_WHEELS[direction]
            if self._exchange("D", "DONE", f" {left} {right} {MANUAL_PULSE_MS}",
                              cancel_on_stop=True, action_s=MANUAL_PULSE_MS / 1000):
                raise ValueError("QTSTEAM DONE 回执格式异常")
            return _manual_result(True, "done", "QTSTEAM 已确认完成单次动作")
        except _StopRequested:
            return _manual_result(False, "interrupted", "动作已让出串口，等待停车回执")
        except (OSError, ValueError) as exc:
            self._offline(disconnect=isinstance(exc, OSError) and not isinstance(exc, TimeoutError))
            return _manual_result(False, "unconfirmed", str(exc))
        finally:
            self._lock.release()

    def manual_stop(self):
        if self.transport != "bluetooth":
            return _manual_result(False, "bluetooth_required", "停车调试需要蓝牙出站串口")
        if not self._stop_lock.acquire(blocking=False):
            return _manual_result(False, "busy", "停车请求正在处理")
        try:
            self._stop_requested.set()
            with self._lock:
                if not self._online:
                    return _manual_result(False, "offline", "蓝牙未建立有效的 QTSTEAM 会话")
                try:
                    if self._exchange("S", "STOPPED"):
                        raise ValueError("QTSTEAM STOPPED 回执格式异常")
                except (OSError, ValueError) as exc:
                    self._offline(disconnect=isinstance(exc, OSError) and not isinstance(exc, TimeoutError))
                    return _manual_result(False, "unconfirmed", str(exc))
                return _manual_result(True, "stopped", "QTSTEAM 已确认停车")
        finally:
            self._stop_requested.clear()
            self._stop_lock.release()

    def forward(self, *, expected_generation, guard):
        return {"ok": False, "mode": self.mode, "action": "forward", "command_id": None,
                "detail": "硬件反馈验证模式禁用轮组控制"}

    def point(self, zone, angle, *, expected_generation=None, guard=None):
        return {"ok": False, "mode": self.mode, "zone": zone, "angle": angle, "command_id": None,
                "detail": "硬件反馈验证模式禁用位置控制"}
