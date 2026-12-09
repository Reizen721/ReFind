"""Exercise bounded search with real routing/state transitions and no devices."""
from copy import deepcopy
from types import SimpleNamespace
from queue import Queue
from itertools import repeat
import threading
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

import refind.auto_search as auto_module
import refind.engine as engine_module
from refind.ble_serial import FIRMWARE, FORWARD_MIN_MM
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.teach import TeachConflict
from refind.web import create_app
from test_teach import FakeController, MemorySource


class GuardedController(FakeController):
    def __init__(self):
        super().__init__()
        self.before_write = None
        self.result_override = None
        self.terminal_reason = "NEAR"
        self.renewals_before_terminal = 2
        self.renewals = 0
        self.write_times = []

    def command(self, char, *, guard=None):
        if self.before_write:
            self.before_write(char)
        if guard is not None and not guard():
            return {"ok": False, "code": "cancelled", "detail": "cancelled before BLE write"}
        if self.result_override:
            result = self.result_override(char)
            if result is not None:
                self.commands.append(char)
                self.write_times.append((char, auto_module.time.monotonic()))
                return result
        result = super().command(char)
        self.write_times.append((char, auto_module.time.monotonic()))
        if char == "K" and self.state["cruise_state"] == "RUNNING":
            self.renewals += 1
            if self.terminal_reason and self.renewals >= self.renewals_before_terminal:
                self.state.update(cruise_state=self.terminal_reason, moving=False, command="0",
                                  view_ready=True, settle_remaining_ms=0,
                                  cruise_event={"id": self.state["cruise_id"], "state": self.terminal_reason,
                                                "received_mono": auto_module.time.monotonic()})
                if self.terminal_reason == "NEAR":
                    self.state.update(distance_mm=FORWARD_MIN_MM, distance_cm=FORWARD_MIN_MM / 10)
        return result


class DeferredThread:
    """Start is explicit in each test, avoiding workers outside its assertions."""
    def __init__(self, target, args=(), **kwargs):
        self.target, self.args = target, args

    def start(self):
        pass

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False


@pytest.fixture
def search(tmp_path, monkeypatch):
    # Patch only this module's threading binding, not global threading.Thread
    # used by TestClient or the cancellation-concurrency tests below.
    monkeypatch.setattr(auto_module, "threading", SimpleNamespace(
        RLock=threading.RLock, Event=threading.Event, Thread=DeferredThread,
        current_thread=threading.current_thread))
    clock_value = [time.monotonic()]
    clock = SimpleNamespace(monotonic=lambda: clock_value[0],
                            advance=lambda delta: clock_value.__setitem__(0, clock_value[0] + delta))
    monkeypatch.setattr(auto_module, "time", clock)
    monkeypatch.setattr(engine_module, "time", clock)
    settings = {**DEFAULTS, "data_dir": str(tmp_path), "source": "http", "model_mode": "api",
                "model_key": "test-no-network", "ipad_token": "test-pair-token"}
    controller = GuardedController()
    source = MemorySource()
    engine = Engine(settings, source=source, actuator=controller)
    app = create_app(engine=engine)
    manager, service = app.state.teach, app.state.auto_search
    client = TestClient(app, base_url="http://127.0.0.1:8765")
    manager.put_map({"revision": 0, "active_table_id": "desk-1", "tables": [
        {"id": "desk-1", "name": "测试桌", "boundary": [], "notes": "", "checkpoints": []}]})

    def frame():
        with engine.cv:
            engine.latest = np.zeros((64, 96, 3), np.uint8)
            # Windows clocks may return identical ticks for consecutive calls.
            engine.last_frame = max(engine_module.time.monotonic(), service.after_motion + .000001)
            engine.frame_id += 1
            engine.stamp = "2026-11-28T12:00:00+00:00"
            engine.camera, engine.stable = {"online": True}, True
            engine.cv.notify_all()

    frame()
    original_ready = service._wait_ready

    def settle_clock():
        delta = max(0.0, getattr(service, "view_after", service.after_motion) + .000001
                    - auto_module.time.monotonic())
        if delta:
            auto_module.time.advance(delta)
            # Preserve heartbeat age while fast-forwarding fake settle time.
            service.last_heartbeat += delta

    def ready(*, visual=False):
        # Supply the next fake camera sample; avoid real cooldown sleeps.
        if visual:
            settle_clock()
        frame()
        manager._cooldown_until = engine.next_run = 0.0
        original_ready(visual=visual)

    monkeypatch.setattr(service, "_wait_ready", ready)

    def post_inference_frame(predicate, timeout=None):
        frame()
        return predicate()

    real_wait_for = engine.cv.wait_for
    monkeypatch.setattr(engine.cv, "wait_for", post_inference_frame)
    calls = []

    def observations(rows):
        iterator = iter(rows)

        def recognize(image, text, reference, settings):
            calls.append({"frame_id": engine.frame_id, "commands": list(controller.commands)})
            row = next(iterator, None)
            if row is None:
                # Finite scripts end with an explicit simulated operator stop;
                # the production search may continue over multiple rounds.
                service.cancel("test observation script complete")
                return deepcopy(ABSENT)
            return row() if callable(row) else deepcopy(row)

        monkeypatch.setattr(engine_module, "find_target", recognize)

    observations([ABSENT])

    def start(**changes):
        values = dict(table_id="desk-1", text="手机", scan_steps=4, operator_confirmed=True)
        values.update(changes)
        result = service.start(**values)
        original_wait = service.cancel_event.wait

        def fast_cruise_wait(timeout=None):
            if service.job["phase"] == "cruising":
                delta = max(0.0, timeout or 0.0)
                auto_module.time.advance(delta)
                service.last_heartbeat += delta
                return service.cancel_event.is_set()
            return original_wait(timeout)

        monkeypatch.setattr(service.cancel_event, "wait", fast_cruise_wait)
        return result

    def run():
        service.worker.target(*service.worker.args)
        return service.status()["job"]

    yield SimpleNamespace(app=app, engine=engine, controller=controller, manager=manager, service=service,
                          client=client, frame=frame, observations=observations, calls=calls,
                          start=start, run=run, ready=ready, real_ready=original_ready,
                          real_wait_for=real_wait_for, post_inference_frame=post_inference_frame,
                          settle_clock=settle_clock, clock_value=clock_value)
    manager.close()
    engine.close()


