"""Mobile mission orchestration with visually verified stops and reusable sightings."""

from dataclasses import asdict
import hashlib
import json
import logging
import math
from pathlib import Path
import threading
import time
from uuid import uuid4

import cv2

from .engine import compact, utc_now
from .mobile_io import DemoMobileIO, LiveMobileIO
from .mobile_map import Edge, MobileMap, Pose, RouteError, Waypoint, control_step, demo_map


LOG = logging.getLogger(__name__)


class MissionStopped(RuntimeError):
    pass


def _angle(a, b):
    return abs(math.atan2(math.sin(a - b), math.cos(a - b)))


def _distance(a, b):
    return math.hypot(a.x - b.x, a.y - b.y)


def _segment_distance(pose, start, end):
    dx, dy = end.x - start.x, end.y - start.y
    length_squared = dx * dx + dy * dy
    if not length_squared:
        return _distance(pose, start)
    fraction = ((pose.x - start.x) * dx + (pose.y - start.y) * dy) / length_squared
    fraction = max(0.0, min(1.0, fraction))
    return math.hypot(pose.x - start.x - fraction * dx, pose.y - start.y - fraction * dy)


def _select_items(text, catalog, *, demo=False):
    phrase = compact(text)
    matches = {}
    claimed = set()
    aliases = {}
    for item in catalog:
        names = [item["name"], *item["aliases"], item["id"]]
        if demo and item["id"] == "glasses":
            names.append("眼镜")
        for name in {compact(value) for value in names} - {""}:
            if name in phrase:
                aliases.setdefault(name, []).append(item)
    for name in sorted(aliases, key=lambda value: (-len(value), value)):
        start = phrase.find(name)
        while start >= 0:
            span = set(range(start, start + len(name)))
            if claimed.isdisjoint(span):
                if len(aliases[name]) > 1:
                    raise ValueError(f"「{name}」对应多个物品，请使用登记名称。")
                item = aliases[name][0]
                matches.setdefault(item["id"], (start, item))
                claimed.update(span)
            start = phrase.find(name, start + len(name))
    if not matches:
        raise ValueError("请说出至少一件已登记物品的名称，例如「找钥匙和眼镜」。")
    return [item for _, item in sorted(matches.values(), key=lambda value: value[0])]


def _read_map(config):
    data = config["map"]
    waypoints = [Waypoint(row["id"], Pose(*row["pose"]), row.get("label", row["id"]))
                 for row in data["waypoints"]]
    edges = [Edge(row["start"], row["goal"], tuple(Pose(*p) for p in row.get("points", [])),
                  row.get("cost")) for row in data["edges"]]
    return MobileMap(waypoints, edges, data["home"], tuple(data["survey_order"]))


def create_mobile(engine):
    config_path = engine.s.get("mobile_config", "")
    if config_path:
        if engine.s["source"] not in ("http", "usb") or engine.s["actuator"] != "sim":
            raise ValueError("实车移动模式需要实时相机，桌面执行器必须设为 sim。")
        path = Path(config_path)
        try:
            encoded = path.read_bytes()
            config = json.loads(encoded)
            road_map = _read_map(config)
            return MobileNavigator(engine, road_map, LiveMobileIO(engine, config),
                                   config, hashlib.sha256(encoded).hexdigest()[:12])
        except (KeyError, TypeError, OSError, ValueError) as exc:
            raise ValueError(f"移动地图配置无效（{path.name}）：{exc}") from exc
    if engine.s["source"] == "demo":
        road_map = demo_map()
        config = {"motion": {"differential": True, "track_width": 0.14, "speed": 0.65,
                             "min_speed": 0.12, "pulse_ms": 160, "position_tolerance": 0.055,
                             "heading_tolerance": 0.20}}
        return MobileNavigator(engine, road_map, DemoMobileIO(road_map, 0.14), config, "demo-v1")
    return None


