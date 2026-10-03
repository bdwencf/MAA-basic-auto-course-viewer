from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from maa.controller import AdbController
from maa.resource import Resource
from maa.tasker import Tasker
from maa.toolkit import Toolkit

try:
    from app.ai_client import AIAnalyzeAction, AISettings
    from app.guard_actions import FindNextLesson
except ModuleNotFoundError:
    from ai_client import AIAnalyzeAction, AISettings
    from guard_actions import FindNextLesson


class RuntimeErrorMessage(RuntimeError):
    """An expected runtime failure that can be shown directly in the UI."""


class DuplicateKeyError(ValueError):
    """Raised when a JSON file contains duplicate object keys."""


def _hidden_startupinfo():
    if os.name != "nt":
        return None
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0
    return startup


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_json_strict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise RuntimeErrorMessage(f"缺少文件：{path}")

    raw = path.read_bytes()

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RuntimeErrorMessage(f"JSON 不是 UTF-8：{path}：{exc}") from exc

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise DuplicateKeyError(f"重复 JSON key：{key!r}")
            result[key] = value
        return result

    try:
        value = json.loads(_strip_json_comments(text), object_pairs_hook=reject_duplicates)
    except (json.JSONDecodeError, DuplicateKeyError) as exc:
        raise RuntimeErrorMessage(f"JSON 格式错误：{path}：{exc}") from exc

    if not isinstance(value, dict):
        raise RuntimeErrorMessage(f"JSON 根节点必须是对象：{path}")
    return value


def _strip_json_comments(text: str) -> str:
    """Accept the // and /* */ comments commonly used in Maa pipeline files."""
    output: list[str] = []
    i = 0
    in_string = False
    escaped = False
    while i < len(text):
        char = text[i]
        next_char = text[i + 1] if i + 1 < len(text) else ""
        if in_string:
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            i += 1
            continue
        if char == '"':
            in_string = True
            output.append(char)
            i += 1
            continue
        if char == "/" and next_char == "/":
            i += 2
            while i < len(text) and text[i] not in "\r\n":
                i += 1
            continue
        if char == "/" and next_char == "*":
            i += 2
            while i + 1 < len(text) and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue
        output.append(char)
        i += 1
    return "".join(output)


def _normalize_node_ref(value: str) -> str:
    """Strip Maa control prefixes such as [JumpBack] before reference validation."""
    name = value.strip()
    while name.startswith("["):
        end = name.find("]")
        if end < 0:
            break
        name = name[end + 1 :].strip()
    return name


