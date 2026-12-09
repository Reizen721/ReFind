from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
import time
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from .config import load_settings
from .engine import Engine
from .ipad_access import IPadAccess, IPadMiddleware, local_control, local_peer, tablet_request
from .mobile import create_mobile
from .qtsteam_feedback import QtSteamFeedback
from .ble_serial import BleSerialController
from .vision import VisionError
from .teach_api import add_routes as add_teach_routes
from .table_api import add_routes as add_table_routes
from .turn_api import add_routes as add_turn_routes
from .auto_search import add_routes as add_auto_routes


STATIC = Path(__file__).with_name("static")
MAX_PHOTO = 8 * 1024 * 1024


class Question(BaseModel):
    text: str = Field("", max_length=500)
    item_id: str | None = Field(None, max_length=100)


class Scene(BaseModel):
    positions: dict[str,str]


class Pointer(BaseModel):
    zone: str


class MoveConfirmation(BaseModel):
    confirmation_id: str = Field(min_length=1, max_length=64)


class BluetoothMove(BaseModel):
    model_config = ConfigDict(extra="forbid")
    direction: Literal["forward", "backward", "left", "right"]


class PeripheralCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: Literal["Y", "W", "F", "M", "T"]


class MobileQuestion(BaseModel):
    text: str = Field(min_length=1, max_length=500)


class MobileBlock(BaseModel):
    start: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1, max_length=80)
    blocked: bool


