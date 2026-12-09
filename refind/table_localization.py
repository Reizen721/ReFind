"""Onboard ground-plane localization. All printed geometry is in cm."""
import math

import cv2
import numpy as np


DICT = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)
CAL_CENTERS = {40: (24., -5.), 41: (24., 5.), 42: (12., -5.), 43: (12., 5.)}
MARKER_CM = 4.
# Map marker coordinates are fractions of the rectangle traced by the axle.
ANCHORS = ((0,0), (1,0), (1,1), (0,1), (.5,0), (1,.5), (.5,1), (0,.5), (.5,.5))
ANCHORS += tuple((x/4,y/4) for y in range(5) for x in range(5) if (x/4,y/4) not in ANCHORS)


def corners(forward, right, size=MARKER_CM):
    half = size/2
    return np.array([(forward+half,right-half),(forward+half,right+half),
                     (forward-half,right+half),(forward-half,right-half)], np.float32)


def detect(frame):
    corners_px, ids, _ = cv2.aruco.ArucoDetector(DICT).detectMarkers(frame)
    marks = {}
    for quad, marker in zip(corners_px, ids.ravel() if ids is not None else []):
        if marker in marks:
            raise ValueError("画面内出现重复编号的定位标记")
        marks[int(marker)] = quad.reshape(4,2)
    return marks


def camera_signature(settings, frame):
    return [*frame.shape[:2], settings.get("camera_rotation",0), bool(settings.get("camera_mirror"))]


def calibrate_floor(frame, settings):
    if settings.get("camera_mirror"):
        raise ValueError("请以正向、未镜像的车载画面标定")
    marks = detect(frame)
    if not CAL_CENTERS.keys() <= marks.keys():
        raise ValueError("请对齐标定页的车轴线和车头箭头，使四个标记完整可见")
    pixels = np.concatenate([marks[i] for i in CAL_CENTERS])
    ground = np.concatenate([corners(*p) for p in CAL_CENTERS.values()])
    h, _ = cv2.findHomography(pixels, ground, 0)
    if h is None or not np.isfinite(h).all():
        raise ValueError("标定点无法确定桌面平面")
    recovered = cv2.perspectiveTransform(pixels[None],h)[0]
    error = np.linalg.norm(recovered-ground, axis=1)
    if not np.isfinite(error).all() or max(error) > .45:
        raise ValueError("标定重投影误差过大，请展平纸张、对焦后重试")
    return dict(h=h.tolist(), camera=camera_signature(settings,frame), error_cm=float(max(error)))


def locate(frame, calibration, rect, settings):
    if camera_signature(settings,frame) != calibration["camera"]:
        raise ValueError("摄像头方向或分辨率已改变，请重新标定")
    marks = detect(frame)
    h = np.asarray(calibration["h"])
    pad = rect["inset_cm"]
    side = 1 if rect["turn"] == "right" else -1
    local, world, used = [], [], []
    for i, (fx,fy) in enumerate(ANCHORS):
        if i not in marks:
            continue
        quad = cv2.perspectiveTransform(marks[i][None],h)[0]
        # Limit extrapolation beyond the reference sheet, reject non-planar,
        # poorly resolved or falsely decoded quads by their physical geometry.
        if (not np.isfinite(quad).all() or quad[:,0].min() < 4 or quad[:,0].max() > 45
                or max(abs(quad[:,1])) > 22 or np.min(np.linalg.norm(marks[i]-np.roll(marks[i],1,axis=0),axis=1)) < 7):
            continue
        ref = corners(pad+fx*(rect["length_cm"]-2*pad), 0)
        ref[:,1] = pad+fy*(rect["width_cm"]-2*pad)+side*ref[:,1]
        local.extend(quad); world.extend(ref); used.append(i)
    if not used:
        raise ValueError("未看到可定位的桌面标记，当前保持停车")
    # A rigid transform (no free scale or reflection) maps forward/right
    # coordinates into the map's signed coordinate system.
    a, b = np.array(local), np.array(world)
    a[:,1] *= side
    ac, bc = a.mean(axis=0), b.mean(axis=0)
    u, _, vt = np.linalg.svd((a-ac).T @ (b-bc))
    rotation = u @ vt
    origin = bc-ac @ rotation
    residual = np.linalg.norm(a @ rotation+origin-b, axis=1)
    if np.linalg.det(rotation) < 0 or max(residual) > .6:
        raise ValueError("定位标记的位置、朝向或打印比例不一致，当前保持停车")
    angle = math.degrees(math.atan2(rotation[0,1],rotation[0,0])) % 360
    return dict(x=float(origin[0]), y=float(origin[1]), heading=angle, markers=used,
                residual_cm=float(max(residual)))


