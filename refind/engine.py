"""One capture producer, one inference worker, and a separately polled actuator."""
import logging
import base64
import re
import secrets
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime, timezone

import cv2

from .actuator import Actuator
from .capture import SceneDetector, make_source, seed_demo
from .config import namespace
from .geometry import validate_calibration
from .qtsteam import QtSteamActuator
from .qtsteam_feedback import QtSteamFeedback
from .ble_serial import BleSerialController
from .storage import Store
from .vision import describe_objects, recognize, find_target


ZONE_NAMES = {"left": "左区", "center": "中区", "right": "右区", "idle": "待机位"}
LOG = logging.getLogger("refind")
MOVE_CONFIRM_S = 12


class ObservationRetry(ValueError):
    """A transient live-image condition; no movement has been authorized."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def compact(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def matches(text, items):
    phrase = compact(text)
    return [item for item in items if any(compact(a) and compact(a) in phrase
            for a in (item["name"], *item["aliases"], item["id"]))]


def summary(item):
    return {"id": item["id"], "name": item["name"]}


class Engine:
    def __init__(self, settings, *, source=None, actuator=None, recognizer=recognize):
        self.s = settings
        self.mode, self.root = namespace(settings)
        self.store = Store(self.root)
        if self.mode == "demo":
            existing = {i["id"] for i in self.store.items()}
            if len(existing) < 5:
                for item in seed_demo(self.root / "demo-input"):
                    if item["id"] not in existing and len(self.store.items()) < 5:
                        self.store.add_item(item)
        self.source = source or make_source(settings)
        if actuator is not None:
            self.actuator = actuator
        elif settings.get("hardware_transport") == "ble":
            self.actuator = BleSerialController(settings)
        elif settings.get("hardware_port"):
            self.actuator = QtSteamFeedback(settings)
        elif settings["actuator"] == "qtsteam":
            self.actuator = QtSteamActuator(settings)
        else:
            self.actuator = Actuator(settings)
        self.recognize = recognizer
        self.cal = self.store.calibration()
        self.catalog = self.store.items()
        self.detector = SceneDetector(settings)
        self.cv = threading.Condition(threading.RLock())
        self.quit = threading.Event()
        self.threads = []
        self.scene = self.frame_id = self.intent = self.dropped = 0
        self.latest = self.current = None
        self.stable = self.busy = False
        self.last_frame = self.next_run = 0.0
        self.capture_times = deque(maxlen=120)
        self.stamp = ""
        self.error_at = 0.0
        self.force_after = 0
        self.pending_move = None
        self.camera = {"online": False, "detail": "等待首帧"}
        self.camera_epoch = 0
        self.model = {"online": False, "configured": bool(settings.get("model_key")),
                      "detail": "等待稳定画面；可点识别当前帧，或先登记目标参考照"}
        self.missing_key = settings["model_mode"] == "api" and not settings["model_key"]
        if self.missing_key:
            self.model["detail"] = "等待配置模型密钥"
        self.device = {"online": False, "detail": "正在连接"}
        self.current_at = 0.0
        self.indicator_mode = "Y"
        self.indicator_until = 0.0
        self.found_until = 0.0
        self.snapshot_frame = None
        self.snapshot_meta = None
        self.snapshot_at = 0.0
        self.assist_observation = None
        self.autonomous_active = False
        self.capture_paused = False

    def start(self):
        if isinstance(self.actuator, BleSerialController):
            self.actuator.start()
        self.store.record_event("started",{
            "run_id":self.store.run_id,"desk_id":self.s["desk_id"],"source":self.s["source"],
            "model":self.s["model_name"] if self.s["model_mode"] == "api" else "synthetic-color-matching",
            "actuator":self.s["actuator"],
        })
        workers = [("capture", self._capture), ("actuator", self._heartbeat)]
        if not self.s.get("mobile_config"):
            workers.append(("recognize", self._infer))
        for name, fn in workers:
            t = threading.Thread(name=f"refind-{name}", target=fn, daemon=True)
            self.threads.append(t)
            t.start()

    def close(self):
        self.quit.set()
        with self.cv:
            self.cv.notify_all()
        self.source.close()
        for t in self.threads:
            t.join(timeout=1.0)
        if close_actuator := getattr(self.actuator, "close", None):
            close_actuator()

    def _invalidate(self):
        self.scene += 1
        self.current = None
        self.pending_move = None
        self.stable = False
        self.assist_observation = None
        self.cv.notify_all()

    def _fresh(self):
        return self.camera["online"] and time.monotonic() - self.last_frame <= self.s["frame_max_age"]

    def _current_valid(self):
        return self.current is not None and time.monotonic() - self.current_at <= self.s.get("observation_max_age", 20)

    def invalidate_motion(self):
        with self.cv:
            self._invalidate()
            self.detector.reset()

    def pause_images(self):
        with self.cv:
            self.capture_paused = True
            self.camera = {"online": False, "paused": True, "detail": "持续接近期间暂停图像接收"}
            self._invalidate()
            self.cv.notify_all()
        pause = getattr(self.source, "pause", None)
        if callable(pause):
            pause()

    def resume_images(self):
        resume = getattr(self.source, "resume", None)
        if callable(resume):
            resume()
        with self.cv:
            self.capture_paused = False
            self.camera = {"online": False, "detail": "恢复图像接收，等待新帧"}
            self.cv.notify_all()

    def _capture(self):
        while not self.quit.is_set():
            started = time.monotonic()
            with self.cv:
                if self.capture_paused:
                    self.cv.wait(.1)
                    continue
                start_scene = self.scene
            try:
                image = self.source.read()
                stamp = utc_now()
                with self.cv:
                    # An operator may have changed the source scene/calibration during read().
                    if self.capture_paused or self.scene != start_scene:
                        continue
                    if self.camera["online"] and not self._fresh():
                        # A stalled driver may return identical pixels after a long gap.
                        self.detector.reset()
                        self.capture_times.clear()
                    changed, stable = self.detector.update(image, self.cal)
                    if changed:
                        self._invalidate()
                    self.frame_id += 1
                    self.latest, self.stamp, self.last_frame = image, stamp, time.monotonic()
                    self.snapshot_frame = image
                    self.snapshot_at = self.last_frame
                    self.snapshot_meta = {"frame_id": self.frame_id, "captured_at": stamp}
                    self.capture_times.append(self.last_frame)
                    self.stable = stable
                    self.camera = {"online": True, "detail": f"{image.shape[1]} × {image.shape[0]}"}
                    if self.s.get("camera_mirror"):
                        self.camera["mirrored"] = True
                    self.cv.notify_all()
            except Exception as exc:
                with self.cv:
                    if self.capture_paused:
                        continue
                    if self.camera["online"]:
                        self.camera_epoch += 1
                        self.detector.reset()
                        self._invalidate()
                    self.latest = None
                    self.capture_times.clear()
                    self.camera = {"online": False, "detail": str(exc)[:180]}
                    self.cv.notify_all()
            self.quit.wait(max(0.01, self.s["capture_interval"] - (time.monotonic() - started)))

    def _heartbeat(self):
        while not self.quit.is_set():
            try:
                state = self.actuator.poll()
                if isinstance(self.actuator, BleSerialController) and state.get("peripherals_ready"):
                    with self.cv:
                        now = time.monotonic()
                        mode = self.indicator_mode if now < self.indicator_until else "W" if self.busy or state.get("moving") else "F" if now < self.found_until else "Y"
                    if state.get("feedback_state") != {"Y": "STANDBY", "W": "WORKING", "F": "FOUND"}[mode]:
                        self.actuator.command(mode)
            except Exception as exc:
                state = {"online": False, "detail": str(exc)[:180]}
            with self.cv:
                self.device = state
                self.cv.notify_all()
            self.quit.wait(1.0)

    def _needs_inference(self):
        outdated = self.current is None or self.current["frame_id"] < self.force_after
        return (not self.autonomous_active and not self.busy and self._fresh() and self.stable and self.catalog and not self.missing_key
                and outdated and self.frame_id >= self.force_after and time.monotonic() >= self.next_run)

    def _infer(self):
        while not self.quit.is_set():
            with self.cv:
                if not self._needs_inference():
                    self.cv.wait(.15)
                    continue
                frame = self.latest
                captured_mono = self.last_frame
                cal, items = self.cal, self.catalog
                meta = dict(frame_id=self.frame_id, scene_version=self.scene,
                            calibration_version=cal["version"], captured_at=self.stamp, source=self.s["source"])
                self.busy = True
                self.cv.notify_all()
            started = time.monotonic()
            try:
                rows = self.recognize(frame, items, cal, self.s)
                latency = (time.monotonic() - started) * 1000
                with self.cv:
                    after = self.frame_id
                    # Require a newly acquired frame *after* inference, even for a fast model.
                    self.cv.wait_for(lambda: self.quit.is_set() or self.frame_id > after or
                                     self.scene != meta["scene_version"] or not self.camera["online"],
                                     timeout=self.s["frame_max_age"])
                    if self.quit.is_set():
                        return
                    if (self.frame_id <= after or self.scene != meta["scene_version"] or
                            not self.stable or not self._fresh()):
                        self.dropped += 1
                        self.store.record_event("discarded", {"frame_id":meta["frame_id"],
                                                "scene_version":meta["scene_version"], "new_scene":self.scene})
                    else:
                        self.current = self.store.commit(frame, meta, rows, latency)
                        self.current_at = captured_mono
                    self.model = {"online":True, "detail": "合成图像特征匹配" if self.s["model_mode"] == "demo"
                                  else self.s["model_name"], "latency_ms":round(latency,1),"checked_at":utc_now()}
                    self.next_run = started + self.s["model_min_interval"]
            except Exception as exc:
                with self.cv:
                    self.error_at = time.monotonic()
                    self.current = None
                    self.model = {"online":False, "detail":str(exc)[:220],"checked_at":utc_now()}
                    self.next_run = self.error_at + self.s["retry_s"]
                    self.store.record_event("inference_failed", {"detail":self.model["detail"]})
            finally:
                with self.cv:
                    self.busy = False
                    self.cv.notify_all()

    def public_items(self):
        return [{**i,"photos":[self.store.photo_url(p) for p in i["photos"]]} for i in self.store.items()]

    def add_item(self, name, aliases, description, photos):
        with self.cv:
            item = self.store.save_item(name,aliases,description,photos)
            self.catalog = self.store.items()
            self._invalidate()
            return summary(item)

    def set_scene(self, positions):
        if self.mode != "demo":
            raise ValueError("此操作仅适用于合成演练")
        with self.cv:
            self.source.set_scene(positions)
            self._invalidate()
            self.detector.reset()
            return {"message":"演练桌面已更新", "scene_version":self.scene}

    def calibrate(self, values):
        with self.cv:
            self.cal = self.store.set_calibration(validate_calibration(values))
            self._invalidate()
            self.detector.reset()
            self.intent += 1
            return self.cal

    def status(self):
        with self.cv:
            camera = dict(self.camera)
            if camera["online"] and not self._fresh():
                camera.update(online=False, detail="最近一帧已超时")
            window = max(3.0, self.s["capture_interval"] * 2)
            times = [stamp for stamp in self.capture_times if stamp >= self.last_frame - window]
            camera["fps"] = (round((len(times) - 1) / (times[-1] - times[0]), 1)
                             if camera["online"] and len(times) > 1 and times[-1] > times[0] else None)
            return dict(source=self.s["source"],run_mode=self.mode,model_mode=self.s["model_mode"],
                        model_configured=self.s["model_mode"] == "api" and not self.missing_key,
                        actuator_mode=self.s["actuator"],camera=camera,model=self.model,actuator=self.device,
                        scene_version=self.scene,frame_id=self.frame_id,stable=self.stable and self._fresh(),
                        busy=self.busy,calibration=self.cal,discarded=self.dropped,captured_at=self.stamp,
                        snapshot={"available": self.snapshot_frame is not None and time.monotonic() - self.snapshot_at <= 60,
                                  "age_s": round(time.monotonic() - self.snapshot_at, 1) if self.snapshot_frame is not None else None,
                                  **(self.snapshot_meta or {})},
                        vision_strategy={"sampling_s": self.s["capture_interval"], "mirrored": bool(self.s.get("camera_mirror")),
                                         "rotation_degrees": self.s.get("camera_rotation", 0),
                                         "ignore_scene_changes": bool(self.s.get("ignore_scene_changes", False)),
                                         "frame_max_age_s": self.s["frame_max_age"],
                                         "minimum_interval_s": self.s["model_min_interval"],
                                         "observation_max_age_s": self.s.get("observation_max_age", 20),
                                         "current_valid": self._current_valid() and self._fresh() and self.stable})

    def jpeg(self):
        with self.cv:
            frame = self.latest if self._fresh() else None
        if frame is None:
            return None
        ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 84])
        return data.tobytes() if ok else None

    def probe_objects(self):
        with self.cv:
            if self.s["model_mode"] != "api" or self.missing_key:
                raise ValueError("请配置视觉模型密钥并启动实景模式")
            if not self._fresh() or self.latest is None:
                raise ValueError("还没有可用的摄像头画面")
            if not self.stable:
                raise ValueError("请停止移动并等待画面稳定后识别")
            if self.busy:
                raise ValueError("已有视觉请求正在处理，请稍后再试")
            if time.monotonic() < self.next_run:
                raise ValueError("视觉请求间隔至少八秒，请稍后再试")
            self.busy = True
            frame, frame_id, captured_at, scene = self.latest, self.frame_id, self.stamp, self.scene
            captured_mono = self.last_frame
        start = time.monotonic()
        try:
            result = describe_objects(frame, self.s)
            with self.cv:
                after = self.frame_id
                self.cv.wait_for(lambda: self.quit.is_set() or self.frame_id > after or self.scene != scene
                                 or not self.camera["online"], timeout=self.s["frame_max_age"])
                latency = round((time.monotonic() - start) * 1000)
                self.model = {"online": True, "detail": self.s["model_name"], "latency_ms": latency,
                              "checked_at": utc_now()}
                if (self.quit.is_set() or self.frame_id <= after or self.scene != scene or not self.stable or not self._fresh()
                        or time.monotonic() - captured_mono > self.s.get("observation_max_age", 20)):
                    self.dropped += 1
                    raise ValueError("识别期间画面已变化或过期，结果已丢弃，请重新观察")
                return dict(result, frame_id=frame_id, scene_version=scene, captured_at=captured_at, latency_ms=latency)
        except ValueError:
            raise
        except Exception as exc:
            with self.cv:
                self.model = {"online": False, "detail": str(exc)[:220], "checked_at": utc_now()}
            raise
        finally:
            with self.cv:
                self.busy = False
                self.next_run = time.monotonic() + self.s["model_min_interval"]
                self.cv.notify_all()

    def analyze_snapshot(self):
        """Analyze an explicitly timestamped picture; never commit it as live evidence."""
        with self.cv:
            if self.s["model_mode"] != "api" or self.missing_key:
                raise ValueError("请先配置视觉模型密钥")
            if self.snapshot_frame is None or time.monotonic() - self.snapshot_at > 60:
                raise ValueError("最近 60 秒没有可分析的图片，请等待相机恢复")
            if self.busy:
                raise ValueError("已有视觉请求正在处理，请稍后再试")
            if time.monotonic() < self.next_run:
                raise ValueError("请等待当前视觉请求间隔结束")
            frame, meta = self.snapshot_frame.copy(), dict(self.snapshot_meta)
            self.busy = True
        start = time.monotonic()
        try:
            result = describe_objects(frame, self.s)
            latency = round((time.monotonic() - start) * 1000)
            ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 84])
            if not ok:
                raise ValueError("冻结图片编码失败")
            with self.cv:
                self.model = {"online": True, "detail": self.s["model_name"] + " · 单张图片已验证",
                              "latency_ms": latency, "checked_at": utc_now()}
            return dict(result, **meta, kind="snapshot", latency_ms=latency,
                        image_url="data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii"))
        except Exception as exc:
            with self.cv:
                self.model = {"online": False, "detail": str(exc)[:220], "checked_at": utc_now()}
            raise
        finally:
            with self.cv:
                self.busy = False
                self.next_run = time.monotonic() + self.s["model_min_interval"]
                self.cv.notify_all()

    def assist_observe(self, text, reference_image=None, *, signal_visible=True):
        """Observe a text/photo target for a single, operator-confirmed forward step."""
        if not isinstance(text, str) or len(text) > 500 or (not text.strip() and reference_image is None):
            raise ValueError("请描述一个目标、上传参考图，或同时提供两者")
        with self.cv:
            self.assist_observation = None
            self.intent += 1
            intent = self.intent
            if self.s["model_mode"] != "api" or self.missing_key:
                raise ValueError("请配置视觉模型密钥")
            if not self._fresh() or not self.stable or self.latest is None:
                raise ObservationRetry("waiting_camera", "等待摄像头新图像，收到后可继续识别")
            if self.busy:
                raise ObservationRetry("waiting_model", "已有视觉请求正在处理")
            if time.monotonic() < self.next_run:
                raise ObservationRetry("waiting_interval", "请等待视觉请求间隔结束")
            self.busy = True
            frame, captured_mono, scene = self.latest.copy(), self.last_frame, self.scene
            meta = {"frame_id": self.frame_id, "captured_at": self.stamp, "scene_version": scene}
            generation = self.actuator.generation
            camera_epoch = self.camera_epoch
        start = time.monotonic()
        try:
            result = find_target(frame, text, reference_image, self.s)
            with self.cv:
                after = self.frame_id
                self.cv.wait_for(lambda: self.quit.is_set() or self.frame_id > after or self.scene != scene
                                 or not self.camera["online"], timeout=self.s["frame_max_age"])
                latency = round((time.monotonic() - start) * 1000)
                self.model = {"online": True, "detail": self.s["model_name"], "latency_ms": latency, "checked_at": utc_now()}
                if (self.quit.is_set() or generation != self.actuator.generation or intent != self.intent
                        or (self.scene != scene and self.camera_epoch == camera_epoch)):
                    self.dropped += 1
                    raise ValueError("识别期间画面或控制连接变化，结果已作废，请停止后重新观察")
                if (self.camera_epoch != camera_epoch or self.frame_id <= after or not self._fresh() or not self.stable
                        or time.monotonic() - captured_mono > self.s.get("observation_max_age", 20)):
                    self.dropped += 1
                    raise ObservationRetry("waiting_camera", "本次图像已超时，继续等待新图后重新识别")
                observation_id = secrets.token_urlsafe(18)
                self.assist_observation = {"id": observation_id, "scene": scene, "generation": generation,
                                           "expires": time.monotonic() + 12, "centered": bool(result.get("centered")),
                                           "status": result["status"], "captured_mono": captured_mono, "intent": intent}
                if signal_visible and result["status"] == "visible":
                    self.found_until = time.monotonic() + 4
                return dict(result, **meta, observation_id=observation_id, expires_in_s=12,
                            latency_ms=latency, boundary_enforced=False,
                            detail="仅提供图像位置；中区确认后可由用户确认一次短步前进")
        except ValueError:
            raise
        except Exception as exc:
            with self.cv:
                self.model = {"online": False, "detail": str(exc)[:220], "checked_at": utc_now()}
            raise
        finally:
            with self.cv:
                self.busy = False
                self.next_run = time.monotonic() + self.s["model_min_interval"]
                self.cv.notify_all()

    def assist_step_valid(self, observation_id):
        return self._assist_motion_valid(observation_id, "f")

    def assist_cruise_valid(self, observation_id):
        return self._assist_motion_valid(observation_id, "G")

    def _assist_motion_valid(self, observation_id, command):
        with self.cv:
            observed = self.assist_observation
            self.assist_observation = None
            if (not observed or observed["id"] != observation_id or observed["status"] != "visible"
                    or not observed["centered"] or time.monotonic() >= observed["expires"]
                    or self.busy or not self._fresh() or not self.stable or self.scene != observed["scene"]
                    or self.actuator.generation != observed["generation"] or self.intent != observed["intent"]
                    or time.monotonic() - observed["captured_mono"] > self.s.get("observation_max_age", 20)):
                return {"ok": False, "detail": "中区观察已失效，请停车后重新识别"}
            self._invalidate()
            self.detector.reset()
            return {"ok": True, "command": command, "detail": "当前中区观察有效，仅授权当前请求的一次运动"}

    def _point(self, zone, generation, detail):
        if self.s["actuator"] == "qtsteam":
            return {"ok": False, "detail": "QTSTEAM 通过当前识别结果确认前进"}
        if generation != self.actuator.generation or not self.device["online"]:
            return {"ok":False,"detail":"控制连接已变化，请重新发起操作"}
        if self.s["actuator"] == "http" and self.cal["version"] <= 1 and detail != "calibration":
            return {"ok":False,"detail":"请先保存实测扇区和舵机角度"}
        scene, intent, angle = self.scene, self.intent, self.cal["angles"][zone]

        def valid():
            with self.cv:
                return self.intent == intent and (detail in ("calibration","found") or
                      (self.scene == scene and self._fresh() and self.stable))

        # Let capture invalidate the snapshot while the actuator performs its LAN handshake.
        self.cv.release()
        try:
            result = self.actuator.point(zone,angle,expected_generation=generation,guard=valid)
        finally:
            self.cv.acquire()
        self.store.record_event("point",{"zone":zone,"context":detail,"result":result,"scene_version":scene})
        return result

    def _plan_move(self, zone, state, generation, asks_for_history):
        if isinstance(self.actuator, BleSerialController) or getattr(self.actuator, "manual_only", False):
            return {"ok": False, "kind": "forward", "detail": "请在蓝牙调试页用 1/2/3/4 手动控制；图像方位不代表行驶距离。"}
        reason = None
        if self.mode != "live" or self.s["model_mode"] != "api" or state != "current" or asks_for_history:
            reason = "仅显示位置。前进需要当前画面确认。"
        elif zone != "center":
            reason = f"目标在{ZONE_NAMES[zone]}。请调整朝向后重新观察。"
        elif self.cal["version"] <= 1:
            reason = "请先按实拍画面保存小车正前方的扇区标定。"
        elif not self.device["online"] or generation != self.actuator.generation:
            reason = "QTSTEAM 尚未就绪，请检查串口再重新观察。"
        if reason:
            return {"ok": False, "kind": "forward", "detail": reason}
        token = secrets.token_urlsafe(18)
        self.pending_move = {
            "token": token, "intent": self.intent, "scene": self.scene,
            "generation": generation, "calibration_version": self.cal["version"],
            "expires": time.monotonic() + MOVE_CONFIRM_S,
        }
        return {"ok": False, "kind": "forward", "requires_confirmation": True,
                "confirmation_id": token, "expires_in_s": MOVE_CONFIRM_S,
                "detail": f"前方确认有目标。请确认路径畅通，在 {MOVE_CONFIRM_S} 秒内确认一次短距离前进。"}

    def confirm_move(self, token):
        invalid = {"ok": False, "kind": "forward", "detail": "前进确认已失效，请重新观察。"}
        with self.cv:
            plan = self.pending_move
            if self.s["actuator"] != "qtsteam" or not plan or plan["token"] != token:
                return invalid
            self.pending_move = None

            def valid():
                with self.cv:
                    return (not self.quit.is_set() and self.intent == plan["intent"]
                            and self.scene == plan["scene"] and self.cal["version"] == plan["calibration_version"]
                            and self.actuator.generation == plan["generation"] and self.device["online"]
                            and self.current is not None and self._fresh() and self.stable
                            and time.monotonic() < plan["expires"])

            if not valid():
                return invalid
        result = self.actuator.forward(expected_generation=plan["generation"], guard=valid)
        with self.cv:
            if result.get("command_id"):
                # A missing ACK could still mean movement. Require a new observation before another action.
                self._invalidate()
                self.detector.reset()
            self.store.record_event("move", {"action": "forward", "scene_version": plan["scene"], "result": result})
        return {"kind": "forward", **result}

    def manual_point(self, zone):
        if zone not in ZONE_NAMES:
            raise ValueError("方向无效")
        with self.cv:
            self.intent += 1
            return self._point(zone,self.actuator.generation,"calibration")

    def found(self):
        with self.cv:
            self.intent += 1
            self.assist_observation = None
            self.pending_move = None
            self.found_until = 0.0
            action = self._point("idle",self.actuator.generation,"found")
            self.cv.notify_all()
            return {"message":"本次查找已结束","action":action}

    def query(self, text, item_id=None, recheck=False):
        with self.cv:
            self.intent += 1
            self.assist_observation = None
            self.pending_move = None
            intent, generation = self.intent, self.actuator.generation
            self.cv.notify_all()
            if not self.catalog:
                return {"state":"none","message":"此桌面还没有登记物品，请先在物品档案添加参考照。"}
            candidates = ([i for i in self.catalog if i["id"] == item_id] if item_id
                          else matches(text, self.catalog))
            if len(candidates) != 1:
                return {"state":"uncertain","message":"请选出想找的物品。","candidates":
                        list(map(summary,candidates or self.catalog))}
            item = candidates[0]
            vehicle = self.s["actuator"] == "qtsteam"
            recheck = recheck or vehicle or not self._current_valid()
            start = time.monotonic()
            floor = self.frame_id + 1
            if recheck:
                self.force_after = floor
                self.cv.notify_all()
            while self._fresh() and not self.missing_key and self.intent == intent:
                valid = (self.stable and self._current_valid() and self.frame_id >= floor and
                         (not recheck or self.current["frame_id"] >= floor))
                if valid:
                    break
                if self.error_at >= start or (not self.model["online"] and self.next_run > time.monotonic() and not self.busy):
                    break
                remaining = start + self.s["query_wait"] - time.monotonic()
                if remaining <= 0:
                    break
                self.cv.wait(min(remaining,.3))
            current = self.current if (self._fresh() and self.stable and self._current_valid() and self.frame_id >= floor and
                          (not recheck or (self.current and self.current["frame_id"] >= floor))) else None
            row = next((r for r in current["observations"] if r["item_id"] == item["id"]),None) if current else None
            base = {"item":summary(item)}
            if self.intent != intent:
                return {**base,"state":"uncertain","message":"本次查找已被更新的操作结束。"}
            if row and row["status"] == "uncertain":
                return {**base,"state":"uncertain","message":row.get("reason") or "当前画面中的身份或方向无法确定。",
                        "evidence":current}
            visible = row and row["status"] == "visible"
            if visible:
                self.found_until = time.monotonic() + 4.0
            evidence = current if visible else self.store.last_seen(item["id"])
            if not evidence:
                return {**base,"state":"none","message":f"尚无{item['name']}的可靠位置记录。"}
            zone = row["zone"] if visible else evidence["zone"]
            state = "current" if visible else "history"
            msg = (f"当前画面确认{item['name']}在{ZONE_NAMES[zone]}。" if visible else
                   f"上次确认{item['name']}在{ZONE_NAMES[zone]}。")
            if not visible and not vehicle:
                msg += "指向仅供查找上次位置。"
            asks_for_history = any(word in text for word in ("什么时候","时间","几点","最后","上次"))
            if asks_for_history:
                seen_at = datetime.fromisoformat(evidence["captured_at"]).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
                msg += f"最近一次确认时间为 {seen_at}。"
            confirmed_scene = self.scene
            if vehicle:
                action = self._plan_move(zone, state, generation, asks_for_history)
            elif current and evidence["calibration_version"] == self.cal["version"]:
                action = self._point(zone,generation,state)
            else:
                action = {"ok":False,"detail":"保留历史证据，等待当前画面复核及有效标定"}
            if self.intent != intent or (visible and (self.scene != confirmed_scene or not self._fresh())):
                if vehicle:
                    self.pending_move = None
                    action = {"ok": False, "kind": "forward", "detail": "画面已变化，请重新观察。"}
                return {**base,"state":"history","zone":zone,"evidence":evidence,"action":action,
                        "message":"画面或查找请求已经更新。这是刚才确认的位置。"}
            return {**base,"state":state,"zone":zone,"evidence":evidence,"message":msg,"action":action}
