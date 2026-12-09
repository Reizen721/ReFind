"""Explicitly started, bounded visual search on the Windows BLE connection.

Observe the current heading first, then turn in two-step groups only until a
target is seen. Without measured yaw this is a bounded estimated scan, never a
claim of 360 degrees or table-edge protection.
One centered observation authorizes the single sonar-controlled approach;
image reception remains paused throughout that forward leg.
"""
from copy import deepcopy
from datetime import datetime, timezone
import math
import threading
import time
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from .ble_serial import BleSerialController, FIRMWARE, FORWARD_MIN_MM, CRUISE_TERMINAL, validate_view_sync
from .teach import TeachConflict
from .teach_api import MAX_PHOTO, _authorized, _call, _reference_image
from .engine import ObservationRetry
from . import earbud_demo


class SearchCancelled(Exception):
    pass


class ApproachStopped(Exception):
    pass


class AutoSearch:
    HEARTBEAT_S = 6.0
    MAX_RUNTIME_S = 300.0
    MAX_ALIGN_STEPS = 16
    TURN_REPETITIONS = 2
    MOTION_SETTLE_S = 1.0
    MAX_CRUISE_S = 20.0
    RENEW_INTERVAL_S = .5

    def __init__(self, manager):
        self.manager, self.engine = manager, manager.engine
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.worker = self.watcher = None
        self.job = None
        self.controller = None
        self.baseline = None
        self.last_heartbeat = self.started = self.after_motion = 0.0
        self.cancel_reason = ""
        self.wait_started = None
        self.paused_s = 0.0
        self.resume_phase = "starting"
        self.visual_floor = 0
        self.view_after = 0.0
        self.expected_motion_epoch = None
        self.cruising = False
        self.images_paused = False
        self.manager._autonomy = self

    @property
    def active(self):
        with self.lock:
            return bool(self.job and self.job["active"])

    def status(self, session=""):
        with self.lock:
            if self.job and self.job["active"] and session == self.job["id"]:
                self.last_heartbeat = time.monotonic()
            job = deepcopy(self.job)
            if job:
                job["waiting_seconds"] = round(self.paused_s + (time.monotonic() - self.wait_started if self.wait_started is not None else 0), 1)
            return {"ok": True, "job": job,
                    "policy": {"motion_settle_s": self.MOTION_SETTLE_S,
                               "capture_interval_s": self.engine.s["capture_interval"],
                               "camera_trigger": "software_after_firmware_quiet_window"}}

    def _context(self):
        manager = self.manager
        if manager._closed or manager._owner != "server" or not isinstance(self.engine.actuator, BleSerialController):
            raise TeachConflict("自动寻物需要由 Windows 持有 QT2595 蓝牙连接")
        state = self.engine.actuator.snapshot()
        age = state.get("telemetry_age_s")
        if (not state.get("online") or not state.get("connected") or state.get("firmware") != FIRMWARE
                or state.get("protocol_version") != 3 or not state.get("slow_step") or not state.get("step_timing")
                or type(age) not in (int, float) or not math.isfinite(age) or not 0 <= age <= 3.5):
            raise TeachConflict(f"自动寻物需要在线的 {FIRMWARE} 和新鲜硬件状态")
        try:
            validate_view_sync(state)
        except ValueError as exc:
            raise TeachConflict(str(exc)) from exc
        if (state.get("continuous_forward") is not True or type(state.get("cruise_id")) is not int
                or not 0 <= state["cruise_id"] <= 0xFFFFFFFF):
            raise TeachConflict("需要 FW11 单次持续前进能力与巡航编号")
        return (manager._map["active_table_id"], manager._map["revision"], self.engine.actuator.generation), state

    def start(self, table_id, text, reference=None, scan_steps=6, operator_confirmed=False, *, demo=False, supervised_scan=False):
        if operator_confirmed is not True:
            raise ValueError("请确认有足够的转向和前进空间，远离桌沿")
        if not isinstance(text, str) or len(text) > 500 or (not text.strip() and reference is None):
            raise ValueError("请描述目标或上传参考图片")
        if type(scan_steps) is not int or not 4 <= scan_steps <= 36:
            raise ValueError("扫描步数必须为 4–36 的整数")
        with self.manager._motion_lock, self.manager._lock, self.lock:
            if self.job and self.job["active"]:
                raise TeachConflict("已有自动寻物任务，请先停车")
            if any(thread is not None and thread.is_alive() for thread in (self.worker, self.watcher)):
                raise TeachConflict("上一自动任务尚未完全退出，请稍后再开始")
            if self.manager._surface is not None and self.manager._surface.active:
                raise TeachConflict("请先结束当前桌面任务")
            if demo:
                if table_id != self.manager._map["active_table_id"]:
                    raise TeachConflict("当前桌面已切换，请刷新演示页后再开始")
            elif supervised_scan:
                if table_id is not None:
                    raise ValueError("人工看护环扫不能同时指定边界地图")
            else:
                surface = self.manager._table(table_id, active=True).get("surface", {})
                if surface.get("rectangle") or surface.get("corner_trace") or surface.get("corner_draft"):
                    raise TeachConflict("本桌已记录边界，请使用全桌覆盖寻物；旧环扫没有车位反馈")
            baseline, state = self._context()
            if demo and state.get("timed") != 1:
                raise TeachConflict("演示需要支持计时行驶的 QT2595 固件")
            if state.get("moving") or self.manager._permits:
                raise TeachConflict("请先停车并等待上一指令完成")
            calibration = self.manager._calibration_job
            if calibration is not None and calibration.active:
                raise TeachConflict("请先结束速度标定")
            turns = getattr(self.manager, "_turn_service", None)
            if turns is not None and turns.has_active_session():
                raise TeachConflict("请先结束人工转角记录")
            with self.engine.cv:
                if self.engine.missing_key or self.engine.s["model_mode"] != "api":
                    raise TeachConflict("请先配置视觉模型，再开始自动寻物")
                self.engine.autonomous_active = True
                if demo:
                    self.engine.found_until = self.engine.indicator_until = 0.0
                self.engine.invalidate_motion()
            self.cancel_event = threading.Event()
            self.cancel_reason = ""
            self.wait_started = None
            self.paused_s = 0.0
            self.resume_phase = "starting"
            self.visual_floor = 0
            self.cruising = self.images_paused = False
            self.controller, self.baseline = self.engine.actuator, baseline
            self.started = self.last_heartbeat = time.monotonic()
            self.after_motion = self.started
            self.view_after = self.started
            self.expected_motion_epoch = state["motion_epoch"]
            self.job = {"id": uuid4().hex, "active": True, "phase": "starting", "detail": "先观察当前朝向，未找到才开始转向",
                        "error": "", "table_id": table_id, "target_text": text.strip(),
                        "scan_index": 0, "scan_round": 0, "total_scan_groups": 0,
                        "scan_steps": scan_steps, "forward_steps": 0, "turn_steps": 0,
                        "last_observation": None, "stop_distance_mm": FORWARD_MIN_MM,
                        "turn_repetitions": self.TURN_REPETITIONS, "retry_count": 0, "waiting_seconds": 0.0,
                        "motion_settle_s": self.MOTION_SETTLE_S, "scan_views": [],
                        "chosen_view": None, "return_plan": None,
                        "strategy": "observe_then_scan", "circle_plan": None, "cruise": None,
                        "angle_confirmed": False, "scan_source": "estimated_steps",
                        "boundary_enforced": False, "position_known": False,
                        "started_at": datetime.now(timezone.utc).isoformat(), "events": []}
            if demo:
                self.job.update(strategy="earbud_demo", demo_stage=0, detail="准备向纸巾包前进")
            self.worker = threading.Thread(target=self._run, args=(text.strip(), reference),
                                           name="refind-auto-search", daemon=True)
            self.watcher = threading.Thread(target=self._watch, name="refind-auto-watch", daemon=True)
            self.worker.start()
            self.watcher.start()
            return {"ok": True, "job": deepcopy(self.job)}

    def cancel(self, reason="自动寻物已取消"):
        with self.lock:
            if self.job and self.job["active"]:
                if not self.cancel_event.is_set():
                    self.cancel_reason = reason
                self.cancel_event.set()

    def stop(self, reason="操作者停止自动寻物"):
        self.cancel(reason)
        result = self.manager.stop()
        return {**self.status(), "stop": result}

    def close(self):
        if self.active:
            self.stop("服务关闭，自动寻物停止")
        if self.worker and self.worker is not threading.current_thread():
            self.worker.join(timeout=1.0)

    def _check(self):
        if self.cancel_event.is_set():
            raise SearchCancelled(self.cancel_reason or "自动寻物已取消")
        now = time.monotonic()
        with self.engine.cv:
            fresh = self.engine._fresh()
        if not fresh and not self.cruising:
            self._begin_wait("waiting_camera", "图像暂未收到，保留进度并持续监听新图")
        if self._active_elapsed(now) > self.MAX_RUNTIME_S:
            raise SearchCancelled("自动寻物达到 5 分钟有效运行上限，已停车；等待图像的时间不计入")
        if now - self.last_heartbeat > self.HEARTBEAT_S:
            raise SearchCancelled("控制页面心跳中断超过 6 秒，已停车")
        with self.manager._lock:
            baseline, _ = self._context()
            if self.engine.actuator is not self.controller or baseline != self.baseline:
                raise SearchCancelled("地图或蓝牙连接已改变，自动寻物已取消")

    def _active_elapsed(self, now=None):
        now = time.monotonic() if now is None else now
        with self.lock:
            waiting = now - self.wait_started if self.wait_started is not None else 0.0
            return max(0.0, now - self.started - self.paused_s - waiting)

    def _begin_wait(self, phase, detail):
        with self.lock:
            if self.wait_started is None:
                self.wait_started = time.monotonic()
                self.resume_phase = self.job["phase"]
            if self.job["phase"] != phase:
                self._phase(phase, detail)

    def _end_wait(self):
        with self.lock:
            if self.wait_started is not None:
                self.paused_s += max(0.0, time.monotonic() - self.wait_started)
                self.wait_started = None
                self._phase(self.resume_phase, "新图像和识别通道已就绪，继续当前进度")

    def _write_guard(self, *, require_frame=False):
        # Runs in the BLE write lock immediately before sending. No manager
        # lock is acquired here: STOP can always cancel queued movement.
        return (not self.cancel_event.is_set() and self.engine.actuator is self.controller
                and self.manager._owner == "server" and not self.manager._closed
                and self.controller.generation == self.baseline[2]
                and (self.manager._map["active_table_id"], self.manager._map["revision"]) == self.baseline[:2]
                and time.monotonic() - self.last_heartbeat <= self.HEARTBEAT_S
                and self._active_elapsed() <= self.MAX_RUNTIME_S
                and (not require_frame or self.engine._fresh()))

    def _watch(self):
        while not self.cancel_event.wait(.15):
            if not self.active:
                return
            try:
                self._check()
            except Exception as exc:
                self.cancel(str(exc))
                self.manager.stop()
                return

    def _phase(self, phase, detail, **fields):
        with self.lock:
            if not phase.startswith("waiting_"):
                self.resume_phase = phase
            self.job.update(phase=phase, detail=detail, **fields)
            self.job["events"].append({"phase": phase, "detail": detail,
                                       "at": datetime.now(timezone.utc).isoformat()})
            self.job["events"] = self.job["events"][-80:]

    def _wait_ready(self, *, visual=False):
        deadline = time.monotonic() + max(10.0, self.engine.s["frame_max_age"] * 2)
        while True:
            self._check()
            state = self.controller.snapshot()
            now = time.monotonic()
            ready = not state.get("moving") and now >= self.manager._cooldown_until
            if visual:
                settled = now >= self.view_after
                synchronized = (state.get("view_ready") is True
                                and state.get("motion_epoch") == self.expected_motion_epoch)
                with self.engine.cv:
                    image_ready = (self.engine.last_frame > self.view_after and self.engine.frame_id > self.visual_floor
                                   and self.engine._fresh() and self.engine.stable)
                    model_ready = not self.engine.busy
                    interval_ready = now >= self.engine.next_run
                ready = ready and settled and synchronized and image_ready and model_ready and interval_ready
                if not settled:
                    self._begin_wait("waiting_settle", "运动已完成，保持静止至少 1 秒后等待新图")
                elif not synchronized:
                    self._begin_wait("waiting_sync", "等待固件确认本次运动代次已停稳")
                    if now >= deadline:
                        raise TeachConflict("固件停稳反馈未匹配本次运动，请检查连接或板子是否重启")
                elif not image_ready:
                    self._begin_wait("waiting_camera", "图像暂未收到，保留当前朝向和进度，持续监听")
                elif not model_ready:
                    self._begin_wait("waiting_model", "等待当前识别返回，任务仍在运行")
                elif not interval_ready:
                    self._begin_wait("waiting_interval", "等待识别间隔，随后继续当前进度")
            if ready:
                if visual:
                    self._end_wait()
                return
            if not visual and now >= deadline:
                raise TeachConflict("等待停车反馈超时")
            self.cancel_event.wait(.04)

    def _move(self, command, observation_id=None):
        self._wait_ready()
        manager = self.manager
        if not manager._motion_lock.acquire(blocking=False):
            raise TeachConflict("其他运动请求正在处理，自动寻物已停止")
        try:
            with manager._lock:
                self._check()
                manager._safety(command)
                if command == "f":
                    decision = self.engine.assist_step_valid(observation_id)
                    if not decision.get("ok"):
                        if not self.engine._fresh() or not self.engine.stable:
                            raise ObservationRetry("waiting_camera", "前进前图像暂不可用，等待新图重新识别")
                        raise TeachConflict(decision.get("detail", "本次中区识别已失效"))
                else:
                    self.engine.invalidate_motion()
            event, job_id = self.cancel_event, self.job["id"]
            write_state = {"camera_denied": False}
            def guard():
                current = (self.cancel_event is event and not event.is_set()
                           and self.job["id"] == job_id and self._write_guard())
                if not current:
                    return False
                if command == "f" and not self.engine._fresh():
                    write_state["camera_denied"] = True
                    return False
                return True
            result = manager._dispatch(command, self.job["table_id"], guard=guard)
            self._check()
            if not result.get("ok"):
                if command == "f" and result.get("code") == "cancelled" and write_state["camera_denied"]:
                    # Only this explicit pre-write denial guarantees no motion
                    # was sent. Timeouts and missing ACKs are never replayed.
                    raise ObservationRetry("waiting_camera", "图像在发送前超时，未发前进，继续等图")
                if command == "f" and "TOO_CLOSE" in result.get("detail", "") and self._range() <= FORWARD_MIN_MM:
                    raise ApproachStopped("目标已识别，前进期间达到 15 cm 近物停车范围；未把超声波距离当作目标距离")
                raise TeachConflict(result.get("detail", "未收到完整短步回执，自动寻物已停止"))
            with manager._lock:
                manager._cooldown_until = time.monotonic() + .1
            self.after_motion = time.monotonic()
            self.view_after = self.after_motion + self.MOTION_SETTLE_S
            self.expected_motion_epoch = (self.expected_motion_epoch + 1) & 0xFFFFFFFF
            with self.lock:
                key = "forward_steps" if command == "f" else "turn_steps"
                self.job[key] += 1
            return result
        finally:
            manager._motion_lock.release()

    def _turn(self, command):
        for _ in range(self.TURN_REPETITIONS):
            self._move(command)

    def _retry_observation(self, error):
        self._check()
        with self.engine.cv:
            self.engine.assist_observation = None
            if error.code == "waiting_camera":
                self.visual_floor = max(self.visual_floor, self.engine.frame_id)
        with self.lock:
            self.job["retry_count"] += 1
        self._begin_wait(error.code, str(error))

    def _observe(self, text, reference):
        while True:
            self._wait_ready(visual=True)
            self._check()
            try:
                result = self.engine.assist_observe(text, reference, signal_visible=self.job["strategy"] != "earbud_demo")
                self._check()
                if self.controller.snapshot().get("motion_epoch") != self.expected_motion_epoch:
                    raise TeachConflict("识别期间运动代次变化，已丢弃方向结果")
                break
            except ObservationRetry as exc:
                self._retry_observation(exc)
        center = result.get("center")
        zone = None
        if result.get("status") == "visible" and isinstance(center, list) and len(center) == 2:
            zone = "left" if center[0] < .4 else "right" if center[0] > .6 else "center"
        with self.lock:
            self.job["last_observation"] = {key: result.get(key) for key in
                                           ("status", "center", "bbox", "centered", "reason", "confidence", "frame_id")}
            self.job["last_observation"]["zone"] = zone
        self.manager._log(command="auto_observe", table_id=self.job["table_id"],
                          job_id=self.job["id"], observation=self.job["last_observation"])
        return result

    def _range(self):
        self._check()
        state = self.controller.snapshot()
        distance, age = state.get("distance_mm"), state.get("sample_age_ms")
        if (state.get("ultrasonic_state") != "OK" or type(distance) is not int
                or type(age) is not int or not 0 <= age <= 350):
            raise TeachConflict("前向超声波无有效新测距，自动寻物已停止")
        return distance

    def _cruise(self, observation_id):
        """Start once; only K renews that execution. No image reads in this leg."""
        manager = self.manager
        self._wait_ready()
        if not manager._motion_lock.acquire(blocking=False):
            raise TeachConflict("其他运动请求正在处理")
        try:
            with manager._lock:
                self._check()
                state = manager._safety("f")
                with self.engine.cv:
                    authorization = deepcopy(self.engine.assist_observation)
                    decision = self.engine.assist_cruise_valid(observation_id)
                if not decision.get("ok"):
                    raise TeachConflict(decision.get("detail", "开始持续接近前需要新的中区识别"))
                cruise_id = (state["cruise_id"] + 1) & 0xFFFFFFFF
                authorization_deadline = min(authorization["expires"], authorization["captured_mono"]
                                             + self.engine.s.get("observation_max_age", 20))
            self._end_wait()
            self.cruising = True
            self.images_paused = True
            self.engine.pause_images()
            self._check()
            started = time.monotonic()
            self._phase("cruising", "一次持续前进中，已暂停图像接收；仅依靠超声波在 15 cm 停车",
                        cruise={"id": cruise_id, "state": "STARTING", "elapsed_s": 0,
                                "images_paused": True, "stop_distance_mm": FORWARD_MIN_MM,
                                "max_s": self.MAX_CRUISE_S})
            event, job_id = self.cancel_event, self.job["id"]
            denied = {"expired": False}
            def start_guard():
                if self.cancel_event is not event or self.job["id"] != job_id or not self._write_guard():
                    return False
                if time.monotonic() >= authorization_deadline:
                    denied["expired"] = True
                    return False
                return True
            result = self.controller.command("G", guard=start_guard)
            self._check()
            manager._log(command="G", table_id=self.job["table_id"], job_id=self.job["id"],
                         outcome="started" if result.get("ok") else "failed",
                         ack=result.get("ack", ""), detail=result.get("detail", ""), cruise_id=cruise_id)
            if not result.get("ok"):
                if result.get("code") == "cancelled" and denied["expired"]:
                    self.engine.resume_images()
                    self.images_paused = self.cruising = False
                    raise ObservationRetry("waiting_camera", "尚未启动前进，方向授权已过期，取新图后重新确认")
                if "TOO_CLOSE" in result.get("detail", "") and self._range() <= FORWARD_MIN_MM:
                    raise ApproachStopped("前方已在 15 cm 停车范围，没有启动持续前进")
                raise TeachConflict(result.get("detail", "持续前进未确认，禁止重发启动指令"))
            self.expected_motion_epoch = (self.expected_motion_epoch + 1) & 0xFFFFFFFF
            with self.lock:
                self.job["forward_steps"] += 1
                self.job["cruise"]["state"] = "RUNNING"
            next_renew = time.monotonic()
            inactive_deadline = None
            while True:
                self._check()
                now = time.monotonic()
                state = self.controller.snapshot()
                event = state.get("cruise_event") or {}
                same = state.get("cruise_id") == cruise_id
                terminal = (event.get("state") if event.get("id") == cruise_id
                            and event.get("received_mono", -1) >= started else
                            state.get("cruise_state") if same and state.get("moving") is False else None)
                with self.lock:
                    self.job["cruise"].update(elapsed_s=round(now - started, 2),
                                              distance_cm=state.get("distance_cm"),
                                              state=terminal or (state.get("cruise_state") if same else "RUNNING"))
                if terminal in CRUISE_TERMINAL:
                    manager._log(command="cruise_end", table_id=self.job["table_id"], job_id=self.job["id"],
                                 cruise_id=cruise_id, outcome=terminal)
                    if terminal == "NEAR":
                        return "目标方向已确认，持续接近已由固件在前方 15 cm 范围停车；测距不证明物体身份"
                    reasons = {"NO_RANGE": "超声波无有效新测距", "LEASE_EXPIRED": "蓝牙续租超时",
                               "TIME_LIMIT": "达到 20 秒持续前进上限", "STOPPED": "持续前进被停止"}
                    raise TeachConflict(reasons.get(terminal, terminal))
                if now - started > self.MAX_CRUISE_S + 3.0:
                    raise TeachConflict("持续前进未收到匹配终止反馈，已请求停车")
                if inactive_deadline is not None:
                    if now >= inactive_deadline:
                        raise TeachConflict("固件已结束持续前进，但没有收到匹配终止原因；已请求停车")
                elif now >= next_renew:
                    renewal = self.controller.command("K", guard=self._write_guard)
                    if not renewal.get("ok"):
                        if "CRUISE_INACTIVE" in renewal.get("detail", ""):
                            inactive_deadline = time.monotonic() + 2.5
                        else:
                            raise TeachConflict(renewal.get("detail", "持续前进续租失败，已请求停车"))
                    next_renew = time.monotonic() + self.RENEW_INTERVAL_S
                self.cancel_event.wait(.04)
        finally:
            manager._motion_lock.release()

    def _run(self, text, reference):
        terminal, detail, error = "failed", "自动寻物未完成", ""
        try:
            if self.job["strategy"] == "earbud_demo":
                detail = earbud_demo.run(self, text, reference)
                terminal = "completed"
                return
            count = self.job["scan_steps"]
            initial = True
            # Read the untouched current heading first. Later estimated rounds
            # repeat until a reliable hit or existing run/control guards stop us.
            while True:
                if initial:
                    self._phase("observing", "先读取当前朝向的新图，找到后直接确认", scan_index=0)
                    initial = False
                else:
                    total = self.job["total_scan_groups"] + 1
                    index = (total - 1) % count + 1
                    scan_round = (total - 1) // count + 1
                    self._phase("scanning", f"第 {scan_round} 轮转向查找 {index}/{count} 组，每组转动两段后识别",
                                scan_index=index, scan_round=scan_round, total_scan_groups=total)
                    self._turn("l")
                observed = self._observe(text, reference)
                view = {"scan_index": self.job["scan_index"], "scan_round": self.job["scan_round"],
                        "scan_sequence": self.job["total_scan_groups"],
                        "turn_step_index": self.job["turn_steps"],
                        "motion_epoch": self.expected_motion_epoch,
                        **{key: observed.get(key) for key in
                           ("status", "center", "bbox", "centered", "reason", "confidence", "frame_id", "captured_at")}}
                with self.lock:
                    self.job["scan_views"].append(view)
                    self.job["scan_views"] = self.job["scan_views"][-120:]
                self.manager._log(command="auto_scan_view", table_id=self.job["table_id"],
                                  job_id=self.job["id"], view=view)
                if observed["status"] != "visible":
                    continue
                self._phase("confirming", "已找到目标，保持当前朝向，用新图确认后接近",
                            chosen_view=deepcopy(view))
                aligned_turns = 0
                while True:
                    observed = self._observe(text, reference)
                    if observed["status"] != "visible":
                        self._phase("scanning", "确认时目标丢失或识别不确定，继续转向查找", chosen_view=None)
                        break
                    if observed.get("centered"):
                        distance = self._range()
                        if distance <= FORWARD_MIN_MM:
                            terminal, detail = "completed", "目标已识别，前方近物达到 15 cm 停车范围；距离不能证明测到的就是目标"
                            return
                        try:
                            detail = self._cruise(observed["observation_id"])
                            terminal = "completed"
                            return
                        except ObservationRetry as exc:
                            self._retry_observation(exc)
                    else:
                        center = observed.get("center")
                        if not center or .4 <= center[0] <= .6:
                            raise TeachConflict("目标不在可前进的中区，垂直位置无法通过左右转向修正")
                        if aligned_turns >= self.MAX_ALIGN_STEPS:
                            raise TeachConflict("达到 16 次方向微调上限，已停车")
                        self._phase("orienting", "目标在左侧，连续左转两段后重新识别" if center[0] < .4 else "目标在右侧，连续右转两段后重新识别")
                        self._turn("l" if center[0] < .4 else "r")
                        aligned_turns += 1
        except ApproachStopped as exc:
            terminal, detail = "completed", str(exc)
        except SearchCancelled as exc:
            terminal, detail = "cancelled", str(exc)
        except Exception as exc:
            if self.cancel_event.is_set():
                terminal, detail = "cancelled", self.cancel_reason or str(exc)
            else:
                terminal, detail, error = "failed", str(exc), str(exc)
        finally:
            self._phase("stopping", "正在确认停车")
            self.cancel_event.set()
            try:
                stopped = self.controller.command("0")
                self.manager._log(command="0", job_id=self.job["id"], table_id=self.job["table_id"],
                                  outcome="completed" if stopped.get("ok") else "failed",
                                  ack=stopped.get("ack", ""), detail=stopped.get("detail", ""))
                if not stopped.get("ok"):
                    terminal, error = "failed", stopped.get("detail", "停车回执缺失")
                    detail = f"{detail}；停车回执未确认：{error}"
            except Exception as exc:
                terminal, error, detail = "failed", str(exc), f"停车未确认：{exc}"
            if terminal == "completed" and not error:
                with self.engine.cv:
                    self.engine.found_until = time.monotonic() + 4
                try:
                    self.controller.command("F")
                except Exception:
                    pass
            with self.engine.cv:
                self.engine.autonomous_active = False
                self.engine.invalidate_motion()
                self.engine.cv.notify_all()
            self.cruising = False
            if self.images_paused:
                try:
                    self.engine.resume_images()
                except Exception as exc:
                    terminal, error, detail = "failed", str(exc), f"车辆已请求停止，图像恢复失败：{exc}"
                finally:
                    self.images_paused = False
            with self.lock:
                if self.wait_started is not None:
                    self.paused_s += max(0.0, time.monotonic() - self.wait_started)
                    self.wait_started = None
            self._phase(terminal, detail, error=error, active=False,
                        finished_at=datetime.now(timezone.utc).isoformat())


