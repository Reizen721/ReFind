import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

import refind.engine as engine_module
from refind.config import DEFAULTS
from refind.engine import Engine
from refind.vision import find_target
from test_teach import raw_status


@pytest.fixture
def engine(tmp_path):
    source = Mock()
    source.read.side_effect = AssertionError("no real camera")
    actuator = Mock()
    actuator.generation = 1
    actuator.snapshot.return_value = raw_status(online=True)
    e = Engine({**DEFAULTS, "source": "http", "model_mode": "api", "model_key": "test-only",
                "data_dir": str(tmp_path), "frame_max_age": .2, "model_min_interval": .01},
               source=source, actuator=actuator)
    e.latest = np.full((80, 100, 3), 100, np.uint8)
    e.last_frame = time.monotonic()
    e.camera = {"online": True}
    e.stable = True
    e.frame_id = 1
    e.stamp = "2026-11-28T00:00:00+00:00"
    return e


def observe_with_new_frame(engine, monkeypatch, *, centered=True, alter_scene=False):
    result = {"status": "visible", "centered": centered, "center": [.5, .5], "bbox": [.4, .4, .6, .6], "reason": "unique match"}
    def model(*args):
        if alter_scene:
            with engine.cv:
                engine._invalidate()
        return result
    monkeypatch.setattr("refind.engine.find_target", model)
    def frame():
        time.sleep(.02)
        with engine.cv:
            engine.frame_id += 1
            engine.last_frame = time.monotonic()
            engine.cv.notify_all()
    t = threading.Thread(target=frame)
    t.start()
    try:
        return engine.assist_observe("red cup", None)
    finally:
        t.join()


def test_center_observation_is_single_use_and_never_drives(engine, monkeypatch):
    observed = observe_with_new_frame(engine, monkeypatch)
    assert observed["centered"] and not observed["boundary_enforced"]
    result = engine.assist_step_valid(observed["observation_id"])
    assert result["ok"] and result["command"] == "f"
    assert not engine.assist_step_valid(observed["observation_id"])["ok"]
    assert not engine.stable and engine.current is None
    engine.actuator.command.assert_not_called()
    engine.actuator.forward.assert_not_called()


def test_center_cruise_permission_is_single_use_and_cannot_also_authorize_a_short_step(engine, monkeypatch):
    observed = observe_with_new_frame(engine, monkeypatch)
    result = engine.assist_cruise_valid(observed["observation_id"])
    assert result["ok"] and result["command"] == "G"
    assert not engine.assist_cruise_valid(observed["observation_id"])["ok"]
    assert not engine.assist_step_valid(observed["observation_id"])["ok"]
    engine.actuator.command.assert_not_called()
    engine.actuator.forward.assert_not_called()


@pytest.mark.parametrize("condition", ["off_center", "expired", "new_scene", "connection", "stale", "busy"])
def test_changed_or_noncentral_observation_cannot_step(engine, monkeypatch, condition):
    observation = observe_with_new_frame(engine, monkeypatch, centered=condition != "off_center")
    if condition == "expired": engine.assist_observation["expires"] = 0
    if condition == "new_scene": engine.scene += 1
    if condition == "connection": engine.actuator.generation += 1
    if condition == "stale": engine.last_frame -= 1
    if condition == "busy": engine.busy = True
    assert not engine.assist_step_valid(observation["observation_id"])["ok"]
    engine.actuator.command.assert_not_called()


def test_inference_scene_change_discards_result(engine, monkeypatch):
    with pytest.raises(ValueError, match="识别期间") as error:
        observe_with_new_frame(engine, monkeypatch, alter_scene=True)
    assert not isinstance(error.value, engine_module.ObservationRetry)
    assert engine.assist_observation is None and not engine.busy
    assert engine.store.timeline() == []


@pytest.mark.parametrize("condition", ["offline", "busy", "interval"])
def test_transient_observation_not_ready_is_typed_retry_without_model_call(engine, monkeypatch, condition):
    model = Mock(side_effect=AssertionError("not-ready observation must not call the model"))
    monkeypatch.setattr(engine_module, "find_target", model)
    if condition == "offline":
        engine.camera["online"] = False
    elif condition == "busy":
        engine.busy = True
    else:
        engine.next_run = time.monotonic() + 10
    with pytest.raises(engine_module.ObservationRetry) as error:
        engine.assist_observe("手机")
    assert error.value.code and str(error.value)
    assert engine.assist_observation is None
    engine.actuator.command.assert_not_called()
    model.assert_not_called()


@pytest.mark.parametrize("condition", ["no_new_frame", "old_result", "camera_reconnect"])
def test_inference_transient_frame_failure_can_retry_but_never_authorizes_motion(engine, monkeypatch, condition):
    clock = [time.monotonic()]
    monkeypatch.setattr(engine_module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    result = {"status": "visible", "centered": True, "center": [.5, .5], "reason": "手机"}

    def model(*args):
        if condition == "old_result":
            clock[0] += engine.s["observation_max_age"] + 1
        elif condition == "camera_reconnect":
            engine.camera_epoch += 1
            engine.scene += 1
        return result

    def finish_wait(predicate, timeout=None):
        if condition in {"old_result", "camera_reconnect"}:
            engine.frame_id += 1
            engine.last_frame = clock[0]
        return predicate()

    monkeypatch.setattr(engine_module, "find_target", model)
    monkeypatch.setattr(engine.cv, "wait_for", finish_wait)
    with pytest.raises(engine_module.ObservationRetry) as error:
        engine.assist_observe("手机")
    assert error.value.code and not engine.busy and engine.assist_observation is None
    engine.actuator.command.assert_not_called()


@pytest.mark.parametrize("condition", ["intent", "generation"])
def test_operator_or_connection_change_is_not_a_transient_observation_retry(engine, monkeypatch, condition):
    def model(*args):
        if condition == "intent":
            engine.intent += 1
        else:
            engine.actuator.generation += 1
        return {"status": "visible", "centered": True, "center": [.5, .5], "reason": "手机"}

    def next_frame(predicate, timeout=None):
        engine.frame_id += 1
        engine.last_frame = time.monotonic()
        return predicate()

    monkeypatch.setattr(engine_module, "find_target", model)
    monkeypatch.setattr(engine.cv, "wait_for", next_frame)
    with pytest.raises(ValueError) as error:
        engine.assist_observe("手机")
    assert not isinstance(error.value, engine_module.ObservationRetry)
    assert engine.assist_observation is None and not engine.busy
    engine.actuator.command.assert_not_called()


@pytest.mark.parametrize("mode", ["text", "photo", "both"])
def test_target_payload_accepts_three_inputs_and_validates_geometry(monkeypatch, mode):
    image = np.zeros((80, 100, 3), np.uint8)
    raw = {"status": "visible", "center": [.5, .5], "bbox": [.4, .3, .6, .7], "confidence": .95, "reason": "matching red shape"}
    completion = Mock(return_value=raw)
    monkeypatch.setattr("refind.vision._completion", completion)
    result = find_target(image, "red cup" if mode != "photo" else "", image if mode != "text" else None, DEFAULTS)
    assert result["status"] == "visible" and result["centered"]
    content = completion.call_args.args[2]["messages"][0]["content"]
    assert sum(part["type"] == "image_url" for part in content) == (1 if mode == "text" else 2)
    for invalid in ({"confidence": .5}, {"center": [2, .5]}, {"bbox": [.7, .3, .2, .7]}, {"reason": ""}):
        completion.return_value = {**raw, **invalid}
        assert find_target(image, "cup", None, DEFAULTS)["status"] == "uncertain"