class MaaRuntime:
    """Own the MaaFramework objects used by the application layer."""

    def __init__(
        self,
        app_dir: Path,
        adb_path: Path,
        address: str,
        resource_dir: Path,
        ai_settings: AISettings | None = None,
    ) -> None:
        self.app_dir = app_dir
        self.adb_path = adb_path
        self.address = address
        self.resource_dir = resource_dir
        self.source_resource_dir = resource_dir
        self.ai_settings = ai_settings or AISettings()
        self.controller: AdbController | None = None
        self.resource: Resource | None = None
        self.tasker: Tasker | None = None
        self.loaded_resource_hashes: dict[str, str] | None = None
        self.last_adb_connect_result = ""
        self.detected_addresses: list[str] = []

    @property
    def connected(self) -> bool:
        return self.controller is not None and self.controller.connected

    @property
    def ready(self) -> bool:
        return self.tasker is not None and self.tasker.inited

    def connect(self) -> None:
        if not self.adb_path.exists() or self.adb_path.name.lower() in {"", "auto"}:
            self.adb_path = self.find_adb_path(self.adb_path)

        requested = (self.address or "").strip()
        if requested.lower() in {"", "auto", "automatic"} or requested in {"自动", "自动检测"}:
            addresses = self.discover_mumu_addresses(self.adb_path)
            self.detected_addresses = addresses
            if not addresses:
                raise RuntimeErrorMessage(
                    "未自动检测到 MuMu ADB 端口。请确认 MuMu 已启动；"
                    "也可以点击“自动检测端口”后手动选择设备地址。"
                )
            if len(addresses) > 1:
                raise RuntimeErrorMessage(
                    "检测到多个 MuMu 实例：" + ", ".join(addresses) +
                    "。请点击“自动检测端口”，在设备地址下拉框中选择要控制的实例。"
                )
            self.address = addresses[0]

        Toolkit.init_option(
            self.app_dir / "runtime",
            {"logging": True, "save_on_error": True, "stdout_level": 2},
        )
        self._ensure_adb_connection()
        device = self._find_device()
        if device is None:
            detail = f"；ADB 返回：{self.last_adb_connect_result}" if self.last_adb_connect_result else ""
            raise RuntimeErrorMessage(
                f"未找到设备 {self.address}。请确认 MuMu 实例已启动并开启 ADB{detail}"
            )

        controller = AdbController(
            adb_path=device.adb_path,
            address=device.address,
            screencap_methods=device.screencap_methods,
            input_methods=device.input_methods,
            config=device.config,
        )
        if not controller.post_connection().wait().succeeded:
            raise RuntimeErrorMessage(f"MaaFramework 无法连接到 {device.address}")

        self.controller = controller

    @staticmethod
    def find_adb_path(requested: Path | None = None) -> Path:
        """Resolve an ADB executable without requiring a hard-coded emulator path."""
        requested_text = str(requested or "").strip()
        candidates: list[Path] = []
        if requested_text and requested_text.lower() not in {"auto", "automatic"}:
            candidates.append(Path(requested_text))
        path_adb = shutil.which("adb")
        if path_adb:
            candidates.append(Path(path_adb))
        for root in (Path("C:/"), Path("D:/"), Path("E:/")):
            candidates.extend(
                [
                    root / "MuMuPlayer-12.0" / "shell" / "adb.exe",
                    root / "MuMuPlayer" / "shell" / "adb.exe",
                    root / "Program Files" / "MuMuPlayer-12.0" / "shell" / "adb.exe",
                ]
            )
        candidates.extend(
            [
                Path(os.environ.get("LOCALAPPDATA", "")) / "Android/Sdk/platform-tools/adb.exe",
                Path(os.environ.get("PROGRAMFILES", "")) / "MuMuPlayer-12.0/shell/adb.exe",
            ]
        )
        seen: set[str] = set()
        for candidate in candidates:
            key = str(candidate).lower()
            if key in seen:
                continue
            seen.add(key)
            if candidate.is_file():
                return candidate
        raise RuntimeErrorMessage("找不到 adb.exe，请在设置中填写 MuMu 的 shell/adb.exe 路径")

    @staticmethod
    def _adb_device_states(adb_path: Path) -> dict[str, str]:
        try:
            result = subprocess.run(
                [str(adb_path), "devices"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
                startupinfo=_hidden_startupinfo(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return {}

        states: dict[str, str] = {}
        for raw_line in (result.stdout or "").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("List of devices") or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                states[parts[0]] = parts[1]
        return states

    @staticmethod
    def _candidate_mumu_ports() -> list[int]:
        # MuMu 12 normally uses 16384 + 32 * instance_index. If a port is
        # occupied MuMu may use +1. Keep several known legacy/newer ranges too.
        ports: set[int] = set()
        for index in range(0, 32):
            base = 16384 + 32 * index
            ports.add(base)
            ports.add(base + 1)

        for base in range(26624, 27265, 32):
            ports.add(base)
            ports.add(base + 1)

        ports.add(7555)
        ports.update(range(5555, 5600, 2))
        return sorted(ports)

    @staticmethod
    def _port_is_open(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.12):
                return True
        except OSError:
            return False

    @staticmethod
    def _mumu_config_ports(adb_path: Path) -> set[int]:
        """Read MuMu's per-instance ADB forwarding ports when available."""
        roots = {
            adb_path.parent.parent,
            Path("C:/MuMuPlayer-12.0"),
            Path("D:/MuMuPlayer-12.0"),
            Path("E:/MuMuPlayer-12.0"),
            Path(os.environ.get("PROGRAMFILES", "")) / "MuMuPlayer-12.0",
        }
        ports: set[int] = set()
        for root in roots:
            if not root:
                continue
            for config in root.glob("vms/*/configs/vm_config.json"):
                try:
                    data = json.loads(config.read_text(encoding="utf-8"))
                    port = data["vm"]["nat"]["port_forward"]["adb"]["host_port"]
                    port = int(str(port))
                except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                    continue
                if 1 <= port <= 65535:
                    ports.add(port)
        return ports

    @classmethod
    def discover_mumu_addresses(cls, adb_path: Path) -> list[str]:
        """Find running MuMu instances without requiring a hard-coded ADB port."""
        adb_path = Path(adb_path)
        if not adb_path.exists():
            raise RuntimeErrorMessage(f"找不到 adb：{adb_path}")

        # Make sure the host ADB server exists before querying/connecting.
        try:
            subprocess.run(
                [str(adb_path), "start-server"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
                startupinfo=_hidden_startupinfo(),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeErrorMessage("启动 ADB server 超时")
        except OSError as exc:
            raise RuntimeErrorMessage(f"无法启动 adb：{exc}") from exc

        configured_ports = cls._mumu_config_ports(adb_path)
        before = cls._adb_device_states(adb_path)
        known_local: set[str] = set()
        for address, state in before.items():
            if state != "device" or not address.startswith("127.0.0.1:"):
                continue
            try:
                port = int(address.rsplit(":", 1)[1])
            except (ValueError, IndexError):
                continue
            if not configured_ports or port in configured_ports:
                known_local.add(address)

        # First do a very cheap TCP scan, then invoke `adb connect` only for
        # ports that are actually listening. This avoids slow brute-force ADB calls.
        candidates = sorted(set(cls._candidate_mumu_ports()) | configured_ports)
        open_ports: list[int] = []
        with ThreadPoolExecutor(max_workers=32, thread_name_prefix="mumu-port-scan") as pool:
            for port, is_open in zip(candidates, pool.map(cls._port_is_open, candidates)):
                if is_open:
                    open_ports.append(port)

        connect_ports = sorted(set(open_ports) | configured_ports)
        for port in connect_ports:
            address = f"127.0.0.1:{port}"
            try:
                subprocess.run(
                    [str(adb_path), "connect", address],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2.5,
                    check=False,
                    startupinfo=_hidden_startupinfo(),
                )
            except (OSError, subprocess.TimeoutExpired):
                continue

        after = cls._adb_device_states(adb_path)
        discovered: set[str] = set(known_local)
        allowed = {f"127.0.0.1:{port}" for port in connect_ports}
        for address, state in after.items():
            if state == "device" and address in allowed:
                discovered.add(address)

        def port_key(address: str) -> tuple[int, str]:
            try:
                return (int(address.rsplit(":", 1)[1]), address)
            except (ValueError, IndexError):
                return (999999, address)

        return sorted(discovered, key=port_key)

    def validate_resource(self, entry: str) -> dict[str, Any]:
        """Validate the external resource bundle before MaaFramework loads/runs it."""
        if not self.resource_dir.is_dir():
            raise RuntimeErrorMessage(f"找不到资源目录：{self.resource_dir}")

        entry = entry.strip()
        if not entry:
            raise RuntimeErrorMessage("任务入口不能为空")

        default_path = self.resource_dir / "default_pipeline.json"
        if default_path.exists():
            _load_json_strict(default_path)

        pipeline_dir = self.resource_dir / "pipeline"
        if not pipeline_dir.is_dir():
            raise RuntimeErrorMessage(f"缺少 Pipeline 目录：{pipeline_dir}")

        pipeline_files = sorted(pipeline_dir.rglob("*.json"))
        if not pipeline_files:
            raise RuntimeErrorMessage(f"Pipeline 目录中没有 JSON：{pipeline_dir}")

        nodes: dict[str, dict[str, Any]] = {}
        node_sources: dict[str, Path] = {}
        hashes: dict[str, str] = {}
        if default_path.exists():
            hashes[default_path.relative_to(self.resource_dir).as_posix()] = _sha256(default_path)

        for path in pipeline_files:
            data = _load_json_strict(path)
            hashes[path.relative_to(self.resource_dir).as_posix()] = _sha256(path)
            for node_name, node in data.items():
                if node_name in nodes:
                    raise RuntimeErrorMessage(
                        f"Pipeline 节点重复：{node_name!r}\n"
                        f"{node_sources[node_name]}\n{path}"
                    )
                if not isinstance(node, dict):
                    raise RuntimeErrorMessage(f"Pipeline 节点必须是对象：{path} -> {node_name}")
                nodes[node_name] = node
                node_sources[node_name] = path

        if entry not in nodes:
            raise RuntimeErrorMessage(
                f"任务入口 {entry!r} 不存在于已加载 Pipeline。\n"
                f"当前节点：{', '.join(nodes.keys())}"
            )

        image_root = self.resource_dir / "image"
        referenced_images: set[Path] = set()

        for node_name, node in nodes.items():
            for field in ("next", "on_error"):
                refs = node.get(field)
                if refs is None:
                    continue
                if isinstance(refs, (str, dict)):
                    refs = [refs]
                if not isinstance(refs, list):
                    raise RuntimeErrorMessage(f"{node_name}.{field} 必须是字符串或数组")
                for ref in refs:
                    if isinstance(ref, dict):
                        if ref.get("anchor"):
                            continue
                        ref = ref.get("name")
                    if not isinstance(ref, str):
                        raise RuntimeErrorMessage(f"{node_name}.{field} 中存在非字符串节点引用")
                    if "[Anchor]" in ref:
                        continue
                    target = _normalize_node_ref(ref)
                    if target and target not in nodes:
                        raise RuntimeErrorMessage(
                            f"Pipeline 引用了不存在的节点：{node_name}.{field} -> {ref!r}"
                        )

            recognition = node.get("recognition")
            params = recognition.get("param", {}) if isinstance(recognition, dict) else node
            templates = params.get("template")
            if templates is None:
                continue
            if isinstance(templates, str):
                templates = [templates]
            if not isinstance(templates, list):
                raise RuntimeErrorMessage(f"{node_name}.template 必须是字符串或数组")

            for template in templates:
                if not isinstance(template, str):
                    raise RuntimeErrorMessage(f"{node_name}.template 中存在非字符串模板名")
                image_path = image_root / template
                if not image_path.is_file():
                    raise RuntimeErrorMessage(
                        f"缺少模板图片：{template}\n节点：{node_name}\n目录：{image_root}"
                    )
                referenced_images.add(image_path)

        for image_path in sorted(referenced_images):
            hashes[image_path.relative_to(self.resource_dir).as_posix()] = _sha256(image_path)

        return {
            "entry": entry,
            "node_count": len(nodes),
            "pipeline_files": [p.relative_to(self.resource_dir).as_posix() for p in pipeline_files],
            "hashes": hashes,
        }

    def load(self, entry: str) -> dict[str, Any]:
        self.resource_dir = self._prepare_resource_bundle()
        snapshot = self.validate_resource(entry)

        resource = Resource()
        if not resource.post_bundle(self.resource_dir).wait().succeeded:
            raise RuntimeErrorMessage(f"MaaFramework 加载资源失败：{self.resource_dir}\n请查看 runtime/debug/maafw.log 的解析错误。")
        if not resource.register_custom_action("AIAnalyze", AIAnalyzeAction(self.ai_settings)):
            raise RuntimeErrorMessage("AIAnalyze 自定义动作注册失败")
        if not resource.register_custom_action("FindNextLesson", FindNextLesson()):
            raise RuntimeErrorMessage("课程列表翻页动作注册失败")

        self.resource = resource
        self.tasker = None
        if self.controller is not None:
            self.bind_loaded_resource()
        self.loaded_resource_hashes = dict(snapshot["hashes"])
        snapshot["resource_dir"] = str(self.resource_dir)
        return snapshot

    def bind_loaded_resource(self) -> None:
        if self.resource is None or self.controller is None:
            return
        tasker = Tasker()
        if not tasker.bind(self.resource, self.controller) or not tasker.inited:
            raise RuntimeErrorMessage("资源已读取，但任务执行器绑定失败")
        self.tasker = tasker

    def _prepare_resource_bundle(self) -> Path:
        """Make root-level JSON scripts usable while preserving the source bundle."""
        root_scripts = [
            path for path in self.app_dir.glob("*.json")
            if path.name not in {"settings.json", "tasks.json", "default_pipeline.json"}
        ]
        if not root_scripts:
            return self.source_resource_dir

        staging = self.app_dir / "runtime" / "resource_bundle"
        if staging.exists():
            shutil.rmtree(staging)
        if self.source_resource_dir.is_dir():
            shutil.copytree(self.source_resource_dir, staging)
        else:
            staging.mkdir(parents=True, exist_ok=True)
        pipeline_dir = staging / "pipeline"
        pipeline_dir.mkdir(parents=True, exist_ok=True)
        for script in root_scripts:
            shutil.copy2(script, pipeline_dir / script.name)

        root_images = self.app_dir / "image"
        if root_images.is_dir():
            image_dir = staging / "image"
            image_dir.mkdir(parents=True, exist_ok=True)
            for image in root_images.rglob("*"):
                if image.is_file():
                    target = image_dir / image.relative_to(root_images)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(image, target)
        return staging

    def screenshot(self) -> np.ndarray:
        if self.controller is None or not self.connected:
            raise RuntimeErrorMessage("模拟器尚未连接")
        image = self.controller.post_screencap().wait().get()
        if image is None or image.size == 0:
            raise RuntimeErrorMessage("截图失败，未返回图像")
        return image

    def run_task(self, entry: str) -> Any:
        if self.tasker is None or not self.ready:
            raise RuntimeErrorMessage("资源尚未加载")
        entry = entry.strip()
        if not entry:
            raise RuntimeErrorMessage("请填写 Pipeline 入口名称")
        if self.tasker.running:
            raise RuntimeErrorMessage("已有任务正在运行")

        current = self.validate_resource(entry)
        if self.loaded_resource_hashes is None:
            raise RuntimeErrorMessage("资源尚未完成一致性校验，请重新加载资源")
        if current["hashes"] != self.loaded_resource_hashes:
            raise RuntimeErrorMessage(
                "资源文件在“加载资源”之后发生了变化。\n"
                "为避免运行旧的内存 Pipeline，请先重新点击“加载资源”。"
            )

        return self.tasker.post_task(entry).wait().get()

    def stop(self) -> None:
        if self.tasker is not None and self.tasker.running:
            self.tasker.post_stop().wait()

    def close(self) -> None:
        self.stop()
        self.tasker = None
        self.resource = None
        self.controller = None
        self.loaded_resource_hashes = None

    def _ensure_adb_connection(self) -> None:
        result = subprocess.run(
            [str(self.adb_path), "connect", self.address],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            startupinfo=_hidden_startupinfo(),
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        self.last_adb_connect_result = (
            f"returncode={result.returncode}, stdout={stdout!r}, stderr={stderr!r}"
        )

        # Some ADB builds use a non-zero code even when a later device query succeeds.
        # The authoritative check is _find_device(), but clearly reject unexpected codes.
        if result.returncode not in (0, 1):
            raise RuntimeErrorMessage(f"ADB 连接命令失败：{self.last_adb_connect_result}")
        time.sleep(0.3)

    def _find_device(self):
        devices = Toolkit.find_adb_devices(self.adb_path)
        for device in devices:
            if device.address == self.address:
                return device
        return None