def add_routes(app, manager):
    service = AutoSearch(manager)
    app.state.auto_search = service
    router = APIRouter()

    @router.get("/api/auto-search/status")
    def status(request: Request, session: str = ""):
        _authorized(request)
        return _call(service.status, session)

    @router.post("/api/earbud-demo/start")
    def start_demo(request: Request, table_id: str | None = Form(None, min_length=1, max_length=64),
                   operator_confirmed: bool = Form(False)):
        _authorized(request)
        reference = _reference_image(earbud_demo.REFERENCE.read_bytes())
        return _call(lambda: service.start(table_id, earbud_demo.TARGET, reference,
                                            operator_confirmed=operator_confirmed, demo=True))

    @router.get("/api/earbud-demo/status")
    def demo_status(request: Request, session: str = ""):
        _authorized(request)
        with manager._lock, service.lock:
            job = service.job
            demo = job if job and job["strategy"] == "earbud_demo" else None
            if demo and demo["active"] and session == demo["id"]:
                service.last_heartbeat = time.monotonic()
            turns = getattr(manager, "_turn_service", None)
            occupied = bool((job and job["active"]) or (manager._surface and manager._surface.active)
                            or (manager._calibration_job and manager._calibration_job.active)
                            or (turns and turns.has_active_session()))
            return {"table_id": manager._map["active_table_id"], "job": deepcopy(demo),
                    "occupied": occupied, "owner": manager._owner}

    @router.post("/api/auto-search/stop")
    def stop(request: Request):
        _authorized(request)
        return _call(service.stop)

    @router.post("/api/auto-search/start")
    async def start(request: Request, table_id: str | None = Form(None, min_length=1, max_length=64),
                    text: str = Form("", max_length=500), photo: UploadFile | None = File(None),
                    scan_steps: int = Form(6, ge=4, le=36), operator_confirmed: bool = Form(False),
                    supervised_scan: bool = Form(False)):
        _authorized(request)
        reference = None
        if photo is not None:
            try:
                data = await photo.read(MAX_PHOTO + 1)
                if len(data) > MAX_PHOTO:
                    raise HTTPException(413, "参考图片不能超过 8 MiB")
                reference = await run_in_threadpool(_reference_image, data)
            finally:
                await photo.close()
        return await run_in_threadpool(_call, service.start, table_id, text.strip(), reference,
                                       scan_steps, operator_confirmed, supervised_scan=supervised_scan)

    app.include_router(router)
    return service
