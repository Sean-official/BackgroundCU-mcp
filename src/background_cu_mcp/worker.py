"""Owned Win32 worker and its private pipe. No model-selected code or driver routes."""

from contextlib import ExitStack
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

from .authorization import CURRENT_USER_PROFILE, DIRECT_APP_PREFIX


_CREATION_REJECTIONS = {
    2: "EXECUTABLE_UNAVAILABLE",
    3: "EXECUTABLE_UNAVAILABLE",
    5: "APPLICATION_LAUNCH_DENIED",
    193: "UNSUPPORTED_APPLICATION",
    216: "UNSUPPORTED_APPLICATION",
    740: "APPLICATION_REQUIRES_ELEVATION",
}


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def load_catalog(path):
    """Local launcher configuration, never a model/tool argument."""
    from .win32 import NativeFailure
    value = json.loads(Path(path).read_text(encoding="utf-8"))
    if value.get("schema") != 1 or set(value) - {"schema", "allow_fixture", "applications"}:
        raise NativeFailure("INVALID_CATALOG")
    result = {}
    if value.get("allow_fixture") is True:
        result["win32-fixture"] = {"name": "Owned Win32 acceptance fixture", "fixture": True}
    for item in value.get("applications", []):
        required = {"application_id", "name", "executable", "sha256"}
        if set(item) - {"helper"} != required:
            raise NativeFailure("INVALID_CATALOG")
        ident = item["application_id"]
        if not isinstance(ident, str) or not ident or len(ident) > 100 or ident in result or ident.startswith(DIRECT_APP_PREFIX):
            raise NativeFailure("INVALID_CATALOG")
        image = catalog_image(item)
        result[ident] = {"name": item["name"], **image, "fixture": False}
        if "helper" in item:
            helper = item["helper"]
            if not isinstance(helper, dict) or set(helper) != {"executable", "sha256"}:
                raise NativeFailure("INVALID_CATALOG")
            helper = catalog_image(helper)
            if Path(helper["executable"]) == Path(image["executable"]):
                raise NativeFailure("INVALID_CATALOG")
            result[ident]["helper"] = helper
    return result


def catalog_image(item):
    from .win32 import NativeFailure
    executable = Path(item["executable"])
    if not executable.is_absolute() or str(executable).startswith("\\\\") or executable.suffix.lower() != ".exe" or executable.resolve() != executable:
        raise NativeFailure("INVALID_CATALOG")
    return {"executable": str(executable), "sha256": item["sha256"]}


def describe_executable(value):
    """Resolve a proposal without executing it or assigning authority."""
    from .win32 import NativeFailure
    path = Path(value)
    if (not value.isprintable() or not path.is_absolute() or len(path.drive) != 2
            or any(":" in part for part in path.parts[1:]) or path.suffix.lower() != ".exe"):
        raise NativeFailure("INVALID_EXECUTABLE_PATH")
    try:
        path = path.resolve(strict=True)
        if len(path.drive) != 2 or path.suffix.lower() != ".exe" or not str(path).isprintable():
            raise NativeFailure("INVALID_EXECUTABLE_PATH")
        from win32file import GetDriveType
        if GetDriveType(path.anchor) not in {2, 3, 5, 6}:
            raise NativeFailure("INVALID_EXECUTABLE_PATH")
        sha256 = gui_image_fingerprint(path)
    except OSError:
        raise NativeFailure("EXECUTABLE_UNAVAILABLE") from None
    return {"name": path.name, "executable": str(path), "sha256": sha256, "fixture": False}


def verify_executable(application):
    from .win32 import NativeFailure
    import psutil
    path = Path(application["executable"])
    for process in psutil.process_iter(["exe", "name"]):
        try:
            if not process.info["exe"] and (process.info["name"] or "").lower() == path.name.lower():
                raise NativeFailure("APPLICATION_IDENTITY_AMBIGUOUS")
            if process.info["exe"] and Path(process.info["exe"]).resolve() == path:
                raise NativeFailure("APPLICATION_IN_USE")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    verify_image(path, application["sha256"])
    return path