def visible(x=.5, *, centered=True):
    return {"status": "visible", "center": [x, .5], "centered": centered,
            "reason": "测试手机", "confidence": .95, "bbox": [.3, .2, .7, .8]}


ABSENT = {"status": "absent", "center": None, "centered": False,
          "reason": "未见手机", "confidence": .9, "bbox": None}


@pytest.fixture
def staged_demo(search, monkeypatch):
    from refind import earbud_demo
    table = search.manager._table("desk-1", active=True)
    search.controller.state["timed"] = 1
    moves = []
    outcomes = {1:"near"}
    monkeypatch.setattr(earbud_demo, "monotonic", auto_module.time.monotonic)
    snapshot = search.controller.snapshot
    def next_sample():
        search.controller.state["sonar_sequence"] += 1
        return snapshot()
    monkeypatch.setattr(search.controller, "snapshot", next_sample)

    def timed(direction, duration, guard):
        assert guard()
        moves.append((direction, duration))
        reason = outcomes.get(len(moves), "ok")
        elapsed = duration
        if isinstance(reason, tuple):
            reason, elapsed = reason
        state = search.controller.state
        state["motion_epoch"] += int(elapsed > 0)
        if direction in ("left", "right"):
            state.update(distance_mm=420, distance_cm=42)
        if reason == "near":
            state.update(distance_mm=150, distance_cm=15.0)
        return dict(reason=reason, drive_ms=elapsed, distance_mm=state["distance_mm"])

    monkeypatch.setattr(search.controller, "timed_drive", timed)
    def start():
        return search.client.post("/api/earbud-demo/start", data={"table_id":"desk-1","operator_confirmed":"true"})
    return SimpleNamespace(start=start, moves=moves, outcomes=outcomes, table=table)


def test_demo_detours_scans_right_confirms_and_stops_by_earbuds(search, staged_demo):
    d = staged_demo
    search.observations([ABSENT, visible(.76, centered=False), visible(), visible(), visible()])
    d.outcomes.update({1:"ok", 2:"near", 11:"near"})
    assert d.start().status_code == 200 and not d.moves
    text, reference = search.service.worker.args
    assert "耳机" in text and reference.shape[2] == 3
    job = search.run()
    assert job["phase"] == "completed", job["detail"]
    assert d.moves == [("forward",1000),("forward",1000),("left",600),("forward",2000),("forward",600),
                       ("right",600),("forward",1600),("right",300),("right",300),
                       ("right",150),("forward",520)]
    assert search.controller.commands == ["0", "F"]
    assert len(set(call["frame_id"] for call in search.calls)) == 4
    assert job["demo_stage"] == 3


@pytest.mark.parametrize("outcomes, observations, moves, message", [
    ({n:("range",0) for n in range(1,14)}, [], 13, "反复丢失回波"),
    ({1:"ok"}, [], 6, "纸巾摆位"),
    ({3:"near"}, [], 3, "绕行通道"),
    ({}, [visible()]*2, 12, "距离未持续缩短"),
])
def test_demo_stops_without_declaring_success(search, staged_demo, outcomes, observations, moves, message):
    staged_demo.outcomes.update(outcomes)
    search.observations(observations)
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "failed" and message in job["detail"], job
    assert len(staged_demo.moves) == moves and search.controller.commands == ["0"]


def test_demo_control_skips_closure_and_requires_its_own_heartbeat(search, staged_demo):
    assert "surface" not in staged_demo.table
    assert search.client.post("/api/earbud-demo/start", data={"table_id":"desk-1"}).status_code == 422
    assert staged_demo.start().status_code == 200
    service = search.service
    before = service.last_heartbeat
    auto_module.time.advance(2)
    service.status()
    assert service.last_heartbeat == before
    r = search.client.get("/api/earbud-demo/status", params={"session":service.job["id"]})
    assert r.json()["occupied"] and r.json()["owner"] == "server"
    assert service.last_heartbeat > before


def test_search_watchdog_ignores_observer_tabs(search):
    response = search.client.post("/api/auto-search/start", data={
        "operator_confirmed": "true", "supervised_scan": "true", "text": "钥匙",
    })
    assert response.status_code == 200
    job_id = response.json()["job"]["id"]
    before = search.service.last_heartbeat
    auto_module.time.advance(2)
    for session in ("", "previous-session"):
        assert search.service.status(session)["job"]["id"] == job_id
        assert search.service.last_heartbeat == before
    search.service.status(job_id)
    assert search.service.last_heartbeat > before


@pytest.mark.parametrize("partial_stop", ["range","near"])
def test_demo_scans_from_partial_final_pass_without_replaying_it(search, staged_demo, partial_stop):
    staged_demo.outcomes.update({6:(partial_stop,673), 8:"near"})
    search.observations([visible()]*3)
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "completed"
    assert [d for d,_ in staged_demo.moves] == ["forward","left","forward","forward","right","forward","right","forward"]
    assert any("从这里原地扫描" in e["detail"] for e in job["events"])


