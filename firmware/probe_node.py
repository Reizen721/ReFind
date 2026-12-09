"""Run with the project Python. Writes actual HTTP, capture and ACK timings as CSV."""

import argparse
import csv
import os
from pathlib import Path
import sys
import time
from urllib import request

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from refind.actuator import Actuator


def main():
    p = argparse.ArgumentParser(description="执行 ESP32 快照/控制联调，默认仅读取快照。")
    p.add_argument("url", help="例如 http://192.168.1.80")
    p.add_argument("--count", type=int, default=12)
    p.add_argument("--angles", type=float, nargs=3, metavar=("LEFT", "CENTER", "RIGHT"),
                   help="填写已评估的三档角度后，每轮发送一条实体指令。")
    p.add_argument("--usb", action="store_true", help="电脑供图时跳过板载快照。")
    p.add_argument("--csv", default="hardware-probe.csv")
    args = p.parse_args()
    if args.count < 1 or (args.angles and not all(0 <= n <= 180 for n in args.angles)):
        p.error("count 应为正数，角度范围为 0–180。")
    url = args.url.rstrip("/")
    opener = request.build_opener(request.ProxyHandler({}))
    node = Actuator({"actuator": "http", "actuator_url": url,
                     "actuator_token": os.getenv("REFIND_ACTUATOR_TOKEN", "")})
    fields = ("local_time", "cycle", "boot_id", "chip", "flash_bytes", "psram_bytes", "camera",
              "zone", "angle", "command_id", "ack", "command_ms",
              "snapshot_ms", "image_size", "distance_cm", "detail")
    failures = 0
    # Each run receives a new file name; an existing evidence file is never overwritten.
    with open(args.csv, "x", newline="", encoding="utf-8-sig") as output:
        writer = csv.DictWriter(output, fields)
        writer.writeheader()
        for i in range(args.count):
            row = dict(local_time=time.strftime("%Y-%m-%d %H:%M:%S%z"), cycle=i + 1)
            health = node.poll()
            row.update({key: health.get(key) for key in
                        ("boot_id", "chip", "flash_bytes", "psram_bytes", "camera", "distance_cm", "detail")})
            failed = not health["connected"]
            if args.angles:
                zone, angle = ("left", "center", "right")[i % 3], args.angles[i % 3]
                start = time.perf_counter()
                ack = node.point(zone, angle, expected_generation=health["generation"])
                row.update(zone=zone, angle=angle, command_id=ack["command_id"], ack=ack["ok"],
                           command_ms=round((time.perf_counter() - start) * 1000), detail=ack["detail"])
                failed |= not ack["ok"]
            if not args.usb:
                try:
                    start = time.perf_counter()
                    with opener.open(url + "/snapshot", timeout=4) as response:
                        data = response.read(2_000_001)
                    if len(data) > 2_000_000:
                        raise ValueError("图像超出探针上限")
                    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                    if image is None:
                        raise ValueError("JPEG 解码失败")
                    row.update(snapshot_ms=round((time.perf_counter() - start) * 1000),
                               image_size=f"{image.shape[1]}x{image.shape[0]}")
                except (OSError, ValueError, cv2.error) as exc:
                    row["detail"] += " / " + type(exc).__name__
                    failed = True
            writer.writerow(row)
            output.flush()
            print(row)
            failures += int(failed)
            time.sleep(.4)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
