import hashlib
import os
import tomllib
from pathlib import Path


DEFAULTS = {
    "source": "demo", "model_mode": "demo", "actuator": "sim",
    "snapshot_url": "http://192.168.4.1/snapshot", "usb_index": 0,
    "video_path": "", "capture_interval": 0.25, "stable_s": 0.6,
    "model_url": "https://api.deepseek.com/chat/completions",
    "model_name": "deepseek-flash", "model_timeout": 18.0,
    "model_key": "", "model_min_interval": 1.2, "retry_s": 5.0,
    "actuator_url": "http://192.168.4.1", "actuator_token": "", "qtsteam_port": "",
    "actuator_timeout": 1.5, "query_wait": 22.0, "frame_max_age": 3.0,
    "data_dir": "data", "desk_id": "desk-1", "port": 8765, "mobile_config": "",
    "camera_mirror": False, "camera_rotation": 0, "observation_max_age": 20.0,
    "camera_bind_ip": "", "camera_timeout": 12.0,
    "ignore_scene_changes": False,
}


def load_settings():
    settings = DEFAULTS.copy()
    path = Path(os.environ.get("REFIND_CONFIG", "config.toml"))
    if path.is_file() or "REFIND_CONFIG" in os.environ:
        with path.open("rb") as file:
            settings.update(tomllib.load(file))
    for key, default in DEFAULTS.items():
        value = os.environ.get("REFIND_" + key.upper())
        if value is not None:
            settings[key] = value.lower() in ("true", "1", "yes") if isinstance(default, bool) else type(default)(value)
    if not settings["model_key"]:
        settings["model_key"] = os.getenv("DEEPSEEK_API_KEY", "")
    if not settings["model_key"]:
        from .key_store import load_key
        settings["model_key"] = load_key()
    if settings["source"] not in ("demo", "usb", "http", "video"):
        raise ValueError("source 须为 demo、usb、http 或 video")
    if type(settings["camera_rotation"]) is not int or settings["camera_rotation"] not in (0, 180):
        raise ValueError("camera_rotation 须为 0 或 180 度")
    if type(settings["ignore_scene_changes"]) is not bool:
        raise ValueError("ignore_scene_changes 须为布尔值")
    if settings["model_mode"] not in ("demo", "api") or settings["actuator"] not in ("sim","http","qtsteam"):
        raise ValueError("请检查 model_mode 与 actuator")
    if settings["source"] in ("demo", "video") and settings["actuator"] != "sim":
        raise ValueError("合成或回放输入请使用 sim 执行器")
    if settings["source"] != "demo" and settings["model_mode"] == "demo":
        raise ValueError("实拍与视频输入请配置 api 识别")
    if settings["actuator"] == "qtsteam" and (not isinstance(settings["qtsteam_port"], str)
                                              or not settings["qtsteam_port"].strip()):
        raise ValueError("QTSTEAM 模式需要配置 qtsteam_port，例如 COM11")
    if not 0 <= float(settings["stable_s"]) < 300:
        raise ValueError("stable_s 需要介于 0（含）与 300 秒之间")
    for key in ("capture_interval","model_timeout","actuator_timeout","query_wait","frame_max_age","model_min_interval","retry_s", "observation_max_age"):
        if not 0 < float(settings[key]) < 300:
            raise ValueError(f"{key} 需要介于 0 与 300 秒之间")
    return settings


def namespace(settings):
    source = settings["source"]
    mode = {"demo": "demo", "video": "replay"}.get(source, "live")
    camera = {"http": settings["snapshot_url"], "usb": settings["usb_index"],
              "video": str(Path(settings["video_path"]).resolve()), "demo": "synthetic-v1"}[source]
    identity = (settings["desk_id"], source, camera, settings["model_mode"], settings["actuator"])
    if source in ("http", "usb"):
        identity += ("camera-orientation-v2", bool(settings.get("camera_mirror", False)))
        if settings.get("camera_rotation", 0):
            identity += ("camera-rotation", settings["camera_rotation"])
    if settings["actuator"] == "qtsteam":
        identity += (settings["qtsteam_port"],)
    suffix = hashlib.sha256(repr(identity).encode()).hexdigest()[:12]
    return mode, Path(settings["data_dir"]).expanduser().resolve() / f"{mode}-{source}-{suffix}"