class MobileNavigator:
    def __init__(self, engine, road_map, io, config, map_id):
        self.engine = engine
        self.map = road_map
        self.io = io
        self.root = engine.root / "images" / "mobile" / map_id
        self.memory_file = engine.root / f"mobile-{map_id}.json"
        motion = config.get("motion", {})
        self.differential = motion.get("differential", False)
        if type(self.differential) is not bool:
            raise ValueError("motion.differential 必须为 true 或 false")
        self.track_width = self._setting(motion, "track_width", 0.14, 0.05, 1.0)
        self.turn_radius = self._setting(motion, "min_turn_radius", 0.25, 0.06, 5.0)
        self.speed = self._setting(motion, "speed", 0.28, 0.04, 0.75)
        self.min_speed = self._setting(motion, "min_speed", 0.0, 0.0, self.speed)
        self.pulse_ms = int(self._setting(motion, "pulse_ms", 120, 40, 200))
        self.position_tolerance = self._setting(motion, "position_tolerance", 0.05, 0.02, 0.15)
        self.heading_tolerance = self._setting(motion, "heading_tolerance", 0.20, 0.08, 0.45)
        self.max_step_s = self._setting(motion, "max_step_s", 30.0, 5.0, 120.0)
        self.max_path_deviation = self._setting(motion, "max_path_deviation_m", 0.12,
                                                self.position_tolerance, 0.5)
        self.lock = threading.RLock()
        self.cancel = threading.Event()
        self.worker = None
        self.state = "idle"
        self.message = "从停车位开始巡查，或直接输入要找的物品。"
        self.pose = io.initial_pose
        self.localized = self.pose is not None
        self.current = self.map.home if self.pose is not None else None
        self.current_edge = None
        self.frame = None
        self.route = ()
        self.targets = {}
        self.visited = []
        self.blocked = set()
        self.sightings = {}
        self.coverage = set()
        if self.memory_file.is_file():
            try:
                memory = json.loads(self.memory_file.read_text(encoding="utf-8"))
                self.sightings = {key: row for key, row in memory.get("sightings", {}).items()
                                  if row["waypoint"] in self.map.waypoints}
                self.coverage = set(memory.get("coverage", [])) & self.map.waypoints.keys()
            except (AttributeError, KeyError, OSError, TypeError, ValueError):
                LOG.warning("Ignoring invalid ReFind mobile map memory: %s", self.memory_file.name)

    @staticmethod
    def _setting(settings, key, default, minimum, maximum):
        value = settings.get(key, default)
        if type(value) not in (int, float) or not minimum <= value <= maximum:
            raise ValueError(f"motion.{key} 必须在 {minimum} 到 {maximum} 之间")
        return value

    def status(self):
        with self.lock:
            return {"enabled": True, "mode": self.io.mode, "state": self.state,
                    "message": self.message, "localized": self.localized,
                    "pose": asdict(self.pose) if self.pose is not None else None,
                    "current_waypoint": self.current, "visited": list(self.visited),
                    "coverage": sorted(self.coverage),
                    "route": [asdict(pose) for pose in self.route],
                    "targets": [dict(row) for row in self.targets.values()],
                    "frame_url": "/api/mobile/frame" if self.frame else None,
                    "map": {"home": self.map.home,
                            "waypoints": [{"id": node.id, "label": node.label, **asdict(node.pose)}
                                          for node in self.map.waypoints.values()],
                            "edges": [{"start": e.start, "goal": e.goal,
                                       "blocked": (e.start, e.goal) in self.blocked,
                                       "points": [asdict(p) for p in e.points]} for e in self.map.edges]}}

    def start(self, action, text=""):
        with self.lock:
            if self.worker is not None and self.worker.is_alive():
                raise ValueError("上一项任务仍在进行或正在结束，请稍候。")
            catalog = self.engine.store.items()
            items = (_select_items(text, catalog, demo=self.io.mode == "demo")
                     if action == "searching" else catalog)
            if action == "searching" and self.engine.missing_key:
                raise ValueError("实车寻物需要先配置视觉模型密钥。")
            self.cancel = threading.Event()
            self.state = action
            self.message = "准备视觉定位，定位成功后开始移动。"
            self.visited = []
            self.route = ()
            if action == "searching":
                self.targets = {item["id"]: {"id": item["id"], "label": item["name"],
                                            "status": "pending", "waypoint": None,
                                            "seen_at": None, "image_url": None}
                                for item in items}
            elif action == "surveying":
                self.targets = {}
            self.worker = threading.Thread(target=self._run, args=(action, items),
                                           name="refind-mobile", daemon=True)
            self.worker.start()
            return self.status()

    def stop(self):
        with self.lock:
            self.cancel.set()
            self.route = ()
            self.state = "stopped"
            self.message = "已请求停车。"
        try:
            self.io.stop()
        except Exception:
            LOG.warning("ReFind mobile stop could not be acknowledged", exc_info=True)
            with self.lock:
                self.state = "error"
                self.message = "停车未收到设备回执，请检查小车并切断驱动电源。"
            return {**self.status(), "stop_confirmed": False}
        return {**self.status(), "stop_confirmed": True}

    def close(self):
        self.stop()
        if self.worker is not None:
            self.worker.join(timeout=1)
        self.io.close()

    def block_edge(self, start, goal, blocked):
        with self.lock:
            if not any(e.start == start and e.goal == goal for e in self.map.edges):
                raise ValueError("地图上没有这条有向路段。")
            edge = (start, goal)
            if blocked:
                self.blocked.add(edge)
            else:
                self.blocked.discard(edge)
            self.route = ()
            on_edge = blocked and edge == self.current_edge
            if on_edge:
                self.cancel.set()
        if on_edge and self.stop()["stop_confirmed"]:
            with self.lock:
                self.message = "当前路段被阻断，已请求停车。清除障碍或将车辆移到已知观察点后再启动。"
        return self.status()

    def _check(self):
        if self.cancel.is_set():
            raise MissionStopped()

    def _set(self, **values):
        with self.lock:
            self._check()
            for key, value in values.items():
                setattr(self, key, value)

    def _blocked_edges(self):
        with self.lock:
            return frozenset(self.blocked)

    def _sample(self, *, newer_than=0, waypoint=None):
        self._check()
        try:
            if waypoint is None:
                pose, captured, image = self.io.locate(self.cancel, newer_than=newer_than)
            else:
                pose, captured, image = self.io.observation(waypoint, self.cancel, newer_than=newer_than)
        except RuntimeError:
            self._set(localized=False)
            raise
        self._set(pose=pose, localized=True)
        return pose, captured, image

    def _origin(self):
        pose, _, _ = self._sample()
        closest = min(self.map.waypoints.values(), key=lambda node: _distance(node.pose, pose))
        if (_distance(closest.pose, pose) <= self.position_tolerance * 1.5
                and _angle(closest.pose.heading, pose.heading) <= self.heading_tolerance * 1.5):
            self._set(current=closest.id, current_edge=None)
            return
        if self.current_edge is not None and self.current_edge not in self.blocked:
            start, goal = self.current_edge
            edge = next(e for e in self.map.edges if (e.start, e.goal) == (start, goal))
            points = (*edge.points, self.map.waypoints[goal].pose)
            nearest = min(range(len(points)), key=lambda i: _distance(points[i], pose))
            if (_distance(points[nearest], pose) <= self.position_tolerance * 2
                    and _angle(points[nearest].heading, pose.heading) <= self.heading_tolerance * 2):
                self._follow(points[nearest:], edge=self.current_edge, segment_origin=pose)
                self._set(current=goal, current_edge=None)
                return
        self._set(current=None)
        raise RuntimeError("小车未处在已核验的观察点或车头未对准。请放回 Home 方向标记后重试。")

    def _follow(self, points, *, edge, segment_origin):
        newer = 0.0
        for index, goal in enumerate(points):
            deadline = time.monotonic() + self.max_step_s
            final = index == len(points) - 1
            progress_pose, progress_time = None, time.monotonic()
            while time.monotonic() < deadline:
                pose, _, _ = self._sample(newer_than=newer)
                if _segment_distance(pose, segment_origin, goal) > self.max_path_deviation:
                    raise RuntimeError("已偏离核验路线，停止移动。")
                if (progress_pose is None or _distance(pose, progress_pose) > 0.008
                        or _angle(pose.heading, progress_pose.heading) > 0.04):
                    progress_pose, progress_time = pose, time.monotonic()
                elif time.monotonic() - progress_time > 3:
                    raise RuntimeError("连续下发动作后未观察到有效移动，检查驱动和车轮。")
                command = control_step(pose, goal, speed=self.speed, track_width=self.track_width,
                                       min_speed=self.min_speed,
                                       min_turn_radius=self.turn_radius, differential=self.differential,
                                       position_tolerance=self.position_tolerance,
                                       heading_tolerance=self.heading_tolerance if final else None)
                if command.arrived:
                    break
                if command.requires_approach:
                    raise RuntimeError("车头角度超出到位容差，当前底盘无法原地对正。请核对进站路线。")
                with self.lock:
                    self._check()
                    if edge in self.blocked:
                        raise RouteError("当前路段已被标记为阻断。")
                    self.current = None
                    self.current_edge = edge
                newer = self.io.drive(command.left, command.right, self.pulse_ms, self.cancel)
            else:
                raise RuntimeError("在限定时间内未到达航点，已停止移动。")
            segment_origin = goal

    def _go(self, goal):
        while self.current != goal:
            current = self.current
            planned = self.map.route(current, goal, blocked=self._blocked_edges())
            next_node = planned.nodes[1]
            points = self.map.edge_path(current, next_node)[1:]
            with self.lock:
                self._check()
                if (current, next_node) in self.blocked:
                    continue
                self.message = f"正在前往{self.map.waypoints[goal].label}。"
                if not self.route:
                    self.route = planned.path
            self._follow(points, edge=(current, next_node), segment_origin=self.map.waypoints[current].pose)
            self._set(current=next_node, current_edge=None)

    def _persist(self):
        path = self.memory_file.with_suffix(".tmp")
        path.write_text(json.dumps({"sightings": self.sightings, "coverage": sorted(self.coverage)},
                                   ensure_ascii=False, indent=2), encoding="utf-8")
        path.replace(self.memory_file)

    def _inspect(self, waypoint, items, *, search=False):
        self._set(message=f"正在观察{self.map.waypoints[waypoint].label}。")
        pose, captured, image = self._sample(newer_than=time.monotonic(), waypoint=waypoint)
        stamp = utc_now()
        target_pose = self.map.waypoints[waypoint].pose
        if (_distance(pose, target_pose) > self.position_tolerance * 1.5
                or _angle(pose.heading, target_pose.heading) > self.heading_tolerance * 1.5):
            raise RuntimeError("观察时车体已偏离该观察点，未写入物品位置。")
        ok, jpeg = cv2.imencode(".jpg", image)
        if not ok:
            raise RuntimeError("相机画面无法编码。")
        frame = jpeg.tobytes()
        self._set(frame=frame)
        results = self.engine.recognize(image, items, None, self.engine.s) if items else []
        if self.io.mode == "hardware" and items:
            latest, _, _ = self._sample(newer_than=captured)
            if (_distance(latest, pose) > self.position_tolerance
                    or _angle(latest.heading, pose.heading) > self.heading_tolerance):
                raise RuntimeError("识别过程中车体发生移动，已丢弃该次识别。")
        visible = [row for row in results if row["status"] == "visible"]
        with self.lock:
            self._check()
            if visible:
                self.root.mkdir(parents=True, exist_ok=True)
                path = self.root / f"{uuid4().hex}.jpg"
                path.write_bytes(frame)
                url = self.engine.store.photo_url(path)
                for row in visible:
                    result = {"waypoint": waypoint, "seen_at": stamp, "image_url": url,
                              "reason": row["reason"], "pose": asdict(pose)}
                    self.sightings[row["item_id"]] = result
                    if search:
                        self.targets[row["item_id"]].update(status="found", **result)
            if search:
                for row in results:
                    if row["status"] == "uncertain":
                        self.targets[row["item_id"]].update(status="uncertain", reason=row["reason"])
            self.coverage.add(waypoint)
            if waypoint not in self.visited:
                self.visited.append(waypoint)
            self._persist()

    def _search(self, items):
        inspected = set()
        all_points = tuple(dict.fromkeys((*self.map.survey_order, self.map.home)))
        while pending := [item for item in items if self.targets[item["id"]]["status"] != "found"]:
            self._check()
            blocked = self._blocked_edges()
            # Prefer viable last sightings. Include Home in the cost to avoid a visit that strands the car.
            viable = {}
            for point in all_points:
                if point in inspected:
                    continue
                try:
                    viable[point] = (self.map.route(self.current, point, blocked=blocked).cost
                                     + self.map.route(point, self.map.home, blocked=blocked).cost)
                except RouteError:
                    continue
            if not viable:
                break
            known = {self.sightings[item["id"]]["waypoint"] for item in pending
                     if item["id"] in self.sightings and self.sightings[item["id"]]["waypoint"] in viable}
            if self.current in known:
                target = self.current
                route = self.map.route(self.current, self.map.home, blocked=blocked)
            elif known:
                try:
                    route = self.map.optimize(self.current, sorted(known), blocked=blocked)
                    target = next(point for point in route.stops[1:] if point in known)
                except RouteError:
                    target = min(known, key=viable.__getitem__)
                    route = self.map.optimize(self.current, [target], blocked=blocked)
            else:
                non_home = [point for point in viable if point != self.map.home]
                target = min(non_home or viable, key=lambda p: (viable[p], all_points.index(p)))
                route = self.map.optimize(self.current, [target], blocked=blocked)
            self._set(route=route.path)
            try:
                self._go(target)
            except RouteError:
                if self.current is None:
                    raise
                continue
            self._inspect(target, pending, search=True)
            inspected.add(target)
        with self.lock:
            self._check()
            for item in items:
                item_id = item["id"]
                row = self.targets[item_id]
                if row["status"] == "found":
                    continue
                if item_id in self.sightings:
                    row.update(self.sightings[item_id])
                    row["status"] = "last_seen"
                    row["reason"] = "本轮未确认，位置与照片来自上次观察。"
                elif row["status"] == "pending":
                    row["status"] = "not_found"

    def _run(self, action, items):
        try:
            self._origin()
            if action == "surveying":
                self._set(route=self.map.survey(self.current, blocked=self._blocked_edges()).path)
                for waypoint in self.map.survey_order:
                    self._go(waypoint)
                    self._inspect(waypoint, [] if self.engine.missing_key else items)
            elif action == "searching":
                self._search(items)
            self._set(state="returning", message="正在返回 Home。",
                      route=self.map.route(self.current, self.map.home, blocked=self._blocked_edges()).path)
            self._go(self.map.home)
            if action == "surveying" and self.map.home not in self.visited:
                self._inspect(self.map.home, [] if self.engine.missing_key else items)
                pose = self.pose
            else:
                pose, _, _ = self._sample(waypoint=self.map.home, newer_than=time.monotonic())
            home = self.map.waypoints[self.map.home].pose
            if (_distance(pose, home) > self.position_tolerance * 1.5
                    or _angle(pose.heading, home.heading) > self.heading_tolerance * 1.5):
                raise RuntimeError("回位复核未通过，实际位置或车头朝向超出容差。")
            self._set(state="complete", route=(), message="任务结束，小车已回到 Home。")
        except MissionStopped:
            pass
        except Exception as exc:
            LOG.warning("ReFind mobile mission ended: %s", exc)
            with self.lock:
                if not self.cancel.is_set():
                    self.state = "error"
                    self.route = ()
                    self.message = f"已停止导航。{exc}"
        finally:
            try:
                self.io.stop()
            except Exception:
                LOG.warning("ReFind mobile final stop failed", exc_info=True)
