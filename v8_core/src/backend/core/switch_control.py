"""双开关运行期热生效通道（P1 修复，2026-09-25；2026-11-06 收敛）。

背景（缺陷复现）：H2/H3 两个高风险开关
``SC_THEORY2_PROMPT_ENABLED`` / ``INFO_EQ_CAPABILITY_ENABLED``
只作为 ``backend/config.py`` 的模块常量存在，
消费方（``backend/core/cognitive.py`` 等）在运行时以
``getattr(config, "X", False)`` 读取；但工程内**没有任何运行期修改入口**。
于是"全开态下发"（改源码常量 / 外部写文件）在已启动的进程里永远不生效：
状态回报持续 ``enabled=false`` / ``basis=switch_off``，门控日志无新增，
表现为"配置热切换未落地"。

[2026-11-06 收敛] 原第三键 ``SC_LIVE_DECISION_ENABLED`` 及其
``SC_LIVE_DECISION_DEGRADE`` 档位已彻底下线：行为档位改由 S_c 熵值直装，
不设可热切换的人工档。本通道现只管理剩余两个开关位。

本模块提供受控热切换通道，三条硬约束保证不放宽安全护栏：
1. 允许清单：只允许改写三个 ``*_ENABLED`` 开关，其余参数一律保持默认值；
2. 显式确认：必须 ``confirm=True`` 才写入，避免误触与隐式变更；
3. 审计：每次改写追加 ``memory/evolution/switch_apply.jsonl``（含 before/after）。

写入即 ``setattr(backend.config, key, value)``，下一步读取（下一回合的
getattr）立即生效；设置回 ``False`` 立即回到默认关闭态，无进程残留。
"""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any

from .. import config
__all__ = ["live_values", "status", "apply"]

#: 允许热切换的键允许清单（仅三个开关位；门控/降级/阈值参数不开放，保持默认）
SWITCH_KEYS: tuple[str, ...] = (
    # [DEGRADE_OUT_20261106] 欠项 2：SC_LIVE_DECISION_ENABLED 已下线——
    # 它值恒为 True 却不对应任何活跃账本（sc_decision.jsonl 自 2026-10-02 停更），
    # 属"开关为真即宣称通过"的假态，不再提供热切换入口。
    "SC_THEORY2_PROMPT_ENABLED",
    "INFO_EQ_CAPABILITY_ENABLED",
)

_DEFAULT_LOG = "memory/evolution/switch_apply.jsonl"
_LOCK = threading.Lock()


def _log_path() -> str:
    rel = str(getattr(config, "SWITCH_APPLY_LOG", "") or _DEFAULT_LOG)
    root = str(getattr(config, "PROJECT_ROOT", "") or ".")
    return rel if os.path.isabs(rel) else os.path.join(root, rel)


def live_values() -> dict[str, Any]:
    """读取**当前进程内**的真实开关值（非源码文件值）。"""
    out: dict[str, Any] = {}
    for key in SWITCH_KEYS:
        try:
            out[key] = bool(getattr(config, key, False))
        except Exception:  # noqa: BLE001
            out[key] = None
    return out


def status() -> dict[str, Any]:
    return {
        "admit_set": list(SWITCH_KEYS),
        "live": live_values(),
        "config_file": str(getattr(config, "__file__", "")),
        "log": _log_path(),
    }


def apply(switches: dict[str, Any], *, confirm: bool = False,
          actor: str = "api") -> dict[str, Any]:
    """受控热切换：允许清单校验 + 显式确认 + 审计留痕；返回 before/after。"""
    if not confirm:
        return {"ok": False, "error": "缺少 confirm=true：热切换需显式确认后再写入",
                "admit_set": list(SWITCH_KEYS)}
    if not isinstance(switches, dict) or not switches:
        return {"ok": False, "error": "switches 必须是非空对象",
                "admit_set": list(SWITCH_KEYS)}
    unknown = [str(k) for k in switches if str(k) not in SWITCH_KEYS]
    if unknown:
        return {"ok": False, "error": f"清单外键被拒绝（未写入任何值）: {unknown}",
                "admit_set": list(SWITCH_KEYS)}
    bad = [str(k) for k, v in switches.items() if not isinstance(v, bool)]
    if bad:
        return {"ok": False, "error": f"开关值必须为布尔型: {bad}",
                "admit_set": list(SWITCH_KEYS)}

    ts = time.strftime("%Y-%m-%dT%H:%M:%S")
    with _LOCK:
        before = live_values()
        for key, val in switches.items():
            setattr(config, str(key), bool(val))
        after = live_values()
        rec: dict[str, Any] = {
            "ts": ts, "actor": str(actor or "api"),
            "applied": {str(k): bool(v) for k, v in switches.items()},
            "before": before, "after": after,
        }
        log_err = ""
        try:
            path = _log_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:
            log_err = f"{type(exc).__name__}: {exc}"
    out: dict[str, Any] = {"ok": True, "ts": ts, "before": before, "after": after,
                           "applied": sorted(str(k) for k in switches),
                           "admit_set": list(SWITCH_KEYS), "log": _log_path()}
    if log_err:
        out["log_warning"] = log_err
    return out
