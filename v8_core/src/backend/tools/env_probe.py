"""env_probe —— 本机环境探测工具（V8「通用环境感知」改造）。

模型可主动调用本工具扫描本机真实环境，输出结构化环境快照：
- 浏览器：Chrome / Edge 安装路径与版本、用户 profile 目录、项目内
  data/deepseek_web_profile（DeepSeek 网页登录态专用 profile）是否存在登录态文件
- CDP 调试端口占用（9222~9232）
- Ollama：服务可达性、本地模型清单（名称/大小）
- 本地监听端口（常用服务端口 + netstat LISTENING 摘要）
- 自动化依赖可用性（playwright / websocket-client / pyautogui / pytesseract /
  pywinauto / PIL / psutil 等）
- 运行时（Python 版本、项目根目录）

快照缓存于模块内存与 data/env_snapshot.json，供 build_system_prompt 动态注入
系统提示词，让模型基于真实环境自主选择工具组合，而非依赖写死的环境说明。

安全约束：只读探测。绝不读取 Cookies / Login Data / Local State 等文件内容，
仅做路径存在性检测，不触碰任何凭据明文。
"""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .registry import BaseTool
__all__ = ["probe_browsers", "probe_ollama", "probe_ports", "probe_deps", "probe_runtime", "probe_environment", "get_cached_snapshot", "format_snapshot", "get_env_snapshot_for_prompt", "EnvProbeTool"]

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = PROJECT_ROOT / "data"
SNAPSHOT_FILE = DATA_DIR / "env_snapshot.json"

# 本机浏览器安装候选路径（Windows）
_BROWSER_CANDIDATES = {
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
}
_PROFILE_ROOTS = {
    "chrome": [os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data")],
    "edge": [os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data")],
}

# 自动化 / 探测相关依赖清单
_DEPS = [
    "requests", "ollama", "playwright", "websocket", "psutil", "pyautogui",
    "pytesseract", "pywinauto", "PIL", "numpy", "pandas", "flask", "pydantic",
    "selenium", "bs4",
]

# 常用本地服务端口（IRE-AGI / Ollama / DeepSeek local_proxy / 浏览器 CDP）
_COMMON_PORTS = [1985, 4000, 11434, 8000, 8001, 3000, 5000, 8080, 9222, 9223, 9224, 9225]

_CACHE: dict[str, Any] = {}
_CACHE_TIME = 0.0


# ---------------------------------------------------------------------------
# 探测原子能力
# ---------------------------------------------------------------------------
def _find_browser_exe(name: str) -> Optional[str]:
    for p in _BROWSER_CANDIDATES.get(name, []):
        if p and Path(p).exists():
            return p
    return None


def _win32_file_version(path: str) -> str:
    """读取 PE 文件版本资源（ctypes 调 version.dll，纯读文件，不启动进程）。"""
    try:
        import ctypes
        from ctypes import wintypes

        size = ctypes.windll.version.GetFileVersionInfoSizeW(path, None)
        if not size:
            return ""
        buf = ctypes.create_string_buffer(size)
        if not ctypes.windll.version.GetFileVersionInfoW(path, 0, size, buf):
            return ""
        ptr = ctypes.c_void_p()
        length = ctypes.c_uint()
        if not ctypes.windll.version.VerQueryValueW(
                buf, "\\", ctypes.byref(ptr), ctypes.byref(length)):
            return ""

        class _FixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        info = ctypes.cast(ptr, ctypes.POINTER(_FixedFileInfo)).contents
        ms, ls = info.dwFileVersionMS, info.dwFileVersionLS
        return "%d.%d.%d.%d" % (ms >> 16, ms & 0xFFFF, ls >> 16, ls & 0xFFFF)
    except Exception:  # noqa: BLE001
        return ""


# 注册表里的版本号兜底（Chrome/Edge 各自写入的 BLBeacon / EdgeUpdate 键）
_REG_VERSION_KEYS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "chrome": (
        ("HKCU", r"Software\Google\Chrome\BLBeacon", "version"),
        ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion"
                 r"\Uninstall\Google Chrome", "DisplayVersion"),
        ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion"
                 r"\Uninstall\Google Chrome", "DisplayVersion"),
    ),
    "edge": (
        ("HKCU", r"Software\Microsoft\Edge\BLBeacon", "version"),
        ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients"
                 r"\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}", "pv"),
        ("HKLM", r"SOFTWARE\Microsoft\EdgeUpdate\Clients"
                 r"\{56EB18F8-B008-4CBD-B6D2-8C97FE7E9062}", "pv"),
    ),
}


