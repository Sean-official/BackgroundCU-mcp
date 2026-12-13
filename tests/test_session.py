import json
import subprocess
import sys

import pytest
from pydantic import ValidationError

from background_cu_mcp.arguments import TOOLS
from background_cu_mcp.session import SimulatedRuntime, ToolFailure, exclusive_runtime
from background_cu_mcp.simulated import APPLICATION_ID


@pytest.fixture
def runtime(tmp_path):
    instance = SimulatedRuntime(tmp_path)
    yield instance
    instance.shutdown()


def action(runtime, kind, observation, **values):
    args = TOOLS[kind][0].model_validate({"window_id": observation["window_id"], "frame_id": observation["frame_id"], **values})
    return runtime.action(kind, args.model_dump())


def open_editor(runtime):
    first = runtime.open_session(APPLICATION_ID)
    clicked = action(runtime, "click", first.metadata["observation"], x=100, y=140)
    return clicked


def test_only_simulated_application_is_available(runtime):
    assert runtime.list_apps().metadata["execution_kind"] == "simulated"
    with pytest.raises(ToolFailure, match="OUT_OF_SCOPE"):
        runtime.open_session("notepad")
    opened = runtime.open_session(APPLICATION_ID)
    assert opened.png.startswith(b"\x89PNG\r\n\x1a\n")
    assert opened.metadata["observation"]["width"] == 640
    assert runtime.open_session(APPLICATION_ID).metadata["session_id"] == opened.metadata["session_id"]


def test_single_actions_insert_unicode_and_edit_at_caret(runtime):
    editor = open_editor(runtime)
    typed = action(runtime, "type_text", editor.metadata["observation"], text="A中文🙂Z")
    assert runtime.form.text == "A中文🙂Z"
    left = action(runtime, "press_key", typed.metadata["observation"], key="ArrowLeft")
    removed = action(runtime, "press_key", left.metadata["observation"], key="Backspace")
    assert runtime.form.text == "A中文Z"
    assert runtime.form.action_count == 4
    assert removed.metadata["last_action"]["dispatch_state"] == "SENT"
    assert removed.metadata["last_action"]["effect_state"] == "NOT_EVALUATED"
    assert removed.metadata["observation"]["input_ready"] is True


def test_consumed_frame_replays_receipt_without_input_or_new_frame(runtime):
    first = runtime.open_session(APPLICATION_ID)
    observation = first.metadata["observation"]
    sent = action(runtime, "click", observation, x=100, y=140)
    repeated = action(runtime, "click", observation, x=100, y=140)
    assert runtime.form.action_count == 1
    assert repeated.metadata["replayed"] is True
    assert repeated.metadata["action"]["action_id"] == sent.metadata["action"]["action_id"]
    assert repeated.png is None and repeated.metadata["observation"] is None
    with pytest.raises(ToolFailure, match="FRAME_CONSUMED"):
        action(runtime, "click", observation, x=110, y=140)


def test_refresh_and_foreign_window_reject_before_dispatch(runtime):
    first = runtime.open_session(APPLICATION_ID)
    refreshed = runtime.get_state()
    with pytest.raises(ToolFailure, match="STALE_FRAME"):
        action(runtime, "click", first.metadata["observation"], x=100, y=140)
    foreign = {**refreshed.metadata["observation"], "window_id": "w_foreign"}
    with pytest.raises(ToolFailure, match="OUT_OF_SCOPE"):
        action(runtime, "click", foreign, x=100, y=140)
    assert runtime.form.action_count == 0


def test_no_implicit_focus_or_outside_click(runtime):
    observation = runtime.open_session(APPLICATION_ID).metadata["observation"]
    with pytest.raises(ToolFailure, match="FOCUS_CHANGED"):
        action(runtime, "type_text", observation, text="hello")
    with pytest.raises(ToolFailure, match="OUT_OF_SCOPE"):
        action(runtime, "click", observation, x=800, y=140)
    assert runtime.form.action_count == 0


def test_cancel_survives_new_observation_and_close_is_idempotent(runtime):
    editor = open_editor(runtime)
    session_id = editor.metadata["session_id"]
    assert runtime.cancel(session_id).metadata["session_state"] == "CANCELLED"
    with pytest.raises(ToolFailure, match="CANCELLED"):
        runtime.open_session(APPLICATION_ID)
    after = runtime.get_state()
    assert after.metadata["observation"]["input_ready"] is False
    with pytest.raises(ToolFailure, match="CANCELLED"):
        action(runtime, "type_text", after.metadata["observation"], text="must not appear")
    assert runtime.form.text == ""
    assert runtime.close_session(session_id).metadata["cleanup"]["native_resources"] == "NOT_CREATED"
    assert runtime.close_session(session_id).metadata["session_state"] == "CLOSED"


