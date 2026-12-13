"""Independent native acceptance target. Never imported by the window driver."""

import argparse
import ctypes
import json
from pathlib import Path
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--desktop", required=True)
    args = parser.parse_args()
    from ctypes import wintypes
    from .win32 import Desktop
    import commctrl
    import win32api
    import win32con
    import win32gui
    import win32gui_struct
    import win32process
    api = Desktop()
    dpi = api.user.SetProcessDpiAwarenessContext
    dpi.argtypes, dpi.restype = [ctypes.c_void_p], ctypes.c_bool
    if not dpi(ctypes.c_void_p(-4)):
        raise OSError("Physical DPI initialization failed")
    api.check(args.desktop)
    directory = args.directory.resolve()
    state = {"text": "", "confirmed": 0, "wheel": 0, "right_clicks": 0, "double_clicks": 0,
             "list_clicks": 0, "list_selected_index": None, "closed": False}
    handles = {}

    def persist():
        temporary = directory / "oracle.tmp"
        temporary.write_text(json.dumps(state, ensure_ascii=True), encoding="utf-8")
        deadline = time.monotonic() + .3
        while True:
            try:
                temporary.replace(directory / "oracle.json")
                return
            except PermissionError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(.005)

    def main_proc(hwnd, message, wparam, lparam):
        if message == win32con.WM_COMMAND:
            ident, event = wparam & 0xffff, (wparam >> 16) & 0xffff
            if ident == 101 and event == win32con.EN_CHANGE:
                state["text"] = win32gui.GetWindowText(handles["edit"])
                persist()
                # A bounded slow receiver makes in-flight cancellation observable.
                # This is target behavior, never an input delay in the driver.
                time.sleep(.002)
            elif ident == 102 and event == 0:
                state["confirmed"] += 1
                win32gui.SetWindowText(handles["status"], "Confirmed")
                persist()
            elif ident == 107 and event == 0:
                replacement = win32gui.CreateWindowEx(0, name + "Main", "Background CU replacement window",
                    win32con.WS_OVERLAPPEDWINDOW, 125, 125, 520, 320, 0, 0, instance, None)
                handles["status"] = win32gui.CreateWindow("STATIC", "Replacement ready", style,
                    24, 24, 440, 32, replacement, 103, instance, None)
                win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
                win32gui.ShowWindow(replacement, win32con.SW_SHOWNOACTIVATE)
                win32gui.UpdateWindow(replacement)
                state["replacement"] = replacement
                persist()
            return 0
        if message == win32con.WM_NOTIFY and wparam == 106:
            notice = win32gui_struct.UnpackWMNOTIFY(lparam)
            if notice.code == commctrl.NM_CLICK:
                state["list_clicks"] += 1
                state["list_selected_index"] = win32gui.SendMessage(
                    notice.hwndFrom, commctrl.LVM_GETNEXTITEM, -1, commctrl.LVNI_SELECTED)
                win32gui.SetWindowText(handles["status"], "List click received")
                persist()
                return 0
        if message == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
            return 0
        if message == win32con.WM_DESTROY:
            state["closed"] = True
            persist()
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def canvas_proc(hwnd, message, wparam, lparam):
        if message == win32con.WM_MOUSEWHEEL:
            state["wheel"] += ctypes.c_short((wparam >> 16) & 0xffff).value // 120
            persist()
            return 0
        if message in (win32con.WM_RBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            state["right_clicks" if message == win32con.WM_RBUTTONUP else "double_clicks"] += 1
            persist()
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    instance = win32api.GetModuleHandle(None)
    name = "BackgroundCUFixture" + directory.name.replace("-", "")
    for suffix, callback in (("Main", main_proc), ("Canvas", canvas_proc)):
        wc = win32gui.WNDCLASS()
        wc.hInstance, wc.lpszClassName, wc.lpfnWndProc = instance, name + suffix, callback
        wc.hbrBackground, wc.style = win32con.COLOR_WINDOW + 1, win32con.CS_DBLCLKS
        win32gui.RegisterClass(wc)
    root = win32gui.CreateWindowEx(0, name + "Main", "Background CU native test " + directory.name,
        win32con.WS_OVERLAPPEDWINDOW, 80, 80, 720, 530, 0, 0, instance, None)
    style = win32con.WS_CHILD | win32con.WS_VISIBLE
    win32gui.CreateWindow("STATIC", "REAL WIN32 - owned synthetic task", style, 24, 20, 650, 28, root, 100, instance, None)
    handles["edit"] = win32gui.CreateWindowEx(win32con.WS_EX_CLIENTEDGE, "EDIT", "", style | win32con.WS_TABSTOP | win32con.ES_AUTOHSCROLL,
        24, 66, 640, 48, root, 101, instance, None)
    handles["button"] = win32gui.CreateWindow("BUTTON", "Confirm", style | win32con.WS_TABSTOP, 24, 146, 160, 44, root, 102, instance, None)
    handles["status"] = win32gui.CreateWindow("STATIC", "Ready", style, 220, 156, 420, 28, root, 103, instance, None)
    handles["canvas"] = win32gui.CreateWindowEx(win32con.WS_EX_CLIENTEDGE, name + "Canvas", "Wheel / right / double click target",
        style, 24, 222, 640, 100, root, 104, instance, None)
    handles["replace"] = win32gui.CreateWindow("BUTTON", "Open replacement window", style,
        450, 449, 215, 26, root, 107, instance, None)
    win32gui.CreateWindow("STATIC", "Wheel / right / double click target", style, 40, 244, 560, 28, root, 105, instance, None)
    win32gui.InitCommonControlsEx(commctrl.ICC_LISTVIEW_CLASSES)
    listing = win32gui.CreateWindowEx(win32con.WS_EX_CLIENTEDGE, "SysListView32", "",
        style | win32con.WS_TABSTOP | commctrl.LVS_REPORT | commctrl.LVS_EDITLABELS,
        24, 338, 640, 108, root, 106, instance, None)
    column, column_buffers = win32gui_struct.PackLVCOLUMN(cx=290, text="Name")
    win32gui.SendMessage(listing, commctrl.LVM_INSERTCOLUMNW, 0, column)
    for index, label in enumerate(("First row", "Second row")):
        item, item_buffers = win32gui_struct.PackLVITEM(item=index, text=label)
        win32gui.SendMessage(listing, commctrl.LVM_INSERTITEMW, 0, item)
    box = wintypes.RECT(left=commctrl.LVIR_LABEL)
    if not win32gui.SendMessage(listing, commctrl.LVM_GETITEMRECT, 1, ctypes.addressof(box)):
        raise OSError("List fixture item geometry is unavailable")
    list_x, list_y = win32gui.ClientToScreen(listing, (box.left + 12, (box.top + box.bottom) // 2))
    ready = {"pid": win32api.GetCurrentProcessId(), "created": None, "hwnd": root, "desktop": args.desktop,
             "controls": {key: list(win32gui.GetWindowRect(handle)) for key, handle in handles.items()},
             "list_item_point": [list_x, list_y],
             "root_rect": list(win32gui.GetWindowRect(root)), "thread": win32process.GetWindowThreadProcessId(root)[0]}
    import psutil
    ready["created"] = psutil.Process().create_time()
    win32gui.ShowWindow(root, win32con.SW_SHOWNOACTIVATE)
    win32gui.UpdateWindow(root)
    persist()
    ready_file = directory / "ready.tmp"
    ready_file.write_text(json.dumps(ready), encoding="utf-8")
    ready_file.replace(directory / "ready.json")
    win32gui.PumpMessages()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        import sys
        import traceback
        directory = Path(sys.argv[sys.argv.index("--directory") + 1])
        (directory / "fixture-error.json").write_text(json.dumps({"error_type": type(error).__name__,
            "trace": [{"file": Path(item.filename).name, "line": item.lineno, "function": item.name} for item in traceback.extract_tb(error.__traceback__)]}), encoding="utf-8")
        raise SystemExit(1) from None
