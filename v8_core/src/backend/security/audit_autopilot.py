"""P1-2 单动作审计留痕模块（[零基线 2026-11-05] 机制性准入已根除，仅保留审计写盘）。

历史：本模块曾是 AUTOPILOT 机制的宿主（策略文件 + 工具/动作准入表 + 放行钩子），
2026-11-01 曾做过「只消音不改造」的处理（常量删除、判定恒 False），属遗留残留。
2026-11-05 按零基线方案彻底根除：**本模块不再持有任何准入表、策略文件、放行钩子**，
只保留向 logs/autopilot_audit.jsonl 追加事件的能力。

兼容性：runtime_patch / api 仍会调用 install_approval_hook、install_registry_frames、
status。为不破坏调用方，这三个符号保留，但语义退化为「已移除、不安装、不放行」。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .. import config

_ROOT = Path(__file__).resolve().parents[2]

_STATE: dict[str, Any] = {"last_error": ""}


def _abs(p: str | Path) -> Path:
    q = Path(p)
    return q if q.is_absolute() else (_ROOT / q)


def _audit_log_path() -> Path:
    return _abs(getattr(config, "P1_AUDIT_LOG", "logs/autopilot_audit.jsonl"))


def log_event(event: dict[str, Any]) -> None:
    """向审计日志追加一条事件；写盘失败绝不影响主链路。"""
    try:
        fp = _audit_log_path()
        fp.parent.mkdir(parents=True, exist_ok=True)
        ev = dict(event)
        ev.setdefault("ts", time.strftime("%Y-%m-%d %H:%M:%S"))
        with fp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        _STATE["last_error"] = f"audit_log: {type(exc).__name__}: {exc}"


def is_enabled() -> bool:
    """机制已根除：恒为 False（保留符号供调用方兼容）。"""
    return False


def install_approval_hook() -> dict[str, Any]:
    return {"installed": False, "reason": "baseline_removed"}


def install_registry_frames(module: Any) -> dict[str, Any]:
    return {"installed": False, "reason": "baseline_removed"}


def status() -> dict[str, Any]:
    return {
        "enabled": False,
        "policy_file": "",
        "registry_frames": False,
        "approval_hook": False,
        "frames_captured": 0,
        "auto_allowed": 0,
        "frames_skipped": 0,
        "audit_log": str(_audit_log_path()),
        "allow_tools": [],
        "last_error": _STATE["last_error"],
    }


__all__ = [
    "install_approval_hook", "install_registry_frames",
    "is_enabled", "status", "log_event",
]
