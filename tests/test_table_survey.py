"""End-to-end table survey with deterministic sonar, odometry and a synthetic camera."""
import asyncio
import math
import threading
import time

import numpy as np
import pytest

from refind.ble_serial import BleSerialController
from refind.table_geometry import checkpoints, clear, fit_drive, route
from refind.table_patrol import Patrol
from refind.table_geometry import displacement
from refind.teach import TeachManager
from test_teach import FakeController, taught


def sample_report():
    return dict(reason="ok", drive_ms=2000, distance_mm=200,
                samples=[[t,300-round(max(0,t-100)*.05)] for t in range(0,2001,200)])


def mapped(taught):
    engine, ctrl, mgr, client = taught
    service = mgr._surface
    ctrl.state["timed"] = 1
    def timed(kind, ms, guard):
        assert guard()
        if kind == "calibrate":
            return sample_report()
        return dict(reason="ok", drive_ms=ms, distance_mm=500, samples=[])
    ctrl.timed_drive = timed
    p = "/api/table-survey/"
    assert client.post(p+"calibrate",json={"table_id":"desk-1"}).is_success
    for _ in range(200):
        if not service.active:
            break
        time.sleep(.01)
    assert service.status()["job"]["phase"]=="calibrated"
    fit=service.status()["saved"]["fit"]
    assert fit["speed_cm_s"]==pytest.approx(5,abs=.1)
    response=client.post(p+"boundary",json=dict(table_id="desk-1",inset=6,turn="right"))
    job=response.json()["job"]
    def edge(action,ms=0,origin=False):
        cur=service.status()["job"]
        return client.post(p+"edge",json=dict(session=job["id"],sequence=cur.get("sequence",0),
                                              action=action,ms=ms,origin=origin))
    for i in range(4):
        for _ in range(4 if i%2==0 else 3):
            assert edge("forward",2000).is_success
        assert edge("corner").is_success
        assert edge("right",700).is_success
        if i==3: assert edge("align").status_code==422
        assert edge("align",origin=i==3).is_success
    state=service.status()
    assert state["job"]["phase"]=="mapped" and state["saved"]["rectangle"]["closure_error_cm"]==0
    rect=state["saved"]["rectangle"]
    assert rect["length_cm"]==pytest.approx(50,abs=1)
    assert rect["width_cm"]==pytest.approx(40.5,abs=1)
    assert [e["drive_ms"] for e in rect["edges"]]==[8000,6000,8000,6000]
    reloaded=TeachManager(engine,controller_factory=FakeController)
    assert reloaded.table_data("desk-1")["surface"]==state["saved"]
    assert "surface" not in reloaded.table_data("desk-2")
    plan_response=client.post(p+"plan",json=dict(table_id="desk-1",swath=30,near=1,far=31,offset=4,clearance=5))
    assert plan_response.is_success,plan_response.text
    return service,plan_response.json()["plan"]


def simulated_position(taught, service, monkeypatch):
    """Supply independently updated wheel pose to exercise the motion/AI workflow."""
    _,ctrl,_,_=taught
    pose=dict(x=24.,y=20.,heading=0.,markers=[8])
    with service.lock:
        saved=service.status()["saved"]
        service._save_surface("desk-1",dict(saved,floor_camera={"simulated":True}))
    monkeypatch.setattr("refind.table_patrol.locate",lambda *args:dict(pose))
    monkeypatch.setattr("refind.table_patrol.visible_anchor",lambda *args:True)
    def move(kind,ms,guard):
        assert guard()
        if kind=="forward":
            d=displacement(saved["fit"],ms)
            angle=math.radians(pose["heading"])
            pose["x"]+=d*math.cos(angle)
            pose["y"]+=d*math.sin(angle)
        else:
            pose["heading"]=(pose["heading"]+(1 if kind=="right" else -1)*ms*90/saved["rectangle"]["quarter_ms"])%360
        return dict(reason="ok",drive_ms=ms,distance_mm=600)
    ctrl.timed_drive=move
    return service.plan("desk-1",swath=45,near=1,far=55,offset=4,clearance=5)["plan"]


