"""Paired web/tablet controls for one shared table survey."""
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import Field
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from .table_survey import TableSurvey
from .table_localization import marker_sheet
from .teach_api import MAX_PHOTO, _Strict, _authorized, _call, _reference_image


class Table(_Strict):
    table_id: str = Field(min_length=1, max_length=64)


class Boundary(Table):
    inset: float | None = Field(default=None, gt=0, le=100)
    turn: Literal["left", "right"] | None = None


class Edge(_Strict):
    session: str = Field(min_length=1, max_length=64)
    action: Literal["forward", "left", "right", "corner", "align"]
    ms: int = Field(default=0, ge=0, le=2000, strict=True)
    origin: bool = False
    sequence: int = Field(ge=0, strict=True)


class Footprint(Table):
    swath: float | None = Field(default=None, gt=0, le=500)
    near: float | None = Field(default=None, ge=0, le=500)
    far: float | None = Field(default=None, gt=0, le=500)
    offset: float | None = Field(default=None, ge=0, le=60)
    clearance: float | None = Field(default=None, gt=0, le=100)


def add_routes(app, manager):
    survey = TableSurvey(manager)
    app.state.table_survey = survey
    router = APIRouter(prefix="/api/table-survey")

    @router.get("/markers", response_class=HTMLResponse)
    def markers():
        return marker_sheet(survey.status()["saved"].get("rectangle"))

    @router.post("/floor-camera")
    def floor_camera(request: Request, body: Table):
        _authorized(request)
        return _call(survey.floor_camera, body.table_id, calibrate=True)

    @router.post("/position")
    def position(request: Request, body: Table):
        _authorized(request)
        return _call(survey.floor_camera, body.table_id)

    @router.get("/status")
    def status(request: Request, session: str = ""):
        _authorized(request)
        return _call(survey.status, session)

    @router.post("/calibrate")
    def calibrate(request: Request, body: Table):
        _authorized(request)
        return _call(survey.calibrate, body.table_id)

    @router.post("/boundary")
    def boundary(request: Request, body: Boundary):
        _authorized(request)
        return _call(survey.begin_edges, body.table_id, body.inset, body.turn)

    @router.post("/edge")
    def edge(request: Request, body: Edge):
        _authorized(request)
        return _call(survey.edit_edge, **body.model_dump())

    @router.post("/plan")
    def plan(request: Request, body: Footprint):
        _authorized(request)
        return _call(survey.plan, **body.model_dump())

    @router.post("/start")
    async def start(request: Request, table_id: str = Form(..., max_length=64), plan_id: str = Form("", max_length=64),
                    text: str = Form("", max_length=500), photo: UploadFile | None = File(None), confirmed: bool = Form(False),
                    use_markers: bool = Form(False)):
        _authorized(request)
        reference = None
        if photo is not None:
            try:
                data = await photo.read(MAX_PHOTO + 1)
                if len(data) > MAX_PHOTO:
                    raise HTTPException(413, "参考图片不能超过 8 MiB")
                reference = await run_in_threadpool(_reference_image, data)
            finally:
                await photo.close()
        return await run_in_threadpool(_call, survey.start, table_id, plan_id, text, reference, confirmed, use_markers)

    app.include_router(router)