def gui_image_fingerprint(path):
    from .win32 import NativeFailure
    with path.open("rb") as stream:
        head = stream.read(64)
        if head[:2] != b"MZ":
            raise NativeFailure("UNSUPPORTED_APPLICATION")
        offset = int.from_bytes(head[60:64], "little")
        if not 64 <= offset <= 1_048_576:
            raise NativeFailure("UNSUPPORTED_APPLICATION")
        stream.seek(offset)
        pe = stream.read(96)
        if pe[:4] != b"PE\0\0" or int.from_bytes(pe[92:94], "little") != 2:
            raise NativeFailure("UNSUPPORTED_APPLICATION")
        stream.seek(0)
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_image(path, sha256):
    from .win32 import NativeFailure
    if gui_image_fingerprint(path) != sha256:
        raise NativeFailure("APPLICATION_CHANGED")


def launch_environment(directory, profile_mode):
    environment = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH") if key in os.environ}
    environment.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1")
    if profile_mode == CURRENT_USER_PROFILE:
        from pywintypes import com_error
        from win32com.shell import shell, shellcon
        from .win32 import NativeFailure

        # The MCP host itself can be packaged, with redirected AppData.
        folders = {"USERPROFILE": shell.FOLDERID_Profile, "APPDATA": shell.FOLDERID_RoamingAppData,
                   "LOCALAPPDATA": shell.FOLDERID_LocalAppData}
        try:
            environment.update({key: shell.SHGetKnownFolderPath(folder, shellcon.KF_FLAG_NO_PACKAGE_REDIRECTION, 0)
                                for key, folder in folders.items()})
        except com_error:
            raise NativeFailure("USER_PROFILE_UNAVAILABLE") from None
        profile = Path(environment["USERPROFILE"])
        environment.update(HOME=str(profile), HOMEDRIVE=profile.drive, HOMEPATH=str(profile)[len(profile.drive):])
    else:
        profile = directory / "profile"
        for key, folder in {"USERPROFILE": profile, "HOME": profile, "APPDATA": profile / "Roaming",
                            "LOCALAPPDATA": profile / "Local"}.items():
            folder.mkdir(parents=True, exist_ok=True)
            environment[key] = str(folder)
        (profile / "Desktop").mkdir(exist_ok=True)
    # The common dialog may resolve Desktop from the initial working directory.
    (directory / "Desktop").mkdir(exist_ok=True)
    temp = directory / "temp"
    temp.mkdir(exist_ok=True)
    environment.update(TEMP=str(temp), TMP=str(temp))
    return environment


