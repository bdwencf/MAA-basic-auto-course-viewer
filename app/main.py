from __future__ import annotations

import argparse
import ctypes
import io
import json
import os
import queue
import sys
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from tkinter import (
    BOTH,
    BooleanVar,
    Canvas,
    DISABLED,
    END,
    LEFT,
    NORMAL,
    VERTICAL,
    X,
    PanedWindow,
    Frame,
    Label,
    StringVar,
    Tk,
    Toplevel,
    messagebox,
)
from tkinter import ttk

import numpy as np
from PIL import Image, ImageTk

try:
    from app.runtime import MaaRuntime, RuntimeErrorMessage, _strip_json_comments
    from app.ai_client import AIClient, AIClientError, AISettings
except ModuleNotFoundError:  # Running as ``python app/main.py`` from the template root.
    from runtime import MaaRuntime, RuntimeErrorMessage, _strip_json_comments
    from ai_client import AIClient, AIClientError, AISettings


STATE_DISCONNECTED = "DISCONNECTED"
STATE_CONNECTING = "CONNECTING"
STATE_CONNECTED = "CONNECTED"
STATE_LOADING = "LOADING"
STATE_READY = "READY"
STATE_CAPTURING = "CAPTURING"
STATE_RUNNING = "RUNNING"
STATE_STOPPING = "STOPPING"

_SINGLE_INSTANCE_HANDLE = None


def configure_display() -> None:
    if os.name != "nt":
        return
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wintypes.LPCWSTR]
    shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
    shell32.SetCurrentProcessExplicitAppUserModelID("bdwencf.MaaAutomation.Desktop")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    if hasattr(user32, "SetProcessDpiAwarenessContext"):
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))


def configure_application_icon(root: Tk) -> None:
    bundle_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    assets = bundle_dir / "assets"
    with Image.open(assets / "app.png") as image:
        root._application_icon = ImageTk.PhotoImage(image.convert("RGBA"), master=root)
    root.iconphoto(True, root._application_icon)
    if os.name == "nt":
        root.iconbitmap(default=str(assets / "app.ico"))
        root.iconbitmap(str(assets / "app.ico"))


def application_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def load_settings(app_dir: Path) -> dict:
    path = app_dir / "config" / "settings.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise RuntimeErrorMessage(f"settings.json 格式错误：{exc}") from exc


def resolve_path(app_dir: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else app_dir / path


def load_tasks(app_dir: Path, settings: dict) -> list[dict[str, object]]:
    """Load task definitions from the distributed folders, with pipeline fallback."""
    task_paths = [
        app_dir / "config" / "tasks.json",
        app_dir / "tasks.json",
        app_dir / "resource" / "tasks.json",
    ]
    raw: object = None
    task_file = next((path for path in task_paths if path.is_file()), None)
    if task_file is not None:
        try:
            raw = json.loads(_strip_json_comments(task_file.read_text(encoding="utf-8-sig")))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeErrorMessage(f"任务配置读取失败：{task_file}\n{exc}") from exc
    if isinstance(raw, dict):
        items = []
        for task_id, value in raw.items():
            if isinstance(value, str):
                items.append({"id": task_id, "label": task_id, "entry": value, "enabled": True})
            elif isinstance(value, dict):
                item = dict(value)
                item.setdefault("id", task_id)
                items.append(item)
    else:
        items = raw if isinstance(raw, list) else []
    tasks: list[dict[str, object]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        entry = str(item.get("entry", "")).strip()
        if not entry:
            continue
        task_id = str(item.get("id", f"task_{index + 1}")).strip() or f"task_{index + 1}"
        tasks.append(
            {
                "id": task_id,
                "label": str(item.get("label", entry)),
                "entry": entry,
                "enabled": bool(item.get("enabled", True)),
                "description": str(item.get("description", "")),
            }
        )
    if tasks:
        return tasks

    # If tasks.json is absent, use top-level Pipeline nodes as selectable entries.
    pipeline_dirs = [app_dir / "resource" / "pipeline", app_dir]
    referenced: set[str] = set()
    pipeline_nodes: dict[str, dict] = {}
    pipeline_files = []
    for directory in pipeline_dirs:
        if directory.is_dir():
            pipeline_files.extend(directory.rglob("*.json") if directory != app_dir else directory.glob("*.json"))
    ignored = {"settings.json", "tasks.json", "default_pipeline.json"}
    for pipeline_file in sorted({path.resolve() for path in pipeline_files}):
        if pipeline_file.name in ignored:
            continue
        try:
            data = json.loads(_strip_json_comments(pipeline_file.read_text(encoding="utf-8-sig")))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        for name, node in data.items():
            if isinstance(name, str) and isinstance(node, dict):
                pipeline_nodes[name] = node
                for field in ("next", "on_error"):
                    refs = node.get(field, [])
                    refs = [refs] if isinstance(refs, str) else refs if isinstance(refs, list) else []
                    for ref in refs:
                        if isinstance(ref, str):
                            referenced.add(ref.split("]", 1)[-1])
    roots = [name for name in pipeline_nodes if name not in referenced]
    if not roots and pipeline_nodes:
        roots = [next(iter(pipeline_nodes))]
    for name in roots:
        tasks.append({"id": name, "label": name, "entry": name, "enabled": True, "description": "Pipeline 自动发现入口"})
    if tasks:
        return tasks
    entry = str(settings.get("entry", "")).strip()
    return [{"id": "default", "label": entry, "entry": entry, "enabled": True, "description": ""}] if entry else []


class Tooltip:
    """Small hover help bubble for beginner-facing controls."""

    def __init__(self, widget, text: str):
        self.widget = widget
        self.text = text
        self.window = None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _event=None):
        if self.window or not self.text:
            return
        self.window = Toplevel(self.widget)
        self.window.wm_overrideredirect(True)
        self.window.attributes("-topmost", True)
        Label(
            self.window,
            text=self.text,
            justify="left",
            bg="#fffbea",
            fg="#334155",
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=5,
            wraplength=360,
        ).pack()
        x = self.widget.winfo_rootx() + self.widget.winfo_width() + 8
        y = self.widget.winfo_rooty() + 4
        self.window.geometry(f"+{x}+{y}")

    def hide(self, _event=None):
        if self.window:
            self.window.destroy()
            self.window = None


def add_tooltip(widget, text: str):
    Tooltip(widget, text)
    return widget


def acquire_single_instance() -> bool:
    """Prevent two GUI instances from controlling the same external resource/ADB state."""
    global _SINGLE_INSTANCE_HANDLE

    if os.name != "nt":
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    ctypes.set_last_error(0)

    handle = kernel32.CreateMutexW(
        None,
        False,
        r"Local\MaaNiuBi.SingleInstance",
    )
    if not handle:
        return True

    ERROR_ALREADY_EXISTS = 183
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "maa牛逼 已经在运行。\n请关闭已有窗口后再启动。",
                "maa牛逼",
                0x30,
            )
        except Exception:
            pass
        return False

    _SINGLE_INSTANCE_HANDLE = handle
    return True


