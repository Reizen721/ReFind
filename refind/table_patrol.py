"""Independent camera/AI sampling and time-based differential drive for a taught table."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
import math
from threading import Condition, Event, Thread
from time import monotonic
from uuid import uuid4

import cv2

from .table_geometry import clear, displacement, duration_for_distance, route
from .table_localization import locate, visible_anchor
from .vision import find_target


class Unreachable(Exception):
    """The current route cannot progress inside its taught inset."""


class NewObstacle(Exception):
    """A sonar stop interrupted the current planned leg."""


class Patrol:
    def __init__(self, service, job, saved, plan, target, reference):
        self.service, self.job, self.engine = service, job, service.engine
        self.rect, self.fit, self.plan = saved["rectangle"], saved["fit"], plan
        self.floor = saved.get("floor_camera")
        self.after_drive = self.pose_stamp = 0.
        self.body_pad = self.rect["inset_cm"]+max(7.65,plan["clearance_cm"])+self.rect.get("size_reserve_cm",0)
        self.bounds = dict(self.rect, inset_cm=self.body_pad+1.) if plan.get("legs") else self.rect
        self.target, self.reference = target, reference
        inset = self.rect["inset_cm"]
        self.x,self.y = plan.get("vertices",[[inset,inset]])[0]
        self.heading = 0.
        self.track = [] if self.floor else [[self.x, self.y]]
        self.obstacles = []
        self.shadows = []
        self.cv, self.end_sampling = Condition(), Event()
        self.results = deque(maxlen=256)
        self.pending = self.sent = self.errors = 0
        self.last_frame = self.last_reply = 0.
        self.capacity = max(4, min(32, math.ceil(self.engine.s["model_timeout"]/2)+4))
        self.pool = ThreadPoolExecutor(self.capacity, thread_name_prefix="table-vision")
        self.covered, self.missed = [], []
        self.started = monotonic()
        self.after_drive = self.started
        self.update(sent=0, covered=[], missed=[], total=len(plan["points"]),
                    pose=None if self.floor else [self.x, self.y, 0], phase="waiting_camera", obstacles=[])

    def update(self, **values):
        self.service.update(self.job, **values)

    def _analyze(self, frame_id, stamp, frame):
        verdict = None
        try:
            if self.job.stop.is_set():
                return
            verdict = find_target(frame, self.target, self.reference, self.engine.s)
            if verdict["status"] == "visible":
                if self.service.finish(self.job, "found", verdict["reason"], True):
                    with self.engine.cv:
                        self.engine.found_until = monotonic()+4
                    name = uuid4().hex + ".jpg"
                    ok = cv2.imwrite(str(self.service.m.images / name), frame)
                    with self.service.lock:
                        self.job.data.update(found_frame=frame_id, recognition=verdict,
                                             found_image="/media/teach/" + name if ok else None)
            else:
                self.update(last_result=verdict["status"], last_reason=verdict["reason"], last_result_frame=frame_id)
        except Exception as exc:
            with self.cv:
                self.errors += 1
            self.update(ai_errors=self.errors, last_model_error=str(exc)[:240])
        finally:
            with self.cv:
                self.pending -= 1
                if verdict:
                    self.last_reply = monotonic()
                    self.results.append((frame_id, stamp, verdict["status"]))
                self.cv.notify_all()

    def _sample(self):
        last_id = -1
        try:
            while not self.job.stop.is_set() and not self.end_sampling.is_set():
                with self.engine.cv:
                    self.engine.cv.wait_for(lambda: self.engine.frame_id != last_id and self.engine.latest is not None
                                            or self.end_sampling.is_set() or self.job.stop.is_set(), .3)
                    if self.end_sampling.is_set() or self.job.stop.is_set():
                        return
                    frame_id, stamp = self.engine.frame_id, self.engine.last_frame
                    if frame_id == last_id or self.engine.latest is None:
                        continue
                    last_id = frame_id
                    if stamp < self.started:
                        continue
                    frame = self.engine.latest.copy()
                with self.cv:
                    if self.pending >= self.capacity:
                        raise ValueError("视觉请求积压，当前全桌任务已中止，请检查模型服务后从原点重试")
                    self.pending += 1
                    self.sent += 1
                    self.last_frame = stamp
                    self.cv.notify_all()
                self.pool.submit(self._analyze, frame_id, stamp, frame)
                self.update(sent=self.sent, last_frame=frame_id)
        except Exception as exc:
            self.service.finish(self.job, "error", str(exc), True)

    def _check(self):
        if not self.job.allowed():
            raise ValueError("任务结束或蓝牙已重连")

    def _wait_vision(self):
        while True:
            self._check()
            now = monotonic()
            with self.cv:
                if self.last_frame and now-self.last_frame <= 4.5 and self.last_reply and now-self.last_reply < self.engine.s["model_timeout"]+5:
                    return
                self.cv.wait(.3)
            self.update(phase="waiting_camera", detail="停车等待新画面和模型回执")

    def _turn(self, angle):
        if self.floor:
            quarter = self.rect["quarter_ms"]
            for _ in range(18):
                self._wait_vision()
                self._localize()
                delta = (angle-self.heading+180)%360-180
                if abs(delta) <= max(3., 30*90/quarter):
                    return
                toward = self.rect["turn"]
                kind = toward if delta>0 else ("left" if toward=="right" else "right")
                arc = math.copysign(min(abs(delta),45),delta)
                if not visible_anchor(self.floor,self.rect,self.x,self.y,self.heading+arc):
                    raise Unreachable("转向后的朝向看不到地图标记")
                ms = max(50, min(650, round(abs(arc)*quarter/90)))
                self.update(phase="turning",detail="按定位标记校正车头")
                r = self.job.drive(kind,ms)
                self.after_drive = monotonic()
                if r["reason"] != "ok":
                    raise ValueError("板端未完成转向")
            raise ValueError("转向后车头未能对准，请检查标记和轮子")
        delta = (angle-self.heading+180) % 360-180
        quarter = self.rect["quarter_ms"]
        quantum = 50*90/quarter
        if abs(delta) < quantum/2:
            return
        kind=self.rect["turn"] if delta>=0 else ("left" if self.rect["turn"]=="right" else "right")
        remaining = abs(delta)*quarter/90
        while remaining >= 25:
            self._wait_vision()
            ms = max(50, min(2000, round(remaining-10)))
            self.update(phase="turning", detail="按本桌实测直角用时转向")
            result = self.job.drive(kind, ms)
            actual = result["drive_ms"]
            if result["reason"] != "ok" or actual < 25:
                raise ValueError("未收到有效转向回执")
            self.heading = (self.heading+math.copysign(actual*90/quarter,delta)) % 360
            remaining -= actual
            self._pose()

    def _pose(self):
        if not self.track or self.track[-1] != [self.x, self.y]:
            self.track.append([self.x, self.y])
            if len(self.track) > 1600:
                self.track = self.track[::2] + [self.track[-1]]
        self.update(pose=[self.x, self.y, self.heading], track=self.track.copy())

    def _localize(self):
        if not self.floor:
            return
        last_checked = 0.
        while True:
            self._check()
            frame = None
            with self.engine.cv:
                stamp = self.engine.last_frame
                if (self.engine.latest is None or stamp <= max(self.after_drive,last_checked)
                        or monotonic()-stamp > 2.5):
                    self.engine.cv.wait(.2)
                else:
                    frame = self.engine.latest.copy()
            if frame is None:
                self.update(phase="localizing", detail="停车等待新定位画面")
                continue
            last_checked = stamp
            try:
                pose = locate(frame,self.floor,self.rect,self.engine.s)
            except ValueError as exc:
                self.update(phase="localizing",detail=str(exc))
                continue
            if monotonic()-stamp > 2.5:
                continue
            self.x,self.y,self.heading = pose["x"],pose["y"],pose["heading"]
            self.pose_stamp = stamp
            self._pose()
            self.update(marker_ids=pose["markers"])
            if not self._inside(self.x,self.y, self.body_pad+1.):
                raise ValueError("实测车轴已到达边界缓冲区，已停车；请向内移车后重新开始")
            return

    def _inside(self,x,y,pad):
        return pad <= x <= self.rect["length_cm"]-pad and pad <= y <= self.rect["width_cm"]-pad

    def _travel(self, dest):
        dist = math.dist((self.x,self.y), dest)
        self._turn(math.degrees(math.atan2(dest[1]-self.y, dest[0]-self.x)))
        self._wait_vision()
        # Bound even the last extra servo cycle before requesting the board move.
        self._localize()
        dx, dy = math.cos(math.radians(self.heading)), math.sin(math.radians(self.heading))
        dist = math.dist((self.x,self.y), dest)
        pad = self.bounds["inset_cm"]
        max_dist = dist + .1
        for pos, axis, upper in ((self.x,dx,self.rect["length_cm"]-pad),(self.y,dy,self.rect["width_cm"]-pad)):
            if abs(axis) > 1e-6:
                max_dist = min(max_dist, ((upper-pos) if axis > 0 else (pad-pos))/axis)
        ms = min(2000, duration_for_distance(self.fit, max_dist)-24)
        if self.plan.get("legs"):
            # Include a speed reserve, one extra servo frame and yaw error.
            vmax = max([self.fit["speed_cm_s"],*self.fit.get("interval_cm_s",[])])*1.3
            if self.floor:
                ms = min(ms,650)
            while ms >= 50:
                span = (ms+24)/1000*vmax
                if ((not self.floor or visible_anchor(self.floor,self.rect,self.x+dx*displacement(self.fit,ms),self.y+dy*displacement(self.fit,ms),self.heading))
                    and all(self._inside(self.x+span*math.cos(a),self.y+span*math.sin(a),pad+.02*span)
                       and clear((self.x,self.y),(self.x+span*math.cos(a),self.y+span*math.sin(a)),self.obstacles)
                       for a in (math.radians(self.heading+error) for error in (-8,0,8)))):
                    break
                ms -= 25
        if ms < 50 or displacement(self.fit, ms) < .02:
            raise Unreachable("估计轨迹将越过内缩线")
        forecast = displacement(self.fit, ms+24)
        if not clear((self.x,self.y),(self.x+dx*forecast,self.y+dy*forecast),self.obstacles):
            return "blocked"
        self.update(phase="detour" if self.obstacles else "driving", detail="按板端实测时间行驶")
        result = self.job.drive("forward", ms)
        actual = displacement(self.fit, result["drive_ms"])
        if self.floor:
            self.after_drive = monotonic()
            self._localize()
            dx,dy=math.cos(math.radians(self.heading)),math.sin(math.radians(self.heading))
        else:
            self.x += actual*dx
            self.y += actual*dy
            self._pose()
        if result["reason"] == "near":
            front = self.plan["offset_cm"]+result["distance_mm"]/10
            if result["distance_mm"] <= 0:
                raise ValueError("障碍停车缺少有效距离")
            # Reserve room beyond the first visible surface as well as space for
            # the robot. Further returns expand an obstacle of unknown extent.
            radius = self.plan["clearance_cm"]
            center = (self.x+(front+radius)*dx,self.y+(front+radius)*dy)
            if all(math.dist(center,o[:2])>max(1.,radius*.35) for o in self.obstacles):
                self.obstacles.append((*center,2*radius))
                self.shadows.append((center, (dx,dy), radius))
            else:
                return "blocked"
            self.update(obstacles=list(self.obstacles), phase="detour", detail="已记录障碍，重新规划至原观察点")
            return "near"
        if result["reason"] != "ok" or actual < .02:
            raise ValueError("板端无法继续前进：" + result["reason"])
        return "ok"

    def _reach(self, point, *, interrupt_on_near=False):
        dest = (point["x"],point["y"])
        tolerance = max(.85 if self.floor else .32, .055*self.fit["speed_cm_s"])
        last_distance, stalls = None, 0
        for _ in range(300):
            self._check()
            if math.dist((self.x,self.y),dest) <= tolerance:
                try:
                    self._turn(point["heading"])
                except Unreachable:
                    return False
                return True
            # Leave steering room around a sonar exclusion disk. A tangent
            # from the ideal planner may be impossible with quantized turns.
            origin = (self.x,self.y)
            steering = [(x,y,max(r,min(r+1.5,math.dist(origin,(x,y))-.02,
                                        math.dist(dest,(x,y))-.02))) for x,y,r in self.obstacles]
            path = route(origin,dest,self.bounds,steering)
            if not path or len(self.obstacles) > 64:
                return False
            next_pos = next((p for p in path if math.dist(p,(self.x,self.y)) > tolerance), None)
            try:
                if not next_pos:
                    return False
                result = self._travel(next_pos)
                if result=="near" and interrupt_on_near:
                    raise NewObstacle()
                if result=="blocked":
                    return False
                if self.floor:
                    current = math.dist((self.x,self.y),dest)
                    stalls = stalls+1 if last_distance is not None and abs(current-last_distance)<.18 else 0
                    if stalls >= 3:
                        return False
                    last_distance = current
            except Unreachable:
                return False
        return False

    def _covers(self, cell, position=None):
        px,py,heading = position or (self.x,self.y,self.heading)
        cos,sin = math.cos(math.radians(heading)),math.sin(math.radians(heading))
        angles, depths = [], []
        for x in (cell[0],cell[2]):
            for y in (cell[1],cell[3]):
                dx,dy = x-px,y-py
                depth,side = dx*cos+dy*sin,-dx*sin+dy*cos
                angles.append(math.atan2(side,depth))
                depths.append(depth)
                if not self.plan["near_cm"]-1e-6 <= depth <= self.plan["far_cm"]+1e-6 or abs(side) > self.plan["swath_cm"]/2+1e-6:
                    return False
        for x,y,inflated in self.obstacles:
            radius = inflated-self.plan["clearance_cm"]
            dx,dy=x-px,y-py
            z,lateral=dx*cos+dy*sin,-dx*sin+dy*cos
            if z+radius <= 0 or z-radius > max(depths):
                continue
            angle=math.atan2(lateral,z)
            spread=math.asin(min(1, radius/max(.001, math.hypot(dx,dy))))
            if angle+spread >= min(angles) and angle-spread <= max(angles):
                return False
        return True

    def _inspect_shadows(self, start):
        while start < min(len(self.shadows),64):
            (x,y),(dx,dy),radius = self.shadows[start]
            start += 1
            # Inspect a patch just beyond the back surface, looking back
            # from the far half of the obstacle. This is separate from route clearance.
            tx,ty=x+(radius+2)*dx,y+(radius+2)*dy
            if not self._inside(tx,ty,self.rect["inset_cm"]):
                continue
            cell=[tx-.5,ty-.5,tx+.5,ty+.5]
            pad=self.bounds["inset_cm"]
            options=[]
            for offset in (0,45,-45,80,-80):
                a=math.atan2(dy,dx)+math.radians(offset)
                for fraction in (.5,.25,.75):
                    dist=self.plan["near_cm"]+fraction*(self.plan["far_cm"]-self.plan["near_cm"])
                    px,py=tx+dist*math.cos(a),ty+dist*math.sin(a)
                    heading=(math.degrees(a)+180)%360
                    if self._inside(px,py,pad) and self._covers(cell,(px,py,heading)):
                        options.append((math.dist((px,py),(self.x,self.y)),px,py,heading))
            verified=False
            for _,px,py,heading in sorted(options):
                self.update(phase="shadow",detail="绕至障碍侧后方，重新拍摄被遮住的区域")
                if self._reach(dict(x=px,y=py,heading=heading)) and self._covers(cell) and self._inspect():
                    verified=True
                    break
            self.shadow_results.append(dict(obstacle=start,point=[tx,ty],observed=verified))
            self.update(shadows=list(self.shadow_results))
        return start

    def _inspect(self):
        with self.engine.cv:
            arrival = monotonic()
            arrival_frame = self.engine.frame_id
        self.update(phase="observing", detail="等待到点后的新照片和 AI 结论")
        while True:
            self._check()
            with self.cv:
                answers = [status for frame_id,stamp,status in self.results
                           if frame_id > arrival_frame and stamp >= arrival]
                if "absent" in answers:
                    return True
                if answers.count("uncertain") >= 3:
                    return False
                self.cv.wait(.3)

    def _walk_leg(self, leg):
        start,end = leg["start"],leg["end"]
        length = math.dist(start,end)
        pieces = max(1,math.ceil(length / 8))
        skipped = False
        resume_at = 0.
        reached = False
        for step in range(1,pieces+1):
            ratio = step/pieces
            if ratio < resume_at:
                continue
            x = start[0]+(end[0]-start[0])*ratio
            y = start[1]+(end[1]-start[1])*ratio
            waypoint = dict(x=x,y=y,heading=leg["heading"])
            while True:
                try:
                    reached = self._reach(waypoint,interrupt_on_near=True)
                    break
                except NewObstacle:
                    self.shadow_index = self._inspect_shadows(self.shadow_index)
                    self.update(phase="rejoining",detail="回到当前蛇形路线的下一处可达位置")
                    along=((self.x-start[0])*(end[0]-start[0])+(self.y-start[1])*(end[1]-start[1]))/length**2
                    resume_at=min(1.,max(ratio,along))
                    if resume_at>ratio:
                        reached=False
                        break
            if not reached:
                skipped = True
        # A diverted or blocked stretch is reported, even if its endpoint was reached.
        observed = self._inspect() if reached else False
        return observed and not skipped
    def run(self):
        sampling = Thread(target=self._sample, daemon=True)
        sampling.start()
        try:
            self._localize()
            if self.floor and not self._inside(self.x,self.y,self.bounds["inset_cm"]):
                raise ValueError("请将小车移入图中虚线内再开始，需给轮组和转身留出空间")
            self.shadow_results = []
            self.shadow_index = 0
            first = self.plan["vertices"][0]
            if self.floor and not self._reach(dict(x=first[0],y=first[1],heading=0)):
                raise ValueError("无法在边界内抵达蛇形路线起点")
            for index,leg in enumerate(self.plan["legs"]):
                self.update(checkpoint=index+1,row=leg["row"],segment=leg["kind"])
                verified = self._walk_leg(leg)
                (self.covered if verified else self.missed).append(index)
                self.update(covered=self.covered.copy(), missed=self.missed.copy())
            self.update(phase="finishing", detail="路线已走完，等待已发送画面的最后回执")
            self.end_sampling.set()
            sampling.join()
            with self.cv:
                self.cv.wait_for(lambda: not self.pending or self.job.stop.is_set(), self.engine.s["model_timeout"]+5)
                pending = self.pending
            if pending:
                raise ValueError("仍有画面缺少识别回执，覆盖未确认")
            partial = self.missed or self.errors or any(not s["observed"] for s in self.shadow_results)
            self.service.finish(self.job,"partial" if partial else "complete",
                                "本轮结束，存在不可达、被遮挡或识别未确认的区域" if partial else "计划区域和已发现障碍背面均已观察，未找到目标")
        except Exception as exc:
            self.service.finish(self.job, "error", str(exc), True)
        finally:
            self.end_sampling.set()
            sampling.join(timeout=1)
            self.pool.shutdown(wait=False, cancel_futures=True)
