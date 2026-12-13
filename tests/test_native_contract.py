import json
from pathlib import Path
from types import SimpleNamespace
import sys
import threading

import pytest

from background_cu_mcp.arguments import TOOLS
from background_cu_mcp.review import review_action
from background_cu_mcp.session import NotDispatched, SimulatedRuntime, ToolFailure, UnavailableBeforeLaunch, exclusive_file
from background_cu_mcp.worker import NativeSurface, load_catalog


def opened(runtime):
    observation = runtime.open_session("simulated-form").metadata["observation"]
    args = TOOLS["click"][0](window_id=observation["window_id"], frame_id=observation["frame_id"], x=100, y=140).model_dump()
    return args


@pytest.mark.skipif(sys.platform != "win32", reason="Current Windows known-folders lookup")
def test_launch_uses_actual_user_configuration_and_keeps_session_temp(tmp_path, monkeypatch):
    from win32com.shell import shell, shellcon
    from background_cu_mcp.authorization import CURRENT_USER_PROFILE
    from background_cu_mcp.worker import launch_environment

    user = tmp_path / "user"
    paths = {shell.FOLDERID_Profile: user, shell.FOLDERID_RoamingAppData: user / "Roaming",
             shell.FOLDERID_LocalAppData: user / "Local"}
    for folder in paths.values():
        folder.mkdir(exist_ok=True)

    def known_folder(folder, flags, token):
        assert flags == shellcon.KF_FLAG_NO_PACKAGE_REDIRECTION and token == 0
        return str(paths[folder])

    monkeypatch.setattr(shell, "SHGetKnownFolderPath", known_folder)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "packaged"))
    monkeypatch.setenv("PROFILE_TEST_PRIVATE_TOKEN", "test-secret")
    directory = tmp_path / "session"
    directory.mkdir()
    environment = launch_environment(directory, CURRENT_USER_PROFILE)
    assert environment["USERPROFILE"] == environment["HOME"] == str(user)
    assert environment["APPDATA"] == str(user / "Roaming")
    assert environment["LOCALAPPDATA"] == str(user / "Local")
    assert environment["TEMP"] == environment["TMP"] == str(directory / "temp")
    assert "PROFILE_TEST_PRIVATE_TOKEN" not in environment
    assert (directory / "Desktop").is_dir() and not (directory / "profile").exists()
    assert not (user / "Desktop").exists()


def test_post_input_readback_reselects_owned_window_during_dialog_transition(monkeypatch):
    from background_cu_mcp import worker
    from background_cu_mcp.win32 import NativeFailure

    modal = SimpleNamespace(capture=lambda: {"hwnd": 12})
    attempts = iter((NativeFailure("WINDOW_REQUIRED"), NativeFailure("FOCUS_CHANGED"), modal))
    waits = []

    def select():
        item = next(attempts)
        if isinstance(item, NativeFailure):
            raise item
        return item

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    assert worker.capture_after_input(SimpleNamespace(select=select)) == (modal, {"hwnd": 12})
    assert waits == [.08, .08]

    def foreign():
        raise NativeFailure("OUT_OF_SCOPE")

    with pytest.raises(NativeFailure, match="OUT_OF_SCOPE"):
        worker.capture_after_input(SimpleNamespace(select=foreign))
    assert waits == [.08, .08]


def test_post_input_waits_for_a_slow_owned_dialog_without_another_action(monkeypatch):
    from background_cu_mcp import worker
    from background_cu_mcp.win32 import NativeFailure

    waits = []
    modal = SimpleNamespace(capture=lambda: {"hwnd": 12})

    def select():
        if sum(waits) < 1.6:
            raise NativeFailure("FRAME_CHANGED")
        return modal

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    assert worker.capture_after_input(SimpleNamespace(select=select)) == (modal, {"hwnd": 12})
    assert 1.6 <= sum(waits) < 3


