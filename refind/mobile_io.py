"""Camera observations and bounded wheel commands for mobile ReFind."""

import math
import threading
import time

from .capture import DemoSource
from .mobile_map import Pose


def _ensure_active(cancel):
    if cancel.is_set():
        raise RuntimeError("任务已停止")


def _angle_delta(target, current):
    return math.remainder(target - current, math.tau)


def _fresh_demo_stamp(cancel, newer_than):
    while True:
        _ensure_active(cancel)
        now = time.monotonic()
        if now >= newer_than:
            return now
        cancel.wait(min(0.08, max(0.001, newer_than - now)))


def _positive(config, name, default, maximum):
    value = float(config.get(name, default))
    if not 0 < value <= maximum:
        raise ValueError(f"{name} 必须大于 0 且不超过 {maximum}")
    return value


class LiveMobileIO:
    mode = "hardware"
    initial_pose = None

    def __init__(self, engine, config):
        from .mobile_controller import QtSteamMobileController
        from .mobile_vision import MarkerLocalizer

        self.engine = engine
        vision = config["vision"]
        self.localizer = MarkerLocalizer(vision)
        self.home_waypoint = config.get("map", {}).get("home", "home")
        self.home_marker_id = config.get("home_marker_id")
        if self.home_marker_id is not None and (
            type(self.home_marker_id) is not int
            or str(self.home_marker_id) not in vision["markers"]
        ):
            raise ValueError("home_marker_id 必须是 vision.markers 中的整数 ID")
        port = config.get("port", "")
        if not isinstance(port, str) or not port.strip():
            raise ValueError("移动版硬件需要 QTSTEAM 串口 port")
        self.timeout = _positive(config, "locate_timeout_s", 1.5, 10)
        self.max_pose_age = _positive(config, "max_pose_age_s", 0.65, 2)
        self.settle = _positive(config, "settle_s", 0.25, 3)
        self.controller = QtSteamMobileController(port.strip())
        self._last_pose = None
        self._last_capture = 0.0
        self._motion_finished = 0.0

    def _plausible(self, pose, captured):
        if self._last_pose is None or captured - self._last_capture > 2:
            return True
        elapsed = max(0, captured - self._last_capture)
        distance = math.hypot(pose.x - self._last_pose.x, pose.y - self._last_pose.y)
        angle = abs(_angle_delta(pose.heading, self._last_pose.heading))
        return distance <= .07 + .8 * elapsed and angle <= .2 + 5 * elapsed

    def _locate(self, cancel, newer_than, *, stable, required_marker=None):
        deadline = time.monotonic() + self.timeout
        examined_id = -1
        with_fresh_frame = False
        while time.monotonic() < deadline:
            _ensure_active(cancel)
            with self.engine.cv:
                captured = self.engine.last_frame
                frame_id = self.engine.frame_id
                ready = (
                    frame_id != examined_id
                    and self.engine.latest is not None
                    and self.engine._fresh()
                    and captured > newer_than
                    and time.monotonic() - captured < self.max_pose_age
                    and (not stable or self.engine.stable)
                )
                if not ready:
                    self.engine.cv.wait(timeout=max(0.0, min(0.08, deadline - time.monotonic())))
                    continue
                frame = self.engine.latest
            with_fresh_frame = True
            examined_id = frame_id
            hint = self._last_pose if captured - self._last_capture <= 2 else None
            result = self.localizer.estimate_image(frame, pose_hint=hint)
            _ensure_active(cancel)
            now = time.monotonic()
            if now >= deadline:
                break
            if result is None or now - captured >= self.max_pose_age:
                continue
            if required_marker is not None and required_marker not in result.marker_ids:
                continue
            pose = Pose(result.x, result.y, result.heading)
            if not self._plausible(pose, captured):
                continue
            self._last_pose, self._last_capture = pose, captured
            return pose, captured, frame
        detail = "画面中没有可靠定位路标" if with_fresh_frame else "未收到新的车载相机画面"
        if required_marker is not None and with_fresh_frame:
            detail = "未能用 Home 路标确认停车位"
        if stable and not with_fresh_frame:
            detail = "未收到停车后的清晰稳定画面"
        raise RuntimeError(detail)

    def locate(self, cancel, *, newer_than=0.0):
        return self._locate(cancel, max(newer_than, self._motion_finished), stable=False)

    def observation(self, waypoint, cancel, newer_than=0.0):
        return self._locate(
            cancel,
            max(newer_than, self._motion_finished + self.settle),
            stable=True,
            required_marker=self.home_marker_id if waypoint == self.home_waypoint else None,
        )

    def drive(self, left, right, duration_ms, cancel):
        _ensure_active(cancel)
        with self.engine.cv:
            if (
                self._last_capture <= self._motion_finished
                or time.monotonic() - self._last_capture >= self.max_pose_age
                or not self.engine._fresh()
            ):
                raise RuntimeError("车载视觉位置已经失效，小车停止前进")
        try:
            self.controller.drive(left, right, duration_ms, cancel=cancel)
        finally:
            self._motion_finished = time.monotonic()
        return self._motion_finished

    def stop(self):
        self.controller.stop()

    def close(self):
        self.controller.close()