def _launch(application, directory, desktop, desktop_handle):
    import psutil
    import win32process
    from win32file import CreateFile, FILE_SHARE_READ, GENERIC_READ, OPEN_EXISTING
    from pywintypes import error as Win32Error
    from .win32 import Desktop, NativeFailure, Window, primary_windows
    if application.get("fixture"):
        args = [sys.executable, "-X", "utf8", "-m", "background_cu_mcp.fixture", "--directory", str(directory), "--desktop", desktop]
    else:
        args = [application["executable"]]
    profile_mode = application.get("profile_mode")
    environment = launch_environment(directory, profile_mode)
    startup = win32process.STARTUPINFO()
    startup.lpDesktop = "WinSta0\\" + desktop
    with ExitStack() as images:
        if not application.get("fixture"):
            binaries = [application]
            if "helper" in application:
                binaries.append(application["helper"])
            for binary in binaries:
                try:
                    handle = CreateFile(binary["executable"], GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING, 0, None)
                except Win32Error:
                    raise NativeFailure("EXECUTABLE_UNAVAILABLE") from None
                images.callback(handle.Close)
                verify_executable(binary)
        write_json(directory / "launch-intent.json", {"desktop": desktop, "fixture": application.get("fixture", False),
                                                      "executable": args[0], "profile_mode": profile_mode or "isolated"})
        try:
            process, thread, pid, unused = win32process.CreateProcess(args[0], subprocess.list2cmdline(args), None, None, False,
                subprocess.CREATE_NO_WINDOW, environment, str(directory), startup)
        except Win32Error as error:
            code = _CREATION_REJECTIONS.get(error.winerror)
            if code is None:
                raise
            # This error came from CreateProcess itself, before it returned a process handle.
            raise NativeFailure(code, {"creation_rejected": True, "winerror": error.winerror}) from None
    thread.Close()
    launcher = {"pid": pid, "created": psutil.Process(pid).create_time(), "executable": psutil.Process(pid).exe()}
    api = Desktop()
    deadline = time.monotonic() + 10
    owned = None
    candidate = None
    while time.monotonic() < deadline:
        if application.get("fixture"):
            ready = directory / "ready.json"
            try:
                facts = json.loads(ready.read_text(encoding="utf-8"))
            except (FileNotFoundError, PermissionError):
                pass  # The fixture publishes readiness with a Windows rename.
            else:
                actual = psutil.Process(facts["pid"])
                chain = {p.pid for p in actual.parents()}
                if (actual.pid != pid and pid not in chain) or actual.create_time() != facts["created"]:
                    raise NativeFailure("PROCESS_IDENTITY_CHANGED")
                if "background_cu_mcp.fixture" not in actual.cmdline():
                    raise NativeFailure("PROCESS_IDENTITY_CHANGED")
                owned = Window(actual.pid, actual.create_time(), actual.exe(), desktop, facts["hwnd"], desktop_handle, directory / "cancel.flag")
                break
        else:
            roots = primary_windows(api, desktop_handle, pid)
            if len(roots) == 1:
                if candidate is None or candidate[0] != roots[0]:
                    candidate = (roots[0], time.monotonic())
                elif time.monotonic() - candidate[1] >= .30:
                    owned = Window(pid, launcher["created"], launcher["executable"], desktop, roots[0], desktop_handle, directory / "cancel.flag")
                    break
            else:
                candidate = None
        time.sleep(.03)
    if owned is None:
        # Preserve the launch identity even when readiness could not be established.
        write_json(directory / "unconfirmed-launch.json", launcher)
        process.Close()
        raise NativeFailure("APPLICATION_NOT_READY")
    owned.check()
    binding = {"pid": owned.pid, "created": owned.created, "executable": str(owned.executable), "hwnd": owned.root, "desktop": desktop, "launcher": launcher}
    write_json(directory / "binding.json", binding)
    return owned, process, binding


def _close_window(window, intent=None, deadline=None):
    import ctypes
    import psutil
    import win32gui
    from .win32 import primary_windows
    window.check()
    intent = intent or window.cancel_file.parent / "close-intent.json"
    if intent.exists():
        return False
    identity = {"pid": window.pid, "created": window.created, "hwnd": window.root}
    descendants = []
    try:
        for child in psutil.Process(window.pid).children(recursive=True):
            try:
                descendants.append({"pid": child.pid, "created": child.create_time()})
            except psutil.NoSuchProcess:
                continue
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        descendants = None
    write_json(intent, {**identity, "descendants": descendants})
    receipt_path = intent.with_name("close-receipt.json" if intent.name == "close-intent.json" else intent.stem + "-receipt.json")
    receipt = {"dispatch": "unconfirmed"}
    ctypes.set_last_error(0)
    result = ctypes.c_size_t()
    window.check()
    # WM_CLOSE may destroy its HWND during dispatch. Record the reply and
    # actual resource observations separately.
    if window.user.SendMessageTimeoutW(window.root, 0x10, 0, 0, 0x23, 900, ctypes.byref(result)):
        receipt["dispatch"] = "window_procedure_returned"
    else:
        receipt["winerror"] = ctypes.get_last_error()
    write_json(receipt_path, receipt)
    deadline = deadline if deadline is not None else time.monotonic() + 6
    while time.monotonic() < deadline:
        if process_released(identity) and descendants is not None and all(map(process_released, descendants)):
            break
        time.sleep(.04)
    remaining = sum(not process_released(child) for child in descendants) if descendants is not None else None
    exited = process_released(identity)
    other_roots = primary_windows(window.api, window.desktop_handle, window.pid) if not exited else []
    receipt.update(window_gone=not bool(win32gui.IsWindow(window.root)), process_exited=exited,
                   remaining_descendants=remaining, other_primary_windows=sum(hwnd != window.root for hwnd in other_roots))
    write_json(receipt_path, receipt)
    return exited and remaining == 0


