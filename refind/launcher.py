"""Interactive launch. The key is held only by the serving process."""
import argparse
import getpass
import json
import os
import subprocess
from ipaddress import IPv4Address, ip_network
import secrets
import socket
import sys
import threading
import time
import webbrowser
from urllib.request import ProxyHandler, build_opener
from urllib.parse import urlsplit

from .config import load_settings


FACTORY_CAMERA = "http://192.168.4.1:81/stream"
YAHBOOM_CAMERA = "http://192.168.200.152:81/stream"
PRIVATE_IPV4 = tuple(map(ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def ipad_address(value):
    if value == "auto":
        return value
    try:
        address = IPv4Address(value)
    except ValueError:
        address = None
    if address is None or not any(address in network for network in PRIVATE_IPV4):
        raise argparse.ArgumentTypeError("请输入这台电脑的局域网 IPv4 地址，例如 192.168.1.20")
    return str(address)


def local_ipad_addresses():
    addresses = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            # Connecting a UDP socket selects an interface without transmitting a packet.
            route.connect(("192.0.2.1", 9))
            addresses.append(route.getsockname()[0])
    except OSError:
        pass
    try:
        addresses.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    private = []
    for address in dict.fromkeys(addresses):
        try:
            private.append(ipad_address(address))
        except argparse.ArgumentTypeError:
            continue
    return private


def camera_lan_address(host):
    """Pick an on-subnet adapter without changing Windows routes or proxy settings."""
    if os.name != "nt":
        return ""
    try:
        destination = IPv4Address(host)
        command = "Get-NetIPAddress -AddressFamily IPv4 | Select-Object IPAddress,PrefixLength | ConvertTo-Json -Compress"
        result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                                capture_output=True, text=True, timeout=6,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        rows = json.loads(result.stdout)
        if isinstance(rows, dict):
            rows = [rows]
        candidates = [row for row in rows if destination in ip_network(f"{row['IPAddress']}/{row['PrefixLength']}", strict=False)]
        return max(candidates, key=lambda row: row["PrefixLength"])["IPAddress"] if candidates else ""
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired):
        return ""


def parser():
    cli = argparse.ArgumentParser(description="ReFind 桌面寻物机器人")
    source = cli.add_mutually_exclusive_group()
    source.add_argument("--demo",action="store_true",help="直接进入软件演练")
    source.add_argument("--usb",type=int,metavar="INDEX",help="使用指定编号的电脑摄像头")
    source.add_argument("--snapshot",metavar="URL",help="ESP32 HTTP 快照或出厂 MJPEG 流地址")
    source.add_argument("--device",metavar="URL",help="连接已运行 ReFind 固件的一体机，同时使用相机与实体指针")
    source.add_argument("--yahboom", action="store_true", help="使用 Yahboom 局域网摄像头，正向画面、每两秒采样")
    hardware = cli.add_mutually_exclusive_group()
    hardware.add_argument("--qtsteam",metavar="PORT",help="接入旧版 QTSTEAM 实体小车，例如 COM11")
    hardware.add_argument("--hardware-port", metavar="PORT", help="读取统一固件的 QTSTEAM 硬件反馈")
    hardware.add_argument("--bluetooth", metavar="NAME", help="通过 BLE 连接 QT2595，使用 OUT1/OUT3 外设固件")
    cli.add_argument("--bluetooth-paused", action="store_true", help="启动时释放 QT2595，不自动重连；可在网页恢复 Windows 控制")
    cli.add_argument("--hardware-baud", type=int, choices=(9600, 115200), default=115200)
    cli.add_argument("--hardware-transport", choices=("usb", "bluetooth"), default="usb")
    cli.add_argument("--port",type=int,help="本地网页端口")
    cli.add_argument("--camera-bind", metavar="LOCAL_IP", help="相机连接绑定本机 Wi-Fi IPv4")
    cli.add_argument("--camera-rotation", type=int, choices=(0, 180), help="HTTP 相机画面旋转角度，网页与模型共用")
    cli.add_argument("--no-browser",action="store_true",help="只启动服务")
    cli.add_argument("--mobile-config", metavar="FILE", help="实体移动版的场地、相机和串口配置")
    cli.add_argument("--ipad", nargs="?", const="auto", type=ipad_address, metavar="IP",
                     help="开启 iPad 配对连接，可指定电脑的局域网 IPv4 地址")
    return cli


def select_settings(settings, args, *, interactive, prompt=getpass.getpass):
    settings = settings.copy()
    settings.pop("ipad_token", None)
    if args.bluetooth_paused and not args.bluetooth:
        raise ValueError("--bluetooth-paused 需要搭配 --bluetooth QT2595")
    settings["bluetooth_paused"] = bool(args.bluetooth_paused)
    if args.ipad:
        settings["ipad_token"] = secrets.token_urlsafe(24)
    if args.mobile_config:
        if args.demo or args.qtsteam or args.device or args.hardware_port or args.bluetooth:
            raise ValueError("--mobile-config 请与 --snapshot 或 --usb 使用。")
        settings["mobile_config"] = args.mobile_config
    if args.port is not None:
        if not 1 <= args.port <= 65535:
            raise ValueError("端口必须在 1 到 65535 之间")
        settings["port"] = args.port
    if (args.qtsteam or args.hardware_port or args.bluetooth) and (args.demo or args.device):
        raise ValueError("QTSTEAM 串口请搭配实拍相机，不能与 --demo 或 --device 同用")
    if args.demo:
        settings.update(source="demo",model_mode="demo",actuator="sim",model_key="",mobile_config="")
        return settings
    if args.device:
        base = args.device.rstrip("/")
        address = urlsplit(base)
        if address.scheme not in ("http","https") or not address.hostname or address.path or address.query or address.fragment:
            raise ValueError("--device 请填写板卡的 HTTP 根地址，例如 http://192.168.1.80")
        settings.update(source="http",snapshot_url=base+"/snapshot",model_mode="api",actuator="http",actuator_url=base)
    elif args.usb is not None:
        settings.update(source="usb",usb_index=args.usb,model_mode="api")
    elif args.snapshot:
        settings.update(source="http",snapshot_url=args.snapshot,model_mode="api")
    elif args.yahboom:
        settings.update(source="http", snapshot_url=YAHBOOM_CAMERA, model_mode="api", camera_mirror=False,
                        capture_interval=2.0, stable_s=0.0, model_min_interval=0.5,
                        model_timeout=30.0, query_wait=45.0, frame_max_age=8.0,
                        ignore_scene_changes=True)
        settings["camera_bind_ip"] = settings.get("camera_bind_ip") or camera_lan_address(urlsplit(YAHBOOM_CAMERA).hostname)
    if args.camera_bind:
        settings["camera_bind_ip"] = str(IPv4Address(args.camera_bind))
    if args.camera_rotation is not None:
        settings["camera_rotation"] = args.camera_rotation
    if settings.get("camera_rotation", 0) and settings["source"] != "http":
        raise ValueError("画面旋转当前用于 HTTP 相机，请搭配 --yahboom 或 --snapshot")
    if args.bluetooth:
        if args.bluetooth.strip().upper() != "QT2595" or settings["source"] not in ("http", "usb"):
            raise ValueError("当前 BLE 控制仅支持 QT2595，请搭配实拍相机")
        settings.update(actuator="qtsteam", qtsteam_port="BLE QT2595", hardware_port="QT2595",
                        hardware_baud=9600, hardware_transport="ble", ble_device="QT2595")
    if args.qtsteam:
        if settings["source"] not in ("http", "usb"):
            raise ValueError("--qtsteam 需要 --snapshot、--usb 或已配置的实拍相机")
        settings.update(actuator="qtsteam",qtsteam_port=args.qtsteam.strip())
        if not settings["qtsteam_port"]:
            raise ValueError("请输入 QTSTEAM 的串口号")
    if args.hardware_port:
        port = args.hardware_port.strip()
        if not port or settings["source"] not in ("http", "usb"):
            raise ValueError("--hardware-port 需要串口号和实拍相机")
        settings.update(actuator="qtsteam", qtsteam_port=port, hardware_port=port,
                        hardware_baud=args.hardware_baud, hardware_transport=args.hardware_transport)
    key = settings["model_key"]
    if interactive and not key:
        blank = "回车进入软件演练" if settings["source"] == "demo" else "回车进入离线查询"
        key = prompt(f"DeepSeek API Key（隐藏输入，{blank}）：").strip()
    if key:
        settings["model_key"] = key
        if settings["source"] == "demo" and settings["model_mode"] == "demo":
            settings.update(source="http",snapshot_url=FACTORY_CAMERA,model_mode="api")
    return settings


def open_when_ready(url, view=""):
    opener = build_opener(ProxyHandler({}))
    for _ in range(100):
        try:
            with opener.open(url + "/api/status",timeout=.4) as response:
                if response.status == 200:
                    webbrowser.open(url + view)
                    return
        except OSError:
            pass
        time.sleep(.1)


def main():
    cli = parser()
    args = cli.parse_args()
    try:
        settings = select_settings(load_settings(),args,interactive=sys.stdin.isatty())
    except (KeyboardInterrupt, EOFError):
        return
    except ValueError as exc:
        cli.error(str(exc))
    host = "0.0.0.0" if args.ipad else "127.0.0.1"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if os.name == "nt":
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, settings["port"]))
        except OSError as exc:
            cli.exit(1, f"无法监听 {host}:{settings['port']}（{exc}）。请检查端口占用，或使用 --port 指定其他端口。\n")
        serve(settings, args, host, listener)