def release_single_instance() -> None:
    global _SINGLE_INSTANCE_HANDLE
    if os.name == "nt" and _SINGLE_INSTANCE_HANDLE:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(_SINGLE_INSTANCE_HANDLE)
        finally:
            _SINGLE_INSTANCE_HANDLE = None


def report_startup_error(app_dir: Path, exc: Exception) -> None:
    runtime_dir = app_dir / "runtime"
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "startup_error.log").write_text(
            f"{datetime.now().isoformat()}\n{traceback.format_exc()}",
            encoding="utf-8",
        )
    except Exception:
        pass

    text = f"maa牛逼 启动失败：{exc}"
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(None, text, "maa牛逼", 0x10)
            return
        except Exception:
            pass

    if sys.stderr is not None:
        print(text, file=sys.stderr)


class AutomationWindow:
    def __init__(self, root: Tk, app_dir: Path, settings: dict, *, auto_detect: bool = True) -> None:
        self.root = root
        self.app_dir = app_dir
        self.settings = settings
        self.runtime: MaaRuntime | None = None
        self.preview_image: ImageTk.PhotoImage | None = None
        self._preview_source = None
        self._callbacks = queue.Queue()
        self._poll_job = None
        self._layout_initialized = False

        self.state = STATE_DISCONNECTED
        self._closing = False
        self._stop_requested = False
        self._heartbeat_job: str | None = None
        self._task_started_at = 0.0
        self.tasks = load_tasks(app_dir, settings)
        self.task_vars: dict[str, object] = {}
        ai_settings = settings.get("ai", {}) if isinstance(settings.get("ai", {}), dict) else {}
        self.ai_enabled = bool(ai_settings.get("enabled", False))
        self.ai_base_url = StringVar(value=str(ai_settings.get("base_url", "https://api.openai.com/v1")))
        self.ai_model = StringVar(value=str(ai_settings.get("model", "gpt-4o-mini")))
        self.ai_key = StringVar(value=str(ai_settings.get("api_key", "")))
        self.ai_prompt = StringVar(value=str(ai_settings.get("prompt", "请判断当前界面是否存在会阻塞自动化的弹窗，并给出安全的关闭或跳过动作。")))
        self.ai_manual_model = BooleanVar(value=bool(ai_settings.get("manual_model", False)))
        self.ai_models: list[str] = []

        self.adb_var = StringVar(value="auto")
        self.address_var = StringVar(value=settings.get("address", "auto"))
        self.resource_var = StringVar(value=str(app_dir / "resource"))
        self.status_var = StringVar(value="未连接")

        self._configure_theme()
        root.configure(bg="#f4f7fb")
        root.title("maa牛逼")
        root.geometry("1180x820")
        root.minsize(900, 640)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._build_ui()
        self._apply_state(STATE_DISCONNECTED, "未连接")
        self._log("程序已启动；请按“连接模拟器 → 加载资源 → 执行任务”的顺序操作")
        self._poll_callbacks()
        if auto_detect:
            self.root.after(250, self.detect_ports)

    def _post(self, callback) -> None:
        self._callbacks.put(callback)

    def _poll_callbacks(self) -> None:
        if self._closing:
            return
        for _ in range(100):
            try:
                callback = self._callbacks.get_nowait()
            except queue.Empty:
                break
            try:
                callback()
            except Exception as exc:
                self._handle_error(exc)
        self._poll_job = self.root.after(50, self._poll_callbacks)

    def _configure_theme(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        self.root.option_add("*Font", ("Microsoft YaHei UI", 10))
        style.configure("TButton", padding=(12, 4), background="#ffffff", foreground="#334155", borderwidth=1)
        style.map("TButton", background=[("active", "#e8eef9")])
        style.configure("Accent.TButton", background="#4169e1", foreground="white", borderwidth=0)
        style.map("Accent.TButton", background=[("active", "#3154c9"), ("disabled", "#a7b5d9")])
        style.configure("Stop.TButton", foreground="#b64149", background="#fff0f1")
        style.configure("Card.TFrame", background="white")
        style.configure("Task.TCheckbutton", background="white", foreground="#26334d", padding=5)
        style.configure("Treeview", rowheight=28, background="white", fieldbackground="white", foreground="#40506c", borderwidth=0)
        style.configure("Treeview.Heading", background="#eef2f9", foreground="#53627b", padding=7)
        style.configure("TProgressbar", background="#4169e1", troughcolor="#e6ebf5")

    def _help(self, parent, text: str):
        icon = Label(parent, text="ⓘ", bg=parent.cget("background"), fg="#8895ad", cursor="question_arrow", font=("Segoe UI", 12))
        add_tooltip(icon, text)
        return icon

    def _action(self, parent, text, command, help_text, style="TButton"):
        row = Frame(parent, bg=parent.cget("background"))
        button = ttk.Button(row, text=text, command=command, style=style)
        button.pack(side=LEFT, fill=X, expand=True)
        self._help(row, help_text).pack(side=LEFT, padx=(6, 0))
        row.pack(fill=X, pady=4)
        return button

    def _build_ui(self) -> None:
        width = min(1120, max(920, self.root.winfo_screenwidth() - 80))
        height = min(900, max(740, self.root.winfo_screenheight() - 100))
        self.root.geometry(f"{width}x{height}")
        self.root.minsize(920, 740)
        header = Frame(self.root, bg="#f4f7fb", padx=24, pady=18)
        header.pack(fill=X)
        Label(header, text="maa牛逼", bg="#f4f7fb", fg="#243653", font=("Microsoft YaHei UI", 23, "bold")).pack(side=LEFT)
        Label(header, text="  不会用就把我源码丢给ai问他怎么用", bg="#f4f7fb", fg="#8b97ac", font=("Microsoft YaHei UI", 11)).pack(side=LEFT, pady=(8, 0))
        self.state_badge = Label(header, text="未连接", bg="#e8edf8", fg="#57709d", padx=12, pady=5)
        self.state_badge.pack(side="right")

        body = Frame(self.root, bg="#f4f7fb")
        body.pack(fill=BOTH, expand=True, padx=24)
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)
        sidebar = Frame(body, bg="#f4f7fb", width=310)
        sidebar.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        sidebar.grid_propagate(False)
        sidebar.columnconfigure(0, weight=1)
        sidebar.rowconfigure(1, weight=1)

        device = Frame(sidebar, bg="white", padx=16, pady=14)
        device.grid(row=0, column=0, sticky="ew", pady=(0, 12))
        Label(device, text="01  设备连接", bg="white", fg="#243653", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 12))
        selector = Frame(device, bg="white")
        selector.pack(fill=X, pady=(0, 7))
        self.address_combo = ttk.Combobox(selector, textvariable=self.address_var, width=24, state="normal")
        self.address_combo.pack(side=LEFT, fill=X, expand=True)
        self._help(selector, "自动发现已启动的模拟器。多个实例时在下拉列表选择目标，然后连接。").pack(side=LEFT, padx=(6, 0))
        self.detect_button = self._action(device, "重新扫描", self.detect_ports, "重新查找本机已打开的模拟器；单个实例会自动连接。")
        self.connect_button = self._action(device, "连接选中模拟器", self.connect, "连接下拉框选中的设备，连接成功后可以截图和运行任务。")
        self.load_button = self._action(device, "加载 / 刷新资源", self.load_resource, "重新读取软件同级的 config/tasks.json、resource/pipeline 和图片。无需连接设备也可以加载。")
        self.resource_status = Label(device, text="资源尚未加载", bg="white", fg="#8b97ac", anchor="w", wraplength=255, justify="left")
        self.resource_status.pack(fill=X, pady=(9, 0))

        task_card = Frame(sidebar, bg="white", padx=16, pady=14)
        task_card.grid(row=1, column=0, sticky="nsew", pady=(0, 12))
        task_card.columnconfigure(0, weight=1)
        task_card.rowconfigure(1, weight=1)
        Label(task_card, text="02  任务列表", bg="white", fg="#243653", font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="w")
        task_area = Frame(task_card, bg="white")
        task_area.grid(row=1, column=0, sticky="nsew", pady=(8, 0))
        self.task_canvas = Canvas(task_area, bg="white", highlightthickness=0, width=250, height=60)
        scroll = ttk.Scrollbar(task_area, orient=VERTICAL, command=self.task_canvas.yview)
        scroll.pack(side="right", fill="y")
        self.task_canvas.pack(side=LEFT, fill=BOTH, expand=True)
        self.task_canvas.configure(yscrollcommand=scroll.set)
        self.task_canvas.bind("<MouseWheel>", self._scroll_tasks)
        self.task_list = Frame(self.task_canvas, bg="white")
        self.task_list_item = self.task_canvas.create_window((0, 0), window=self.task_list, anchor="nw")
        self.task_list.bind("<Configure>", lambda _event: self.task_canvas.configure(scrollregion=self.task_canvas.bbox("all")))
        self.task_canvas.bind("<Configure>", lambda event: self.task_canvas.itemconfigure(self.task_list_item, width=event.width))
        self._render_tasks()
        task_actions = Frame(task_card, bg="white")
        task_actions.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        for label, command, help_text in (
            ("全选", lambda: self._set_all_tasks(True), "勾选全部任务。"),
            ("清空", lambda: self._set_all_tasks(False), "取消全部勾选。"),
        ):
            row = Frame(task_actions, bg="white")
            row.pack(side=LEFT, padx=(0, 6))
            ttk.Button(row, text=label, command=command, width=5).pack(side=LEFT)
            self._help(row, help_text).pack(side=LEFT, padx=2)
        refresh_bar = Frame(task_card, bg="white")
        refresh_bar.grid(row=3, column=0, sticky="ew")
        self.refresh_tasks_button = self._action(refresh_bar, "刷新任务列表", self.refresh_tasks, "修改 JSON 后点击这里重新读取任务名称和入口。")

        action_card = Frame(sidebar, bg="white", padx=16, pady=10)
        action_card.grid(row=2, column=0, sticky="ew")
        self.run_button = self._action(action_card, "开始执行", self.run_task, "运行已勾选任务。持续运行的任务需要点击停止才能结束。", "Accent.TButton")
        self.stop_button = self._action(action_card, "停止任务", self.stop, "停止当前任务，同时取消后续排队任务。", "Stop.TButton")
        self.api_button = self._action(action_card, "API Key 设置", self.open_ai_settings, "配置本地保存的 API Key。只有未来任务显式调用时才会使用。")

        self.content_pane = PanedWindow(body, orient=VERTICAL, sashwidth=8, bd=0, bg="#f4f7fb")
        self.content_pane.grid(row=0, column=1, sticky="nsew")
        preview_frame = Frame(self.content_pane, bg="white", padx=14, pady=12)
        preview_header = Frame(preview_frame, bg="white")
        preview_header.pack(fill=X, pady=(0, 10))
        Label(preview_header, text="03  画面预览", bg="white", fg="#243653", font=("Microsoft YaHei UI", 11, "bold")).pack(side=LEFT)
        self._help(preview_header, "查看最近一次截图。预览会随窗口大小缩放，原图保存在 captures/latest.png。").pack(side=LEFT, padx=6)
        self.capture_button = ttk.Button(preview_header, text="截取画面", command=self.capture)
        self.capture_button.pack(side="right")
        add_tooltip(self.capture_button, "截取已连接模拟器的当前画面。")
        self.preview = Label(preview_frame, text="连接模拟器后，点击「截取画面」\n\n预览将在这里显示", bg="#eef2f8", fg="#8b97ac")
        self.preview.pack(fill=BOTH, expand=True)
        self.preview.bind("<Configure>", self._resize_preview)
        log_frame = Frame(self.content_pane, bg="white", padx=14, pady=12)
        Label(log_frame, text="04  运行记录", bg="white", fg="#243653", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 8))
        log_area = Frame(log_frame, bg="white")
        log_area.pack(fill=BOTH, expand=True)
        self.log = ttk.Treeview(log_area, columns=("message",), show="headings", height=5)
        self.log.heading("message", text="时间 / 事件")
        self.log.column("message", stretch=True, width=520)
        self.log.pack(side=LEFT, fill=BOTH, expand=True)
        log_scroll = ttk.Scrollbar(log_area, orient=VERTICAL, command=self.log.yview)
        log_scroll.pack(side="right", fill="y")
        self.log.configure(yscrollcommand=log_scroll.set)
        self.content_pane.add(preview_frame, minsize=240, stretch="always")
        self.content_pane.add(log_frame, minsize=160, stretch="never")
        self.root.after(120, self._set_initial_split)

        footer = Frame(self.root, bg="#f4f7fb", padx=24, pady=12)
        footer.pack(fill=X)
        Label(footer, textvariable=self.status_var, bg="#f4f7fb", fg="#536783", anchor="w").pack(fill=X)
        self.progress = ttk.Progressbar(footer, mode="indeterminate")
        self.progress.pack(fill=X, pady=(8, 0))

    def _set_initial_split(self) -> None:
        if self._closing or self._layout_initialized:
            return
        self.root.update_idletasks()
        height = self.content_pane.winfo_height()
        if height > 0:
            self.content_pane.sash_place(0, 0, max(240, height - 205))
            self._layout_initialized = True

    def _render_tasks(self) -> None:
        for child in self.task_list.winfo_children():
            child.destroy()
        previous = {key: var.get() for key, var in self.task_vars.items()}
        self.task_vars = {}
        self.task_widgets = []
        for task in self.tasks:
            task_id = str(task["id"])
            row = Frame(self.task_list, bg="white", pady=3)
            row.pack(fill=X)
            var = BooleanVar(value=previous.get(task_id, bool(task.get("enabled", True))))
            self.task_vars[task_id] = var
            display = StringVar()
            def sync(*_args, variable=var, label=str(task["label"]), target=display):
                target.set(("√  " if variable.get() else "□  ") + label)
            var.trace_add("write", sync)
            sync()
            check = Label(row, textvariable=display, anchor="w", bg="white", fg="#26334d", cursor="hand2", padx=2)
            check.pack(side=LEFT, fill=X, expand=True)
            check.bind("<Button-1>", lambda _event, variable=var: variable.set(not variable.get()))
            self.task_widgets.append(check)
            self._help(row, str(task.get("description") or "执行此任务配置的 Pipeline 入口。")).pack(side="right")
        if not self.tasks:
            Label(self.task_list, text="未发现任务，请检查配置后刷新", bg="white", fg="#8b97ac", wraplength=245).pack()

        self._bind_task_scroll(self.task_list)

    def _bind_task_scroll(self, widget) -> None:
        widget.bind("<MouseWheel>", self._scroll_tasks)
        for child in widget.winfo_children():
            self._bind_task_scroll(child)

    def _scroll_tasks(self, event):
        first, last = self.task_canvas.yview()
        if event.delta and last - first < 1:
            steps = max(1, abs(event.delta) // 120)
            direction = -1 if event.delta > 0 else 1
            self.task_canvas.yview_scroll(direction * steps, "units")
        return "break"

    def refresh_tasks(self) -> None:
        if self.state not in {STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY}:
            return
        try:
            tasks = load_tasks(self.app_dir, self.settings)
        except Exception as exc:
            self._handle_error(exc)
            return
        self.tasks = tasks
        self._render_tasks()
        self._log(f"已刷新任务列表：{len(tasks)} 个任务")

    def _resize_preview(self, _event=None) -> None:
        if self._closing or self._preview_source is None:
            return
        pil = self._preview_source.copy()
        pil.thumbnail((max(1, self.preview.winfo_width() - 24), max(1, self.preview.winfo_height() - 24)), Image.Resampling.LANCZOS)
        self.preview_image = ImageTk.PhotoImage(pil)
        self.preview.configure(image=self.preview_image, text="")

    def _set_all_tasks(self, value: bool) -> None:
        for variable in self.task_vars.values():
            variable.set(value)

    def _selected_entries(self) -> list[str]:
        selected: list[str] = []
        by_id = {str(task["id"]): task for task in self.tasks}
        for task in self.tasks:
            task_id = str(task["id"])
            variable = self.task_vars.get(task_id)
            if variable is not None and variable.get():
                entry = str(by_id[task_id].get("entry", "")).strip()
                if entry:
                    selected.append(entry)
        return selected

    def _save_ai_settings(self) -> None:
        self.settings["ai"] = {
            "enabled": self.ai_enabled,
            "api_key": self.ai_key.get().strip(),
            "base_url": self.ai_base_url.get().strip().rstrip("/"),
            "model": self.ai_model.get().strip(),
            "manual_model": bool(self.ai_manual_model.get()),
        }
        path = self.app_dir / "config" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def open_ai_settings(self) -> None:
        window = Toplevel(self.root)
        window.title("AI 接口设置")
        window.geometry("680x390")
        window.transient(self.root)
        window.grab_set()
        enabled = BooleanVar(value=self.ai_enabled)
        body = ttk.Frame(window, padding=16)
        body.pack(fill=BOTH, expand=True)
        body.columnconfigure(1, weight=1)
        enabled_text = StringVar()
        def sync_enabled(*_):
            enabled_text.set(("√  " if enabled.get() else "□  ") + "启用 AI 接口")
        enabled.trace_add("write", sync_enabled)
        sync_enabled()
        enabled_label = Label(body, textvariable=enabled_text, bg="#f4f7fb", fg="#26334d", cursor="hand2", anchor="w")
        enabled_label.grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 8))
        enabled_label.bind("<Button-1>", lambda _event: enabled.set(not enabled.get()))
        ttk.Label(body, text="API 地址", width=12).grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(body, textvariable=self.ai_base_url).grid(row=1, column=1, columnspan=2, sticky="we", pady=5)
        ttk.Label(body, text="API Key", width=12).grid(row=2, column=0, sticky="w", pady=5)
        entry = ttk.Entry(body, textvariable=self.ai_key, show="*")
        entry.grid(row=2, column=1, columnspan=2, sticky="we", pady=5)
        ttk.Label(body, text="模型", width=12).grid(row=3, column=0, sticky="w", pady=5)
        self.ai_model_combo = ttk.Combobox(body, textvariable=self.ai_model, values=self.ai_models, state="readonly")
        self.ai_model_combo.grid(row=3, column=1, sticky="we", pady=5)
        self.ai_fetch_button = ttk.Button(body, text="获取模型", command=lambda: self._fetch_ai_models(window))
        self.ai_fetch_button.grid(row=3, column=2, sticky="e", padx=(8, 0), pady=5)
        self.ai_test_button = ttk.Button(body, text="测试连接", command=lambda: self._test_ai_connection(window))
        self.ai_test_button.grid(row=7, column=0, sticky="w", pady=(12, 0))
        manual_text = StringVar()
        def sync_manual(*_):
            manual_text.set(("√  " if self.ai_manual_model.get() else "□  ") + "高级：手动输入模型名称")
        self.ai_manual_model.trace_add("write", sync_manual)
        sync_manual()
        manual_label = Label(body, textvariable=manual_text, bg="#f4f7fb", fg="#26334d", cursor="hand2", anchor="w")
        manual_label.grid(row=4, column=1, columnspan=2, sticky="w", pady=4)
        manual_label.bind("<Button-1>", lambda _event: self.ai_manual_model.set(not self.ai_manual_model.get()))
        self.ai_manual_entry = ttk.Entry(body, textvariable=self.ai_model)
        self.ai_manual_entry.grid(row=5, column=1, columnspan=2, sticky="we", pady=5)
        ttk.Label(body, text="需要调用 AI 时，程序会使用这个 Key；也支持环境变量 AI_API_KEY。", style="Muted.TLabel").grid(
            row=6, column=0, columnspan=3, sticky="w", pady=(5, 12)
        )
        self._toggle_manual_model()

        def save() -> None:
            self.ai_enabled = bool(enabled.get())
            try:
                self._save_ai_settings()
            except OSError as exc:
                messagebox.showerror("AI 设置", f"保存失败：{exc}", parent=window)
                return
            self._log("AI 设置已保存；API Key 仅保存在本地 settings.json")
            window.destroy()

        ttk.Button(body, text="保存", command=save, style="Accent.TButton").grid(row=7, column=1, sticky="e", pady=(12, 0))

    def _toggle_manual_model(self) -> None:
        if not hasattr(self, "ai_manual_entry"):
            return
        manual = bool(self.ai_manual_model.get())
        self.ai_manual_entry.configure(state=NORMAL if manual else DISABLED)
        self.ai_model_combo.configure(state="normal" if manual else "readonly")

    def _fetch_ai_models(self, window) -> None:
        settings = AISettings(enabled=True, base_url=self.ai_base_url.get().strip(), api_key=self.ai_key.get().strip() or os.environ.get("AI_API_KEY", ""), model=self.ai_model.get().strip())
        self.ai_fetch_button.configure(state=DISABLED)
        def worker():
            try:
                models = AIClient(settings).list_models()
            except Exception as exc:
                self._post(lambda e=exc: self._ai_models_failed(window, e))
            else:
                self._post(lambda values=models: self._ai_models_loaded(values))
        threading.Thread(target=worker, daemon=True).start()

    def _ai_models_loaded(self, models: list[str]) -> None:
        self.ai_models = models
        if hasattr(self, "ai_model_combo"):
            self.ai_model_combo.configure(values=models)
        if self.ai_model.get() not in models and models:
            self.ai_model.set(models[0])
        self.ai_fetch_button.configure(state=NORMAL)
        self._log(f"已获取 {len(models)} 个 AI 模型")

    def _ai_models_failed(self, window, error: Exception) -> None:
        self.ai_fetch_button.configure(state=NORMAL)
        messagebox.showerror("AI 模型", str(error), parent=window)

    def _test_ai_connection(self, window) -> None:
        settings = AISettings(
            enabled=True,
            base_url=self.ai_base_url.get().strip(),
            api_key=self.ai_key.get().strip() or os.environ.get("AI_API_KEY", ""),
            model=self.ai_model.get().strip(),
        )
        self.ai_test_button.configure(state=DISABLED)

        def worker():
            try:
                message = AIClient(settings).test_connection()
            except Exception as exc:
                self._post(lambda e=exc: self._ai_test_failed(window, e))
            else:
                self._post(lambda m=message: self._ai_test_succeeded(window, m))

        threading.Thread(target=worker, daemon=True).start()

    def _ai_test_succeeded(self, window, message: str) -> None:
        self.ai_test_button.configure(state=NORMAL)
        messagebox.showinfo("AI 连接测试", message, parent=window)

    def _ai_test_failed(self, window, error: Exception) -> None:
        self.ai_test_button.configure(state=NORMAL)
        messagebox.showerror("AI 连接测试", str(error), parent=window)

    def ask_ai(self) -> None:
        if self.runtime is None or not self.runtime.connected:
            self._handle_error(RuntimeErrorMessage("请先连接模拟器"))
            return
        if not self.ai_enabled:
            self.open_ai_settings()
            return
        previous_state = self.state
        ai_settings = self._current_ai_settings()
        prompt = self.ai_prompt.get().strip()
        self._apply_state(STATE_CAPTURING)
        self.status_var.set("AI 正在分析当前画面...")

        def worker() -> None:
            try:
                image = self.runtime.screenshot()
                buffer = io.BytesIO()
                Image.fromarray(image[:, :, ::-1]).save(buffer, format="PNG")
                result = AIClient(ai_settings).analyze_image(buffer.getvalue(), prompt)
            except Exception as exc:
                self._post(lambda e=exc: self._ai_finished(e, previous_state, None))
            else:
                self._post(lambda r=result: self._ai_finished(None, previous_state, r))

        threading.Thread(target=worker, daemon=True).start()

    def _ai_finished(self, error: Exception | None, previous_state: str, result: dict | None) -> None:
        if self._closing:
            return
        self._apply_state(previous_state)
        if error is not None:
            self._handle_error(error)
            return
        text = json.dumps(result, ensure_ascii=False)
        self.status_var.set("AI 分析完成")
        self._log(f"AI 返回：{text[:1000]}")
        messagebox.showinfo("AI 分析结果", text, parent=self.root)

    def _apply_state(self, state: str, status: str | None = None) -> None:
        self.state = state
        if status is not None:
            self.status_var.set(status)

        enabled = {
            STATE_DISCONNECTED: {"connect", "detect", "load"},
            STATE_CONNECTED: {"connect", "detect", "load", "capture"},
            STATE_READY: {"connect", "detect", "load", "capture", "run"},
            STATE_RUNNING: {"stop"},
        }.get(state, set())

        self.detect_button.configure(state=NORMAL if "detect" in enabled else DISABLED)
        self.connect_button.configure(state=NORMAL if "connect" in enabled else DISABLED)
        self.load_button.configure(state=NORMAL if "load" in enabled else DISABLED)
        self.capture_button.configure(state=NORMAL if "capture" in enabled else DISABLED)
        self.run_button.configure(state=NORMAL if "run" in enabled else DISABLED)
        self.stop_button.configure(state=NORMAL if "stop" in enabled else DISABLED)
        idle = state in {STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY}
        self.refresh_tasks_button.configure(state=NORMAL if idle else DISABLED)
        self.api_button.configure(state=NORMAL if idle else DISABLED)
        self.address_combo.configure(state="readonly" if idle else DISABLED)
        for widget in self.task_widgets:
            widget.configure(state=NORMAL if idle else DISABLED)
        labels = {STATE_DISCONNECTED: "未连接", STATE_CONNECTED: "设备已连接", STATE_READY: "准备就绪", STATE_RUNNING: "运行中", STATE_LOADING: "正在加载", STATE_CONNECTING: "正在连接", STATE_CAPTURING: "正在截图", STATE_STOPPING: "正在停止"}
        self.state_badge.configure(text=labels.get(state, state))
        if idle:
            self.progress.stop()
        else:
            self.progress.start(12)

    def _start_operation(
        self,
        *,
        allowed_states: set[str],
        busy_state: str,
        busy_status: str,
        func,
        on_success,
    ) -> None:
        if self.state not in allowed_states:
            self._log(f"当前状态不允许此操作：{self.state}")
            return

        previous_state = self.state
        self._apply_state(busy_state, busy_status)

        def worker() -> None:
            try:
                result = func()
            except Exception as exc:
                self._post(lambda e=exc, prev=previous_state: self._finish_operation_error(e, prev),
                )
            else:
                self._post(lambda r=result: on_success(r))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_operation_error(self, exc: Exception, previous_state: str) -> None:
        if self._closing:
            return
        self._apply_state(previous_state)
        self._handle_error(exc)

    def detect_ports(self) -> None:
        if self.state not in {STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY}:
            self._log(f"当前状态不允许检测端口：{self.state}")
            return

        previous_state = self.state
        previous_status = self.status_var.get()
        self.detect_button.configure(state=DISABLED)
        self.status_var.set("正在自动检测 MuMu / 雷电 ADB 端口...")
        self._log("开始自动检测 MuMu / 雷电 ADB 端口...")
        adb_path = Path("auto")

        def worker() -> None:
            try:
                resolved_adb_path = MaaRuntime.find_adb_path(Path(self.settings.get("adb_path") or "auto"))
                addresses = MaaRuntime.discover_emulator_addresses(resolved_adb_path)
            except Exception as exc:
                self._post(lambda e=exc: self._detect_ports_failed(e, previous_state, previous_status),
                )
            else:
                self._post(lambda a=addresses: self._detect_ports_succeeded(
                        a, previous_state, previous_status
                    ),
                )

        threading.Thread(target=worker, daemon=True).start()

    def _detect_ports_succeeded(
        self, addresses: list[str], previous_state: str, previous_status: str
    ) -> None:
        if self._closing:
            return
        self._apply_state(previous_state, previous_status)
        self.address_combo.configure(values=addresses)
        if not addresses:
            self._log("未检测到正在运行的 MuMu / 雷电 ADB 端口")
            self.status_var.set("未检测到 MuMu / 雷电 ADB 端口")
            return

        current = self.address_var.get().strip()
        if current not in addresses:
            self.address_var.set(addresses[0])

        if len(addresses) == 1:
            self._log(f"自动检测到设备地址：{addresses[0]}")
            self.status_var.set(f"已检测到：{addresses[0]}")
            self.root.after(150, self.connect)
        else:
            self._log("检测到多个模拟器实例：" + ", ".join(addresses))
            self._log("请在“设备地址”下拉框中选择要控制的实例")
            self.status_var.set(f"检测到 {len(addresses)} 个模拟器实例，请选择设备地址")

    def _detect_ports_failed(
        self, exc: Exception, previous_state: str, previous_status: str
    ) -> None:
        if self._closing:
            return
        self._apply_state(previous_state, previous_status)
        self._handle_error(exc)

    def connect(self) -> None:
        requested = self.address_var.get().strip()
        ai_settings = self._current_ai_settings()
        self._start_operation(
            allowed_states={STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY},
            busy_state=STATE_CONNECTING,
            busy_status="正在连接模拟器...",
            func=lambda: self._connect(requested, ai_settings),
            on_success=self._connect_succeeded,
        )

    def _current_ai_settings(self) -> AISettings:
        return AISettings(
            enabled=self.ai_enabled,
            base_url=self.ai_base_url.get().strip(),
            api_key=self.ai_key.get().strip() or os.environ.get("AI_API_KEY", ""),
            model=self.ai_model.get().strip(),
        )

    def _connect(self, requested: str, ai_settings: AISettings) -> MaaRuntime:
        adb_path = MaaRuntime.find_adb_path(Path(self.settings.get("adb_path") or "auto"))
        requested = requested.strip()
        automatic = requested.lower() in {"", "auto", "automatic", "自动", "自动检测"}
        detected = MaaRuntime.discover_emulator_addresses(adb_path)
        if not automatic:
            # A user-selected address always wins over auto-detected devices.
            address = requested
        elif len(detected) == 1:
            address = detected[0]
        elif len(detected) > 1:
            raise RuntimeErrorMessage(
                "检测到多个模拟器实例：" + ", ".join(detected) +
                "。请在设备地址下拉框中选择要控制的实例。"
            )
        else:
            raise RuntimeErrorMessage("未检测到 MuMu 或雷电设备。请启动模拟器并开启 ADB 本地连接后重新扫描。")

        runtime = MaaRuntime(
            self.app_dir,
            adb_path,
            address,
            self.app_dir / "resource",
            ai_settings,
        )
        runtime.detected_addresses = detected
        runtime.connect()

        old_runtime = self.runtime
        if old_runtime is not None:
            runtime.resource = old_runtime.resource
            runtime.resource_dir = old_runtime.resource_dir
            runtime.loaded_resource_hashes = old_runtime.loaded_resource_hashes
            runtime.bind_loaded_resource()
            old_runtime.close()
        return runtime

    def _connect_succeeded(self, runtime: MaaRuntime) -> None:
        if self._closing:
            return
        self.runtime = runtime
        self.adb_var.set(str(runtime.adb_path))
        self.address_var.set(runtime.address)
        values = list(self.address_combo.cget("values"))
        if runtime.address not in values:
            values.append(runtime.address)
            self.address_combo.configure(values=values)
        self._apply_state(STATE_READY if runtime.ready else STATE_CONNECTED, f"已连接：{runtime.address}")
        self._log(f"模拟器连接成功：{runtime.address}")
        if runtime.last_adb_connect_result:
            self._log(f"ADB：{runtime.last_adb_connect_result}")

    def load_resource(self) -> None:
        if self.state not in {STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY}:
            return
        try:
            self.tasks = load_tasks(self.app_dir, self.settings)
            self._render_tasks()
            entries = [str(task["entry"]) for task in self.tasks if task.get("entry")]
            if not entries:
                raise RuntimeErrorMessage(f"未找到任务入口，请检查 {self.app_dir / 'config' / 'tasks.json'}")
            ai_settings = self._current_ai_settings()
        except Exception as exc:
            self._handle_error(exc)
            return
        self._start_operation(
            allowed_states={STATE_DISCONNECTED, STATE_CONNECTED, STATE_READY},
            busy_state=STATE_LOADING,
            busy_status="正在校验并加载 Pipeline 资源...",
            func=lambda: self._load_resource(entries, ai_settings),
            on_success=self._load_resource_succeeded,
        )

    def _load_resource(self, entries: list[str], ai_settings: AISettings) -> dict:
        if self.runtime is None:
            self.runtime = MaaRuntime(self.app_dir, Path("auto"), "auto", self.app_dir / "resource")
        self.runtime.ai_settings = ai_settings
        snapshot = self.runtime.load(entries[0])
        for entry in entries[1:]:
            self.runtime.validate_resource(entry)
        return snapshot

    def _load_resource_succeeded(self, snapshot: dict) -> None:
        if self._closing:
            return
        ready = self.runtime is not None and self.runtime.ready
        state = STATE_READY if ready else STATE_CONNECTED if self.runtime and self.runtime.connected else STATE_DISCONNECTED
        self._apply_state(state, "资源已加载，可以执行任务" if ready else "资源已加载，连接模拟器后即可执行")
        self.resource_status.configure(text=f"已读取 {len(snapshot['pipeline_files'])} 个脚本 · {snapshot['node_count']} 个节点", fg="#29947b")
        self._log(
            f"Pipeline 资源加载成功：entry={snapshot['entry']}，节点数={snapshot['node_count']}"
        )
        self._log(f"资源目录：{self.resource_var.get().strip()}")

    def capture(self) -> None:
        self._start_operation(
            allowed_states={STATE_CONNECTED, STATE_READY},
            busy_state=STATE_CAPTURING,
            busy_status="正在截图...",
            func=self._capture,
            on_success=self._capture_succeeded,
        )

    def _capture(self) -> tuple[np.ndarray, Path, bool]:
        if self.runtime is None:
            raise RuntimeErrorMessage("请先连接模拟器")
        was_ready = self.runtime.ready
        image = self.runtime.screenshot()
        capture_dir = self.app_dir / "captures"
        capture_dir.mkdir(parents=True, exist_ok=True)
        path = capture_dir / "latest.png"
        self._save_bgr(image, path)
        return image, path, was_ready

    def _capture_succeeded(self, result: tuple[np.ndarray, Path, bool]) -> None:
        image, path, was_ready = result
        self._show_bgr(image)
        self._apply_state(
            STATE_READY if was_ready else STATE_CONNECTED,
            f"截图已保存：{path}",
        )
        self._log(f"截图完成：{path.name}")

    def run_task(self) -> None:
        if self.state != STATE_READY:
            self._log(f"当前状态不能执行任务：{self.state}")
            return
        if self.runtime is None:
            self._handle_error(RuntimeErrorMessage("请先连接模拟器"))
            return

        entries = self._selected_entries()
        if not entries:
            self._handle_error(RuntimeErrorMessage("请至少勾选一个任务"))
            return

        self._stop_requested = False
        self._task_started_at = time.monotonic()
        self._apply_state(STATE_RUNNING, f"任务运行中：{len(entries)} 个任务")
        self._log(f"任务队列已启动：{', '.join(entries)}")
        self._start_heartbeat()

        def worker() -> None:
            try:
                details = []
                for entry in entries:
                    if self._stop_requested:
                        break
                    self._post(lambda e=entry: self._log(f"开始执行：{e}"))
                    details.append(self.runtime.run_task(entry))
                detail = details[-1] if details else None
            except Exception as exc:
                self._post(lambda e=exc: self._finish_task(error=e))
            else:
                self._post(lambda d=detail: self._finish_task(detail=d))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_task(self, detail=None, error: Exception | None = None) -> None:
        if self._closing:
            return

        self._stop_heartbeat()

        if error is not None:
            if self._stop_requested:
                self._apply_state(STATE_READY, "任务已停止")
                self._log(f"任务已停止：{error}")
            else:
                self._apply_state(STATE_READY, f"任务失败：{error}")
                self._log(f"任务异常结束：{error}")
                messagebox.showerror("maa牛逼", str(error), parent=self.root)
            self._stop_requested = False
            return

        status = getattr(detail, "status", "完成")
        if self._stop_requested:
            self._apply_state(STATE_READY, "任务已停止")
            self._log("任务已停止（用户主动停止）")
        else:
            self._apply_state(STATE_READY, f"任务队列已结束：{status}")
            self._log(f"任务队列已结束：{status}")
        self._stop_requested = False

    def stop(self) -> None:
        if self.state != STATE_RUNNING or self.runtime is None:
            self._log("当前没有正在运行的任务")
            return

        self._stop_requested = True
        self._stop_heartbeat()
        self._apply_state(STATE_STOPPING, "正在停止任务...")
        self._log("正在请求停止任务...")

        def worker() -> None:
            try:
                self.runtime.stop()
            except Exception as exc:
                self._post(lambda e=exc: self._stop_request_failed(e))
            else:
                self._post(self._stop_request_succeeded)

        threading.Thread(target=worker, daemon=True).start()

    def _stop_request_succeeded(self) -> None:
        if self._closing:
            return
        # Usually the run-task worker returns immediately after post_stop().
        if self.state == STATE_STOPPING:
            self.status_var.set("停止请求已发送，等待任务结束...")
            self._log("停止请求已发送")

    def _stop_request_failed(self, exc: Exception) -> None:
        if self._closing:
            return
        self._stop_requested = False
        self._apply_state(STATE_RUNNING, f"停止失败：{exc}")
        self._log(f"停止失败：{exc}")
        self._start_heartbeat()
        messagebox.showerror("maa牛逼", str(exc), parent=self.root)

    def _start_heartbeat(self) -> None:
        self._stop_heartbeat()
        self._heartbeat_job = self.root.after(10000, self._heartbeat_tick)

    def _heartbeat_tick(self) -> None:
        self._heartbeat_job = None
        if self.state != STATE_RUNNING or self._closing:
            return
        elapsed = max(0, int(time.monotonic() - self._task_started_at))
        self._log(f"任务运行中... 已运行 {elapsed} 秒")
        self._heartbeat_job = self.root.after(10000, self._heartbeat_tick)

    def _stop_heartbeat(self) -> None:
        if self._heartbeat_job is not None:
            try:
                self.root.after_cancel(self._heartbeat_job)
            except Exception:
                pass
            self._heartbeat_job = None

    def _handle_error(self, exc: Exception) -> None:
        error_dir = self.app_dir / "runtime"
        try:
            error_dir.mkdir(parents=True, exist_ok=True)
            with (error_dir / "application-errors.log").open("a", encoding="utf-8") as stream:
                stream.write(f"\n{datetime.now().isoformat()} app_dir={self.app_dir}\n")
                stream.write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        except OSError:
            pass
        self.status_var.set(f"失败：{exc}")
        self._log(f"失败：{exc}")
        messagebox.showerror("maa牛逼", str(exc), parent=self.root)

    def _log(self, text: str) -> None:
        if self._closing:
            return

        def append() -> None:
            if self._closing:
                return
            stamp = datetime.now().strftime("%H:%M:%S")
            item = self.log.insert("", END, values=(f"[{stamp}] {text}",))
            self.log.see(item)

        self._post(append)

    def _save_bgr(self, image: np.ndarray, path: Path) -> None:
        Image.fromarray(image[:, :, ::-1]).save(path)

    def _show_bgr(self, image: np.ndarray) -> None:
        def update() -> None:
            if self._closing:
                return
            self._preview_source = Image.fromarray(image[:, :, ::-1])
            self._resize_preview()

        self._post(update)

    def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._poll_job is not None:
            self.root.after_cancel(self._poll_job)
        self._stop_heartbeat()
        try:
            if self.runtime is not None:
                self.runtime.close()
        except Exception:
            pass
        self.root.destroy()


