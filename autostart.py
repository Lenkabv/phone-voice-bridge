"""Windows per-user auto-start management via HKCU Run registry key."""

from __future__ import annotations

from pathlib import Path
import sys
import winreg

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_VALUE_NAME = "PhoneVoiceBridge"


def resolve_pythonw(python_exe: Path | None = None) -> Path:
    """Return sibling pythonw.exe if available, otherwise the given/current executable."""
    base = python_exe or Path(sys.executable)
    candidate = base.with_name("pythonw.exe")
    if candidate.exists():
        return candidate
    return base


def build_autostart_command(
    app_path: Path,
    python_exe: Path | None = None,
    minimized: bool = True,
) -> str:
    """Build the quoted command line stored in the Windows Run registry value."""
    exe = resolve_pythonw(python_exe)
    cmd = f'"{exe}" "{app_path.resolve()}"'
    if minimized:
        cmd += " --minimized"
    return cmd


def is_autostart_enabled(value_name: str = DEFAULT_VALUE_NAME) -> bool:
    """Return True if the HKCU Run entry exists and holds a non-empty command."""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_KEY_PATH,
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return isinstance(val, str) and bool(val.strip())
    except FileNotFoundError:
        return False


def set_autostart(
    enabled: bool,
    app_path: Path,
    minimized: bool = True,
    value_name: str = DEFAULT_VALUE_NAME,
) -> str | None:
    """Enable or disable the HKCU Run entry for the current Windows user."""
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER,
        RUN_KEY_PATH,
        0,
        winreg.KEY_SET_VALUE,
    ) as key:
        if enabled:
            cmd = build_autostart_command(app_path, minimized=minimized)
            winreg.SetValueEx(key, value_name, 0, winreg.REG_SZ, cmd)
            return cmd
        try:
            winreg.DeleteValue(key, value_name)
        except FileNotFoundError:
            pass
        return None
