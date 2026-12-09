"""Ultrasonic rolling-speed estimates from explicitly authorized short steps.

The target must remain fixed. These estimates measure chassis range change,
not encoder readings, individual wheel speed, position, or edge clearance.
"""
import math
import statistics
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

from .ble_serial import FIRMWARE, validate_step_timing


class CalibrationError(ValueError):
    pass


class CalibrationCancelled(CalibrationError):
    pass


def summarize_window(samples):
    values = [sample["distance_mm"] for sample in samples]
    mean = statistics.mean(values)
    spread = max(values) - min(values)
    threshold = min(15.0, mean * .03)
    if spread > threshold:
        raise CalibrationError(f"超声波读数不稳定：极差 {spread:.1f} mm 超过 {threshold:.1f} mm")
    return {"samples": samples, "samples_mm": values, "mean_mm": mean,
            "median_mm": statistics.median(values), "spread_mm": spread,
            "stdev_mm": statistics.stdev(values) if len(values) > 1 else 0.0}


def build_record(index, before, after, step):
    step = validate_step_timing(step)
    delta = before["mean_mm"] - after["mean_mm"]
    uncertainty = 2 * math.sqrt(before["stdev_mm"] ** 2 / len(before["samples_mm"])
                                + after["stdev_mm"] ** 2 / len(after["samples_mm"]))
    minimum = max(2.0, uncertainty)
    if delta <= minimum:
        raise CalibrationError(f"前进距离 {delta:.2f} mm 未超过噪声阈值 {minimum:.2f} mm，不能计算速度")
    if delta > 150:
        raise CalibrationError(f"单步测得 {delta:.1f} mm，超过 150 mm 上限，请检查固定目标和读数")
    return {"index": index, "before": before, "after": after, "delta_mm": delta,
            "noise_uncertainty_mm": uncertainty, "minimum_delta_mm": minimum, "step": step,
            "effective_speed_mm_s": delta * 1_000_000 / step["total_us"],
            "drive_speed_mm_s": delta * 1_000_000 / step["drive_us"]}


def build_result(table_id, repetitions, samples, records, wheel_diameter_mm=70):
    if len(records) != repetitions or repetitions < 2:
        raise CalibrationError("标定次数未完成，不能保存部分结果")
    distance = sum(record["delta_mm"] for record in records)
    total = sum(record["step"]["total_us"] for record in records)
    drive = sum(record["step"]["drive_us"] for record in records)
    effective_speed = distance * 1_000_000 / total
    drive_speed = distance * 1_000_000 / drive
    mean_step = distance / repetitions
    if (type(wheel_diameter_mm) not in (int, float) or not math.isfinite(wheel_diameter_mm)
            or not 1 <= wheel_diameter_mm <= 1000):
        raise CalibrationError("当前地图轮径无效，不能推算轮子角速度")
    radius = wheel_diameter_mm / 2
    angular = effective_speed / radius
    return {"id": uuid4().hex, "table_id": table_id, "firmware": FIRMWARE, "protocol": 3,
            "source": "ultrasonic_rolling_estimate", "encoder_measured": False,
            "counts": {"repetitions": repetitions, "before_samples": repetitions * samples,
                       "after_samples": repetitions * samples},
            "samples_per_window": samples, "records": records, "mean_step_mm": mean_step,
            "effective_speed_mm_s": effective_speed, "drive_speed_mm_s": drive_speed,
            "wheel_diameter_mm": wheel_diameter_mm, "wheel_angular_speed_rad_s": angular,
            "wheel_rpm": angular * 60 / math.tau,
            "drive_wheel_angular_speed_rad_s": drive_speed / radius,
            "drive_wheel_rpm": drive_speed / radius * 60 / math.tau,
            "wheel_angle_per_step_rad": mean_step / radius,
            "created_at": datetime.now(timezone.utc).isoformat()}