def test_partial_input_stays_unknown_across_observation_close_and_restart(tmp_path, monkeypatch):
    runtime = SimulatedRuntime(tmp_path)
    editor = open_editor(runtime)
    session_id = editor.metadata["session_id"]

    def partial(kind, args):
        runtime.form.text = args["text"][:1]
        raise RuntimeError("exception contents must not leave the runtime")

    monkeypatch.setattr(runtime.form, "apply", partial)
    failed = action(runtime, "type_text", editor.metadata["observation"], text="partial")
    assert failed.metadata["error"]["code"] == "ACTION_UNKNOWN"
    assert failed.metadata["dispatch_state"] == "UNKNOWN"
    fresh = runtime.get_state()
    with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
        action(runtime, "type_text", fresh.metadata["observation"], text="replay")
    assert runtime.form.text == "p"
    runtime.cancel(session_id)
    runtime.close_session(session_id)
    runtime.shutdown()
    recovered = SimulatedRuntime(tmp_path)
    try:
        assert recovered.get_state(include_image=False).metadata["last_action"]["dispatch_state"] == "UNKNOWN"
        with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
            recovered.open_session(APPLICATION_ID)
    finally:
        recovered.shutdown()


def test_failed_after_image_preserves_sent_receipt_and_blocks_input(runtime, monkeypatch):
    editor = open_editor(runtime)
    capture = runtime.form.capture

    def fail_after_input():
        if runtime.form.text:
            raise OSError("raw diagnostic")
        return capture()

    monkeypatch.setattr(runtime.form, "capture", fail_after_input)
    reply = action(runtime, "type_text", editor.metadata["observation"], text="arrived")
    assert reply.metadata["error"]["code"] == "POST_CAPTURE_FAILED"
    assert reply.metadata["dispatch_state"] == "SENT"
    assert reply.metadata["session_state"] == "NEEDS_REVIEW"
    monkeypatch.setattr(runtime.form, "capture", capture)
    observed = runtime.get_state()
    assert observed.metadata["observation"]["input_ready"] is False
    with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
        action(runtime, "press_key", observed.metadata["observation"], key="Enter")


def test_crash_after_durable_intent_becomes_unknown(tmp_path):
    program = """
import os, sys
from pathlib import Path
from background_cu_mcp.arguments import Click
from background_cu_mcp.session import SimulatedRuntime
from background_cu_mcp.simulated import APPLICATION_ID
runtime = SimulatedRuntime(Path(sys.argv[1]))
observation = runtime.open_session(APPLICATION_ID).metadata['observation']
runtime.form.apply = lambda *args: os._exit(17)
runtime.action('click', Click(window_id=observation['window_id'], frame_id=observation['frame_id'], x=100, y=140).model_dump())
"""
    result = subprocess.run([sys.executable, "-c", program, str(tmp_path)], stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=15)
    assert result.returncode == 17
    recovered = SimulatedRuntime(tmp_path)
    try:
        state = recovered.get_state(include_image=False).metadata
        assert state["session_state"] == "NEEDS_REVIEW"
        assert state["last_action"]["dispatch_state"] == "UNKNOWN"
        with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
            recovered.open_session(APPLICATION_ID)
    finally:
        recovered.shutdown()


def test_lost_live_session_is_not_reconstructed(tmp_path):
    original = SimulatedRuntime(tmp_path)
    session_id = original.open_session(APPLICATION_ID).metadata["session_id"]
    original.db.close()
    recovered = SimulatedRuntime(tmp_path)
    try:
        assert recovered.get_state(session_id, include_image=False).metadata["session_state"] == "NEEDS_REVIEW"
        with pytest.raises(ToolFailure, match="SESSION_LOST"):
            recovered.get_state(session_id)
        recovered.close_session(session_id)
    finally:
        recovered.shutdown()


def test_plaintext_is_not_in_action_metadata_or_ledger(runtime):
    editor = open_editor(runtime)
    text = "unique-sensitive-marker-12345"
    reply = action(runtime, "type_text", editor.metadata["observation"], text=text)
    requests = [dict(row) for row in runtime.db.execute("SELECT request, record FROM actions")]
    assert text not in json.dumps(requests)
    assert text not in json.dumps(reply.metadata)
    assert "text_sha256" in requests[-1]["request"]


def test_one_server_per_state_directory(tmp_path):
    with exclusive_runtime(tmp_path):
        with pytest.raises(ToolFailure, match="RUNTIME_BUSY"):
            with exclusive_runtime(tmp_path):
                pytest.fail("A second server acquired the same runtime")


def test_external_arguments_are_strict_and_do_not_accept_authority():
    with pytest.raises(ValidationError):
        TOOLS["open_session"][0].model_validate({"application_id": APPLICATION_ID, "approved": True})
    with pytest.raises(ValidationError):
        TOOLS["click"][0].model_validate({"window_id": "w", "frame_id": "f", "x": True, "y": 1})
    with pytest.raises(ValidationError):
        TOOLS["type_text"][0].model_validate({"window_id": "w", "frame_id": "f", "text": "hello\nEnter"})