def serve(settings, args, host, listener):
    import uvicorn
    from .web import create_app

    url = f"http://127.0.0.1:{settings['port']}"
    print(f"ReFind  {url}",flush=True)
    print(f"图像源 {settings['source']}  |  识别 {settings['model_mode']}  |  执行器 {settings['actuator']}",flush=True)
    if settings.get("camera_bind_ip"):
        print(f"相机本机网卡 {settings['camera_bind_ip']} | 正向画面 | 采样间隔 {settings['capture_interval']} 秒", flush=True)
    if settings["source"] == "http" and settings["snapshot_url"] == FACTORY_CAMERA:
        print("等待局域网相机。默认出厂热点地址为 " + FACTORY_CAMERA,flush=True)
    app = create_app(settings)
    if args.ipad:
        addresses = local_ipad_addresses() if args.ipad == "auto" else [args.ipad]
        print("iPad Safari 配对地址", flush=True)
        for address in addresses or ["电脑局域网IP"]:
            print(f"  http://{address}:{settings['port']}/control#pair={settings['ipad_token']}", flush=True)
    if not args.no_browser:
        view = "/control" if args.ipad else "/mobile" if settings["mobile_config"] else ""
        threading.Thread(target=open_when_ready,args=(url,view),daemon=True).start()
    config = uvicorn.Config(app, host=host, port=settings["port"], access_log=False, proxy_headers=False)
    uvicorn.Server(config).run(sockets=[listener])