def test_demo_already_near_and_target_on_second_clockwise_lap(search, staged_demo):
    search.controller.state.update(distance_mm=145, distance_cm=14.5)
    staged_demo.table["surface"] = {"corner_trace":{"edges":[{}]*4, "turns_ms":[400,410,350]}}
    search.observations([ABSENT]*8 + [visible()]*3)
    staged_demo.outcomes.update({1:"ok",15:"near"})
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "completed" and job["scan_round"] == 2
    assert staged_demo.moves[:5] == [("left",600),("forward",2000),("forward",600),("right",600),("forward",1600)]
    assert staged_demo.moves[5:14] == [("right",300)]*9


def test_demo_preserves_partial_side_time_and_stops_at_near(search, staged_demo):
    # After 647 ms on the side leg, a fresh echo allows only the remaining 1953 ms.
    staged_demo.outcomes.update({3:("range",647), 4:"near"})
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "failed" and "15 cm" in job["detail"]
    assert staged_demo.moves[2:] == [("forward",2000),("forward",1953)]


def test_demo_rechecks_one_missed_frame_and_can_correct_past_eight_turns(search, staged_demo):
    rows = [visible(.75, centered=False)] * 8 + [ABSENT, visible(.32, centered=False)]
    search.observations(rows + [visible()] * 3)
    # Six route packets, first scan, nine corrections, then an approach.
    staged_demo.outcomes[17] = "near"
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "completed" and job["scan_index"] == 1
    assert staged_demo.moves[7:16] == [("right",150)]*8 + [("left",150)]


def test_demo_recognition_and_an_initial_close_echo_do_not_signal_arrival(search, staged_demo):
    def centered_again():
        assert search.engine.found_until == 0
        search.controller.state.update(distance_mm=130, distance_cm=13)
        return visible()

    search.observations([visible(), centered_again])
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "failed" and job["demo_stage"] == 3
    assert "尚未起步" in job["detail"] and len(staged_demo.moves) == 7
    assert search.controller.commands == ["0"] and search.engine.found_until == 0


def test_demo_uses_sonar_after_alignment_even_when_camera_goes_offline(search, staged_demo, monkeypatch):
    staged_demo.outcomes.update({8: ("range", 230), 10: "near"})
    search.observations([visible(), visible()])
    send = search.controller.timed_drive
    def timed(direction, duration, guard):
        if search.service.job["demo_stage"] == 3:
            assert search.engine.found_until == 0 and "F" not in search.controller.commands
            if len(staged_demo.moves) > 7:
                search.engine.camera["online"] = False
        return send(direction, duration, guard)
    monkeypatch.setattr(search.controller, "timed_drive", timed)
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "completed" and job["demo_stage"] == 3
    assert staged_demo.moves[7:] == [("forward", 520)] * 3
    assert len(search.calls) == 2 and search.controller.commands == ["0", "F"]
    assert "1.27 秒" in job["detail"]


def test_demo_zero_time_near_reply_does_not_complete(search, staged_demo):
    staged_demo.outcomes[8] = ("near", 0)
    search.observations([visible()] * 2)
    assert staged_demo.start().status_code == 200
    job = search.run()
    assert job["phase"] == "failed" and "尚未起步" in job["detail"]
    assert search.controller.commands == ["0"]


def test_manual_and_demo_can_use_an_empty_map(search, staged_demo):
    search.manager._map.update(active_table_id=None, tables=[])
    for direction in ("forward","backward","left","right"):
        search.manager._cooldown_until = 0
        r = search.client.post("/api/teach/motion",json={"direction":direction})
        assert r.status_code == 200 and r.json()["ok"]
    assert search.controller.commands == ["f","b","l","r"]
    r = search.client.post("/api/earbud-demo/start", data={"operator_confirmed":"true"})
    assert r.status_code == 200 and r.json()["job"]["table_id"] is None


def test_home_six_view_search_is_independent_of_the_selected_map(search):
    search.engine.s["actuator"] = "qtsteam"
    home = search.client.get("/")
    assert home.url.path == "/control"
    assert home.text.index('id="start-auto-search"') < home.text.index('id="surface-title"')
    selected = search.manager._table("desk-1", active=True)
    selected["surface"] = {"corner_trace": {"edges": [{"ms": 1200}]}}
    saved = deepcopy(search.manager._map)
    fields = {"operator_confirmed": "true", "text": "钥匙"}
    assert search.client.post("/api/auto-search/start", data={**fields, "table_id": "desk-1"}).status_code == 409
    assert search.client.post("/api/auto-search/start", data={**fields, "table_id": "desk-1", "supervised_scan": "true"}).status_code == 422
    assert search.client.post("/api/auto-search/start", data={**fields, "supervised_scan": "true", "operator_confirmed": "false"}).status_code == 422
    search.observations([ABSENT] * 6 + [visible(), visible()])
    search.controller.renewals_before_terminal = 1
    response = search.client.post("/api/auto-search/start", data={**fields, "supervised_scan": "true"})
    assert response.status_code == 200 and not search.controller.commands
    job = search.run()
    assert job["phase"] == "completed" and job["scan_index"] == job["scan_steps"] == 6
    assert job["table_id"] is None and job["boundary_enforced"] is False
    assert search.controller.commands == ["l"] * 12 + ["G", "K", "0", "F"]
    assert search.manager._map == saved


