"""Automated tests for Phone Voice Bridge core modules."""

from __future__ import annotations

import ctypes
import hashlib
import http.client
import io
import json
from pathlib import Path
import ssl
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as bridge_app  # noqa: E402
import autostart  # noqa: E402
import network_utils  # noqa: E402
import screen_capture  # noqa: E402
import server as bridge_server  # noqa: E402
import tls_utils  # noqa: E402
import win_input  # noqa: E402


class TestWinInput(unittest.TestCase):
    def test_input_struct_size_64bit(self) -> None:
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(win_input.INPUT), 40)

    def test_unicode_events_surrogate_and_shift_enter(self) -> None:
        events = win_input._unicode_events("你好😀\n世界")
        # "你"(2) + "好"(2) + "😀"(2 code units * 2 = 4) + Shift+Enter(4) + "世"(2) + "界"(2) = 16
        self.assertEqual(len(events), 16)

        # Surrogate pair code units for 😀 (U+1F600 -> 0xD83D, 0xDE00)
        unicode_scans = [
            ev.union.ki.wScan
            for ev in events
            if ev.union.ki.dwFlags & win_input.KEYEVENTF_UNICODE
        ]
        self.assertIn(0xD83D, unicode_scans)
        self.assertIn(0xDE00, unicode_scans)

        # Newline must emit Shift+Enter (VK_SHIFT down, VK_RETURN down/up, VK_SHIFT up)
        vk_seq = [
            (ev.union.ki.wVk, bool(ev.union.ki.dwFlags & win_input.KEYEVENTF_KEYUP))
            for ev in events
            if not (ev.union.ki.dwFlags & win_input.KEYEVENTF_UNICODE)
        ]
        self.assertEqual(
            vk_seq,
            [
                (win_input.VK_SHIFT, False),
                (win_input.VK_RETURN, False),
                (win_input.VK_RETURN, True),
                (win_input.VK_SHIFT, True),
            ],
        )

    def test_inject_text_modes_and_hotkeys_mocked(self) -> None:
        captured: list[list[win_input.INPUT]] = []

        def fake_send(inputs: list[win_input.INPUT]) -> int:
            captured.append(inputs)
            return len(inputs)

        with mock.patch.object(win_input, "_send_inputs", side_effect=fake_send):
            win_input.inject_text("测试", mode="unicode", auto_enter=False)
            self.assertEqual(len(captured), 1)
            self.assertEqual(len(captured[0]), 4)

            captured.clear()
            with (
                mock.patch.object(win_input, "_get_clipboard_text", return_value="orig"),
                mock.patch.object(win_input, "_set_clipboard_text") as mock_set_clip,
                mock.patch.object(win_input.threading, "Timer") as mock_timer,
            ):
                win_input.inject_text("测试中文", mode="clipboard", auto_enter=True)
                mock_set_clip.assert_called_once_with("测试中文", hide_from_history=True)
                mock_timer.assert_called_once()
                # Reset pending restore flag since Timer was mocked
                with win_input._clipboard_lock:
                    win_input._restore_pending = False
                    win_input._saved_clipboard = None

            # Should have sent Ctrl+V (4 events) and Enter (2 events)
            self.assertEqual(len(captured), 2)
            self.assertEqual(len(captured[0]), 4)
            self.assertEqual(len(captured[1]), 2)

            captured.clear()
            for action in ("enter", "shift_enter", "undo", "backspace"):
                win_input.send_hotkey(action)
            self.assertEqual(len(captured), 4)

            with self.assertRaises(ValueError):
                win_input.send_hotkey("invalid_action")

    def test_clipboard_roundtrip_and_restore(self) -> None:
        # Preserve the user's real clipboard around the test
        try:
            original = win_input._get_clipboard_text()
        except OSError:
            original = None

        probe = f"pvb-probe-{time.time_ns()}"
        try:
            win_input._set_clipboard_text(probe, hide_from_history=True)
            self.assertEqual(win_input._get_clipboard_text(), probe)
        finally:
            if original is not None:
                win_input._set_clipboard_text(original, hide_from_history=False)

    def test_capture_target_and_focus_guard(self) -> None:
        target = win_input.capture_target_at_cursor()
        self.assertIn("x", target)
        self.assertIn("y", target)
        self.assertGreater(target["root_hwnd"], 0)
        self.assertTrue(target["title"])

        sample = {"x": 500, "y": 400, "root_hwnd": 12345, "title": "Chat"}
        sent_clicks: list[list[win_input.INPUT]] = []

        def fake_send(inputs: list[win_input.INPUT]) -> int:
            sent_clicks.append(inputs)
            return len(inputs)

        # Case 1: another window covers (x, y) -> must NOT click
        with (
            mock.patch.object(win_input._user32, "IsWindow", return_value=1),
            mock.patch.object(win_input._user32, "WindowFromPoint", return_value=999),
            mock.patch.object(win_input._user32, "GetAncestor", return_value=99999),
            mock.patch.object(win_input._user32, "SetCursorPos") as mock_set_pos,
            mock.patch.object(win_input, "_send_inputs", side_effect=fake_send),
        ):
            self.assertFalse(win_input.focus_locked_target(sample))
            mock_set_pos.assert_not_called()
            self.assertEqual(sent_clicks, [])

        # Case 2: same window owns (x, y) -> clicks and restores cursor
        win_input._last_focus_click_ts = 0.0
        with (
            mock.patch.object(win_input._user32, "IsWindow", return_value=1),
            mock.patch.object(win_input._user32, "WindowFromPoint", return_value=777),
            mock.patch.object(win_input._user32, "GetAncestor", return_value=12345),
            mock.patch.object(win_input._user32, "GetForegroundWindow", return_value=111),
            mock.patch.object(win_input._user32, "GetCursorPos", return_value=1),
            mock.patch.object(win_input._user32, "SetCursorPos") as mock_set_pos,
            mock.patch.object(win_input, "_send_inputs", side_effect=fake_send),
        ):
            self.assertTrue(win_input.focus_locked_target(sample))
            self.assertEqual(len(sent_clicks), 2)
            self.assertEqual(len(sent_clicks[0]), 2)
            self.assertEqual(len(sent_clicks[1]), 4)
            self.assertEqual(sent_clicks[1][1].union.ki.wVk, win_input.VK_END)
            self.assertTrue(sent_clicks[1][1].union.ki.dwFlags & win_input.KEYEVENTF_EXTENDEDKEY)
            self.assertEqual(sent_clicks[1][2].union.ki.wVk, win_input.VK_END)
            self.assertEqual(
                sent_clicks[1][2].union.ki.dwFlags,
                win_input.KEYEVENTF_EXTENDEDKEY | win_input.KEYEVENTF_KEYUP,
            )
            self.assertGreaterEqual(mock_set_pos.call_count, 2)
            self.assertEqual(mock_set_pos.call_args_list[0].args, (500, 400))


