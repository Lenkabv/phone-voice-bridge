"""Desktop GUI and CLI entry point for Phone Voice Bridge."""

from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import queue
import re
import sys
import time
from typing import Any
import webbrowser

from PIL import Image, ImageTk
import qrcode

import autostart
import network_utils
import server as bridge_server

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"

BLUETOOTH_GUIDE_TEXT = """\
无 Wi-Fi / 仅用蓝牙直连步骤（Android）：

1. 在 Windows「蓝牙和其他设备」中与 Android 手机完成蓝牙配对。
2. 在手机「设置 -> 热点和网络共享」中开启「蓝牙网络共享」。
3. 在电脑打开「控制面板 -> 查看设备和打印机」，右键你的手机：
   选择「连接时使用 -> 接入点 (Access Point)」。
4. 稍等几秒后，回到本软件点击「刷新网络」，
   在下拉框中选择带「蓝牙网络」标识的 IP，用手机扫码即可！
"""


def build_qr_pil_image(url: str, size: int = 240) -> Image.Image:
    """Render a RGB PIL Image containing the QR code for url."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
    resampling = getattr(Image, "Resampling", Image)
    return img.resize((size, size), resampling.NEAREST)


def format_interface_label(item: dict[str, Any]) -> str:
    """Format an interface dict for display in the dropdown."""
    return f"{item['name']} - {item['ip']} ({item['kind']})"


def resolve_listen_port(requested_port: int) -> int:
    """Return requested_port if free, otherwise find a nearby free port."""
    return network_utils.find_free_port(preferred=requested_port)


def format_file_size(num_bytes: int) -> str:
    """Format byte count into human-readable size string."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{int(num_bytes)} B"


_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def run_check() -> int:
    """Run non-interactive smoke test for packaging, QR, network, and server."""
    import tkinter as tk

    cfg = bridge_server.load_config(CONFIG_PATH)
    interfaces = network_utils.list_network_interfaces()
    if not interfaces:
        print("CHECK_FAIL: no network interfaces detected", file=sys.stderr)
        return 1

    # Verify headless QR image generation + PhotoImage compatibility
    root = tk.Tk()
    root.withdraw()
    try:
        test_url = f"http://{interfaces[0]['ip']}:8765/?token={cfg['token']}"
        pil_img = build_qr_pil_image(test_url, size=240)
        photo = ImageTk.PhotoImage(pil_img, master=root)
        assert photo.width() == 240 and photo.height() == 240
    finally:
        root.destroy()

    # Verify HTTP server starts and stops cleanly on ephemeral port
    srv = bridge_server.VoiceBridgeServer(
        host="127.0.0.1",
        port=0,
        token=cfg["token"],
        mode=cfg["mode"],
    )
    bound_port = srv.start()
    try:
        if bound_port <= 0:
            print("CHECK_FAIL: server failed to bind port", file=sys.stderr)
            return 1
    finally:
        srv.stop()

    # Verify autostart command formatting without mutating the registry
    cmd = autostart.build_autostart_command(Path(__file__), minimized=True)
    if "--minimized" not in cmd or "app.py" not in cmd:
        print("CHECK_FAIL: invalid autostart command", file=sys.stderr)
        return 1

    print("CHECK_OK")
    return 0


