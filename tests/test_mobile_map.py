import math

import pytest

from refind.mobile_map import Edge, MobileMap, Pose, RouteError, Waypoint, control_step, demo_map


def test_directed_route_keeps_edges_and_avoids_blocked_connection():
    home = Waypoint("home", Pose(0, 0, 0))
    transit = Waypoint("corner", Pose(1, 0, 0))
    goal = Waypoint("goal", Pose(2, 0, 0))
    midpoint = Pose(0.5, 0, 0)
    area = MobileMap((home, transit, goal), (
        Edge("home", "corner", (midpoint,), cost=1),
        Edge("corner", "goal", cost=1),
        Edge("home", "goal", cost=3),
    ))

    route = area.route("home", "goal")
    assert route.stops == ("home", "goal")
    assert route.nodes == ("home", "corner", "goal")
    assert route.path == (home.pose, midpoint, transit.pose, goal.pose)
    assert area.edge_path("home", "corner") == (home.pose, midpoint, transit.pose)
    assert area.route("home", "goal", blocked=[("corner", "goal")]).cost == 3
    with pytest.raises(RouteError):
        area.route("goal", "home")


def test_optimizes_directed_stop_costs_including_the_return_leg():
    area = MobileMap(
        (Waypoint("home", Pose(0, 0, 0)), Waypoint("a", Pose(1, 0, 0)),
         Waypoint("b", Pose(0, 1, math.pi / 2))),
        (Edge("home", "a", cost=2), Edge("home", "b", cost=1),
         Edge("a", "b", cost=1), Edge("b", "a", cost=4),
         Edge("a", "home", cost=4), Edge("b", "home", cost=1)),
    )

    result = area.optimize("home", ["b", "a", "b"])
    assert result.stops == ("home", "a", "b", "home")
    assert result.cost == 4
    assert area.optimize("a", [], end="b").stops == ("a", "b")
    with pytest.raises(RouteError):
        area.optimize("home", ["a", "b"], blocked=[("home", "a"), ("b", "a")])


def test_demo_survey_returns_to_home_pose_with_forward_arc_control():
    area = demo_map()
    result = area.survey()
    home = area.waypoints[area.home].pose
    assert result.stops == ("home", "right", "center", "left", "home")
    assert result.path[0] == result.path[-1] == home

    pose = home
    for index, goal in enumerate(result.path[1:], start=1):
        heading_tolerance = math.radians(10) if index == len(result.path) - 1 else None
        for _ in range(250):
            command = control_step(pose, goal, heading_tolerance=heading_tolerance)
            assert not command.requires_approach
            if command.arrived:
                break
            assert 0 <= command.left <= 1 and 0 <= command.right <= 1
            left, right = command.left * 0.09, command.right * 0.09
            distance = (left + right) / 2
            angle = (right - left) / 0.14
            pose = Pose(
                pose.x + distance * math.cos(pose.heading + angle / 2),
                pose.y + distance * math.sin(pose.heading + angle / 2),
                pose.heading + angle,
            )
        else:
            pytest.fail(f"Simulated robot did not reach route point {index}")

    assert pose.distance_to(home) < 0.04
    assert abs(pose.heading + 2 * math.pi * round(-pose.heading / (2 * math.pi))) < math.radians(10)


def test_control_requires_a_new_approach_or_turns_in_place_if_supported():
    origin = Pose(0, 0, 0)
    behind = Pose(-1, 0.1, 0)
    aligned_position = Pose(0, 0, math.pi / 2)
    curved = control_step(origin, Pose(1, 1, 0))
    assert 0 < curved.left < curved.right <= 1
    assert control_step(origin, behind).requires_approach
    rotation = control_step(origin, behind, differential=True)
    assert rotation.left < 0 < rotation.right
    assert control_step(origin, aligned_position, heading_tolerance=0.2).requires_approach
    assert control_step(origin, origin, heading_tolerance=0.2).arrived