def test_map_to_route_and_detour(taught,monkeypatch):
    service,plan=mapped(taught)
    saved=service.status()["saved"]
    rect=saved["rectangle"]
    pts=plan["points"]
    assert plan["strategy"]=="snake" and plan["legs"][0]["heading"]==0
    assert all(a["end"]==b["start"] for a,b in zip(plan["legs"],plan["legs"][1:]))
    for i,leg in enumerate(plan["legs"]):
        a,b=leg["start"],leg["end"]
        if i%2: assert a[0]==b[0] and a[1]<b[1]
        else: assert a[1]==b[1] and (b[0]>a[0])==(i%4==0)
    with pytest.raises(ValueError): checkpoints(rect,5,3,10)
    a,b=(7,14),(39,14)
    obstacle=[(24,14,4)]
    diversion=route(a,b,rect,obstacle)
    assert len(diversion)>1 and diversion[-1]==b
    assert all(clear(u,v,obstacle) for u,v in zip([a]+diversion,diversion))
    job=service._begin("desk-1","test")
    patrol=Patrol(service,job,saved,plan,"手机",None)
    monkeypatch.setattr(patrol,"_wait_vision",lambda:None)
    for point in pts:
        assert patrol._reach(point), point
        assert math.dist((patrol.x,patrol.y),(point["x"],point["y"])) < .5
    service.cancel("test complete")


@pytest.mark.parametrize("fail",["near","missing","stalled","late"])
def test_reject_incomplete_speed(fail):
    r=sample_report()
    if fail=="near": r.update(reason="near",drive_ms=1200)
    if fail=="missing": r["samples"].pop(3)
    if fail=="stalled": r["samples"]=[[t,300] for t in range(0,2001,200)]
    if fail=="late": r["samples"][1][0]+=99
    with pytest.raises(ValueError): fit_drive(r)


def test_frames_during_motion_and_immediate_target_stop(taught,monkeypatch):
    svc,plan=mapped(taught)
    plan=simulated_position(taught,svc,monkeypatch)
    engine,ctrl,_,client=taught
    moving=threading.Event()
    slow_model=threading.Event()
    received=[]
    def analyze(frame,text,reference,settings):
        value=int(frame[0,0,0])
        received.append((value,moving.is_set()))
        if value==2:
            slow_model.wait(2)
        return {"status":"visible" if value==3 else "absent","reason":"合成手机"}
    def timed(kind,ms,guard):
        moving.set()
        for _ in range(160):
            if not guard(): break
            time.sleep(.01)
        moving.clear()
        return dict(reason="ok",drive_ms=ms,distance_mm=500)
    ctrl.timed_drive=timed
    monkeypatch.setattr("refind.table_patrol.find_target",analyze)
    response=client.post("/api/table-survey/start",data=dict(table_id="desk-1",plan_id=plan["id"],text="手机",confirmed=True))
    assert response.is_success,response.text
    def frame(n):
        with engine.cv:
            engine.frame_id+=1
            engine.last_frame=time.monotonic()
            engine.latest=np.full((20,25,3),n,dtype=np.uint8)
            engine.cv.notify_all()
    frame(1)
    assert moving.wait(2)
    frame(2)
    for _ in range(100):
        if len(received)>=2: break
        time.sleep(.01)
    frame(3)
    for _ in range(120):
        if svc.status()["job"].get("found_image"): break
        time.sleep(.01)
    slow_model.set()
    result=svc.status()["job"]
    assert result["phase"]=="found" and result["found_frame"]==3
    assert received==[(1,False),(2,True),(3,True)]
    assert "0" in ctrl.commands and not engine.autonomous_active


