"""Serial real Win32 acceptance through MCP. No model API or foreground input."""

import argparse
import asyncio
import base64
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid

from mcp import Client
from mcp.client.stdio import StdioServerParameters


def read_json(path):
    deadline = time.monotonic() + .3
    while True:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (PermissionError, FileNotFoundError, json.JSONDecodeError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(.005)


class InputMonitor:
    def __init__(self):
        self.stop = threading.Event()
        self.samples = 0
        self.changes = 0
        self.errors = 0
        self.components = {"foreground": 0, "focus": 0, "cursor": 0}

    def snapshot(self):
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.GetForegroundWindow.restype = wintypes.HWND
        point = wintypes.POINT()
        user.GetCursorPos(ctypes.byref(point))
        class Info(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD),
                        *[(name, wintypes.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")], ("rect", wintypes.RECT)]
        info = Info(size=ctypes.sizeof(Info))
        if not user.GetGUIThreadInfo(0, ctypes.byref(info)):
            raise OSError
        return int(user.GetForegroundWindow() or 0), int(info.focus or 0), point.x, point.y

    def __enter__(self):
        self.initial = self.snapshot()
        def sample():
            while not self.stop.wait(.01):
                try:
                    current = self.snapshot()
                    self.changes += current != self.initial
                    self.components["foreground"] += current[0] != self.initial[0]
                    self.components["focus"] += current[1] != self.initial[1]
                    self.components["cursor"] += current[2:] != self.initial[2:]
                    self.samples += 1
                except OSError:
                    self.errors += 1
        self.thread = threading.Thread(target=sample, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *unused):
        self.stop.set()
        self.thread.join(2)


async def run_case(root, directory, case):
    state_dir = directory / case
    params = StdioServerParameters(command=sys.executable, args=["-X", "utf8", "-m", "background_cu_mcp", "--win32",
        "--state-dir", str(state_dir), "--catalog", str(root / "config/applications.json"),
        "--execution-lock", str(root / ".runtime/execution.lock")], cwd=root)
    result = {"case": case, "execution_kind": "background_win32", "passed": False}
    history = []
    session_id = None
    async with Client(params, read_timeout_seconds=30) as client:
        async def call(name, values=None, allow_error=False):
            response = await client.call_tool(name, values or {})
            metadata = response.structured_content
            images = []
            for block in response.content:
                if block.type == "image":
                    image_dir = state_dir / "client-images"
                    image_dir.mkdir(exist_ok=True)
                    path = image_dir / f"{len(history):03d}.png"
                    with path.open("xb") as stream:
                        stream.write(base64.b64decode(block.data, validate=True))
                    images.append(str(path))
            history.append({"tool": name, "metadata": metadata, "images": images, "is_error": response.is_error})
            if response.is_error and not allow_error:
                raise RuntimeError(metadata["error"]["code"])
            return metadata
        try:
            opened = await call("open_session", {"application_id": "win32-fixture"})
            session_id = opened["session_id"]
            observation = opened["observation"]
            fixture = state_dir / "sessions" / session_id
            facts = read_json(fixture / "ready.json")
            left, top, unused, unused = facts["root_rect"]
            def point(name, bottom=False):
                rect = facts["controls"][name]
                return {"x": rect[0] + 20 - left, "y": rect[3] - 15 - top if bottom else (rect[1] + rect[3]) // 2 - top}
            async def act(name, **values):
                nonlocal observation
                for attempt in range(3):
                    response = await call(name, {"window_id": observation["window_id"], "frame_id": observation["frame_id"], **values}, allow_error=True)
                    if not response["error"]:
                        observation = response["observation"]
                        return response
                    if response.get("dispatch_state") != "NOT_SENT" or response["error"]["code"] not in {"STALE_FRAME", "FRAME_CHANGED", "FOCUS_CHANGED"}:
                        raise RuntimeError(response["error"]["code"])
                    fresh = await call("get_state", {"wait_ms": 200})
                    observation = fresh["observation"]
                raise RuntimeError("FRAME_DID_NOT_SETTLE")
            await act("click", **point("edit"))
            if case == "normal":
                await act("type_text", text="MCP Win32 中文🙂")
                assert read_json(fixture / "oracle.json")["text"] == "MCP Win32 中文🙂"
                await act("press_key", key="Home")
                await act("press_key", key="Delete")
                await act("press_key", key="End")
                await act("type_text", text="!")
                await act("press_key", key="Backspace")
                await act("click", **point("button"))
                await act("click", **point("canvas", True), button="right")
                await act("click", **point("canvas", True), click_count=2)
                list_x, list_y = facts["list_item_point"]
                selected = await act("click", x=list_x - left, y=list_y - top)
                assert selected["action"]["method"] == "native_posted_mouse"
                scroll_args = {"window_id": observation["window_id"], "frame_id": observation["frame_id"], **point("canvas", True), "delta_y": 2}
                sent = await call("scroll", scroll_args)
                repeated = await call("scroll", scroll_args)
                assert repeated["replayed"] and repeated["action"]["action_id"] == sent["action"]["action_id"]
                oracle = read_json(fixture / "oracle.json")
                result["oracle"] = oracle
                assert oracle["text"] == "CP Win32 中文🙂" and oracle["confirmed"] == 1
                assert oracle["wheel"] == -2 and oracle["right_clicks"] == 1 and oracle["double_clicks"] == 1
                assert oracle["list_clicks"] == 1 and oracle["list_selected_index"] == 1
            elif case == "cancel":
                await act("type_text", text="before cancel")
                await call("cancel", {"session_id": session_id})
                state = await call("get_state", {})
                blocked = await call("type_text", {"window_id": state["observation"]["window_id"], "frame_id": state["observation"]["frame_id"], "text": "forbidden"}, allow_error=True)
                assert blocked["error"]["code"] == "CANCELLED"
                result["oracle"] = read_json(fixture / "oracle.json")
                assert result["oracle"]["text"] == "before cancel"
            elif case == "root_replacement":
                old_window = observation["window_id"]
                transition = await act("click", **point("replace"))
                assert transition["action"]["dispatch_state"] == "SENT"
                assert transition["action"]["observation_state"] == "CAPTURED"
                assert observation["window_id"] != old_window
                assert transition["windows"][0]["title"] == "Background CU replacement window"
                oracle = read_json(fixture / "oracle.json")
                result["oracle"] = oracle
                assert oracle["replacement"] != facts["hwnd"]
                binding = read_json(fixture / "binding.json")
                assert binding["hwnd"] == oracle["replacement"] and binding["pid"] == facts["pid"]
            else:
                for guard_attempt in range(3):
                    observation = (await call("get_state", {"wait_ms": 200}))["observation"]
                    pending = asyncio.create_task(call("type_text", {"window_id": observation["window_id"], "frame_id": observation["frame_id"], "text": "x" * 512}, allow_error=True))
                    deadline = time.monotonic() + 5
                    while time.monotonic() < deadline and not pending.done():
                        current = read_json(fixture / "oracle.json")
                        if current["text"]:
                            break
                        await asyncio.sleep(.002)
                    if pending.done():
                        early = await pending
                        if early["error"] and early.get("dispatch_state") == "NOT_SENT" and early["error"]["code"] in {"FRAME_CHANGED", "STALE_FRAME", "FOCUS_CHANGED"}:
                            continue
                        break
                    break
                else:
                    raise RuntimeError("FRAME_DID_NOT_SETTLE")
                await call("cancel", {"session_id": session_id})
                dispatched = await pending
                result["oracle"] = read_json(fixture / "oracle.json")
                result["partial_input"] = 0 < len(result["oracle"]["text"]) < 512
                if result["partial_input"]:
                    assert dispatched["error"]["code"] == "ACTION_UNKNOWN"
                    assert dispatched["last_action"]["dispatch_state"] == "UNKNOWN"
                else:
                    assert len(result["oracle"]["text"]) == 512 and dispatched["last_action"]["dispatch_state"] == "SENT"
                readonly = await call("get_state", {})
                assert readonly["observation"]["input_ready"] is False
                blocked = await call("press_key", {"window_id": readonly["observation"]["window_id"], "frame_id": readonly["observation"]["frame_id"], "key": "Enter"}, allow_error=True)
                assert blocked["error"]["code"] in {"CANCELLED", "ACTION_UNKNOWN"}
            result["task_checks_passed"] = True
        except Exception as error:
            result["error_type"] = type(error).__name__
            result["error_code"] = str(error) if isinstance(error, RuntimeError) else "ACCEPTANCE_CHECK_FAILED"
        finally:
            if session_id is None:
                state = await call("get_state", {"include_image": False}, allow_error=True)
                session_id = state.get("session_id")
            if session_id:
                closed = await call("close_session", {"session_id": session_id}, allow_error=True)
                result["cleanup"] = closed.get("cleanup")
                result["passed"] = result.get("task_checks_passed", False) and bool(result["cleanup"] and result["cleanup"].get("confirmed"))
    result["history"] = history
    if (state_dir / "runtime.sqlite3").exists():
        with sqlite3.connect(state_dir / "runtime.sqlite3") as db:
            result["ledger"] = db.execute("SELECT state,COUNT(*) FROM actions GROUP BY state").fetchall()
    return result


async def accept(root, directory):
    results = []
    with InputMonitor() as monitor:
        for case in ("normal", "cancel", "inflight_cancel", "root_replacement"):
            results.append(await run_case(root, directory, case))
    report = {"execution_kind": "background_win32", "cases": results,
              "input_monitor": {"samples": monitor.samples, "changes": monitor.changes, "components": monitor.components, "errors": monitor.errors},
              "passed": all(result["passed"] for result in results) and monitor.changes == 0 and monitor.errors == 0}
    (directory / "acceptance.json").write_text(json.dumps(report, ensure_ascii=True, indent=2), encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "directory": str(directory), "cases": [{k: v for k, v in result.items() if k not in {"history", "oracle"}} for result in results], "input_monitor": report["input_monitor"]}, ensure_ascii=False))
    return report["passed"]


def main():
    root = Path(__file__).resolve().parents[1]
    directory = root / ".runtime/acceptance" / str(uuid.uuid4())
    directory.mkdir(parents=True)
    raise SystemExit(0 if asyncio.run(accept(root, directory)) else 1)


if __name__ == "__main__":
    main()