def run_probe(app_dir: Path, settings: dict) -> int:
    """Connect, validate/load resources, capture one frame, and write a JSON result file."""
    runtime = MaaRuntime(
        app_dir,
        Path(settings.get("adb_path") or "auto"),
        settings.get("address", "auto"),
        app_dir / "resource",
        AISettings.from_mapping(settings.get("ai", {})),
    )
    result_path = app_dir / "runtime" / "probe-result.json"
    result_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        runtime.connect()
        tasks = load_tasks(app_dir, settings)
        if not tasks:
            raise RuntimeErrorMessage("未发现任务配置")
        snapshot = runtime.load(str(tasks[0]["entry"]))
        image = runtime.screenshot()

        captures = app_dir / "captures"
        captures.mkdir(parents=True, exist_ok=True)
        path = captures / "probe.png"
        Image.fromarray(image[:, :, ::-1]).save(path)

        result = {
            "connected": True,
            "resource_loaded": True,
            "entry": snapshot["entry"],
            "node_count": snapshot["node_count"],
            "resolution": [int(image.shape[1]), int(image.shape[0])],
            "screenshot": str(path),
        }
        result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0
    except Exception as exc:
        result_path.write_text(
            json.dumps(
                {"connected": False, "error": str(exc), "traceback": traceback.format_exc()},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return 1
    finally:
        runtime.close()


def check_resources(app_dir: Path, settings: dict) -> int:
    runtime = MaaRuntime(app_dir, Path("auto"), "auto", app_dir / "resource", AISettings.from_mapping(settings.get("ai", {})))
    result_file = app_dir / "runtime" / "resource-check.json"
    result_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        tasks = load_tasks(app_dir, settings)
        if not tasks:
            raise RuntimeErrorMessage("未发现可运行的任务")
        snapshot = runtime.load(str(tasks[0]["entry"]))
        for task in tasks[1:]:
            runtime.validate_resource(str(task["entry"]))
        result = {"success": True, "app_dir": str(app_dir), "task_count": len(tasks), **snapshot}
        code = 0
    except Exception as exc:
        result = {"success": False, "app_dir": str(app_dir), "error": str(exc), "traceback": traceback.format_exc()}
        code = 1
    finally:
        runtime.close()
    result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return code


def main() -> int:
    app_dir = application_dir()

    if not acquire_single_instance():
        return 2

    try:
        parser = argparse.ArgumentParser(description="MaaFramework automation template")
        parser.add_argument("--probe", action="store_true", help="run deterministic preflight + screenshot, then exit")
        parser.add_argument("--check-resources", action="store_true", help="load bundled resources without an emulator")
        args, unknown = parser.parse_known_args()
        if unknown:
            raise RuntimeErrorMessage(f"未知启动参数：{' '.join(unknown)}")

        settings = load_settings(app_dir)
        if args.check_resources:
            return check_resources(app_dir, settings)
        if args.probe:
            return run_probe(app_dir, settings)

        configure_display()
        root = Tk()
        configure_application_icon(root)
        AutomationWindow(root, app_dir, settings)
        root.mainloop()
        return 0
    except Exception as exc:
        report_startup_error(app_dir, exc)
        return 1
    finally:
        release_single_instance()


if __name__ == "__main__":
    raise SystemExit(main())
