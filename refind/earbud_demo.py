"""One staged tabletop demonstration, using the existing auto-search motion lease."""
from pathlib import Path
from time import monotonic

from .ble_serial import FORWARD_MIN_MM
from .engine import ObservationRetry
from .teach import NearObstacle, RangeUnavailable, TeachConflict


REFERENCE = Path(__file__).with_name("demo-earbuds.jpg")
TARGET = "与参考图一致的白色亮面圆角无线耳机充电盒。蓝色纸巾包、伸出的白色纸巾和黑色手机均为背景。"
# The operator observed 180 degrees left in 1203 ms. Right uses the same
# estimate until measured separately. Both turns remain open loop.
QUARTER_MS = 600
SIDE_MS, PASS_MS, APPROACH_MS = 2600, 1600, 520
TISSUE_STEP_MS, TISSUE_MAX_STEPS = 1000, 6
SCAN_STEPS_PER_ROUND = 8
APPROACH_NO_PROGRESS_MS = 2600


def drive(search, direction, duration, observation=None):
    search._wait_ready()
    manager = search.manager
    if not manager._motion_lock.acquire(blocking=False):
        raise TeachConflict("已有运动指令，演示已停止")
    try:
        with manager._lock:
            search._check()
            try:
                manager._safety({"forward": "f", "left": "l", "right": "r"}[direction])
            except NearObstacle:
                return {"reason":"near", "drive_ms":0}
            except RangeUnavailable:
                return {"reason":"range", "drive_ms":0}
            if observation is not None:
                decision = search.engine.assist_cruise_valid(observation["observation_id"])
                if not decision.get("ok"):
                    raise ObservationRetry("waiting_camera", "起步前方向确认已过期，保持停车重新对准")
            else:
                search.engine.invalidate_motion()
        report = search.controller.timed_drive(direction, duration,
                                              lambda: search._write_guard(require_frame=not search.cruising))
        search._check()
        reason = report["reason"]
        manager._log(command="earbud_demo_" + direction, table_id=search.job["table_id"],
                     job_id=search.job["id"], demo_stage=search.job["demo_stage"], drive_ms=report["drive_ms"],
                     distance_mm=report.get("distance_mm"), outcome=reason)
        if reason != "ok" and not (direction == "forward" and reason in ("near", "range")):
            raise TeachConflict("板端已停车" if reason == "stop" else "板端未完成演示动作")
        if reason == "ok" or report["drive_ms"] > 0:
            search.expected_motion_epoch = (search.expected_motion_epoch + 1) & 0xffffffff
        search.after_motion = monotonic()
        search.view_after = search.after_motion + search.MOTION_SETTLE_S
        with search.lock:
            key = "forward_steps" if direction == "forward" else "turn_steps"
            search.job[key] += int(report["drive_ms"] > 0)
        return report
    finally:
        manager._motion_lock.release()


def wait_for_range(search, previous=None):
    """Wait at rest for a fresh echo; cancellation and the page lease stay live."""
    deadline = monotonic() + 12
    waiting = False
    while True:
        search._check()
        state = search.controller.snapshot()
        age, mm = state.get("sample_age_ms"), state.get("distance_mm")
        seq = state.get("sonar_sequence")
        newer = previous is None or (type(seq) is int and 0 < (seq - previous) % 2**32 < 2**31)
        if newer and state.get("ultrasonic_state") == "OK" and type(age) is int and 0 <= age <= 350 and type(mm) is int:
            return mm, seq, waiting
        if monotonic() >= deadline:
            raise TeachConflict("停车等待 12 秒仍无新的有效回波，请检查前向探头")
        if not waiting:
            search._phase("waiting_range", "已停车，保留已走时间，等待新的超声波回波")
            waiting = True
        search.cancel_event.wait(.12)


def forward_leg(search, total_ms, *, scan_on_partial=False):
    """Split at the board's 2 s packet limit. A lost echo never replays elapsed motor time."""
    elapsed = interruptions = 0
    previous = None
    phase, detail = search.job["phase"], search.job["detail"]
    while total_ms - elapsed >= 50:
        mm, _, waited = wait_for_range(search, previous)
        if waited:
            search._phase(phase, detail)
        if mm <= FORWARD_MIN_MM:
            return {"reason":"near", "drive_ms":elapsed}
        report = drive(search, "forward", min(2000, total_ms - elapsed))
        elapsed += report["drive_ms"]
        reason = report["reason"]
        if reason == "near" or (reason == "range" and scan_on_partial and elapsed):
            return {"reason":reason, "drive_ms":elapsed}
        if reason == "range":
            interruptions += 1
            if interruptions > 12:
                raise TeachConflict("本段反复丢失回波，已停车。请检查探头和通道。")
            previous = search.controller.snapshot().get("sonar_sequence")
        else:
            if report["drive_ms"] == 0:
                raise TeachConflict("板端未确认行驶时间，已停车")
            previous = None
    return {"reason":"ok", "drive_ms":elapsed}