def test_api_is_idle_on_creation_and_rejects_cross_origin_or_invalid_start(search):
    client, controller = search.client, search.controller
    assert client.get("/api/auto-search/status").json()["job"] is None
    assert not controller.started and controller.commands == []
    body = {"table_id": "desk-1", "text": "手机", "scan_steps": "4", "operator_confirmed": "true"}
    for path, method in (("status", client.get), ("start", client.post), ("stop", client.post)):
        kwargs = {"headers": {"Origin": "http://untrusted.example"}}
        if path == "start":
            kwargs["data"] = body
        assert method(f"/api/auto-search/{path}", **kwargs).status_code == 403
    for changes in ({"operator_confirmed": "false"}, {"text": ""}, {"scan_steps": "3"},
                    {"scan_steps": "37"}, {"table_id": "missing"}):
        response = client.post("/api/auto-search/start", data={**body, **changes})
        assert response.status_code == 422, response.text
    assert controller.commands == [] and search.service.job is None
    accepted = client.post("/api/auto-search/start", data=body)
    assert accepted.status_code == 200 and accepted.json()["job"]["active"]
    # Explicit start queues the runner; constructing or polling never moves.
    assert controller.commands == []
    assert client.post("/api/auto-search/stop").status_code == 200
    assert controller.commands == ["0"]


