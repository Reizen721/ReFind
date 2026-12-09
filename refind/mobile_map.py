"""Directed routes over a surveyed floor map, with a low-speed wheel controller."""

from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import groupby
import math
from types import MappingProxyType
from typing import Iterable


def angle_difference(target: float, current: float) -> float:
    return (target - current + math.pi) % (2 * math.pi) - math.pi


@dataclass(frozen=True)
class Pose:
    """Map position in meters; heading is CCW in radians from positive x."""

    x: float
    y: float
    heading: float

    def __post_init__(self) -> None:
        if not all(math.isfinite(value) for value in (self.x, self.y, self.heading)):
            raise ValueError("Pose coordinates and heading must be finite")

    def distance_to(self, other: "Pose") -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


@dataclass(frozen=True)
class Waypoint:
    id: str
    pose: Pose
    label: str = ""


@dataclass(frozen=True)
class Edge:
    """A verified one-way segment. Points omit the start and goal waypoints."""

    start: str
    goal: str
    points: tuple[Pose, ...] = ()
    cost: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "points", tuple(self.points))


@dataclass(frozen=True)
class Route:
    """Requested stops and the full sequence of poses and traversed waypoints."""

    stops: tuple[str, ...]
    path: tuple[Pose, ...]
    cost: float
    nodes: tuple[str, ...] = ()


class RouteError(ValueError):
    pass


