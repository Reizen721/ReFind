"""Render the 90-second captioned rehearsal from a successful acceptance run."""
import argparse
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import math
from pathlib import Path
import shutil
import subprocess

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


W, H, FPS = 1280, 720, 12
PAPER, WHITE, INK = "#f3f3ec", "#fcfcf7", "#213229"
GREEN, MUTED, LIME, LINE, AMBER = "#345d44", "#57675b", "#d4ea72", "#c8d0c3", "#a4532e"
NAMES = {"left": "左区", "center": "中区", "right": "右区", "idle": "待机位"}
STATES = {"current": "当前确认可见", "history": "最后确认位置", "uncertain": "匹配不确定", "none": "暂无记录"}


def find_font(paths):
    for value in paths:
        if value and Path(value).is_file():
            return str(value)
    raise SystemExit("Supply an installed Chinese font using --font and --bold.")


def clock(record):
    stamp = datetime.fromisoformat(record["captured_at"].replace("Z", "+00:00"))
    return stamp.astimezone(timezone(timedelta(hours=8))).strftime("%H:%M:%S")


class Film:
    def __init__(self, args):
        self.report = json.loads(args.report.read_text(encoding="utf-8"))
        if not self.report["passed"]:
            raise ValueError("Use a fully passing synthetic acceptance run")
        self.root = args.evidence_dir
        self.cases = {c["case"]: c for c in self.report["cases"]}
        self.regular = find_font([args.font, "C:/Windows/Fonts/msyh.ttc",
                                  "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                                  "/System/Library/Fonts/PingFang.ttc"])
        self.bold = find_font([args.bold, "C:/Windows/Fonts/msyhbd.ttc",
                               "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", self.regular])

    @lru_cache(maxsize=32)
    def font(self, size, bold=False):
        return ImageFont.truetype(self.bold if bold else self.regular, size)

    def text(self, xy, value, size=22, fill=INK, bold=False, anchor="lt"):
        self.draw.text(xy, str(value), font=self.font(size, bold), fill=fill, anchor=anchor)

    def box(self, bounds, fill=WHITE, outline=LINE, radius=7):
        self.draw.rounded_rectangle(bounds, radius, fill=fill, outline=outline)

    def header(self, number, label):
        self.canvas = Image.new("RGB", (W, H), PAPER)
        self.draw = ImageDraw.Draw(self.canvas)
        self.box((40, 24, 80, 64), INK, INK, 7)
        self.draw.arc((46, 30, 71, 55), -45, 220, fill=LIME, width=4)
        self.draw.line((65, 48, 73, 56), fill=LIME, width=4)
        self.text((92, 27), "ReFind", 35, bold=True)
        self.draw.line((237, 34, 237, 57), fill=LINE, width=2)
        self.text((253, 36), "AI 桌面寻物机器人", 19)
        self.box((829, 25, 1239, 63), INK, INK, 19)
        self.draw.ellipse((852, 38, 865, 51), fill=LIME)
        self.text((879, 35), "软件演练 · 合成输入 · 模拟指针", 20, WHITE)
        self.draw.line((40, 83, 1240, 83), fill=LINE, width=2)
        self.text((42, 109), f"{number:02}  /  {label}", 18, GREEN, True)

    def title(self, value):
        self.text((40, 146), value, 43, bold=True)

    def picture(self, filename, bounds):
        x, y, w, h = bounds
        with Image.open(self.root / filename) as source:
            image = source.convert("RGB")
            image.thumbnail((w, h), Image.Resampling.LANCZOS)
        self.box((x, y, x+w, y+h), "#d9dcd5", LINE, 3)
        self.canvas.paste(image, (x+(w-image.width)//2, y+(h-image.height)//2))

    def caption(self, text):
        self.box((40, 619, 1240, 674), INK, INK, 4)
        self.draw.rectangle((41, 623, 46, 670), fill=LIME)
        self.text((62, 633), text, 23, WHITE)

    def frame_info(self, evidence, x, y):
        self.text((x, y), f"证据帧 {evidence['frame_id']}   ·   场景 {evidence['scene_version']}   ·   "
                  f"标定 {evidence['calibration_version']}   ·   北京时间 {clock(evidence)}", 16, MUTED)

    def feature(self, evidence):
        self.picture(evidence["file"], (40, 216, 662, 371))
        self.frame_info(evidence, 42, 593)

    def card(self, x, y, title, value, sub):
        self.box((x, y, x+498, y+111))
        self.text((x+20, y+13), title, 17, MUTED)
        self.text((x+19, y+41), value, 27, bold=True)
        self.text((x+20, y+81), sub, 17, MUTED)

    def gauge(self, q):
        action = q["action"]
        self.box((724, 353, 1240, 589), INK, INK)
        self.text((747, 373), "模拟指针 / 动作回执", 19, LIME)
        for i, key in enumerate(("left", "center", "right")):
            x = 812 + i*170
            self.text((x, 422), NAMES[key], 19, WHITE if q["zone"] == key else "#a6b4a3", anchor="mt")
            self.draw.ellipse((x-4, 457, x+4, 465), fill=LIME if q["zone"] == key else "#677a69")
        origin = (982, 527)
        idx = ("left", "center", "right").index(q["zone"])
        tip = (812 + idx*170, 470)
        self.draw.line((origin, tip), fill=LIME, width=7)
        self.draw.ellipse((974, 519, 990, 535), fill=WHITE)
        self.text((747, 553), f"命令 {action['command_id']}   ·   {action['angle']:g}°   ·   ACK 已确认", 19, WHITE)

    def current(self, n, label, title, query, caption):
        self.header(n, label)
        self.title(title)
        self.feature(query["evidence"])
        self.card(732, 216, query["text"], f"{STATES[query['state']]}  /  {NAMES[query['zone']]}",
                  "证据、方向和命令来自同一轮软件运行。")
        self.gauge(query)
        self.caption(caption)
        return self.canvas.copy()

    def slides(self):
        cases = self.cases
        last_clear = cases["placement-3"]["queries"][2]
        hide = cases["last-seen-under-cover"]
        historical = hide["queries"][1]
        restored = cases["uncover-and-recheck"]["queries"][0]
        dup = cases["duplicate-visible-object"]
        first = cases["placement-1"]["observed"]
        slides = []

        self.header(1, "桌面上的问题")
        self.title("接显示器的那个转接头，刚才放哪了？")
        self.feature(first)
        self.card(732, 216, "场景", "学习桌上的小物品", "转接头、钥匙和眼镜盒会被移动或被纸遮住。")
        self.card(732, 348, "要解决的事", "给出可检查的找回线索", "最后一次看见它的画面，能告诉人先翻哪里。")
        self.text((751, 503), "本片使用真实运行产生的合成证据帧。", 20, GREEN)
        self.caption("固定摄像头观察桌面。用户平时放下东西时，无需专门按一次「记住」。")
        slides.append((8, self.canvas.copy()))

        self.header(2, "登记")
        self.title("把用户自己的物品和叫法联系起来")
        self.text((42, 223), "登记物品  /  转接头", 26, GREEN, True)
        self.text((720, 227), "别名  /  接显示器的那个", 22, INK)
        refs = self.report["adapter_reference_files"]
        for i, f in enumerate(refs):
            self.picture(f, (40 + i*242, 276, 228, 206))
            self.text((154+i*242, 495), f"参考图  {i+1:02}", 17, MUTED, anchor="mt")
        self.text((42, 555), "这里用合成参考图演练。实机登记时，用户拍下自己的物品。", 24)
        self.caption("多个朝向给识别提供参照，别名让用户按原本的习惯提问。")
        slides.append((10, self.canvas.copy()))

        slides.append((12, self.current(3, "当前确认", "用户提问，指针给出已标定的方向", last_clear,
                                        "软件演练从图像像素匹配登记参考；接入真实多模态服务后，由模型判断物品身份。")))

        self.header(4, "遮挡")
        self.title("桌上多了一张纸，回答随之改变")
        self.text((42, 218), "最后一次确认时的画面", 24, GREEN, True)
        self.text((654, 218), "遮挡后的新画面", 24, AMBER, True)
        self.picture(historical["evidence"]["file"], (40, 255, 585, 315))
        self.picture(hide["observed"]["file"], (652, 255, 585, 315))
        self.frame_info(historical["evidence"], 42, 582)
        self.frame_info(hide["observed"], 654, 582)
        self.caption(f"现在已看不到转接头。最近的可靠线索是 {clock(historical['evidence'])} 的{NAMES[historical['zone']]}。")
        slides.append((14, self.canvas.copy()))

        slides.append((12, self.current(5, "揭开并移动", "重新观察后，指针跟随新位置", restored,
                                        "移开遮挡并把转接头换到另一区。新的证据帧与新的模拟命令一起更新。")))

        self.header(6, "遇到歧义")
        self.title("桌上出现两件同样的转接头")
        self.feature(dup["observed"])
        self.card(732, 224, "查询结果", "匹配不确定", "此帧出现多个匹配，系统保留两种可能。")
        self.card(732, 365, "模拟指针", "未发出指向命令", "用户可以分开物品、调整朝向后再观察。")
        self.caption("把不确定性直接告诉用户，可避免把手引向一个碰巧相似的小物体。")
        slides.append((11, self.canvas.copy()))

        self.header(7, "查询状态")
        self.title("每种回答都说明它依据什么")
        examples = [
            ("当前确认可见", f"转接头在{NAMES[restored['zone']]}。", "新画面有可靠匹配"),
            ("最后确认位置", f"{clock(historical['evidence'])} 在{NAMES[historical['zone']]}出现。", "历史证据可追溯"),
            ("匹配不确定", "桌上有两个相似目标。", "无法唯一确认"),
            ("暂无记录", cases["registered-never-seen"]["queries"][0]["message"], "钱包尚无确认帧"),
        ]
        for i, (status, msg, why) in enumerate(examples):
            y = 222 + i * 91
            self.box((40, y, 1240, y+76))
            self.text((62, y+24), status, 23, GREEN, True)
            self.text((340, y+24), msg, 22)
            self.text((944, y+28), why, 17, MUTED)
        self.caption("用户点击「找到了」后，本轮查找结束，指针返回待机位。")
        slides.append((11, self.canvas.copy()))

        self.header(8, "本轮软件实测")
        self.title("九次摆放，逐件核对证据和方向")
        counts = [("9 / 9", "三件物品 × 三个区域", "可见物身份、方向和模拟 ACK 均通过"),
                  (f"{len(cases)} / {len(cases)}", "黑盒场景", "含遮挡、重现、重复匹配、无历史与结束")]
        for i, (value, label, desc) in enumerate(counts):
            x = 40 + i*611
            self.box((x, 230, x+588, 445), WHITE, LINE)
            self.text((x+24, 257), label, 24, MUTED)
            self.text((x+19, 300), value, 65, GREEN, True)
            self.text((x+24, 397), desc, 19, INK)
        self.text((42, 492), "实物验收", 28, GREEN, True)
        self.text((42, 542), "现场另行记录真实摄像、模型判断、指针实际落区及机械响应时间。", 25)
        self.caption("ReFind 给出最后见到物品的可核查线索，让找东西有一个明确的起点。")
        slides.append((12, self.canvas.copy()))
        assert sum(d for d, _ in slides) == 90
        return slides


def encode(slides, output, ffmpeg):
    output.parent.mkdir(parents=True, exist_ok=True)
    if ffmpeg:
        encoders = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True,
                                  text=True, errors="replace", check=True).stdout
        if " libx264 " in encoders:
            encoder = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20"]
        elif " h264_mf " in encoders:
            encoder = ["-c:v", "h264_mf", "-pix_fmt", "nv12", "-b:v", "2400k"]
        else:
            raise RuntimeError("FFmpeg needs a working libx264 or h264_mf encoder.")
        cmd = [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pixel_format", "bgr24",
               "-video_size", f"{W}x{H}", "-framerate", str(FPS), "-i", "-", "-an",
               *encoder, "-movflags", "+faststart", str(output)]
        process = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        writer = None
    else:
        writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"vp09"), FPS, (W, H))
        if not writer.isOpened():
            writer = cv2.VideoWriter(str(output), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
        if not writer.isOpened():
            raise RuntimeError("The OpenCV MP4 writer is unavailable; set --ffmpeg.")
        process = None
    frame_number = 0
    previous = None
    try:
        for duration, img in slides:
            current = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
            for j in range(duration * FPS):
                if previous is not None and j < 5:
                    weight = (j+1) / 5
                    output_frame = cv2.addWeighted(previous, 1-weight, current, weight, 0)
                else:
                    output_frame = current.copy()
                end = 40 + round(1200 * (frame_number+1) / (90*FPS))
                cv2.line(output_frame, (40, 699), (1240, 699), (196, 208, 200), 3)
                cv2.line(output_frame, (40, 699), (end, 699), (69, 103, 54), 3)
                if writer:
                    writer.write(output_frame)
                else:
                    process.stdin.write(output_frame.tobytes())
                frame_number += 1
            previous = current
    finally:
        if writer:
            writer.release()
        else:
            process.stdin.close()
            if process.wait() != 0:
                raise RuntimeError("FFmpeg could not encode the MP4.")
    cap = cv2.VideoCapture(str(output))
    frames = 0
    while cap.read()[0]:
        frames += 1
    rate = cap.get(cv2.CAP_PROP_FPS)
    cap.release()
    if not rate or not math.isclose(frames / rate, 90, abs_tol=.05) or frames != 90*FPS:
        raise RuntimeError(f"Unexpected decoded duration: {frames} frames at {rate} fps")
    print(f"{output}: {frames} decoded frames / {rate:g} FPS = 90 seconds")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, default=Path("docs/results/demo-acceptance.json"))
    parser.add_argument("--evidence-dir", type=Path, default=Path("docs/results/demo-evidence"))
    parser.add_argument("--out", type=Path, default=Path("docs/ReFind-90s.mp4"))
    parser.add_argument("--ffmpeg", default=shutil.which("ffmpeg"))
    parser.add_argument("--font")
    parser.add_argument("--bold")
    args = parser.parse_args()
    encode(Film(args).slides(), args.out, args.ffmpeg)