class CalibrationJob:
    """One non-resumable, heartbeat-bound calibration worker.

    The supplied host supplies fresh telemetry, a real completed-step callback,
    a stop callback, and an atomic commit. It must never synthesize timing.
    """
    TERMINAL = frozenset({"completed", "failed", "cancelled"})

    def __init__(self, table_id, repetitions, samples, *, context, execute, stop, commit,
                 heartbeat_timeout=4.0, window_timeout=12.0, settle_s=.35):
        if type(repetitions) is not int or not 2 <= repetitions <= 8:
            raise CalibrationError("重复次数必须为 2–8")
        if type(samples) is not int or not 3 <= samples <= 7:
            raise CalibrationError("每组采样次数必须为 3–7")
        self.id = uuid4().hex
        self.table_id = table_id
        self.repetitions, self.samples = repetitions, samples
        self.context, self.execute, self.stop_callback, self.commit = context, execute, stop, commit
        self.heartbeat_timeout, self.window_timeout, self.settle_s = heartbeat_timeout, window_timeout, settle_s
        self.lock = threading.RLock()
        self.cancel_event = threading.Event()
        self.phase = "starting"
        self.error = ""
        self.records = []
        self.result = None
        self.pending_command = None
        self.last_heartbeat = time.monotonic()
        self.started_mono = self.last_heartbeat
        self._last_sequence = None
        self._step_sequences = set()
        initial = context()
        self.wheel_diameter_mm = initial.get("wheel_diameter_mm", 70)
        if (type(self.wheel_diameter_mm) not in (int, float) or not math.isfinite(self.wheel_diameter_mm)
                or not 1 <= self.wheel_diameter_mm <= 1000):
            raise CalibrationError("当前地图轮径无效")
        self.baseline = {key: initial[key] for key in ("revision", "owner", "generation", "table_id")}
        self._validate_context(initial, initial=True)
        self.worker = None
        self.watchdog = None

    @property
    def active(self):
        with self.lock:
            return self.phase not in self.TERMINAL

    def start(self):
        self.worker = threading.Thread(target=self._run, name="refind-speed-calibration", daemon=True)
        self.watchdog = threading.Thread(target=self._watch, name="refind-calibration-watchdog", daemon=True)
        self.worker.start()
        self.watchdog.start()
        return self

    def heartbeat(self):
        with self.lock:
            self.last_heartbeat = time.monotonic()
        return self.snapshot()

    def snapshot(self):
        with self.lock:
            return {"session_id": self.id, "table_id": self.table_id, "phase": self.phase,
                    "progress": {"completed": len(self.records), "total": self.repetitions},
                    "samples_per_window": self.samples, "records": list(self.records),
                    "result": self.result, "error": self.error,
                    "pending_command": dict(self.pending_command) if self.pending_command else None,
                    "heartbeat_age_s": round(max(0, time.monotonic() - self.last_heartbeat), 3)}

    def set_pending(self, command):
        with self.lock:
            self.pending_command = command

    def cancel(self, reason="操作者取消标定"):
        with self.lock:
            if self.phase in self.TERMINAL:
                return
            self.error = reason
            self.cancel_event.set()

    def check(self):
        if self.cancel_event.is_set():
            raise CalibrationCancelled(self.error or "标定已取消")
        if time.monotonic() - self.last_heartbeat > self.heartbeat_timeout:
            raise CalibrationCancelled("界面超过 4 秒未发送心跳，标定已取消")
        data = self.context()
        self._validate_context(data)
        return data

    def _validate_context(self, data, initial=False):
        if not initial and any(data.get(key) != value for key, value in self.baseline.items()):
            raise CalibrationCancelled("地图版本、当前桌子或蓝牙持有者/连接已变化，标定取消")
        state = data["state"]
        age, sample_age = state.get("telemetry_age_s"), state.get("sample_age_ms")
        if (not state.get("connected") or not state.get("online") or state.get("firmware") != FIRMWARE
                or state.get("protocol_version") != 3 or state.get("step_timing") is not True
                or state.get("slow_step") is not True or type(age) not in (int, float)
                or not math.isfinite(age) or not 0 <= age <= 3.5):
            raise CalibrationCancelled("V3 蓝牙设备状态不新鲜或连接已断开")
        if (state.get("ultrasonic_state") != "OK" or type(sample_age) is not int
                or not 0 <= sample_age <= 350):
            raise CalibrationCancelled("超声波回波不可用或超过 350 毫秒，已停止标定")
        distance = state.get("distance_mm")
        if type(distance) is not int or distance < (500 if initial else 250):
            raise CalibrationCancelled("标定起始距离至少 50 厘米，运行中至少 25 厘米")

    def _pause(self, duration):
        end = time.monotonic() + duration
        while time.monotonic() < end:
            self.check()
            self.cancel_event.wait(min(.04, max(0, end - time.monotonic())))

    def wait_receipt(self, event, timeout):
        deadline = time.monotonic() + timeout
        while not event.wait(.03):
            self.check()
            if time.monotonic() >= deadline:
                raise CalibrationError("iPad 未在 4 秒许可内返回 ACK、STEP 和 DONE")
        self.check()

    def _window(self, after_mono, minimum_mm=250):
        deadline = time.monotonic() + self.window_timeout
        samples = []
        while len(samples) < self.samples:
            data = self.check()
            state = data["state"]
            source_mono = state.get("telemetry_source_mono")
            sequence = state.get("sonar_sequence")
            if (type(source_mono) in (int, float) and math.isfinite(source_mono) and source_mono > after_mono
                    and type(sequence) is int and 0 <= sequence <= 0xFFFFFFFF
                    and sequence != self._last_sequence):
                if self._last_sequence is not None and not 0 < ((sequence - self._last_sequence) & 0xFFFFFFFF) < 0x80000000:
                    raise CalibrationError("超声波序号倒退，设备可能已重启")
                if state.get("moving"):
                    raise CalibrationError("采样时车轮仍在运动，请先停车")
                if state["distance_mm"] < minimum_mm:
                    raise CalibrationError(f"固定目标距离需要至少 {minimum_mm} mm")
                self._last_sequence = sequence
                samples.append({"distance_mm": state["distance_mm"], "sonar_sequence": sequence,
                                "sample_age_ms": state["sample_age_ms"], "source_mono": source_mono})
            if time.monotonic() >= deadline:
                raise CalibrationError("12 秒内未收到足够的独立新鲜超声波样本")
            self.cancel_event.wait(.025)
        return summarize_window(samples)

    def _phase(self, value):
        with self.lock:
            self.phase = value

    def _run(self):
        try:
            for index in range(1, self.repetitions + 1):
                self._phase("before")
                before = self._window(time.monotonic(), 500 if index == 1 else 250)
                self.check()
                self._phase("moving")
                result = self.execute(self)
                self.set_pending(None)
                self.check()
                if not result.get("ok") or result.get("ack") != "ACK f" or result.get("done") != "DONE f":
                    raise CalibrationError(result.get("detail", "短步未得到完整完成回执"))
                step = validate_step_timing(result.get("step"))
                if step["sequence"] in self._step_sequences:
                    raise CalibrationError("短步 STEP 编号重复，不能计算速度")
                self._step_sequences.add(step["sequence"])
                completed = result.get("completed_mono")
                if type(completed) not in (int, float) or not math.isfinite(completed):
                    raise CalibrationError("缺少实际 DONE 回执的接收时间")
                self._phase("settling")
                self._pause(self.settle_s)
                self._phase("after")
                after = self._window(completed + self.settle_s)
                record = build_record(index, before, after, step)
                record["completed_mono"] = completed
                with self.lock:
                    self.records.append(record)
            self.check()
            result = build_result(self.table_id, self.repetitions, self.samples, self.records, self.wheel_diameter_mm)
            self._phase("committing")
            self.commit(self, result)
            with self.lock:
                self.result = result
            terminal, error = "completed", ""
        except CalibrationCancelled as exc:
            terminal, error = "cancelled", str(exc)
        except Exception as exc:
            terminal, error = "failed", str(exc)[:240]
        self._phase("stopping")
        try:
            stopped = self.stop_callback(self)
            if isinstance(stopped, dict) and stopped.get("ok") is False:
                raise CalibrationError(stopped.get("detail", "设备未确认停车"))
        except Exception as exc:
            error = (error + f"；停车确认失败：{exc}")[:300]
        with self.lock:
            self.phase, self.error = terminal, error

    def _watch(self):
        while not self.cancel_event.wait(.04):
            with self.lock:
                phase = self.phase
            if phase in self.TERMINAL:
                return
            if phase in {"committing", "stopping"}:
                continue
            try:
                self.check()
            except Exception as exc:
                with self.lock:
                    if self.phase in self.TERMINAL or self.phase in {"committing", "stopping"}:
                        return
                self.cancel(str(exc))
                try:
                    self.stop_callback(self)
                except Exception:
                    pass
                return

    def join(self, timeout=2.0):
        for worker in (self.worker, self.watchdog):
            if worker and worker is not threading.current_thread():
                worker.join(timeout=timeout)