def run_headless(port_override: int | None = None, https_override: bool = False) -> int:
    """Run the bridge in console mode with ASCII QR code."""
    cfg = bridge_server.load_config(CONFIG_PATH)
    desired_port = port_override if port_override is not None else int(cfg["port"])
    port = resolve_listen_port(desired_port)
    use_https = bool(https_override or cfg.get("https_enabled", False))

    def on_event(kind: str, payload: dict[str, Any]) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        ip = payload.get("ip", "-")
        if kind == "type":
            text = str(payload.get("text", "")).replace("\n", " ")
            snippet = text[:40] + ("..." if len(text) > 40 else "")
            suffix = " [回车]" if payload.get("auto_enter") else ""
            print(f"[{ts}] {ip} 上屏{suffix}: {snippet}", flush=True)
        elif kind == "action":
            print(f"[{ts}] {ip} 快捷操作: {payload.get('action')}", flush=True)
        elif kind == "file_received":
            print(f"[{ts}] {ip} 上传文件: {payload.get('name')}", flush=True)
        elif kind == "file_sent":
            print(f"[{ts}] {ip} 下载文件: {payload.get('name')}", flush=True)
        elif kind == "message":
            print(f"[{ts}] {ip} 消息 ({payload.get('sender')}): {payload.get('text')}", flush=True)
        elif kind == "error":
            print(f"[{ts}] {ip} 错误: {payload.get('error')}", file=sys.stderr, flush=True)

    srv = bridge_server.VoiceBridgeServer(
        host="0.0.0.0",
        port=port,
        token=cfg["token"],
        mode=cfg["mode"],
        on_event=on_event,
        receive_dir=cfg["receive_dir"],
        shared_files=cfg["shared_files"],
        latest_apk_auto=cfg["latest_apk_auto"],
        messages_path=bridge_server.DEFAULT_MESSAGES_PATH,
        https_enabled=use_https,
    )
    bound_port = srv.start()

    interfaces = network_utils.list_network_interfaces()
    primary_ip = interfaces[0]["ip"] if interfaces else "127.0.0.1"
    scheme = srv.scheme
    pin_suffix = f"&pin={srv.cert_fingerprint}" if srv.https_enabled and srv.cert_fingerprint else ""
    url = f"{scheme}://{primary_ip}:{bound_port}/?token={srv.token}{pin_suffix}"

    print("=" * 56)
    proto_label = "HTTPS 已加密" if srv.https_enabled else "HTTP"
    print(f"Phone Voice Bridge 已启动 ({proto_label}, 端口 {bound_port}, 模式: {srv.mode})")
    if srv.https_enabled and srv.cert_fingerprint:
        print(f"证书 SHA-256 指纹: {srv.cert_fingerprint}")
    print(f"手机浏览器打开或扫码: {url}")
    if len(interfaces) > 1:
        print("其他可用地址:")
        for item in interfaces[1:]:
            print(f"  - {format_interface_label(item)}: {scheme}://{item['ip']}:{bound_port}/?token={srv.token}{pin_suffix}")
    print("=" * 56)

    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)
    print("按 Ctrl+C 停止服务...")

    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在停止服务...")
    finally:
        srv.stop()
    return 0


