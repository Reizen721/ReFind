import math
import time

import cv2
import numpy as np
import pytest

from refind.table_geometry import displacement, fit_drive, rectangle, snake_route
from refind.table_localization import ANCHORS, CAL_CENTERS, DICT, calibrate_floor, corners, locate, visible_anchor
from refind.table_patrol import Patrol
from test_table_survey import mapped
from test_teach import taught


def render(tags):
    image = np.full((400,640),255,np.uint8)
    projection=np.array([[0,15,320],[-10,0,380],[.003,0,1.]])
    source=np.float32([[0,0],[95,0],[95,95],[0,95]])
    for i,ground in tags:
        pixels=cv2.perspectiveTransform(ground[None].astype(np.float32),projection)[0]
        transform=cv2.getPerspectiveTransform(source,pixels)
        marker=cv2.aruco.generateImageMarker(DICT,i,96)
        tile=cv2.warpPerspective(marker,transform,(640,400),flags=cv2.INTER_NEAREST,borderValue=255)
        image=np.minimum(image,tile)
    return cv2.cvtColor(image,cv2.COLOR_GRAY2BGR)


def camera_sheet():
    return render([(i,corners(*p)) for i,p in CAL_CENTERS.items()])


@pytest.mark.parametrize("turn",["right","left"])
def test_camera_recovers_axle_and_heading_under_perspective(turn):
    camera=calibrate_floor(camera_sheet(),{})
    rect=dict(length_cm=80,width_cm=50,inset_cm=0,turn=turn)
    x,y,angle=22.,22.,12.
    side=1 if turn=="right" else -1
    heading=math.radians(angle)
    tags=[]
    for i in (8,):
        fx,fy=ANCHORS[i]
        q=corners(fx*80,0)
        q[:,1]=fy*50+side*q[:,1]
        dx,dy=q[:,0]-x,q[:,1]-y
        ground=np.column_stack((dx*math.cos(heading)+dy*math.sin(heading),
                                side*(-dx*math.sin(heading)+dy*math.cos(heading))))
        tags.append((i,ground))
    frame=render(tags)
    result=locate(frame,camera,rect,{})
    assert result["x"]==pytest.approx(x,abs=.6)
    assert result["y"]==pytest.approx(y,abs=.6)
    assert result["heading"]==pytest.approx(angle,abs=2)
    assert result["markers"]==[8] and visible_anchor(camera,rect,x,y,angle)
    with pytest.raises(ValueError,match="分辨率"):
        locate(frame[::2],camera,rect,{})
    with pytest.raises(ValueError,match="未看到"):
        locate(render([]),camera,rect,{})


def report(rates):
    distances=np.r_[0,np.cumsum(np.array(rates)*2)]
    return dict(reason="ok",drive_ms=2000,samples=[[i*200,400-round(mm)] for i,mm in enumerate(distances)])


def test_speed_uses_only_steady_middle_but_short_drives_keep_transients():
    fit=fit_drive(report([1,3,6,10,10,10,10,7,4,1]))
    assert fit["steady_ms"]==[600,1400]
    assert fit["speed_cm_s"]==pytest.approx(10)
    assert displacement(fit,400)==pytest.approx(.8)
    assert displacement(fit,2000)==pytest.approx(12.4)
    with pytest.raises(ValueError):
        fit_drive(report([1,3,5,7,9,11,13,15,17,19]))


def test_unequal_opposite_measurements_still_form_a_rectangular_snake():
    rect=rectangle([dict(cm=v) for v in (130,70,106,65)],[1200,1850,1230],0,wheel_path=True)
    assert (rect["length_cm"],rect["width_cm"])==(118,67.5)
    plan=snake_route(rect,24,10)
    assert rect["turn_spread"]>.3 and plan["drive_inset_cm"]==24.5
    for leg in plan["legs"]:
        (x,y),(u,v)=leg["start"],leg["end"]
        assert (x==u) != (y==v) and v>=y


def test_localization_endpoints_and_unguarded_search(taught):
    engine,ctrl,_,client=taught
    service,_=mapped(taught)
    headers={"Origin":"http://127.0.0.1:8765"}
    with engine.cv:
        engine.latest=camera_sheet()
        engine.last_frame=time.monotonic()
    desk=dict(table_id="desk-1")
    before=list(ctrl.commands)
    assert client.post("/api/table-survey/floor-camera",json=desk,headers=headers).is_success
    assert service.status()["saved"]["floor_camera"]["camera"][:2]==[400,640]
    assert client.post("/api/table-survey/position",json=desk).status_code==422
    assert "40" in client.get("/api/table-survey/markers").text
    assert client.post("/api/auto-search/start",data=dict(**desk,text="手机",operator_confirmed=True)).status_code==409
    assert ctrl.commands==before


def test_blank_new_frames_are_recognized_but_never_move_the_robot(taught,monkeypatch):
    engine,ctrl,_,client=taught
    service,_=mapped(taught)
    with engine.cv:
        engine.latest=camera_sheet()
        engine.last_frame=time.monotonic()
    assert client.post("/api/table-survey/floor-camera",json={"table_id":"desk-1"}).is_success
    drives=[]
    monkeypatch.setattr(ctrl,"timed_drive",lambda *args:drives.append(args))
    monkeypatch.setattr("refind.table_patrol.find_target",lambda *args:dict(status="absent",reason="空图"))
    with engine.cv:
        engine.latest=render([])
    reply=client.post("/api/table-survey/start",data=dict(table_id="desk-1",text="手机",confirmed=True,use_markers=True))
    assert reply.is_success,reply.text
    for _ in range(3):
        with engine.cv:
            engine.latest=render([])
            engine.frame_id+=1
            engine.last_frame=time.monotonic()
            engine.cv.notify_all()
        time.sleep(.08)
    status=service.status()["job"]
    assert status["sent"]>=2 and status["phase"]=="localizing" and not drives
    service.cancel("test end")