def _win32_registry_version(name: str) -> str:
    """从注册表读取浏览器版本（兜底路径，同样不启动进程）。"""
    try:
        import winreg
    except ImportError:
        return ""
    for hive_name, sub_key, value_name in _REG_VERSION_KEYS.get(name or "", ()):
        try:
            hive = getattr(winreg, hive_name)
            with winreg.OpenKey(hive, sub_key) as key:
                value, _ = winreg.QueryValueEx(key, value_name)
            value = str(value).strip()
            if value:
                return value[:80]
        except OSError:
            continue
    return ""


def _browser_version(exe: str, name: str = "") -> str:
    """获取浏览器版本号。

    2026-09-10 修复（Chrome 反复自动弹窗的根因）：Windows 下 Chrome/Edge 属 GUI
    子系统程序，``chrome.exe --version`` 不会把版本打到 stdout，而是**直接拉起一个
    真实浏览器窗口**；且 cognitive 每次重建 system prompt 都会取环境快照
    （max_age=300s），快照过期即重探测 → 反复弹窗扰民。

    因此 Windows 一律走"文件版本资源 → 注册表"两条只读路径，**禁止 spawn 浏览器进程**；
    非 Windows（Linux/macOS）保留 ``--version`` 探测。
    """
    if os.name == "nt":
        version = _win32_file_version(exe) or _win32_registry_version(name)
        if not version:
            return ""
        label = (name or Path(exe).stem).strip()
        return ("%s %s" % (label, version)).strip()[:80]
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (r.stdout or r.stderr or b"").decode("utf-8", errors="replace").strip()[:80]
    except Exception:  # noqa: BLE001
        return ""


def _tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 0.25) -> bool:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        ok = s.connect_ex((host, port)) == 0
        s.close()
        return ok
    except Exception:  # noqa: BLE001
        return False


def probe_browsers() -> dict[str, Any]:
    """探测浏览器安装、profile 与 CDP 端口。不读凭据文件内容。"""
    out: dict[str, Any] = {"installed": {}, "profiles": [], "cdp_ports_open": []}
    for name in ("chrome", "edge"):
        exe = _find_browser_exe(name)
        if exe:
            out["installed"][name] = {"path": exe,
                                      "version": _browser_version(exe, name)}
        prof_list = []
        for root in _PROFILE_ROOTS.get(name, []):
            root_p = Path(root)
            if not root_p.exists():
                continue
            for child in root_p.iterdir():
                if child.is_dir() and (child.name == "Default" or child.name.startswith("Profile")):
                    cookies = child / "Network" / "Cookies"
                    login = child / "Login Data"
                    prof_list.append({
                        "name": child.name,
                        "path": str(child),
                        "has_cookie_store": cookies.exists() or login.exists(),
                    })
        out["profiles"].extend({"browser": name, **p} for p in prof_list)

    # 项目内 DeepSeek 网页专用 profile
    ds = DATA_DIR / "deepseek_web_profile"
    if ds.exists():
        cookies = ds / "Default" / "Network" / "Cookies"
        login = ds / "Default" / "Login Data"
        out["deepseek_web_profile"] = {
            "path": str(ds),
            "exists": True,
            "has_login_state_files": cookies.exists() or login.exists(),
            "note": "仅检测登录态文件存在性，未读取任何凭据内容",
        }
    # CDP 端口占用
    for p in range(9222, 9233):
        if _tcp_open(p, timeout=0.15):
            out["cdp_ports_open"].append(p)
    return out


