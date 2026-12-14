"""Local IPv4 network discovery and port helpers for Phone Voice Bridge."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import subprocess
from typing import Any

_VIRTUAL_KEYWORDS = (
    "vethernet",
    "virtualbox",
    "vmware",
    "hyper-v",
    "wsl",
    "docker",
    "tailscale",
    "zerotier",
    "loopback",
    "npcap",
    "tap-",
    "tun",
)

_PHYSICAL_KEYWORDS = (
    "wlan",
    "wi-fi",
    "wifi",
    "以太网",
    "ethernet",
)

_BLUETOOTH_KEYWORDS = (
    "bluetooth",
    "蓝牙",
)


def get_primary_ip() -> str | None:
    """Return the outbound primary IPv4 address without sending network traffic."""
    for target in (("223.5.5.5", 80), ("8.8.8.8", 80)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.5)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                return ip
        except OSError:
            continue
        finally:
            sock.close()
    return None


def _is_virtual_interface(name: str, ip: str) -> bool:
    """Heuristically identify virtual/tunnel adapters and their subnets."""
    lower = name.lower()
    if any(kw in lower for kw in _VIRTUAL_KEYWORDS):
        return True
    try:
        addr = ipaddress.IPv4Address(ip)
        if addr in ipaddress.IPv4Network("192.168.56.0/24"):
            return True
        if addr in ipaddress.IPv4Network("172.16.0.0/12"):
            return True
    except ipaddress.AddressValueError:
        return True
    return False


def _classify_interface(name: str, ip: str, primary_ip: str | None) -> tuple[str, int]:
    """Return (kind_label, priority) where lower priority ranks first."""
    lower = name.lower()
    if any(kw in lower for kw in _BLUETOOTH_KEYWORDS):
        return "蓝牙网络", 0

    is_virtual = _is_virtual_interface(name, ip)
    if primary_ip and ip == primary_ip and not is_virtual:
        return "当前主网络", 1

    if not is_virtual and any(kw in lower for kw in _PHYSICAL_KEYWORDS):
        return "局域网", 2

    if not is_virtual:
        return "其他网络", 3

    return "虚拟网卡", 5


def _query_windows_ipv4() -> list[tuple[str, str]]:
    """Query Windows IPv4 addresses and adapter aliases via PowerShell."""
    ps_cmd = (
        "Get-NetIPAddress -AddressFamily IPv4 | "
        "Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } | "
        "Select-Object InterfaceAlias, IPAddress | ConvertTo-Json -Compress"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=5,
        creationflags=creationflags,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return []

    parsed: Any = json.loads(proc.stdout)
    items = [parsed] if isinstance(parsed, dict) else list(parsed)
    results: list[tuple[str, str]] = []
    for item in items:
        ip = str(item.get("IPAddress", "")).strip()
        alias = str(item.get("InterfaceAlias", "")).strip() or "Network"
        if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
            results.append((alias, ip))
    return results


def _fallback_socket_ips() -> list[tuple[str, str]]:
    """Fallback IPv4 enumeration using stdlib socket."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    primary = get_primary_ip()
    if primary:
        seen.add(primary)
        found.append(("主网络", primary))

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip not in seen and not ip.startswith("127.") and not ip.startswith("169.254."):
                seen.add(ip)
                found.append(("本地网络", ip))
    except OSError:
        pass
    return found


def list_network_interfaces() -> list[dict[str, Any]]:
    """Return local IPv4 interfaces sorted by usability for phone connection."""
    primary_ip = get_primary_ip()
    raw_entries: list[tuple[str, str]] = []

    if os.name == "nt":
        try:
            raw_entries = _query_windows_ipv4()
        except (OSError, subprocess.SubprocessError, ValueError):
            raw_entries = []

    if not raw_entries:
        raw_entries = _fallback_socket_ips()

    deduped: dict[str, str] = {}
    for name, ip in raw_entries:
        if ip not in deduped:
            deduped[ip] = name

    interfaces: list[dict[str, Any]] = []
    for ip, name in deduped.items():
        kind, priority = _classify_interface(name, ip, primary_ip)
        interfaces.append(
            {
                "ip": ip,
                "name": name,
                "kind": kind,
                "priority": priority,
            }
        )

    interfaces.sort(key=lambda item: (item["priority"], item["name"], item["ip"]))
    return interfaces


def find_free_port(preferred: int = 8765, max_tries: int = 20) -> int:
    """Find an available TCP port on 0.0.0.0, starting from preferred."""
    for offset in range(max_tries):
        candidate = preferred + offset
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("0.0.0.0", candidate))
            return candidate
        except OSError:
            continue
        finally:
            sock.close()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("0.0.0.0", 0))
        return int(sock.getsockname()[1])
    finally:
        sock.close()