def test_patrol_detours_then_reaches_original_waypoint(taught,monkeypatch):
    service, plan = mapped(taught)
    saved = service.status()["saved"]
    job = service._begin("desk-1", "test")
    patrol = Patrol(service,job,saved,plan,"手机",None)
    patrol._wait_vision = lambda: None
    patrol.rect = dict(patrol.rect,length_cm=100,width_cm=60,inset_cm=7,quarter_ms=650)
    patrol.plan = dict(plan,offset_cm=5,clearance_cm=6)
    patrol.fit = dict(speed_cm_s=9,startup_s=.08)
    patrol.bounds = dict(patrol.rect,inset_cm=15.65)
    patrol.x, patrol.y = 19,30
    patrol.track = [[19,30]]
    # A cylinder at (45, 30) directly blocks the original straight route.
    def report(kind,ms,guard):
        cycles=math.ceil(ms/23)
        if kind=="forward":
            ux,uy=math.cos(math.radians(patrol.heading)),math.sin(math.radians(patrol.heading))
            for n in range(cycles+1):
                advance=5+9*max(0,n*.023-.08)
                dx,dy=45-patrol.x-advance*ux,30-patrol.y-advance*uy
                lateral,along=abs(dx*uy-dy*ux),dx*ux+dy*uy
                if lateral<=4 and along>0:
                    gap=along-math.sqrt(16-lateral*lateral)
                    if gap<=15:
                        return dict(reason="near",drive_ms=n*23,distance_mm=max(20,round(10*gap)))
        return dict(reason="ok",drive_ms=cycles*23,distance_mm=600)
    job.controller.timed_drive=report
    assert patrol._reach(dict(x=78,y=30,heading=0))
    assert patrol.obstacles and math.dist((78,30),(patrol.x,patrol.y))<.5
    assert all(clear(a,b,[(45,30,10)]) for a,b in zip(patrol.track,patrol.track[1:]))
    assert patrol.shadows
    patrol.shadow_results=[]
    viewpoints=[]
    def inspect():
        viewpoints.append((patrol.x,patrol.y,patrol.heading))
        return True
    patrol._inspect=inspect
    patrol._inspect_shadows(0)
    assert viewpoints and all(x>45 for x,y,h in viewpoints)
    assert patrol.shadow_results[0]["observed"]
    # Start the leg again. Only a fresh view from behind the cylinder
    # contains the synthetic target. Exercise the normal stop/evidence path.
    patrol.x,patrol.y,patrol.heading=19,30,0
    patrol.track=[[19,30]]
    patrol.obstacles=[]; patrol.shadows=[]; patrol.shadow_results=[]; patrol.shadow_index=0
    monkeypatch.setattr("refind.table_patrol.find_target",lambda image,*args:
                        dict(status="visible" if image[0,0,0] else "absent",reason="合成背面视角"))
    def scene():
        angle=math.radians(patrol.heading)
        dx,dy=55-patrol.x,30-patrol.y
        seen=(patrol.x>45 and dx*math.cos(angle)+dy*math.sin(angle)>0 and
              clear((patrol.x,patrol.y),(55,30),[(45,30,4)]))
        with patrol.cv:
            patrol.pending+=1
        patrol._analyze(42,time.monotonic(),np.full((20,20,3),int(seen),np.uint8))
        return True
    patrol._inspect=scene
    with pytest.raises(ValueError,match="任务结束"):
        patrol._walk_leg(dict(start=[19,30],end=[78,30],heading=0))
    assert service.status()["job"]["phase"]=="found" and service.status()["job"]["found_image"]
    assert "0" in job.controller.commands
    assert all(15.65<=x<=84.35 and 15.65<=y<=44.35 for x,y in patrol.track)


def test_wide_lens_still_plans_opposing_views():
    rect=dict(length_cm=45,width_cm=32,inset_cm=6)
    points=checkpoints(rect,50,5,150)
    assert {p["heading"] for p in points}=={0,180}


def test_empty_table_finishes_after_each_cell_has_fresh_ai_result(taught,monkeypatch):
    service, plan = mapped(taught)
    plan=simulated_position(taught,service,monkeypatch)
    engine, _, _, client = taught
    monkeypatch.setattr("refind.table_patrol.find_target",lambda *args: {"status":"absent","reason":"测试空桌"})
    response = client.post("/api/table-survey/start",data=dict(table_id="desk-1",plan_id=plan["id"],text="手机",confirmed=True))
    assert response.is_success, response.text
    deadline = time.monotonic()+5
    while service.active and time.monotonic()<deadline:
        with engine.cv:
            engine.frame_id+=1
            engine.last_frame=time.monotonic()
            engine.latest=np.zeros((12,18,3),dtype=np.uint8)
            engine.cv.notify_all()
        time.sleep(.02)
    result=service.status()["job"]
    assert result["phase"]=="complete",result
    assert result["covered"]==list(range(len(plan["points"]))) and not result["missed"]
    assert result["sent"]>=len(plan["points"]) and not engine.autonomous_active


