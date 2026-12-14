"""Win32 text and keystroke injection helpers using pure ctypes."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Any, Iterable

# 64-bit safe pointer-sized integer type
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

GA_ROOT = 2

VK_BACK = 0x08
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_END = 0x23
VK_V = 0x56
VK_Z = 0x5A
_EXTENDED_VKS = frozenset({VK_END})

_CLIPBOARD_HISTORY_FORMATS = (
    ("CanIncludeInClipboardHistory", 0),
    ("CanUploadClipboardContentToCloud", 0),
    ("ExcludeClipboardContentFromMonitorProcessing", 1),
)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", INPUT_UNION),
    ]


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)

_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = ctypes.c_void_p

_kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalLock.restype = ctypes.c_void_p

_kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_kernel32.GlobalUnlock.restype = wintypes.BOOL

_kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
_kernel32.GlobalFree.restype = ctypes.c_void_p

_kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
_kernel32.GlobalSize.restype = ctypes.c_size_t

_user32.OpenClipboard.argtypes = [wintypes.HWND]
_user32.OpenClipboard.restype = wintypes.BOOL

_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL

_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL

_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = ctypes.c_void_p

_user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
_user32.SetClipboardData.restype = ctypes.c_void_p

_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

_user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
_user32.RegisterClipboardFormatW.restype = wintypes.UINT

_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT

_user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_user32.MapVirtualKeyW.restype = wintypes.UINT

_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
_user32.SetCursorPos.restype = wintypes.BOOL

_user32.WindowFromPoint.argtypes = [wintypes.POINT]
_user32.WindowFromPoint.restype = wintypes.HWND

_user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
_user32.GetAncestor.restype = wintypes.HWND

_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.IsWindow.restype = wintypes.BOOL

_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.restype = ctypes.c_int

_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND

_clipboard_lock = threading.Lock()
_clipboard_gen = 0
_saved_clipboard: str | None = None
_restore_pending = False

_focus_lock = threading.Lock()
_last_focus_click_ts = 0.0
_last_enter_ts = 0.0


def _send_inputs(inputs: list[INPUT]) -> int:
    """Dispatch a sequence of Win32 INPUT events via SendInput."""
    if not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    sent = int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))
    if sent != len(inputs):
        err = ctypes.get_last_error()
        raise OSError(err, f"SendInput sent {sent}/{len(inputs)} events")
    return sent


def _key_event(vk: int, keyup: bool = False) -> INPUT:
    """Build a virtual-key INPUT event."""
    scan = int(_user32.MapVirtualKeyW(vk, 0))
    flags = (KEYEVENTF_EXTENDEDKEY if vk in _EXTENDED_VKS else 0) | (KEYEVENTF_KEYUP if keyup else 0)
    return INPUT(
        type=INPUT_KEYBOARD,
        union=INPUT_UNION(
            ki=KEYBDINPUT(
                wVk=vk,
                wScan=scan,
                dwFlags=flags,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )


def _combo_events(vks: Iterable[int]) -> list[INPUT]:
    """Build press-all then release-reverse events for a key combination."""
    seq = list(vks)
    return [_key_event(vk, keyup=False) for vk in seq] + [
        _key_event(vk, keyup=True) for vk in reversed(seq)
    ]


def _unicode_events(text: str) -> list[INPUT]:
    """Convert text (including surrogate pairs and newlines) to INPUT events."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = normalized.split("\n")
    events: list[INPUT] = []

    for idx, part in enumerate(parts):
        if part:
            raw = part.encode("utf-16-le")
            for offset in range(0, len(raw), 2):
                code_unit = int.from_bytes(raw[offset : offset + 2], "little")
                for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                    events.append(
                        INPUT(
                            type=INPUT_KEYBOARD,
                            union=INPUT_UNION(
                                ki=KEYBDINPUT(
                                    wVk=0,
                                    wScan=code_unit,
                                    dwFlags=flags,
                                    time=0,
                                    dwExtraInfo=0,
                                )
                            ),
                        )
                    )
        if idx < len(parts) - 1:
            # Use Shift+Enter so multi-line text does not accidentally send chat messages
            events.extend(_combo_events((VK_SHIFT, VK_RETURN)))

    return events


