"""Operator-taught rectangular tables and odometry-based coverage on the Windows BLE link."""
from copy import deepcopy
import math
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from .ble_serial import FORWARD_MIN_MM
from .table_geometry import displacement, fit_drive, rectangle, snake_route
from .table_localization import calibrate_floor, locate
from .teach import TeachConflict


# Used only for a route preview/search when this table has no measured camera profile.
DEFAULT_FOOTPRINT = dict(swath=24., near=3., far=35., offset=5., clearance=10.)
MANUAL_STEP_MS = {"forward": 800, "left": 300, "right": 300}


def with_steady_speed(saved):
    fit = saved.get("fit",{})
    if fit.get("samples") and "steady_ms" not in fit:
        try:
            saved=dict(saved,fit=fit_drive(dict(fit,reason="ok")))
        except (KeyError,ValueError,TypeError):
            pass
    if not saved.get("rectangle") and saved.get("fit") and saved.get("corner_trace"):
        return apply_trace(saved)
    return saved


def apply_trace(saved):
    """Compute dimensions from the original board timings, also after a later calibration."""
    trace = saved.get("corner_trace")
    if not trace or not saved.get("fit"):
        return saved
    edges = [dict(edge, cm=sum(displacement(saved["fit"], ms) for ms in edge["steps_ms"]))
             for edge in trace["edges"]]
    try:
        rect = rectangle(edges, trace["turns_ms"], 0, wheel_path=True)
    except ValueError as exc:
        return dict(saved, map_issue=str(exc))
    result=dict(saved, rectangle=dict(rect, turn=trace["turn"], bounds_source="wheel_path"))
    result.pop("map_issue",None)
    return result


class Session:
    def __init__(self, table_id, mode, controller):
        self.id = uuid4().hex
        self.stop = Event()
        self.controller = controller
        self.generation = controller.generation
        self.gate = Lock()
        self.sonar_stop = None
        self.heartbeat = monotonic()
        self.data = dict(id=self.id, table_id=table_id, mode=mode, phase=mode,
                         active=True, detail="", edges=[], turns_ms=[])
        self.table_id = table_id

    def allowed(self):
        return not self.stop.is_set() and self.controller.generation == self.generation

    def forward_recovery(self):
        """Only a newer board sample can clear a sonar stop. Polling never drives."""
        if self.sonar_stop is None:
            return None
        reason, previous = self.sonar_stop
        state = self.controller.snapshot()
        seq = state.get("sonar_sequence")
        age = state.get("sample_age_ms")
        mm = state.get("distance_mm")
        if (not self.allowed() or not state.get("online") or state.get("moving")
                or type(seq) is not int or state.get("ultrasonic_state") != "OK"
                or type(age) is not int or not 0 <= age <= 350 or type(mm) is not int):
            return "range"
        if previous is not None and not 0 < ((seq-previous) & 0xffffffff) < 0x80000000:
            return reason
        return "ready" if mm > FORWARD_MIN_MM else "near"

    def drive(self, kind, ms):
        if not self.allowed():
            raise TeachConflict("任务已结束或蓝牙已重连")
        result = self.controller.timed_drive(kind, ms, self.allowed)
        if not self.allowed():
            raise TeachConflict("指令已中断，需重新确认车位")
        return result