class MobileMap:
    def __init__(
        self,
        waypoints: Iterable[Waypoint],
        edges: Iterable[Edge],
        home: str = "home",
        survey_order: Iterable[str] = (),
    ) -> None:
        by_id = {}
        for point in waypoints:
            if not point.id or point.id in by_id:
                raise RouteError(f"Invalid or duplicate waypoint ID: {point.id!r}")
            by_id[point.id] = point
        self.waypoints = MappingProxyType(by_id)
        self.home = home
        self.survey_order = tuple(survey_order)
        self._validate_stops((home, *self.survey_order))

        self.edges = tuple(edges)
        self._outgoing: dict[str, list[tuple[str, float]]] = {node: [] for node in by_id}
        self._edge_paths: dict[tuple[str, str], tuple[Pose, ...]] = {}
        for edge in self.edges:
            self._validate_stops((edge.start, edge.goal))
            key = (edge.start, edge.goal)
            if edge.start == edge.goal or key in self._edge_paths:
                raise RouteError(f"Invalid or duplicate edge: {edge.start} -> {edge.goal}")
            path = (by_id[edge.start].pose, *edge.points, by_id[edge.goal].pose)
            length = sum(a.distance_to(b) for a, b in zip(path, path[1:]))
            cost = length if edge.cost is None else edge.cost
            if not math.isfinite(cost) or cost <= 0:
                raise RouteError(f"Edge cost must be finite and positive: {edge.start} -> {edge.goal}")
            self._edge_paths[key] = path
            self._outgoing[edge.start].append((edge.goal, cost))

    def _validate_stops(self, stops: Iterable[str]) -> None:
        for stop in stops:
            if stop not in self.waypoints:
                raise RouteError(f"Unknown waypoint: {stop}")

    def _shortest(
        self, start: str, goal: str, blocked: frozenset[tuple[str, str]]
    ) -> tuple[float, tuple[str, ...]] | None:
        best = {start: (0.0, (start,))}
        queue = [(0.0, (start,))]
        while queue:
            cost, nodes = heappop(queue)
            current = nodes[-1]
            if best[current] != (cost, nodes):
                continue
            if current == goal:
                return cost, nodes
            for neighbor, edge_cost in self._outgoing[current]:
                if (current, neighbor) in blocked:
                    continue
                candidate = (cost + edge_cost, (*nodes, neighbor))
                if neighbor not in best or candidate < best[neighbor]:
                    best[neighbor] = candidate
                    heappush(queue, candidate)
        return None

    def _assemble(self, stops: tuple[str, ...], cost: float, nodes: tuple[str, ...]) -> Route:
        path = [self.waypoints[nodes[0]].pose]
        for start, goal in zip(nodes, nodes[1:]):
            path.extend(self._edge_paths[start, goal][1:])
        return Route(stops, tuple(path), cost, nodes)

    def route(
        self, start: str, goal: str, *, blocked: Iterable[tuple[str, str]] = ()
    ) -> Route:
        self._validate_stops((start, goal))
        leg = self._shortest(start, goal, frozenset(blocked))
        if leg is None:
            raise RouteError(f"No route from {start} to {goal}")
        return self._assemble((start,) if start == goal else (start, goal), *leg)

    def edge_path(self, start: str, goal: str) -> tuple[Pose, ...]:
        """Full geometry of one directed edge, including both anchors."""
        try:
            return self._edge_paths[start, goal]
        except KeyError:
            raise RouteError(f"No edge from {start} to {goal}") from None

    def survey(self, start: str | None = None, *, blocked: Iterable[tuple[str, str]] = ()) -> Route:
        origin = self.home if start is None else start
        stops = tuple(stop for stop, _ in groupby((origin, *self.survey_order, self.home)))
        self._validate_stops(stops)
        forbidden = frozenset(blocked)
        nodes = (origin,)
        cost = 0.0
        for start, goal in zip(stops, stops[1:]):
            leg = self._shortest(start, goal, forbidden)
            if leg is None:
                raise RouteError(f"No survey route from {start} to {goal}")
            cost += leg[0]
            nodes += leg[1][1:]
        return self._assemble(stops, cost, nodes)

    def optimize(
        self,
        start: str,
        goals: Iterable[str],
        end: str | None = None,
        *,
        blocked: Iterable[tuple[str, str]] = (),
    ) -> Route:
        """Exact visit order for a small collection of stops on a directed graph."""
        finish = self.home if end is None else end
        pending = tuple(sorted(set(goals) - {start, finish}))
        self._validate_stops((start, *pending, finish))
        if not pending:
            return self.route(start, finish, blocked=blocked)

        forbidden = frozenset(blocked)
        legs = {
            (origin, goal): self._shortest(origin, goal, forbidden)
            for origin in (start, *pending)
            for goal in (*pending, finish)
            if origin != goal
        }
        full_mask = (1 << len(pending)) - 1
        # Each entry retains the best order for its visited set and final stop.
        orders: dict[int, dict[str, tuple[float, tuple[str, ...]]]] = {0: {start: (0.0, (start,))}}
        for mask in range(full_mask):
            for origin, (cost, order) in orders.get(mask, {}).items():
                for index, goal in enumerate(pending):
                    bit = 1 << index
                    if mask & bit:
                        continue
                    leg = legs[origin, goal]
                    if leg is None:
                        continue
                    visits = orders.setdefault(mask | bit, {})
                    candidate = (cost + leg[0], (*order, goal))
                    if goal not in visits or candidate < visits[goal]:
                        visits[goal] = candidate

        solutions = []
        for origin, (cost, order) in orders.get(full_mask, {}).items():
            leg = legs[origin, finish]
            if leg is not None:
                solutions.append((cost + leg[0], (*order, finish)))
        if not solutions:
            raise RouteError("No route visits every requested waypoint and reaches the finish")
        cost, stops = min(solutions)
        nodes = (start,)
        for origin, goal in zip(stops, stops[1:]):
            leg = legs[origin, goal]
            assert leg is not None
            nodes += leg[1][1:]
        return self._assemble(stops, cost, nodes)


