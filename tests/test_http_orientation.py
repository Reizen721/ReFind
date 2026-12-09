"""Check geometric orientation before the shared camera/model pipeline."""
from email.message import Message
from io import BytesIO

import cv2
import numpy as np
import pytest

from refind.capture import HttpSource
from refind.config import DEFAULTS, namespace
from refind.launcher import parser, select_settings


@pytest.mark.parametrize("rotation,mirror", [(0, False), (180, False), (180, True)])
def test_decoded_http_frame_has_correct_corners(rotation, mirror):
    image = np.zeros((20, 32, 3), dtype=np.uint8)
    image[:10, :16] = (0, 0, 255)
    image[:10, 16:] = (0, 255, 0)
    image[10:, :16] = (255, 0, 0)
    image[10:, 16:] = (0, 255, 255)
    _, png = cv2.imencode(".png", image)
    response = BytesIO(png.tobytes())
    response.headers = Message()
    response.headers["Content-Type"] = "image/png"
    source = HttpSource({"snapshot_url": "http://camera/snapshot", "camera_rotation": rotation,
                         "camera_mirror": mirror})
    source._open = lambda: response
    actual = source.read()
    expected = image[::-1, ::-1] if rotation else image
    if mirror:
        expected = expected[:, ::-1]
    np.testing.assert_array_equal(actual, expected)
    source.close()


def test_orientation_does_not_reuse_the_old_evidence_namespace():
    before = {**DEFAULTS, "source": "http"}
    assert namespace(before) == namespace({**before, "camera_rotation": 0})
    assert namespace(before) != namespace({**before, "camera_rotation": 180})


def test_yahboom_preserves_configured_rotation_and_accepts_override():
    before = {**DEFAULTS, "camera_rotation": 180, "model_key": "test-only"}
    actual = select_settings(before, parser().parse_args(["--yahboom"]), interactive=False)
    assert actual["camera_rotation"] == 180 and not actual["camera_mirror"]
    assert actual["ignore_scene_changes"] is True
    assert actual["capture_interval"] == 2 and actual["frame_max_age"] == 8
    actual = select_settings(before, parser().parse_args(["--yahboom", "--camera-rotation", "0"]), interactive=False)
    assert actual["camera_rotation"] == 0
