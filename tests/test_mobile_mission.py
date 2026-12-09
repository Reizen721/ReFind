import math
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from fastapi.testclient import TestClient
import pytest

from refind.config import DEFAULTS
from refind.web import create_app


def finish(client):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        state = client.get("/api/mobile/status").json()
        if state["state"] in {"complete", "error", "stopped"}:
            assert state["state"] == "complete", state["message"]
            return state
        time.sleep(0.06)
    raise AssertionError(f"Mobile mission did not finish: {state['state']} {state['message']}")


@pytest.fixture
def settings():
    with TemporaryDirectory(prefix="mobile-test-", dir=Path.cwd()) as data:
        yield {**DEFAULTS, "data_dir": data}


def test_mobile_survey_search_history_and_home(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/mobile").is_success
        assert client.post("/api/mobile/survey").is_success
        survey = finish(client)
        assert survey["visited"] == ["right", "center", "left", "home"]

        response = client.post("/api/mobile/find", json={"text": "帮我找钱包、钥匙和眼镜"})
        assert response.is_success
        found = finish(client)
        matches = {target["id"]: target for target in found["targets"]}
        assert {key: target["waypoint"] for key, target in matches.items()} == {
            "wallet": "left", "keys": "right", "glasses": "center",
        }
        assert all(target["status"] == "found" for target in matches.values())
        assert len(found["visited"]) == len(set(found["visited"])) == 3
        assert found["current_waypoint"] == "home"
        home = next(node for node in found["map"]["waypoints"] if node["id"] == "home")
        pose = found["pose"]
        assert math.hypot(pose["x"] - home["x"], pose["y"] - home["y"]) <= 0.055
        assert abs(math.remainder(pose["heading"] - home["heading"], math.tau)) <= 0.20
        evidence = matches["keys"]["image_url"]
        assert client.get(evidence).headers["content-type"] == "image/jpeg"

    with TestClient(create_app(settings)) as client:
        assert len(client.get("/api/mobile/status").json()["coverage"]) == 4
        assert client.post("/api/mobile/demo/scene", json={"positions": {"keys": "hidden"}}).is_success
        assert client.post("/api/mobile/find", json={"text": "找钥匙"}).is_success
        last_seen, = finish(client)["targets"]
        assert last_seen["status"] == "last_seen"
        assert last_seen["image_url"] == evidence


def test_stop_invalidates_in_progress_mission(settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/mobile/survey").is_success
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            running = client.get("/api/mobile/status").json()
            if running["current_waypoint"] is None:
                break
            time.sleep(0.01)
        assert running["state"] == "surveying" and running["current_waypoint"] is None
        assert client.post("/api/mobile/stop").json()["state"] == "stopped"
        time.sleep(0.05)
        stopped = client.get("/api/mobile/status").json()
        assert stopped["state"] == "stopped" and stopped["route"] == []
        assert stopped["visited"] == []
