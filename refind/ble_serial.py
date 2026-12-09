"""Persistent, acknowledged BLE UART transport for the OUT1/OUT3 firmware.

Only explicit ``command`` calls send movement. Reconnection sends a stop and a
status query, and never replays an earlier command. Bleak runs in one private
event loop so FastAPI callers can use the synchronous public methods.
"""

import asyncio
import concurrent.futures
import secrets
import json
from pathlib import Path
import sys
import threading
import time


SERVICE = "0000ffe0-0000-1000-8000-00805f9b34fb"
CHARACTERISTIC = "0000ffe1-0000-1000-8000-00805f9b34fb"
DEFAULT_ADDRESS = "88:25:83:F5:C7:63"
FIRMWARE = "OUT13_PERIPHERALS_11"
FORWARD_MIN_MM = 150
TURN_SCALE = 16 / 30
SHORT_MOVEMENT = frozenset("fblr")
COMMANDS = frozenset("01234YWFMT?fblrGK")
MOVEMENT = frozenset("1234fblrG")
GUARDED_CONTROL = MOVEMENT | {"K", "@"}
CRUISE_STATES = frozenset({"IDLE", "RUNNING", "NEAR", "NO_RANGE", "LEASE_EXPIRED", "TIME_LIMIT", "STOPPED"})
CRUISE_TERMINAL = CRUISE_STATES - {"IDLE", "RUNNING"}


def validate_view_sync(data):
    """Validate the board's quiet-window report; it is not a camera trigger."""
    epoch, remaining = data.get("motion_epoch"), data.get("settle_remaining_ms")
    if (type(epoch) is not int or not 0 <= epoch <= 0xFFFFFFFF
            or type(data.get("view_ready")) is not bool or data.get("settle_ms") != 1000
            or type(data.get("settle_ms")) is not int
            or type(remaining) is not int or not 0 <= remaining <= 1000):
        raise ValueError("缺少运动代次与 1000 毫秒停稳同步状态")
    if data["view_ready"] and (data.get("moving") is not False or remaining != 0 or data.get("speaker") is not False):
        raise ValueError("停稳同步状态与运动或扬声器状态冲突")
    return data


def validate_step_timing(value):
    """Validate firmware-measured durations, without adding host/BLE latency."""
    if not isinstance(value, dict) or set(value) != {"sequence", "total_us", "drive_us"}:
        raise ValueError("STEP 必须包含 sequence/total_us/drive_us")
    sequence, total, drive = value["sequence"], value["total_us"], value["drive_us"]
    if (type(sequence) is not int or not 1 <= sequence <= 0xFFFFFFFF
            or type(total) is not int or not 1 <= total <= 2_000_000
            or type(drive) is not int or not 0 < drive <= total):
        raise ValueError("STEP 编号或设备实测时间无效")
    return {"sequence": sequence, "total_us": total, "drive_us": drive}


class _CommandFailure(Exception):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code


