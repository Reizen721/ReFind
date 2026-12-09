"""Send a randomly arranged synthetic desk and its reference photos to the configured visual API."""

import argparse
import json
import random
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .capture import make_source, seed_demo
from .config import load_settings
from .geometry import default_calibration
from .vision import VisionError, recognize


def main():
    parser = argparse.ArgumentParser(description="合成桌面盲测：实际调用视觉 API，按需支付模型费用。")
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=1, metavar="1..10")
    parser.add_argument("--seed", type=int, help="可复验的随机种子")
    parser.add_argument("--output", type=Path, help="另存 UTF-8 JSON 测试记录")
    args = parser.parse_args()
    settings = load_settings()
    if not settings["model_key"]:
        parser.exit(2, "未配置 DEEPSEEK_API_KEY 或 REFIND_MODEL_KEY，未发起云端请求。\n")
    settings["model_mode"] = "api"
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(2**32)
    rng = random.Random(seed)
    report = {"started_at": datetime.now(timezone.utc).isoformat(), "input": "synthetic",
              "inference": "configured_visual_api", "actuator": "none",
              "model": settings["model_name"], "host": urlsplit(settings["model_url"]).hostname,
              "seed": seed, "rounds": []}
    zones = ["left", "center", "right"]
    source = make_source({"source": "demo"})
    try:
        with tempfile.TemporaryDirectory() as folder:
            items = [item for item in seed_demo(folder) if item["id"] in ("keys", "glasses", "adapter")]
            for _ in range(args.rounds):
                target = dict(zip((item["id"] for item in items), rng.sample(zones, 3)))
                source.set_scene(target)
                frame = source.read()
                trial = {"expected": target}
                start = time.perf_counter()
                try:
                    rows = recognize(frame, items, default_calibration(), settings)
                    trial["observed"] = rows
                    trial["correct"] = sum(r["status"] == "visible" and r["zone"] == target[r["item_id"]]
                                           for r in rows)
                except VisionError as exc:
                    trial["error"] = str(exc)
                trial["ms"] = round((time.perf_counter() - start) * 1000)
                report["rounds"].append(trial)
                if "error" in trial:
                    break
    finally:
        source.close()
    report["correct"] = sum(t.get("correct", 0) for t in report["rounds"])
    report["items_in_attempted_rounds"] = len(items) * len(report["rounds"])
    output = json.dumps(report, ensure_ascii=False, indent=2)
    print(output)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(output + "\n", encoding="utf-8")
    return int(report["correct"] != len(items) * args.rounds)


if __name__ == "__main__":
    sys.exit(main())
