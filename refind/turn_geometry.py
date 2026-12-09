"""Per-table rolling estimates and operator-measured turns, never a pose sensor.

This module only reads transport snapshots/events and saves trusted table addons.
It never submits a wheel command, including when a recording is cancelled.
"""
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
import threading
import time
from uuid import uuid4

from .ble_serial import FIRMWARE, TURN_SCALE
from .teach import TeachConflict


DEFAULT_DIAMETER_MM = 70.0
DEFAULT_TRACK_MM = 153.0
ACTIVE_PHASES = {"collecting", "ready_for_measurement"}
MOVEMENTS = set("01234fblr")
IDS = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def _identifier(value):
    if not isinstance(value, str) or not IDS.fullmatch(value):
        raise ValueError("ID 仅允许 1–64 个字母、数字、下划线或短横线")
    return value


def _number(value, label, *, minimum=0, maximum=360, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < minimum or value > maximum or (positive and value <= 0)):
        raise ValueError(f"{label}需要有效范围内的有限数字")
    return float(value)


def _geometry(table):
    value = table.get("geometry")
    stored = value is not None
    if value is None:
        value = {"wheel_diameter_mm": DEFAULT_DIAMETER_MM, "track_width_mm": DEFAULT_TRACK_MM}
    if not isinstance(value, dict) or value.get("table_id", table["id"]) != table["id"]:
        raise ValueError("几何尺寸不属于当前桌子")
    diameter = _number(value.get("wheel_diameter_mm"), "轮径", maximum=1000, positive=True)
    width = value.get("track_width_mm")
    if width is not None:
        width = _number(width, "轮距", maximum=3000, positive=True)
    return {"table_id": table["id"], "wheel_diameter_mm": diameter, "track_width_mm": width,
            "source": "user_provided_dimensions", "stored": stored,
            "calibrated": False}


def _signature(geometry):
    return [geometry["wheel_diameter_mm"], geometry["track_width_mm"]]


def _speed_calibration(table):
    value = table.get("calibration")
    if not isinstance(value, dict) or value.get("table_id") != table["id"]:
        return None
    if (value.get("source") != "ultrasonic_rolling_estimate" or value.get("firmware") != FIRMWARE
            or value.get("protocol") != 3 or not isinstance(value.get("id"), str)):
        return None
    if any(type(value.get(key)) not in (int, float) or not math.isfinite(value[key]) or value[key] <= 0
           for key in ("mean_step_mm", "effective_speed_mm_s")):
        return None
    diameter = value.get("wheel_diameter_mm", DEFAULT_DIAMETER_MM)
    if (type(diameter) not in (int, float) or not math.isfinite(diameter)
            or not math.isclose(diameter, _geometry(table)["wheel_diameter_mm"], rel_tol=1e-9, abs_tol=1e-9)):
        return None
    return value


def _timing(value):
    if not isinstance(value, dict) or set(value) != {"sequence", "total_us", "drive_us"}:
        raise TeachConflict("完成记录缺少有效的固件 STEP 计时")
    if any(type(value[key]) is not int or not 0 <= value[key] <= 0xFFFFFFFF for key in value):
        raise TeachConflict("固件 STEP 计时字段无效")
    if not 0 < value["drive_us"] <= value["total_us"]:
        raise TeachConflict("固件 STEP 总时间和驱动时间不一致")
    return deepcopy(value)


@dataclass
class _Session:
    id: str
    table_id: str
    direction: str
    baseline: dict
    cursor: str | None
    created_at: str
    created_mono: float
    phase: str = "collecting"
    message: str = "请对齐可量角参考，只手动点击同向短步至少两次，再输入实际转角。停车会取消本轮记录。"
    records: list = field(default_factory=list)
    result: dict | None = None