def approach_earbuds(search, observed):
    """Hold the confirmed heading and check distinct sonar samples between bounded drives."""
    search._phase("approaching", "耳机盒已对准，等车头新的测距后开始接近", demo_stage=3)
    previous = search.controller.snapshot()["sonar_sequence"]
    elapsed = progress_at = near_samples = 0
    progress_mm = None
    limit = int(search.MAX_CRUISE_S * 1000)
    while True:
        mm, previous, _ = wait_for_range(search, previous)
        if mm <= FORWARD_MIN_MM:
            near_samples += 1
            if near_samples == 1:
                search._phase("approaching", f"前方 {mm/10:g} cm，保持停车，复核近距回波", demo_stage=3)
                continue
            if not elapsed:
                raise TeachConflict(f"对准时前方已在 15 cm 内（{mm/10:g} cm），第四步尚未起步。请检查探头前的物体。")
            return f"已沿耳机盒方向前进 {elapsed/1000:.2f} 秒，前方连续两次在 15 cm 内，停车时测得 {mm/10:g} cm。"

        near_samples = 0
        if progress_mm is None or mm <= progress_mm - 10:
            progress_mm, progress_at = mm, elapsed
        if elapsed - progress_at >= APPROACH_NO_PROGRESS_MS:
            raise TeachConflict("接近时超声波距离未持续缩短，已停车。请检查探头能否测到耳机盒。")
        if limit - elapsed < 50:
            raise TeachConflict("已达到接近时长上限，仍未确认 15 cm 到达距离，已停车。")
        search._phase("approaching", f"沿耳机盒方向前进，前方 {mm/10:g} cm，目标停车距离 15 cm", demo_stage=3)
        result = drive(search, "forward", min(APPROACH_MS, limit - elapsed), None if elapsed else observed)
        elapsed += result["drive_ms"]
        # The board checks sonar while moving. Its terminal reply reports motor time;
        # take the next distance from a newer STATUS, including after a RANGE stop.
        previous = search.controller.snapshot()["sonar_sequence"]
        if result["reason"] == "ok" and result["drive_ms"] == 0:
            raise TeachConflict("板端未确认接近动作，已停车。")
        if elapsed:
            search.cruising = True


def run(search, text, reference):
    search._phase("tissue", "直行接近纸巾包，前方达到 15 cm 时停车", demo_stage=0)
    for _ in range(TISSUE_MAX_STEPS):
        search._wait_ready(visual=True)
        result = forward_leg(search, TISSUE_STEP_MS)
        if result["reason"] == "near":
            break
    else:
        if search._range() > FORWARD_MIN_MM:
            raise TeachConflict("已用完接近纸巾的直行段，仍未测到 15 cm 内近物。请检查纸巾摆位。")

    legs = (("left", QUARTER_MS, "向左转约 90°，离开纸巾正面"),
            ("forward", SIDE_MS, f"向左侧空位前进，累计行驶 {SIDE_MS / 1000:g} 秒后右转"),
            ("right", QUARTER_MS, "向右转约 90°，恢复原来的朝向"),
            ("forward", PASS_MS, "沿纸巾左侧前进，到纸巾后方寻找耳机盒"))
    for index, (direction, duration, detail) in enumerate(legs, 1):
        search._phase("detour", detail, leg=index, demo_stage=1)
        search._wait_ready(visual=True)
        result = (forward_leg(search, duration, scan_on_partial=index == len(legs))
                  if direction == "forward" else drive(search, direction, duration))
        if result["reason"] != "ok" and index == len(legs) and result["drive_ms"] > 0:
            search._phase("scanning", f"最后一段实际前进 {result['drive_ms']/1000:.2f} 秒后停车，从这里原地扫描",
                          demo_stage=2)
            break
        if result["reason"] == "near":
            raise TeachConflict("绕行通道内 15 cm 有近物，已停车。请调整纸巾左侧的通道。")

    increment = round(QUARTER_MS * 4 / SCAN_STEPS_PER_ROUND)
    aligned = 0
    saw_center = False
    scanned = 0
    scan_next = True
    tracking = False
    while True:
        if scan_next:
            turn = scanned % SCAN_STEPS_PER_ROUND + 1
            lap = scanned // SCAN_STEPS_PER_ROUND + 1
            search._phase("scanning", f"顺时针扫描耳机盒 · 第 {lap} 轮，第 {turn} 个朝向",
                          scan_index=turn, scan_round=lap, demo_stage=2)
            drive(search, "right", increment)
            scanned += 1
            scan_next = False
        observed = search._observe(text, reference)
        if observed["status"] != "visible":
            if tracking:
                search._phase("confirming", "这一帧未看清耳机盒，保持朝向再看一次")
                tracking = saw_center = False
                continue
            saw_center, scan_next = False, True
            continue
        tracking = True
        if not observed.get("centered"):
            x = observed["center"][0]
            if .4 <= x <= .6 or aligned >= search.MAX_ALIGN_STEPS:
                raise TeachConflict("未能对准耳机盒，已停车")
            saw_center = False
            search._phase("orienting", "已看到耳机盒，微调车头并复核")
            drive(search, "left" if x < .4 else "right", increment // 2)
            aligned += 1
            continue
        if not saw_center:
            search._phase("confirming", "已看到白色耳机盒，保持朝向，用新画面确认")
            saw_center = True
            continue
        try:
            return approach_earbuds(search, observed)
        except ObservationRetry as exc:
            search._phase("confirming", "重新确认耳机盒方向，再开始接近", demo_stage=2)
            search._retry_observation(exc)
            saw_center = False
        finally:
            search.cruising = False