def test_trusted_no_dispatch_stays_retryable_but_does_not_replay(tmp_path, monkeypatch):
    runtime = SimulatedRuntime(tmp_path)
    try:
        args = opened(runtime)
        def reject(*unused):
            raise NotDispatched("FRAME_CHANGED")
        monkeypatch.setattr(runtime.form, "apply", reject)
        failed = runtime.action("click", args)
        assert failed.metadata["dispatch_state"] == "NOT_SENT"
        assert failed.metadata["session_state"] == "READY"
        assert runtime.db.execute("SELECT state FROM actions").fetchone()["state"] == "NOT_SENT"
        repeated = runtime.action("click", args)
        assert repeated.metadata["replayed"] is True
        assert repeated.metadata["error"]["code"] == "FRAME_CHANGED"
        assert runtime.form.action_count == 0
    finally:
        runtime.shutdown()


def test_inflight_cancel_is_not_overwritten_on_successful_dispatch(tmp_path, monkeypatch):
    runtime = SimulatedRuntime(tmp_path)
    try:
        args = opened(runtime)
        original = runtime.form.apply
        entered, release = threading.Event(), threading.Event()
        def delayed(*values):
            entered.set()
            assert release.wait(5)
            original(*values)
        monkeypatch.setattr(runtime.form, "apply", delayed)
        result = {}
        thread = threading.Thread(target=lambda: result.update(reply=runtime.action("click", args)))
        thread.start()
        assert entered.wait(5)
        session_id = runtime.live_id
        assert runtime.get_state(include_image=False).metadata["session_state"] == "IN_FLIGHT"
        assert runtime.get_state().metadata["observation"] is None
        runtime.cancel(session_id)
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert result["reply"].metadata["session_state"] == "CANCELLED"
        assert result["reply"].metadata["observation"]["input_ready"] is False
    finally:
        runtime.shutdown()


def test_failed_cleanup_does_not_claim_closed_or_release_session(tmp_path, monkeypatch):
    runtime = SimulatedRuntime(tmp_path)
    try:
        opened(runtime)
        close = runtime.form.close
        monkeypatch.setattr(runtime.form, "close", lambda: {"confirmed": False, "application_released": False})
        result = runtime.close_session(runtime.live_id).metadata
        assert result["session_state"] == "NEEDS_REVIEW"
        assert result["error"]["code"] == "CLEANUP_REQUIRED"
        assert runtime.form is not None
        monkeypatch.setattr(runtime.form, "close", close)
    finally:
        runtime.shutdown()


def test_state_poll_confirms_delayed_cleanup_without_sending_another_close(tmp_path, monkeypatch):
    from background_cu_mcp.session import NativeRuntime
    from background_cu_mcp import worker

    runtime = NativeRuntime(tmp_path, {}, tmp_path / "execution.lock")
    waiting = {"confirmed": False, "worker_released": True, "application_released": False,
               "desktop_released": False, "desktop": "BackgroundCU-owned"}
    verified = {**waiting, "confirmed": True, "application_released": True, "desktop_released": True}
    with runtime.db:
        runtime.db.execute("INSERT INTO sessions(id,app,window,state) VALUES(?,?,?,'NEEDS_REVIEW')",
                           ("test", "owned", "window"))
        runtime.db.execute("INSERT INTO cleanup VALUES(?,?)", ("test", json.dumps(waiting)))
    calls = []

    def observe(directory, previous):
        calls.append((directory, previous))
        return verified

    monkeypatch.setattr(worker, "observe_cleanup", observe)
    try:
        found = runtime.get_state("test", include_image=False).metadata
        assert found["session_state"] == "CLOSED" and found["cleanup"] == verified
        assert runtime.get_state("test", include_image=False).metadata["session_state"] == "CLOSED"
        assert calls == [(tmp_path / "sessions" / "test", waiting)]
    finally:
        runtime.shutdown()