def recover_close(binding, directory, intent=None):
    """Normal cleanup on a fresh private thread after loss of the worker only."""
    import psutil
    try:
        process = psutil.Process(binding["pid"])
        if process.create_time() != binding["created"]:
            return True
    except psutil.NoSuchProcess:
        return True
    # An uncertain previous close is never automatically sent twice.
    primary = intent is None
    intent = intent or directory / "close-intent.json"
    if not binding["hwnd"] or intent.exists():
        return False
    result = {"released": False}
    def close_private():
        from .win32 import Desktop, Window
        api = Desktop()
        original = api.user.GetThreadDesktop(api.kernel.GetCurrentThreadId())
        handle = api.user.OpenDesktopW(binding["desktop"], 0, False, 0x00C7)
        if not handle:
            return
        try:
            if not api.user.SetThreadDesktop(handle):
                return
            api.check(binding["desktop"])
            window = Window(binding["pid"], binding["created"], binding["executable"], binding["desktop"], binding["hwnd"], handle, directory / "cancel.flag")
            if primary:
                window = window.current_root()
            result["released"] = _close_window(window, intent)
        except Exception:
            result["released"] = False
        finally:
            api.user.SetThreadDesktop(original)
            api.user.CloseDesktop(handle)
    thread = threading.Thread(target=close_private, name="background-cu-owned-cleanup", daemon=True)
    thread.start()
    thread.join(8)
    return result["released"] and not thread.is_alive()


def process_released(binding):
    import psutil
    try:
        process = psutil.Process(binding["pid"])
        return process.create_time() != binding["created"] or not process.is_running()
    except psutil.NoSuchProcess:
        return True
    except psutil.AccessDenied:
        return False


def helper_intent(directory, binding):
    return directory / f"helper-close-{binding['pid']}-{binding['created']}.json"


def application_released(directory, binding, helpers):
    for identity, intent in [(binding, directory / "close-intent.json"),
                             *((helper, helper_intent(directory, helper)) for helper in helpers)]:
        if not process_released(identity):
            return False
        if intent.exists():
            descendants = json.loads(intent.read_text(encoding="utf-8")).get("descendants", [])
            if descendants is None or not all(map(process_released, descendants)):
                return False
    return True


def observe_cleanup(directory, previous):
    """Recheck identities in a prior close without sending another message."""
    from .win32 import Desktop
    path = directory / "binding.json"
    if not path.exists() or "desktop" not in previous:
        return previous
    binding = json.loads(path.read_text(encoding="utf-8"))
    helpers_path = directory / "helper-bindings.json"
    helpers = json.loads(helpers_path.read_text(encoding="utf-8")) if helpers_path.exists() else []
    cleanup = dict(previous)
    cleanup["application_released"] = application_released(directory, binding, helpers)
    if not cleanup["worker_released"]:
        worker_paths = [directory / file for file in ("worker.json", "worker-launcher.json")]
        workers = [json.loads(path.read_text(encoding="utf-8")) for path in worker_paths if path.exists()]
        cleanup["worker_released"] = len(workers) == 2 and all(map(process_released, workers))
    cleanup["desktop_released"], cleanup["desktop_query_error"] = Desktop().released(binding["desktop"])
    if "close_receipt" not in cleanup and (directory / "close-intent.json").exists():
        cleanup["close_receipt"] = {"dispatch": "intent_only"}
    cleanup["confirmed"] = all(cleanup[key] for key in ("application_released", "worker_released", "desktop_released"))
    return cleanup


