"""Fixed-camera acquisition and motion gating. The synthetic source contains no live data."""

import math
import os
import socket
import threading
import time
from email.parser import BytesHeaderParser
from http.client import HTTPException, HTTPConnection
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener, HTTPHandler

import cv2
import numpy as np


class SourceError(RuntimeError):
    """A frame could not be acquired from this source."""


def _close_http_response(response):
    if response is None:
        return
    # Interrupt an in-flight read before closing its BufferedReader. This
    # prevents camera reception from continuing during the drive phase.
    connection = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
    if connection is not None:
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        response.close()
    except (OSError, ValueError):
        pass


class BoundHTTPHandler(HTTPHandler):
    def __init__(self, address):
        super().__init__()
        self.address = address

    def http_open(self, request):
        return self.do_open(partial(HTTPConnection, source_address=(self.address, 0)), request)


class _LatestFrame:
    """One producer and one consumer, with no queue of superseded frames."""

    def __init__(self, name):
        self.name = name
        self.stop = threading.Event()
        self.condition = threading.Condition()
        self.value = None
        self.sequence = self.consumed = 0
        self.last_at = 0.0
        self.error = ""

    def publish(self, value):
        with self.condition:
            self.value = value
            self.sequence += 1
            self.last_at = time.monotonic()
            self.error = ""
            self.condition.notify_all()

    def fail(self, error, *, discard=False):
        with self.condition:
            if discard:
                self.value = None
            self.error = str(error)
            self.condition.notify_all()

    def read(self, timeout, waiting, *, fail_fast=False):
        with self.condition:
            deadline = time.monotonic() + timeout
            while not self.stop.is_set():
                now = time.monotonic()
                if (self.value is not None and self.sequence != self.consumed
                        and now - self.last_at < timeout):
                    self.consumed = self.sequence
                    return self.value
                remaining = deadline - now
                if remaining <= 0 or (fail_fast and self.error):
                    raise SourceError(self.error or waiting)
                self.condition.wait(remaining)
        raise SourceError(f"{self.name}已关闭")

    def close(self):
        self.stop.set()
        with self.condition:
            self.condition.notify_all()


