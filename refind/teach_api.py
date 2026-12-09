"""Authenticated HTTP routes for manual teaching and explicit bounded steps."""
from io import BytesIO
from typing import Literal

import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from starlette.concurrency import run_in_threadpool

from .ipad_access import local_control, tablet_request
from .teach import TeachConflict, TeachManager
from .vision import VisionError


MAX_PHOTO = 8 * 1024 * 1024
MAX_PIXELS = 16 * 1024 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MapUpdate(_Strict):
    revision: int = Field(ge=0, strict=True)
    active_table_id: str | None = None
    tables: list[dict] = Field(max_length=32)


class Selection(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    checkpoint_id: str | None = Field(None, max_length=64)


class Checkpoint(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=80)
    kind: Literal["view", "boundary_reference"] = "view"
    expected_frame_id: int | None = Field(None, ge=0, strict=True)


class Motion(_Strict):
    table_id: str | None = Field(default=None, min_length=1, max_length=64)
    direction: Literal["forward", "backward", "left", "right"]


class Transport(_Strict):
    owner: Literal["ipad", "server"]


class Telemetry(_Strict):
    lease_id: str = Field(min_length=1, max_length=64)
    state: dict


class StepTiming(_Strict):
    sequence: int = Field(ge=1, le=0xFFFFFFFF, strict=True)
    total_us: int = Field(ge=1, le=2_000_000, strict=True)
    drive_us: int = Field(ge=1, le=2_000_000, strict=True)

    @field_validator("drive_us")
    @classmethod
    def drive_within_total(cls, value, info):
        if "total_us" in info.data and value > info.data["total_us"]:
            raise ValueError("驱动时间不能超过步进总时间")
        return value


class Receipt(_Strict):
    permit_id: str = Field(min_length=1, max_length=64)
    lease_id: str = Field(min_length=1, max_length=64)
    ack: str = Field(min_length=1, max_length=80)
    done: str | None = Field(None, max_length=80)
    step: StepTiming | None = None


class AssistStep(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    observation_id: str = Field(min_length=1, max_length=64)
    operator_confirmed: StrictBool

    @field_validator("operator_confirmed")
    @classmethod
    def confirmed(cls, value):
        if value is not True:
            raise ValueError("必须由操作者明确确认当前单步")
        return value


class CalibrationStart(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    repetitions: int = Field(3, ge=2, le=8, strict=True)
    samples: int = Field(3, ge=3, le=7, strict=True)
    operator_confirmed: StrictBool

    @field_validator("operator_confirmed")
    @classmethod
    def confirmed(cls, value):
        if value is not True:
            raise ValueError("固定目标标定需要操作者明确确认")
        return value


class CalibrationSession(_Strict):
    session_id: str = Field(min_length=1, max_length=64)


def _authorized(request):
    if not (local_control(request) or (getattr(request.state, "ipad_authorized", False)
                                      and tablet_request(request))):
        raise HTTPException(403, "示教与单步控制只接受本机或已配对 iPad 的同源请求")


def _call(method, *args, **kwargs):
    try:
        result = method(*args, **kwargs)
    except TeachConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except VisionError as exc:
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(result, status_code=409 if result.get("ok") is False else 200,
                        headers={"Cache-Control": "no-store"})


def _reference_image(data):
    try:
        with Image.open(BytesIO(data)) as image:
            if image.width <= 0 or image.height <= 0 or image.width * image.height > MAX_PIXELS:
                raise ValueError("参考图片像素数量超过限制")
            if max(image.size) > 8192:
                raise ValueError("参考图片边长超过 8192 像素")
            image.verify()
        with Image.open(BytesIO(data)) as image:
            rgb = ImageOps.exif_transpose(image).convert("RGB")
            return np.asarray(rgb)[:, :, ::-1].copy()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解码参考图片") from exc


def add_routes(app, engine, *, manager=None):
    """Install routes and return the manager for the application's close hook."""
    manager = manager or TeachManager(engine)
    app.state.teach = manager
    router = APIRouter()

    @router.get("/api/teach/map")
    def get_map(request: Request):
        _authorized(request)
        return _call(manager.snapshot)

    @router.put("/api/teach/map")
    def put_map(request: Request, values: MapUpdate):
        _authorized(request)
        return _call(manager.put_map, values.model_dump())

    @router.post("/api/teach/select")
    def select(request: Request, values: Selection):
        _authorized(request)
        return _call(manager.select, **values.model_dump())

    @router.post("/api/teach/checkpoint")
    def checkpoint(request: Request, values: Checkpoint):
        _authorized(request)
        return _call(manager.checkpoint, **values.model_dump())

    @router.post("/api/teach/motion")
    def motion(request: Request, values: Motion):
        _authorized(request)
        return _call(manager.motion, **values.model_dump())

    @router.post("/api/teach/stop")
    def stop(request: Request):
        _authorized(request)
        return _call(manager.stop)

    @router.post("/api/teach/transport")
    def transport(request: Request, values: Transport):
        _authorized(request)
        return _call(manager.transport, values.owner)

    @router.post("/api/teach/telemetry")
    def telemetry(request: Request, values: Telemetry):
        _authorized(request)
        return _call(manager.telemetry, **values.model_dump())

    @router.post("/api/teach/ack")
    def ack(request: Request, values: Receipt):
        _authorized(request)
        return _call(manager.ack, **values.model_dump())

    @router.post("/api/teach/calibration/start")
    def calibration_start(request: Request, values: CalibrationStart):
        _authorized(request)
        return _call(manager.calibration_start, values.table_id, values.repetitions, values.samples)

    @router.get("/api/teach/calibration/status")
    def calibration_status(request: Request, session_id: str = Query(..., min_length=1, max_length=64)):
        _authorized(request)
        return _call(manager.calibration_status, session_id)

    @router.post("/api/teach/calibration/cancel")
    def calibration_cancel(request: Request, values: CalibrationSession):
        _authorized(request)
        return _call(manager.calibration_cancel, values.session_id)

    @router.post("/api/assist/observe")
    async def observe(request: Request, table_id: str = Form(..., max_length=64),
                      text: str = Form("", max_length=500), photo: UploadFile | None = File(None)):
        _authorized(request)
        reference = None
        if photo is not None:
            data = bytearray()
            try:
                while chunk := await photo.read(65536):
                    data.extend(chunk)
                    if len(data) > MAX_PHOTO:
                        raise HTTPException(413, "参考图片不能超过 8 MiB")
            finally:
                await photo.close()
            try:
                reference = await run_in_threadpool(_reference_image, data)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        text = text.strip()
        if not text and reference is None:
            raise HTTPException(422, "请描述目标或上传一张参考图片")
        return await run_in_threadpool(_call, manager.observe, text, reference, table_id)

    @router.post("/api/assist/step")
    def step(request: Request, values: AssistStep):
        _authorized(request)
        return _call(manager.motion, "forward", values.table_id, observation_id=values.observation_id)

    app.include_router(router)
    return manager