class OwnedWindows:
    """Follow a verified primary window or an explicitly authorized direct GUI child."""

    def __init__(self, primary, helper, directory):
        self.primary, self.helper, self.directory = primary, helper, directory
        self.bindings = {}

    def _select_primary(self):
        primary = self.primary.current_root()
        if primary is not self.primary:
            path = self.directory / "binding.json"
            binding = json.loads(path.read_text(encoding="utf-8"))
            write_json(path, {**binding, "hwnd": primary.root})
            self.primary = primary
        return primary

    def select(self):
        primary = self._select_primary()
        if self.helper is None:
            return primary
        import psutil
        import win32con
        import win32gui
        import win32process
        from .win32 import NativeFailure, Window
        path = Path(self.helper["executable"])
        deadline = time.monotonic() + 1.5
        while True:
            primary.check()
            candidates = []
            for process in psutil.Process(primary.pid).children():
                try:
                    if Path(process.exe()).resolve() == path and process.ppid() == primary.pid:
                        candidates.append((process.pid, process.create_time()))
                except psutil.NoSuchProcess:
                    continue
            if not candidates:
                if any(not process_released(binding) for binding in self.bindings.values()):
                    raise NativeFailure("WINDOW_REQUIRED")
                return primary
            if len(candidates) != 1:
                raise NativeFailure("WINDOW_REQUIRED")
            pid, created = candidates[0]
            if created < primary.created:
                raise NativeFailure("PROCESS_IDENTITY_CHANGED")
            identity = (pid, created)
            binding = self.bindings.get(identity)
            if binding is None:
                verify_image(path, self.helper["sha256"])
                binding = {"pid": pid, "created": created, "executable": str(path),
                           "desktop": primary.desktop, "hwnd": None}
                self.bindings[identity] = binding
                write_json(self.directory / "helper-bindings.json", list(self.bindings.values()))
            visible = [hwnd for hwnd in primary.api.windows(primary.desktop_handle)
                       if win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == pid]
            click_through = win32con.WS_EX_LAYERED | win32con.WS_EX_TRANSPARENT
            roots = [hwnd for hwnd in visible
                     if not (win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_CHILD)
                     and (win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & click_through) != click_through
                     and win32gui.GetWindow(hwnd, win32con.GW_OWNER) not in visible]
            if len(roots) == 1:
                child = Window(pid, created, path, primary.desktop, roots[0], primary.desktop_handle, primary.cancel_file)
                child.check()
                if binding["hwnd"] != child.root:
                    binding["hwnd"] = child.root
                    write_json(self.directory / "helper-bindings.json", list(self.bindings.values()))
                return child
            if time.monotonic() >= deadline:
                raise NativeFailure("WINDOW_REQUIRED")
            time.sleep(.03)

    def close(self):
        child = None
        if self.helper is not None:
            try:
                child = self.select()
            except Exception:
                pass  # The persisted bindings and Desktop release still determine cleanup.
        deadline = time.monotonic() + 6
        if child is not None and child is not self.primary:
            binding = self.bindings[child.pid, child.created]
            try:
                _close_window(child, helper_intent(self.directory, binding), deadline)
            except Exception:
                pass
        primary_released = process_released({"pid": self.primary.pid, "created": self.primary.created})
        if not primary_released:
            primary_released = _close_window(self._select_primary(), deadline=deadline)
        return primary_released and all(map(process_released, self.bindings.values()))


def capture_startup(window):
    from .win32 import NativeFailure
    deadline = time.monotonic() + 3
    while True:
        try:
            snapshot = window.capture(check_startup_content=True)
        except NativeFailure as error:
            if (not error.details or error.details.get("capture", {}).get("stage") != "render"
                    or time.monotonic() >= deadline):
                raise
        else:
            if snapshot.pop("startup_content_visible") or time.monotonic() >= deadline:
                return snapshot
        time.sleep(.15)