class DemoMobileIO:
    """Integrate a differential-drive chassis and render stationary viewpoints."""

    mode = "demo"
    _WHEEL_SPEED_M_S = 0.75
    _TIME_SCALE = 0.16
    _SLOTS = ("center", "left", "right", "center", "left")

    def __init__(self, map, track_width):
        if not math.isfinite(track_width) or track_width <= 0:
            raise ValueError("模拟轮距必须大于 0")
        self._waypoints = map.waypoints
        self.initial_pose = map.waypoints[map.home].pose
        self.track_width = track_width
        self._pose = self.initial_pose
        self._lock = threading.Lock()
        self._stop_drive = threading.Event()
        self._source = DemoSource()
        positions = dict(keys="right", glasses="center", wallet="left", adapter="center")
        available = [point for point in map.waypoints if point != map.home]
        fallbacks = available or ["hidden"]
        self._positions = {}
        for index, (item, point) in enumerate(positions.items()):
            self._positions[item] = point if point in map.waypoints else fallbacks[index % len(fallbacks)]
        self._positions["earbuds"] = "hidden"
        self._frame = self._render(map.home)

    def _render(self, waypoint):
        ids = (item_id for item_id, point in self._positions.items() if point == waypoint)
        view = dict.fromkeys(self._positions, "hidden")
        view.update(zip(ids, self._SLOTS))
        # Each viewpoint is an independent scene; an off-screen object leaves no cover.
        with self._source.lock:
            self._source.scene = view
            self._source.covered.clear()
        return self._source.read()

    def set_scene(self, positions):
        with self._lock:
            if any(
                item not in self._positions or (point != "hidden" and point not in self._waypoints)
                for item, point in positions.items()
            ):
                raise ValueError("模拟物品或观察点不存在")
            self._positions.update(positions)

    def locate(self, cancel, *, newer_than=0.0):
        stamp = _fresh_demo_stamp(cancel, newer_than)
        with self._lock:
            return self._pose, stamp, self._frame

    def observation(self, waypoint, cancel, newer_than=0.0):
        _fresh_demo_stamp(cancel, newer_than)
        with self._lock:
            if waypoint not in self._waypoints:
                raise ValueError("模拟观察点不存在")
            self._frame = self._render(waypoint)
            return self._pose, time.monotonic(), self._frame

    def drive(self, left, right, duration_ms, cancel):
        if not 20 <= duration_ms <= 500 or any(not -1 <= value <= 1 for value in (left, right)):
            raise ValueError("模拟车控需要 20–500 ms 的有界轮速命令")
        with self._lock:
            _ensure_active(cancel)
            self._stop_drive.clear()
        duration = duration_ms / 1000
        wall_duration = max(.02, duration * self._TIME_SCALE)
        started = time.monotonic()
        interrupted = self._stop_drive.wait(wall_duration)
        elapsed = min(1.0, (time.monotonic() - started) / wall_duration) * duration
        with self._lock:
            travel = self._WHEEL_SPEED_M_S * (left + right) * elapsed / 2
            turn = self._WHEEL_SPEED_M_S * (right - left) * elapsed / self.track_width
            half_turn = turn / 2
            chord = travel if abs(half_turn) < 1e-8 else travel * math.sin(half_turn) / half_turn
            direction = self._pose.heading + half_turn
            self._pose = Pose(
                self._pose.x + chord * math.cos(direction),
                self._pose.y + chord * math.sin(direction),
                _angle_delta(self._pose.heading + turn, 0.0),
            )
        if interrupted:
            raise RuntimeError("任务已停止")
        _ensure_active(cancel)
        return time.monotonic()

    def stop(self):
        with self._lock:
            self._stop_drive.set()

    def close(self):
        self.stop()
        self._source.close()
