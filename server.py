"""Local HTTP bridge server and configuration management for Phone Voice Bridge."""

from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import secrets
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse

import network_utils
import screen_capture
import tls_utils
import win_input

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_INDEX_PATH = BASE_DIR / "static" / "index.html"
DEFAULT_VIEWER_PATH = BASE_DIR / "static" / "viewer.html"
DEFAULT_RECEIVE_DIR = BASE_DIR / "received"
DEFAULT_MESSAGES_PATH = BASE_DIR / "transfer_messages.json"
DEFAULT_LATEST_APK_CANDIDATES = (
    BASE_DIR / "HTTP-Shortcuts" / "HTTPShortcuts" / "app" / "build" / "outputs" / "apk" / "release" / "app-arm64-v8a-release.apk",
    BASE_DIR / "HTTP-Shortcuts" / "HTTPShortcuts" / "app" / "build" / "outputs" / "apk" / "debug" / "app-arm64-v8a-debug.apk",
    BASE_DIR / "HTTP-Shortcuts" / "HTTPShortcuts" / "app" / "build" / "outputs" / "apk" / "debug" / "app-universal-debug.apk",
)

MAX_BODY_BYTES = 65536
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024
MAX_MESSAGE_CHARS = 32768
MAX_MESSAGES = 100
STREAM_CHUNK_SIZE = 65536
VALID_MODES = ("clipboard", "unicode")
VALID_ACTIONS = ("enter", "shift_enter", "undo", "backspace")
_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def sanitize_filename(raw_name: str) -> str:
    """Return a safe single-segment filename suitable for Windows/Android storage."""
    decoded = unquote((raw_name or "").strip())
    # Handle both Windows and POSIX path separators regardless of host OS
    base = decoded.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", base).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return f"file_{int(time.time())}.bin"
    return cleaned[:200]


def unique_dest_path(directory: Path, filename: str) -> Path:
    """Return a non-colliding destination Path inside directory."""
    directory.mkdir(parents=True, exist_ok=True)
    safe_name = sanitize_filename(filename)
    stem = Path(safe_name).stem or "file"
    suffix = Path(safe_name).suffix
    resolved_dir = directory.resolve()

    candidate = directory / safe_name
    counter = 1
    while candidate.exists():
        candidate = directory / f"{stem} ({counter}){suffix}"
        counter += 1

    if candidate.resolve().parent != resolved_dir:
        raise ValueError("Unsafe destination path")
    return candidate


def format_mtime(ts: float) -> str:
    """Format epoch seconds into local readable timestamp."""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def generate_token() -> str:
    """Generate a URL-safe pairing token."""
    return secrets.token_urlsafe(12)


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load config.json, creating defaults if missing or invalid."""
    defaults: dict[str, Any] = {
        "token": generate_token(),
        "port": 8765,
        "mode": "clipboard",
        "receive_dir": str(DEFAULT_RECEIVE_DIR),
        "shared_files": [],
        "latest_apk_auto": True,
        "https_enabled": False,
    }
    if config_path.exists():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                token = str(raw.get("token", "")).strip()
                port = raw.get("port", 8765)
                mode = str(raw.get("mode", "clipboard")).strip()
                raw_receive_dir = raw.get("receive_dir")
                raw_shared = raw.get("shared_files")
                raw_auto_apk = raw.get("latest_apk_auto")
                raw_https = raw.get("https_enabled")
                if token:
                    defaults["token"] = token
                if isinstance(port, int) and 1 <= port <= 65535:
                    defaults["port"] = port
                if mode in VALID_MODES:
                    defaults["mode"] = mode
                if isinstance(raw_receive_dir, str) and raw_receive_dir.strip():
                    defaults["receive_dir"] = raw_receive_dir.strip()
                if isinstance(raw_shared, list):
                    defaults["shared_files"] = [
                        str(item).strip()
                        for item in raw_shared
                        if isinstance(item, str) and str(item).strip()
                    ]
                if isinstance(raw_auto_apk, bool):
                    defaults["latest_apk_auto"] = raw_auto_apk
                if isinstance(raw_https, bool):
                    defaults["https_enabled"] = raw_https

                if (
                    token == defaults["token"]
                    and raw.get("port") == defaults["port"]
                    and raw.get("mode") == defaults["mode"]
                    and raw_receive_dir == defaults["receive_dir"]
                    and raw_shared == defaults["shared_files"]
                    and raw_auto_apk == defaults["latest_apk_auto"]
                    and raw_https == defaults["https_enabled"]
                ):
                    return defaults
        except (OSError, ValueError):
            pass

    save_config(defaults, config_path)
    return defaults


def save_config(config: dict[str, Any], config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    """Persist configuration to config.json."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