class HttpSource:
    def __init__(self, settings):
        self.url = settings.get("snapshot_url", "")
        self.mirror = settings.get("camera_mirror", False)
        self.rotation = settings.get("camera_rotation", 0)
        if type(self.rotation) is not int or self.rotation not in (0, 180):
            raise SourceError("HTTP 相机旋转角度须为 0 或 180 度")
        self.timeout = float(settings.get("camera_timeout", 3))
        self.limit = 6 * 1024 * 1024
        # The configured ESP32 is on the LAN; do not route its images through a proxy.
        handlers = [ProxyHandler({})]
        if settings.get("camera_bind_ip"):
            handlers.append(BoundHTTPHandler(settings["camera_bind_ip"]))
        self.client = build_opener(*handlers)
        self.lock = threading.Lock()
        self.stream = None
        self.closed = False
        self.paused = False
        self.response = None

    def _open(self):
        with self.lock:
            if self.closed or self.paused:
                raise SourceError("HTTP 相机已关闭或暂停")
        if urlsplit(self.url).scheme not in {"http", "https"}:
            raise SourceError("请配置 ESP32 的 HTTP 快照地址")
        request = Request(self.url, headers={
            "Accept": "image/jpeg,image/png,multipart/x-mixed-replace", "Cache-Control": "no-cache",
        })
        try:
            response = self.client.open(request, timeout=self.timeout)
            with self.lock:
                if self.closed or self.paused:
                    _close_http_response(response)
                    raise SourceError("HTTP 相机已关闭或暂停")
                self.response = response
            return response
        except (OSError, ValueError, HTTPException) as exc:
            raise SourceError("ESP32 快照请求失败，请检查相机地址与局域网连接") from exc

    def read(self):
        with self.lock:
            if self.closed:
                raise SourceError("HTTP 相机已关闭")
            if self.paused:
                raise SourceError("HTTP 相机已暂停接收")
            stream = self.stream
        if stream is None:
            deadline = time.monotonic() + self.timeout
            response = self._open()
            if response.headers.get_content_type() == "multipart/x-mixed-replace":
                with self.lock:
                    if self.closed or self.paused:
                        response.close()
                        raise SourceError("HTTP 相机已关闭")
                    stream = self.stream = _MjpegFeed(self._open, response, self.timeout, self.limit)
            else:
                try:
                    with response:
                        data = self._still(response, deadline)
                except (OSError, ValueError, HTTPException) as exc:
                    raise SourceError("ESP32 快照读取失败，请检查相机地址与局域网连接") from exc
        if stream is not None:
            data = stream.read()
        if not 0 < len(data) <= self.limit:
            raise SourceError("快照为空或超过 6 MiB")
        if data.startswith(b"\xff\xd8") and not data.rstrip(b"\r\n").endswith(b"\xff\xd9"):
            raise SourceError("JPEG 帧不完整，请重新采集")
        frame = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if frame is None:
            raise SourceError("快照无法解码，请让采集端输出 JPEG 或 PNG")
        if self.rotation == 180:
            frame = cv2.rotate(frame, cv2.ROTATE_180)
        return cv2.flip(frame, 1) if self.mirror else frame

    def _still(self, response, deadline):
        data = bytearray()
        while len(data) <= self.limit:
            if self.closed or self.paused:
                raise SourceError("HTTP 相机已关闭")
            if time.monotonic() >= deadline:
                raise SourceError("ESP32 快照接收超时")
            chunk = response.read1(min(32768, self.limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        return data

    def close(self):
        with self.lock:
            self.closed = True
        self.pause(require_stopped=False)

    def pause(self, *, require_stopped=True):
        with self.lock:
            self.paused = True
            stream = self.stream
            self.stream = None
            response = self.response
            self.response = None
        _close_http_response(response)
        if stream is not None:
            stream.close()
            if require_stopped and stream.thread.is_alive():
                raise SourceError("尚未关闭旧视频连接，禁止开始持续前进")

    def resume(self):
        with self.lock:
            if not self.closed:
                self.paused = False


class _MjpegReader:
    """Own the unread bytes of one bounded multipart HTTP response."""

    def __init__(self, response, limit):
        boundary = response.headers.get_param("boundary")
        if not isinstance(boundary, str) or not 0 < len(boundary) <= 128 or not boundary.isascii():
            raise SourceError("MJPEG 流缺少有效的 MIME 边界")
        self.response = response
        self.delimiter = b"--" + boundary.encode("ascii")
        self.data = bytearray()
        self.limit = limit

    def frame(self, deadline):
        data = self.data
        def receive(budget):
            if budget <= 0:
                raise SourceError("MJPEG 单帧或消息头超出大小限制")
            if time.monotonic() >= deadline:
                raise SourceError("MJPEG 帧接收超时")
            chunk = self.response.read1(min(32768, budget))
            if not chunk:
                raise SourceError("MJPEG 在一帧结束前断开")
            data.extend(chunk)
            if time.monotonic() >= deadline:
                raise SourceError("MJPEG 帧接收超时")

        header_limit = 8192
        part_start = self.delimiter + b"\r\n"
        while part_start not in data:
            receive(header_limit - len(data))
        del data[:data.index(part_start) + len(part_start)]
        while b"\r\n\r\n" not in data:
            receive(header_limit - len(data))
        end = data.index(b"\r\n\r\n")
        headers = BytesHeaderParser().parsebytes(bytes(data[:end]))
        if headers.get_content_type() not in ("image/jpeg", "image/jpg"):
            raise SourceError("MJPEG 帧未声明 JPEG 图像格式")
        del data[:end+4]
        length = headers.get("Content-Length")
        if length is not None:
            if not length.isascii() or not length.isdigit() or len(length) > 8 or not 0 < int(length) <= self.limit:
                raise SourceError("MJPEG 帧长度无效或超过 6 MiB")
            size = int(length)
            while len(data) < size:
                receive(size - len(data))
            frame = bytes(data[:size])
            del data[:size]
            return frame

        # Some cameras omit Content-Length; framing by MIME boundary also handles JPEG EXIF thumbnails.
        next_part = b"\r\n" + self.delimiter
        search_from = 0
        while True:
            end = data.find(next_part, search_from)
            if end >= 0:
                if end > self.limit:
                    raise SourceError("MJPEG 帧超过 6 MiB")
                frame = bytes(data[:end])
                del data[:end]
                return frame
            search_from = max(0, len(data) - len(next_part) + 1)
            receive(self.limit + len(next_part) - len(data))


class _MjpegFeed:
    """Drain one connection continuously so capture sees the newest available frame."""

    def __init__(self, opener, response, timeout, limit):
        self.open = opener
        self.timeout = timeout
        self.limit = limit
        self.latest = _LatestFrame("MJPEG 相机")
        self.thread = threading.Thread(target=self._produce, args=(response,),
                                       daemon=True, name="refind-mjpeg")
        self.thread.start()

    def _produce(self, response):
        while True:
            try:
                if response is None:
                    response = self.open()
                with response:
                    if response.headers.get_content_type() != "multipart/x-mixed-replace":
                        raise SourceError("MJPEG 重连时未收到视频流")
                    reader = _MjpegReader(response, self.limit)
                    while not self.latest.stop.is_set():
                        frame = reader.frame(time.monotonic() + self.timeout)
                        self.latest.publish(frame)
            except (SourceError, OSError, ValueError, HTTPException) as exc:
                if isinstance(exc, SourceError):
                    self.latest.fail(exc, discard=True)
                else:
                    self.latest.fail("MJPEG 视频流读取失败，正在重连", discard=True)
            response = None
            if self.latest.stop.wait(0.25):
                return

    def read(self):
        return self.latest.read(self.timeout, "等待 MJPEG 相机的新帧", fail_fast=True)

    def close(self):
        self.latest.close()
        self.thread.join(timeout=1)


class UsbSource:
    """One reader owns the driver. Slow consumers skip frames, and never reuse a stale frame."""

    def __init__(self, settings):
        self.index = int(settings.get("usb_index", 0))
        self.timeout = float(settings.get("camera_timeout", 4))
        self.backends = (cv2.CAP_DSHOW, cv2.CAP_MSMF) if os.name == "nt" else (cv2.CAP_ANY,)
        self.latest = _LatestFrame("USB 相机")
        self.thread = None

    def _produce(self):
        attempt = 0
        while not self.latest.stop.is_set():
            cap = None
            try:
                cap = cv2.VideoCapture(self.index, self.backends[attempt % len(self.backends)])
                if not cap.isOpened():
                    raise SourceError("USB 相机打开失败，请检查编号、授权或占用情况")
                while not self.latest.stop.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        raise SourceError("USB 相机采集失败，正在重连")
                    self.latest.publish(frame)
            except (SourceError, cv2.error) as exc:
                self.latest.fail(exc, discard=True)
            finally:
                if cap is not None:
                    cap.release()
            attempt += 1
            self.latest.stop.wait(0.75)

    def read(self):
        with self.latest.condition:
            if self.latest.stop.is_set():
                raise SourceError("USB 相机已关闭")
            if self.thread is None:
                self.thread = threading.Thread(target=self._produce, daemon=True, name="refind-usb")
                self.thread.start()
        return self.latest.read(self.timeout, "USB 相机采集超时，正在等待新帧").copy()

    def close(self):
        self.latest.close()
        if self.thread:
            self.thread.join(timeout=1)


class VideoSource:
    def __init__(self, settings):
        self.path = str(settings.get("video_path", ""))
        self.cap = None
        self.started = None
        self.fps = self.count = 0
        self.index = -1
        self.last = None

    def read(self):
        if self.cap is None:
            if not Path(self.path).is_file():
                raise SourceError("请配置有效的本地回放录像")
            self.cap = cv2.VideoCapture(self.path)
            if not self.cap.isOpened():
                self.close()
                raise SourceError("回放录像打开失败")
            self.fps = self.cap.get(cv2.CAP_PROP_FPS)
            self.count = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT))
            self.started = time.monotonic()
        if self.fps > 0 and self.count > 0:
            next_index = int((time.monotonic() - self.started) * self.fps) % self.count
            if next_index == self.index and self.last is not None:
                return self.last.copy()
            if next_index != self.index + 1:
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, next_index)
            self.index = next_index
        ok, image = self.cap.read()
        if not ok or image is None:
            self.close()
            raise SourceError("录像结束或解码失败，下一次采集将重新打开")
        self.last = image
        return image.copy()

    def close(self):
        if self.cap is not None:
            self.cap.release()
        self.cap = self.last = None
        self.index = -1