def test_local_review_only_unblocks_new_sessions_and_preserves_unknown(tmp_path, monkeypatch):
    class NativeLedger(SimulatedRuntime):
        execution_kind = "background_win32"

    def uncertain(*unused):
        raise ToolFailure("ACTION_TIMEOUT")

    runtime = NativeLedger(tmp_path)
    try:
        args = opened(runtime)
        session_id = runtime.live_id
        monkeypatch.setattr(runtime.form, "apply", uncertain)
        unknown = runtime.action("click", args).metadata["last_action"]
        action_id = unknown["action_id"]
        with pytest.raises(ToolFailure, match="CLEANUP_REQUIRED"):
            review_action(tmp_path, action_id)
        monkeypatch.setattr(runtime.form, "close", lambda: {"confirmed": True,
            "application_released": True, "worker_released": True, "desktop_released": True})
        assert runtime.close_session(session_id).metadata["session_state"] == "CLOSED"
    finally:
        runtime.shutdown()

    with pytest.raises(ToolFailure, match="UNKNOWN_ACTION_REQUIRED"):
        review_action(tmp_path, "other-action", operator_note="Only transient selection was observed.")
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert review_action(tmp_path, action_id) is False
    runtime = NativeLedger(tmp_path)
    try:
        with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
            runtime.open_session("simulated-form")
    finally:
        runtime.shutdown()

    assert review_action(tmp_path, action_id, operator_note="Only transient selection was observed.") is True
    runtime = NativeLedger(tmp_path)
    try:
        fresh = opened(runtime)
        assert runtime.live_id != session_id
        assert runtime.get_state(session_id, include_image=False).metadata["last_action"] == unknown
        assert runtime.action("click", args).metadata["error"]["code"] == "ACTION_UNKNOWN"
        monkeypatch.setattr(runtime.form, "apply", uncertain)
        assert runtime.action("click", fresh).metadata["error"]["code"] == "ACTION_UNKNOWN"
        with pytest.raises(ToolFailure, match="ACTION_UNKNOWN"):
            runtime.open_session("simulated-form")
    finally:
        runtime.shutdown()


def test_execution_modes_cannot_relabel_saved_records(tmp_path):
    runtime = SimulatedRuntime(tmp_path)
    runtime.shutdown()
    class OtherRuntime(SimulatedRuntime):
        execution_kind = "background_win32"
    with pytest.raises(ToolFailure, match="MODE_CONFLICT"):
        OtherRuntime(tmp_path)


def test_confirmed_prelaunch_unavailability_allows_external_fallback(tmp_path):
    class UnavailableRuntime(SimulatedRuntime):
        def create_surface(self, *args):
            raise UnavailableBeforeLaunch("APPLICATION_IN_USE", {"confirmed": True, "launch_not_attempted": True,
                "application_released": True, "worker_released": True, "desktop_released": True})
    runtime = UnavailableRuntime(tmp_path)
    try:
        failed = runtime.open_session("simulated-form").metadata
        assert failed["dispatch_state"] == "NOT_SENT" and failed["session_state"] == "CLOSED"
        assert failed["error"]["next_step"] == "foreground_fallback"
        assert failed["cleanup"]["launch_not_attempted"] is True
        assert runtime.form is None and runtime.live_id is None
        assert runtime.db.execute("SELECT COUNT(*) FROM actions").fetchone()[0] == 0
    finally:
        runtime.shutdown()


def test_busy_execution_lock_confirms_no_launch(tmp_path):
    lock = tmp_path / "executor.lock"
    directory = tmp_path / "session"
    with exclusive_file(lock), pytest.raises(UnavailableBeforeLaunch, match="RUNTIME_BUSY") as error:
        NativeSurface({}, directory, lock)
    assert error.value.next_step == "observe"
    assert error.value.cleanup["launch_not_attempted"] is True
    assert not any(directory.iterdir())


def test_catalog_rejects_launch_scripts_and_model_authority(tmp_path):
    path = tmp_path / "catalog.json"
    path.write_text(json.dumps({"schema": 1, "allow_fixture": True, "applications": [{"application_id": "a", "name": "a", "executable": "x.exe", "sha256": "x", "arguments": ["-c", "code"]}]}))
    with pytest.raises(Exception, match="INVALID_CATALOG"):
        load_catalog(path)
    path.write_text(json.dumps({"schema": 1, "allow_fixture": True, "applications": []}))
    assert list(load_catalog(path)) == ["win32-fixture"]