class BleSerialController:
    """Own one QT2595 connection and expose bounded synchronous operations.

    ``start()`` is nonblocking. ``snapshot()``/``poll()`` never perform I/O.
    ``command(char)`` returns an ``ok/code/detail/command/ack`` dictionary after
    its matching firmware ACK, or a bounded failure. An ACK confirms receipt,
    while telemetry's ``moving`` reports the firmware's current output state.
    It cannot establish that a physical wheel turned.

    Scanner and client factories can be injected for tests without a BLE radio.
    """

    mode = "qtsteam"
    transport = "bluetooth"
    baud = 9600

    def __init__(self, settings=None, *, scanner=None, client_factory=None):
        settings = settings or {}
        self.name = str(settings.get("ble_device_name", "QT2595")).strip()
        self.port = f"BLE {self.name}"
        self.address = str(settings.get("ble_address", DEFAULT_ADDRESS)).upper()
        self.timeout = max(0.2, min(float(settings.get("ble_command_timeout", 3.0)), 10.0))
        self.heartbeat = max(0.2, min(float(settings.get("ble_heartbeat", 1.25)), 2.0))
        self.fresh_s = max(self.heartbeat * 2, float(settings.get("ble_telemetry_max_age", 3.5)))
        self._scanner = scanner
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._thread = None
        self._loop = None
        self._task = None
        self._closing = threading.Event()
        self._stop_requested = threading.Event()
        self._stop_requests = 0
        self._client = None
        self._characteristic = None
        self._write_response = False
        self._pending = {}
        self._pending_ack = {}
        self._pending_step = {}
        self._last_step_sequence = None
        self._timed_id = secrets.randbelow(250000) + 1
        self._timed_samples = []
        self._buffer = bytearray()
        self._discard_line = False
        self._connected = False
        self._handshake = False
        self._telemetry = {}
        self._telemetry_at = None
        self._generation = 0
        self._last_line = ""
        self._last_ack = ""
        self._last_command = ""
        self._last_error = ""
        self._cruise_event = None
        self._detail = "蓝牙控制器尚未启动"

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return self
            if self._closing.is_set():
                raise RuntimeError("已关闭的蓝牙控制器不能重新启动")
            self._detail = "正在查找 QT2595 蓝牙"
            self._thread = threading.Thread(target=self._thread_main, name="refind-ble", daemon=True)
            self._thread.start()
        return self

    def snapshot(self):
        with self._lock:
            telemetry = self._telemetry.copy()
            age = None if self._telemetry_at is None else max(0.0, time.monotonic() - self._telemetry_at)
            compatible = telemetry.get("firmware") == FIRMWARE
            online = bool(self._connected and self._handshake and compatible
                          and age is not None and age <= self.fresh_s)
            detail = self._detail
            if self._connected and self._handshake:
                if not telemetry:
                    detail = "蓝牙已连接，等待外设固件 STATUS 数据"
                elif not compatible:
                    detail = f"固件版本不匹配，需要 {FIRMWARE}"
                elif not online:
                    detail = "蓝牙已连接，但硬件状态已过期，运动控制已停用"
                else:
                    detail = "QT2595 蓝牙与 QTSTEAM 外设反馈在线"
            return {
                **{key: value for key, value in telemetry.items() if key != "mode"},
                "mode": "qtsteam", "operating_mode": telemetry.get("mode"),
                "transport": "bluetooth", "port": f"BLE {self.name}", "baud": 9600,
                "device_name": self.name, "address": self.address,
                "connected": self._connected, "online": online,
                "peripherals_ready": online, "lock_state": "ARMED" if online else None,
                "feedback_state": telemetry.get("mode"),
                "speaker_available": compatible, "telemetry": telemetry,
                "telemetry_age_s": None if age is None else round(age, 3),
                "telemetry_source_mono": self._telemetry_at,
                "telemetry_max_age_s": self.fresh_s,
                "generation": self._generation,
                "boot_id": f"ble-{self._generation}" if online else "",
                "last_line": self._last_line, "last_ack": self._last_ack,
                "last_command": self._last_command, "last_error": self._last_error,
                "cruise_event": dict(self._cruise_event) if self._cruise_event else None,
                "detail": detail,
            }

    poll = snapshot

    @staticmethod
    def _result(ok, code, detail, command, ack=""):
        return {"ok": ok, "code": code, "detail": detail, "command": command, "ack": ack}

    def command(self, char, *, guard=None):
        if not isinstance(char, str) or len(char) != 1:
            return self._result(False, "invalid_command", "仅支持数字、f/b/l/r 和外设指令", char)
        char = char if char in SHORT_MOVEMENT else char.upper()
        if char not in COMMANDS:
            return self._result(False, "invalid_command", "仅支持数字、f/b/l/r 和外设指令", char)
        if self._closing.is_set():
            return self._result(False, "closed", "蓝牙控制器已关闭", char)
        with self._lock:
            loop = self._loop
            running = self._thread and self._thread.is_alive()
        if not running or loop is None or loop.is_closed():
            return self._result(False, "offline", "蓝牙控制器尚未就绪", char)
        if char == "0":
            # Set before scheduling so already queued movements cannot pass it.
            with self._lock:
                self._stop_requests += 1
                self._stop_requested.set()
        try:
            future = asyncio.run_coroutine_threadsafe(self._execute(char, guard=guard), loop)
        except RuntimeError:
            if char == "0":
                self._finish_stop()
            return self._result(False, "offline", "蓝牙控制器已断开", char)
        try:
            return future.result(timeout=self.timeout + 1.0)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return self._result(False, "timeout", "指令未在期限内确认，禁止自动重发", char)
        except (RuntimeError, concurrent.futures.CancelledError):
            return self._result(False, "offline", "蓝牙连接已结束", char)

    def timed_drive(self, kind, duration_ms, guard):
        """Wait for the board's terminal record. Never replay a timed packet."""
        if kind not in ("forward", "left", "right", "calibrate") or type(duration_ms) is not int or not 50 <= duration_ms <= 2000:
            raise ValueError("计时指令或时长无效")
        if kind == "calibrate" and duration_ms != 2000:
            raise ValueError("测速必须为 2000 ms")
        loop = self._loop
        if not loop or loop.is_closed() or self._closing.is_set():
            raise ValueError("QT2595 未连接")
        future = asyncio.run_coroutine_threadsafe(self._timed(kind, duration_ms, guard), loop)
        try:
            return future.result(timeout=duration_ms / 1000 + self.timeout + 2)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise ValueError("计时回执超时，位置待重新确认") from exc
        except _CommandFailure as exc:
            raise ValueError(str(exc)) from exc

    async def _timed(self, kind, duration, guard):
        snapshot = self.snapshot()
        if not snapshot["online"] or snapshot.get("timed") != 1 or "@" in self._pending:
            raise ValueError("需要支持板端计时采样的空闲 QT2595 连接")
        self._timed_id = self._timed_id % 262143 + 1
        token = self._timed_id
        fields = [("forward", "left", "right", "calibrate").index(kind) + 1,
                  token >> 12, (token >> 6) & 63, token & 63, duration >> 6, duration & 63]
        payload = bytes([254, *(128 + value for value in fields), 255])
        waiter = asyncio.get_running_loop().create_future()
        self._pending["@"] = waiter
        self._timed_samples = []
        try:
            await self._write("@", guard=guard, payload=payload)
            return await asyncio.wait_for(waiter, duration / 1000 + self.timeout + 1)
        except asyncio.TimeoutError as exc:
            raise ValueError("没有收到板端计时时长，禁止推算位置") from exc
        finally:
            self._pending.pop("@", None)
            self._timed_samples = []

    def close(self):
        if self._closing.is_set():
            return
        # This is the only extra write on shutdown, and is always a stop.
        if self.snapshot()["connected"]:
            self.command("0")
        self._closing.set()
        with self._lock:
            loop, task, thread = self._loop, self._task, self._thread
        if loop and not loop.is_closed() and task:
            loop.call_soon_threadsafe(task.cancel)
        if thread and thread is not threading.current_thread():
            thread.join(timeout=4.0)

    def _thread_main(self):
        try:
            asyncio.run(self._run())
        except Exception as exc:
            self._record_error(f"蓝牙后台线程失败：{type(exc).__name__}: {exc}")
        finally:
            with self._lock:
                self._connected = False
                self._handshake = False
                self._loop = None
                if self._closing.is_set():
                    self._detail = "蓝牙控制器已关闭"

    def _load_bleak(self):
        if self._scanner is not None and self._client_factory is not None:
            return
        # The supplied Windows workspace keeps BLE dependencies beside ReFind.
        runtime = Path(__file__).resolve().parents[2] / "qt-ble-deps"
        if runtime.is_dir() and str(runtime) not in sys.path:
            sys.path.insert(0, str(runtime))
        from bleak import BleakClient, BleakScanner
        self._scanner = self._scanner or BleakScanner
        self._client_factory = self._client_factory or BleakClient

    async def _run(self):
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        self._write_lock = asyncio.Lock()
        self._disconnected = asyncio.Event()
        self._ready_event = asyncio.Event()
        self._telemetry_event = asyncio.Event()
        try:
            self._load_bleak()
            while not self._closing.is_set():
                try:
                    await self._session()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._record_error(f"蓝牙连接失败：{type(exc).__name__}: {exc}")
                finally:
                    self._fail_pending("offline", "QT2595 蓝牙连接已断开")
                    with self._lock:
                        self._connected = False
                        self._handshake = False
                    client, self._client = self._client, None
                    self._characteristic = None
                    if client is not None:
                        try:
                            await asyncio.wait_for(client.disconnect(), timeout=3.0)
                        except Exception:
                            pass
                if not self._closing.is_set():
                    await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            pass

    async def _session(self):
        with self._lock:
            self._cruise_event = None
        self._buffer.clear()
        self._discard_line = False
        self._ready_event.clear()
        self._telemetry_event.clear()
        self._last_step_sequence = None
        self._disconnected.clear()
        with self._lock:
            self._detail = "正在查找 QT2595 蓝牙"
            self._telemetry = {}
            self._telemetry_at = None
        wanted_name = "".join(self.name.split()).upper()

        def matches(device, advertisement):
            name = advertisement.local_name or device.name or ""
            return (device.address.upper() == self.address
                    and "".join(name.split()).upper() == wanted_name)

        device = await self._scanner.find_device_by_filter(matches, timeout=5.0)
        if device is None:
            raise RuntimeError(f"未找到 {self.name} ({self.address})")
        self._client = self._client_factory(device, timeout=10.0,
                                            disconnected_callback=self._on_disconnect)
        await self._client.connect()
        service = self._client.services.get_service(SERVICE)
        characteristic = service.get_characteristic(CHARACTERISTIC) if service else None
        if characteristic is None:
            raise RuntimeError("QT2595 未提供 FFE0 / FFE1 串口服务")
        properties = set(characteristic.properties)
        if not properties & {"write", "write-without-response"}:
            raise RuntimeError("FFE1 串口通道不可写")
        if not properties & {"notify", "indicate"}:
            raise RuntimeError("FFE1 串口通道不能返回固件通知")
        self._characteristic = characteristic
        self._write_response = "write" in properties
        await self._client.start_notify(characteristic, self._notification)
        with self._lock:
            self._connected = True
            self._generation += 1
            self._detail = "已连接 QT2595，正在核对固件"
        # Every new session starts neutral. Failed or timed-out movements are
        # never retained for the next connection.
        stopped = await self._execute("0", startup=True)
        if not stopped["ok"]:
            raise RuntimeError(stopped["detail"])
        await self._write("?")
        await asyncio.wait_for(self._ready_event.wait(), timeout=self.timeout)
        await asyncio.wait_for(self._telemetry_event.wait(), timeout=self.timeout)
        with self._lock:
            self._handshake = True
            self._last_error = ""
        while not self._closing.is_set() and not self._disconnected.is_set():
            try:
                await asyncio.wait_for(self._disconnected.wait(), timeout=self.heartbeat)
            except TimeoutError:
                await self._write("?")
                age = self.snapshot()["telemetry_age_s"]
                if age is None or age > max(8.0, self.fresh_s * 2):
                    raise RuntimeError("长时间没有 STATUS 回执，重新建立蓝牙连接")

    def _on_disconnect(self, _client):
        loop = self._loop
        if loop and not loop.is_closed():
            loop.call_soon_threadsafe(self._mark_disconnected)

    def _mark_disconnected(self):
        with self._lock:
            self._connected = False
            self._handshake = False
        self._disconnected.set()

    def _notification(self, _sender, data):
        # Bleak normally invokes this on its loop. Scheduling also supports
        # backends and test doubles which deliver notifications on a worker.
        loop = self._loop
        if loop and not loop.is_closed():
            loop.call_soon_threadsafe(self._consume, bytes(data))

    def _consume(self, data):
        for byte in data:
            if byte == 10:
                if not self._discard_line:
                    self._line(bytes(self._buffer).rstrip(b"\r").decode("ascii", "replace"))
                self._buffer.clear()
                self._discard_line = False
            elif not self._discard_line:
                self._buffer.append(byte)
                if len(self._buffer) > 2048:
                    self._buffer.clear()
                    self._discard_line = True
                    self._record_error("固件通知超过 2048 字节，已丢弃异常行")

    def _line(self, line):
        if not line:
            return
        with self._lock:
            self._last_line = line[:2048]
        if line.startswith("READY OUT13_DIGITS_1 "):
            self._ready_event.set()
            self._resolve("?", line)
        elif line.startswith("ACK ") and len(line) == 5:
            with self._lock:
                self._last_ack = line
            if line[4] in SHORT_MOVEMENT:
                if line[4] in self._pending:
                    self._pending_ack[line[4]] = line
            else:
                self._resolve(line[4], line)
        elif line.startswith(("S ", "D ")):
            fields = line.split()
            done = fields[0] == "D"
            if "@" not in self._pending or len(fields) != (5 if done else 4) or not all(x.isascii() and x.isdigit() for x in fields[1:]):
                return
            token, *values = map(int, fields[1:])
            if token != self._timed_id:
                return
            ms, mm = values[-2:]
            if ms > 2600 or mm > 4000:
                self._fail_pending("timing_invalid", "板端计时数据越界", {"@"})
            elif not done:
                if len(self._timed_samples) < 12:
                    self._timed_samples.append([ms, mm])
            elif values[0] <= 4:
                self._resolve("@", {"reason": ("ok", "near", "range", "stop", "busy")[values[0]],
                                    "drive_ms": ms, "distance_mm": mm, "samples": list(self._timed_samples)})
        elif line.startswith("STEP "):
            parts = line.split()
            if len(parts) >= 2 and parts[1] in self._pending and parts[1] in SHORT_MOVEMENT:
                char = parts[1]
                try:
                    if len(parts) != 5:
                        raise ValueError("STEP 字段数量无效")
                    timing = validate_step_timing({"sequence": int(parts[2]), "total_us": int(parts[3]),
                                                   "drive_us": int(parts[4])})
                    previous = self._last_step_sequence
                    if previous is not None and not 0 < ((timing["sequence"] - previous) & 0xFFFFFFFF) < 0x80000000:
                        raise ValueError("STEP 编号重复或倒退")
                    if char not in self._pending_ack:
                        raise ValueError("STEP 先于 ACK")
                    self._last_step_sequence = timing["sequence"]
                    self._pending_step[char] = timing
                except ValueError as exc:
                    self._fail_pending("timing_invalid", str(exc), {char})
        elif line.startswith("DONE ") and len(line) == 6 and line[5] in SHORT_MOVEMENT:
            char = line[5]
            ack = self._pending_ack.get(char)
            step = self._pending_step.get(char)
            if ack and step:
                self._resolve(char, {"ack": ack, "done": line, "step": step})
            else:
                self._fail_pending("timing_missing", "短步缺少匹配 ACK 或 STEP 设备时间", {char})
        elif line.startswith("CRUISE "):
            parts = line.split()
            if (len(parts) == 3 and parts[1].isascii() and parts[1].isdigit()
                    and 0 <= int(parts[1]) <= 0xFFFFFFFF and parts[2] in CRUISE_TERMINAL):
                with self._lock:
                    self._cruise_event = {"id": int(parts[1]), "state": parts[2],
                                          "received_mono": time.monotonic()}
            else:
                self._record_error("固件 CRUISE 终止回执无效")
        elif line.startswith("STATUS "):
            try:
                telemetry = self._parse_status(line[7:])
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self._record_error(f"固件 STATUS 无效：{exc}")
                return
            with self._lock:
                self._telemetry = telemetry
                self._telemetry_at = time.monotonic()
            self._telemetry_event.set()
        elif line.startswith("ERR"):
            self._record_error(f"固件拒绝指令：{line}")
            parts = line.split()
            if len(parts) >= 3 and parts[1] in COMMANDS:
                self._fail_pending("firmware_error", line, {parts[1]})
            else:
                self._fail_pending("firmware_error", line)

    @staticmethod
    def _parse_status(text):
        data = json.loads(text)
        if not isinstance(data, dict) or len(data) > 32:
            raise ValueError("需要有界 JSON 对象")
        if not isinstance(data.get("firmware"), str):
            raise ValueError("缺少 firmware")
        if data.get("mode") not in {"STANDBY", "WORKING", "FOUND"}:
            raise ValueError("mode 无效")
        if data.get("firmware") == FIRMWARE and (data.get("protocol_version") != 3
                or data.get("slow_step") is not True or data.get("step_timing") is not True):
            raise ValueError("缺少 V3 有界短步与设备计时能力")
        if data.get("firmware") == FIRMWARE:
            validate_view_sync(data)
            if (data.get("continuous_forward") is not True or type(data.get("cruise_id")) is not int
                    or not 0 <= data["cruise_id"] <= 0xFFFFFFFF or data.get("cruise_state") not in CRUISE_STATES):
                raise ValueError("缺少 FW11 持续前进能力或有效巡航状态")
        if data.get("command") not in set("01234fblrG"):
            raise ValueError("command 无效")
        if type(data.get("moving")) is not bool or type(data.get("speaker")) is not bool:
            raise ValueError("moving / speaker 无效")
        state = data.get("ultrasonic_state")
        if state not in {"WAITING", "OK", "NO_ECHO", "OUT_OF_RANGE"}:
            raise ValueError("ultrasonic_state 无效")
        distance = data.get("distance_mm")
        cm = data.get("distance_cm")
        if state == "OK":
            if type(distance) is not int or not 20 <= distance <= 4000:
                raise ValueError("distance_mm 无效")
            if type(cm) not in (int, float) or abs(cm - distance / 10) > 0.11:
                raise ValueError("distance_cm 不一致")
        elif distance is not None or cm is not None:
            raise ValueError("无有效回波时距离应为 null")
        for key in ("sonar_sequence", "proximity_event"):
            if type(data.get(key)) is not int or not 0 <= data[key] <= 0xFFFFFFFF:
                raise ValueError(f"{key} 无效")
        if data.get("sample_age_ms") is not None and (type(data["sample_age_ms"]) is not int
                or not 0 <= data["sample_age_ms"] <= 0xFFFFFFFF):
            raise ValueError("sample_age_ms 无效")
        return data

    def _resolve(self, char, ack):
        future = self._pending.get(char)
        if future is not None and not future.done():
            future.set_result(ack)

    def _fail_pending(self, code, detail, chars=None):
        for char, future in list(self._pending.items()):
            if (chars is None or char in chars) and not future.done():
                future.set_exception(_CommandFailure(code, detail))

    async def _write(self, char, *, guard=None, payload=None):
        async with self._write_lock:
            if char in GUARDED_CONTROL and guard is not None and not guard():
                raise _CommandFailure("cancelled", "自动任务已取消或控制环境已变化，未发送运动")
            if char in GUARDED_CONTROL and self._stop_requested.is_set():
                raise _CommandFailure("stopped", "停车请求已优先处理，运动指令已取消")
            client = self._client
            if client is None or not client.is_connected or self._characteristic is None:
                raise _CommandFailure("offline", "QT2595 蓝牙未连接")
            await asyncio.wait_for(client.write_gatt_char(self._characteristic,
                                   payload if payload is not None else char.encode("ascii"), response=self._write_response),
                                   timeout=self.timeout)
            with self._lock:
                self._last_command = char

    async def _execute(self, char, startup=False, guard=None):
        future = None
        try:
            state = self.snapshot()
            if not state["connected"]:
                raise _CommandFailure("offline", "QT2595 蓝牙未连接")
            if char not in {"0", "?"} and not state["online"]:
                raise _CommandFailure("offline", state["detail"])
            if char in GUARDED_CONTROL and self._stop_requested.is_set():
                raise _CommandFailure("stopped", "正在停车，运动指令已取消")
            if char == "0":
                self._fail_pending("stopped", "停车请求已优先处理，运动等待已取消", GUARDED_CONTROL)
            if char in self._pending:
                raise _CommandFailure("busy", "相同指令正在等待回执，请稍后再试")
            future = asyncio.get_running_loop().create_future()
            self._pending[char] = future
            await self._write(char, guard=guard)
            ack = await asyncio.wait_for(asyncio.shield(future), timeout=self.timeout)
            if isinstance(ack, dict):
                return {**self._result(True, "ok", "固件已确认短步完成", char, ack["ack"]),
                        "done": ack["done"], "step": ack["step"], "completed_mono": time.monotonic()}
            return self._result(True, "ok", "固件已确认指令", char, ack)
        except _CommandFailure as exc:
            return self._result(False, exc.code, str(exc), char)
        except TimeoutError:
            self._record_error(f"指令 {char} 未收到回执，结果未知，禁止自动重发")
            self._mark_disconnected()
            return self._result(False, "timeout", "未收到匹配回执，结果未知，禁止自动重发", char)
        except Exception as exc:
            self._record_error(f"蓝牙写入失败：{type(exc).__name__}: {exc}")
            self._mark_disconnected()
            return self._result(False, "write_failed", str(exc), char)
        finally:
            if future is not None:
                if self._pending.get(char) is future:
                    self._pending.pop(char, None)
                self._pending_ack.pop(char, None)
                self._pending_step.pop(char, None)
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    # A write error can race an already delivered failure.
                    future.exception()
            if char == "0" and not startup:
                self._finish_stop()

    def _finish_stop(self):
        with self._lock:
            self._stop_requests = max(0, self._stop_requests - 1)
            if not self._stop_requests:
                self._stop_requested.clear()

    def _record_error(self, detail):
        with self._lock:
            self._last_error = detail
            self._detail = detail
