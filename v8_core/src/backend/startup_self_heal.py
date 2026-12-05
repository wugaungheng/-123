# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 P1-4 · 启动自愈（Ollama 后端探测 + 自拉起）。

背景：历史日志多次出现启动时 Ollama 服务未就绪，导致启动后首批工具
批量失败。本模块供启动入口（start.py / desktop_gui.py 主启动流程）调用：

  1. 探测 Ollama 服务可达性（只读 GET /api/tags，短超时，
     与 server._probe_ollama 同源思路）；
  2. 不可达且为 Ollama 后端时尝试自拉起（Windows: ollama serve /
     ollama app.exe），带超时与有限重试轮询等待就绪；
  3. 仍不可达则返回明确告警提示，调用方仅告警、绝不中断启动。

自愈仅针对 Ollama 后端路径：
  - config.LLM_BACKEND != "ollama"（如 llamacpp 本地 GGUF 降级）-> 直接跳过；
  - GUI 已把后端持久化为远程 API（llm_backend_choice.json = api）-> 跳过；
  - config.STARTUP_SELF_HEAL_ENABLED = False -> 跳过（可配置总开关）。

设计约束：探测只读、无写副作用；不修改 config 端口绑定与既有行为；
失败只告警（print + logging），不影响 GUI/服务的正常启动。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
__all__ = ["probe_ollama", "backend_skip_reason", "ensure_ollama_ready"]

try:
    from backend import config
except Exception:  # noqa: BLE001
    config = None

logger = logging.getLogger("ire_agi.startup_self_heal")

# Windows 下不弹黑窗的创建标志（非 Windows 平台忽略）
_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _cfg(name: str, default):
    """从 config 读取配置，缺失用默认值（config 未就绪时也可用）。"""
    if config is None:
        return default
    return getattr(config, name, default)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------