def _open_clipboard_with_retry(retries: int = 5, delay: float = 0.02) -> None:
    """Open the system clipboard with short retries when another app holds it."""
    last_err = 0
    for attempt in range(retries):
        if _user32.OpenClipboard(None):
            return
        last_err = ctypes.get_last_error()
        if attempt < retries - 1:
            time.sleep(delay)
    raise OSError(last_err, "Failed to open Windows clipboard")


def _alloc_clipboard_bytes(data: bytes) -> int:
    """Allocate a GMEM_MOVEABLE buffer and copy bytes into it."""
    hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not hmem:
        raise OSError(ctypes.get_last_error(), "GlobalAlloc failed")
    ptr = _kernel32.GlobalLock(hmem)
    if not ptr:
        err = ctypes.get_last_error()
        _kernel32.GlobalFree(hmem)
        raise OSError(err, "GlobalLock failed")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        _kernel32.GlobalUnlock(hmem)
    return int(hmem)


def _get_clipboard_text() -> str | None:
    """Read current Unicode text from the clipboard, or None if unavailable."""
    if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
        return None
    _open_clipboard_with_retry()
    try:
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            size = _kernel32.GlobalSize(handle)
            if size < 2:
                return ""
            raw = ctypes.string_at(ptr, size)
            # Decode up to the first UTF-16LE null terminator
            text = raw.decode("utf-16-le", errors="replace")
            null_idx = text.find("\x00")
            return text[:null_idx] if null_idx != -1 else text
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


def _set_clipboard_text(text: str, hide_from_history: bool = True) -> None:
    """Write Unicode text to the clipboard, optionally hiding from Win+V history."""
    encoded = (text + "\x00").encode("utf-16-le")
    _open_clipboard_with_retry()
    try:
        if not _user32.EmptyClipboard():
            raise OSError(ctypes.get_last_error(), "EmptyClipboard failed")

        h_text = _alloc_clipboard_bytes(encoded)
        if not _user32.SetClipboardData(CF_UNICODETEXT, h_text):
            err = ctypes.get_last_error()
            _kernel32.GlobalFree(h_text)
            raise OSError(err, "SetClipboardData(CF_UNICODETEXT) failed")

        if hide_from_history:
            for fmt_name, flag_value in _CLIPBOARD_HISTORY_FORMATS:
                fmt_id = _user32.RegisterClipboardFormatW(fmt_name)
                if not fmt_id:
                    continue
                dword_bytes = int(flag_value).to_bytes(4, "little")
                h_flag = _alloc_clipboard_bytes(dword_bytes)
                if not _user32.SetClipboardData(fmt_id, h_flag):
                    _kernel32.GlobalFree(h_flag)
    finally:
        _user32.CloseClipboard()


def _restore_if_latest(expected_gen: int) -> None:
    """Restore the saved clipboard snapshot if no newer paste superseded it."""
    global _saved_clipboard, _restore_pending
    with _clipboard_lock:
        if expected_gen != _clipboard_gen:
            return
        snapshot = _saved_clipboard
        _saved_clipboard = None
        _restore_pending = False

    if snapshot is not None:
        try:
            _set_clipboard_text(snapshot, hide_from_history=False)
        except OSError:
            pass


def inject_text(text: str, mode: str = "clipboard", auto_enter: bool = False) -> None:
    """Inject text into the currently focused Windows control.

    Args:
        text: Text to type or paste. Empty strings are ignored.
        mode: "clipboard" (fast Ctrl+V paste with restore) or "unicode" (SendInput).
        auto_enter: Whether to press Enter after injecting the text.
    """
    if not text:
        return

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if mode not in ("clipboard", "unicode"):
        raise ValueError(f"Unsupported injection mode: {mode}")

    global _last_enter_ts
    if mode == "unicode":
        events = _unicode_events(normalized)
        # Send in chunks of 64 INPUT items (32 keydown+keyup pairs)
        chunk_size = 64
        for idx in range(0, len(events), chunk_size):
            _send_inputs(events[idx : idx + chunk_size])
            if idx + chunk_size < len(events):
                time.sleep(0.002)
        if auto_enter:
            time.sleep(0.02)
            _send_inputs(_combo_events((VK_RETURN,)))
            _last_enter_ts = time.monotonic()
        return

    global _clipboard_gen, _saved_clipboard, _restore_pending
    with _clipboard_lock:
        if not _restore_pending:
            try:
                _saved_clipboard = _get_clipboard_text()
            except OSError:
                _saved_clipboard = None
            _restore_pending = True

        _clipboard_gen += 1
        current_gen = _clipboard_gen

        _set_clipboard_text(normalized, hide_from_history=True)
        time.sleep(0.02)
        _send_inputs(_combo_events((VK_CONTROL, VK_V)))
        if auto_enter:
            time.sleep(0.04)
            _send_inputs(_combo_events((VK_RETURN,)))
            _last_enter_ts = time.monotonic()

        timer = threading.Timer(0.35, _restore_if_latest, args=(current_gen,))
        timer.daemon = True
        timer.start()