class TestNetworkUtils(unittest.TestCase):
    def test_list_network_interfaces_ranking(self) -> None:
        interfaces = network_utils.list_network_interfaces()
        self.assertGreaterEqual(len(interfaces), 1)
        for item in interfaces:
            self.assertIn("ip", item)
            self.assertIn("name", item)
            self.assertIn("kind", item)
            self.assertIn("priority", item)

        priorities = [item["priority"] for item in interfaces]
        self.assertEqual(priorities, sorted(priorities))

        # Verify physical WLAN ranks ahead of virtual adapters if both exist
        wlan_idx = next((i for i, x in enumerate(interfaces) if x["name"] == "WLAN"), None)
        virt_idx = next((i for i, x in enumerate(interfaces) if x["kind"] == "虚拟网卡"), None)
        if wlan_idx is not None and virt_idx is not None:
            self.assertLess(wlan_idx, virt_idx)

    def test_find_free_port(self) -> None:
        port = network_utils.find_free_port(preferred=18765)
        self.assertIsInstance(port, int)
        self.assertGreater(port, 0)


class TestBridgeServer(unittest.TestCase):
    def setUp(self) -> None:
        self.typed_calls: list[tuple[str, str, bool]] = []
        self.hotkey_calls: list[str] = []
        self.focus_calls: list[dict] = []
        self.screen_calls: list[tuple[str, dict | None]] = []
        self.call_order: list[str] = []
        self.events: list[tuple[str, dict]] = []

        def fake_inject(text: str, mode: str = "clipboard", auto_enter: bool = False) -> None:
            self.call_order.append("inject")
            self.typed_calls.append((text, mode, auto_enter))

        def fake_hotkey(action: str) -> None:
            self.hotkey_calls.append(action)

        def fake_capture() -> dict:
            return {"x": 320, "y": 640, "root_hwnd": 4242, "title": "WeChat"}

        def fake_focus(target: dict) -> bool:
            self.call_order.append("focus")
            self.focus_calls.append(target)
            return True

        def fake_screen(
            scope: str = "focus",
            locked_target: dict | None = None,
            crop_w: int | None = None,
            crop_h: int | None = None,
        ) -> bytes:
            self.screen_calls.append((scope, locked_target, crop_w, crop_h))
            return b"\xff\xd8\xff\xe0MOCKJPEG"

        self.srv = bridge_server.VoiceBridgeServer(
            host="127.0.0.1",
            port=0,
            token="test-secret-token",
            mode="clipboard",
            on_event=lambda k, p: self.events.append((k, p)),
            inject_text_fn=fake_inject,
            send_hotkey_fn=fake_hotkey,
            capture_target_fn=fake_capture,
            focus_target_fn=fake_focus,
            capture_screen_fn=fake_screen,
        )
        self.port = self.srv.start()

    def tearDown(self) -> None:
        self.srv.stop()

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_index_html_served(self) -> None:
        status, raw = self._request("GET", "/?token=test-secret-token")
        self.assertEqual(status, 200)
        html = raw.decode("utf-8")
        self.assertIn("voiceInput", html)
        self.assertIn("lockTargetBtn", html)
        self.assertIn("keyboard-dock", html)
        self.assertIn("ime-bar", html)
        self.assertIn("input-spacer", html)
        self.assertIn("typing-mode", html)
        self.assertIn("previewBtn", html)
        self.assertIn("previewModal", html)
        self.assertIn("restoreFocusIfActive", html)
        self.assertNotIn("clamp(180px, 36dvh, 360px)", html)
        self.assertIn('btn.addEventListener("mousedown"', html)
        self.assertIn("transferPanel", html)
        self.assertIn("/api/transfer/upload", html)
        self.assertIn("/api/transfer/messages", html)
        self.assertNotIn('data-scope="focus"', html)
        self.assertIn("/api/screen?scope=full", html)
        self.assertNotIn("manifest.json", html)
        self.assertNotIn("miniModeBtn", html)
        self.assertNotIn("miniPanel", html)

        # Verify ergonomic left-to-right order inside the docked IME bar
        pos_newline = html.index('data-action="shift_enter"')
        pos_undo = html.index('data-action="undo"')
        pos_clear = html.index('id="clearInputBtn"')
        pos_enter = html.index('data-action="enter"')
        self.assertLess(pos_newline, pos_undo)
        self.assertLess(pos_undo, pos_clear)
        self.assertLess(pos_clear, pos_enter)

    def test_option_a_removed_and_option_b_endpoints(self) -> None:
        # Option A PWA assets must return 404
        for gone_path in ("/manifest.json", "/icon-192.png", "/icon-512.png"):
            status, _ = self._request("GET", gone_path)
            self.assertEqual(status, 404)

        # Standalone /viewer page
        status, raw = self._request("GET", "/viewer?token=test-secret-token")
        self.assertEqual(status, 200)
        viewer_html = raw.decode("utf-8")
        self.assertIn("viewerImg", viewer_html)
        self.assertNotIn('data-scope="focus"', viewer_html)
        self.assertIn("/api/screen?scope=full", viewer_html)

        # Quick Enter / Undo without token -> 401
        status, _ = self._request("GET", "/api/quick/enter")
        self.assertEqual(status, 401)

        # Quick Enter via GET ?token=... -> 200
        status, raw = self._request("GET", "/api/quick/enter?token=test-secret-token")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])
        self.assertEqual(self.hotkey_calls[-1], "enter")

        # Quick Undo via POST ?token=... -> 200
        status, raw = self._request("POST", "/api/quick/undo?token=test-secret-token", body=b"")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])
        self.assertEqual(self.hotkey_calls[-1], "undo")

        # Screen capture via GET ?scope=focus&token=... -> 200 JPEG
        status, jpg = self._request("GET", "/api/screen?scope=focus&token=test-secret-token")
        self.assertEqual(status, 200)
        self.assertTrue(jpg.startswith(b"\xff\xd8"))

    def test_ping_auth(self) -> None:
        status, _ = self._request("GET", "/api/ping")
        self.assertEqual(status, 401)

        status, raw = self._request(
            "GET",
            "/api/ping",
            headers={"X-Auth-Token": "test-secret-token"},
        )
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(
            data,
            {
                "ok": True,
                "mode": "clipboard",
                "locked": False,
                "lock_title": "",
                "https": False,
                "cert_sha256": "",
            },
        )

    def test_lock_unlock_and_refocus(self) -> None:
        headers = {
            "Content-Type": "application/json",
            "X-Auth-Token": "test-secret-token",
        }
        status, raw = self._request("POST", "/api/lock", body=b"{}", headers=headers)
        self.assertEqual(status, 200)
        lock_data = json.loads(raw.decode("utf-8"))
        self.assertTrue(lock_data["ok"])
        self.assertTrue(lock_data["locked"])
        self.assertEqual(lock_data["title"], "WeChat")

        status, raw = self._request("GET", "/api/ping", headers={"X-Auth-Token": "test-secret-token"})
        self.assertEqual(status, 200)
        ping_data = json.loads(raw.decode("utf-8"))
        self.assertTrue(ping_data["locked"])
        self.assertEqual(ping_data["lock_title"], "WeChat")

        status, _ = self._request(
            "POST",
            "/api/type",
            body=json.dumps({"text": "你好", "auto_enter": True}).encode("utf-8"),
            headers=headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.call_order, ["focus", "inject"])
        self.assertEqual(len(self.focus_calls), 1)
        self.assertEqual(self.focus_calls[0]["x"], 320)

        status, raw = self._request("POST", "/api/unlock", body=b"{}", headers=headers)
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(raw.decode("utf-8"))["locked"])

        self.call_order.clear()
        status, _ = self._request(
            "POST",
            "/api/type",
            body=json.dumps({"text": "再说一句", "auto_enter": False}).encode("utf-8"),
            headers=headers,
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.call_order, ["inject"])

    def test_type_endpoint(self) -> None:
        payload = json.dumps({"text": "你好世界😀", "auto_enter": True}).encode("utf-8")
        # Missing token -> 401
        status, _ = self._request(
            "POST",
            "/api/type",
            body=payload,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status, 401)

        # Valid request -> 200
        status, raw = self._request(
            "POST",
            "/api/type",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": "test-secret-token",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.typed_calls, [("你好世界😀", "clipboard", True)])
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["length"], 5)

        # Invalid JSON -> 400
        status, _ = self._request(
            "POST",
            "/api/type",
            body=b"{not-json",
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": "test-secret-token",
            },
        )
        self.assertEqual(status, 400)

        # Oversized body -> 413
        huge = b"a" * (bridge_server.MAX_BODY_BYTES + 10)
        status, _ = self._request(
            "POST",
            "/api/type",
            body=huge,
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": "test-secret-token",
            },
        )
        self.assertEqual(status, 413)

    def test_action_endpoint(self) -> None:
        status, _ = self._request(
            "POST",
            "/api/action",
            body=json.dumps({"action": "undo"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": "test-secret-token",
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.hotkey_calls, ["undo"])

        status, _ = self._request(
            "POST",
            "/api/action",
            body=json.dumps({"action": "unknown"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Auth-Token": "test-secret-token",
            },
        )
        self.assertEqual(status, 400)

    def test_screen_endpoint(self) -> None:
        status, _ = self._request("GET", "/api/screen?scope=focus")
        self.assertEqual(status, 401)

        status, _ = self._request(
            "GET",
            "/api/screen?scope=invalid",
            headers={"X-Auth-Token": "test-secret-token"},
        )
        self.assertEqual(status, 400)

        status, _ = self._request(
            "GET",
            "/api/screen?scope=focus&w=abc",
            headers={"X-Auth-Token": "test-secret-token"},
        )
        self.assertEqual(status, 400)

        self.srv.locked_target = {"x": 320, "y": 640, "root_hwnd": 4242, "title": "WeChat"}
        status, raw = self._request(
            "GET",
            "/api/screen?scope=focus&w=480&h=360",
            headers={"X-Auth-Token": "test-secret-token"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertEqual(len(self.screen_calls), 1)
        self.assertEqual(self.screen_calls[0][0], "focus")
        self.assertEqual(self.screen_calls[0][1]["title"], "WeChat")
        self.assertEqual(self.screen_calls[0][2], 480)
        self.assertEqual(self.screen_calls[0][3], 360)

    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg = bridge_server.load_config(cfg_path)
            self.assertTrue(cfg["token"])
            self.assertEqual(cfg["port"], 8765)
            self.assertEqual(cfg["mode"], "clipboard")
            self.assertIn("receive_dir", cfg)
            self.assertIsInstance(cfg["shared_files"], list)
            self.assertTrue(cfg["latest_apk_auto"])
            cfg["mode"] = "unicode"
            cfg["receive_dir"] = str(Path(tmp) / "custom_recv")
            bridge_server.save_config(cfg, cfg_path)
            reloaded = bridge_server.load_config(cfg_path)
            self.assertEqual(reloaded["mode"], "unicode")
            self.assertEqual(reloaded["receive_dir"], str(Path(tmp) / "custom_recv"))

    def test_transfer_files_and_messages(self) -> None:
        from urllib.parse import quote

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            recv_dir = tmp_dir / "recv"
            share_file = tmp_dir / "测试包.apk"
            share_file.write_bytes(b"PK\x03\x04FAKEAPKCONTENT")
            auto_apk = tmp_dir / "app-arm64-v8a-debug.apk"
            auto_apk.write_bytes(b"PK\x03\x04AUTOBUILD")

            srv = bridge_server.VoiceBridgeServer(
                host="127.0.0.1",
                port=0,
                token="xfer-token",
                receive_dir=recv_dir,
                latest_apk_auto=True,
                latest_apk_candidates=(auto_apk,),
                messages_path=tmp_dir / "msgs.json",
            )
            port = srv.start()
            try:
                def req(method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(method, path, body=body, headers=headers or {})
                        resp = conn.getresponse()
                        return resp.status, dict(resp.getheaders()), resp.read()
                    finally:
                        conn.close()

                # Unauthorized transfer state -> 401
                st, _, _ = req("GET", "/api/transfer/state")
                self.assertEqual(st, 401)

                # Share a file on PC and inspect transfer state
                entry = srv.add_shared_file(share_file, announce=True)
                self.assertTrue(entry["is_apk"])

                st, _, raw = req("GET", "/api/transfer/state", headers={"X-Auth-Token": "xfer-token"})
                self.assertEqual(st, 200)
                state = json.loads(raw.decode("utf-8"))
                self.assertEqual(state["receive_dir"], str(recv_dir))
                ids = [item["id"] for item in state["shared_files"]]
                self.assertIn("latest_apk", ids)
                self.assertIn(entry["id"], ids)
                self.assertTrue(all("path" not in item for item in state["shared_files"]))

                # Download shared APK and auto APK
                st, hdrs, dl_bytes = req(
                    "GET",
                    f"/api/transfer/download/{entry['id']}?token=xfer-token",
                )
                self.assertEqual(st, 200)
                self.assertEqual(dl_bytes, b"PK\x03\x04FAKEAPKCONTENT")
                lower_hdrs = {k.lower(): v for k, v in hdrs.items()}
                self.assertEqual(lower_hdrs.get("content-type"), "application/vnd.android.package-archive")

                st, _, _ = req("GET", "/api/transfer/download/missing_id?token=xfer-token")
                self.assertEqual(st, 404)

                # Upload UTF-8 named file from phone with traversal attempt -> sanitized & deduplicated
                payload = b"hello-from-phone"
                st, _, up_raw = req(
                    "POST",
                    "/api/transfer/upload",
                    body=payload,
                    headers={
                        "X-Auth-Token": "xfer-token",
                        "X-File-Name": quote("../../测试文档.txt"),
                        "Content-Length": str(len(payload)),
                    },
                )
                self.assertEqual(st, 200)
                up_data = json.loads(up_raw.decode("utf-8"))
                self.assertEqual(up_data["name"], "测试文档.txt")
                self.assertEqual((recv_dir / "测试文档.txt").read_bytes(), payload)

                # Upload duplicate filename -> appends (1)
                st, _, up_raw2 = req(
                    "POST",
                    "/api/transfer/upload",
                    body=b"second",
                    headers={
                        "X-Auth-Token": "xfer-token",
                        "X-File-Name": quote("测试文档.txt"),
                        "Content-Length": "6",
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(up_raw2.decode("utf-8"))["name"], "测试文档 (1).txt")

                # Bidirectional messages & clear
                msg_body = json.dumps({"sender": "phone", "text": "https://example.com/apk"}).encode("utf-8")
                st, _, m_raw = req(
                    "POST",
                    "/api/transfer/messages",
                    body=msg_body,
                    headers={"X-Auth-Token": "xfer-token", "Content-Type": "application/json"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(m_raw.decode("utf-8"))["message"]["sender"], "phone")

                srv.add_message("pc", "电脑回复链接")
                st, _, s_raw = req("GET", "/api/transfer/state", headers={"X-Auth-Token": "xfer-token"})
                msgs = json.loads(s_raw.decode("utf-8"))["messages"]
                self.assertEqual(msgs[-1]["text"], "电脑回复链接")
                self.assertEqual(msgs[-1]["sender"], "pc")

                st, _, _ = req(
                    "POST",
                    "/api/transfer/messages/clear",
                    body=b"{}",
                    headers={"X-Auth-Token": "xfer-token"},
                )
                self.assertEqual(st, 200)
                st, _, s_raw2 = req("GET", "/api/transfer/state", headers={"X-Auth-Token": "xfer-token"})
                self.assertEqual(json.loads(s_raw2.decode("utf-8"))["messages"], [])
            finally:
                srv.stop()

    def test_https_server_and_restart_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cert_path = tmp_dir / "certs" / "server.crt"
            key_path = tmp_dir / "certs" / "server.key"
            srv = bridge_server.VoiceBridgeServer(
                host="127.0.0.1",
                port=0,
                token="tls-token",
                https_enabled=True,
                cert_path=cert_path,
                key_path=key_path,
                messages_path=tmp_dir / "msgs.json",
            )
            port = srv.start()
            try:
                self.assertTrue(srv.https_enabled)
                self.assertEqual(srv.scheme, "https")
                self.assertRegex(srv.cert_fingerprint, r"^[0-9A-F]{64}$")

                ctx = ssl._create_unverified_context()
                conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=ctx)
                try:
                    conn.request("GET", "/api/ping", headers={"X-Auth-Token": "tls-token"})
                    resp = conn.getresponse()
                    self.assertEqual(resp.status, 200)
                    der_cert = conn.sock.getpeercert(binary_form=True)
                    self.assertIsNotNone(der_cert)
                    actual_fp = hashlib.sha256(der_cert).hexdigest().upper()
                    self.assertEqual(actual_fp, srv.cert_fingerprint)
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
                    self.assertTrue(payload["https"])
                    self.assertEqual(payload["cert_sha256"], srv.cert_fingerprint)
                finally:
                    conn.close()

                # Switch back to plain HTTP on the same port
                new_port = srv.restart(https_enabled=False)
                self.assertEqual(new_port, port)
                self.assertFalse(srv.https_enabled)
                self.assertEqual(srv.scheme, "http")
                self.assertEqual(srv.cert_fingerprint, "")

                conn_http = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn_http.request("GET", "/api/ping", headers={"X-Auth-Token": "tls-token"})
                    resp_http = conn_http.getresponse()
                    self.assertEqual(resp_http.status, 200)
                    payload_http = json.loads(resp_http.read().decode("utf-8"))
                    self.assertFalse(payload_http["https"])
                    self.assertEqual(payload_http["cert_sha256"], "")
                finally:
                    conn_http.close()
            finally:
                srv.stop()


class TestTlsUtils(unittest.TestCase):
    def test_generate_and_reuse_self_signed_cert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            cert_path = tmp_dir / "certs" / "server.crt"
            key_path = tmp_dir / "certs" / "server.key"

            c1, k1, fp1 = tls_utils.ensure_self_signed_cert(
                cert_path=cert_path,
                key_path=key_path,
                extra_ips=["192.168.43.10", "not-an-ip", "192.168.43.10"],
            )
            self.assertTrue(c1.is_file())
            self.assertTrue(k1.is_file())
            self.assertRegex(fp1, r"^[0-9A-F]{64}$")
            self.assertEqual(tls_utils.get_cert_sha256(c1), fp1)

            c2, k2, fp2 = tls_utils.ensure_self_signed_cert(
                cert_path=cert_path,
                key_path=key_path,
            )
            self.assertEqual(c1, c2)
            self.assertEqual(k1, k2)
            self.assertEqual(fp1, fp2)


class TestAutostart(unittest.TestCase):
    def test_build_command_and_parse_args(self) -> None:
        cmd = autostart.build_autostart_command(PROJECT_ROOT / "app.py", minimized=True)
        self.assertIn("app.py", cmd)
        self.assertIn("--minimized", cmd)
        if Path(sys.executable).with_name("pythonw.exe").exists():
            self.assertIn("pythonw.exe", cmd.lower())

        args = bridge_app.parse_args(["--minimized"])
        self.assertTrue(args.minimized)

    def test_registry_roundtrip_isolated(self) -> None:
        temp_name = "PhoneVoiceBridge_UnitTest_Temp"
        try:
            autostart.set_autostart(False, PROJECT_ROOT / "app.py", value_name=temp_name)
            self.assertFalse(autostart.is_autostart_enabled(value_name=temp_name))

            cmd = autostart.set_autostart(
                True,
                PROJECT_ROOT / "app.py",
                minimized=True,
                value_name=temp_name,
            )
            self.assertIsNotNone(cmd)
            self.assertTrue(autostart.is_autostart_enabled(value_name=temp_name))

            autostart.set_autostart(False, PROJECT_ROOT / "app.py", value_name=temp_name)
            self.assertFalse(autostart.is_autostart_enabled(value_name=temp_name))
        finally:
            autostart.set_autostart(False, PROJECT_ROOT / "app.py", value_name=temp_name)


class TestScreenCapture(unittest.TestCase):
    def test_capture_screen_jpeg_full_and_focus(self) -> None:
        full_jpg = screen_capture.capture_screen_jpeg(scope="full")
        self.assertGreater(len(full_jpg), 100)
        self.assertTrue(full_jpg.startswith(b"\xff\xd8"))

        focus_jpg = screen_capture.capture_screen_jpeg(
            scope="focus",
            locked_target={"x": 400, "y": 500, "root_hwnd": 1, "title": "Test"},
        )
        self.assertGreater(len(focus_jpg), 100)
        self.assertTrue(focus_jpg.startswith(b"\xff\xd8"))
        with Image.open(io.BytesIO(focus_jpg)) as im:
            self.assertEqual(im.size, (780, 580))

        custom_jpg = screen_capture.capture_screen_jpeg(
            scope="focus",
            locked_target={"x": 400, "y": 500, "root_hwnd": 1, "title": "Test"},
            crop_w=480,
            crop_h=320,
        )
        with Image.open(io.BytesIO(custom_jpg)) as im:
            self.assertEqual(im.size, (480, 320))

        with self.assertRaises(ValueError):
            screen_capture.capture_screen_jpeg(scope="bad")


if __name__ == "__main__":
    unittest.main()
