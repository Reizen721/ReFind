import secrets
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from refind.config import DEFAULTS
from refind.engine import Engine
from refind.launcher import parser, select_settings
from refind.mobile import create_mobile
from refind.web import create_app


HOST = "http://192.168.20.4:8765"
TABLET = ("192.168.20.8", 53000)
TOUCH = {"Origin": HOST, "X-ReFind-iPad": "1"}


@pytest.fixture
def settings(tmp_path):
    return {**DEFAULTS, "data_dir": str(tmp_path), "ipad_token": secrets.token_urlsafe(24)}


def test_ipad_lan_share_requires_explicit_cli_option():
    original = {**DEFAULTS, "ipad_token": "old"}
    normal = select_settings(original, parser().parse_args(["--demo"]), interactive=False)
    arguments = parser().parse_args(["--demo", "--ipad", "192.168.20.4"])
    sharing = select_settings(original, arguments, interactive=False)
    assert not normal.get("ipad_token")
    assert arguments.ipad == "192.168.20.4"
    assert sharing["source"] == "demo" and len(sharing["ipad_token"]) >= 24
    assert select_settings(original, arguments, interactive=False)["ipad_token"] != sharing["ipad_token"]
    with pytest.raises(SystemExit):
        parser().parse_args(["--ipad", "203.0.113.12"])


def test_ipad_local_and_opt_in_lan_session(settings):
    with TestClient(create_app({**settings, "ipad_token": ""}), base_url="http://localhost:8765",
                    client=("127.0.0.1", 53000)) as desktop:
        assert desktop.get("/ipad").status_code == 200
        assert desktop.get("/api/ipad/session").json()["paired"]
        assert desktop.get("/api/mobile/status").json()["enabled"]

    with TestClient(create_app({**settings, "ipad_token": ""}), base_url=HOST, client=TABLET) as tablet:
        assert tablet.get("/ipad").status_code == 403


def test_ipad_pairing_scopes_local_and_remote_controls(settings, monkeypatch):
    calls = []
    robot = SimpleNamespace(io=SimpleNamespace(mode="hardware"), close=lambda: None,
                            stop=lambda: calls.append("stop") or {"state": "stopped"})
    monkeypatch.setattr("refind.web.create_mobile", lambda engine: robot)
    app = create_app(settings)
    evidence = app.state.engine.root / "images" / "mobile" / "demo-v1" / ("a" * 32 + ".jpg")
    evidence.parent.mkdir(parents=True)
    evidence.write_bytes(b"test image")
    evidence_route = "/media/mobile/demo-v1/" + evidence.name

    with TestClient(app, base_url=HOST, client=TABLET) as tablet:
        assert tablet.get("/ipad").status_code == 200
        assert tablet.get("/static/ipad-icon.png").status_code == 200
        assert tablet.get("/api/ipad/session").json() == {"paired": False}
        assert tablet.get(evidence_route).status_code == 401
        assert tablet.get("/api/frame.jpg").status_code == 401
        assert tablet.post("/api/mobile/stop", headers=TOUCH).status_code == 401
        assert tablet.post("/api/ipad/pair", json={"token": "wrong"}, headers=TOUCH).status_code == 403
        assert tablet.post("/api/ipad/pair", json={"token": settings["ipad_token"]}).status_code == 403
        handshake = tablet.post("/api/ipad/pair", json={"token": settings["ipad_token"]}, headers=TOUCH)
        assert handshake.status_code == 200
        cookie = handshake.headers["set-cookie"]
        assert "httponly" in cookie.lower() and "samesite=strict" in cookie.lower()
        assert settings["ipad_token"] not in cookie and handshake.json() == {"paired": True}
        assert tablet.get("/api/ipad/session").json()["paired"]
        assert tablet.get("/api/items").status_code == 200
        assert tablet.get(evidence_route).content == b"test image"
        assert tablet.get("/api/timeline").status_code == 403
        assert tablet.post("/api/move/confirm", headers=TOUCH).status_code == 403
        assert tablet.post("/api/mobile/stop").status_code == 403
        assert tablet.post("/api/mobile/stop", headers={**TOUCH, "Origin": "http://other.local"}).status_code == 403
        assert tablet.post("/api/mobile/stop", headers={**TOUCH, "Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert not calls
        assert tablet.post("/api/mobile/stop", headers=TOUCH).json() == {"state": "stopped"}
        assert calls == ["stop"]

    with TestClient(app, base_url=HOST, client=("203.0.113.9", 53000)) as external:
        assert external.get("/ipad", headers={"X-Forwarded-For": "127.0.0.1"}).status_code == 403


def test_ipad_stop_reports_missing_device_confirmation(settings, monkeypatch):
    robot = create_mobile(Engine(settings))

    def lost_acknowledgement():
        raise RuntimeError("Serial stop timed out")

    monkeypatch.setattr(robot.io, "stop", lost_acknowledgement)
    status = robot.stop()
    assert status["state"] == "error"
    assert status["stop_confirmed"] is False
    assert "未收到设备回执" in status["message"]