def test_primary_window_replacement_requires_one_verified_root(tmp_path, monkeypatch):
    from background_cu_mcp import win32, worker

    api = object()
    executable = tmp_path / "app.exe"
    primary = win32.Window.__new__(win32.Window)
    primary.pid, primary.created, primary.executable = 10, 12, executable
    primary.api, primary.desktop, primary.desktop_handle, primary.root = api, "private", 4, 100
    primary.cancel_file = tmp_path / "cancel.flag"
    identities = []
    primary.check_process = lambda: identities.append("checked")
    roots = [100]

    def visible_roots(actual_api, handle, pid):
        assert (actual_api, handle, pid) == (api, 4, 10)
        return roots

    candidate = SimpleNamespace(root=200, check=lambda: identities.append("verified"))

    def new_window(pid, created, path, desktop, hwnd, handle, cancel_file):
        assert (pid, created, path, desktop, hwnd, handle, cancel_file) == (
            10, 12, executable, "private", 200, 4, primary.cancel_file)
        return candidate

    monkeypatch.setattr(win32, "primary_windows", visible_roots)
    monkeypatch.setattr(win32, "Window", new_window)
    binding = {"pid": 10, "created": 12, "executable": str(executable), "desktop": "private", "hwnd": 100}
    (tmp_path / "binding.json").write_text(json.dumps(binding), encoding="utf-8")
    owned = worker.OwnedWindows(primary, None, tmp_path)
    assert owned.select() is primary
    for candidates in ([], [200, 201]):
        roots[:] = candidates
        with pytest.raises(win32.NativeFailure, match="WINDOW_REQUIRED"):
            owned.select()
        assert json.loads((tmp_path / "binding.json").read_text()) == binding
    roots[:] = [200]
    assert owned.select() is candidate
    assert identities[-2:] == ["checked", "verified"]
    assert json.loads((tmp_path / "binding.json").read_text()) == {**binding, "hwnd": 200}


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 helper ownership")
def test_authorized_helper_is_pinned_to_owned_desktop(tmp_path, monkeypatch):
    import psutil
    import win32con
    import win32gui
    import win32process
    from background_cu_mcp import win32, worker

    image = tmp_path / "helper.exe"
    catalog = tmp_path / "applications.json"
    catalog.write_text(json.dumps({"schema": 1, "applications": [{
        "application_id": "app", "name": "App", "executable": str(tmp_path / "app.exe"),
        "sha256": "primary", "helper": {"executable": str(image), "sha256": "helper"},
    }]}), encoding="utf-8")
    helper = load_catalog(catalog)["app"]["helper"]
    members = [100, 101, 102, 103]
    primary = SimpleNamespace(pid=10, created=1, desktop="private", desktop_handle=2,
        cancel_file=tmp_path / "cancel.flag", check=lambda: None,
        api=SimpleNamespace(windows=lambda handle: members))
    primary.current_root = lambda: primary
    child = SimpleNamespace(pid=11, ppid=lambda: primary.pid, exe=lambda: str(image), create_time=lambda: 2)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(children=lambda: [child]))
    monkeypatch.setattr(win32gui, "IsWindowVisible", lambda hwnd: True)
    monkeypatch.setattr(win32gui, "GetWindow", lambda hwnd, relation: 0)
    styles = {(102, win32con.GWL_STYLE): win32con.WS_CHILD,
              (103, win32con.GWL_EXSTYLE): win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT}
    monkeypatch.setattr(win32gui, "GetWindowLong", lambda hwnd, kind: styles.get((hwnd, kind), 0))
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda hwnd: (1, 10 if hwnd == 100 else 11))
    checks = []
    monkeypatch.setattr(worker, "verify_image", lambda path, stamp: checks.append((path, stamp)))
    monkeypatch.setattr(win32, "Window", lambda pid, created, path, desktop, root, *unused:
        SimpleNamespace(pid=pid, root=root, check=lambda: None))
    windows = worker.OwnedWindows(primary, helper, tmp_path)

    assert windows.select().root == 101
    assert windows.select().pid == 11
    assert checks == [(image, "helper")]
    assert json.loads((tmp_path / "helper-bindings.json").read_text())[0]["hwnd"] == 101

    members.remove(101)
    samples = iter((0, 2))
    monkeypatch.setattr(worker.time, "monotonic", lambda: next(samples))
    with pytest.raises(win32.NativeFailure, match="WINDOW_REQUIRED"):
        windows.select()