def test_application_lifespan_does_not_automatically_start_search(search, monkeypatch):
    started = []
    # Lifespan itself is real; ordinary capture/BLE startup is outside this test.
    monkeypatch.setattr(search.engine, "start", lambda: started.append(True))
    with TestClient(search.app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/auto-search/status").json()["job"] is None
        assert search.controller.commands == []
    assert started == [True] and search.service.worker is None


def test_scan_stops_at_first_hit_confirms_same_heading_then_cruises(search):
    assert FIRMWARE == "OUT13_PERIPHERALS_11" and FORWARD_MIN_MM == 150
    search.observations([ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert search.controller.commands == ["l", "l", "G", "K", "K", "0", "F"]
    assert job["phase"] == "completed" and not job["active"]
    assert job["scan_index"] == job["scan_round"] == job["total_scan_groups"] == 1
    assert job["turn_steps"] == 2 and len(search.calls) == 3
    assert [call["commands"] for call in search.calls] == [[], ["l", "l"], ["l", "l"]]
    assert search.calls[-1]["frame_id"] > search.calls[-2]["frame_id"]
    assert [view["scan_index"] for view in job["scan_views"]] == [0, 1]
    assert [view["turn_step_index"] for view in job["scan_views"]] == [0, 2]
    assert job["chosen_view"] == job["scan_views"][-1]
    assert job["return_plan"] is None and job["circle_plan"] is None
    assert not job["angle_confirmed"] and not job["boundary_enforced"] and not job["position_known"]
    assert search.engine.assist_observation is None and not search.engine.autonomous_active


def test_absent_search_repeats_rounds_until_found_then_confirms(search):
    search.observations([ABSENT] * 6 + [visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "completed", job
    assert search.controller.commands == ["l"] * 12 + ["G", "K", "K", "0", "F"]
    assert job["scan_round"] == 2 and job["scan_index"] == 2 and job["total_scan_groups"] == 6
    assert [view["scan_sequence"] for view in job["scan_views"]] == list(range(7))
    assert [view["scan_round"] for view in job["scan_views"]] == [0, 1, 1, 1, 1, 2, 2]
    assert len(search.calls) == 8 and job["forward_steps"] == 1


def test_no_hit_repeats_rounds_until_active_runtime_limit_with_bounded_history(search):
    search.observations(repeat(ABSENT))
    search.start()
    job = search.run()
    assert job["phase"] == "cancelled" and "5 分钟" in job["detail"], job
    assert job["scan_round"] > 2 and job["total_scan_groups"] > 2 * job["scan_steps"]
    assert len(job["scan_views"]) == 120, "keep repeated search evidence bounded"
    sequences = [view["scan_sequence"] for view in job["scan_views"]]
    assert sequences == sorted(set(sequences)) and sequences[0] > 0
    assert search.calls[0]["commands"] == []
    assert set(search.controller.commands) == {"l", "0"}
    assert search.controller.commands[-1] == "0" and job["forward_steps"] == 0


def test_previous_run_write_guard_cannot_be_reused_after_restart(search):
    guards = []
    original = search.controller.command
    def command(char, *, guard=None):
        if guard is not None:
            guards.append(guard)
        return original(char, guard=guard)
    search.controller.command = command
    search.observations([ABSENT] * 4)
    first_id = search.start()["job"]["id"]
    search.run()
    old_guard = guards[0]
    search.frame()
    search.engine.next_run = 0
    assert search.start()["job"]["id"] != first_id
    assert not old_guard(), "a new job must never reauthorize an old queued write"
    search.service.stop()
    search.run()


@pytest.mark.parametrize("reason", ["NO_RANGE", "LEASE_EXPIRED", "TIME_LIMIT", "STOPPED"])
def test_cruise_non_near_terminal_never_restarts_forward(search, reason):
    search.controller.terminal_reason = reason
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert search.controller.commands == ["l"] * 6 + ["G", "K", "K", "0"]
    assert job["phase"] == "failed" and job["cruise"]["state"] == reason
    assert len(search.calls) == 5


def test_initial_hit_confirms_without_any_turn_then_cruises_with_images_paused(search):
    search.observations([visible(), visible()])
    image_marks = []

    def check_images_paused(char):
        if char in "GK":
            assert search.engine.capture_paused
            image_marks.append((char, search.engine.frame_id))

    search.controller.before_write = check_images_paused
    search.start()
    job = search.run()
    assert job["phase"] == "completed" and job["strategy"] == "observe_then_scan", job
    assert search.controller.commands == ["G", "K", "K", "0", "F"]
    assert len(search.calls) == 2 and all(call["commands"] == [] for call in search.calls)
    assert search.calls[1]["frame_id"] > search.calls[0]["frame_id"]
    assert len(job["scan_views"]) == 1 and job["chosen_view"]["scan_index"] == 0
    assert job["total_scan_groups"] == job["turn_steps"] == 0
    assert job["circle_plan"] is None and job["return_plan"] is None
    assert [char for char, _ in image_marks] == ["G", "K", "K"]
    assert len({frame_id for _, frame_id in image_marks}) == 1
    renew_at = [at for char, at in search.controller.write_times if char == "K"]
    assert .5 <= renew_at[1] - renew_at[0] <= .56
    assert not search.engine.capture_paused and not search.service.active


def test_missing_cruise_terminal_reaches_host_limit_without_replaying_G(search):
    search.controller.terminal_reason = None
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "终止" in job["detail"]
    assert search.controller.commands.count("G") == 1 and "f" not in search.controller.commands
    assert search.controller.commands.count("K") >= 30 and search.controller.commands[-1] == "0"
    assert job["cruise"]["elapsed_s"] >= search.service.MAX_CRUISE_S
    assert len(search.calls) == 5 and not search.engine.capture_paused


def test_stop_during_lease_renewal_never_restarts_G_and_restores_images(search):
    def stop_on_renewal(char):
        if char == "K":
            search.service.stop()

    search.controller.before_write = stop_on_renewal
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "cancelled", job
    assert search.controller.commands == ["l"] * 6 + ["G", "0", "0"]
    assert len(search.calls) == 5 and not search.engine.capture_paused


def test_stale_cruise_event_does_not_complete_a_new_execution(search):
    search.controller.state["cruise_event"] = {"id": 0, "state": "NEAR", "received_mono": -1}
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "completed" and job["cruise"]["id"] == 1
    assert search.controller.commands == ["l"] * 6 + ["G", "K", "K", "0", "F"]
    assert job["cruise"]["state"] == "NEAR" and len(search.calls) == 5


def test_foreign_cruise_id_terminal_cannot_report_success_or_restart_G(search):
    def foreign_terminal(char):
        if char == "K":
            search.controller.state.update(cruise_id=2, cruise_state="NEAR", moving=False,
                                            command="0", view_ready=True, settle_remaining_ms=0,
                                            cruise_event={"id": 2, "state": "NEAR",
                                                          "received_mono": auto_module.time.monotonic()})
            return {"ok": True, "ack": "ACK K"}

    search.controller.result_override = foreign_terminal
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "匹配" in job["detail"]
    assert search.controller.commands.count("G") == 1 and search.controller.commands[-1] == "0"
    assert len(search.calls) == 5 and not search.engine.capture_paused


def test_inactive_renewal_waits_bounded_time_for_terminal_without_resending_G_or_K(search):
    search.controller.result_override = lambda char: (
        {"ok": False, "detail": "ERR K CRUISE_INACTIVE"} if char == "K" else None)
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "终止原因" in job["detail"]
    assert search.controller.commands == ["l"] * 6 + ["G", "K", "0"]
    assert 2.5 <= job["cruise"]["elapsed_s"] <= 2.6
    assert len(search.calls) == 5 and not search.engine.capture_paused


@pytest.mark.parametrize("changed", ["heartbeat", "generation", "map"])
def test_cruising_ignores_paused_camera_but_still_cancels_on_control_loss(search, monkeypatch, changed):
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    normal_wait = search.service.cancel_event.wait
    injected = []

    def wait(timeout=None):
        if search.service.cruising and not injected:
            injected.append(True)
            assert search.engine.capture_paused and not search.engine.camera["online"]
            if changed == "heartbeat":
                auto_module.time.advance(search.service.HEARTBEAT_S + 1)
            elif changed == "generation":
                search.controller.generation += 1
            else:
                search.manager._map["revision"] += 1
            return False
        return normal_wait(timeout)

    monkeypatch.setattr(search.service.cancel_event, "wait", wait)
    job = search.run()
    assert job["phase"] == "cancelled", job
    assert injected == [True] and search.controller.commands == ["l"] * 6 + ["G", "K", "0"]
    assert len(search.calls) == 5 and not search.engine.capture_paused


def test_camera_source_that_cannot_pause_prevents_G_and_resumes_after_stop(search):
    resumed = []

    def cannot_pause():
        raise RuntimeError("old camera connection still alive")

    search.engine.source.pause = cannot_pause
    search.engine.source.resume = lambda: resumed.append(True)
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "old camera" in job["detail"]
    assert search.controller.commands == ["l"] * 6 + ["0"]
    assert resumed == [True] and not search.engine.capture_paused


def test_confirmation_loss_resumes_scan_and_never_drives_blind(search):
    search.observations([visible(.8, centered=False), visible(.8, centered=False),
                         ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "completed", job
    assert search.controller.commands == ["r", "r"] + ["l"] * 4 + ["G", "K", "K", "0", "F"]
    assert search.calls[0]["commands"] == search.calls[1]["commands"] == []
    assert search.calls[2]["commands"] == ["r", "r"]
    assert search.calls[3]["commands"] == ["r", "r", "l", "l"]
    assert job["chosen_view"]["scan_sequence"] == 2
    assert any("继续转向查找" in event["detail"] for event in job["events"])


@pytest.mark.parametrize("changed", ["generation", "map"])
def test_context_change_during_observation_stops_without_another_motion(search, changed):
    def change_context():
        if changed == "generation":
            search.controller.generation += 1
        else:
            search.manager._map["revision"] += 1
        return visible()

    search.observations([change_context])
    search.start()
    job = search.run()
    assert search.controller.commands == ["0"]
    assert not job["active"] and job["phase"] in {"cancelled", "failed"}
    assert job["forward_steps"] == 0


def test_heartbeat_loss_stops_before_first_write(search):
    search.start()
    search.service.last_heartbeat -= search.service.HEARTBEAT_S + 1
    job = search.run()
    assert job["phase"] == "cancelled" and "心跳" in job["detail"]
    assert search.controller.commands == ["0"]


@pytest.mark.parametrize("state", [{"ultrasonic_state": "NO_ECHO"}, {"sample_age_ms": 351},
                                    {"distance_mm": None}])
def test_invalid_sonar_stops_after_centered_observation_without_forward(search, state):
    search.controller.state.update(state)
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "超声波" in job["detail"]
    assert search.controller.commands == ["l"] * 6 + ["0"]


@pytest.mark.parametrize("result", [{"ok": False, "detail": "missing ACK"},
                                     {"ok": True, "ack": "ACK l", "detail": "no DONE"}])
def test_missing_ack_or_done_never_continues_search(search, result):
    search.controller.result_override = lambda char: result if char == "l" else None
    search.start()
    job = search.run()
    assert job["phase"] == "failed"
    assert search.controller.commands == ["l", "0"] and len(search.calls) == 1 and search.calls[0]["commands"] == []


@pytest.mark.parametrize("changes", [{"firmware": "OUT13_PERIPHERALS_6"},
                                      {"firmware": "OUT13_PERIPHERALS_7"},
                                      {"firmware": "OUT13_PERIPHERALS_8"},
                                      {"firmware": "OUT13_PERIPHERALS_9"},
                                      {"firmware": "OUT13_PERIPHERALS_10"},
                                      {"telemetry_age_s": 4}, {"online": False}])
def test_start_requires_fw11_and_fresh_connected_hardware(search, changes):
    search.controller.state.update(changes)
    with pytest.raises(TeachConflict):
        search.start()
    assert search.controller.commands == [] and search.service.job is None


@pytest.mark.parametrize("changes", [{"continuous_forward": False}, {"cruise_id": None},
                                      {"cruise_id": True}, {"cruise_id": 0x100000000}])
def test_start_requires_continuous_forward_capability_and_valid_cruise_id(search, changes):
    search.controller.state.update(changes)
    with pytest.raises(TeachConflict):
        search.start()
    assert search.controller.commands == [] and search.service.job is None


@pytest.mark.parametrize("changes", [{"motion_epoch": None}, {"motion_epoch": True},
                                      {"motion_epoch": 0x100000000}, {"view_ready": 1},
                                      {"settle_ms": 999}, {"settle_remaining_ms": 1001}])
def test_start_rejects_bad_fw8_view_sync_without_moving(search, changes):
    search.controller.state.update(changes)
    with pytest.raises((TeachConflict, ValueError)):
        search.start()
    assert search.controller.commands == [] and search.service.job is None


def test_near_target_confirmed_without_turn_or_forward(search):
    search.controller.state["distance_mm"] = FORWARD_MIN_MM
    search.observations([visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "completed"
    assert job["chosen_view"] == job["scan_views"][0]
    assert job["return_plan"] is None and job["circle_plan"] is None
    assert search.controller.commands == ["0", "F"]
    assert len(search.calls) == 2 and search.calls[-1]["frame_id"] > search.calls[0]["frame_id"]


def test_rotation_during_inference_invalidates_direction_without_forward(search):
    def moved():
        search.controller.state["motion_epoch"] += 1
        return visible()

    search.observations([moved])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "代次" in job["detail"]
    assert search.controller.commands == ["0"]
    assert job["forward_steps"] == 0 and job["scan_views"] == []


def test_observation_waits_one_second_new_image_and_matching_fw8_epoch(search, monkeypatch):
    search.observations([ABSENT])
    search.start()
    search.service._turn("l")
    assert search.controller.commands == ["l", "l"]
    assert search.service.view_after == search.service.after_motion + 1.0
    assert search.service.expected_motion_epoch == search.controller.state["motion_epoch"] == 2
    search.manager._cooldown_until = 0
    search.clock_value[0] = search.service.after_motion + .5
    search.frame()
    early_frame = search.engine.frame_id
    waiting, release, results, errors = Queue(), threading.Event(), [], []

    def wait(timeout=None):
        waiting.put(True)
        assert release.wait(2), "test did not release synchronization wait"
        release.clear()
        return search.service.cancel_event.is_set()

    def observe():
        try:
            results.append(search.service._observe("手机", None))
        except Exception as exc:
            errors.append(exc)

    monkeypatch.setattr(search.service.cancel_event, "wait", wait)
    monkeypatch.setattr(search.service, "_wait_ready", search.real_ready)
    worker = threading.Thread(target=observe)
    worker.start()
    try:
        waiting.get(timeout=2)
        assert search.service.status()["job"]["phase"] == "waiting_settle"
        assert search.calls == [], "half a second is too early to identify the new heading"
        search.clock_value[0] = search.service.view_after + .1
        release.set()
        waiting.get(timeout=2)
        assert search.service.status()["job"]["phase"] == "waiting_camera"
        assert search.engine.frame_id == early_frame and search.calls == [], "do not reuse a pre-settle image"
        search.controller.state.update(view_ready=False, settle_remaining_ms=300)
        search.frame()
        release.set()
        waiting.get(timeout=2)
        assert search.service.status()["job"]["phase"] == "waiting_sync" and search.calls == []
        search.controller.state.update(view_ready=True, settle_remaining_ms=0,
                                       motion_epoch=search.service.expected_motion_epoch - 1)
        release.set()
        waiting.get(timeout=2)
        assert search.service.status()["job"]["phase"] == "waiting_sync" and search.calls == []
        search.controller.state["motion_epoch"] = search.service.expected_motion_epoch
        search.frame()
        release.set()
        worker.join(2)
        assert not worker.is_alive() and errors == [] and len(results) == 1
        assert len(search.calls) == 1 and search.calls[0]["frame_id"] > early_frame
        assert search.controller.commands == ["l", "l"]
    finally:
        search.service.cancel("test cleanup")
        release.set()
        worker.join(2)


def test_stop_during_inference_never_resurrects_movement(search):
    entered, released = threading.Event(), threading.Event()

    def blocked_model():
        entered.set()
        assert released.wait(2), "test did not release inference"
        return visible()

    search.observations([blocked_model])
    search.start()
    worker = threading.Thread(target=search.run)
    worker.start()
    assert entered.wait(2)
    search.service.stop()
    commands_at_stop = list(search.controller.commands)
    released.set()
    worker.join(2)
    assert not worker.is_alive()
    assert commands_at_stop == ["0"]
    assert search.controller.commands == commands_at_stop + ["0"]
    assert not search.service.active and not search.engine.autonomous_active


def test_stop_cancels_motion_already_queued_at_ble_write_guard(search):
    entered, released = threading.Event(), threading.Event()

    def queued(char):
        if char == "l":
            entered.set()
            assert released.wait(2), "test did not release queued write"

    search.controller.before_write = queued
    search.start()
    worker = threading.Thread(target=search.run)
    worker.start()
    assert entered.wait(2)
    search.service.stop()
    released.set()
    worker.join(2)
    assert not worker.is_alive()
    assert search.controller.commands == ["0", "0"], "queued turn must not survive STOP"
    assert search.service.status()["job"]["phase"] == "cancelled"


def test_watchdog_stops_even_while_visual_model_has_not_returned(search):
    entered, released = threading.Event(), threading.Event()

    def blocked_model():
        entered.set()
        assert released.wait(2)
        return visible()

    search.observations([blocked_model])
    search.start()
    worker = threading.Thread(target=search.run)
    worker.start()
    assert entered.wait(2)
    search.service.last_heartbeat -= search.service.HEARTBEAT_S + 1
    watchdog = threading.Thread(target=search.service._watch)
    watchdog.start()
    watchdog.join(2)
    assert not watchdog.is_alive() and search.service.cancel_event.is_set()
    assert search.controller.commands == ["0"], "watchdog must stop before inference returns"
    released.set()
    worker.join(2)
    assert not worker.is_alive() and search.controller.commands == ["0", "0"]
    assert not search.service.active


def test_default_search_starts_with_image_then_six_group_rounds_continue(search):
    response = search.client.post("/api/auto-search/start", data={
        "table_id": "desk-1", "text": "手机", "operator_confirmed": "true"})
    assert response.status_code == 200
    assert response.json()["job"]["scan_steps"] == 6
    search.observations([ABSENT] * 7 + [visible(), visible()])
    # This test starts via the HTTP route, so avoid real cruise-loop sleeping.
    search.controller.state["distance_mm"] = FORWARD_MIN_MM
    job = search.run()
    assert search.controller.commands == ["l"] * 14 + ["0", "F"]
    assert len(search.calls) == 9 and search.calls[0]["commands"] == []
    assert job["phase"] == "completed" and job["scan_round"] == 2 and job["scan_index"] == 1


def virtual_clock(monkeypatch):
    value = [time.monotonic()]
    clock = SimpleNamespace(monotonic=lambda: value[0],
                            advance=lambda delta: value.__setitem__(0, value[0] + delta))
    monkeypatch.setattr(auto_module, "time", clock)
    monkeypatch.setattr(engine_module, "time", clock)
    return value


def hold_first_camera_wait(search, monkeypatch, condition="camera"):
    """Use the real visual wait once, with fake Event ticks controlled by test."""
    waiting, release = Queue(), threading.Event()
    original_event_wait = search.service.cancel_event.wait

    def wait(timeout=None):
        if search.service.cancel_event.is_set():
            return True
        waiting.put(True)
        assert release.wait(2), "test did not release camera wait"
        release.clear()
        return original_event_wait(0)

    def first_visual(*, visual=False):
        if not visual:
            return search.ready(visual=False)
        search.manager._cooldown_until = 0
        search.settle_clock()
        if condition == "camera":
            search.engine.camera["online"] = False
        else:
            search.frame()
            if condition == "model":
                search.engine.busy = True
            else:
                search.engine.next_run = auto_module.time.monotonic() + 10
        search.service._wait_ready = search.ready
        return search.real_ready(visual=True)

    monkeypatch.setattr(search.service.cancel_event, "wait", wait)
    monkeypatch.setattr(search.service, "_wait_ready", first_visual)
    return waiting, release


def test_camera_outage_exceeds_old_deadline_and_five_minute_budget_then_resumes_same_heading(search, monkeypatch):
    clock = virtual_clock(monkeypatch)
    search.observations([ABSENT] * 4)
    search.start()
    waiting, release = hold_first_camera_wait(search, monkeypatch)
    worker = threading.Thread(target=search.run)
    worker.start()
    try:
        waiting.get(timeout=2)
        assert search.controller.commands == []
        # The initiating page stays connected while the camera is unavailable.
        for elapsed in (20, search.service.MAX_RUNTIME_S + 10):
            clock[0] += elapsed
            state = search.service.status(search.service.job["id"])["job"]
            assert state["active"] and state["phase"] == "waiting_camera"
            search.service._check()
            release.set()
            waiting.get(timeout=2)
            assert search.controller.commands == [], "do not rescan the same heading"
        search.frame()
        release.set()
        worker.join(2)
        assert not worker.is_alive()
        job = search.service.status()["job"]
        assert job["phase"] == "cancelled", job
        assert search.controller.commands == ["l"] * 8 + ["0"]
        assert len(search.calls) == 5, "resumption must observe, not repeat the turn"
    finally:
        search.service.cancel("test cleanup")
        release.set()
        worker.join(2)


def test_stop_while_waiting_for_camera_stops_without_requiring_a_frame(search, monkeypatch):
    search.start()
    waiting, release = hold_first_camera_wait(search, monkeypatch)
    worker = threading.Thread(target=search.run)
    worker.start()
    try:
        waiting.get(timeout=2)
        assert search.service.status()["job"]["phase"] == "waiting_camera"
        search.service.stop()
        assert search.controller.commands == ["0"]
        release.set()
        worker.join(2)
        assert not worker.is_alive() and not search.service.active
        assert search.controller.commands == ["0", "0"]
        assert search.service.status()["job"]["phase"] == "cancelled"
    finally:
        search.service.cancel("test cleanup")
        release.set()
        worker.join(2)


def test_camera_drops_after_inference_retry_observes_same_heading_without_forward(search, monkeypatch):
    def camera_drops():
        search.engine.camera["online"] = False
        return visible()

    def post_inference(predicate, timeout=None):
        if not search.engine.camera["online"]:
            return predicate()
        return search.post_inference_frame(predicate, timeout)

    monkeypatch.setattr(search.engine.cv, "wait_for", post_inference)
    search.observations([camera_drops, ABSENT, ABSENT, ABSENT, ABSENT])
    search.start()
    job = search.run()
    assert job["phase"] == "cancelled", job
    assert len(search.calls) == 6
    assert search.calls[0]["commands"] == search.calls[1]["commands"] == []
    assert search.controller.commands == ["l"] * 8 + ["0"]
    assert job["forward_steps"] == 0 and job["retry_count"] == 1


def test_cancelled_cruise_write_is_not_sent_or_replayed(search):
    def cancel_before_write(char):
        if char == "G":
            search.service.cancel("操作者停止")

    search.controller.before_write = cancel_before_write
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "cancelled", job
    assert search.controller.commands == ["l"] * 6 + ["0"]
    assert len(search.calls) == 5


def test_expired_G_authorization_at_write_lock_gets_new_observation_without_extra_turns(search):
    attempted_frames = []

    def expire_first_start(char):
        if char == "G":
            attempted_frames.append(search.engine.frame_id)
            if len(attempted_frames) == 1:
                # The image's 20-second lifetime has not elapsed; its shorter
                # 12-second movement authorization must still be enforced.
                delta = engine_module.MOVE_CONFIRM_S + 1
                auto_module.time.advance(delta)
                search.service.last_heartbeat += delta

    search.controller.before_write = expire_first_start
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "completed", job
    assert len(attempted_frames) == 2 and attempted_frames[1] > attempted_frames[0]
    assert search.controller.commands == ["l"] * 6 + ["G", "K", "K", "0", "F"]
    assert search.controller.commands.count("G") == 1 and job["retry_count"] == 1
    assert job["forward_steps"] == 1 and len(search.calls) == 6
    assert search.calls[4]["commands"] == search.calls[5]["commands"] == ["l"] * 6
    assert search.calls[5]["frame_id"] > search.calls[4]["frame_id"]
    assert not search.engine.capture_paused and not search.service.images_paused


def test_cruise_timeout_after_write_is_never_retried_even_if_camera_also_drops(search):
    def timeout(char):
        if char == "G":
            search.engine.camera["online"] = False
            return {"ok": False, "code": "timeout", "detail": "指令超时，禁止自动重发"}

    search.controller.result_override = timeout
    search.observations([ABSENT, ABSENT, ABSENT, visible(), visible()])
    search.start()
    job = search.run()
    assert job["phase"] == "failed" and "禁止自动重发" in job["detail"]
    assert search.controller.commands == ["l"] * 6 + ["G", "0"]
    assert len(search.calls) == 5 and job["retry_count"] == 0


def test_bounded_turn_writes_do_not_require_fresh_camera(search):
    def drop_before_turn_write(char):
        if char in "lr":
            search.engine.camera["online"] = False

    search.controller.before_write = drop_before_turn_write
    search.observations([ABSENT] * 4)
    search.start()
    job = search.run()
    assert job["phase"] == "cancelled", job
    assert search.controller.commands == ["l"] * 8 + ["0"]
    assert search.calls[0]["commands"] == []


@pytest.mark.parametrize("condition", ["model", "interval"])
def test_transient_visual_channel_wait_remains_active_then_resumes(search, monkeypatch, condition):
    search.observations([ABSENT] * 4)
    search.start()
    waiting, release = hold_first_camera_wait(search, monkeypatch, condition)
    worker = threading.Thread(target=search.run)
    worker.start()
    try:
        waiting.get(timeout=2)
        state = search.service.status()["job"]
        assert state["active"] and state["phase"] == f"waiting_{condition}"
        assert search.controller.commands == []
        search.engine.busy = False
        search.engine.next_run = 0
        search.frame()
        release.set()
        worker.join(2)
        assert not worker.is_alive()
        assert search.service.status()["job"]["phase"] == "cancelled"
        assert search.controller.commands == ["l"] * 8 + ["0"]
    finally:
        search.service.cancel("test cleanup")
        release.set()
        worker.join(2)


@pytest.mark.parametrize("changed", ["heartbeat", "generation", "map"])
def test_camera_wait_still_cancels_on_control_context_loss(search, monkeypatch, changed):
    clock = virtual_clock(monkeypatch)
    search.start()
    waiting, release = hold_first_camera_wait(search, monkeypatch)
    worker = threading.Thread(target=search.run)
    worker.start()
    try:
        waiting.get(timeout=2)
        if changed == "heartbeat":
            clock[0] += search.service.HEARTBEAT_S + 1
        elif changed == "generation":
            search.controller.generation += 1
        else:
            search.manager._map["revision"] += 1
        release.set()
        worker.join(2)
        assert not worker.is_alive()
        state = search.service.status()["job"]
        assert not state["active"] and state["phase"] == "cancelled", state
        assert search.controller.commands == ["0"]
    finally:
        search.service.cancel("test cleanup")
        release.set()
        worker.join(2)
