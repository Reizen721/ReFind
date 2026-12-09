"""Camera calibration in normalized image coordinates, clockwise from up."""

import math


def default_calibration():
    return {
        "origin_x": 0.5,
        "origin_y": 0.96,
        "left_deg": -23.0,
        "right_deg": 23.0,
        "angles": {"left": 45, "center": 90, "right": 135, "idle": 90},
        "mask": [0.44, 0.86, 0.56, 1.0],
    }


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("标定值须为有限数字")
    return float(value)


def validate_calibration(cal):
    if not isinstance(cal, dict):
        raise ValueError("标定须为对象")
    result = dict(cal)
    for key in ("origin_x", "origin_y", "left_deg", "right_deg"):
        result[key] = _number(cal.get(key))
    if not (0 <= result["origin_x"] <= 1 and 0 < result["origin_y"] <= 1):
        raise ValueError("轴心须位于归一化画面内，并在桌面前方")
    if not -89 <= result["left_deg"] < result["right_deg"] <= 89:
        raise ValueError("左右扇区边界须从小到大，范围为 -89 到 89 度")
    angles = cal.get("angles")
    if not isinstance(angles, dict):
        raise ValueError("须设置三个方向及待机位置的舵机角度")
    result["angles"] = {}
    for key in ("left", "center", "right", "idle"):
        value = _number(angles.get(key))
        if not (value.is_integer() and 0 <= value <= 180):
            raise ValueError("舵机角度须为 0 至 180 的整数")
        result["angles"][key] = int(value)
    mask = cal.get("mask")
    if mask is not None:
        if not isinstance(mask, (tuple, list)) or len(mask) != 4:
            raise ValueError("指针遮罩须包含左、上、右、下四个坐标")
        mask = list(map(_number, mask))
        if not (0 <= mask[0] < mask[2] <= 1 and 0 <= mask[1] < mask[3] <= 1):
            raise ValueError("指针遮罩须为画面内有效矩形")
    result["mask"] = mask
    return result


def zone_at(x, y, calibration):
    """A centroid outside the forward arc, in the mask or at a divider has no reliable zone."""
    if not (0 <= x <= 1 and 0 <= y < calibration["origin_y"]):
        return None
    mask = calibration.get("mask")
    if mask and mask[0] <= x <= mask[2] and mask[1] <= y <= mask[3]:
        return None
    dx = x - calibration["origin_x"]
    dy = calibration["origin_y"] - y
    angle = math.degrees(math.atan2(dx, dy))
    left, right = calibration["left_deg"], calibration["right_deg"]
    if min(abs(angle - left), abs(angle - right)) <= 2:
        return None
    if angle < left:
        return "left"
    if angle > right:
        return "right"
    return "center"