@pytest.mark.parametrize("turn,calibrate_first", [("left",False),("right",True)])
def test_one_tap_per_corner_with_automatic_dimensions_and_planning(taught, turn, calibrate_first, monkeypatch):
    _, ctrl, manager, client = taught
    base = "/api/table-survey/"
    desk = {"table_id":"desk-1"}
    service = manager._surface
    commands = []
    ctrl.state["timed"] = 1

    def timed(kind, ms, guard):
        assert guard()
        commands.append((kind, ms))
        if kind == "calibrate":
            return sample_report()
        return dict(reason="ok", drive_ms=ms+8, distance_mm=800, samples=[])
    ctrl.timed_drive = timed

    def calibrate():
        assert client.post(base+"calibrate", json=desk).is_success
        deadline = time.monotonic()+2
        while service.active and time.monotonic()<deadline:
            time.sleep(.01)
        assert service.status()["job"]["phase"] == "calibrated"
    if calibrate_first:
        calibrate()
    initial = client.post(base+"boundary", json=desk)
    assert initial.is_success, initial.text
    job_id = initial.json()["job"]["id"]
    def tap(action):
        sequence = service.status()["job"].get("sequence",0)
        return client.post(base+"edge", json=dict(session=job_id,sequence=sequence,action=action))
    assert "corner_draft" in manager.table_data("desk-1")["surface"]
    assert tap("corner").status_code == 422
    for edge_n in range(4):
        if edge_n:
            assert tap(turn).is_success
            assert tap(turn).is_success
        for _ in range(10 if edge_n%2==0 else 9):
            assert tap("forward").is_success
        before = commands.copy()
        sequence = service.status()["job"]["sequence"]
        mark = tap("corner")
        assert mark.is_success,mark.text
        assert commands == before
        assert client.post(base+"edge", json=dict(session=job_id,sequence=sequence,action="corner")).status_code==409
        saved = manager.table_data("desk-1")["surface"]
        trace = saved["corner_trace" if edge_n==3 else "corner_draft"]
        assert len(trace["edges"]) == edge_n+1
        assert trace["edges"][-1]["drive_ms"] == (10 if edge_n%2==0 else 9)*808
    if not calibrate_first:
        assert "rectangle" not in saved and service.status()["job"]["phase"]=="recorded"
        assert not client.post(base+"plan", json=desk).is_success
        calibrate()
    saved = manager.table_data("desk-1")["surface"]
    rect = saved["rectangle"]
    assert rect["turn"]==turn and rect["turns_ms"]==[616]*3
    assert rect["bounds_source"]=="wheel_path" and rect["inset_cm"]==0
    assert rect["length_cm"] == pytest.approx(35.4, abs=.1)
    assert rect["width_cm"] == pytest.approx(31.86, abs=.1)
    assert "corner_draft" not in saved and "surface" not in manager.table_data("desk-2")
    assert TeachManager(manager.engine,controller_factory=FakeController).table_data("desk-1")["surface"]==saved
    preview = client.post(base+"plan",json=desk)
    assert preview.is_success and preview.json()["plan"]["profile_source"]=="preset"
    assert "footprint" not in manager.table_data("desk-1")["surface"]
    service.plan_cache=None
    monkeypatch.setattr(Patrol,"run",lambda self: None)
    response=client.post(base+"start",data=dict(**desk,text="手机",confirmed=True))
    assert response.is_success and response.json()["job"]["position_source"]=="timed"
    service.cancel("done")


