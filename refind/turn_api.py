"""Authenticated per-table geometry and human-measured turn recording routes."""
import math
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from .teach_api import _authorized, _call
from .turn_geometry import TurnGeometry


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GeometryUpdate(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    wheel_diameter_mm: float = Field(gt=0, le=1000)
    track_width_mm: float | None = Field(le=3000, gt=0)

    @field_validator("wheel_diameter_mm", "track_width_mm", mode="before")
    @classmethod
    def finite_number(cls, value):
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("尺寸需要有限数字，不能使用布尔值或数字字符串")
        return value


class TurnStart(_Strict):
    table_id: str = Field(min_length=1, max_length=64)
    direction: Literal["left", "right"]
    operator_confirmed: StrictBool


class TurnConfirm(_Strict):
    session_id: str = Field(min_length=1, max_length=64)
    measured_angle_deg: float = Field(ge=0, le=360)
    measurement_note: str = Field(min_length=1, max_length=1000)

    @field_validator("measured_angle_deg", mode="before")
    @classmethod
    def finite_angle(cls, value):
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("角度需要 0–360 的有限数字")
        return value


class TurnCancel(_Strict):
    session_id: str = Field(min_length=1, max_length=64)


def add_routes(app, manager, *, service=None):
    """Return the recording service; call close() in the application's close hook."""
    service = service or TurnGeometry(manager)
    app.state.turn_geometry = service
    router = APIRouter()

    @router.get("/api/teach/geometry")
    def geometry(request: Request, table_id: str = Query(min_length=1, max_length=64),
                 target_angle_deg: float = Query(90, ge=0, le=360)):
        _authorized(request)
        return _call(service.geometry, table_id, target_angle_deg)

    @router.put("/api/teach/geometry")
    def update_geometry(request: Request, values: GeometryUpdate):
        _authorized(request)
        return _call(service.set_geometry, **values.model_dump())

    @router.post("/api/teach/turn/start")
    def start(request: Request, values: TurnStart):
        _authorized(request)
        return _call(service.start, **values.model_dump())

    @router.get("/api/teach/turn/status")
    def status(request: Request, session_id: str = Query(min_length=1, max_length=64)):
        _authorized(request)
        return _call(service.status, session_id)

    @router.post("/api/teach/turn/confirm")
    def confirm(request: Request, values: TurnConfirm):
        _authorized(request)
        return _call(service.confirm, **values.model_dump())

    @router.post("/api/teach/turn/cancel")
    def cancel(request: Request, values: TurnCancel):
        _authorized(request)
        return _call(service.cancel, **values.model_dump())

    app.include_router(router)
    return service
