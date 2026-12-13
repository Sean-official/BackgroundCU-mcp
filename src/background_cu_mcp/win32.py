"""Win32-only primitives for an owned non-input Desktop. No application branches."""

import ctypes
from ctypes import wintypes
from io import BytesIO
from pathlib import Path
import re
import time


KEYS = {"Enter": 13, "Escape": 27, "Tab": 9, "Backspace": 8, "Delete": 46,
        "Home": 36, "End": 35, "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40}


class NativeFailure(Exception):
    def __init__(self, code, details=None):
        self.code = code
        self.details = details
        super().__init__(code)


def bind(library, name, arguments, result):
    function = getattr(library, name)
    function.argtypes, function.restype = arguments, result
    return function


class Desktop:
    def __init__(self):
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        bind(self.user, "CreateDesktopW", [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p], wintypes.HANDLE)
        bind(self.user, "OpenDesktopW", [wintypes.LPCWSTR, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE)
        bind(self.user, "OpenInputDesktop", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE)
        bind(self.user, "GetThreadDesktop", [wintypes.DWORD], wintypes.HANDLE)
        bind(self.user, "SetThreadDesktop", [wintypes.HANDLE], wintypes.BOOL)
        bind(self.user, "CloseDesktop", [wintypes.HANDLE], wintypes.BOOL)
        bind(self.user, "GetUserObjectInformationW", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
        bind(self.kernel, "GetCurrentThreadId", [], wintypes.DWORD)

    def name(self, handle):
        needed = wintypes.DWORD()
        self.user.GetUserObjectInformationW(handle, 2, None, 0, ctypes.byref(needed))
        value = ctypes.create_unicode_buffer(needed.value // 2 + 1)
        if not self.user.GetUserObjectInformationW(handle, 2, value, ctypes.sizeof(value), ctypes.byref(needed)):
            error = NativeFailure("DESKTOP_IDENTITY_CHANGED")
            error.winerror = ctypes.get_last_error()
            raise error
        return value.value

    def thread_name(self, thread=None):
        return self.name(self.user.GetThreadDesktop(thread or self.kernel.GetCurrentThreadId()))

    def input_name(self):
        handle = self.user.OpenInputDesktop(0, False, 1)
        if not handle:
            raise NativeFailure("INPUT_DESKTOP_UNAVAILABLE")
        try:
            return self.name(handle)
        finally:
            self.user.CloseDesktop(handle)

    def create(self, name):
        if not re.fullmatch(r"BackgroundCU-[0-9a-f]{32}", name):
            raise NativeFailure("INVALID_DESKTOP")
        handle = self.user.CreateDesktopW(name, None, None, 0, 0x00C7, None)
        if not handle or not self.user.SetThreadDesktop(handle):
            if handle:
                self.user.CloseDesktop(handle)
            raise NativeFailure("DESKTOP_UNAVAILABLE")
        self.check(name)
        return handle

    def check(self, name):
        if self.thread_name() != name or self.input_name() == name:
            raise NativeFailure("DESKTOP_IDENTITY_CHANGED")

    def released(self, name):
        ctypes.set_last_error(0)
        handle = self.user.OpenDesktopW(name, 0, False, 1)
        if handle:
            self.user.CloseDesktop(handle)
            return False, 0
        error = ctypes.get_last_error()
        # AccessDenied is uncertainty, not proof that the Desktop disappeared.
        return error in {2, 123}, error

    def windows(self, handle):
        found = []
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        callback = callback_type(lambda hwnd, unused: found.append(int(hwnd)) is None)
        enumerate_windows = bind(self.user, "EnumDesktopWindows", [wintypes.HANDLE, callback_type, wintypes.LPARAM], wintypes.BOOL)
        ctypes.set_last_error(0)
        if not enumerate_windows(handle, callback, 0) and ctypes.get_last_error():
            raise NativeFailure("WINDOW_ENUMERATION_FAILED")
        return found


def primary_windows(desktop, handle, pid):
    import pywintypes
    import win32con
    import win32gui
    import win32process
    roots = []
    for hwnd in desktop.windows(handle):
        try:
            if (not win32gui.IsWindowVisible(hwnd) or win32gui.GetWindow(hwnd, win32con.GW_OWNER)
                    or win32process.GetWindowThreadProcessId(hwnd)[1] != pid):
                continue
            style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            if style & (win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE) and not style & win32con.WS_EX_APPWINDOW:
                continue
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except pywintypes.error as error:
            if error.winerror == 1400:  # A window can disappear during enumeration.
                continue
            raise
        if right > left and bottom > top:
            roots.append(hwnd)
    return roots


class Window:
    def __init__(self, pid, created, executable, desktop, root, desktop_handle, cancel_file):
        self.pid, self.created, self.executable = pid, created, Path(executable).resolve()
        self.desktop, self.root, self.desktop_handle = desktop, root, desktop_handle
        self.cancel_file = Path(cancel_file)
        self.api = Desktop()
        self.user = self.api.user
        bind(self.user, "SendMessageTimeoutW", [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)], wintypes.LPARAM)
        bind(self.user, "PostMessageW", [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM], wintypes.BOOL)
        bind(self.user, "PrintWindow", [wintypes.HWND, wintypes.HDC, wintypes.UINT], wintypes.BOOL)
        bind(self.user, "AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL)
        bind(self.user, "SetFocus", [wintypes.HWND], wintypes.HWND)
        bind(self.user, "SetActiveWindow", [wintypes.HWND], wintypes.HWND)
        bind(self.user, "MapVirtualKeyW", [wintypes.UINT, wintypes.UINT], wintypes.UINT)
        bind(self.user, "GetLastActivePopup", [wintypes.HWND], wintypes.HWND)
        bind(self.user, "GetWindowDpiAwarenessContext", [wintypes.HWND], wintypes.HANDLE)
        bind(self.user, "GetAwarenessFromDpiAwarenessContext", [wintypes.HANDLE], ctypes.c_int)
        self.sent = 0
        self.deadline = 0.0
        self.prepared = None

    def check_process(self):
        import psutil
        self.api.check(self.desktop)
        try:
            process = psutil.Process(self.pid)
            same_process = process.create_time() == self.created and Path(process.exe()).resolve() == self.executable
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            same_process = False
        if not same_process:
            raise NativeFailure("PROCESS_IDENTITY_CHANGED")

    def current_root(self):
        self.check_process()
        roots = primary_windows(self.api, self.desktop_handle, self.pid)
        if self.root in roots:
            return self
        if len(roots) != 1:
            raise NativeFailure("WINDOW_REQUIRED")
        replacement = Window(self.pid, self.created, self.executable, self.desktop,
                             roots[0], self.desktop_handle, self.cancel_file)
        replacement.check()
        return replacement

    def check(self, hwnd=None):
        import win32gui
        import win32process
        self.check_process()
        hwnd = hwnd or self.root
        if not win32gui.IsWindow(hwnd):
            raise NativeFailure("WINDOW_IDENTITY_CHANGED")
        thread, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid != self.pid:
            raise NativeFailure("WINDOW_IDENTITY_CHANGED")
        anchor = win32gui.GetAncestor(hwnd, 2)
        # The owned HDESK provides direct membership evidence. Querying the
        # borrowed desktop handle of a foreign GUI thread can be access-denied.
        # Both the root and the target's top-level window must enumerate here.
        members = self.api.windows(self.desktop_handle)
        if self.root not in members or anchor not in members:
            raise NativeFailure("DESKTOP_IDENTITY_CHANGED")
        for _ in range(8):
            if anchor == self.root:
                return
            anchor = win32gui.GetWindow(anchor, 4)
            if not anchor:
                break
        raise NativeFailure("OUT_OF_SCOPE")

    def active(self):
        import win32gui
        import win32process
        self.check()
        if not win32gui.IsWindowVisible(self.root):
            raise NativeFailure("WINDOW_REQUIRED")
        active = self.root
        for _ in range(8):
            popup = int(self.user.GetLastActivePopup(active) or 0)
            if popup and popup != active and win32gui.IsWindowVisible(popup):
                self.check(popup)
                active = popup
                continue
            if win32gui.IsWindowEnabled(active):
                return active
            candidates = [h for h in self.api.windows(self.desktop_handle)
                          if win32gui.IsWindowVisible(h) and win32gui.GetWindow(h, 4) == active
                          and win32process.GetWindowThreadProcessId(h)[1] == self.pid]
            if len(candidates) != 1:
                break
            active = candidates[0]
        raise NativeFailure("WINDOW_REQUIRED")

    def focused(self, hwnd):
        import win32gui
        import win32process
        class Info(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("flags", wintypes.DWORD),
                        *[(name, wintypes.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")], ("rect", wintypes.RECT)]
        info = Info(size=ctypes.sizeof(Info))
        query = bind(self.user, "GetGUIThreadInfo", [wintypes.DWORD, ctypes.POINTER(Info)], wintypes.BOOL)
        thread, pid = win32process.GetWindowThreadProcessId(hwnd)
        if not thread or pid != self.pid or not query(thread, ctypes.byref(info)):
            raise NativeFailure("FOCUS_UNAVAILABLE")
        focus = int(info.focus or 0)
        # A non-activating window handoff can leave the thread's focus on the
        # previous root. Keep the image usable for a click, without a key target.
        if not focus or win32gui.GetAncestor(focus, 2) != hwnd:
            return 0
        self.check(focus)
        return focus

    def capture(self, *, check_startup_content=False):
        import win32gui
        import win32ui
        from PIL import Image
        hwnd = self.active()
        self.check(hwnd)
        if self.user.GetAwarenessFromDpiAwarenessContext(self.user.GetWindowDpiAwarenessContext(hwnd)) < 1:
            raise NativeFailure("DPI_UNAWARE_APPLICATION")
        geometry = tuple(win32gui.GetWindowRect(hwnd))
        left, top, right, bottom = geometry
        width, height = right - left, bottom - top
        dimensions = {"width": width, "height": height}
        if not (0 < width <= 4096 and 0 < height <= 4096 and width * height <= 8_000_000):
            raise NativeFailure("CAPTURE_UNSUPPORTED", {"capture": {"stage": "window_size", **dimensions}})
        dc = win32gui.GetWindowDC(hwnd)
        if not dc:
            raise NativeFailure("CAPTURE_UNSUPPORTED", {"capture": {"stage": "window_dc", **dimensions}})
        source = win32ui.CreateDCFromHandle(dc)
        memory = source.CreateCompatibleDC()
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source, width, height)
        previous = memory.SelectObject(bitmap)
        try:
            attempts = []
            for flags, method in ((2, "printwindow_full"), (0, "printwindow_legacy")):
                self.check(hwnd)
                memory.FillSolidRect((0, 0, width, height), 0xFF00FF)
                ctypes.set_last_error(0)
                if not self.user.PrintWindow(hwnd, memory.GetSafeHdc(), flags):
                    attempts.append({"method": method, "stage": "printwindow_failed",
                                     "winerror": ctypes.get_last_error()})
                    continue
                image = Image.frombuffer("RGB", (width, height), bitmap.GetBitmapBits(True), "raw", "BGRX", 0, 1)
                extrema = image.getextrema()
                if any(low != high for low, high in extrema):
                    break
                stage = "bitmap_untouched" if extrema == ((255, 255), (0, 0), (255, 255)) else "uniform_bitmap"
                attempts.append({"method": method, "stage": stage})
            else:
                raise NativeFailure("CAPTURE_UNSUPPORTED", {"capture": {"stage": "render", **dimensions, "attempts": attempts}})
            self.check(hwnd)
            if tuple(win32gui.GetWindowRect(hwnd)) != geometry or self.active() != hwnd:
                raise NativeFailure("FRAME_CHANGED")
            stream = BytesIO()
            image.save(stream, format="PNG")
            snapshot = {"png": stream.getvalue(), **dimensions, "hwnd": hwnd, "capture_method": method,
                        "geometry": geometry, "focus": self.focused(hwnd), "title": win32gui.GetWindowText(hwnd)}
            if check_startup_content:
                # A newly shown window can have chrome while its client is still blank.
                interior = image.crop((width // 4, height // 4, width - width // 4, height - height // 4))
                snapshot["startup_content_visible"] = any(low != high for low, high in interior.getextrema())
            return snapshot
        finally:
            memory.SelectObject(previous)
            win32gui.DeleteObject(bitmap.GetHandle())
            memory.DeleteDC()
            win32gui.ReleaseDC(hwnd, dc)

    def input_budget(self, hwnd):
        self.check(hwnd)
        if self.cancel_file.exists():
            raise NativeFailure("CANCELLED")
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise NativeFailure("ACTION_TIMEOUT")
        return remaining

    def send(self, hwnd, message, wparam=0, lparam=0):
        remaining = self.input_budget(hwnd)
        result = ctypes.c_size_t()
        # Count before dispatch: timeout may still have delivered this message.
        self.sent += 1
        if not self.user.SendMessageTimeoutW(hwnd, message, wparam, lparam, 0x22, min(500, max(1, int(remaining * 1000))), ctypes.byref(result)):
            raise NativeFailure("ACTION_TIMEOUT")
        return result.value

    def post(self, hwnd, message, wparam, lparam):
        self.input_budget(hwnd)
        if not self.user.PostMessageW(hwnd, message, wparam, lparam):
            raise NativeFailure("POST_MESSAGE_FAILED")
        self.sent += 1

    def hit(self, hwnd, x, y):
        import win32gui
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        if not (0 <= x < right - left and 0 <= y < bottom - top):
            raise NativeFailure("OUT_OF_SCOPE")
        point = left + x, top + y
        client = win32gui.ScreenToClient(hwnd, point)
        bounds = win32gui.GetClientRect(hwnd)
        if not (0 <= client[0] < bounds[2] and 0 <= client[1] < bounds[3]):
            raise NativeFailure("NONCLIENT_UNSUPPORTED")
        target = hwnd
        for _ in range(16):
            child = win32gui.ChildWindowFromPointEx(target, win32gui.ScreenToClient(target, point), 7)
            if not child or child == target:
                break
            self.check(child)
            target = child
        self.check(target)
        if not win32gui.IsWindowEnabled(target):
            raise NativeFailure("OUT_OF_SCOPE")
        return target, win32gui.ScreenToClient(target, point), point

    def preflight(self, kind, args, expected):
        import win32gui
        hwnd = self.active()
        if hwnd != expected["hwnd"] or tuple(win32gui.GetWindowRect(hwnd)) != tuple(expected["geometry"]):
            raise NativeFailure("FRAME_CHANGED")
        target, client, screen = (None, None, None)
        if kind in {"click", "scroll"}:
            target, client, screen = self.hit(hwnd, args["x"], args["y"])
            if any(not -32768 <= n <= 32767 for n in (*client, *screen)):
                raise NativeFailure("OUT_OF_SCOPE")
        else:
            target = self.focused(hwnd)
            if not target or target != expected["focus"]:
                raise NativeFailure("FOCUS_CHANGED")
            self.check(target)
        self.prepared = (hwnd, target, client, screen)

    def private_focus(self, root, target):
        import win32api
        import win32gui
        import win32process
        self.check(target)
        current = win32api.GetCurrentThreadId()
        thread = win32process.GetWindowThreadProcessId(target)[0]
        # check(target) proves its top-level window belongs to this HDESK.
        # A thread owning windows cannot switch Desktop while they exist.
        if self.api.thread_name(current) != self.desktop:
            raise NativeFailure("OUT_OF_SCOPE")
        win32gui.PeekMessage(None, 0, 0, 0)
        attached = current != thread
        if attached and not self.user.AttachThreadInput(current, thread, True):
            raise NativeFailure("FOCUS_UNAVAILABLE")
        try:
            self.user.SetActiveWindow(root)
            self.user.SetFocus(target)
        finally:
            if attached and not self.user.AttachThreadInput(current, thread, False):
                raise NativeFailure("FOCUS_UNAVAILABLE")

    def apply(self, kind, args, expected):
        self.sent = 0
        self.deadline = time.monotonic() + 8
        self.preflight(kind, args, expected)
        root, target, client, screen = self.prepared
        if self.cancel_file.exists():
            raise NativeFailure("CANCELLED")
        if kind == "click":
            # Private focus changes are themselves a dispatched input effect.
            self.sent += 1
            self.private_focus(root, target)
            packed = (client[0] & 0xffff) | ((client[1] & 0xffff) << 16)
            down, up, double, flags = (0x201, 0x202, 0x203, 1) if args["button"] == "left" else (0x204, 0x205, 0x206, 2)
            # A control may run a mouse-tracking loop during button-down.
            # Queue the release without waiting for that handler to return.
            self.post(target, 0x200, 0, packed)
            self.post(target, down, flags, packed)
            self.post(target, up, 0, packed)
            if args["click_count"] == 2:
                self.post(target, double, flags, packed)
                self.post(target, up, 0, packed)
        elif kind == "type_text":
            raw = args["text"].encode("utf-16-le")
            for index in range(0, len(raw), 2):
                self.send(target, 0x102, int.from_bytes(raw[index:index + 2], "little"), 1)
        elif kind == "press_key":
            vk = KEYS[args["key"]]
            extended = args["key"] in {"Delete", "Home", "End", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"}
            param = 1 | (self.user.MapVirtualKeyW(vk, 0) << 16) | (int(extended) << 24)
            self.send(target, 0x100, vk, param)
            if args["key"] in {"Backspace", "Enter", "Tab"}:
                self.send(target, 0x102, vk, param)
            self.send(target, 0x101, vk, param | 0xC0000000)
        elif kind == "scroll":
            packed = (screen[0] & 0xffff) | ((screen[1] & 0xffff) << 16)
            self.send(target, 0x20A, ((-args["delta_y"] * 120) & 0xffff) << 16, packed)
