"""Recover a planar robot pose from fixed, surveyed ArUco tags."""

from collections.abc import Mapping
from dataclasses import dataclass
from math import atan2, isfinite, pi
from typing import Protocol

import cv2
import numpy as np


class PoseHint(Protocol):
    x: float
    y: float
    heading: float


@dataclass(frozen=True)
class LocalizedPose:
    x: float
    y: float
    heading: float
    marker_ids: tuple[int, ...]
    reprojection_error: float


def _array(value, shape, name):
    array = np.array(value, dtype=np.float64)
    if array.shape != shape or not np.all(np.isfinite(array)):
        raise ValueError(f"{name} must have shape {shape} and finite values")
    return array


def _positive(config, name, default):
    value = float(config.get(name, default))
    if not isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return value


def _pose_distance(first: PoseHint, second: PoseHint) -> float:
    heading_error = abs((first.heading - second.heading + pi) % (2 * pi) - pi)
    return float(np.hypot(first.x - second.x, first.y - second.y)) + 0.4 * heading_error


class MarkerLocalizer:
    """Estimate base position in meters and counterclockwise heading in radians.

    The base frame is x-forward, y-left, z-up. Map heading zero is along +x.
    ``camera_in_robot`` maps optical right/down/forward coordinates to robot
    coordinates. Its translation is the camera center measured from the base
    reference point on the floor. Each marker supplies surveyed 3D corners in
    its printed top-left, top-right, bottom-right, bottom-left order.
    """

    def __init__(self, config: Mapping):
        self.camera_matrix = _array(config.get("camera_matrix"), (3, 3), "camera_matrix")
        if (min(self.camera_matrix[0, 0], self.camera_matrix[1, 1]) <= 0
                or not np.allclose(self.camera_matrix[2], (0, 0, 1))):
            raise ValueError("camera_matrix must contain positive focal lengths and a homogeneous last row")
        self.dist_coeffs = np.array(config.get("dist_coeffs", [0] * 5), dtype=np.float64)
        if (self.dist_coeffs.shape not in [(size,) for size in (4, 5, 8, 12, 14)]
                or not np.all(np.isfinite(self.dist_coeffs))):
            raise ValueError("dist_coeffs must contain 4, 5, 8, 12 or 14 finite values")

        image_size = config.get("image_size")
        if (not isinstance(image_size, (list, tuple)) or len(image_size) != 2
                or any(type(size) is not int or size <= 0 for size in image_size)):
            raise ValueError("image_size must be [width, height] in pixels")
        self.image_size = tuple(image_size)

        mount = config.get("camera_in_robot")
        if not isinstance(mount, Mapping):
            raise ValueError("camera_in_robot must specify rotation and translation_m")
        self.camera_to_robot = _array(mount.get("rotation"), (3, 3), "camera_in_robot.rotation")
        self.camera_position = _array(mount.get("translation_m"), (3,), "camera_in_robot.translation_m")
        if (not np.allclose(self.camera_to_robot.T @ self.camera_to_robot, np.eye(3), atol=0.001)
                or not np.isclose(np.linalg.det(self.camera_to_robot), 1, atol=0.001)):
            raise ValueError("camera_in_robot.rotation must be a proper rotation matrix")

        dictionary_name = config.get("dictionary", "DICT_4X4_50")
        dictionary_id = getattr(cv2.aruco, str(dictionary_name), None)
        if not str(dictionary_name).startswith("DICT_") or not isinstance(dictionary_id, int):
            raise ValueError(f"Unknown ArUco dictionary: {dictionary_name}")
        dictionary = cv2.aruco.getPredefinedDictionary(dictionary_id)
        parameters = cv2.aruco.DetectorParameters()
        parameters.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_SUBPIX
        self.detector = cv2.aruco.ArucoDetector(dictionary, parameters)

        markers = config.get("markers")
        if not isinstance(markers, Mapping) or not markers:
            raise ValueError("markers must contain surveyed 3D tag corners")
        self.markers = {}
        self.marker_normals = {}
        for key, value in markers.items():
            marker_id = int(key)
            if marker_id < 0 or marker_id >= len(dictionary.bytesList) or marker_id in self.markers:
                raise ValueError(f"Invalid or duplicate ArUco marker ID: {key}")
            corners = _array(value, (4, 3), f"markers.{key}")
            normal = np.cross(corners[3] - corners[0], corners[1] - corners[0])
            normal_length = np.linalg.norm(normal)
            edge_lengths = np.linalg.norm(np.roll(corners, -1, axis=0) - corners, axis=1)
            if (normal_length <= 1e-8 or np.min(edge_lengths) <= 0
                    or np.max(edge_lengths) > 1.1 * np.min(edge_lengths)):
                raise ValueError(f"markers.{key} must have four square corners in printed order")
            normal /= normal_length
            if (abs(normal @ (corners[2] - corners[0])) > 0.02 * np.min(edge_lengths)
                    or np.linalg.norm(corners[0] + corners[2] - corners[1] - corners[3])
                    > 0.1 * np.min(edge_lengths)
                    or abs((corners[1] - corners[0]) @ (corners[3] - corners[0]))
                    > 0.1 * edge_lengths[0] * edge_lengths[3]):
                raise ValueError(f"markers.{key} must have four square corners in printed order")
            self.markers[marker_id] = corners
            self.marker_normals[marker_id] = normal

        self.min_markers = config.get("min_markers", 1)
        if type(self.min_markers) is not int or not 1 <= self.min_markers <= len(self.markers):
            raise ValueError("min_markers must be an integer between 1 and the number of surveyed tags")
        self.max_error = _positive(config, "max_reprojection_error_px", 2.5)
        self.max_floor_error = _positive(config, "max_floor_error_m", 0.12)
        self.max_tilt = _positive(config, "max_tilt_rad", 0.26)
        self.min_marker_area = _positive(config, "min_marker_area_px", 64)
        if self.max_tilt >= pi / 2:
            raise ValueError("max_tilt_rad must be less than pi/2")

    def estimate(self, jpeg: bytes, pose_hint: PoseHint | None = None) -> LocalizedPose | None:
        """Return a supported pose or None if the image has no reliable solution."""
        if not jpeg:
            return None
        try:
            image = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        except cv2.error:
            return None
        return self.estimate_image(image, pose_hint)

    def estimate_image(self, image: np.ndarray | None, pose_hint: PoseHint | None = None) -> LocalizedPose | None:
        """Locate from a decoded grayscale, BGR or BGRA camera image."""
        if image is None or image.dtype != np.uint8 or image.shape[:2][::-1] != self.image_size:
            return None
        if image.ndim != 2:
            if image.ndim != 3 or image.shape[2] not in (3, 4):
                return None
            image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        corners, marker_ids, _ = self.detector.detectMarkers(image)
        if marker_ids is None:
            return None

        detections = {}
        duplicates = set()
        for marker_id, pixels in zip(marker_ids.flatten().tolist(), corners):
            if marker_id not in self.markers:
                continue
            if marker_id in detections:
                duplicates.add(marker_id)
            detections[marker_id] = pixels.reshape(4, 2)
        detections = {marker_id: pixels for marker_id, pixels in detections.items()
                      if marker_id not in duplicates and cv2.contourArea(pixels) >= self.min_marker_area}
        if len(detections) < self.min_markers:
            return None
        return self._localize(detections, pose_hint)

    def _localize(self, detections, pose_hint):
        marker_ids = tuple(sorted(detections))
        world = np.array([self.markers[marker_id] for marker_id in marker_ids])
        pixels = np.array([detections[marker_id] for marker_id in marker_ids])
        normals = np.array([self.marker_normals[marker_id] for marker_id in marker_ids])

        hypotheses = self._solve(world, pixels)
        candidates = self._score_hypotheses(hypotheses, marker_ids, world, pixels, normals)
        if len(marker_ids) > 1 and not any(len(pose.marker_ids) == len(marker_ids) for pose in candidates):
            # A moved tag or false detection can spoil the joint solve. Fit
            # through the remaining corners and score only whole-tag matches.
            hypotheses = self._solve_consensus(world, pixels)
            if self.min_markers == 1:
                hypotheses.extend(solution for coords, image_points in zip(world, pixels)
                                  for solution in self._solve(coords, image_points))
            candidates.extend(self._score_hypotheses(hypotheses, marker_ids, world, pixels, normals))
        if not candidates:
            return None

        candidates.sort(key=lambda pose: (-len(pose.marker_ids), pose.reprojection_error))
        best = candidates[0]
        plausible = [pose for pose in candidates
                     if len(pose.marker_ids) == len(best.marker_ids)
                     and pose.reprojection_error <= best.reprojection_error + 0.35]
        if all(_pose_distance(best, pose) <= 0.10 for pose in plausible):
            return best
        if pose_hint is not None:
            closest = min(plausible, key=lambda pose: _pose_distance(pose_hint, pose))
            hint_distance = _pose_distance(pose_hint, closest)
            if hint_distance <= 0.20 and all(
                    _pose_distance(closest, pose) <= 0.10
                    or _pose_distance(pose_hint, pose) > hint_distance + 0.08 for pose in plausible):
                return closest
        return None

    def _solve(self, world, pixels):
        world = world.reshape(-1, 3)
        pixels = np.ascontiguousarray(pixels.reshape(-1, 2), dtype=np.float64)
        planar = np.linalg.matrix_rank(world - world[0], tol=1e-7) == 2
        method = cv2.SOLVEPNP_IPPE if planar else cv2.SOLVEPNP_SQPNP
        try:
            _, rotations, translations, _ = cv2.solvePnPGeneric(
                world, pixels, self.camera_matrix, self.dist_coeffs, flags=method,
            )
        except cv2.error:
            return []
        refined = []
        for rvec, tvec in zip(rotations, translations):
            if not np.all(np.isfinite(rvec)) or not np.all(np.isfinite(tvec)):
                continue
            try:
                rvec, tvec = cv2.solvePnPRefineLM(world, pixels, self.camera_matrix, self.dist_coeffs, rvec, tvec)
            except cv2.error:
                continue
            refined.append((rvec, tvec))
        return refined

    def _solve_consensus(self, world, pixels):
        try:
            solved, rvec, tvec, _ = cv2.solvePnPRansac(
                world.reshape(-1, 3), np.ascontiguousarray(pixels.reshape(-1, 2), dtype=np.float64),
                self.camera_matrix, self.dist_coeffs, reprojectionError=self.max_error,
                flags=cv2.SOLVEPNP_ITERATIVE,
            )
        except cv2.error:
            return []
        return [(rvec, tvec)] if solved else []

    def _score_hypotheses(self, hypotheses, marker_ids, world, pixels, normals):
        candidates = []
        flat_world = world.reshape(-1, 3)
        for rvec, tvec in hypotheses:
            if not np.all(np.isfinite(rvec)) or not np.all(np.isfinite(tvec)):
                continue
            world_to_camera, _ = cv2.Rodrigues(rvec)
            camera_center = -world_to_camera.T @ tvec.reshape(3)
            robot_to_world = world_to_camera.T @ self.camera_to_robot.T
            base_position = camera_center - robot_to_world @ self.camera_position
            if (abs(base_position[2]) > self.max_floor_error
                    or robot_to_world[2, 2] < np.cos(self.max_tilt)):
                continue

            # Reject tags behind the camera or whose front faces away. A PnP
            # hypothesis may have small pixel error despite impossible geometry.
            in_front = np.all((world @ world_to_camera[2] + tvec[2, 0]) > 0.01, axis=1)
            facing = np.sum(normals * (camera_center - world[:, 0]), axis=1) > 0
            projected, _ = cv2.projectPoints(flat_world, rvec, tvec, self.camera_matrix, self.dist_coeffs)
            squared_errors = np.mean(np.sum((projected.reshape(pixels.shape) - pixels) ** 2, axis=2), axis=1)
            supported = in_front & facing & (squared_errors <= self.max_error ** 2)
            if np.count_nonzero(supported) < self.min_markers:
                continue

            candidates.append(LocalizedPose(
                x=float(base_position[0]),
                y=float(base_position[1]),
                heading=atan2(robot_to_world[1, 0], robot_to_world[0, 0]),
                marker_ids=tuple(marker_id for marker_id, good in zip(marker_ids, supported) if good),
                reprojection_error=float(np.sqrt(np.mean(squared_errors[supported]))),
            ))
        return candidates