class VoiceBridgeApp:
    """Tkinter desktop window for pairing, QR display, and activity monitoring."""

    def __init__(
        self,
        port_override: int | None = None,
        start_minimized: bool = False,
        https_override: bool = False,
    ) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk

        self.tk = tk
        self.ttk = ttk
        self.filedialog = filedialog
        self.messagebox = messagebox

        self.cfg = bridge_server.load_config(CONFIG_PATH)
        desired_port = port_override if port_override is not None else int(self.cfg["port"])
        listen_port = resolve_listen_port(desired_port)
        use_https = bool(https_override or self.cfg.get("https_enabled", False))

        self.event_queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue()
        self.srv = bridge_server.VoiceBridgeServer(
            host="0.0.0.0",
            port=listen_port,
            token=self.cfg["token"],
            mode=self.cfg["mode"],
            on_event=self._enqueue_event,
            receive_dir=self.cfg["receive_dir"],
            shared_files=self.cfg["shared_files"],
            latest_apk_auto=self.cfg["latest_apk_auto"],
            messages_path=bridge_server.DEFAULT_MESSAGES_PATH,
            https_enabled=use_https,
        )
        self.bound_port = self.srv.start()

        self.root = tk.Tk()
        self.root.title("手机语音上屏与互传工具 (Phone Voice Bridge)")
        self.root.geometry("540x810")
        self.root.minsize(500, 710)

        self.interfaces: list[dict[str, Any]] = []
        self.qr_photo: ImageTk.PhotoImage | None = None
        self.sent_count = 0
        self.last_phone_ip = "暂无"
        self.log_lines: list[str] = []
        self._shared_entries: list[dict[str, Any]] = []
        self._last_msg_signature = ""

        self.status_var = tk.StringVar(value=self._format_status_text())
        self.conn_var = tk.StringVar(value="最近连接: 暂无  |  累计上屏: 0 条")
        self.lock_var = tk.StringVar(value="输入框锁定: 未锁定（可在手机端点「📌 锁定框」锁定鼠标所在聊天框）")
        self.iface_var = tk.StringVar()
        self.url_var = tk.StringVar()
        self.mode_var = tk.StringVar(value=self.cfg["mode"])
        self.https_var = tk.BooleanVar(value=self.srv.https_enabled)
        self.autostart_var = tk.BooleanVar(value=autostart.is_autostart_enabled())
        self.receive_dir_var = tk.StringVar(value=str(self.srv.receive_dir))
        self.auto_apk_var = tk.BooleanVar(value=self.srv.latest_apk_auto)
        self.msg_input_var = tk.StringVar()

        self._build_ui(scrolledtext)
        self._refresh_interfaces()
        self._refresh_transfer_ui()
        proto_note = "HTTPS 已加密" if self.srv.https_enabled else "HTTP"
        self._append_log(f"服务已启动 ({proto_note})，监听 0.0.0.0:{self.bound_port}")

        if start_minimized:
            self.root.iconify()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._poll_events)

    def _build_ui(self, scrolledtext_mod: Any) -> None:
        tk = self.tk
        ttk = self.ttk

        container = ttk.Frame(self.root, padding=14)
        container.pack(fill=tk.BOTH, expand=True)

        # 1. Status bar
        status_frame = ttk.LabelFrame(container, text="服务状态", padding=(10, 8))
        status_frame.pack(fill=tk.X, pady=(0, 10))

        ttk.Label(
            status_frame,
            textvariable=self.status_var,
            font=("Microsoft YaHei UI", 10, "bold"),
            foreground="#059669",
        ).pack(anchor=tk.W)
        ttk.Label(
            status_frame,
            textvariable=self.conn_var,
            font=("Microsoft YaHei UI", 9),
        ).pack(anchor=tk.W, pady=(2, 0))

        lock_row = ttk.Frame(status_frame)
        lock_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Label(
            lock_row,
            textvariable=self.lock_var,
            font=("Microsoft YaHei UI", 9),
            foreground="#2563eb",
        ).pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.unlock_btn = ttk.Button(
            lock_row,
            text="解除锁定",
            command=self._unlock_target,
            state=tk.DISABLED,
        )
        self.unlock_btn.pack(side=tk.RIGHT, padx=(6, 0))

        # Notebook with 2 tabs: Voice/Connection & Bidirectional File/Message Transfer
        notebook = ttk.Notebook(container)
        notebook.pack(fill=tk.BOTH, expand=True)

        main_tab = ttk.Frame(notebook, padding=8)
        transfer_tab = ttk.Frame(notebook, padding=8)
        notebook.add(main_tab, text="语音上屏与连接")
        notebook.add(transfer_tab, text="文件互传与消息")

        # 2. Network selector row
        net_frame = ttk.LabelFrame(main_tab, text="连接网络选择（Wi-Fi 或蓝牙共享网络）", padding=(10, 8))
        net_frame.pack(fill=tk.X, pady=(0, 8))

        row_top = ttk.Frame(net_frame)
        row_top.pack(fill=tk.X)

        self.iface_combo = ttk.Combobox(
            row_top,
            textvariable=self.iface_var,
            state="readonly",
            font=("Microsoft YaHei UI", 9),
        )
        self.iface_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.iface_combo.bind("<<ComboboxSelected>>", lambda _e: self._update_qr())

        ttk.Button(row_top, text="刷新网络", command=self._refresh_interfaces).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(row_top, text="蓝牙说明", command=self._show_bluetooth_help).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        # 3. QR code panel
        qr_frame = ttk.LabelFrame(main_tab, text="手机浏览器扫码即可使用（免装 App）", padding=(10, 8))
        qr_frame.pack(fill=tk.X, pady=(0, 8))

        self.qr_label = ttk.Label(qr_frame, anchor=tk.CENTER)
        self.qr_label.pack(pady=(2, 6))

        url_entry = ttk.Entry(qr_frame, textvariable=self.url_var, state="readonly", justify=tk.CENTER)
        url_entry.pack(fill=tk.X, pady=(0, 6))

        qr_btns = ttk.Frame(qr_frame)
        qr_btns.pack()
        ttk.Button(qr_btns, text="复制链接", command=self._copy_url).pack(side=tk.LEFT, padx=4)
        ttk.Button(qr_btns, text="重置配对码", command=self._reset_token).pack(side=tk.LEFT, padx=4)
        ttk.Button(qr_btns, text="悬浮球接口", command=self._show_floating_ball_urls).pack(
            side=tk.LEFT, padx=4
        )

        # 4. Mode settings
        mode_frame = ttk.LabelFrame(main_tab, text="文字上屏方式", padding=(10, 6))
        mode_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Radiobutton(
            mode_frame,
            text="剪贴板无痕粘贴 (推荐，支持各种输入法与聊天软件)",
            value="clipboard",
            variable=self.mode_var,
            command=self._on_mode_change,
        ).pack(anchor=tk.W)
        ttk.Radiobutton(
            mode_frame,
            text="Unicode 直接键入 (不触碰剪贴板，部分特殊窗口可能较慢)",
            value="unicode",
            variable=self.mode_var,
            command=self._on_mode_change,
        ).pack(anchor=tk.W, pady=(2, 0))
        ttk.Separator(mode_frame, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(6, 6))
        ttk.Checkbutton(
            mode_frame,
            text="🔒 启用局域网 HTTPS 加密传输（防公共 Wi-Fi 抓包，配合定制版 App 自动校验指纹）",
            variable=self.https_var,
            command=self._on_https_toggle,
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            mode_frame,
            text="开机自动启动（启动后最小化到任务栏）",
            variable=self.autostart_var,
            command=self._on_autostart_toggle,
        ).pack(anchor=tk.W, pady=(2, 0))

        # 5. Activity log
        log_frame = ttk.LabelFrame(main_tab, text="最近动态", padding=(8, 6))
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext_mod.ScrolledText(
            log_frame,
            height=6,
            state=tk.DISABLED,
            font=("Consolas", 9),
            wrap=tk.WORD,
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

        # --- Tab 2: File Transfer & Messaging ---
        recv_frame = ttk.LabelFrame(transfer_tab, text="电脑接收保存路径（手机上传的文件存放在此处）", padding=(10, 8))
        recv_frame.pack(fill=tk.X, pady=(0, 8))

        recv_row = ttk.Frame(recv_frame)
        recv_row.pack(fill=tk.X)
        ttk.Entry(recv_row, textvariable=self.receive_dir_var, state="readonly").pack(
            side=tk.LEFT, fill=tk.X, expand=True
        )
        ttk.Button(recv_row, text="更改目录", command=self._choose_receive_dir).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(recv_row, text="打开目录", command=self._open_receive_dir).pack(side=tk.LEFT, padx=(6, 0))

        share_frame = ttk.LabelFrame(transfer_tab, text="电脑发文件给手机（手机点一下即可下载 / APK 直接安装）", padding=(10, 8))
        share_frame.pack(fill=tk.X, pady=(0, 8))

        share_btns = ttk.Frame(share_frame)
        share_btns.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(share_btns, text="➕ 添加文件", command=self._add_shared_files).pack(side=tk.LEFT)
        ttk.Button(share_btns, text="移除选中", command=self._remove_selected_shared).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(share_btns, text="清空列表", command=self._clear_shared_files).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Checkbutton(
            share_btns,
            text="自动共享最新编译 APK",
            variable=self.auto_apk_var,
            command=self._on_auto_apk_toggle,
        ).pack(side=tk.RIGHT)

        list_wrap = ttk.Frame(share_frame)
        list_wrap.pack(fill=tk.X)
        self.shared_listbox = tk.Listbox(list_wrap, height=5, font=("Microsoft YaHei UI", 9))
        self.shared_listbox.pack(side=tk.LEFT, fill=tk.X, expand=True)
        shared_scroll = ttk.Scrollbar(list_wrap, orient=tk.VERTICAL, command=self.shared_listbox.yview)
        shared_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.shared_listbox.configure(yscrollcommand=shared_scroll.set)

        msg_frame = ttk.LabelFrame(transfer_tab, text="双向消息 / 链接互发", padding=(10, 8))
        msg_frame.pack(fill=tk.BOTH, expand=True)

        msg_tools = ttk.Frame(msg_frame)
        msg_tools.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(msg_tools, text="复制最新消息", command=self._copy_latest_message).pack(side=tk.LEFT)
        ttk.Button(msg_tools, text="打开最新链接", command=self._open_latest_link).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(msg_tools, text="清空消息", command=self._clear_messages).pack(side=tk.RIGHT)

        self.msg_text = scrolledtext_mod.ScrolledText(
            msg_frame,
            height=9,
            state=tk.DISABLED,
            font=("Microsoft YaHei UI", 9),
            wrap=tk.WORD,
        )
        self.msg_text.pack(fill=tk.BOTH, expand=True, pady=(0, 6))

        compose_row = ttk.Frame(msg_frame)
        compose_row.pack(fill=tk.X)
        msg_entry = ttk.Entry(compose_row, textvariable=self.msg_input_var, font=("Microsoft YaHei UI", 9))
        msg_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        msg_entry.bind("<Return>", lambda _e: self._send_pc_message())
        ttk.Button(compose_row, text="发送", command=self._send_pc_message).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(compose_row, text="发剪贴板", command=self._send_clipboard_message).pack(
            side=tk.LEFT, padx=(6, 0)
        )

    def _enqueue_event(self, kind: str, payload: dict[str, Any]) -> None:
        self.event_queue.put((kind, payload))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.event_queue.get_nowait()
                self._handle_event(kind, payload)
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _handle_event(self, kind: str, payload: dict[str, Any]) -> None:
        ip = str(payload.get("ip", "-"))
        if ip != "-":
            self.last_phone_ip = ip

        if kind == "type":
            self.sent_count += 1
            text = str(payload.get("text", "")).replace("\n", " ")
            snippet = text[:32] + ("..." if len(text) > 32 else "")
            suffix = " [回车]" if payload.get("auto_enter") else ""
            self._append_log(f"{ip} 上屏{suffix}: {snippet}")
        elif kind == "action":
            self._append_log(f"{ip} 快捷操作: {payload.get('action')}")
        elif kind == "lock":
            title = str(payload.get("title", "当前窗口"))
            short = title[:20] + ("..." if len(title) > 20 else "")
            self.lock_var.set(f"输入框锁定: {short} ({payload.get('x')}, {payload.get('y')})")
            self.unlock_btn.configure(state=self.tk.NORMAL)
            self._append_log(f"{ip} 已锁定输入框: {short} ({payload.get('x')}, {payload.get('y')})")
        elif kind == "unlock":
            self.lock_var.set("输入框锁定: 未锁定（可在手机端点「📌 锁定框」锁定鼠标所在聊天框）")
            self.unlock_btn.configure(state=self.tk.DISABLED)
            self._append_log(f"{ip} 已解除输入框锁定")
        elif kind == "file_received":
            name = payload.get("name", "")
            size_str = format_file_size(int(payload.get("size", 0)))
            self._append_log(f"{ip} 上传文件完成: {name} ({size_str})")
            self._refresh_transfer_ui()
        elif kind == "file_sent":
            name = payload.get("name", "")
            size_str = format_file_size(int(payload.get("size", 0)))
            self._append_log(f"{ip} 下载文件: {name} ({size_str})")
        elif kind == "message":
            text = str(payload.get("text", "")).replace("\n", " ")
            snippet = text[:32] + ("..." if len(text) > 32 else "")
            self._append_log(f"{ip} 发来消息: {snippet}")
            self._refresh_transfer_ui()
        elif kind == "messages_cleared":
            self._append_log(f"{ip} 清空了互传消息")
            self._refresh_transfer_ui()
        elif kind == "error":
            self._append_log(f"{ip} 错误: {payload.get('error')}")

        self.conn_var.set(f"最近连接: {self.last_phone_ip}  |  累计上屏: {self.sent_count} 条")

    def _append_log(self, msg: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_lines.append(f"[{ts}] {msg}")
        if len(self.log_lines) > 50:
            self.log_lines = self.log_lines[-50:]

        self.log_text.configure(state=self.tk.NORMAL)
        self.log_text.delete("1.0", self.tk.END)
        self.log_text.insert(self.tk.END, "\n".join(self.log_lines) + "\n")
        self.log_text.see(self.tk.END)
        self.log_text.configure(state=self.tk.DISABLED)

    def _refresh_interfaces(self) -> None:
        self.interfaces = network_utils.list_network_interfaces()
        if not self.interfaces:
            self.interfaces = [{"ip": "127.0.0.1", "name": "本机回环", "kind": "本地", "priority": 9}]

        labels = [format_interface_label(item) for item in self.interfaces]
        current = self.iface_var.get()
        self.iface_combo["values"] = labels
        if current in labels:
            self.iface_var.set(current)
        else:
            self.iface_var.set(labels[0])
        self._update_qr()

    def _selected_ip(self) -> str:
        selected = self.iface_var.get()
        for item in self.interfaces:
            if format_interface_label(item) == selected:
                return str(item["ip"])
        return str(self.interfaces[0]["ip"])

    def _format_status_text(self) -> str:
        if self.srv.https_enabled:
            return f"🔒 HTTPS 已加密  端口 :{self.bound_port}"
        return f"运行中 (HTTP)  端口 :{self.bound_port}"

    def _build_url(self, ip: str) -> str:
        base = f"{self.srv.scheme}://{ip}:{self.bound_port}/?token={self.srv.token}"
        if self.srv.https_enabled and self.srv.cert_fingerprint:
            return f"{base}&pin={self.srv.cert_fingerprint}"
        return base

    def _update_qr(self) -> None:
        ip = self._selected_ip()
        url = self._build_url(ip)
        self.url_var.set(url)
        pil_img = build_qr_pil_image(url, size=240)
        self.qr_photo = ImageTk.PhotoImage(pil_img, master=self.root)
        self.qr_label.configure(image=self.qr_photo)

    def _copy_url(self) -> None:
        url = self.url_var.get()
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self._append_log("已复制访问链接到剪贴板")

    def _reset_token(self) -> None:
        new_token = bridge_server.generate_token()
        self.srv.token = new_token
        self.cfg["token"] = new_token
        bridge_server.save_config(self.cfg, CONFIG_PATH)
        self._update_qr()
        self._append_log("配对码已重置，请用手机重新扫码")

    def _on_mode_change(self) -> None:
        mode = self.mode_var.get()
        self.srv.mode = mode
        self.cfg["mode"] = mode
        bridge_server.save_config(self.cfg, CONFIG_PATH)
        self._append_log(f"上屏模式已切换为: {mode}")

    def _on_https_toggle(self) -> None:
        enabled = bool(self.https_var.get())
        try:
            self.bound_port = self.srv.restart(https_enabled=enabled)
        except Exception as exc:
            self.https_var.set(not enabled)
            self.messagebox.showerror(
                "HTTPS 切换失败",
                f"无法启用/切换局域网 HTTPS 服务：\n{exc}",
                parent=self.root,
            )
            return

        self.cfg["https_enabled"] = enabled
        bridge_server.save_config(self.cfg, CONFIG_PATH)
        self.status_var.set(self._format_status_text())
        self._update_qr()
        if enabled:
            fp = self.srv.cert_fingerprint
            short_fp = f"{fp[:8]}...{fp[-8:]}" if len(fp) >= 16 else fp
            self._append_log(f"已切换为 🔒 HTTPS 加密模式（指纹 {short_fp}），请复制新链接到手机 App")
        else:
            self._append_log("已切换回普通 HTTP 模式")

    def _on_autostart_toggle(self) -> None:
        enabled = bool(self.autostart_var.get())
        try:
            autostart.set_autostart(enabled, Path(__file__), minimized=True)
        except OSError as exc:
            self.autostart_var.set(not enabled)
            self.messagebox.showerror("开机自启设置失败", f"无法写入当前用户启动项：\n{exc}", parent=self.root)
            return
        self._append_log("已开启开机自启（启动后最小化）" if enabled else "已关闭开机自启")

    def _unlock_target(self) -> None:
        self.srv.clear_locked_target()
        self.lock_var.set("输入框锁定: 未锁定（可在手机端点「📌 锁定框」锁定鼠标所在聊天框）")
        self.unlock_btn.configure(state=self.tk.DISABLED)
        self._append_log("已手动解除输入框锁定")

    def _show_floating_ball_urls(self) -> None:
        tk = self.tk
        ttk = self.ttk
        ip = self._selected_ip()
        scheme = self.srv.scheme
        base = f"{scheme}://{ip}:{self.bound_port}"
        token = self.srv.token

        win = tk.Toplevel(self.root)
        win.title("悬浮球快捷接口 (MacroDroid / HTTP Shortcuts)")
        win.geometry("560x400" if self.srv.https_enabled else "540x330")
        win.resizable(False, False)
        win.transient(self.root)

        frame = ttk.Frame(win, padding=14)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="在 MacroDroid / HTTP Shortcuts 中创建悬浮球，直接填写以下链接即可：",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(anchor=tk.W, pady=(0, 8))

        entries = [
            ("1. 一键回车接口（GET/POST 均可）", f"{base}/api/quick/enter?token={token}"),
            ("2. 全屏截屏图片接口（适合悬浮球顶层看图）", f"{base}/api/screen?scope=full&token={token}"),
            ("3. 实时看屏网页（适合独立看图+回车）", f"{base}/viewer?token={token}"),
        ]
        if self.srv.https_enabled and self.srv.cert_fingerprint:
            entries.append(
                ("4. 证书 SHA-256 指纹（用于 HTTPS 证书校验）", self.srv.cert_fingerprint),
            )

        def copy_text(val: str, label: str) -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(val)
            self._append_log(f"已复制{label}")

        for label, url in entries:
            ttk.Label(frame, text=label, font=("Microsoft YaHei UI", 9)).pack(anchor=tk.W, pady=(4, 2))
            row = ttk.Frame(frame)
            row.pack(fill=tk.X, pady=(0, 4))
            var = tk.StringVar(value=url)
            entry = ttk.Entry(row, textvariable=var, state="readonly")
            entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
            ttk.Button(
                row,
                text="复制",
                command=lambda v=url, l=label: copy_text(v, l),
            ).pack(side=tk.LEFT, padx=(6, 0))

        ttk.Label(
            frame,
            text="提示：定制版 HTTP Shortcuts 已内置语音上屏、文件互传与全屏看图弹窗。",
            font=("Microsoft YaHei UI", 8),
            foreground="#6b7280",
        ).pack(anchor=tk.W, pady=(8, 0))

    def _save_transfer_config(self) -> None:
        self.cfg["receive_dir"] = str(self.srv.receive_dir)
        self.cfg["shared_files"] = self.srv.get_shared_file_paths()
        self.cfg["latest_apk_auto"] = self.srv.latest_apk_auto
        bridge_server.save_config(self.cfg, CONFIG_PATH)

    def _refresh_transfer_ui(self) -> None:
        self.receive_dir_var.set(str(self.srv.receive_dir))
        self.auto_apk_var.set(self.srv.latest_apk_auto)

        self._shared_entries = self.srv.list_shared_files()
        self.shared_listbox.delete(0, self.tk.END)
        for item in self._shared_entries:
            prefix = "[最新APK] " if item.get("is_auto_apk") else ("[APK] " if item.get("is_apk") else "")
            self.shared_listbox.insert(
                self.tk.END,
                f"{prefix}{item['name']}  ({format_file_size(int(item['size']))})",
            )

        messages = self.srv.list_messages()
        sig = "|".join(str(m.get("id", "")) for m in messages)
        if sig != self._last_msg_signature:
            self._last_msg_signature = sig
            self.msg_text.configure(state=self.tk.NORMAL)
            self.msg_text.delete("1.0", self.tk.END)
            if not messages:
                self.msg_text.insert(self.tk.END, "暂无消息，可在此粘贴链接或文字发到手机...\n")
            else:
                for m in messages:
                    who = "电脑" if m.get("sender") == "pc" else "手机"
                    ts = m.get("created_at", "")
                    text = str(m.get("text", ""))
                    self.msg_text.insert(self.tk.END, f"[{ts}] {who}: {text}\n")
            self.msg_text.see(self.tk.END)
            self.msg_text.configure(state=self.tk.DISABLED)

    def _choose_receive_dir(self) -> None:
        initial = str(self.srv.receive_dir)
        chosen = self.filedialog.askdirectory(
            parent=self.root,
            initialdir=initial if Path(initial).is_dir() else str(BASE_DIR),
            title="选择电脑端文件接收保存目录",
        )
        if not chosen:
            return
        self.srv.receive_dir = chosen
        self._save_transfer_config()
        self._refresh_transfer_ui()
        self._append_log(f"电脑接收目录已设为: {chosen}")

    def _open_receive_dir(self) -> None:
        target = self.srv.receive_dir
        try:
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))  # type: ignore[attr-defined]
        except Exception as exc:
            self.messagebox.showerror("打开目录失败", str(exc), parent=self.root)

    def _add_shared_files(self) -> None:
        paths = self.filedialog.askopenfilenames(
            parent=self.root,
            title="选择要发送给手机的文件",
        )
        if not paths:
            return
        added = 0
        for p in paths:
            try:
                self.srv.add_shared_file(p, announce=True)
                added += 1
            except OSError as exc:
                self.messagebox.showerror("添加文件失败", f"{p}\n{exc}", parent=self.root)
        if added > 0:
            self._save_transfer_config()
            self._refresh_transfer_ui()
            self._append_log(f"已添加 {added} 个文件到手机下载列表")

    def _remove_selected_shared(self) -> None:
        sel = self.shared_listbox.curselection()
        if not sel:
            return
        idx = int(sel[0])
        if idx < 0 or idx >= len(self._shared_entries):
            return
        entry = self._shared_entries[idx]
        if entry.get("is_auto_apk"):
            self.auto_apk_var.set(False)
            self.srv.latest_apk_auto = False
        else:
            self.srv.remove_shared_file(str(entry["id"]))
        self._save_transfer_config()
        self._refresh_transfer_ui()

    def _clear_shared_files(self) -> None:
        self.srv.clear_shared_files()
        self._save_transfer_config()
        self._refresh_transfer_ui()
        self._append_log("已清空手动共享文件列表")

    def _on_auto_apk_toggle(self) -> None:
        self.srv.latest_apk_auto = bool(self.auto_apk_var.get())
        self._save_transfer_config()
        self._refresh_transfer_ui()

    def _send_pc_message(self) -> None:
        text = self.msg_input_var.get().strip()
        if not text:
            return
        self.srv.add_message(sender="pc", text=text, kind="text")
        self.msg_input_var.set("")
        self._refresh_transfer_ui()

    def _send_clipboard_message(self) -> None:
        try:
            clip = self.root.clipboard_get().strip()
        except Exception:
            clip = ""
        if not clip:
            self._append_log("剪贴板为空")
            return
        self.srv.add_message(sender="pc", text=clip, kind="text")
        self._refresh_transfer_ui()
        self._append_log("已将剪贴板内容发送到手机")

    def _copy_latest_message(self) -> None:
        messages = self.srv.list_messages()
        if not messages:
            return
        latest = str(messages[-1].get("text", ""))
        self.root.clipboard_clear()
        self.root.clipboard_append(latest)
        self._append_log("已复制最新消息到剪贴板")

    def _open_latest_link(self) -> None:
        messages = self.srv.list_messages()
        for msg in reversed(messages):
            match = _URL_RE.search(str(msg.get("text", "")))
            if match:
                webbrowser.open(match.group(0))
                return
        self._append_log("消息中未找到链接")

    def _clear_messages(self) -> None:
        self.srv.clear_messages()
        self._refresh_transfer_ui()
        self._append_log("已清空互传消息")

    def _show_bluetooth_help(self) -> None:
        self.messagebox.showinfo("纯蓝牙直连说明", BLUETOOTH_GUIDE_TEXT, parent=self.root)

    def _on_close(self) -> None:
        self.srv.stop()
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Phone Voice Bridge - 手机语音上屏工具")
    parser.add_argument("--headless", action="store_true", help="无界面模式（终端输出二维码）")
    parser.add_argument("--port", type=int, default=None, help="指定监听端口（默认 8765）")
    parser.add_argument("--https", action="store_true", help="启用自签名 HTTPS 加密传输")
    parser.add_argument("--minimized", action="store_true", help="启动后自动最小化到任务栏")
    parser.add_argument("--check", action="store_true", help="运行自检并退出")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check:
        return run_check()
    if args.headless:
        return run_headless(port_override=args.port, https_override=args.https)
    app = VoiceBridgeApp(
        port_override=args.port,
        start_minimized=args.minimized,
        https_override=args.https,
    )
    return app.run()


if __name__ == "__main__":
    raise SystemExit(main())
