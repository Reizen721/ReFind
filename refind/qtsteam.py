"""Single-use, manually authorized USB serial control for QTSTEAM."""

import secrets
import string
import threading
import time


_BAUDRATE = 9600
_NONCE_LENGTH = 12
_NONCE_ALPHABET = string.ascii_lowercase.replace("t", "")
_CHALLENGE_LIFETIME = 0.75
_BOOT_LINE = b"REFIND_QT_BOOT 1"
_LINE_LIMIT = 80


def _open_serial(port, baudrate, timeout):
    try:
        import serial
    except ImportError as exc:
        raise ValueError("缺少 pyserial，请安装项目依赖") from exc
    device = serial.Serial(baudrate=baudrate, timeout=min(timeout, 0.1),
                           write_timeout=timeout, rtscts=False, dsrdtr=False)
    device.dtr = False
    device.rts = False
    device.port = port
    device.open()
    return device


class QtSteamActuator:
    """Probe transport independently of movement without emitting any legacy trigger."""

    mode = "qtsteam"

    def __init__(self, settings, factory=_open_serial):
        self.port = str(settings["qtsteam_port"]).strip()
        self.timeout = float(settings.get("actuator_timeout", 1.5))
        if not self.port or not 0 < self.timeout <= 30:
            raise ValueError("请配置 QTSTEAM 串口和有效的控制超时")
        self._factory = factory
        self._serial = None
        self._lock = threading.RLock()
        self._generation = 0
        self._online = False

    @property
    def generation(self):
        return self._generation

    def _offline(self, *, disconnect=False):
        if self._online:
            self._generation += 1
        self._online = False
        if disconnect and self._serial is not None:
            device, self._serial = self._serial, None
            try:
                device.close()
            except OSError:
                pass

    def close(self):
        with self._lock:
            self._offline(disconnect=True)

    def _exchange(self, command, expected):
        if self._serial.write(command) != len(command):
            raise OSError("串口写入不完整")
        read_deadline = time.monotonic() + self.timeout
        line = bytearray()
        while time.monotonic() < read_deadline:
            fragment = self._serial.read(1)
            if time.monotonic() >= read_deadline:
                break
            line.extend(fragment)
            if len(line) > _LINE_LIMIT:
                raise ValueError("串口响应过长")
            if not line.endswith(b"\n"):
                continue
            response = bytes(line).rstrip(b"\r\n")
            line.clear()
            if response == _BOOT_LINE:
                self._offline()
            if response == expected:
                return
        raise TimeoutError("控制板未返回匹配的串口回执")

    def _probe(self):
        if self._serial is None:
            self._serial = self._factory(self.port, _BAUDRATE, self.timeout)
        nonce = "".join(secrets.choice(_NONCE_ALPHABET) for _ in range(_NONCE_LENGTH))
        challenge = nonce.encode("ascii")
        started = time.monotonic()
        self._exchange(b"Q " + challenge + b"\n", b"REFIND_QT 1 " + challenge)
        if not self._online:
            self._generation += 1
            self._online = True
        return nonce, started

    @staticmethod
    def _detail(exc):
        if isinstance(exc, (TimeoutError, ValueError)):
            return str(exc)
        return "串口无法访问，请检查连接并关闭 Arduino 串口监视器"

    def poll(self):
        with self._lock:
            detail = "QTSTEAM 已通过协议握手，等待手动授权"
            try:
                self._probe()
            except (OSError, ValueError) as exc:
                self._offline(disconnect=isinstance(exc, OSError) and not isinstance(exc, TimeoutError))
                detail = self._detail(exc)
            return {
                "mode": self.mode, "online": self._online, "connected": self._serial is not None,
                "generation": self.generation, "detail": detail,
                "boot_id": f"qtsteam-{self.generation}" if self._online else "",
            }

    def forward(self, *, expected_generation, guard):
        with self._lock:
            result = {"ok": False, "mode": self.mode, "action": "forward", "command_id": None}
            if not self._online or self.generation != expected_generation:
                return {**result, "detail": "控制连接已变化，请重新发起动作"}
            try:
                nonce, started = self._probe()
            except (OSError, ValueError) as exc:
                self._offline(disconnect=isinstance(exc, OSError) and not isinstance(exc, TimeoutError))
                return {**result, "detail": self._detail(exc)}
            if self.generation != expected_generation:
                return {**result, "detail": "控制连接已变化，请重新发起动作"}
            if not guard():
                return {**result, "detail": "画面或查找请求已变化，前进动作已取消"}
            if time.monotonic() - started >= _CHALLENGE_LIFETIME:
                return {**result, "detail": "控制挑战已过期，请重新发起动作"}
            challenge = nonce.encode("ascii")
            result["command_id"] = nonce
            try:
                self._exchange(b"F " + challenge + b"\n", b"DONE " + challenge)
                if self.generation != expected_generation:
                    raise ValueError("动作期间控制板重新启动")
                return {**result, "ok": True, "detail": "控制板确认已发出本次双舵机前进脉冲"}
            except (OSError, ValueError) as exc:
                # An ambiguous ACK must never cause this physical command to be replayed.
                self._offline(disconnect=True)
                return {**result, "detail": self._detail(exc) + "，动作未获确认"}