class SceneDetector:
    """Compare content only when requested; timed sampling can ignore all visual changes."""

    def __init__(self, settings):
        self.ignore_changes = bool(settings.get("ignore_scene_changes", False))
        self.wait = max(0.0, float(settings.get("stable_s", 0.65)))
        self.pixel_delta = int(settings.get("motion_pixel_delta", 18))
        self.min_fraction = float(settings.get("motion_min_fraction", 0.00045))
        self.clock = time.monotonic
        self.reset()

    def reset(self):
        self.anchor = None
        self.last_changed = 0.0
        self.shape = None

    def update(self, image, calibration):
        if image is None or image.ndim != 3 or image.size == 0:
            raise ValueError("需要有效的 BGR 帧")
        if self.ignore_changes:
            # User-selected timed capture: no pixel, jitter, exposure or shape comparison.
            # Camera availability and source timestamps are still checked by Engine.
            return False, True
        size = (min(320, image.shape[1]), max(1, round(min(320, image.shape[1]) * image.shape[0] / image.shape[1])))
        sample = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
        mask = calibration.get("mask")
        if mask is not None:
            x0, y0, x1, y1 = mask
            w, h = size
            sample[int(y0*h):math.ceil(y1*h), int(x0*w):math.ceil(x1*w)] = 0
        sample = cv2.GaussianBlur(sample, (3, 3), 0)
        changed = self.anchor is None or self.shape != image.shape
        if not changed:
            diff = np.max(cv2.absdiff(sample, self.anchor), axis=2)
            binary = np.uint8(diff >= self.pixel_delta)
            min_pixels = max(6, round(binary.size * self.min_fraction))
            if cv2.countNonZero(binary) >= min_pixels:
                n, _, stats, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
                changed = n > 1 and int(stats[1:, cv2.CC_STAT_AREA].max()) >= min_pixels
        now = self.clock()
        if changed:
            self.anchor = sample
            self.shape = image.shape
            self.last_changed = now
        return bool(changed), now - self.last_changed >= self.wait