class TableSurvey:
    def __init__(self, manager):
        self.m = manager
        self.engine = manager.engine
        self.lock = manager._lock
        self.job = None
        self.plan_cache = None
        manager._surface = self

    @property
    def active(self):
        return bool(self.job and not self.job.stop.is_set())

    def status(self, session=""):
        with self.lock:
            if self.active and session == self.job.id:
                self.job.heartbeat = monotonic()
            table_id = self.m._map["active_table_id"]
            table = self.m._table(table_id) if table_id else {}
            plan = self.plan_cache
            saved = with_steady_speed(table.get("surface", {}))
            issue = None
            if saved.get("rectangle") and not self.active and (not plan or plan["table_id"]!=table_id
                    or plan["revision"]!=self.m._map["revision"]):
                try:
                    return self.plan(table_id)
                except ValueError as exc:
                    issue = str(exc)
            job_view = None
            if self.job and self.job.table_id == table_id:
                job_view = self.job.data.copy()
                if self.active and self.job.sonar_stop is not None:
                    job_view["forward_recovery"] = self.job.forward_recovery()
            return deepcopy(dict(table_id=table_id, name=table.get("name"), saved=saved, plan_issue=issue,
                                 job=job_view,
                                 plan=plan if plan and plan["table_id"] == table_id and
                                 plan["revision"] == self.m._map["revision"] else None))

    def update(self, job, **values):
        with self.lock:
            if self.job is job and not job.stop.is_set():
                job.data.update(values)

    def finish(self, job, phase, detail, brake=False):
        with self.lock:
            if self.job is not job or job.stop.is_set():
                return False
            job.stop.set()
            job.data.update(active=False, phase=phase, detail=detail)
            if brake:
                try:
                    result = job.controller.command("0")
                    if not result.get("ok"):
                        job.data["stop_error"] = result.get("detail", "未收到停车回执")
                except Exception as exc:
                    job.data["stop_error"] = str(exc)
            if job.data["mode"] == "coverage":
                with self.engine.cv:
                    self.engine.s["capture_interval"] = job.previous_interval
                    self.engine.autonomous_active = False
                    self.engine.cv.notify_all()
            return True

    def cancel(self, reason, dispatch=True):
        with self.lock:
            return self.active and self.finish(self.job, "stopped", reason, dispatch)

    def _watch(self, job):
        while not job.stop.wait(.5):
            if not job.allowed() or monotonic() - job.heartbeat > 10:
                self.finish(job, "stopped", "控制页或蓝牙连接已中断，请重新确认起点", True)
                return

    def _begin(self, table_id, mode):
        self.m._table(table_id, active=True)
        controller = self.engine.actuator
        state = controller.snapshot() if hasattr(controller, "snapshot") else {}
        if self.m._closed or self.m._owner != "server" or not getattr(controller, "timed_drive", None) or not state.get("online") or state.get("timed") != 1:
            raise TeachConflict("需要由 Windows 连接 QT2595，并读取到支持板端计时的固件状态")
        cal, turns = self.m._calibration_job, getattr(self.m, "_turn_service", None)
        if self.active or (self.m._autonomy and self.m._autonomy.active) or (cal and cal.active) or (turns and turns.has_active_session()) or self.m._permits or state.get("moving"):
            raise TeachConflict("请先结束当前动作或任务")
        job = self.job = Session(table_id, mode, controller)
        self.engine.invalidate_motion()
        Thread(target=self._watch, args=(job,), daemon=True).start()
        return job

    def _commit(self, job, saved):
        with self.lock:
            if self.job is not job or not job.allowed():
                raise TeachConflict("桌面任务已改变")
            self._save_surface(job.table_id, saved)

    def _save_surface(self, table_id, saved):
        # Callers hold the manager lock through validation, write and rollback.
        table = self.m._table(table_id, active=True)
        old, rev = table.get("surface"), self.m._map["revision"]
        table["surface"] = dict(saved, table_id=table_id)
        self.m._map["revision"] += 1
        try:
            self.m._save()
        except Exception:
            if old is None:
                table.pop("surface")
            else:
                table["surface"] = old
            self.m._map["revision"] = rev
            raise
        self.plan_cache = None

    def _frame(self):
        with self.engine.cv:
            if self.engine.latest is None or monotonic()-self.engine.last_frame > 3:
                raise ValueError("尚无三秒内的新车载画面")
            return self.engine.latest.copy(), self.engine.last_frame

    def floor_camera(self, table_id, *, calibrate=False):
        with self.lock:
            saved = self.m._table(table_id, active=True).get("surface", {})
            if self.active:
                raise TeachConflict("请在停车并结束任务后检查或标定车位")
            frame, _ = self._frame()
            if calibrate:
                camera = calibrate_floor(frame, self.engine.s)
                self._save_surface(table_id, dict(saved, floor_camera=camera))
                return self.status()
            if not saved.get("rectangle") or not saved.get("floor_camera"):
                raise ValueError("请先完成桌面地图和车载相机定位标定")
            return locate(frame,saved["floor_camera"],saved["rectangle"],self.engine.s)

    def calibrate(self, table_id):
        with self.m._motion_lock, self.lock:
            job = self._begin(table_id, "calibration")
            Thread(target=self._measure, args=(job,), daemon=True).start()
            return self.status()

    def _measure(self, job):
        try:
            report = job.drive("calibrate", 2000)
            self.update(job, measurement=report)
            fit = fit_drive(report)
            with self.lock:
                prior = self.m._table(job.table_id, active=True).get("surface", {})
                saved = {k: v for k, v in prior.items() if k in ("corner_trace", "corner_draft", "footprint", "floor_camera")}
                self._commit(job, apply_trace(dict(saved, fit=fit)))
            self.finish(job, "calibrated", "两秒测速已保存到当前桌面")
        except Exception as exc:
            self.finish(job, "error", str(exc), True)

    def begin_edges(self, table_id, inset=None, turn=None):
        simple = inset is None and turn is None
        if not simple and (inset is None or not math.isfinite(inset) or not 0 < inset <= 100 or turn not in ("left", "right")):
            raise ValueError("旧版示教需要同时提供内缩距离和绕行方向")
        with self.m._motion_lock, self.lock:
            saved = self.m._table(table_id, active=True).get("surface", {})
            if not simple and "fit" not in saved:
                raise ValueError("请先在这张桌面上完成测速")
            job = self._begin(table_id, "boundary")
            job.fit = deepcopy(saved.get("fit"))
            job.edge_steps = []
            job.turn_balance = 0
            job.edge_started = job.started = monotonic()
            job.data.update(phase="edge", inset_cm=inset or 0, turn=turn, edge_ms=0, edge_cm=0., turn_ms=0, corner_taps=simple)
            if simple:
                try:
                    self._commit(job, dict(saved, corner_draft={"edges": [], "turns_ms": [], "turn": None}))
                except Exception:
                    self.finish(job, "error", "起点保存失败")
                    raise
                job.data["detail"] = "已记录起点，沿第一条边前进"
            return self.status()

    def _session(self, session):
        with self.lock:
            if not self.active or self.job.id != session or self.job.data["mode"] != "boundary":
                raise TeachConflict("示教会话已结束，请重新开始")
            return self.job

    def _mark_corner(self, job):
        d = job.data
        if not job.edge_steps or not d["edge_ms"]:
            raise ValueError("请先沿这一边前进，再记录到达的桌角")
        now = monotonic()
        edge = dict(drive_ms=d["edge_ms"], steps_ms=job.edge_steps,
                    wall_s=now-job.edge_started, since_start_s=now-job.started)
        if job.fit:
            edge["cm"] = d["edge_cm"]
        edges = [*d["edges"], edge]
        trace = dict(edges=edges, turns_ms=list(d["turns_ms"]), turn=d["turn"])
        old = self.m._table(job.table_id, active=True).get("surface", {})
        closed = len(edges) == 4
        if closed:
            saved = {k: v for k,v in old.items() if k in ("fit", "footprint", "floor_camera")}
            saved = apply_trace(dict(saved, corner_trace=trace))
        else:
            saved = dict(old, corner_draft=trace)
        self._commit(job, saved)
        d.update(edges=edges, phase="turn", edge_ms=0, edge_cm=0., detail="桌角已记录，转向下一边后继续前进")
        job.edge_steps = []
        job.edge_started = now
        if closed:
            detail = saved.get("map_issue") or ("已返回起点，四边地图已保存" if job.fit else "四边时间已保存，完成测速后会自动计算长宽")
            self.finish(job, "mapped" if "rectangle" in saved else "recorded", detail)
        return self.status()

    def edit_edge(self, session, action, sequence, ms=0, origin=False):
        job = self._session(session)
        if not job.gate.acquire(blocking=False):
            raise TeachConflict("上一动作仍在进行")
        try:
            with self.lock:
                if self._session(session) is not job:
                    raise TeachConflict("示教已切换")
                d = job.data
                if sequence != d.get("sequence", 0):
                    raise TeachConflict("该操作已处理，请刷新示教状态")
                d["sequence"] = sequence + 1
                simple = d["corner_taps"]
                if simple and action == "corner":
                    return self._mark_corner(job)
                if not simple and action == "corner" and d["phase"] == "edge":
                    if d["edge_cm"] < 10:
                        raise ValueError("本边累计位移不足 10 cm")
                    now = monotonic()
                    d["edges"].append(dict(cm=d["edge_cm"], drive_ms=d["edge_ms"],
                                           wall_s=now-job.edge_started, since_start_s=now-job.started))
                    d.update(phase="turn", turn_ms=0, detail="到角已记录，请手动转到下一边的朝向")
                    return self.status()
                if not simple and action == "align" and d["phase"] == "turn":
                    if d["turn_ms"] <= 0:
                        raise ValueError("请先操作转向，目视确认 90°")
                    turns = d["turns_ms"] + [d["turn_ms"]]
                    if len(turns) == 4:
                        if not origin:
                            raise ValueError("请核实车轴回到原点、车头恢复初始朝向")
                        rect = rectangle(d["edges"], turns, d["inset_cm"])
                        old = self.m._table(job.table_id, active=True).get("surface", {})
                        camera = {"floor_camera":old["floor_camera"]} if "floor_camera" in old else {}
                        self._commit(job, dict(camera, fit=job.fit, rectangle=dict(rect, turn=d["turn"])))
                        d["turns_ms"] = turns
                        self.finish(job, "mapped", "已保存四边尺寸和闭合误差")
                    else:
                        d.update(phase="edge", turns_ms=turns, edge_ms=0, edge_cm=0., turn_ms=0)
                        job.edge_started = monotonic()
                    return self.status()
                if simple:
                    if action not in MANUAL_STEP_MS:
                        raise ValueError("请选择前进、左转或右转")
                    kind, ms = action, MANUAL_STEP_MS[action]
                    if kind == "forward" and d["phase"] == "turn":
                        direction = "right" if job.turn_balance > 0 else "left"
                        if not job.turn_balance or (d["turn"] and d["turn"] != direction):
                            raise ValueError("请先用方向键转到下一边，沿同一绕行方向继续")
                else:
                    kind = "forward" if d["phase"] == "edge" else d["turn"]
                    if action != kind or not 50 <= ms <= 2000:
                        raise ValueError("指令与当前示教阶段不符")
                if kind == "forward" and job.forward_recovery() in ("range", "near"):
                    return self.status()
            try:
                report = job.drive(kind, ms)
            except Exception as exc:
                self.finish(job, "error", str(exc), True)
                raise
            with self.lock:
                self._session(session)
                reason = report["reason"]
                if reason not in ("ok", "near") and not (kind == "forward" and reason == "range"):
                    self.finish(job, "error", "板端终止动作：" + report["reason"], True)
                elif kind == "forward":
                    elapsed = report["drive_ms"]
                    if simple and elapsed:
                        if d["phase"] == "turn":
                            d["turn"] = "right" if job.turn_balance > 0 else "left"
                            d["turns_ms"].append(abs(job.turn_balance))
                        job.edge_steps.append(elapsed)
                        d.update(phase="edge", turn_ms=0)
                        job.turn_balance = 0
                    d["edge_ms"] += elapsed
                    if job.fit:
                        d["edge_cm"] += displacement(job.fit, elapsed)
                    if reason in ("range", "near"):
                        # The timed terminal reply follows the board's braking cycles,
                        # or reports zero time if the board rejected the start.
                        job.sonar_stop = (reason, job.controller.snapshot().get("sonar_sequence"))
                        d["detail"] = (f"本次实际前进 {elapsed / 1000:.3f} 秒，已计入当前边"
                                       if elapsed else "本次未起步，已保留当前边和桌角记录")
                    else:
                        job.sonar_stop = None
                        d["detail"] = "已计入本边"
                else:
                    if simple:
                        job.turn_balance += report["drive_ms"] * (1 if kind == "right" else -1)
                        d["turn_ms"] = abs(job.turn_balance)
                    else:
                        d["turn_ms"] += report["drive_ms"]
                return self.status()
        finally:
            job.gate.release()

    def plan(self, table_id, swath=None, near=None, far=None, offset=None, clearance=None):
        with self.lock:
            if self.active:
                raise TeachConflict("请先结束当前桌面任务")
            saved = self.m._table(table_id, active=True).get("surface", {})
            saved=with_steady_speed(saved)
            rect = saved.get("rectangle")
            if not rect:
                raise ValueError(saved.get("map_issue") or "请先记录四个桌角、返回起点并完成测速")
            values = (swath, near, far, offset, clearance)
            automatic = all(v is None for v in values)
            if (automatic and self.plan_cache and self.plan_cache["table_id"]==table_id
                    and self.plan_cache["revision"]==self.m._map["revision"]):
                return self.status()
            source = "measured"
            if automatic:
                profile = saved.get("footprint") or DEFAULT_FOOTPRINT
                swath, near, far, offset, clearance = (profile[k] for k in DEFAULT_FOOTPRINT)
                source = "measured" if saved.get("footprint") else "preset"
            elif any(v is None for v in values):
                raise ValueError("自定义规划设置必须完整")
            if not all(math.isfinite(v) for v in (swath, near, far, offset, clearance)) or not 0 <= offset <= 60 or clearance <= 0 or (
                    not automatic and rect.get("bounds_source") != "wheel_path" and clearance > rect["inset_cm"]):
                raise ValueError("请输入有效视野、探头偏移和机身避障半径；半径不能大于内缩距离")
            if not 0 < swath <= 500 or not 0 <= near < far <= 500:
                raise ValueError("视野宽度、近端或远端无效")
            snake=snake_route(rect,swath,clearance)
            footprint = dict(swath=swath, near=near, far=far, offset=offset, clearance=clearance)
            if not automatic and saved.get("footprint") != footprint:
                self._save_surface(table_id, dict(saved, footprint=footprint))
            self.plan_cache = dict(id=uuid4().hex, table_id=table_id, revision=self.m._map["revision"],
                                   profile_source=source, region=rect.get("bounds_source","table"), swath_cm=swath, near_cm=near, far_cm=far,
                                   offset_cm=offset, clearance_cm=clearance, **snake)
            return self.status()

    def start(self, table_id, plan_id, target, reference, confirmed, use_markers=False):
        from .table_patrol import Patrol
        if not confirmed or (not target.strip() and reference is None):
            raise ValueError("请填写目标或选择参考照片，并确认原点和朝向")
        with self.m._motion_lock, self.lock:
            plan = self.plan_cache
            if not plan_id:
                self.plan(table_id)
                plan = self.plan_cache
                plan_id = plan["id"]
            if not plan or plan["id"] != plan_id or plan["table_id"] != table_id or plan["revision"] != self.m._map["revision"]:
                raise TeachConflict("地图或路线已变化，请重新生成")
            if self.engine.missing_key or self.engine.s["model_mode"] != "api":
                raise TeachConflict("视觉模型尚未连接")
            saved = deepcopy(with_steady_speed(self.m._table(table_id, active=True)["surface"]))
            if not saved.get("fit",{}).get("steady_ms"):
                raise ValueError("本桌旧测速未获得有效匀速段，请重新进行两秒测速")
            if use_markers and not saved.get("floor_camera"):
                raise TeachConflict("已选择标记校正，请先完成本桌的相机标定")
            if not use_markers:
                saved.pop("floor_camera",None)
            job = self._begin(table_id, "coverage")
            job.data["position_source"] = "markers" if use_markers else "timed"
            with self.engine.cv:
                self.engine.autonomous_active = True
                job.previous_interval = self.engine.s["capture_interval"]
                self.engine.s["capture_interval"] = 2.
            patrol = Patrol(self, job, saved, plan, target.strip(), reference)
            Thread(target=patrol.run, daemon=True).start()
            return self.status()
