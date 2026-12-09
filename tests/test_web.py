from io import BytesIO
from pathlib import Path
import tempfile
import unittest

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from refind.config import DEFAULTS
from refind.engine import Engine
from refind.web import create_app


class CaptureFixture:
    def read(self):
        return np.zeros((200,320,3),dtype=np.uint8)

    def close(self):
        pass


class WebTests(unittest.TestCase):
    def test_real_mode_registration_and_no_key(self):
        with tempfile.TemporaryDirectory() as data:
            cfg = {**DEFAULTS,"data_dir":data,"source":"usb","model_mode":"api"}
            engine = Engine(cfg,source=CaptureFixture())
            with TestClient(create_app(engine=engine)) as c:
                self.assertEqual(c.get("/").status_code,200)
                self.assertEqual(c.get("/api/items").json(),[])
                self.assertEqual(c.post("/api/query",json={"text":"钥匙在哪"}).json()["state"],"none")
                buf = BytesIO()
                Image.new("RGB",(160,120),"silver").save(buf,"JPEG")
                form = {"name":"转接头","aliases":"接显示器的那个，扩展坞","description":"银色金属壳"}
                files = [("photos",(f"{i}.jpg",buf.getvalue(),"image/jpeg")) for i in range(5)]
                response = c.post("/api/items",data=form,files=files)
                self.assertEqual(response.status_code,201,response.text)
                item = c.get("/api/items").json()[0]
                self.assertEqual(item["aliases"],["接显示器的那个","扩展坞"])
                self.assertEqual(len(item["photos"]),5)
                self.assertTrue(all(c.get(url).headers["content-type"]=="image/jpeg" for url in item["photos"]))
                result = c.post("/api/query",json={"text":"接显示器的那个呢？"}).json()
                self.assertEqual(result["item"]["id"],item["id"])
                self.assertEqual(result["state"],"none")
                self.assertFalse(c.get("/api/status").json()["model"]["online"])
                self.assertEqual(c.post("/api/demo/scene",json={"positions":{}}).status_code,422)
                self.assertEqual(c.post("/api/items",data=form,files=[("photos",("bad.jpg",b"?","image/jpeg"))]).status_code,422)
                self.assertEqual(c.get("/media/../memory.sqlite").status_code,404)
                self.assertTrue(Path(engine.root).is_relative_to(Path(data)))

    def test_demo_does_not_expose_model_secret(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = {**DEFAULTS,"data_dir":d,"model_key":"test-only-secret"}
            with TestClient(create_app(cfg)) as c:
                self.assertNotIn(cfg["model_key"],c.get("/api/status").text)
                self.assertNotIn(cfg["model_key"],c.get("/").text)