class _BridgeHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], bridge: "VoiceBridgeServer") -> None:
        self.bridge = bridge
        super().__init__(server_address, _BridgeRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ssl.SSLError, ConnectionResetError, BrokenPipeError, TimeoutError, EOFError)):
            return
        super().handle_error(request, client_address)


class _BridgeRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress default stderr logging; events go through bridge.on_event
        return

    def _send_json(self, status: int, payload: dict[str, Any], close_conn: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if close_conn:
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if close_conn:
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html_bytes: bytes) -> None:
        self._send_bytes(200, "text/html; charset=utf-8", html_bytes)

    def _check_auth(self) -> bool:
        provided = (self.headers.get("X-Auth-Token") or "").strip()
        if not provided:
            params = parse_qs(urlparse(self.path).query)
            provided = (params.get("token", [""])[0] or "").strip()
        expected = self.server.bridge.token  # type: ignore[attr-defined]
        if not provided or not hmac.compare_digest(provided, expected):
            close_conn = self.command != "GET"
            self._send_json(401, {"ok": False, "error": "配对码无效或缺失"}, close_conn=close_conn)
            return False
        return True

    def _drain_optional_body(self) -> None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is not None:
            try:
                length = int(raw_len)
                if 0 < length <= MAX_BODY_BYTES:
                    self.rfile.read(length)
            except ValueError:
                pass

    def _handle_quick_action(self, action: str) -> None:
        bridge: VoiceBridgeServer = self.server.bridge  # type: ignore[attr-defined]
        client_ip = self.client_address[0]
        try:
            bridge.send_hotkey_fn(action)
        except Exception as exc:
            bridge.emit_event("error", {"ip": client_ip, "error": str(exc)})
            self._send_json(500, {"ok": False, "error": f"快捷按键失败: {exc}"})
            return

        bridge.emit_event("action", {"ip": client_ip, "action": action})
        messages = {
            "enter": "已发送回车",
            "undo": "已撤回",
        }
        self._send_json(
            200,
            {"ok": True, "action": action, "message": messages.get(action, "操作完成")},
        )

    def _read_json_body(self) -> dict[str, Any] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._send_json(400, {"ok": False, "error": "缺少 Content-Length"}, close_conn=True)
            return None
        try:
            length = int(raw_len)
        except ValueError:
            self._send_json(400, {"ok": False, "error": "无效的 Content-Length"}, close_conn=True)
            return None

        if length < 0:
            self._send_json(400, {"ok": False, "error": "无效的 Content-Length"}, close_conn=True)
            return None
        if length > MAX_BODY_BYTES:
            self._send_json(
                413,
                {"ok": False, "error": f"请求体过大 (最大 {MAX_BODY_BYTES} 字节)"},
                close_conn=True,
            )
            return None

        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._send_json(400, {"ok": False, "error": "JSON 解析失败"})
            return None

        if not isinstance(data, dict):
            self._send_json(400, {"ok": False, "error": "JSON 根对象必须是字典"})
            return None
        return data

    def do_GET(self) -> None:
        bridge: VoiceBridgeServer = self.server.bridge  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/":
            try:
                html_bytes = bridge.index_path.read_bytes()
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": f"无法读取页面文件: {exc}"})
                return
            self._send_html(html_bytes)
            return

        if path == "/viewer":
            try:
                html_bytes = bridge.viewer_path.read_bytes()
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": f"无法读取看屏页面: {exc}"})
                return
            self._send_html(html_bytes)
            return

        if path == "/api/quick/enter":
            if not self._check_auth():
                return
            self._handle_quick_action("enter")
            return

        if path == "/api/quick/undo":
            if not self._check_auth():
                return
            self._handle_quick_action("undo")
            return

        if path == "/api/ping":
            if not self._check_auth():
                return
            client_ip = self.client_address[0]
            target = bridge.locked_target
            bridge.emit_event("ping", {"ip": client_ip})
            self._send_json(
                200,
                {
                    "ok": True,
                    "mode": bridge.mode,
                    "locked": target is not None,
                    "lock_title": target["title"] if target else "",
                    "https": bridge.https_enabled,
                    "cert_sha256": bridge.cert_fingerprint,
                },
            )
            return

        if path == "/api/screen":
            if not self._check_auth():
                return
            params = parse_qs(parsed.query)
            scope = params.get("scope", ["focus"])[0].strip() or "focus"
            if scope not in ("focus", "full"):
                self._send_json(400, {"ok": False, "error": f"不支持的预览范围: {scope}"})
                return

            crop_w: int | None = None
            crop_h: int | None = None
            for key in ("w", "h"):
                raw_val = params.get(key, [None])[0]
                if raw_val is not None and raw_val.strip() != "":
                    try:
                        parsed_int = int(raw_val)
                        if parsed_int <= 0:
                            raise ValueError
                    except ValueError:
                        self._send_json(400, {"ok": False, "error": f"参数 {key} 必须为正整数"})
                        return
                    if key == "w":
                        crop_w = parsed_int
                    else:
                        crop_h = parsed_int

            try:
                jpeg = bridge.capture_screen_fn(
                    scope=scope,
                    locked_target=bridge.locked_target,
                    crop_w=crop_w,
                    crop_h=crop_h,
                )
            except Exception as exc:
                self._send_json(500, {"ok": False, "error": f"截屏失败: {exc}"})
                return
            self._send_bytes(200, "image/jpeg", jpeg)
            return

        if path == "/api/transfer/state":
            if not self._check_auth():
                return
            self._send_json(200, {"ok": True, **bridge.get_transfer_state()})
            return

        if path.startswith("/api/transfer/download/"):
            if not self._check_auth():
                return
            file_id = unquote(path[len("/api/transfer/download/"):]).strip("/")
            file_path = bridge.resolve_download_path(file_id)
            if file_path is None or not file_path.is_file():
                self._send_json(404, {"ok": False, "error": "文件不存在或已被移除"})
                return

            try:
                file_size = file_path.stat().st_size
            except OSError as exc:
                self._send_json(500, {"ok": False, "error": f"读取文件信息失败: {exc}"})
                return

            if file_path.suffix.lower() == ".apk":
                content_type = "application/vnd.android.package-archive"
            else:
                guessed, _ = mimetypes.guess_type(file_path.name)
                content_type = guessed or "application/octet-stream"

            ascii_fallback = re.sub(r"[^A-Za-z0-9._-]", "_", file_path.name).strip("._") or "download.bin"
            utf8_quoted = quote(file_path.name, safe="")
            disposition = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{utf8_quoted}"

            try:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("Content-Disposition", disposition)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with file_path.open("rb") as f:
                    while True:
                        chunk = f.read(STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except OSError as exc:
                bridge.emit_event("error", {"ip": self.client_address[0], "error": f"发送文件失败: {exc}"})
                return

            bridge.emit_event(
                "file_sent",
                {"ip": self.client_address[0], "name": file_path.name, "size": file_size},
            )
            return

        self._send_json(404, {"ok": False, "error": "接口不存在"})

    def do_POST(self) -> None:
        bridge: VoiceBridgeServer = self.server.bridge  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        path = parsed.path

        if path not in (
            "/api/type",
            "/api/action",
            "/api/lock",
            "/api/unlock",
            "/api/quick/enter",
            "/api/quick/undo",
            "/api/transfer/upload",
            "/api/transfer/messages",
            "/api/transfer/messages/clear",
        ):
            self._send_json(404, {"ok": False, "error": "接口不存在"})
            return

        if not self._check_auth():
            return

        client_ip = self.client_address[0]

        if path == "/api/transfer/upload":
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                self._send_json(400, {"ok": False, "error": "缺少 Content-Length"}, close_conn=True)
                return
            try:
                length = int(raw_len)
            except ValueError:
                self._send_json(400, {"ok": False, "error": "无效的 Content-Length"}, close_conn=True)
                return
            if length < 0:
                self._send_json(400, {"ok": False, "error": "无效的 Content-Length"}, close_conn=True)
                return
            if length > MAX_UPLOAD_BYTES:
                self._send_json(
                    413,
                    {"ok": False, "error": f"文件过大 (最大 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)"},
                    close_conn=True,
                )
                return

            header_name = self.headers.get("X-File-Name")
            if header_name:
                raw_name = header_name
            else:
                params = parse_qs(parsed.query)
                raw_name = params.get("name", [""])[0]
            safe_name = sanitize_filename(raw_name)

            dest_dir = bridge.receive_dir
            dest_dir.mkdir(parents=True, exist_ok=True)
            part_path = dest_dir / f".upload_{secrets.token_hex(6)}.part"
            written = 0
            try:
                with part_path.open("wb") as out_file:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(STREAM_CHUNK_SIZE, remaining))
                        if not chunk:
                            raise EOFError("上传连接意外中断")
                        out_file.write(chunk)
                        written += len(chunk)
                        remaining -= len(chunk)
                final_path = bridge.finalize_uploaded_file(part_path, safe_name)
            except Exception as exc:
                try:
                    part_path.unlink(missing_ok=True)
                except OSError:
                    pass
                bridge.emit_event("error", {"ip": client_ip, "error": f"接收文件失败: {exc}"})
                self._send_json(500, {"ok": False, "error": f"保存上传文件失败: {exc}"}, close_conn=True)
                return

            bridge.add_message(
                sender="phone",
                text=f"已发送文件: {final_path.name}",
                kind="file",
                file_meta={
                    "file_name": final_path.name,
                    "file_size": written,
                    "is_apk": final_path.suffix.lower() == ".apk",
                },
            )
            bridge.emit_event(
                "file_received",
                {
                    "ip": client_ip,
                    "name": final_path.name,
                    "size": written,
                    "path": str(final_path),
                },
            )
            self._send_json(
                200,
                {
                    "ok": True,
                    "name": final_path.name,
                    "size": written,
                    "receive_dir": str(dest_dir),
                },
            )
            return

        if path == "/api/transfer/messages/clear":
            self._drain_optional_body()
            bridge.clear_messages()
            bridge.emit_event("messages_cleared", {"ip": client_ip})
            self._send_json(200, {"ok": True})
            return

        if path == "/api/quick/enter":
            self._drain_optional_body()
            self._handle_quick_action("enter")
            return

        if path == "/api/quick/undo":
            self._drain_optional_body()
            self._handle_quick_action("undo")
            return

        if path in ("/api/lock", "/api/unlock"):
            self._drain_optional_body()

            if path == "/api/lock":
                try:
                    target = bridge.capture_target_fn()
                except Exception as exc:
                    bridge.emit_event("error", {"ip": client_ip, "error": str(exc)})
                    self._send_json(500, {"ok": False, "error": f"锁定失败: {exc}"})
                    return
                bridge.locked_target = target
                bridge.emit_event("lock", {"ip": client_ip, **target})
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "locked": True,
                        "title": target["title"],
                        "x": target["x"],
                        "y": target["y"],
                    },
                )
                return

            bridge.clear_locked_target()
            bridge.emit_event("unlock", {"ip": client_ip})
            self._send_json(200, {"ok": True, "locked": False})
            return

        data = self._read_json_body()
        if data is None:
            return

        if path == "/api/type":
            text = data.get("text")
            if not isinstance(text, str) or not text:
                self._send_json(400, {"ok": False, "error": "text 必须为非空字符串"})
                return

            auto_enter = bool(data.get("auto_enter", False))
            req_mode = data.get("mode")
            if req_mode is not None and req_mode not in VALID_MODES:
                self._send_json(400, {"ok": False, "error": f"不支持的输入模式: {req_mode}"})
                return
            effective_mode = str(req_mode) if req_mode else bridge.mode

            locked_target = bridge.locked_target
            if locked_target is not None:
                try:
                    bridge.focus_target_fn(locked_target)
                except Exception as exc:
                    bridge.emit_event("error", {"ip": client_ip, "error": f"自动聚焦失败: {exc}"})

            try:
                bridge.inject_text_fn(text, mode=effective_mode, auto_enter=auto_enter)
            except Exception as exc:
                bridge.emit_event("error", {"ip": client_ip, "error": str(exc)})
                self._send_json(500, {"ok": False, "error": f"上屏失败: {exc}"})
                return

            bridge.emit_event(
                "type",
                {
                    "ip": client_ip,
                    "text": text,
                    "auto_enter": auto_enter,
                    "mode": effective_mode,
                },
            )
            self._send_json(200, {"ok": True, "length": len(text)})
            return

        if path == "/api/transfer/messages":
            text = data.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"ok": False, "error": "text 必须为非空字符串"})
                return
            if len(text) > MAX_MESSAGE_CHARS:
                self._send_json(413, {"ok": False, "error": f"消息过长 (最多 {MAX_MESSAGE_CHARS} 字符)"})
                return
            sender = data.get("sender", "phone")
            if sender not in ("phone", "pc"):
                sender = "phone"
            msg = bridge.add_message(sender=sender, text=text.strip(), kind="text")
            bridge.emit_event("message", {"ip": client_ip, "sender": sender, "text": msg["text"], "id": msg["id"]})
            self._send_json(200, {"ok": True, "message": msg})
            return

        # /api/action
        action = data.get("action")
        if not isinstance(action, str) or action not in VALID_ACTIONS:
            self._send_json(400, {"ok": False, "error": f"不支持的快捷操作: {action}"})
            return

        try:
            bridge.send_hotkey_fn(action)
        except Exception as exc:
            bridge.emit_event("error", {"ip": client_ip, "error": str(exc)})
            self._send_json(500, {"ok": False, "error": f"快捷按键失败: {exc}"})
            return

        bridge.emit_event("action", {"ip": client_ip, "action": action})
        self._send_json(200, {"ok": True})