class TurnGeometry:
    """Read-only guard around manually initiated same-direction turn samples."""

    def __init__(self, manager, *, watch=True, clock=time.monotonic):
        self.manager = manager
        manager._turn_service = self
        self.clock = clock
        self._sessions = {}
        self._quit = threading.Event()
        self._thread = None
        self._watch_enabled = watch

    def close(self):
        self._quit.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def has_active_session(self):
        with self.manager._lock:
            return any(session.phase in ACTIVE_PHASES for session in self._sessions.values())

    def _watch(self):
        while not self._quit.wait(.25):
            with self.manager._lock:
                for session in self._sessions.values():
                    if session.phase in ACTIVE_PHASES:
                        self._refresh(session)

    def geometry(self, table_id, target_angle_deg=90):
        _identifier(table_id)
        target = _number(target_angle_deg, "目标角度")
        with self.manager._lock:
            table = self.manager.table_data(table_id)
            geometry = _geometry(table)
            speed = _speed_calibration(table)
            old_speed = table.get("calibration")
            recorded_diameter = old_speed.get("wheel_diameter_mm", DEFAULT_DIAMETER_MM) if isinstance(old_speed, dict) else None
            configuration_mismatch = (isinstance(old_speed, dict) and old_speed.get("table_id") == table_id
                and (type(recorded_diameter) not in (int, float) or not math.isfinite(recorded_diameter)
                     or not math.isclose(recorded_diameter, geometry["wheel_diameter_mm"], rel_tol=1e-9, abs_tol=1e-9)))
            radius = geometry["wheel_diameter_mm"] / 2
            step = speed["mean_step_mm"] if speed else None
            velocity = speed["effective_speed_mm_s"] if speed else None
            omega = velocity / radius if velocity is not None else None
            angle = step / radius if step is not None else None
            predicted = math.degrees(2 * step * TURN_SCALE / geometry["track_width_mm"]) if step is not None and geometry["track_width_mm"] is not None else None
            derived = {"wheel_radius_mm": radius, "mean_step_mm": step, "effective_speed_mm_s": velocity,
                       "wheel_angular_speed_rad_s": omega,
                       "wheel_rpm": omega * 60 / (2 * math.pi) if omega is not None else None,
                       "wheel_angle_per_step_rad": angle,
                       "wheel_angle_per_step_deg": math.degrees(angle) if angle is not None else None,
                       "kinematic_turn_deg_per_step": {"left": predicted, "right": -predicted if predicted is not None else None},
                       "calibration_id": speed["id"] if speed else None,
                       "speed_calibration_status": "configuration_mismatch" if configuration_mismatch else "ready" if speed else "not_available",
                       "wheel_source": "rolling_without_slip_estimate" if speed else None,
                       "turn_source": "kinematic_estimate" if predicted is not None else None,
                       "encoder_measured": False, "yaw_sensor_measured": False, "turn_drive_scale": TURN_SCALE,
                       "assumptions": ["rolling_without_slip", "equal_left_right_wheel_travel_for_turn_estimate"],
                       "position_known": False, "pose": None}
            saved = table.get("turn_calibration") or {}
            turns = {"table_id": table_id}
            suggestions = {"target_angle_deg": target, "auto_execute": False}
            for direction in ("left", "right"):
                record = deepcopy(saved.get(direction)) if isinstance(saved, dict) else None
                if not isinstance(record, dict) or record.get("table_id") != table_id:
                    record = None
                valid = (isinstance(record, dict) and record.get("table_id") == table_id
                         and record.get("firmware") == FIRMWARE
                         and record.get("source") == "user_measured" and record.get("direction") == direction
                         and record.get("geometry_signature") == _signature(geometry)
                         and record.get("speed_calibration_id") == (speed["id"] if speed else None))
                if record is not None:
                    record["valid_for_current_configuration"] = bool(valid)
                turns[direction] = record
                mean = record.get("mean_deg_per_step") if valid else predicted
                source = "user_measured" if valid else "kinematic_estimate"
                if type(mean) in (int, float) and math.isfinite(mean) and mean > 0:
                    fractional = target / mean
                    count = int(math.floor(fractional + .5)) if target else 0
                    count = max(1, count) if target else 0
                    suggestions[direction] = {"estimated_steps": fractional, "suggested_steps": count,
                                              "predicted_angle_deg": count * mean, "source": source,
                                              "auto_execute": False, "sensor_confirmed": False}
                else:
                    suggestions[direction] = None
            return {"ok": True, "table_id": table_id, "geometry": geometry, "derived": derived,
                    "turn_calibration": turns, "suggestions": suggestions,
                    "message": ("当前轮径与旧速度标定配置不匹配，请重新标定；未沿用旧轮速或转角估算。" if configuration_mismatch else
                                "尺寸由用户提供；轮角速度及运动学转角为不打滑滚动估算。建议步数不自动执行，实际转角需人工测量。")}

    def set_geometry(self, table_id, wheel_diameter_mm, track_width_mm):
        _identifier(table_id)
        diameter = _number(wheel_diameter_mm, "轮径", maximum=1000, positive=True)
        width = None if track_width_mm is None else _number(track_width_mm, "轮距", maximum=3000, positive=True)
        with self.manager._lock:
            self.manager.table_data(table_id)
            value = {"table_id": table_id, "wheel_diameter_mm": diameter, "track_width_mm": width,
                     "source": "user_provided_dimensions", "updated_at": datetime.now(timezone.utc).isoformat()}
            self.manager.set_table_addon(table_id, "geometry", value)
            for session in self._sessions.values():
                if session.phase in ACTIVE_PHASES:
                    self._refresh(session)
            return self.geometry(table_id)

    def _context(self, table_id):
        table = self.manager.table_data(table_id)
        controller = self.manager.engine.actuator
        state = controller.snapshot() if hasattr(controller, "snapshot") else {}
        if (self._quit.is_set() or getattr(self.manager, "_closed", False) or self.manager._map.get("active_table_id") != table_id
                or not state.get("online") or not state.get("connected")
                or state.get("firmware") != FIRMWARE or state.get("protocol_version") != 3
                or state.get("slow_step") is not True or state.get("step_timing") is not True):
            raise TeachConflict("桌子、连接或 V3 硬件状态已变化，请重新开始人工转向记录")
        age = state.get("telemetry_age_s")
        if type(age) not in (int, float) or not math.isfinite(age) or not 0 <= age <= 3.5:
            raise TeachConflict("蓝牙遥测已过期，本轮转向记录失效")
        job = getattr(self.manager, "_calibration_job", None)
        if job is not None and job.active:
            raise TeachConflict("速度标定正在运行，不能同时记录人工转向")
        geometry = _geometry(table)
        speed = _speed_calibration(table)
        generation = state.get("generation", getattr(controller, "generation", None))
        if type(generation) is not int or generation < 0:
            raise TeachConflict("当前连接缺少可核对的控制代次")
        return {"revision": self.manager._map["revision"], "owner": self.manager._owner,
                "lease_id": getattr(self.manager, "_lease_id", None),
                "generation": generation,
                "geometry_signature": _signature(geometry), "speed_calibration_id": speed["id"] if speed else None}, state

    def start(self, table_id, direction, operator_confirmed):
        if self.manager.cancel_autonomy("开始人工转角记录，自动寻物已取消"):
            raise TeachConflict("正在停止自动寻物，请等待停车后开始记录")
        _identifier(table_id)
        if direction not in {"left", "right"} or operator_confirmed is not True:
            raise ValueError("请选择左或右，并明确确认已对齐可量角参考")
        with self.manager._lock:
            if self.manager.cancel_autonomy("开始人工转角记录，自动寻物已取消"):
                raise TeachConflict("正在停止自动寻物，请等待停车后开始记录")
            for previous in self._sessions.values():
                if previous.phase in ACTIVE_PHASES:
                    self._refresh(previous)
                    if previous.phase in ACTIVE_PHASES:
                        raise TeachConflict("已有人工转向记录，请先确认或取消上一轮")
            context, state = self._context(table_id)
            if state.get("moving") is not False or self.manager._permits or self.manager._motion_lock.locked():
                raise TeachConflict("请先停车并等待上一条指令完成，再开始人工转向记录")
            events = self.manager._events
            cursor = events[-1].get("id") if events else None
            if events and not isinstance(cursor, str):
                raise TeachConflict("运动日志缺少可信事件 ID，请刷新服务后重试")
            if len(self._sessions) >= 32:
                finished = next((key for key, value in self._sessions.items() if value.phase not in ACTIVE_PHASES), None)
                if finished is not None:
                    self._sessions.pop(finished)
            session = _Session(uuid4().hex, table_id, direction, context, cursor,
                               datetime.now(timezone.utc).isoformat(), self.clock())
            self._sessions[session.id] = session
            if self._watch_enabled and self._thread is None:
                self._thread = threading.Thread(target=self._watch, name="refind-turn-recording", daemon=True)
                self._thread.start()
            return self._view(session)

    def _invalid(self, session, message):
        session.phase, session.message = "invalidated", message

    def _refresh(self, session):
        if session.phase not in ACTIVE_PHASES:
            return
        try:
            if self.clock() - session.created_mono > 900:
                raise TeachConflict("本轮人工转向记录已超过 15 分钟，请重新对齐参考")
            context, _ = self._context(session.table_id)
            if context != session.baseline:
                raise TeachConflict("地图、几何尺寸、速度标定或蓝牙持有者/代次已变化，本轮记录失效")
            events = self.manager._events
            start = 0
            if session.cursor is not None:
                start = next((i + 1 for i, event in enumerate(events) if event.get("id") == session.cursor), None)
                if start is None:
                    raise TeachConflict("本轮日志游标已过期，不能补算转向记录")
            expected = "l" if session.direction == "left" else "r"
            for event in events[start:]:
                event_id = event.get("id")
                if not isinstance(event_id, str):
                    raise TeachConflict("运动事件缺少可信 ID")
                session.cursor = event_id
                command, outcome = event.get("command"), event.get("outcome")
                if command == "manual_override" or outcome == "manual_override":
                    raise TeachConflict("收到其他控制入口的手动覆盖，本轮记录已取消")
                if command not in MOVEMENTS:
                    continue
                if command != expected or event.get("table_id") != session.table_id:
                    raise TeachConflict("收到停车、其他方向、全速或其他桌子的指令，本轮记录失效")
                if outcome in {"failed", "expired", "cancelled"}:
                    raise TeachConflict("本轮短步未可靠完成，请重新开始")
                if outcome != "completed":
                    continue
                if any(record["event_id"] == event_id for record in session.records):
                    raise TeachConflict("运动事件 ID 重复，不能重复计入")
                timing = _timing(event.get("step"))
                if event.get("owner") != session.baseline["owner"]:
                    raise TeachConflict("短步记录来自不同控制持有者")
                if session.records:
                    advance = (timing["sequence"] - session.records[-1]["step"]["sequence"]) & 0xFFFFFFFF
                    if not 0 < advance < 0x80000000:
                        raise TeachConflict("固件 STEP 序号重复或倒退，不能重复计入")
                if len(session.records) >= 512:
                    raise TeachConflict("本轮超过 512 个短步，请分段重新测量")
                session.records.append({"event_id": event_id, "step": timing})
            session.phase = "ready_for_measurement" if len(session.records) >= 2 else "collecting"
            session.message = ("已取得至少两次同向成功短步；请用量角参考测量累计转角并输入，不要继续移动。"
                               if session.phase == "ready_for_measurement" else "请只手动点击同向短步至少两次；停车或其他方向会使本轮失效。")
        except (ValueError, TypeError, AttributeError) as exc:
            self._invalid(session, str(exc) or "无法核对本轮硬件和日志状态")

    def _session(self, session_id):
        _identifier(session_id)
        session = self._sessions.get(session_id)
        if session is None:
            raise TeachConflict("人工转向会话不存在或已过期")
        return session

    def _view(self, session):
        self._refresh(session)
        state = self.manager.engine.actuator.snapshot()
        can_confirm = (session.phase == "ready_for_measurement" and state.get("moving") is False
                       and not self.manager._permits and not self.manager._motion_lock.locked())
        return {"ok": True, "session_id": session.id, "table_id": session.table_id,
                "direction": session.direction, "phase": session.phase, "count": len(session.records),
                "can_confirm": can_confirm, "message": session.message, "created_at": session.created_at,
                "event_ids": [row["event_id"] for row in session.records],
                "total_duration_s": sum(row["step"]["total_us"] for row in session.records) / 1_000_000,
                "calibration": deepcopy(session.result), "sends_motion": False,
                "sensor_confirmed": False, "position_known": False, "pose": None}

    def status(self, session_id):
        with self.manager._lock:
            return self._view(self._session(session_id))

    def cancel(self, session_id):
        with self.manager._lock:
            session = self._session(session_id)
            if session.phase in ACTIVE_PHASES:
                session.phase = "cancelled"
                session.message = "已取消本轮人工测量记录；本功能没有发送运动或停车指令。"
            return self._view(session)

    def confirm(self, session_id, measured_angle_deg, measurement_note):
        angle = _number(measured_angle_deg, "实测角度")
        if not isinstance(measurement_note, str) or not 1 <= len(measurement_note.strip()) <= 1000:
            raise ValueError("请填写 1–1000 字的人工测量说明")
        with self.manager._lock:
            session = self._session(session_id)
            current = self._view(session)
            if not current["can_confirm"]:
                raise TeachConflict(session.message if session.phase == "invalidated" else "至少完成两次同向短步并等待停车后，才能提交实测角度")
            total_us = sum(row["step"]["total_us"] for row in session.records)
            result = {"id": uuid4().hex, "table_id": session.table_id, "direction": session.direction, "firmware": FIRMWARE,
                      "observed_angle_deg": angle, "count": len(session.records),
                      "mean_deg_per_step": angle / len(session.records),
                      "effective_deg_s": angle * 1_000_000 / total_us, "total_us": total_us,
                      "source": "user_measured", "sensor_confirmed": False,
                      "measurement_note": measurement_note.strip(),
                      "event_ids": [row["event_id"] for row in session.records],
                      "time_basis": "sum_firmware_total_us_excludes_operator_pause",
                      "geometry_signature": session.baseline["geometry_signature"],
                      "speed_calibration_id": session.baseline["speed_calibration_id"],
                      "created_at": datetime.now(timezone.utc).isoformat()}
            table = self.manager.table_data(session.table_id)
            existing = deepcopy(table.get("turn_calibration") or {})
            existing.update(table_id=session.table_id)
            existing.setdefault("left", None)
            existing.setdefault("right", None)
            existing[session.direction] = result
            self.manager.set_table_addon(session.table_id, "turn_calibration", existing)
            session.phase = "completed"
            session.result = result
            session.message = "已保存本桌的人工实测转角；这不是编码器或 IMU 自动确认的姿态。"
            return self._view(session)