def visible_anchor(calibration,rect,x,y,heading):
    """Check whether the next pose is expected to have a full tag in frame."""
    inverse = np.linalg.inv(np.asarray(calibration["h"]))
    height,width = calibration["camera"][:2]
    a=math.radians(heading)
    c,s=math.cos(a),math.sin(a)
    sign=1 if rect["turn"]=="right" else -1
    pad=rect["inset_cm"]
    for fx,fy in ANCHORS:
        q = corners(pad+fx*(rect["length_cm"]-2*pad),0)
        q[:,1] = pad+fy*(rect["width_cm"]-2*pad)+sign*q[:,1]
        dx,dy=q[:,0]-x,q[:,1]-y
        ground=np.column_stack((c*dx+s*dy,sign*(-s*dx+c*dy))).astype(np.float32)
        if ground[:,0].min()<4 or ground[:,0].max()>45 or max(abs(ground[:,1]))>22:
            continue
        px=cv2.perspectiveTransform(ground[None],inverse)[0]
        if ((px[:,0]>3)&(px[:,0]<width-3)&(px[:,1]>3)&(px[:,1]<height-3)).all():
            return True
    return False


def marker_sheet(rect=None):
    def tag(i,x,y):
        bits=cv2.aruco.generateImageMarker(DICT,i,6)
        blocks="".join(f'<rect x="{col}" y="{row}" width="1" height="1"/>' for row,col in zip(*np.where(bits==0)))
        return f'<g transform="translate({x-20} {y-20}) scale({40/6})" shape-rendering="crispEdges">{blocks}</g>'
    def label(x,y,title):
        return f'<text x="{x}" y="{y}" text-anchor="middle" font-size="4">{title}</text>'
    def sheet(content):
        return '<svg xmlns="http://www.w3.org/2000/svg" width="210mm" height="297mm" viewBox="0 0 210 297">'+content+'</svg>'
    first = ''.join(tag(i,105+10*y,280-10*x) for i,(x,y) in CAL_CENTERS.items())
    first += '<path d="M55 280h100 M105 280v-32 m-4 5 4-5 4 5" fill="none" stroke="black"/>'
    first += label(105,289,"车轴中心对线，箭头朝车头 · A4 原大打印，横线应为 10 cm")
    names = ("起点","第二角","第三角","第四角","第一边中点","第二边中点","第三边中点","第四边中点","地图中心")
    pages = []
    for start in range(0,len(ANCHORS),9):
        tiles = []
        for i in range(start,min(start+9,len(ANCHORS))):
            x,y = 40+65*(i%3),44+90*((i%9)//3)
            fx,fy=ANCHORS[i]
            title=names[i] if i<len(names) else f'{fx:g} 长 / {fy:g} 宽'
            tiles.append(tag(i,x,y)+label(x,y+26,f'{i} · {title} · ↑ 沿第一边'))
            if rect:
                pad=rect["inset_cm"]
                tiles.append(label(x,y+33,f'距起点 {fx*(rect["length_cm"]-2*pad):.1f} / {fy*(rect["width_cm"]-2*pad):.1f} cm'))
        pages.append(sheet(''.join(tiles)))
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>ReFind 桌面定位纸</title>'
            '<style>@page{size:A4;margin:0}body{margin:0;font-family:sans-serif}svg{display:block;break-after:page}'
            'svg:last-child{break-after:auto}</style>'+sheet(first)+''.join(pages)+'</html>')
