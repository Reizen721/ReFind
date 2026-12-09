"""Manual teaching and one-step control without invented robot localization."""
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

import cv2

from .ble_serial import BleSerialController, FIRMWARE, FORWARD_MIN_MM, validate_step_timing
from .calibration import CalibrationCancelled, CalibrationError, CalibrationJob


IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
DIRECTIONS = {"forward": "f", "backward": "b", "left": "l", "right": "r"}
STATUS_FIELDS = {"firmware", "protocol_version", "slow_step", "step_timing", "mode", "command", "moving",
                 "ultrasonic_state", "distance_mm", "distance_cm", "sonar_sequence",
                 "proximity_event", "sample_age_ms", "speaker", "forward_min_mm", "turn_scale",
                 "motion_epoch", "view_ready", "settle_ms", "settle_remaining_ms",
                 "continuous_forward", "cruise_id", "cruise_state"}


def _utc():
    return datetime.now(timezone.utc).isoformat()


class TeachConflict(ValueError):
    """An authenticated request cannot proceed in the current hardware state."""


class NearObstacle(TeachConflict):
    """A fresh forward range sample is inside the stop distance."""


class RangeUnavailable(TeachConflict):
    """The board has no usable recent echo for forward motion."""


def _identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise ValueError("ID 仅允许 1–64 个字母、数字、下划线或短横线")
    return value


def _text(value, label, maximum, *, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise ValueError(f"{label}长度必须在 {0 if empty else 1}–{maximum} 之间")
    return value.strip()


def _boundary(points):
    if not isinstance(points, list) or (points and not 3 <= len(points) <= 64):
        raise ValueError("示意边界必须为空或包含 3–64 个顶点")
    result = []
    for point in points:
        if (not isinstance(point, (list, tuple)) or len(point) != 2
                or any(type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1 for v in point)):
            raise ValueError("边界顶点必须为 0–1 的有限坐标 [x,y]")
        result.append(list(point))
    if result:
        area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(result, result[1:] + result[:1]))
        if abs(area) < 1e-8:
            raise ValueError("示意边界不能退化为一条直线")
    return result


class IPadBLEProxy:
    """A leased browser transport. Uploaded status never creates a pose."""
    mode = "qtsteam"
    transport = "bluetooth"
    port = "iPad BLE QT2595"
    baud = 9600
    manual_only = True

    def __init__(self, lease_id, generation):
        self.lease_id = lease_id
        self.generation = generation
        self._lock = threading.RLock()
        self._state = {}
        self._received = None
        self._reported_age = 0.0
        self._reported_connected = False
        self._closed = False

    def update(self, state):
        if not isinstance(state, dict) or set(state) - (STATUS_FIELDS | {"connected", "telemetry_age_s"}):
            raise ValueError("iPad 状态包含未允许字段，不能上传位置或控制指令")
        if "connected" not in state or "telemetry_age_s" not in state:
            raise ValueError("iPad 状态必须提供连接状态与原始遥测年龄，不能把缓存当作新数据")
        age = state["telemetry_age_s"]
        if type(age) not in (int, float) or not math.isfinite(age) or not 0 <= age <= 3.5:
            raise ValueError("iPad 硬件状态超过 3.5 秒或时间无效")
        connected = state["connected"]
        if type(connected) is not bool:
            raise ValueError("connected 必须为布尔值")
        raw = {key: value for key, value in state.items() if key in STATUS_FIELDS}
        try:
            parsed = BleSerialController._parse_status(json.dumps(raw, allow_nan=False))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"iPad STATUS 字段无效：{exc}") from exc
        if parsed["firmware"] != FIRMWARE:
            raise ValueError(f"iPad 需要 {FIRMWARE} 固件")
        with self._lock:
            if self._closed:
                raise TeachConflict("iPad 蓝牙租约已结束")
            self._state = parsed
            self._received = time.monotonic()
            self._reported_age = float(age)
            self._reported_connected = connected
        return self.snapshot()

    def snapshot(self):
        with self._lock:
            raw = self._state.copy()
            age = None if self._received is None else self._reported_age + time.monotonic() - self._received
            connected = bool(not self._closed and self._reported_connected and age is not None and age <= 3.5)
            online = bool(connected and raw.get("firmware") == FIRMWARE)
            return {**{k: v for k, v in raw.items() if k != "mode"}, "telemetry": raw,
                    "mode": self.mode, "operating_mode": raw.get("mode"),
                    "feedback_state": raw.get("mode"), "transport": self.transport,
                    "port": self.port, "baud": self.baud, "manual_only": True,
                    "generation": self.generation, "lease_id": self.lease_id,
                    "online": online, "connected": connected, "peripherals_ready": online,
                    "lock_state": "ARMED" if online else None,
                    "telemetry_age_s": None if age is None else round(age, 3),
                    "telemetry_source_mono": None if self._received is None else self._received - self._reported_age,
                    "boot_id": f"ipad-{self.generation}" if online else "",
                    "detail": "iPad 蓝牙状态在线" if online else "等待 iPad 新鲜蓝牙状态，运动不可用"}

    poll = snapshot

    def command(self, char):
        return {"ok": False, "code": "external_transport", "detail": "此连接由 iPad 持有，请经单步许可控制"}

    def close(self):
        with self._lock:
            self._closed = True