def probe_ollama(base_url: str | None = None, timeout: float | None = None) -> bool:
    """只读探测 Ollama 服务可达性：GET {base}/api/tags 短超时，不加载模型。"""
    base = (base_url or _cfg("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
            ).rstrip("/")
    tmo = timeout if timeout is not None else _cfg(
        "STARTUP_SELF_HEAL_PROBE_TIMEOUT", 2.0)
    try:
        req = urllib.request.Request(base + "/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=float(tmo)) as resp:
            return resp.status == 200
    except Exception:  # noqa: BLE001
        return False


def backend_skip_reason() -> str | None:
    """返回应跳过自愈的原因；None 表示需要执行自愈（即 Ollama 后端）。"""
    if not bool(_cfg("STARTUP_SELF_HEAL_ENABLED", True)):
        return "启动自愈总开关已关闭 (STARTUP_SELF_HEAL_ENABLED=False)"
    if (config is not None
            and str(getattr(config, "LLM_BACKEND", "ollama")).lower() != "ollama"):
        return "非 Ollama 后端 (LLM_BACKEND=%s)，自愈仅针对 Ollama 路径" % (
            getattr(config, "LLM_BACKEND", "?"))
    # GUI 持久化的运行期后端选择：api -> 本轮不拉起 Ollama
    choice = _read_saved_backend_choice()
    if choice == "api":
        return "GUI 已持久化切换为远程 API 后端，跳过 Ollama 自愈"
    return None


def _read_saved_backend_choice() -> str:
    """读取 data/llm_backend_choice.json 的运行期后端选择（缺失/异常按 local）。"""
    try:
        if config is None:
            return "local"
        f = getattr(config, "BACKEND_CHOICE_FILE", None)
        if f is None or not os.path.exists(str(f)):
            return "local"
        import json
        with open(str(f), "r", encoding="utf-8") as fh:
            return str(json.load(fh).get("backend", "local") or "local")
    except Exception:  # noqa: BLE001
        return "local"


# ---------------------------------------------------------------------------
# 自拉起（Windows）
# ---------------------------------------------------------------------------
def _find_ollama_cmd() -> list[str] | None:
    """定位 ollama 启动命令（Windows）。优先 PATH，其次常见安装目录。"""
    exe = shutil.which("ollama")
    if exe:
        return [exe, "serve"]
    candidates = [
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama app.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
        os.path.expandvars(r"%ProgramFiles%\Ollama\ollama app.exe"),
        os.path.expandvars(r"%ProgramFiles%\Ollama\ollama.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Ollama\ollama.exe"),
    ]
    for p in candidates:
        if os.path.exists(p):
            return [p]  # app.exe 自带 serve 行为，无需追加参数
    return None


def _spawn_ollama() -> bool:
    """无窗口拉起 Ollama serve 子进程；成功返回 True（仅记录，不阻塞）。"""
    cmd = _find_ollama_cmd()
    if not cmd:
        logger.warning("startup self-heal: ollama 可执行文件未找到，无法自拉起")
        return False
    try:
        kwargs = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = _CREATE_NO_WINDOW
        # start_new_session / 不等待：serve 为守护进程，由调用方轮询就绪
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **kwargs)
        logger.info("startup self-heal: 已拉起 ollama 进程 (%s)", " ".join(cmd))
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("startup self-heal: 拉起 ollama 失败: %r", exc)
        return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def ensure_ollama_ready(
    max_wait: float | None = None,
    interval: float | None = None,
    on_status=None,
) -> dict:
    """启动自愈主流程。

    返回 dict：{status, message, attempts, backend}
      status:
        - "ok"      探测即就绪（无需自愈动作）
        - "healed"  拉起后轮询恢复就绪
        - "warning" 拉起失败/超时仍未就绪（调用方应明确告警，但不中断启动）
        - "skipped" 非 Ollama 后端 / 开关关闭（跳过原因见 message）
    仅告警不抛异常：任何内部异常都收敛为 warning 的返回。
    """
    reason = backend_skip_reason()
    if reason:
        return {"status": "skipped", "message": "跳过启动自愈：" + reason,
                "attempts": 0, "backend": _active_backend_name()}

    base = _cfg("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    mw = max_wait if max_wait is not None else float(
        _cfg("STARTUP_SELF_HEAL_MAX_WAIT", 25.0))
    iv = interval if interval is not None else float(
        _cfg("STARTUP_SELF_HEAL_RETRY_INTERVAL", 3.0))

    if on_status:
        on_status("探测 Ollama 服务 (%s)..." % base)

    # 第一轮：直接探测；就绪则无需任何动作
    if probe_ollama(base):
        msg = "Ollama 服务已就绪 (%s)，无需自愈动作" % base
        if on_status:
            on_status(msg)
        logger.info("startup self-heal: %s", msg)
        return {"status": "ok", "message": msg, "attempts": 0,
                "backend": _active_backend_name()}

    # 第二轮：尝试自拉起 + 有限重试等待就绪
    logger.warning("startup self-heal: Ollama 服务不可达 (%s)，尝试自拉起", base)
    if not _spawn_ollama():
        msg = ("Ollama 服务不可达 (%s)，且无法自动拉起（未找到 ollama）。"
               "启动继续，但工具调用可能批量失败，请手动启动 Ollama 后重试。"
               % base)
        if on_status:
            on_status(msg)
        logger.warning("startup self-heal: %s", msg)
        return {"status": "warning", "message": msg, "attempts": 0,
                "backend": _active_backend_name()}

    attempts = 0
    deadline = time.monotonic() + mw
    while time.monotonic() < deadline:
        attempts += 1
        if probe_ollama(base):
            msg = ("Ollama 服务已自愈恢复 (%s)，已拉起并等待就绪"
                   "（第 %d 次探测成功）" % (base, attempts))
            if on_status:
                on_status(msg)
            logger.info("startup self-heal: %s", msg)
            return {"status": "healed", "message": msg, "attempts": attempts,
                    "backend": _active_backend_name()}
        if on_status:
            on_status("Ollama 尚未就绪（第 %d 次探测，%.1fs 内重试）"
                      % (attempts, iv))
        time.sleep(iv)

    msg = ("Ollama 服务已尝试自拉起但 %.0fs 内仍未就绪 (%s)。"
           "启动继续（仅告警），但此期间工具调用可能批量失败，"
           "请检查 Ollama 进程/端口后重试。" % (mw, base))
    if on_status:
        on_status(msg)
    logger.warning("startup self-heal: %s", msg)
    return {"status": "warning", "message": msg, "attempts": attempts,
            "backend": _active_backend_name()}


def _active_backend_name() -> str:
    """返回当前生效的后端名（ollama / llamacpp / api），供日志回显。"""
    if config is None:
        return "unknown"
    choice = None
    try:
        choice = getattr(config, "LLM_BACKEND", "ollama")
    except Exception:  # noqa: BLE001
        choice = "ollama"
    try:
        saved = _read_saved_backend_choice()
        if saved == "api":
            return "api"
    except Exception:  # noqa: BLE001
        pass
    return str(choice or "ollama")
