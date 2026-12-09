from copy import deepcopy
from math import cos, sin
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from refind.mobile_vision import MarkerLocalizer


IMAGE_SIZE = (800, 600)
INTRINSICS = np.array([[720, 0, 400], [0, 715, 300], [0, 0, 1]], dtype=float)
DISTORTION = np.array([-0.04, 0.02, 0.001, 0.001, 0])
CAMERA_TRANSLATION = np.array([0.11, 0.025, 0.34])
CAMERA_LEVEL = np.array([[0, 0, 1], [-1, 0, 0], [0, -1, 0]])
TILT = 0.09
CAMERA_MOUNT = np.array([[cos(TILT), 0, sin(TILT)], [0, 1, 0], [-sin(TILT), 0, cos(TILT)]]) @ CAMERA_LEVEL
DICTIONARY = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)


def _wall_marker(x, y, height=0.36, side=0.24):
    center = np.array([x, y, height])
    right = np.array([0, -side / 2, 0])
    up = np.array([0, 0, side / 2])
    return np.array([center - right + up, center + right + up,
                     center + right - up, center - right - up])


def _side_marker(x, y, height=0.36, side=0.24):
    center = np.array([x, y, height])
    right = np.array([side / 2, 0, 0])
    up = np.array([0, 0, side / 2])
    return np.array([center - right + up, center + right + up,
                     center + right - up, center - right - up])


def _config(markers, **quality):
    return {
        "camera_matrix": INTRINSICS.tolist(),
        "image_size": list(IMAGE_SIZE),
        "dist_coeffs": DISTORTION.tolist(),
        "camera_in_robot": {"translation_m": CAMERA_TRANSLATION.tolist(), "rotation": CAMERA_MOUNT.tolist()},
        "markers": {str(marker_id): corners.tolist() for marker_id, corners in markers.items()},
        **quality,
    }


def _project(corners, pose, floor_height=0):
    x, y, heading = pose
    robot_to_world = np.array([[cos(heading), -sin(heading), 0], [sin(heading), cos(heading), 0], [0, 0, 1]])
    world_to_camera = (robot_to_world @ CAMERA_MOUNT).T
    camera_position = np.array([x, y, floor_height]) + robot_to_world @ CAMERA_TRANSLATION
    rvec, _ = cv2.Rodrigues(world_to_camera)
    tvec = -world_to_camera @ camera_position
    pixels, _ = cv2.projectPoints(corners, rvec, tvec, INTRINSICS, DISTORTION)
    return pixels.reshape(4, 2)


def _scene(tags, pose, *, floor_height=0):
    width, height = IMAGE_SIZE
    scene = np.full((height, width), 255, dtype=np.uint8)
    for marker_id, corners in tags:
        marker = cv2.aruco.generateImageMarker(DICTIONARY, marker_id, 120)
        image_corners = _project(corners, pose, floor_height)
        source = np.array([[0, 0], [119, 0], [119, 119], [0, 119]], dtype=np.float32)
        transform = cv2.getPerspectiveTransform(source, image_corners.astype(np.float32))
        warped = cv2.warpPerspective(marker, transform, IMAGE_SIZE, flags=cv2.INTER_NEAREST, borderValue=255)
        np.minimum(scene, warped, out=scene)
    _, jpeg = cv2.imencode(".jpg", scene)
    return jpeg.tobytes()


@pytest.mark.parametrize("markers", [
    {3: _wall_marker(2.3, -0.24), 9: _wall_marker(2.3, 0.44)},
    {3: _wall_marker(2.3, -0.24), 9: _side_marker(1.9, 0.73)},
])
def test_recovers_base_pose_from_rendered_jpeg_and_nonzero_mount(markers):
    expected = (0.32, -0.18, 0.16)
    localizer = MarkerLocalizer(_config(markers, min_markers=2))
    jpeg = _scene(markers.items(), expected)
    measured = localizer.estimate(jpeg)
    assert measured is not None
    assert (measured.x, measured.y, measured.heading) == pytest.approx(expected, abs=0.035)
    assert measured.marker_ids == (3, 9)
    assert measured.reprojection_error < 1
    color = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert localizer.estimate_image(color) == measured
    assert localizer.estimate_image(cv2.cvtColor(color, cv2.COLOR_BGR2BGRA)) == measured


def test_requires_configured_marker_count_and_matching_image_size():
    markers = {3: _wall_marker(2.3, -0.24), 9: _wall_marker(2.3, 0.44)}
    pose = (0.32, -0.18, 0.16)
    config = _config(markers, min_markers=2)
    localizer = MarkerLocalizer(config)
    assert localizer.estimate(_scene([(3, markers[3]), (12, markers[9])], pose)) is None
    assert localizer.estimate(_scene([(3, markers[3]), (9, markers[9]), (9, _wall_marker(2.3, 0.05))], pose)) is None
    assert localizer.estimate(b"broken camera frame") is None
    config["image_size"] = [640, 480]
    assert MarkerLocalizer(config).estimate(_scene(markers.items(), pose)) is None


def test_rejects_solution_off_the_robot_floor():
    markers = {3: _wall_marker(2.3, -0.24), 9: _wall_marker(2.3, 0.44)}
    localizer = MarkerLocalizer(_config(markers, min_markers=2, max_floor_error_m=0.08))
    assert localizer.estimate(_scene(markers.items(), (0.32, -0.18, 0.16), floor_height=0.35)) is None


def test_rejects_inconsistent_third_marker_and_recovers_consensus():
    markers = {3: _wall_marker(2.3, -0.24), 9: _wall_marker(2.3, 0.44), 10: _wall_marker(2.3, 0.95)}
    expected = (0.32, -0.18, 0.16)
    localizer = MarkerLocalizer(_config(markers, min_markers=2))
    seen = [(3, markers[3]), (9, markers[9]), (10, _wall_marker(2.3, 0.07))]
    hint = SimpleNamespace(x=expected[0], y=expected[1], heading=expected[2])
    measured = localizer.estimate(_scene(seen, expected), hint)
    assert measured is not None
    assert measured.marker_ids == (3, 9)
    assert (measured.x, measured.y, measured.heading) == pytest.approx(expected, abs=0.07)


def test_ambiguous_single_marker_requires_a_close_pose_hint():
    marker = _wall_marker(2.3, 0.2, height=0.34, side=0.15)
    expected = (0.1, 0, 0.08)
    localizer = MarkerLocalizer(_config({3: marker}))
    frame = _scene([(3, marker)], expected)
    assert localizer.estimate(frame) is None
    assert localizer.estimate(frame, SimpleNamespace(x=4, y=1, heading=0)) is None
    recovered = localizer.estimate(frame, SimpleNamespace(x=expected[0], y=expected[1], heading=expected[2]))
    assert recovered is not None
    assert (recovered.x, recovered.y, recovered.heading) == pytest.approx(expected, abs=0.04)


def test_rejects_bad_mount_and_surveyed_geometry():
    config = _config({3: _wall_marker(2.3, -0.24)})
    reflected = deepcopy(config)
    reflected["camera_in_robot"]["rotation"][1][0] *= -1
    with pytest.raises(ValueError, match="proper rotation"):
        MarkerLocalizer(reflected)
    config["markers"]["3"][2] = [1, 1, 1]
    with pytest.raises(ValueError, match="square corners"):
        MarkerLocalizer(config)