def demo_map() -> MobileMap:
    """A simulated 2 x 1.7 m circuit and shortcuts with rounded 31 cm corners."""
    radius = 0.31

    def quarter_turn(cx: float, cy: float, start_angle: float) -> tuple[Pose, ...]:
        points = []
        for step in range(1, 9):
            angle = start_angle + step * math.pi / 16
            points.append(Pose(
                cx + radius * math.cos(angle),
                cy + radius * math.sin(angle),
                angle_difference(angle + math.pi / 2, 0),
            ))
        return tuple(points)

    return MobileMap(
        waypoints=(
            Waypoint("home", Pose(0.68, 0.22, 0), "Home"),
            Waypoint("right", Pose(1.32, 0.22, 0), "Right"),
            Waypoint("center", Pose(1.04, 1.52, math.pi), "Center"),
            Waypoint("left", Pose(0.16, 0.85, -math.pi / 2), "Left"),
        ),
        edges=(
            Edge("home", "right"),
            Edge("home", "center", (
                Pose(1.17, 0.22, 0),
                *quarter_turn(1.17, 0.53, -math.pi / 2),
                Pose(1.48, 1.21, math.pi / 2),
                *quarter_turn(1.17, 1.21, 0),
            )),
            Edge("right", "center", (
                Pose(1.52, 0.22, 0),
                *quarter_turn(1.52, 0.53, -math.pi / 2),
                Pose(1.83, 1.21, math.pi / 2),
                *quarter_turn(1.52, 1.21, 0),
            )),
            Edge("right", "left", (
                *quarter_turn(1.32, 0.53, -math.pi / 2),
                Pose(1.63, 0.99, math.pi / 2),
                *quarter_turn(1.32, 0.99, 0),
                Pose(0.47, 1.30, math.pi),
                *quarter_turn(0.47, 0.99, math.pi / 2),
            )),
            Edge("center", "left", (
                Pose(0.47, 1.52, math.pi),
                *quarter_turn(0.47, 1.21, math.pi / 2),
            )),
            Edge("left", "home", (
                Pose(0.16, 0.53, -math.pi / 2),
                *quarter_turn(0.47, 0.53, math.pi),
            )),
        ),
        survey_order=("right", "center", "left"),
    )


@dataclass(frozen=True)
class MotorCommand:
    left: float
    right: float
    arrived: bool = False
    requires_approach: bool = False


def control_step(
    current: Pose,
    goal: Pose,
    *,
    speed: float = 0.25,
    min_speed: float = 0.0,
    track_width: float = 0.14,
    min_turn_radius: float = 0.25,
    differential: bool = False,
    position_tolerance: float = 0.04,
    heading_tolerance: float | None = None,
) -> MotorCommand:
    """Follow a path point, optionally raising the moving command above a motor deadband."""
    if not all(math.isfinite(value) and value > 0 for value in (
        speed, track_width, min_turn_radius, position_tolerance
    )) or speed > 1:
        raise ValueError("Speed must be in (0, 1] and geometry and tolerance must be positive")
    if not 0 <= min_speed <= speed:
        raise ValueError("Minimum speed must be between zero and speed")
    if heading_tolerance is not None and not 0 < heading_tolerance <= math.pi:
        raise ValueError("Heading tolerance must be in (0, pi]")

    distance = current.distance_to(goal)
    heading_error = angle_difference(goal.heading, current.heading)
    if distance <= position_tolerance:
        if heading_tolerance is None or abs(heading_error) <= heading_tolerance:
            return MotorCommand(0, 0, arrived=True)
        if not differential:
            return MotorCommand(0, 0, requires_approach=True)
        turn = math.copysign(max(min_speed, min(speed, abs(heading_error))), heading_error)
        return MotorCommand(-turn, turn)

    bearing = math.atan2(goal.y - current.y, goal.x - current.x)
    error = angle_difference(bearing, current.heading)
    if differential and abs(error) > math.pi / 3:
        turn = math.copysign(speed, error)
        return MotorCommand(-turn, turn)
    if not differential and abs(error) >= math.pi / 2:
        return MotorCommand(0, 0, requires_approach=True)

    curvature_limit = 1 / max(min_turn_radius, track_width / 2)
    curvature = 2 * math.sin(error) / distance
    curvature = max(-curvature_limit, min(curvature_limit, curvature))
    half_track = track_width / 2
    forward = max(min_speed, min(speed, distance) * math.cos(error))
    left = forward * (1 - curvature * half_track)
    right = forward * (1 + curvature * half_track)
    scale = max(1.0, abs(left), abs(right))
    return MotorCommand(left / scale, right / scale)