def capture_after_input(owned):
    from .win32 import NativeFailure
    # Native file dialogs can briefly expose both the old and new roots
    # while the application host finishes the transition.
    deadline = time.monotonic() + 3
    while True:
        try:
            window = owned.select()
            return window, window.capture()
        except NativeFailure as error:
            capture = (error.details or {}).get("capture", {})
            transient = error.code in {"WINDOW_REQUIRED", "WINDOW_IDENTITY_CHANGED", "FRAME_CHANGED", "FOCUS_CHANGED", "FOCUS_UNAVAILABLE"}
            rendering = error.code == "CAPTURE_UNSUPPORTED" and capture.get("stage") == "render"
            if not (transient or rendering) or time.monotonic() >= deadline:
                raise
        time.sleep(.08)


def _worker(connection, application, directory, desktop):
    """The freshly spawned process has no windows before binding its GUI thread."""
    from .win32 import Desktop, NativeFailure
    import psutil
    api = Desktop()
    dpi = api.user.SetProcessDpiAwarenessContext
    import ctypes
    dpi.argtypes, dpi.restype = [ctypes.c_void_p], ctypes.c_bool
    if not dpi(ctypes.c_void_p(-4)):
        connection.send({"error": "DPI_UNAVAILABLE", "sent": 0})
        connection.close()
        return
    owned = process = handle = None
    closing = False
    original = api.user.GetThreadDesktop(api.kernel.GetCurrentThreadId())
    stage = "create_desktop"
    try:
        handle = api.create(desktop)
        write_json(directory / "desktop-identity.json", {"expected": desktop, "thread": api.thread_name(), "input": api.input_name()})
        stage = "launch"
        primary, process, binding = _launch(application, directory, desktop, handle)
        owned = OwnedWindows(primary, application.get("helper"), directory)
        stage = "ready"
        worker_identity = {"pid": os.getpid(), "created": psutil.Process().create_time(), "executable": psutil.Process().exe()}
        write_json(directory / "worker.json", worker_identity)
        connection.send({"ready": True, "binding": binding, "worker": worker_identity})
        snapshot = None
        snapshot_owner = None
        awaiting_readback = False
        while True:
            request = connection.recv()
            command = request["command"]
            window = None
            try:
                if command in {"preflight", "apply"}:
                    window = owned.select()
                    if command == "apply":
                        window.sent = 0
                    owner = (window.pid, window.created, window.root)
                    if owner != snapshot_owner:
                        raise NativeFailure("FRAME_CHANGED")
                if command == "capture":
                    if awaiting_readback:
                        awaiting_readback = False
                        window, snapshot = capture_after_input(owned)
                    else:
                        window = owned.select()
                        snapshot = capture_startup(window) if snapshot is None else window.capture()
                    snapshot_owner = (window.pid, window.created, window.root)
                    result = snapshot
                elif command == "preflight":
                    window.preflight(request["kind"], request["args"], snapshot)
                    result = {"prepared": True}
                elif command == "apply":
                    current = window.capture()
                    if current["hwnd"] != snapshot["hwnd"] or current["png"] != snapshot["png"] or current["focus"] != snapshot["focus"]:
                        raise NativeFailure("FRAME_CHANGED")
                    window.apply(request["kind"], request["args"], snapshot)
                    awaiting_readback = True
                    # Allow ordinary queued painting/theme transitions to settle.
                    # This is a bounded readback delay, never another input.
                    time.sleep(.15)
                    result = {"sent": window.sent}
                elif command == "close":
                    closing = True
                    released = owned.close()
                    connection.send({"released": released})
                    break
                else:
                    raise NativeFailure("UNKNOWN_OPERATION")
                connection.send({"result": result})
            except NativeFailure as error:
                connection.send({"error": error.code, "sent": window.sent if command == "apply" and window else 0,
                                 "details": error.details})
            except Exception as error:
                import traceback
                write_json(directory / "operation-error.json", {"operation": command, "error_type": type(error).__name__,
                    "trace": [{"file": Path(item.filename).name, "line": item.lineno, "function": item.name} for item in traceback.extract_tb(error.__traceback__)]})
                connection.send({"error": "NATIVE_FAILURE", "sent": window.sent if command == "apply" and window else 0})
    except (EOFError, BrokenPipeError):
        pass
    except Exception as error:
        import traceback
        native = (error.details or {}) if isinstance(error, NativeFailure) else {}
        creation_rejected = stage == "launch" and native.get("creation_rejected") is True
        code = error.code if isinstance(error, NativeFailure) else "START_FAILED"
        details = {"code": code, "stage": stage, "creation_rejected": creation_rejected,
                   "winerror": native.get("winerror", getattr(error, "winerror", None)),
                   "trace": [{"file": Path(item.filename).name, "line": item.lineno, "function": item.name} for item in traceback.extract_tb(error.__traceback__)]}
        try:
            details.update(thread_desktop=api.thread_name(), input_desktop=api.input_name(), expected_desktop=desktop)
            write_json(directory / "worker-error.json", details)
        except Exception:
            pass
        try:
            connection.send({"error": code, "sent": 0, "creation_rejected": creation_rejected,
                             "launch_attempted": (directory / "launch-intent.json").exists()})
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        if owned is not None and not closing:
            try:
                owned.close()
            except Exception:
                pass
        if process is not None:
            process.Close()
        if handle:
            api.user.SetThreadDesktop(original)
            api.user.CloseDesktop(handle)
        connection.close()


