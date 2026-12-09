"""Versioned, bounded wheel commands for the QTSTEAM mobile firmware."""

from dataclasses import dataclass, field
import secrets
import threading
import time


BAUDRATE = 115200
MIN_DURATION_MS = 20
MAX_DURATION_MS = 500
MAX_REPLY_LENGTH = 96


@dataclass
class _Pending:
    finished: threading.Event = field(default_factory=threading.Event)
    reply: tuple[str, ...] = ()


def _open_serial(port):
    try:
        import serial
    except ImportError as exc:
        raise RuntimeError("缺少 pyserial，请安装 ReFind 运行依赖") from exc

    device = serial.Serial(baudrate=BAUDRATE, timeout=0.05, write_timeout=0.3,
                           rtscts=False, dsrdtr=False)
    device.dtr = False
    device.rts = False
    device.port = port
    device.open()
    return device


def _wheel_units(speed):
    if isinstance(speed, bool) or not isinstance(speed, (float, int)):
        raise ValueError("轮速必须是 -1 到 1 的数值")
    if not -1 <= speed <= 1:
        raise ValueError("轮速必须在 -1 到 1 之间")
    return round(speed * 1000)


class QtSteamMobileController:
    """Own one serial session and allow a stop while a wheel pulse is pending."""

    def __init__(self, port, *, _factory=_open_serial):
        if not isinstance(port, str) or not port.strip():
            raise ValueError("请指定 QTSTEAM 移动控制串口")
        self._port = port.strip()
        self._session = secrets.token_hex(4)
        self._sequence = 0
        self._lock = threading.Lock()
        self._pending = {}
        self._active = None
        self._stops_in_flight = 0
        self._closing = False
        self._closed = False
        self._ready = False
        self._armed = False
        self._fault = None
        self._device = _factory(self._port)
        self._reader = threading.Thread(target=self._read, daemon=True,
                                        name="qtsteam-mobile-serial")
        self._reader.start()
        try:
            self._handshake()
        except BaseException:
            self._disconnect()
            raise

    def _handshake(self):
        deadline = time.monotonic() + 2.6
        while True:
            with self._lock:
                sequence, pending = self._send_locked("Q")
            try:
                reply = self._wait(sequence, pending, timeout=0.4)
            except TimeoutError:
                if time.monotonic() < deadline:
                    continue
                raise TimeoutError("QTSTEAM 移动固件未响应握手") from None
            if len(reply) != 2 or reply[0] != "READY" or reply[1] not in ("ARMED", "LOCKED"):
                raise RuntimeError("QTSTEAM 移动固件握手失败")
            with self._lock:
                if self._fault:
                    raise RuntimeError(self._fault)
                self._armed = reply[1] == "ARMED"
                self._ready = True
            return

    def _fail_locked(self, message):
        self._fault = message
        for pending in self._pending.values():
            pending.finished.set()

    def _read(self):
        line = bytearray()
        discard = False
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                fragment = self._device.read(1)
            except OSError:
                with self._lock:
                    if not self._closed:
                        self._fail_locked("QTSTEAM 移动串口读取失败")
                return
            if fragment == b"\n":
                if not discard:
                    self._accept_line(bytes(line))
                line.clear()
                discard = False
            elif fragment and not discard:
                if len(line) == MAX_REPLY_LENGTH:
                    discard = True
                else:
                    line.extend(fragment)

    def _accept_line(self, raw):
        try:
            fields = raw.decode("ascii").split()
        except UnicodeDecodeError:
            return
        with self._lock:
            if fields == ["MOBILE", "BOOT", "1"] and self._ready:
                self._fail_locked("QTSTEAM 控制板已重启，请重新建立移动连接")
            if len(fields) < 3 or fields[1] != self._session or not fields[2].isdecimal():
                return
            pending = self._pending.get(int(fields[2]))
            if pending is not None and not pending.finished.is_set():
                pending.reply = (fields[0], *fields[3:])
                pending.finished.set()

    def _send_locked(self, command, *args, allow_closing=False):
        if self._closed or (self._closing and not allow_closing):
            raise RuntimeError("QTSTEAM 移动控制连接已关闭")
        if self._fault:
            raise RuntimeError(self._fault)
        if self._sequence >= 0xFFFFFFFF:
            raise RuntimeError("QTSTEAM 移动命令编号已用尽，请重新连接")
        self._sequence += 1
        sequence = self._sequence
        wire = (" ".join((command, self._session, str(sequence), *(str(arg) for arg in args)))
                + "\n").encode("ascii")
        pending = self._pending[sequence] = _Pending()
        try:
            if self._device.write(wire) != len(wire):
                raise OSError("串口写入不完整")
        except OSError as exc:
            self._pending.pop(sequence, None)
            self._fail_locked("QTSTEAM 移动串口写入失败")
            raise RuntimeError(self._fault) from exc
        return sequence, pending

    def _wait(self, sequence, pending, *, timeout):
        finished = pending.finished.wait(timeout)
        with self._lock:
            self._pending.pop(sequence, None)
            if self._fault:
                raise RuntimeError(self._fault)
            if not finished and not pending.finished.is_set():
                raise TimeoutError("QTSTEAM 移动命令回执超时")
            if not pending.reply:
                raise RuntimeError("QTSTEAM 移动控制连接已关闭")
        return pending.reply

    def drive(self, left: float, right: float, duration_ms: int, *, cancel=None) -> None:
        left_units, right_units = _wheel_units(left), _wheel_units(right)
        if type(duration_ms) is not int or not MIN_DURATION_MS <= duration_ms <= MAX_DURATION_MS:
            raise ValueError(f"动作时长必须是 {MIN_DURATION_MS} 到 {MAX_DURATION_MS} 毫秒的整数")
        with self._lock:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("QTSTEAM 车轮动作已取消")
            if not self._armed:
                raise RuntimeError("QTSTEAM 移动固件仍在校准锁定状态")
            if self._active is not None or self._stops_in_flight:
                raise RuntimeError("上一条移动或停止命令仍在处理")
            sequence, pending = self._send_locked("D", left_units, right_units, duration_ms)
            self._active = sequence
        try:
            reply = self._wait(sequence, pending, timeout=0.8 + duration_ms / 1000)
            if reply == ("CANCELLED",):
                raise RuntimeError("QTSTEAM 车轮动作已取消")
            if reply != ("DONE",):
                raise RuntimeError(f"QTSTEAM 移动指令被拒绝（{' '.join(reply)}）")
        except TimeoutError:
            try:
                self.stop()
            except (RuntimeError, OSError):
                pass
            raise
        finally:
            with self._lock:
                self._active = None

    def _stop(self, *, allow_closing=False):
        with self._lock:
            sequence, pending = self._send_locked("S", allow_closing=allow_closing)
            self._stops_in_flight += 1
        try:
            if self._wait(sequence, pending, timeout=0.8) != ("STOPPED",):
                raise RuntimeError("QTSTEAM 控制板未确认停止")
        except (RuntimeError, OSError):
            with self._lock:
                if not self._fault:
                    self._fail_locked("QTSTEAM 停止状态未确认，请重新连接")
            raise
        finally:
            with self._lock:
                self._stops_in_flight -= 1

    def stop(self) -> None:
        self._stop()

    def status(self):
        with self._lock:
            sequence, pending = self._send_locked("P")
        reply = self._wait(sequence, pending, timeout=0.8)
        if len(reply) != 2 or reply[0] != "STATUS" or reply[1] not in ("ARMED", "LOCKED"):
            raise RuntimeError("QTSTEAM 移动状态回执无效")
        with self._lock:
            self._armed = reply[1] == "ARMED"
        return {"mode": "qtsteam-mobile", "port": self._port, "ready": self._armed}

    def _disconnect(self):
        with self._lock:
            self._closed = True
            for pending in self._pending.values():
                pending.finished.set()
        try:
            self._device.close()
        finally:
            self._reader.join(timeout=0.3)

    def close(self) -> None:
        with self._lock:
            if self._closed or self._closing:
                return
            self._closing = True
        try:
            self._stop(allow_closing=True)
        except (RuntimeError, OSError):
            pass
        finally:
            self._disconnect()