_ITEMS = {
    "keys": ("钥匙", ["门钥匙", "钥匙串"], "带橙色小挂牌的两把银色钥匙", 6),
    "glasses": ("眼镜盒", ["装眼镜的盒子", "眼镜收纳盒"], "有绿色扣带的深色硬质眼镜盒", 35),
    "adapter": ("转接头", ["接显示器的那个", "HDMI 转接器"], "银灰色短线转接头，外壳有青色端盖", 88),
    "wallet": ("钱包", ["卡包", "钱夹"], "带蓝色卡片的深棕色钱包", 112),
    "earbuds": ("耳机盒", ["无线耳机", "耳机充电盒"], "白色耳机充电盒，紫色硅胶保护套", 153),
}


def _tag_color(item_id):
    color = np.uint8([[[_ITEMS[item_id][3], 200, 210]]])
    return tuple(int(i) for i in cv2.cvtColor(color, cv2.COLOR_HSV2BGR)[0, 0])


def _object_icon(item_id):
    """Draw an object on an RGBA tile so the same real pixels appear in replay and reference images."""
    tile = np.zeros((88, 134, 4), np.uint8)
    tag = (*_tag_color(item_id), 255)
    ink, steel, bright = (62, 62, 62, 255), (171, 175, 179, 255), (226, 227, 227, 255)
    def rect(a, b, color):
        cv2.rectangle(tile, a, b, color, -1)
    def pill(x, y, w, h, color):
        r = h // 2
        rect((x+r, y), (x+w-r, y+h), color)
        cv2.circle(tile,(x+r,y+r),r,color,-1,cv2.LINE_AA)
        cv2.circle(tile,(x+w-r,y+r),r,color,-1,cv2.LINE_AA)
    if item_id == "keys":
        cv2.ellipse(tile,(49,29),(17,14),-15,0,360,steel,4,cv2.LINE_AA)
        for offset, drop in [(0,0),(20,-6)]:
            cv2.circle(tile,(53+offset,41+drop),9,steel,-1,cv2.LINE_AA)
            rect((49+offset,46+drop),(55+offset,71+drop),steel)
            rect((54+offset,64+drop),(61+offset,69+drop),steel)
        pill(20,24,36,18,tag)
    elif item_id == "glasses":
        pill(12,21,112,48,ink)
        cv2.line(tile,(16,49),(121,49),steel,2,cv2.LINE_AA)
        rect((86,23),(103,66),tag)
    elif item_id == "adapter":
        cv2.line(tile,(15,49),(44,36),ink,6,cv2.LINE_AA)
        rect((9,47),(22,56),steel)
        rect((41,21),(103,58),ink)
        rect((43,21),(96,55),steel)
        rect((92,21),(109,57),tag)
        rect((110,31),(125,47),bright)
    elif item_id == "wallet":
        rect((22,25),(111,67),ink)
        rect((28,18),(96,46),tag)
        rect((22,38),(111,68),(84,87,91,255))
        cv2.line(tile,(26,41),(104,41),steel,1,cv2.LINE_AA)
        cv2.circle(tile,(100,51),3,bright,-1)
    else:
        pill(28,15,81,61,tag)
        pill(33,19,71,52,bright)
        cv2.line(tile,(35,43),(102,43),steel,2,cv2.LINE_AA)
        cv2.circle(tile,(68,54),2,ink,-1)
    return tile


def _paste(canvas, tile, x, y):
    h, w = tile.shape[:2]
    x, y = round(x-w/2), round(y-h/2)
    target = canvas[y:y+h, x:x+w]
    alpha = tile[:, :, 3:4].astype(np.float32) / 255
    target[:] = tile[:, :, :3]*alpha + target*(1-alpha)