class NativeSurface:
    """Fixed pipe client; only the server owns process/window identities."""

    def action_method(self, kind):
        return "native_posted_mouse" if kind == "click" else "native_window_messages"

    def __init__(self, application, directory, execution_lock):
        from .session import ToolFailure, UnavailableBeforeLaunch, exclusive_file
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.desktop = "BackgroundCU-" + uuid.uuid4().hex
        self.cancel_file = directory / "cancel.flag"
        self.focus = 0
        self.width = self.height = 0
        self.geometry = None
        self.title = "Owned background window"
        self.native_key = None
        self.broken = False
        self.closed = False
        self.cleanup = None
        self.snapshot = None
        self.binding = None
        self.worker_identity = None
        self._lock = exclusive_file(execution_lock)
        try:
            self._lock.__enter__()
        except ToolFailure as error:
            raise UnavailableBeforeLaunch(error.code, {"confirmed": True, "application_released": True,
                "worker_released": True, "desktop_released": True, "launch_not_attempted": True}, "observe") from None
        context = multiprocessing.get_context("spawn")
        self.connection, child = context.Pipe()
        self.process = context.Process(target=_worker, args=(child, application, directory, self.desktop), name="background-cu-win32")
        self.process.start()
        import psutil
        launcher = psutil.Process(self.process.pid)
        self.launcher_identity = {"pid": launcher.pid, "created": launcher.create_time(), "executable": launcher.exe()}
        write_json(directory / "worker-launcher.json", self.launcher_identity)
        child.close()
        ready = None
        try:
            if not self.connection.poll(15):
                raise ToolFailure("START_UNKNOWN", "request_review")
            ready = self.connection.recv()
            if not ready.get("ready"):
                raise ToolFailure(ready.get("error", "START_UNKNOWN"), "request_review")
            self.binding, self.worker_identity = ready["binding"], ready["worker"]
        except BaseException as error:
            self.connection.close()
            self.process.join(8)
            self._lock.__exit__(None, None, None)
            attempted = ready.get("launch_attempted") if ready is not None else None
            rejected = ready is not None and ready.get("creation_rejected") is True and attempted is True
            if (attempted is False or rejected) and not self.process.is_alive():
                from .session import UnavailableBeforeLaunch
                from .win32 import Desktop
                released, query_error = Desktop().released(self.desktop)
                if released:
                    cleanup = {"confirmed": True, "application_released": True, "worker_released": True,
                               "desktop_released": True, "launch_not_attempted": attempted is False,
                               "desktop_query_error": query_error}
                    if rejected:
                        cleanup["process_not_created"] = True
                    raise UnavailableBeforeLaunch(ready["error"], cleanup,
                                                  "stop" if rejected else "foreground_fallback") from None
            raise

    def rpc(self, command, **values):
        from .session import ToolFailure
        if self.broken or self.closed:
            raise ToolFailure("WORKER_UNAVAILABLE", "request_review")
        try:
            self.connection.send({"command": command, **values})
            if not self.connection.poll(12):
                raise TimeoutError
            reply = self.connection.recv()
        except (EOFError, BrokenPipeError, OSError, TimeoutError):
            self.broken = True
            raise ToolFailure("WORKER_UNAVAILABLE", "request_review") from None
        if "error" in reply:
            if command == "apply" and reply["sent"] == 0:
                from .session import NotDispatched
                raise NotDispatched(reply["error"], details=reply.get("details"))
            raise ToolFailure(reply["error"], "observe" if command != "apply" else "request_review", reply.get("details"))
        return reply.get("result", reply)

    def capture(self):
        value = self.rpc("capture")
        self.snapshot = value
        self.focus, self.width, self.height = value["focus"], value["width"], value["height"]
        self.geometry, self.title, self.native_key = tuple(value["geometry"]), value["title"], value["hwnd"]
        self.capture_method = value["capture_method"]
        return value["png"]

    def preflight(self, kind, args):
        from .session import ToolFailure
        try:
            self.rpc("preflight", kind=kind, args=args)
        except ToolFailure as error:
            return error.code
        return None

    def apply(self, kind, args):
        self.rpc("apply", kind=kind, args=args)

    def cancel(self):
        with self.cancel_file.open("ab") as stream:
            stream.flush()
            os.fsync(stream.fileno())

    def close(self):
        if self.closed:
            return self.cleanup
        if self.cleanup is not None and self.cleanup["worker_released"]:
            self.cleanup = observe_cleanup(self.directory, self.cleanup)
            self.closed = self.cleanup["confirmed"]
            return self.cleanup
        released = False
        forced_worker = False
        try:
            if not self.broken:
                try:
                    released = self.rpc("close").get("released", False)
                except Exception:
                    released = False
            if not released and self.binding is not None:
                helper_path = self.directory / "helper-bindings.json"
                if helper_path.exists():
                    for helper in json.loads(helper_path.read_text(encoding="utf-8")):
                        recover_close(helper, self.directory, helper_intent(self.directory, helper))
                released = recover_close(self.binding, self.directory)
        finally:
            self.connection.close()
            self.process.join(8)
        worker_released = not self.process.is_alive()
        if self.binding is not None:
            helper_path = self.directory / "helper-bindings.json"
            helpers = json.loads(helper_path.read_text(encoding="utf-8")) if helper_path.exists() else []
            released = application_released(self.directory, self.binding, helpers)
        if not worker_released:
            # Bound shutdown of exact, registered Python workers only. Failure
            # to close the GUI stays unconfirmed; terminating its worker never
            # upgrades the application/resource or business result.
            import psutil
            for identity in (self.worker_identity, self.launcher_identity):
                if identity is None:
                    continue
                try:
                    process = psutil.Process(identity["pid"])
                    if process.create_time() == identity["created"] and Path(process.exe()).resolve() == Path(identity["executable"]).resolve():
                        process.terminate()
                        forced_worker = True
                except psutil.NoSuchProcess:
                    continue
            self.process.join(3)
            worker_released = not self.process.is_alive()
        if worker_released:
            self._lock.__exit__(None, None, None)
        cleanup = {"confirmed": False, "application_released": released, "worker_released": worker_released,
                   "desktop_released": False, "desktop": self.desktop, "forced_owned_worker": forced_worker}
        receipt = self.directory / "close-receipt.json"
        if receipt.exists():
            cleanup["close_receipt"] = json.loads(receipt.read_text(encoding="utf-8"))
        elif (self.directory / "close-intent.json").exists():
            cleanup["close_receipt"] = {"dispatch": "intent_only"}
        if worker_released:
            from .win32 import Desktop
            api = Desktop()
            cleanup["desktop_released"], cleanup["desktop_query_error"] = api.released(self.desktop)
        cleanup["confirmed"] = all(cleanup[key] for key in ("application_released", "worker_released", "desktop_released"))
        self.closed, self.cleanup = cleanup["confirmed"], cleanup
        write_json(self.directory / "cleanup.json", cleanup)
        return cleanup