class VoiceBridgeServer:
    """Threaded HTTP server bridging phone web input to local Windows controls."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8765,
        token: str | None = None,
        mode: str = "clipboard",
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        inject_text_fn: Callable[..., None] | None = None,
        send_hotkey_fn: Callable[[str], None] | None = None,
        capture_target_fn: Callable[[], dict[str, Any]] | None = None,
        focus_target_fn: Callable[[dict[str, Any]], bool] | None = None,
        capture_screen_fn: Callable[..., bytes] | None = None,
        index_path: Path = DEFAULT_INDEX_PATH,
        viewer_path: Path = DEFAULT_VIEWER_PATH,
        receive_dir: Path | str = DEFAULT_RECEIVE_DIR,
        shared_files: list[str] | None = None,
        latest_apk_auto: bool = True,
        latest_apk_candidates: tuple[Path, ...] = DEFAULT_LATEST_APK_CANDIDATES,
        messages_path: Path | None = None,
        https_enabled: bool = False,
        cert_path: Path = tls_utils.DEFAULT_CERT_PATH,
        key_path: Path = tls_utils.DEFAULT_KEY_PATH,
    ) -> None:
        if mode not in VALID_MODES:
            raise ValueError(f"Unsupported mode: {mode}")
        self.host = host
        self.requested_port = port
        self._lock = threading.Lock()
        self._token = token or generate_token()
        self._mode = mode
        self._locked_target: dict[str, Any] | None = None
        self.on_event = on_event
        self.inject_text_fn = inject_text_fn or win_input.inject_text
        self.send_hotkey_fn = send_hotkey_fn or win_input.send_hotkey
        self.capture_target_fn = capture_target_fn or win_input.capture_target_at_cursor
        self.focus_target_fn = focus_target_fn or win_input.focus_locked_target
        self.capture_screen_fn = capture_screen_fn or screen_capture.capture_screen_jpeg
        self.index_path = index_path
        self.viewer_path = viewer_path
        self._receive_dir = Path(receive_dir)
        self._latest_apk_auto = bool(latest_apk_auto)
        self._latest_apk_candidates = tuple(Path(p) for p in latest_apk_candidates)
        self._messages_path = Path(messages_path) if messages_path is not None else None
        self._shared_files: dict[str, Path] = {}
        for item in shared_files or ():
            p = Path(item)
            if p.is_file():
                fid = self._make_file_id(p)
                self._shared_files[fid] = p
        self._messages: list[dict[str, Any]] = self._load_messages()
        self._https_enabled = bool(https_enabled)
        self._cert_path = Path(cert_path)
        self._key_path = Path(key_path)
        self._cert_fingerprint = ""
        self._httpd: _BridgeHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _make_file_id(path: Path) -> str:
        digest = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()[:12]
        return f"f_{digest}"

    @property
    def receive_dir(self) -> Path:
        with self._lock:
            return self._receive_dir

    @receive_dir.setter
    def receive_dir(self, value: Path | str) -> None:
        with self._lock:
            self._receive_dir = Path(value)

    @property
    def latest_apk_auto(self) -> bool:
        with self._lock:
            return self._latest_apk_auto

    @latest_apk_auto.setter
    def latest_apk_auto(self, value: bool) -> None:
        with self._lock:
            self._latest_apk_auto = bool(value)

    def _detect_latest_apk_locked(self) -> Path | None:
        for candidate in self._latest_apk_candidates:
            if candidate.is_file():
                return candidate
        return None

    def finalize_uploaded_file(self, part_path: Path, filename: str) -> Path:
        with self._lock:
            dest_dir = self._receive_dir
            final_path = unique_dest_path(dest_dir, filename)
            part_path.replace(final_path)
            return final_path

    def add_shared_file(self, file_path: Path | str, announce: bool = True) -> dict[str, Any]:
        target = Path(file_path)
        if not target.is_file():
            raise FileNotFoundError(f"文件不存在: {target}")
        stat = target.stat()
        fid = self._make_file_id(target)
        entry = {
            "id": fid,
            "name": target.name,
            "size": stat.st_size,
            "mtime": format_mtime(stat.st_mtime),
            "is_apk": target.suffix.lower() == ".apk",
            "is_auto_apk": False,
        }
        with self._lock:
            already = fid in self._shared_files
            self._shared_files[fid] = target
        if announce and not already:
            self.add_message(
                sender="pc",
                text=f"共享了文件: {target.name}",
                kind="file",
                file_meta={
                    "file_id": fid,
                    "file_name": target.name,
                    "file_size": stat.st_size,
                    "is_apk": target.suffix.lower() == ".apk",
                },
            )
        return entry

    def remove_shared_file(self, file_id: str) -> bool:
        with self._lock:
            return self._shared_files.pop(file_id, None) is not None

    def clear_shared_files(self) -> None:
        with self._lock:
            self._shared_files.clear()

    def get_shared_file_paths(self) -> list[str]:
        with self._lock:
            return [str(p) for p in self._shared_files.values() if p.is_file()]

    def list_shared_files(self) -> list[dict[str, Any]]:
        with self._lock:
            entries: list[dict[str, Any]] = []
            seen_resolved: set[Path] = set()

            if self._latest_apk_auto:
                apk_path = self._detect_latest_apk_locked()
                if apk_path is not None:
                    try:
                        st = apk_path.stat()
                        seen_resolved.add(apk_path.resolve())
                        entries.append(
                            {
                                "id": "latest_apk",
                                "name": apk_path.name,
                                "size": st.st_size,
                                "mtime": format_mtime(st.st_mtime),
                                "is_apk": True,
                                "is_auto_apk": True,
                                "path": str(apk_path),
                            }
                        )
                    except OSError:
                        pass

            stale_ids: list[str] = []
            for fid, path in self._shared_files.items():
                if not path.is_file():
                    stale_ids.append(fid)
                    continue
                try:
                    resolved = path.resolve()
                    if resolved in seen_resolved:
                        continue
                    seen_resolved.add(resolved)
                    st = path.stat()
                except OSError:
                    continue
                entries.append(
                    {
                        "id": fid,
                        "name": path.name,
                        "size": st.st_size,
                        "mtime": format_mtime(st.st_mtime),
                        "is_apk": path.suffix.lower() == ".apk",
                        "is_auto_apk": False,
                        "path": str(path),
                    }
                )
            for fid in stale_ids:
                self._shared_files.pop(fid, None)
            return entries

    def resolve_download_path(self, file_id: str) -> Path | None:
        with self._lock:
            if file_id == "latest_apk":
                if not self._latest_apk_auto:
                    return None
                return self._detect_latest_apk_locked()
            path = self._shared_files.get(file_id)
            if path is not None and path.is_file():
                return path
            return None

    def list_received_files(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            dest_dir = self._receive_dir
        if not dest_dir.is_dir():
            return []
        rows: list[tuple[float, dict[str, Any]]] = []
        try:
            for item in dest_dir.iterdir():
                if not item.is_file() or item.name.endswith(".part"):
                    continue
                try:
                    st = item.stat()
                except OSError:
                    continue
                rows.append(
                    (
                        st.st_mtime,
                        {
                            "name": item.name,
                            "size": st.st_size,
                            "mtime": format_mtime(st.st_mtime),
                        },
                    )
                )
        except OSError:
            return []
        rows.sort(key=lambda pair: pair[0], reverse=True)
        return [entry for _mtime, entry in rows[:limit]]

    def _load_messages(self) -> list[dict[str, Any]]:
        if self._messages_path is None or not self._messages_path.exists():
            return []
        try:
            raw = json.loads(self._messages_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)][-MAX_MESSAGES:]
        except (OSError, ValueError):
            pass
        return []

    def _save_messages_locked(self) -> None:
        if self._messages_path is None:
            return
        try:
            self._messages_path.parent.mkdir(parents=True, exist_ok=True)
            self._messages_path.write_text(
                json.dumps(self._messages, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def add_message(
        self,
        sender: str,
        text: str,
        kind: str = "text",
        file_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        msg: dict[str, Any] = {
            "id": f"m_{secrets.token_hex(6)}",
            "sender": sender if sender in ("pc", "phone") else "phone",
            "kind": kind if kind in ("text", "file") else "text",
            "text": text,
            "created_at": datetime.fromtimestamp(now).strftime("%H:%M:%S"),
            "ts": now,
        }
        if file_meta:
            for key in ("file_id", "file_name", "file_size", "is_apk"):
                if key in file_meta:
                    msg[key] = file_meta[key]
        with self._lock:
            self._messages.append(msg)
            if len(self._messages) > MAX_MESSAGES:
                self._messages = self._messages[-MAX_MESSAGES:]
            self._save_messages_locked()
        return msg

    def list_messages(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(m) for m in self._messages]

    def clear_messages(self) -> None:
        with self._lock:
            self._messages.clear()
            self._save_messages_locked()

    def get_transfer_state(self) -> dict[str, Any]:
        shared_public = [
            {k: v for k, v in item.items() if k != "path"}
            for item in self.list_shared_files()
        ]
        return {
            "receive_dir": str(self.receive_dir),
            "shared_files": shared_public,
            "received_files": self.list_received_files(),
            "messages": self.list_messages(),
            "https": self.https_enabled,
            "cert_sha256": self.cert_fingerprint,
        }

    @property
    def locked_target(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._locked_target) if self._locked_target is not None else None

    @locked_target.setter
    def locked_target(self, target: dict[str, Any] | None) -> None:
        with self._lock:
            self._locked_target = dict(target) if target is not None else None

    def clear_locked_target(self) -> None:
        with self._lock:
            self._locked_target = None

    @property
    def token(self) -> str:
        with self._lock:
            return self._token

    @token.setter
    def token(self, value: str) -> None:
        with self._lock:
            self._token = value

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        if value not in VALID_MODES:
            raise ValueError(f"Unsupported mode: {value}")
        with self._lock:
            self._mode = value

    @property
    def https_enabled(self) -> bool:
        with self._lock:
            return self._https_enabled

    @property
    def scheme(self) -> str:
        return "https" if self.https_enabled else "http"

    @property
    def cert_fingerprint(self) -> str:
        with self._lock:
            return self._cert_fingerprint

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.requested_port

    def emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, payload)
            except Exception:
                pass

    def start(self) -> int:
        """Start the HTTP/HTTPS server in a daemon thread and return the bound port."""
        if self._httpd is not None:
            return self.port
        httpd = _BridgeHTTPServer((self.host, self.requested_port), self)
        try:
            if self.https_enabled:
                extra_ips = [item.get("ip", "") for item in network_utils.list_network_interfaces()]
                cert_file, key_file, fp = tls_utils.ensure_self_signed_cert(
                    cert_path=self._cert_path,
                    key_path=self._key_path,
                    extra_ips=extra_ips,
                )
                ssl_ctx = tls_utils.build_ssl_context(cert_file, key_file)
                httpd.socket = ssl_ctx.wrap_socket(httpd.socket, server_side=True)
                with self._lock:
                    self._cert_fingerprint = fp
            else:
                with self._lock:
                    self._cert_fingerprint = ""
        except Exception:
            httpd.server_close()
            raise

        self._httpd = httpd
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="PhoneVoiceBridgeHTTP",
            daemon=True,
        )
        self._thread.start()
        return self.port

    def restart(self, https_enabled: bool | None = None) -> int:
        """Restart the server in place, optionally toggling HTTPS while keeping runtime state."""
        bound_port = self.port
        self.stop()
        if bound_port > 0:
            self.requested_port = bound_port
        if https_enabled is not None:
            with self._lock:
                self._https_enabled = bool(https_enabled)
        return self.start()

    def stop(self) -> None:
        """Shut down the HTTP server and wait briefly for its thread."""
        httpd = self._httpd
        thread = self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