class TeachManager:
    def __init__(self, engine, *, controller_factory=BleSerialController):
        self.engine = engine
        self._factory = controller_factory
        self._lock = threading.RLock()
        self._motion_lock = threading.Lock()
        self._closed = False
        self._owner = "server"
        self._autonomy = None
        self._surface = None
        self._lease_id = None
        self._lease_generation = 1000000
        self._permits = {}
        self._cooldown_until = 0.0
        self._calibration_job = None
        self._last_native_step_sequence = None
        self.path = Path(engine.root) / "teach-map.json"
        self.log_path = Path(engine.root) / "teach-motion.jsonl"
        self.images = Path(engine.root) / "images" / "teach"
        self.images.mkdir(parents=True, exist_ok=True)
        self._map = {"version": 1, "revision": 0, "active_table_id": None,
                     "active_checkpoint_id": None, "tables": []}
        self._events = []
        if self.path.is_file():
            if self.path.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("示教地图超过 4 MiB")
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if data.get("version") != 1 or type(data.get("revision")) is not int:
                raise ValueError("示教地图版本无效")
            self._map = self._validate_map(data, loading=True)

    def _validate_map(self, data, loading=False):
        tables = data.get("tables")
        if not isinstance(tables, list) or len(tables) > 32:
            raise ValueError("最多保存 32 张桌子的示教地图")
        old = {row["id"]: row for table in self._map["tables"] for row in table["checkpoints"]}
        result, ids = [], set()
        checkpoint_ids = set()
        for table in tables:
            addons = {"calibration", "geometry", "turn_calibration", "surface"}
            if not isinstance(table, dict) or set(table) - ({"id", "name", "boundary", "notes", "checkpoints"} | addons):
                raise ValueError("桌子字段无效")
            table_id = _identifier(table.get("id"))
            if table_id in ids:
                raise ValueError("桌子 ID 重复")
            ids.add(table_id)
            checkpoints = table.get("checkpoints", [])
            if not isinstance(checkpoints, list) or len(checkpoints) > 128:
                raise ValueError("每张桌子最多 128 个参考观察点")
            rows = []
            for point in checkpoints:
                if not isinstance(point, dict):
                    raise ValueError("观察点格式无效")
                point_id = _identifier(point.get("id"))
                if point_id in checkpoint_ids:
                    raise ValueError("观察点 ID 重复")
                checkpoint_ids.add(point_id)
                if loading:
                    url = point.get("image_url")
                    if (point.get("pose") is not None or not isinstance(url, str)
                            or not re.fullmatch(r"/media/teach/[a-f0-9]{32}\.jpg", url)
                            or type(point.get("frame_id")) is not int
                            or not isinstance(point.get("captured_at"), str)
                            or point.get("kind") not in {"view", "boundary_reference"}):
                        raise ValueError("保存的观察点格式无效")
                    rows.append({"id": point_id, "label": _text(point.get("label"), "观察点名称", 80),
                                 "kind": point["kind"], "image_url": url,
                                 "frame_id": point["frame_id"], "captured_at": point["captured_at"], "pose": None})
                else:
                    if point_id not in old:
                        raise ValueError("请通过冻结相机画面创建观察点")
                    rows.append(old[point_id].copy())
            row = {"id": table_id, "name": _text(table.get("name"), "桌子名称", 80),
                           "boundary": _boundary(table.get("boundary", [])),
                           "notes": _text(table.get("notes", ""), "备注", 1000, empty=True),
                           "checkpoints": rows}
            previous_table = next((t for t in self._map["tables"] if t["id"] == table_id), {})
            for key in addons:
                existing = table.get(key) if loading else previous_table.get(key)
                if not loading and key in table and table[key] != existing:
                    raise ValueError(f"{key} 为当前地图的只读测量数据，不能由客户端修改或复制")
                if existing is not None:
                    if not isinstance(existing, dict) or ("table_id" in existing and existing["table_id"] != table_id):
                        raise ValueError(f"{key} 不属于这张桌子")
                    row[key] = json.loads(json.dumps(existing, allow_nan=False))
            result.append(row)
        active = data.get("active_table_id")
        if active is not None and active not in ids:
            raise ValueError("当前桌子不存在")
        selected = data.get("active_checkpoint_id") if loading else self._map.get("active_checkpoint_id")
        active_points = next((t["checkpoints"] for t in result if t["id"] == active), [])
        if selected not in {p["id"] for p in active_points}:
            selected = None
        return {"version": 1, "revision": data["revision"], "active_table_id": active,
                "active_checkpoint_id": selected, "tables": result}

    def _save(self):
        encoded = json.dumps(self._map, ensure_ascii=False, allow_nan=False, indent=2)
        if len(encoded.encode("utf-8")) > 4 * 1024 * 1024:
            raise ValueError("示教地图与测量数据超过 4 MiB 限制")
        temp = self.path.with_name(self.path.name + "." + uuid4().hex + ".tmp")
        try:
            with temp.open("w", encoding="utf-8") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, self.path)
        finally:
            temp.unlink(missing_ok=True)

    def _table(self, table_id, *, active=False):
        _identifier(table_id)
        table = next((table for table in self._map["tables"] if table["id"] == table_id), None)
        if table is None:
            raise ValueError("桌子不存在，请先保存示教地图")
        if active and self._map["active_table_id"] != table_id:
            raise TeachConflict("请人工选择当前桌子；系统不会推算小车位置")
        return table

    def snapshot(self):
        with self._lock:
            data = json.loads(json.dumps(self._map))
            return {**data, "coordinate_system": "schematic", "localization": "none", "pose": None,
                    "boundary_enforced": False, "manual_only": True,
                    "calibration_session": self._calibration_job.snapshot() if self._calibration_job else None,
                    "transport": {"owner": self._owner, "lease_id": self._lease_id,
                                  "state": self.engine.actuator.snapshot()
                                  if hasattr(self.engine.actuator, "snapshot") else {"online": False}},
                    "motion_log": list(self._events[-40:])}

    def put_map(self, data):
        self.cancel_autonomy("示教地图已编辑，自动寻物取消")
        self._abort_calibration("示教地图已编辑，标定取消")
        with self._lock:
            self.cancel_autonomy("示教地图已编辑，自动寻物取消")
            if type(data.get("revision")) is not int or data["revision"] != self._map["revision"]:
                raise TeachConflict("地图已更新，请刷新后再保存")
            new = self._validate_map(data)
            previous = self._map
            self._map = {**new, "revision": previous["revision"] + 1}
            try:
                self._save()
            except Exception:
                self._map = previous
                raise
            self._permits.clear()
            self.engine.invalidate_motion()
            return self.snapshot()

    def select(self, table_id, checkpoint_id=None):
        self.cancel_autonomy("当前桌面或观察点已改变，自动寻物取消")
        self._abort_calibration("操作者更换当前桌子或观察点，标定取消")
        with self._lock:
            self.cancel_autonomy("当前桌面或观察点已改变，自动寻物取消")
            table = self._table(table_id)
            if checkpoint_id is not None and checkpoint_id not in {p["id"] for p in table["checkpoints"]}:
                raise ValueError("观察点不属于这张桌子")
            previous = self._map.copy()
            self._map.update(active_table_id=table_id, active_checkpoint_id=checkpoint_id)
            self._map["revision"] += 1
            try:
                self._save()
            except Exception:
                self._map = previous
                raise
            self._permits.clear()
            self.engine.invalidate_motion()
            return self.snapshot()

    def checkpoint(self, table_id, label, kind="view", expected_frame_id=None):
        self.cancel_autonomy("观察点已编辑，自动寻物取消")
        self._abort_calibration("观察点已编辑，标定取消")
        label = _text(label, "观察点名称", 80)
        if kind not in {"view", "boundary_reference"}:
            raise ValueError("观察点类型无效")
        with self._lock:
            self.cancel_autonomy("观察点已编辑，自动寻物取消")
            table = self._table(table_id, active=True)
            if len(table["checkpoints"]) >= 128:
                raise ValueError("观察点数量已达上限")
            with self.engine.cv:
                if not self.engine._fresh() or self.engine.latest is None or not self.engine.stable:
                    raise TeachConflict("请停车并等待新的稳定相机画面后保存观察点")
                if expected_frame_id is not None and expected_frame_id != self.engine.frame_id:
                    raise TeachConflict("相机画面已更新，请核对后重新保存")
                frame = self.engine.latest.copy()
                frame_id, stamp = self.engine.frame_id, self.engine.stamp
            ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 86])
            if not ok:
                raise ValueError("观察点图片编码失败")
            filename = uuid4().hex + ".jpg"
            image_path = self.images / filename
            image_path.write_bytes(encoded.tobytes())
            point = {"id": uuid4().hex, "label": label, "kind": kind, "frame_id": frame_id,
                     "captured_at": stamp, "image_url": f"/media/teach/{filename}", "pose": None}
            table["checkpoints"].append(point)
            self._map["revision"] += 1
            try:
                self._save()
            except Exception:
                table["checkpoints"].pop()
                self._map["revision"] -= 1
                image_path.unlink(missing_ok=True)
                raise
            return {"ok": True, "checkpoint": point, "map": self.snapshot()}

    def transport(self, owner):
        if owner not in {"server", "ipad"}:
            raise ValueError("蓝牙持有者只能为 server 或 ipad")
        self.cancel_autonomy("蓝牙控制权已改变，自动寻物取消")
        self._abort_calibration("蓝牙持有者切换，标定取消")
        with self._motion_lock, self._lock:
            if self._closed:
                raise TeachConflict("控制服务已关闭")
            if owner == self._owner:
                return {"ok": True, **self.snapshot()["transport"]}
            if owner == "ipad" and not isinstance(self.engine.actuator, BleSerialController):
                raise TeachConflict("只有已配置的 QT2595 BLE 控制器才能移交 iPad")
            if owner == "server" and not isinstance(self.engine.actuator, IPadBLEProxy):
                raise TeachConflict("当前没有可收回的 iPad BLE 租约")
            self._permits.clear()
            self._last_native_step_sequence = None
            self.engine.invalidate_motion()
            self.engine.actuator.close()
            if owner == "ipad":
                self._lease_id = uuid4().hex
                self._lease_generation += 1
                self.engine.actuator = IPadBLEProxy(self._lease_id, self._lease_generation)
            else:
                self._lease_id = None
                self.engine.actuator = self._factory(self.engine.s)
                self.engine.actuator.start()
            self._owner = owner
            return {"ok": True, **self.snapshot()["transport"]}

    def telemetry(self, lease_id, state):
        with self._lock:
            self._lease(lease_id)
            return {"ok": True, "state": self.engine.actuator.update(state)}

    def _lease(self, lease_id):
        if self._owner != "ipad" or not lease_id or lease_id != self._lease_id:
            raise TeachConflict("iPad 蓝牙租约无效或已被电脑收回")

    def _safety(self, command):
        state = self.engine.actuator.snapshot() if hasattr(self.engine.actuator, "snapshot") else {}
        age = state.get("telemetry_age_s")
        if (not state.get("connected") or not state.get("online") or state.get("firmware") != FIRMWARE
                or state.get("protocol_version") != 3 or state.get("slow_step") is not True
                or state.get("step_timing") is not True
                or type(age) not in (int, float) or not math.isfinite(age) or age > 3.5 or age < 0):
            raise TeachConflict(f"需要在线的 {FIRMWARE} 固件和 3.5 秒内硬件状态")
        if state.get("moving"):
            raise TeachConflict("上一短步尚未停止，请等待新状态")
        if command == "f":
            distance, sample_age = state.get("distance_mm"), state.get("sample_age_ms")
            if state.get("ultrasonic_state") != "OK" or type(distance) is not int:
                reason = {"NO_ECHO": "无回波", "OUT_OF_RANGE": "超出量程", "WAITING": "等待测量"}.get(
                    state.get("ultrasonic_state"), "无有效读数")
                raise RangeUnavailable(f"前进已阻止：超声波{reason}；需要 350 毫秒内有效读数，距离至少 15 厘米")
            if type(sample_age) is not int or not 0 <= sample_age <= 350:
                raise RangeUnavailable("前进已阻止：超声波读数已过期；需要 350 毫秒内有效读数")
            if distance < FORWARD_MIN_MM:
                raise NearObstacle(f"前进已阻止：当前距离 {distance / 10:.1f} 厘米，小于 15 厘米")
        return state

    def _log(self, **fields):
        with self._lock:
            event = {"id": uuid4().hex, "at": _utc(), "owner": self._owner, "pose": None,
                     "position_known": False, **fields}
            self._events.append(event)
            self._events = self._events[-1000:]
            if self.log_path.exists() and self.log_path.stat().st_size > 1024 * 1024:
                self.log_path.write_text("", encoding="utf-8")
            with self.log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")

    def _completion_fields(self, command, table_id, step):
        if command not in "fblr":
            return {}
        timing = validate_step_timing(step)
        fields = {"step": timing}
        table = next((t for t in self._map["tables"] if t["id"] == table_id), {})
        calibration = table.get("calibration")
        diameter = table.get("geometry", {}).get("wheel_diameter_mm", 70)
        if (calibration and calibration.get("table_id") == table_id
                and calibration.get("firmware") == FIRMWARE and calibration.get("protocol") == 3
                and calibration.get("wheel_diameter_mm") == diameter):
            fields["calibration_id"] = calibration["id"]
            if command == "f":
                fields["estimated_distance_mm"] = calibration["effective_speed_mm_s"] * timing["total_us"] / 1_000_000
                fields["estimate_source"] = "per_table_ultrasonic_rolling_calibration"
        return fields

    def _dispatch(self, command, table_id=None, completion=None, *, guard=None):
        with self._lock:
            if self._owner == "ipad":
                now = time.monotonic()
                self._permits = {key: p for key, p in self._permits.items() if p["deadline"] > now}
                if command == "0":
                    self._permits.clear()
                elif self._permits:
                    raise TeachConflict("上一 iPad 指令尚未回报完成")
                permit_id = uuid4().hex
                self._permits[permit_id] = {"command": command, "table_id": table_id,
                                            "deadline": now + 4.0, "lease_id": self._lease_id,
                                            "completion": completion}
                self._log(command=command, table_id=table_id, outcome="permit_issued", permit_id=permit_id)
                return {"ok": True, "external_command": command, "lease_id": self._lease_id,
                        "permit_id": permit_id, "expires_in_s": 4.0, "pose": None,
                        "operator_confirmed": True, "boundary_enforced": False}
            controller = self.engine.actuator
        if not hasattr(controller, "command"):
            raise TeachConflict("当前执行器不支持蓝牙单步控制")
        result = controller.command(command, guard=guard) if guard is not None else controller.command(command)
        completed = bool(result.get("ok") and (command == "0" or result.get("done") == f"DONE {command}"))
        fields = {}
        if completed:
            try:
                with self._lock:
                    fields = self._completion_fields(command, table_id, result.get("step"))
            except ValueError as exc:
                completed = False
                result = {**result, "ok": False, "code": "timing_invalid", "detail": str(exc)}
        if result.get("ok") and not completed:
            result = {**result, "ok": False, "code": "completion_missing", "detail": "未收到匹配短步完成回执"}
        self._log(command=command, table_id=table_id, outcome="completed" if completed else "failed",
                  ack=str(result.get("ack", ""))[:80], done=str(result.get("done", ""))[:80],
                  detail=str(result.get("detail", ""))[:220], **fields)
        return {**result, **fields, "pose": None, "operator_confirmed": True, "boundary_enforced": False}

    def motion(self, direction, table_id, *, observation_id=None):
        if self.cancel_autonomy("收到手动运动请求，自动寻物取消"):
            raise TeachConflict("正在停止自动寻物，请等待停车后再手动操作")
        if self._abort_calibration("收到其他手动运动请求，标定取消") is not None:
            raise TeachConflict("正在取消标定并停车，请等待停止后重新操作")
        if direction not in DIRECTIONS:
            raise ValueError("运动方向无效")
        if not self._motion_lock.acquire(blocking=False):
            raise TeachConflict("已有短步请求正在处理")
        try:
            with self._lock:
                if self._closed:
                    raise TeachConflict("控制服务已关闭")
                if self.cancel_autonomy("收到手动运动，自动寻物已取消"):
                    raise TeachConflict("正在停止自动寻物，请等待停车后再手动操作")
                if table_id is not None or self._map["active_table_id"] or observation_id is not None:
                    self._table(table_id, active=True)
                if time.monotonic() < self._cooldown_until:
                    raise TeachConflict("短步刚结束，请等待新状态")
                command = DIRECTIONS[direction]
                self._safety(command)
                if observation_id is not None:
                    if self._table(table_id).get("surface",{}).get("rectangle"):
                        raise TeachConflict("本桌已记录边界，识别后请用全桌覆盖寻物进行定位导航")
                    decision = self.engine.assist_step_valid(observation_id)
                    if not decision.get("ok") or decision.get("command") != "f":
                        raise TeachConflict(decision.get("detail", "视觉结果已失效"))
                    command = "f"
                else:
                    self.engine.invalidate_motion()
            result = self._dispatch(command, table_id)
            with self._lock:
                if self._owner == "server":
                    self._cooldown_until = time.monotonic() + .25
            return result
        finally:
            self._motion_lock.release()

    def stop(self):
        # Bypass the motion lock so a pending short-step completion cannot
        # delay a stop. The BLE controller itself gives zero priority.
        if self._surface is not None:
            self._surface.cancel("操作者请求停车", dispatch=False)
        if self._autonomy is not None:
            self._autonomy.cancel("操作者请求停车")
        with self._lock:
            job = self._calibration_job
            if job and job.active:
                job.cancel("操作者请求 STOP，标定取消")
                job._stop_dispatched = True
            self._permits.clear()
            self.engine.invalidate_motion()
            result = self._dispatch("0", self._map["active_table_id"])
            if job:
                job._stop_result = result
            if job and result.get("external_command"):
                job.set_pending(result)
            return result

    def ack(self, permit_id, lease_id, ack, done=None, step=None):
        with self._lock:
            self._lease(lease_id)
            permit = self._permits.pop(permit_id, None)
            if permit is None or permit["lease_id"] != lease_id:
                raise TeachConflict("许可不存在、已使用或已取消")
            if time.monotonic() > permit["deadline"]:
                self._log(command=permit["command"], table_id=permit["table_id"], outcome="expired",
                          permit_id=permit_id)
                self._notify_completion(permit, {"ok": False, "detail": "单步许可已超过 4 秒"})
                raise TeachConflict("单步许可已超过 4 秒，不能补交确认")
            command = permit["command"]
            completed = ack == f"ACK {command}" and (command == "0" or done == f"DONE {command}")
            fields, error = {}, "iPad 未报告匹配 ACK、STEP 与 DONE"
            if completed:
                try:
                    fields = self._completion_fields(command, permit["table_id"], step)
                    if command in "fblr":
                        sequence = fields["step"]["sequence"]
                        previous = self._last_native_step_sequence
                        if previous is not None and not 0 < ((sequence - previous) & 0xFFFFFFFF) < 0x80000000:
                            raise ValueError("STEP 编号重复或倒退")
                        self._last_native_step_sequence = sequence
                except ValueError as exc:
                    completed, error = False, str(exc)
                    fields = {}
            self._log(command=command, table_id=permit["table_id"], permit_id=permit_id,
                      outcome="completed" if completed else "failed", ack=str(ack)[:80],
                      done=str(done or "")[:80], **fields)
            self._cooldown_until = time.monotonic() + .25
            result = {"ok": completed, "code": "ok" if completed else "completion_missing",
                      "detail": "iPad 已报告短步完成" if completed else error,
                      "ack": ack, "done": done, **fields, "completed_mono": time.monotonic(),
                      "pose": None, "position_known": False}
            self._notify_completion(permit, result)
            return result

    @staticmethod
    def _notify_completion(permit, result):
        completion = permit.get("completion")
        if completion is not None:
            completion["result"] = result
            completion["event"].set()

    def table_data(self, table_id):
        with self._lock:
            return json.loads(json.dumps(self._table(table_id)))

    def set_table_addon(self, table_id, key, value):
        """Trusted server modules may write measured geometry, never client PUT."""
        if key not in {"geometry", "turn_calibration"} or not isinstance(value, dict):
            raise ValueError("不允许写入该地图附加字段")
        if "table_id" in value and value["table_id"] != table_id:
            raise ValueError("测量数据不属于当前地图")
        encoded = json.dumps(value, allow_nan=False)
        if len(encoded) > 128 * 1024:
            raise ValueError("地图测量数据超过大小限制")
        self.cancel_autonomy("地图测量配置已变化，自动寻物取消")
        self._abort_calibration("地图测量配置已变化，速度标定取消")
        with self._lock:
            table = self._table(table_id)
            previous, revision = table.get(key), self._map["revision"]
            table[key] = json.loads(encoded)
            self._map["revision"] += 1
            try:
                self._save()
            except Exception:
                if previous is None:
                    table.pop(key, None)
                else:
                    table[key] = previous
                self._map["revision"] = revision
                raise
            return self.table_data(table_id)

    def _calibration_context(self, table_id):
        with self._lock:
            if self._closed:
                raise CalibrationCancelled("服务已关闭")
            table = self._table(table_id, active=True)
            controller = self.engine.actuator
            if not hasattr(controller, "snapshot"):
                raise CalibrationCancelled("当前执行器没有硬件状态")
            return {"table_id": self._map["active_table_id"], "revision": self._map["revision"],
                    "owner": self._owner, "generation": controller.generation, "state": controller.snapshot(),
                    "wheel_diameter_mm": table.get("geometry", {}).get("wheel_diameter_mm", 70)}

    def _calibration_execute(self, job):
        if not self._motion_lock.acquire(blocking=False):
            raise CalibrationError("另一条运动指令尚未结束")
        try:
            job.check()
            with self._lock:
                self._safety("f")
                self.engine.invalidate_motion()
                external = self._owner == "ipad"
            completion = {"event": threading.Event(), "result": None} if external else None
            result = self._dispatch("f", job.table_id, completion=completion)
            if external:
                job.set_pending(result)
                job.wait_receipt(completion["event"], 4.05)
                result = completion["result"]
            return result
        finally:
            self._motion_lock.release()

    def _calibration_stop(self, job):
        with self._lock:
            if getattr(job, "_stop_dispatched", False):
                return getattr(job, "_stop_result", None) or job.pending_command or {"ok": True, "detail": "已请求停车"}
            job._stop_dispatched = True
            for permit in self._permits.values():
                self._notify_completion(permit, {"ok": False, "detail": "标定停止，原许可已取消"})
            self._permits.clear()
            self.engine.invalidate_motion()
        try:
            result = self._dispatch("0", job.table_id)
        except Exception as exc:
            job._stop_result = {"ok": False, "detail": str(exc)}
            raise
        job._stop_result = result
        if result.get("external_command"):
            job.set_pending(result)
        return result

    def _abort_calibration(self, reason):
        with self._lock:
            job = self._calibration_job
            if job is None or not job.active:
                return None
            job.cancel(reason)
        return self._calibration_stop(job)

    def cancel_active_calibration(self, reason="manual override"):
        return self._abort_calibration(reason)

    def _calibration_commit(self, job, result):
        with self._lock:
            if self._calibration_job is not job or job.cancel_event.is_set():
                raise CalibrationCancelled("标定已被取消，未保存结果")
            context = self._calibration_context(job.table_id)
            if any(context[key] != value for key, value in job.baseline.items()):
                raise CalibrationCancelled("当前地图或连接已变化，未保存标定")
            table = self._table(job.table_id, active=True)
            previous, revision = table.get("calibration"), self._map["revision"]
            table["calibration"] = result
            self._map["revision"] += 1
            try:
                self._save()
            except Exception:
                if previous is None:
                    table.pop("calibration", None)
                else:
                    table["calibration"] = previous
                self._map["revision"] = revision
                raise

    def calibration_start(self, table_id, repetitions=3, samples=3):
        if self.cancel_autonomy("开始速度标定，自动寻物取消"):
            raise TeachConflict("正在停止自动寻物，请等待停车后开始标定")
        if not self._motion_lock.acquire(blocking=False):
            raise TeachConflict("已有运动请求正在处理")
        try:
            with self._lock:
                if self.cancel_autonomy("开始速度标定，自动寻物取消"):
                    raise TeachConflict("正在停止自动寻物，请等待停车后开始标定")
                if self._calibration_job and self._calibration_job.active:
                    raise TeachConflict("已有速度标定任务正在进行")
                self._table(table_id, active=True)
                self._safety("f")
                if self._permits:
                    raise TeachConflict("iPad 尚有未完成指令，请先停车")
                self.engine.invalidate_motion()
                try:
                    job = CalibrationJob(table_id, repetitions, samples,
                                         context=lambda: self._calibration_context(table_id),
                                         execute=self._calibration_execute, stop=self._calibration_stop,
                                         commit=self._calibration_commit)
                except CalibrationError as exc:
                    raise TeachConflict(str(exc)) from exc
                self._calibration_job = job
        finally:
            self._motion_lock.release()
        job.start()
        return {"ok": True, **job.snapshot()}

    def _job(self, session_id):
        with self._lock:
            job = self._calibration_job
            if job is None or job.id != session_id:
                raise TeachConflict("标定会话不存在或已由新会话替换")
            return job

    def calibration_status(self, session_id):
        return self._job(session_id).heartbeat()

    def calibration_cancel(self, session_id):
        job = self._job(session_id)
        job.heartbeat()
        if job.active:
            job.cancel("操作者取消标定")
            self._calibration_stop(job)
        return {"ok": True, **job.snapshot()}

    def observe(self, text, reference_image, table_id):
        if self._autonomy is not None and self._autonomy.active:
            raise TeachConflict("自动寻物正在识别，请先停车后再单独观察")
        if self._calibration_job and self._calibration_job.active:
            raise TeachConflict("请先结束速度标定，再进行视觉识别")
        with self._lock:
            self._table(table_id, active=True)
        result = self.engine.assist_observe(text, reference_image)
        with self._lock:
            self._table(table_id, active=True)
        return {**result, "table_id": table_id, "pose": None, "boundary_enforced": False}

    def cancel_autonomy(self, reason="自动寻物取消"):
        if self._surface is not None and self._surface.cancel(reason):
            return True
        auto = self._autonomy
        if auto is not None and auto.active:
            auto.stop(reason)
            return True
        return False

    def close(self):
        if self._surface is not None:
            self._surface.cancel("服务关闭")
        if self._autonomy is not None:
            self._autonomy.close()
        self._abort_calibration("服务关闭，标定取消")
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._permits.clear()
            controller = self.engine.actuator
        close = getattr(controller, "close", None)
        if callable(close):
            close()
        if self._calibration_job:
            self._calibration_job.join(timeout=1.0)