@pytest.mark.parametrize("simple",[True,False])
def test_sonar_stop_preserves_partial_edge_and_resumes_only_on_click(taught,simple):
    _, ctrl, manager, client = taught
    service, _ = mapped(taught)
    base = "/api/table-survey/"
    args = {"table_id":"desk-1"}
    if not simple:
        args.update(inset=6,turn="right")
    job_id = client.post(base+"boundary",json=args).json()["job"]["id"]
    outcome = {"reason":"ok","drive_ms":800,"distance_mm":500}
    moves = []
    def timed(kind,ms,guard):
        assert guard()
        moves.append(kind)
        return dict(outcome)
    ctrl.timed_drive = timed
    def status():
        return client.get(base+"status",params={"session":job_id}).json()["job"]
    def click(action,sequence=None):
        seq=status()["sequence"] if sequence is None else sequence
        return client.post(base+"edge",json=dict(session=job_id,sequence=seq,action=action,ms=800))
    def tap(action):
        response=click(action,status().get("sequence",0))
        assert response.is_success,response.text
        return response.json()["job"]
    for _ in range(4):
        tap("forward")
    first=tap("corner")["edges"]
    tap("right")
    if not simple:
        tap("align")
    # An immediate rejection leaves the previously recorded corner and pending turn intact.
    outcome.update(reason="range",drive_ms=0,distance_mm=0)
    rejected=tap("forward")
    assert rejected["active"] and rejected["edges"]==first and rejected["edge_ms"]==0
    assert rejected["phase"]==("turn" if simple else "edge")
    assert rejected["forward_recovery"]=="range" and rejected["id"]==job_id
    calls=len(moves)
    for seq,sonar,age,mm,expected in [(3,"OK",10,500,"range"),(4,"NO_ECHO",10,0,"range"),
            (5,"OK",351,500,"range"),(6,"OK",20,149,"near"),(7,"OK",20,150,"near")]:
        ctrl.state.update(sonar_sequence=seq,ultrasonic_state=sonar,sample_age_ms=age,distance_mm=mm)
        assert tap("forward")["forward_recovery"]==expected
    assert len(moves)==calls
    ctrl.state.update(sonar_sequence=8,distance_mm=151)
    assert status()["forward_recovery"]=="ready" and len(moves)==calls
    # The next click moves part of a step before the board brakes again.
    outcome.update(drive_ms=273)
    seq=status()["sequence"]
    partial=click("forward",seq).json()["job"]
    assert partial["edge_ms"]==273 and partial["edges"]==first and partial["active"]
    assert click("forward",seq).status_code==409 and len(moves)==calls+1
    assert partial["turns_ms"]==[800]
    ctrl.state.update(sonar_sequence=9,distance_mm=420)
    # A live close return during the resumed step still stops it at 15 cm.
    outcome.update(reason="near",drive_ms=115,distance_mm=150)
    near=tap("forward")
    assert near["edge_ms"]==388 and near["forward_recovery"]=="near"
    ctrl.state.update(sonar_sequence=10,distance_mm=470)
    outcome.update(reason="ok",drive_ms=800,distance_mm=470)
    for _ in range(4):
        resumed=tap("forward")
    assert resumed.get("forward_recovery") is None
    assert resumed["edge_ms"]==3588 and resumed["edges"]==first
    edge=tap("corner")["edges"][1]
    assert edge["drive_ms"]==3588
    fit=service.status()["saved"]["fit"]
    assert edge["cm"]==pytest.approx(sum(displacement(fit,t) for t in (273,115,800,800,800,800)))
    if simple:
        draft=manager.table_data("desk-1")["surface"]["corner_draft"]
        assert draft["edges"][1]["steps_ms"]==[273,115,800,800,800,800]
    service.cancel("test finished")


def test_plan_reuses_measured_settings_without_form(taught):
    service, measured = mapped(taught)
    plan = service.plan("desk-1")["plan"]
    assert plan["profile_source"]=="measured"
    assert plan["points"]==measured["points"] and plan["offset_cm"]==measured["offset_cm"]


def test_ble_board_packet_and_stale_token():
    async def run():
        ctrl=BleSerialController({})
        ctrl.snapshot=lambda: {"online":True,"timed":1}
        async def write(char,guard,payload):
            f=[b-128 for b in payload[1:-1]]; token=(f[1]<<12)+(f[2]<<6)+f[3]
            assert payload[0]==254 and payload[-1]==255 and f[0]==4 and f[4]*64+f[5]==2000 and guard()
            ctrl._line(f"D {token+1} 0 910 88")
            for ms,mm in sample_report()["samples"]: ctrl._line(f"S {token} {ms} {mm}")
            ctrl._line(f"D {token} 0 2000 205")
        ctrl._write=write
        r=await ctrl._timed("calibrate",2000,lambda:True)
        assert r["drive_ms"]==2000 and len(r["samples"])==11 and r["distance_mm"]==205
    asyncio.run(run())

