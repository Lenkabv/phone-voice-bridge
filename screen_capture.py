"""Lightweight on-demand JPEG screen capture for Phone Voice Bridge."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import io
import threading
from typing import Any

from PIL import Image, ImageGrab

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77

DEFAULT_FOCUS_W = 780
DEFAULT_FOCUS_H = 580
MIN_CROP_SIZE = 240
MAX_CROP_SIZE = 2560

_user32 = ctypes.WinDLL("user32", use_last_error=True)

_user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
_user32.GetCursorPos.restype = wintypes.BOOL

_user32.GetForegroundWindow.argtypes = []
_user32.GetForegroundWindow.restype = wintypes.HWND

_user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = wintypes.BOOL

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

_capture_lock = threading.Lock()


def _clamp_box(
    left: int,
    top: int,
    right: int,
    bottom: int,
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    """Clamp crop rectangle to [0, width] x [0, height]."""
    left_c = max(0, min(left, width - 1))
    top_c = max(0, min(top, height - 1))
    right_c = max(left_c + 1, min(right, width))
    bottom_c = max(top_c + 1, min(bottom, height))
    return (left_c, top_c, right_c, bottom_c)


def _crop_around_point(
    img: Image.Image,
    px: int,
    py: int,
    crop_w: int = DEFAULT_FOCUS_W,
    crop_h: int = DEFAULT_FOCUS_H,
) -> Image.Image:
    """Crop a close-up region around (px, py) biased upward to show recent replies above input."""
    w, h = img.size
    eff_w = min(crop_w, w)
    eff_h = min(crop_h, h)

    left = px - eff_w // 2
    top = py - int(eff_h * 0.82)

    left = max(0, min(left, w - eff_w))
    top = max(0, min(top, h - eff_h))
    return img.crop((left, top, left + eff_w, top + eff_h))


def _get_cursor_pos() -> tuple[int, int] | None:
    """Return current screen cursor position (x, y) if available."""
    pt = wintypes.POINT()
    if not _user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return (int(pt.x), int(pt.y))


def _get_foreground_rect() -> tuple[int, int, int, int] | None:
    """Return (left, top, right, bottom) of the foreground window if available."""
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None
    rect = wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def capture_screen_jpeg(
    scope: str = "focus",
    locked_target: dict[str, Any] | None = None,
    quality: int = 88,
    crop_w: int | None = None,
    crop_h: int | None = None,
) -> bytes:
    """Capture focus close-up or full screen and encode as crisp JPEG bytes."""
    if scope not in ("focus", "full"):
        raise ValueError(f"Unsupported capture scope: {scope}")

    eff_w = max(MIN_CROP_SIZE, min(int(crop_w) if crop_w is not None else DEFAULT_FOCUS_W, MAX_CROP_SIZE))
    eff_h = max(MIN_CROP_SIZE, min(int(crop_h) if crop_h is not None else DEFAULT_FOCUS_H, MAX_CROP_SIZE))

    with _capture_lock:
        img = ImageGrab.grab()
        offset_x = 0
        offset_y = 0

        if scope == "focus":
            focal_pt: tuple[int, int] | None = None
            if locked_target is not None:
                try:
                    focal_pt = (int(locked_target["x"]), int(locked_target["y"]))
                except (KeyError, TypeError, ValueError):
                    focal_pt = None

            if focal_pt is None:
                focal_pt = _get_cursor_pos()

            if focal_pt is not None:
                fx, fy = focal_pt
                if fx < 0 or fy < 0 or fx >= img.width or fy >= img.height:
                    img = ImageGrab.grab(all_screens=True)
                    offset_x = int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
                    offset_y = int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
                img = _crop_around_point(img, fx - offset_x, fy - offset_y, crop_w=eff_w, crop_h=eff_h)
            else:
                rect = _get_foreground_rect()
                if rect is not None:
                    left, top, right, bottom = rect
                    box = _clamp_box(
                        left - offset_x,
                        top - offset_y,
                        right - offset_x,
                        bottom - offset_y,
                        img.width,
                        img.height,
                    )
                    if (box[2] - box[0]) >= 120 and (box[3] - box[1]) >= 120:
                        img = img.crop(box)

        if img.width > 2560:
            new_height = max(1, int(img.height * (2560 / img.width)))
            resampling = getattr(Image, "Resampling", Image)
            img = img.resize((2560, new_height), resampling.LANCZOS)

        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=quality, subsampling=0)
        return buf.getvalue()
