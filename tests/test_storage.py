from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

from refind.storage import Store


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / "live"
        self.store = Store(self.folder)
        self.frame = np.zeros((24, 32, 3), dtype=np.uint8)
        self.frame[:, :, 2] = 150
        output = BytesIO()
        Image.fromarray(self.frame).save(output, format="PNG")
        self.photo = output.getvalue()
        self.item = self.store.save_item("眼镜盒", ["黑色盒子"], "椭圆", [self.photo])
        self.meta = {"frame_id": 7, "scene_version": 3, "calibration_version": 1,
                     "captured_at": "2026-11-27T16:00:00+08:00", "source": "usb"}
        self.visible = [{"item_id": self.item["id"], "status": "visible", "zone": "left"}]

    def test_capture_time_not_insertion_time_controls_last_seen(self):
        first = self.store.commit(self.frame, self.meta, self.visible, 80)
        new = {**self.meta, "frame_id": 8, "captured_at": "2026-11-27T08:05:00Z"}
        hidden = [{"item_id": self.item["id"], "status": "absent", "zone": None}]
        self.store.commit(self.frame, new, hidden, 75)
        late = {**self.meta, "frame_id": 2, "captured_at": "2026-11-27T07:58:00Z"}
        self.store.commit(self.frame, late, [{**self.visible[0], "zone": "right"}], 83)
        reopened = Store(self.folder)
        last = reopened.last_seen(self.item["id"])
        self.assertNotEqual(last["run_id"], reopened.run_id)
        self.assertEqual(last["id"], first["id"])
        self.assertEqual(last["zone"], "left")
        self.assertEqual(last["captured_at"], "2026-11-27T08:00:00.000000+00:00")
        self.assertEqual([e["frame_id"] for e in reopened.timeline()], [8, 7, 2])
        evidence_file = self.folder / "images" / first["evidence_url"].removeprefix("/media/")
        with Image.open(evidence_file) as picture:
            r, g, b = picture.getpixel((6, 9))
            self.assertGreater(r, max(g, b) + 100)
        demo = Store(Path(self.tmp.name) / "demo")
        self.assertEqual(demo.timeline(), [])
        self.assertIsNone(demo.last_seen(self.item["id"]))

    def test_retries_concurrent_and_conflicting_evidence(self):
        def save(_index):
            return self.store.commit(self.frame, self.meta, self.visible, 100)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(save, range(8)))
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(len(list((self.folder / "images/evidence").iterdir())), 1)
        with self.assertRaises(ValueError):
            self.store.commit(255 - self.frame, self.meta, self.visible, 100)
        with self.assertRaises(ValueError):
            self.store.commit(self.frame, self.meta, [{**self.visible[0], "zone": "right"}], 100)
        self.assertEqual(self.store.last_seen(self.item["id"])["zone"], "left")

    def test_calibration_invalidates_inflight_but_retains_history(self):
        self.store.commit(self.frame, self.meta, self.visible, 100)
        original = self.store.calibration()
        after = self.store.set_calibration({"angles": {"idle": 97}, "version": 1})
        self.assertEqual(after["version"], 2)
        self.assertEqual(after["angles"]["left"], original["angles"]["left"])
        with self.assertRaises(ValueError):
            self.store.set_calibration(original)
        with self.assertRaises(ValueError):
            self.store.commit(self.frame, {**self.meta, "frame_id": 8}, self.visible, 100)
        self.assertEqual(self.store.last_seen(self.item["id"])["calibration_version"], 1)

    def test_registration_capacity_and_references(self):
        before = self.store.items()[0]
        photo = Path(before["photos"][0])
        self.assertTrue(self.store.photo_url(photo).startswith("/media/references/"))
        with Image.open(photo) as picture:
            self.assertEqual(picture.format, "JPEG")
        with self.assertRaises(ValueError):
            self.store.photo_url(self.store.db_path)
        external = Path(self.tmp.name) / "import.png"
        external.write_bytes(self.photo)
        imported = self.store.add_item({"id": "demo_key", "name": "钥匙", "photos": [external]})
        external.unlink()
        self.assertTrue(Path(imported["photos"][0]).is_file())

        def register(i):
            try:
                self.store.save_item(str(i), [], "", [self.photo])
                return 1
            except ValueError:
                return 0
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(register, range(7))), 3)
        self.assertEqual(len(self.store.items()), 5)

    def test_bad_inputs_and_io_failure_leave_store_unchanged(self):
        for obs in ([*self.visible, *self.visible], [{**self.visible[0], "zone": None}],
                    [{**self.visible[0], "item_id": "unregistered"}]):
            with self.subTest(obs=obs), self.assertRaises(ValueError):
                self.store.commit(self.frame, self.meta, obs, 100)
        with self.assertRaises(ValueError):
            self.store.save_item("bad", [], "", [self.photo, b"broken"])
        with patch("refind.storage.os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.commit(self.frame, self.meta, self.visible, 100)
        self.assertEqual(len(self.store.items()), 1)
        self.assertEqual(self.store.timeline(), [])
        self.assertEqual(list((self.folder / "images/evidence").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
