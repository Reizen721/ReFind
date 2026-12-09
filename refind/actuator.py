"""Synchronous ReFind LAN pointer client. A timed-out command is never resent."""

import json
import math
import socket
import threading
from http.client import HTTPException
from urllib import error, parse, request


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Actuator:
    def __init__(self, settings):
        self.mode = settings.get("actuator", "sim")
        if self.mode not in ("sim", "http"):
            raise ValueError("actuator 应为 sim 或 http")
        self.url = str(settings.get("actuator_url", "")).rstrip("/")
        self.token = settings.get("actuator_token", "")
        self.timeout = float(settings.get("actuator_timeout", 1.5))
        if not 0 < self.timeout <= 30:
            raise ValueError("actuator_timeout 应介于 0 至 30 秒")
        self._opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        self._lock = threading.RLock()
        self._generation = 0
        self._online = self.mode == "sim"
        self._boot = ""
        self._session = ""
        self._sequence = 0
        self._uptime = 0
        self._last = {}

    @property
    def generation(self):
        return self._generation

    def _request(self, path, fields=None):
        headers = {"Cache-Control": "no-store"}
        if self.token:
            headers["X-ReFind-Token"] = self.token
        data = parse.urlencode(fields).encode("ascii") if fields is not None else None
        req = request.Request(self.url + path, data=data, headers=headers)
        with self._opener.open(req, timeout=self.timeout) as response:
            payload = json.loads(response.read(8193))
        if not isinstance(payload, dict):
            raise ValueError("响应格式异常")
        return payload

    def _offline(self):
        if self._online or self._session:
            self._generation += 1
        self._online = False
        self._session = ""

    def poll(self):
        with self._lock:
            return self._poll()

    def _poll(self):
        state = {"mode": self.mode, "online": False, "connected": False}
        if self.mode == "sim":
            return {**state, "online": True, "connected": True, "generation": 0,
                    "detail": "模拟指针", "boot_id": "sim", **self._last}
        try:
            h = self._request("/health")
            boot = h["boot_id"]
            uptime = h["uptime_ms"]
            if h.get("protocol") != 1 or not isinstance(boot, str) or not boot or type(uptime) is not int:
                raise ValueError("非 ReFind 控制端")
            state.update(connected=True, boot_id=boot, camera=h.get("camera"), chip=h.get("chip"),
                         flash_bytes=h.get("flash_bytes"), psram_bytes=h.get("psram_bytes"),
                         distance_cm=h.get("distance_cm"), proximity_event=h.get("proximity_event"))
            if boot != self._boot or h.get("session") != self._session:
                self._offline()
            self._boot = boot
            self._uptime = uptime
            if h.get("servo_ready") is not True:
                self._offline()
                state.update(detail="控制板在线，舵机引脚或 PWM 尚未就绪")
            else:
                if not self._session:
                    reply = self._request("/session", {"boot_id": boot})
                    session = reply.get("session")
                    if reply.get("boot_id") != boot or not isinstance(session, str) or not session:
                        raise ValueError("设备会话握手失败")
                    self._session = session
                    self._sequence = 0
                    self._generation += 1
                self._online = True
                state.update(online=True, detail="控制板在线，PWM 就绪")
        except (KeyError, OSError, HTTPException, ValueError) as exc:
            self._offline()
            state.update(detail=self._error_detail(exc))
        return {**state, "generation": self.generation}

    @staticmethod
    def _error_detail(exc):
        if isinstance(exc, error.HTTPError):
            return f"设备返回 HTTP {exc.code}"
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return "设备响应超时"
        return f"控制连接异常（{type(exc).__name__}）"

    def point(self, zone, angle, *, expected_generation=None, guard=None):
        """One fresh action. Poll establishes readiness; poll never moves the pointer."""
        with self._lock:
            angle = float(angle)
            result = {"ok": False, "mode": self.mode, "zone": zone, "angle": angle, "command_id": None}
            if zone not in ("left", "center", "right", "idle") or not math.isfinite(angle) or not 0 <= angle <= 180:
                return {**result, "detail": "区域或角度超出范围"}
            before = self.generation if expected_generation is None else expected_generation
            ready = self._poll()
            if not ready["online"]:
                return {**result, "detail": ready["detail"]}
            if before != self.generation:
                return {**result, "detail": "控制连接已更新，请重新发起动作"}
            if guard is not None and not guard():
                return {**result, "detail": "画面或查找请求已变化，指向已取消"}
            self._sequence += 1
            seq = self._sequence
            cmd = f"{self._session or 'sim'}-{seq}"
            result["command_id"] = cmd
            if self.mode == "sim":
                self._last = {"last_zone": zone, "last_angle": angle, "last_command_id": cmd}
                return {**result, "ok": True, "detail": "模拟执行器已确认"}
            fields = {"boot_id": self._boot, "session": self._session, "seq": seq, "zone": zone,
                      "angle": f"{angle:.2f}", "deadline_ms": (self._uptime + 1400) & 0xffffffff}
            try:
                ack = self._request("/point", fields)
                if (ack.get("ok") is not True or ack.get("command_id") != cmd
                        or ack.get("boot_id") != self._boot or ack.get("session") != self._session):
                    raise ValueError("ACK 与命令不符")
                return {**result, "ok": True, "detail": "板端 PWM 已更新"}
            except (OSError, HTTPException, ValueError) as exc:
                self._offline()
                return {**result, "detail": self._error_detail(exc) + "，动作未获确认"}