def seed_demo(folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    records = []
    for item_id, (name, aliases, description, _) in _ITEMS.items():
        tile = _object_icon(item_id)
        photos = []
        for idx, angle in enumerate((0, -35, 45, 85, -75)):
            canvas = np.full((168, 188, 3), (221, 225, 228), np.uint8)
            _paste(canvas, tile, 94, 84)
            rotate = cv2.getRotationMatrix2D((94, 84), angle, 1)
            canvas = cv2.warpAffine(canvas, rotate, (188, 168), borderMode=cv2.BORDER_REPLICATE)
            path = folder / f"{item_id}-{idx+1}.jpg"
            ok, jpg = cv2.imencode(".jpg", canvas, [cv2.IMWRITE_JPEG_QUALITY, 94])
            if not ok:
                raise SourceError("示例参考图编码失败")
            path.write_bytes(jpg.tobytes())
            photos.append(str(path.resolve()))
        records.append(dict(id=item_id, name=name, aliases=aliases.copy(), description=description, photos=photos))
    return records


class DemoSource:
    width, height = 800, 480
    def __init__(self, settings=None):
        self.lock = threading.Lock()
        self.scene = dict(keys="left", glasses="center", adapter="right", wallet="hidden", earbuds="hidden")
        self.covered = {}
        self.tiles = {k: _object_icon(k) for k in _ITEMS}
        self.background = self._desktop()

    def _desktop(self):
        yy, xx = np.mgrid[:self.height,:self.width]
        light = (7*(1-yy/self.height) + 3*np.cos(xx/self.width*3) + 1.8*np.sin(yy/4)).astype(np.int16)
        canvas = np.uint8(np.clip(np.array([204, 211, 215])+light[:,:,None], 0, 255))
        # A corner of a notebook and a pencil give a fixed visual reference on the work surface.
        page = np.int32([[570,-44],[806,-16],[760,116],[534,70]])
        cv2.fillConvexPoly(canvas,page+(3,5),(166,171,174),cv2.LINE_AA)
        cv2.fillConvexPoly(canvas,page,(229,231,232),cv2.LINE_AA)
        for row in range(7):
            cv2.line(canvas,(564,3+row*9),(758,36+row*9),(199,204,205),1,cv2.LINE_AA)
        cv2.line(canvas,(29,419),(116,445),(124,128,134),5,cv2.LINE_AA)
        cv2.line(canvas,(111,443),(124,447),(76,81,83),2,cv2.LINE_AA)
        return canvas

    def set_scene(self, updates):
        allowed = {"left", "center", "right", "hidden", "duplicate"}
        if not isinstance(updates, dict) or any(k not in _ITEMS or v not in allowed for k,v in updates.items()):
            raise ValueError("无效的回放物品或区域")
        with self.lock:
            for item_id, state in updates.items():
                if state == "hidden" and self.scene[item_id] in ("left", "center", "right"):
                    self.covered[item_id] = self.scene[item_id]
                elif state != "hidden":
                    self.covered.pop(item_id, None)
                self.scene[item_id] = state

    def read(self):
        with self.lock:
            scene = dict(self.scene)
            covered = dict(self.covered)
        canvas = self.background.copy()
        centers = {"left": 151, "center": 399, "right": 649}
        for zone, usual_x in centers.items():
            entries = [k for k,v in scene.items() if v == zone or
                       (v == "duplicate" and zone in ("left", "right")) or covered.get(k) == zone]
            rows = [237] if len(entries) == 1 else np.linspace(140, 395, len(entries))
            for item_id, y in zip(entries, rows):
                x = ({"left": 88, "right": 712}.get(zone, usual_x) if y < 225 else usual_x)
                if item_id in covered:
                    paper = np.int32([[x-72,y-21],[x+59,y-37],[x+72,y+26],[x-61,y+40]])
                    cv2.fillConvexPoly(canvas,paper+(2,3),(164,169,171),cv2.LINE_AA)
                    cv2.fillConvexPoly(canvas,paper,(234,237,239),cv2.LINE_AA)
                else:
                    _paste(canvas,self.tiles[item_id],x,y)
        return canvas

    def close(self):
        pass


def make_source(settings):
    sources = {"demo": DemoSource, "http": HttpSource, "usb": UsbSource, "video": VideoSource}
    kind = settings.get("source", "demo")
    if kind not in sources:
        raise ValueError("图像来源须为 demo、http、usb 或 video")
    return sources[kind](settings)