def create_app(settings=None, engine=None):
    engine = engine or Engine(settings or load_settings())
    mobile = create_mobile(engine)
    ipad = IPadAccess(engine.s.get("ipad_token"))
    teach = None
    turn_geometry = None

    @asynccontextmanager
    async def lifespan(app):
        engine.start()
        try:
            yield
        finally:
            try:
                if turn_geometry is not None:
                    turn_geometry.close()
                if teach is not None:
                    teach.close()
                if mobile is not None:
                    mobile.close()
            finally:
                engine.close()

    app = FastAPI(title="ReFind 桌面寻物机器人", lifespan=lifespan)
    app.state.engine = engine
    app.add_middleware(IPadMiddleware, access=ipad)
    teach = add_teach_routes(app, engine)
    turn_geometry = add_turn_routes(app, teach)
    add_auto_routes(app, teach)
    add_table_routes(app, teach)
    if engine.s.get("bluetooth_paused"):
        # Release before lifespan starts: no scanner or connection is opened.
        # The existing explicit return-to-Windows action can resume later.
        teach.transport("ipad")

    @app.exception_handler(ValueError)
    async def invalid(request: Request, exc: ValueError):
        return JSONResponse({"detail":str(exc)},status_code=422)

    @app.get("/")
    def index(request: Request, view: str = ""):
        if not local_peer(request):
            return RedirectResponse("/control", headers={"Cache-Control": "no-store"})
        if view == "bluetooth":
            return RedirectResponse("/bluetooth")
        if engine.s["actuator"] == "qtsteam":
            return RedirectResponse("/control", headers={"Cache-Control": "no-store"})
        return workspace()

    @app.get("/workspace")
    def workspace():
        return FileResponse(STATIC / "index.html",headers={"Cache-Control":"no-cache"})

    def require_bluetooth_local(request):
        if not local_control(request):
            raise HTTPException(403, "蓝牙调试只接受本机同源请求。")

    def bluetooth_controller(request):
        require_bluetooth_local(request)
        controller = engine.actuator
        if not isinstance(controller, (QtSteamFeedback, BleSerialController)) or controller.transport != "bluetooth":
            raise HTTPException(409, "请用蓝牙出站 COM 端口启动 ReFind。")
        return controller

    @app.get("/bluetooth")
    def bluetooth_page(request: Request):
        require_bluetooth_local(request)
        return FileResponse(STATIC / "bluetooth.html",
                            headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"})

    @app.get("/api/bluetooth/status")
    def bluetooth_status(request: Request):
        require_bluetooth_local(request)
        controller = engine.actuator
        if not isinstance(controller, (QtSteamFeedback, BleSerialController)):
            return JSONResponse({"ready": False, "can_stop": False, "online": False,
                                 "detail": "请配置 QTSTEAM 蓝牙出站 COM 端口。"},
                                headers={"Cache-Control": "no-store"})
        state = controller.snapshot() if isinstance(controller, BleSerialController) else engine.status()["actuator"]
        online = bool(state.get("online"))
        bluetooth_online = controller.transport == "bluetooth" and online
        return JSONResponse({
            "ready": bluetooth_online and state.get("lock_state") == "ARMED",
            "can_stop": bool(state.get("connected")) if isinstance(controller, BleSerialController) else bluetooth_online,
            "online": online,
            "transport": controller.transport,
            "port": controller.port,
            "baud": controller.baud,
            "lock_state": state.get("lock_state"),
            "ultrasonic_state": state.get("ultrasonic_state"),
            "distance_cm": state.get("distance_cm"),
            "detail": state.get("detail", "正在连接 QTSTEAM"),
            "firmware": state.get("firmware"), "peripherals_ready": state.get("peripherals_ready", False),
            "feedback_state": state.get("feedback_state"), "speaker": state.get("speaker", False),
            "sonar_sequence": state.get("sonar_sequence"),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/bluetooth/move")
    def bluetooth_move(request: Request, command: BluetoothMove):
        controller = bluetooth_controller(request)
        if isinstance(controller, BleSerialController):
            if not teach._motion_lock.acquire(blocking=False):
                raise HTTPException(409, "另一条运动指令正在处理，请先停车")
            try:
                with teach._lock:
                    if teach.cancel_autonomy("收到全速手动控制，自动寻物已取消"):
                        raise HTTPException(409, "正在停止自动寻物，请等待停车后再操作")
                    teach.cancel_active_calibration("已切换到全速手动调试，取消当前标定")
                    teach._log(command="manual_override", outcome="manual_override")
                    engine.invalidate_motion()
                result = controller.command({"forward": "1", "backward": "2", "left": "3", "right": "4"}[command.direction])
            finally:
                teach._motion_lock.release()
        else:
            result = controller.manual_move(command.direction)
        return JSONResponse(result, status_code=200 if result["ok"] else 409)

    @app.post("/api/bluetooth/stop")
    def bluetooth_stop(request: Request):
        controller = bluetooth_controller(request)
        result = teach.stop() if isinstance(controller, BleSerialController) else controller.manual_stop()
        return JSONResponse(result, status_code=200 if result["ok"] else 409)

    @app.post("/api/bluetooth/peripheral")
    def bluetooth_peripheral(request: Request, command: PeripheralCommand):
        controller = bluetooth_controller(request)
        if not isinstance(controller, BleSerialController):
            raise HTTPException(409, "外设控制需要 OUT13_PERIPHERALS_1 固件与 QT2595 BLE")
        result = controller.command(command.command)
        if result.get("ok") and command.command in ("Y", "W", "F"):
            with engine.cv:
                engine.indicator_mode = command.command
                engine.indicator_until = time.monotonic() + 10.0
        return JSONResponse(result, status_code=200 if result["ok"] else 409)

    @app.get("/mobile")
    def mobile_page():
        return FileResponse(STATIC / "mobile.html", headers={"Cache-Control": "no-cache"})

    @app.get("/ipad")
    def ipad_page():
        return FileResponse(STATIC / "control.html", headers={"Cache-Control": "no-store"})

    @app.get("/control")
    def workflow_page():
        return FileResponse(STATIC / "control.html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    @app.get("/demo")
    def demo_page():
        return FileResponse(STATIC / "demo.html", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    @app.get("/api/ipad/session")
    def ipad_session(request: Request):
        return {"paired": local_control(request) or ipad.paired(request)}

    @app.post("/api/ipad/pair")
    async def ipad_pair(request: Request):
        if not ipad.enabled:
            raise HTTPException(404, "请先在电脑上启用 iPad 局域网模式。")
        if not tablet_request(request):
            raise HTTPException(403, "请从 ReFind 的 iPad 页面配对。")
        if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
            raise HTTPException(415, "配对请求须使用 JSON。")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 2_048:
                raise HTTPException(413, "配对请求过长。")
            body.extend(chunk)
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict) or not ipad.matches_token(payload.get("token")):
            raise HTTPException(403, "配对码无效，请在电脑上查看当前配对码。")
        return ipad.pair_response(request)

    def mobile_control(request):
        if mobile is None:
            raise HTTPException(503, "请用 --demo 打开移动演练，或配置实体移动版。")
        if (mobile.io.mode == "hardware" and not local_control(request)
                and not getattr(request.state, "ipad_authorized", False)):
            raise HTTPException(403, "实车控制只接受本机或已配对的 iPad 操作。")
        return mobile

    @app.get("/api/mobile/status")
    def mobile_status():
        if mobile is None:
            return {"enabled": False, "mode": "disabled", "state": "idle",
                    "message": "请用 --demo 打开移动演练，或配置实体移动版。"}
        return mobile.status()

    @app.get("/api/mobile/frame")
    def mobile_frame():
        jpeg = mobile.frame if mobile is not None else None
        if jpeg is None:
            raise HTTPException(404, "尚未拍摄移动观察画面。")
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/api/mobile/survey")
    def mobile_survey(request: Request):
        return mobile_control(request).start("surveying")

    @app.post("/api/mobile/find")
    def mobile_find(request: Request, question: MobileQuestion):
        return mobile_control(request).start("searching", question.text)

    @app.post("/api/mobile/return")
    def mobile_return(request: Request):
        return mobile_control(request).start("returning")

    @app.post("/api/mobile/stop")
    def mobile_stop(request: Request):
        return mobile_control(request).stop()

    @app.post("/api/mobile/block")
    def mobile_block(request: Request, block: MobileBlock):
        return mobile_control(request).block_edge(block.start, block.goal, block.blocked)

    @app.post("/api/mobile/demo/scene")
    def mobile_scene(request: Request, scene: Scene):
        navigator = mobile_control(request)
        if navigator.io.mode != "demo":
            raise HTTPException(404, "仅移动演练支持摆放虚拟物品。")
        navigator.io.set_scene(scene.positions)
        return navigator.status()

    @app.get("/api/status")
    def status():
        return engine.status()

    @app.get("/api/frame.jpg")
    def frame():
        jpeg = engine.jpeg()
        if jpeg is None:
            raise HTTPException(503,"等待有效摄像头画面")
        return Response(jpeg,media_type="image/jpeg",headers={"Cache-Control":"no-store"})

    @app.post("/api/camera/recognize")
    def camera_recognize():
        try:
            return engine.probe_objects()
        except VisionError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/api/camera/analyze-snapshot")
    def camera_analyze_snapshot(request: Request):
        if not local_control(request):
            raise HTTPException(403, "单张图片分析只接受本机同源请求")
        try:
            return JSONResponse(engine.analyze_snapshot(), headers={"Cache-Control": "no-store"})
        except VisionError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.get("/api/items")
    def items():
        return engine.public_items()

    @app.post("/api/items", status_code=201)
    def register(name: str = Form(...), aliases: str = Form(""), description: str = Form(""),
                 photos: list[UploadFile] = File(...)):
        if not 1 <= len(photos) <= 5:
            raise ValueError("请提交 1 至 5 张参考照片")
        images = []
        for upload in photos:
            data = upload.file.read(MAX_PHOTO + 1)
            if len(data) > MAX_PHOTO:
                raise ValueError("单张照片上限 8 MiB")
            images.append(data)
        return engine.add_item(name,[s.strip() for s in re.split("[,，、\\n]",aliases) if s.strip()],description,images)

    @app.post("/api/query")
    def query(question: Question):
        return engine.query(question.text,question.item_id)

    @app.post("/api/recheck")
    def recheck(question: Question):
        return engine.query(question.text,question.item_id,recheck=True)

    @app.post("/api/move/confirm")
    def confirm_move(confirmation: MoveConfirmation):
        return engine.confirm_move(confirmation.confirmation_id)

    @app.post("/api/found")
    def found():
        return engine.found()

    @app.get("/api/timeline")
    def timeline(limit: int = 30):
        return engine.store.timeline(limit)

    @app.get("/api/calibration")
    def calibration():
        return engine.status()["calibration"]

    @app.put("/api/calibration")
    def calibrate(values: dict):
        return engine.calibrate(values)

    @app.post("/api/calibration/test")
    def test_angle(pointer: Pointer):
        return engine.manual_point(pointer.zone)

    @app.post("/api/demo/scene")
    def change_scene(scene: Scene):
        return engine.set_scene(scene.positions)

    app.mount("/media",StaticFiles(directory=engine.root / "images"),name="evidence")
    app.mount("/static",StaticFiles(directory=STATIC),name="static")
    return app


