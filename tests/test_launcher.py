import unittest
from unittest.mock import Mock

from refind.config import DEFAULTS
from refind.launcher import FACTORY_CAMERA, parser, select_settings


class LauncherTests(unittest.TestCase):
    def test_hidden_key_selects_camera_without_changing_original(self):
        before = DEFAULTS.copy()
        prompt = Mock(return_value="  test-value  ")
        settings = select_settings(before,parser().parse_args([]),interactive=True,prompt=prompt)
        self.assertEqual(settings["model_key"],"test-value")
        self.assertEqual(settings["snapshot_url"],FACTORY_CAMERA)
        self.assertEqual(settings["model_mode"],"api")
        self.assertEqual(before,DEFAULTS)
        prompt.assert_called_once()
        live = select_settings(before,parser().parse_args(["--device","http://192.168.1.80/"]),
                               interactive=True,prompt=lambda _: "test")
        self.assertEqual((live["snapshot_url"],live["actuator_url"],live["actuator"]),
                         ("http://192.168.1.80/snapshot","http://192.168.1.80","http"))

    def test_empty_default_and_explicit_usb(self):
        for args, source, model in [([], "demo","demo"),(["--usb","1"],"usb","api")]:
            cfg = select_settings(DEFAULTS,parser().parse_args(args),interactive=True,prompt=lambda _: "")
            self.assertEqual((cfg["source"],cfg["model_mode"]),(source,model))

    def test_demo_bypasses_key_and_noninteractive_skips_prompt(self):
        prompt = Mock(side_effect=AssertionError("unexpected prompt"))
        cfg = select_settings({**DEFAULTS,"model_key":"test"},parser().parse_args(["--demo"]),
                              interactive=True,prompt=prompt)
        self.assertEqual(cfg["model_key"],"")
        select_settings(DEFAULTS,parser().parse_args([]),interactive=False,prompt=prompt)


def test_bluetooth_paused_flag_requires_bluetooth():
    import pytest
    with pytest.raises(ValueError, match="bluetooth-paused"):
        select_settings(DEFAULTS, parser().parse_args(["--bluetooth-paused"]), interactive=False)
    cfg = select_settings({**DEFAULTS, "model_key": "test-only"},
                          parser().parse_args(["--yahboom", "--bluetooth", "QT2595", "--bluetooth-paused"]),
                          interactive=False)
    assert cfg["bluetooth_paused"] and cfg["hardware_transport"] == "ble"
