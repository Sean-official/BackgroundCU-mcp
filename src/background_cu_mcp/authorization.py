"""Codex-hosted, per-chat program grants. The MCP tool arguments carry no authority."""

from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
import sys
from uuid import UUID


@dataclass(frozen=True)
class ChatRequest:
    thread_id: str
    approved_app: str | None = None
    approved_target: str | None = None
    scope: str | None = None


chat_request: ContextVar[ChatRequest | None] = ContextVar("chat_request", default=None)
DIRECT_APP_PREFIX = "exe:"
CURRENT_USER_PROFILE = "current_user"

APPROVAL_SCHEMA = {
    "type": "object",
    "properties": {"scope": {"type": "string", "title": "程序授权", "oneOf": [
        {"const": "once", "title": "允许一次"},
        {"const": "chat", "title": "允许本对话"},
        {"const": "deny", "title": "拒绝"},
    ]}},
    "required": ["scope"],
}


def windows_package_family(pid: int) -> str | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetPackageFamilyName.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.UINT), wintypes.LPWSTR)
    kernel.GetPackageFamilyName.restype = wintypes.LONG
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.UINT(128)
        value = ctypes.create_unicode_buffer(size.value)
        return value.value if kernel.GetPackageFamilyName(handle, ctypes.byref(size), value) == 0 else None
    finally:
        kernel.CloseHandle(handle)


def trusted_parent(host: Path | None, package_family: str | None) -> bool:
    import psutil

    try:
        parent = psutil.Process().parent()
        if parent is None:
            return False
        # Windows venv launchers can sit between Codex and the Python runtime.
        if Path(parent.exe()).resolve() == Path(sys.executable).resolve():
            parent = parent.parent()
        if parent is None:
            return False
        image = Path(parent.exe()).resolve()
        if package_family is not None:
            actual = windows_package_family(parent.pid)
            return (image.name.casefold() == "codex.exe" and actual is not None
                    and actual.casefold() == package_family.casefold() and parent.is_running())
        return image == host and parent.is_running()
    except (OSError, psutil.Error):
        return False


def host_thread(meta) -> str | None:
    value = (meta or {}).get("threadId")
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value)) if len(value) == 36 else None
    except ValueError:
        return None


def target_identity(application: dict) -> str:
    return json.dumps({key: application[key] for key in ("fixture", "executable", "sha256", "helper", "profile_mode")
                       if key in application}, sort_keys=True, separators=(",", ":"))


def permission_message(application: dict) -> str:
    lines = [f"允许后台 CU 在本对话启动 {application['name']} 并操作其私有窗口吗？"]
    if "executable" in application:
        lines.append(f"程序：{application['executable']}")
    if "helper" in application:
        lines.append(f"助手：{application['helper']['executable']}")
    if application.get("profile_mode") == CURRENT_USER_PROFILE:
        lines.append("程序将使用并可更新当前 Windows 用户的应用配置、扩展和登录状态。")
    return "\n".join(lines)