def test_pipe_classifies_only_trusted_zero_dispatch_as_not_sent():
    class Pipe:
        def send(self, value):
            pass
        def poll(self, seconds):
            return True
        def recv(self):
            return {"error": "FRAME_CHANGED", "sent": 0}
    surface = NativeSurface.__new__(NativeSurface)
    surface.broken, surface.closed, surface.connection = False, False, Pipe()
    with pytest.raises(NotDispatched, match="FRAME_CHANGED"):
        surface.rpc("apply", kind="click", args={})


def test_queued_click_stops_after_partial_enqueue(tmp_path):
    from background_cu_mcp.win32 import NativeFailure, Window

    window = Window.__new__(Window)
    window.cancel_file = tmp_path / "cancel.flag"
    window.prepared = (100, 101, (20, 30), (100, 110))
    window.preflight = lambda *unused: None
    window.private_focus = lambda *unused: None
    window.check = lambda hwnd: None
    queued = []

    def post(hwnd, message, flags, position):
        assert hwnd == 101
        if message == 0x202:
            return False
        queued.append(message)
        return True

    window.user = SimpleNamespace(PostMessageW=post)
    with pytest.raises(NativeFailure, match="POST_MESSAGE_FAILED"):
        window.apply("click", {"button": "left", "click_count": 2}, None)
    assert queued == [0x200, 0x201]
    assert window.sent == 3  # Focus plus both queued messages are possible effects.


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 identity contract")
def test_target_membership_requires_owned_desktop_and_process(monkeypatch, tmp_path):
    import psutil
    import win32gui
    import win32process
    from background_cu_mcp.win32 import NativeFailure, Window
    window = Window.__new__(Window)
    window.pid, window.created, window.executable = 123, 1.0, (tmp_path / "app.exe").resolve()
    window.desktop, window.root, window.desktop_handle = "private", 100, 7
    members = [100]
    window.api = SimpleNamespace(check=lambda name: None, windows=lambda handle: members)
    monkeypatch.setattr(psutil, "Process", lambda pid: SimpleNamespace(create_time=lambda: 1.0, exe=lambda: str(window.executable)))
    monkeypatch.setattr(win32gui, "IsWindow", lambda handle: True)
    monkeypatch.setattr(win32gui, "GetAncestor", lambda handle, flag: 100)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda handle: (9, 123))
    window.check(101)
    members.clear()
    with pytest.raises(NativeFailure, match="DESKTOP_IDENTITY_CHANGED"):
        window.check(101)
    members.append(100)
    monkeypatch.setattr(win32process, "GetWindowThreadProcessId", lambda handle: (9, 999))
    with pytest.raises(NativeFailure, match="WINDOW_IDENTITY_CHANGED"):
        window.check(101)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows error code contract")
def test_access_denied_is_not_desktop_release():
    import ctypes
    from background_cu_mcp.win32 import Desktop
    api = Desktop.__new__(Desktop)
    def denied(*unused):
        ctypes.set_last_error(5)
        return 0
    api.user = SimpleNamespace(OpenDesktopW=denied)
    assert api.released("private") == (False, 5)
    def absent(*unused):
        ctypes.set_last_error(2)
        return 0
    api.user.OpenDesktopW = absent
    assert api.released("private") == (True, 2)
