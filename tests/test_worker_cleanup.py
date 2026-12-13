from pathlib import Path
from types import SimpleNamespace
import json
import sys

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="native cleanup uses Windows process identities")
def test_bounded_worker_shutdown_never_terminates_gui_or_claims_its_release(tmp_path, monkeypatch):
    import psutil
    import background_cu_mcp.worker as worker
    import background_cu_mcp.win32 as win32
    terminated = []
    exited = {123: False, 124: False}
    module = str((tmp_path / "python.exe").resolve())

    def process(pid):
        return SimpleNamespace(create_time=lambda: {123: 1.0, 124: 2.0, 200: 3.0}[pid],
            exe=lambda: module, is_running=lambda: True,
            terminate=lambda: (terminated.append(pid), exited.__setitem__(pid, True)))
    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(worker, "recover_close", lambda *args: False)
    monkeypatch.setattr(win32, "Desktop", lambda: SimpleNamespace(released=lambda name: (False, 5)))
    surface = worker.NativeSurface.__new__(worker.NativeSurface)
    surface.closed, surface.cleanup, surface.broken = False, None, False
    surface.directory, surface.desktop = tmp_path, "owned-private"
    surface.binding = {"pid": 200, "created": 3.0}
    surface.worker_identity = {"pid": 123, "created": 1.0, "executable": module}
    surface.launcher_identity = {"pid": 124, "created": 2.0, "executable": module}
    surface.rpc = lambda *args: {"released": False}
    surface.connection = SimpleNamespace(close=lambda: None)
    surface.process = SimpleNamespace(join=lambda timeout: None, is_alive=lambda: not exited[124])
    surface._lock = SimpleNamespace(__exit__=lambda *args: None)
    cleanup = surface.close()
    assert terminated == [123, 124]
    assert 200 not in terminated
    assert cleanup["worker_released"] is True and cleanup["forced_owned_worker"] is True
    assert cleanup["application_released"] is False and cleanup["desktop_released"] is False
    assert cleanup["confirmed"] is False and surface.closed is False


def test_recheck_keeps_application_pending_until_recorded_child_exits(tmp_path, monkeypatch):
    import psutil
    from background_cu_mcp import win32, worker

    alive = {32}

    def process(pid):
        if pid not in alive:
            raise psutil.NoSuchProcess(pid)
        return SimpleNamespace(create_time=lambda: 2.0, is_running=lambda: True)

    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(win32, "Desktop", lambda: SimpleNamespace(released=lambda name: (True, 2)))
    binding = {"pid": 31, "created": 1.0, "desktop": "owned-private"}
    (tmp_path / "binding.json").write_text(json.dumps(binding), encoding="utf-8")
    (tmp_path / "close-intent.json").write_text(json.dumps(
        {**binding, "descendants": [{"pid": 32, "created": 2.0}]}), encoding="utf-8")
    previous = {"confirmed": False, "application_released": False,
                "desktop": "owned-private", "worker_released": True}

    checked = worker.observe_cleanup(tmp_path, previous)
    assert checked["desktop_released"] and checked["worker_released"]
    assert not checked["confirmed"] and not checked["application_released"]
    alive.clear()
    assert worker.observe_cleanup(tmp_path, checked)["confirmed"]
    assert not previous["confirmed"]


def test_startup_waits_for_client_content_when_only_window_chrome_is_painted(monkeypatch):
    from background_cu_mcp import worker

    samples = iter([{"png": b"chrome", "startup_content_visible": False},
                    {"png": b"client", "startup_content_visible": True}])
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: 0, sleep=lambda seconds: None))
    window = SimpleNamespace(capture=lambda *, check_startup_content: next(samples))
    assert worker.capture_startup(window) == {"png": b"client"}