def send_hotkey(action: str) -> None:
    """Send a quick editing or submit hotkey to the active Windows window."""
    global _last_enter_ts
    if action == "enter":
        _send_inputs(_combo_events((VK_RETURN,)))
        _last_enter_ts = time.monotonic()
    elif action == "shift_enter":
        _send_inputs(_combo_events((VK_SHIFT, VK_RETURN)))
    elif action == "undo":
        _send_inputs(_combo_events((VK_CONTROL, VK_Z)))
    elif action == "backspace":
        _send_inputs(_combo_events((VK_BACK,)))
    else:
        raise ValueError(f"Unsupported hotkey action: {action}")


def _left_click_events() -> list[INPUT]:
    """Build left-button down and up INPUT events."""
    return [
        INPUT(
            type=INPUT_MOUSE,
            union=INPUT_UNION(
                mi=MOUSEINPUT(
                    dx=0,
                    dy=0,
                    mouseData=0,
                    dwFlags=MOUSEEVENTF_LEFTDOWN,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        ),
        INPUT(
            type=INPUT_MOUSE,
            union=INPUT_UNION(
                mi=MOUSEINPUT(
                    dx=0,
                    dy=0,
                    mouseData=0,
                    dwFlags=MOUSEEVENTF_LEFTUP,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        ),
    ]


def capture_target_at_cursor() -> dict[str, Any]:
    """Capture the current mouse coordinate and its owning root window."""
    pt = wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        raise RuntimeError("无法获取当前鼠标位置")
    hwnd = _user32.WindowFromPoint(pt)
    if not hwnd:
        raise RuntimeError("当前鼠标位置未检测到有效窗口")
    root_hwnd = _user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    if not root_hwnd:
        raise RuntimeError("无法识别目标窗口句柄")

    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(root_hwnd, buf, 256)
    title = buf.value.strip() or "当前窗口"
    return {
        "x": int(pt.x),
        "y": int(pt.y),
        "root_hwnd": int(root_hwnd),
        "title": title,
    }


def focus_locked_target(target: dict[str, Any]) -> bool:
    """Safely left-click the locked chat input coordinate if still owned by target window."""
    global _last_focus_click_ts
    if not target:
        return False

    try:
        x = int(target["x"])
        y = int(target["y"])
        root_hwnd = int(target["root_hwnd"])
    except (KeyError, TypeError, ValueError):
        return False

    if not root_hwnd or not _user32.IsWindow(root_hwnd):
        return False

    cur_hwnd = _user32.WindowFromPoint(wintypes.POINT(x, y))
    if not cur_hwnd:
        return False
    cur_root = _user32.GetAncestor(cur_hwnd, GA_ROOT) or cur_hwnd
    if int(cur_root) != root_hwnd:
        # Another window currently covers the locked point; never click unrelated UI
        return False

    with _focus_lock:
        now = time.monotonic()
        elapsed = now - _last_focus_click_ts
        fg_hwnd = _user32.GetForegroundWindow()
        if (
            elapsed < 0.6
            and fg_hwnd
            and int(fg_hwnd) == root_hwnd
            and _last_enter_ts <= _last_focus_click_ts
        ):
            return True

        if elapsed < 0.55:
            time.sleep(0.55 - elapsed)

        orig_pt = wintypes.POINT()
        has_orig = bool(_user32.GetCursorPos(ctypes.byref(orig_pt)))

        _user32.SetCursorPos(x, y)
        time.sleep(0.015)
        _send_inputs(_left_click_events())
        time.sleep(0.03)
        # Move caret from clicked coordinate to the very end so existing text is never split
        _send_inputs(_combo_events((VK_CONTROL, VK_END)))
        _last_focus_click_ts = time.monotonic()
        time.sleep(0.02)

        if has_orig:
            _user32.SetCursorPos(orig_pt.x, orig_pt.y)
        return True