def probe_ollama() -> dict[str, Any]:
    """探测 Ollama 服务与模型清单。"""
    base = "http://127.0.0.1:11434"
    reachable = _tcp_open(11434, timeout=0.5)
    models: list[dict[str, Any]] = []
    if reachable:
        try:
            import urllib.request
            req = urllib.request.Request(base + "/api/tags", headers={"User-Agent": "ire-agi-envprobe/1.0"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            for m in data.get("models", []):
                size_gb = round((m.get("size") or 0) / 1024**3, 1)
                models.append({"name": m.get("name"), "size_gb": size_gb,
                               "modified": (m.get("modified_at") or "")[:19]})
        except Exception as exc:  # noqa: BLE001
            reachable = False
            return {"reachable": False, "base_url": base, "models": [],
                    "error": f"api/tags 请求失败: {exc}"}
    return {"reachable": reachable, "base_url": base, "port": 11434, "models": models}


def _netstat_listening() -> list[int]:
    """解析 netstat 输出中的本地监听端口（截断 80 个防上下文膨胀）。"""
    try:
        r = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                           timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        text = (r.stdout or r.stderr or b"").decode("utf-8", errors="replace")
        ports: list[int] = []
        for line in text.splitlines():
            if "LISTENING" not in line:
                continue
            parts = line.split()
            if len(parts) >= 2:
                addr = parts[1]
                if ":" in addr:
                    try:
                        port = int(addr.rsplit(":", 1)[1])
                        if port not in ports:
                            ports.append(port)
                    except ValueError:
                        continue
        return sorted(ports)[:80]
    except Exception:  # noqa: BLE001
        return []


def probe_ports() -> dict[str, Any]:
    """探测本地监听端口：常用服务端口 + netstat 摘要。"""
    common = {p: _tcp_open(p, timeout=0.3) for p in _COMMON_PORTS}
    listening = _netstat_listening()
    return {
        "common_ports": {str(k): v for k, v in common.items()},
        "listening_ports": listening,
        "note": "netstat 摘要最多 80 个端口，仅用于环境感知",
    }


def probe_deps() -> dict[str, Any]:
    return {name: importlib.util.find_spec(name) is not None for name in _DEPS}


def probe_runtime() -> dict[str, Any]:
    return {
        "python": sys.version.split()[0],
        "executable": sys.executable,
        "project_root": str(PROJECT_ROOT),
        "platform": sys.platform,
    }


# ---------------------------------------------------------------------------
# 快照组装 / 缓存 / 格式化
# ---------------------------------------------------------------------------
def probe_environment(refresh: bool = False, scopes: Optional[list[str]] = None) -> dict[str, Any]:
    """执行一次环境探测，返回结构化快照（并缓存）。"""
    global _CACHE, _CACHE_TIME
    if not refresh and _CACHE and (time.time() - _CACHE_TIME < 60):
        return _CACHE
    if not scopes:
        scopes = ["browsers", "ollama", "ports", "deps", "runtime"]
    snap: dict[str, Any] = {"probed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    if "browsers" in scopes:
        snap["browser"] = probe_browsers()
    if "ollama" in scopes:
        snap["ollama"] = probe_ollama()
    if "ports" in scopes:
        snap["ports"] = probe_ports()
    if "deps" in scopes:
        snap["deps"] = probe_deps()
    if "runtime" in scopes:
        snap["runtime"] = probe_runtime()
    # 持久化到项目 data 目录（供 build_system_prompt 读缓存）
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_FILE.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    _CACHE, _CACHE_TIME = snap, time.time()
    return snap


def get_cached_snapshot(max_age: float = 300.0) -> Optional[dict[str, Any]]:
    """返回缓存快照（内存 60s / 文件 max_age 内）。无则 None。"""
    global _CACHE, _CACHE_TIME
    if _CACHE and (time.time() - _CACHE_TIME < 60):
        return _CACHE
    try:
        if SNAPSHOT_FILE.exists() and (time.time() - SNAPSHOT_FILE.stat().st_mtime) < max_age:
            data = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8"))
            _CACHE, _CACHE_TIME = data, time.time()
            return data
    except Exception:  # noqa: BLE001
        return None
    return None


def format_snapshot(snap: dict[str, Any], max_chars: int = 4000) -> str:
    """将快照格式化为注入提示词的可读文本（自动截断防上下文膨胀）。"""
    if not snap:
        return ""
    lines: list[str] = []
    lines.append(f"快照时间: {snap.get('probed_at', '?')}")

    br = snap.get("browser") or {}
    inst = br.get("installed") or {}
    if inst:
        for name in ("chrome", "edge"):
            if name in inst:
                lines.append(f"浏览器[{name}]: 已安装 {inst[name].get('path')}"
                             + (f" ({inst[name].get('version')})" if inst[name].get("version") else ""))
    else:
        lines.append("浏览器[chrome/edge]: 未安装或未探测到")
    ds = br.get("deepseek_web_profile") or {}
    if ds.get("exists"):
        login_note = "含登录态文件（未读内容）" if ds.get("has_login_state_files") else "未发现登录态文件"
        lines.append(f"DeepSeek 网页专用 profile: {ds.get('path')} | {login_note}")
    profs = br.get("profiles") or []
    if profs:
        lines.append("用户浏览器 profiles: " + "; ".join(
            f"{p.get('browser')}/{p.get('name')}" for p in profs[:6]))
    cdp = br.get("cdp_ports_open") or []
    lines.append("CDP 调试端口(开放): " + (", ".join(map(str, cdp)) if cdp else "无"))

    ol = snap.get("ollama") or {}
    if ol.get("reachable"):
        names = [m.get("name") for m in ol.get("models", [])]
        lines.append(f"Ollama: 可达 {ol.get('base_url')} | 本地模型: "
                     + (", ".join(names) if names else "（暂无模型）"))
    else:
        lines.append("Ollama: 服务不可达（如需要本地大模型请先启动 ollama serve）")

    pt = snap.get("ports") or {}
    listening = pt.get("listening_ports") or []
    if listening:
        lines.append("本地监听端口: " + ", ".join(map(str, listening[:40])))
    common = pt.get("common_ports") or {}
    if common:
        open_common = [k for k, v in common.items() if v]
        if open_common:
            lines.append("常用服务端口(开放): " + ", ".join(open_common))

    dp = snap.get("deps") or {}
    ok_deps = [k for k, v in dp.items() if v]
    miss_deps = [k for k, v in dp.items() if not v]
    lines.append("自动化依赖可用: " + (", ".join(ok_deps) if ok_deps else "（无）"))
    if miss_deps:
        lines.append("自动化依赖缺失: " + ", ".join(miss_deps))

    rt = snap.get("runtime") or {}
    if rt:
        lines.append(f"运行时: Python {rt.get('python')} | 项目根 {rt.get('project_root')}")

    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n...(快照截断)"
    return text


def get_env_snapshot_for_prompt(max_age: float = 300.0, max_chars: int = 4000) -> str:
    """供 build_system_prompt 调用的动态环境注入（读缓存，不阻塞主链路）。"""
    header = "【本机真实环境快照（env_probe 动态探测，可调用 env_probe 工具刷新与查看完整版）】"
    try:
        snap = get_cached_snapshot(max_age=max_age)
        if snap is None:
            snap = probe_environment(scopes=["browsers", "ollama", "ports", "deps", "runtime"])
        body = format_snapshot(snap, max_chars=max_chars)
        if not body:
            return ""
        return header + "\n" + body
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# BaseTool 包装
# ---------------------------------------------------------------------------
class EnvProbeTool(BaseTool):
    """环境探测：扫描本机浏览器/profile、Ollama 模型、监听端口、自动化依赖，输出结构化环境快照。"""

    name = "env_probe"
    description = (
        "探测本机真实环境并输出结构化快照，用于模型自主熟悉环境与选择工具组合。"
        "scope 可选: all(默认)/browser/ollama/ports/deps/runtime；refresh=true 强制重新探测而非读缓存。"
        "探测浏览器(Chrome/Edge)安装与用户 profile、DeepSeek 网页登录态专用 profile 存在性、"
        "CDP 端口、Ollama 模型清单、本地监听端口、playwright/pyautogui/websocket 等自动化依赖可用性。"
        "只读操作，不读取任何凭据文件内容。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "scope": {"type": "string", "description": "all/browser/ollama/ports/deps/runtime，默认 all"},
            "refresh": {"type": "boolean", "description": "true 强制重新探测，false 读 60s 内缓存"}
        },
        "required": []
    }

    def run(self, scope: str = "all", refresh: bool = False, **kwargs) -> dict:
        if scope not in ("all", "browser", "ollama", "ports", "deps", "runtime"):
            return {"success": False, "result": f"未知 scope: {scope}（可选 all/browser/ollama/ports/deps/runtime）"}
        scopes = ["browsers", "ollama", "ports", "deps", "runtime"] if scope == "all" else [scope]
        try:
            snap = probe_environment(refresh=bool(refresh), scopes=scopes)
            text = format_snapshot(snap)
            return {"success": True, "scope": scope, "result": text, "snapshot": snap,
                    "cache_file": str(SNAPSHOT_FILE)}
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "result": f"env_probe 执行失败: {exc}"}
