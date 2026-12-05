"""外置策略加载 + 桌面动作审批定级统一（P0-④）。

设计约束（对齐《IRE-AGI_V8_丝滑自主操作电脑_目标实施方案.md》）：
- 只新增文件 + 运行时挂载，绝不改 A 类保护清单源码（含 backend/core/cognitive.py）；
- 策略外置在 data/*.json，按 mtime 热加载，改文件即生效、无需重启 GUI；
- 任何异常一律静默回退"原行为"，策略层故障不得阻断主链路。

审批定级统一（P0-④）要解决的问题：
    同一物理动作（点一下鼠标 / 敲一段字 / 截一张图）在不同工具上定级不一致 ——
    `desktop_control` / `gui_automation` / `computer_use` 已按 action 细粒度分级
    （只读与常规交互免审直通），而 `keyboard` / `mouse` / `screenshot` 仍按"工具名"
    落 _HIGH_TOOLS，被一处放行一处拦截。

本模块不改 approval_gate 源码，而是运行时把 classify 包一层：对
unified_tools（默认 keyboard / mouse / screenshot）先把工具参数归一成
"桌面动作语义"，复用 approval_gate 自己的 _desktop_action_risk 取同一档位，
从而保证"同动作 → 同档位"，且不新增第二份风险表。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from typing import Any, Callable, Optional

from . import config
__all__ = ["project_root", "load_json", "policy", "normalize_desktop_action", "install_desktop_policy", "status"]

logger = logging.getLogger("ire_agi.runtime.policy")

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, dict]] = {}
_POLICY_DIR = "data"

# 安装痕迹（幂等 + 供实测/报告读取）
_ORIG: dict[str, Any] = {}
_INSTALLED = False
_INSTALL_INFO: dict[str, Any] = {}

_DEFAULT_DESKTOP_POLICY: dict[str, Any] = {
    "enabled": True,
    "unified_tools": ["keyboard", "mouse", "screenshot"],
    "unchanged_tools": ["desktop_control", "gui_automation", "computer_use",
                        "automation", "voice_command"],
    "action_risk": {},
    "unknown_action_risk": "medium",
}

_RISK_LEVELS = ("low", "medium", "high")


# ---------------------------------------------------------------------------
# 通用：工程根 + JSON 策略热加载
# ---------------------------------------------------------------------------
def project_root() -> str:
    return str(getattr(config, "PROJECT_ROOT", "") or os.getcwd())


def load_json(rel_path: str, default: Optional[dict] = None) -> dict:
    """按 mtime 热加载工程根下的 JSON；读取/解析失败返回 default（不回抛）。"""
    base = default if isinstance(default, dict) else {}
    rel = str(rel_path or "").replace("\\", "/").strip()
    if not rel:
        return base
    path = rel if os.path.isabs(rel) else os.path.join(project_root(), rel)
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return base
    with _LOCK:
        hit = _CACHE.get(path)
        if hit and hit[0] == mtime:
            return hit[1]
        data: dict = base
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except Exception as exc:  # noqa: BLE001
            logger.warning("策略文件读取失败，回退默认：%s（%s）", path, exc)
        _CACHE[path] = (mtime, data)
        return data


def policy(name: str) -> dict:
    """读取 data/<name> 策略文件（热加载）。"""
    return load_json(f"{_POLICY_DIR}/{name}", {})




# ---------------------------------------------------------------------------
# P0-④：桌面/输入类工具审批定级统一
# ---------------------------------------------------------------------------
def _merge(default: dict, override: Any) -> dict:
    out = dict(default)
    if isinstance(override, dict):
        for key, val in override.items():
            out[key] = val
    return out


def _desktop_policy() -> dict:
    return _merge(_DEFAULT_DESKTOP_POLICY, policy("desktop_policy_ext.json"))


def _first_str(args: dict, *keys: str) -> str:
    for key in keys:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, (list, tuple)) and val:
            return "+".join(str(x) for x in val)
    return ""


def normalize_desktop_action(tool: str, arguments: Any) -> Optional[dict]:
    """把工具参数归一成 desktop_control 可识别的 action 语义。

    返回 None 表示该工具不参与归一（保持原分级）。
    """
    args = arguments if isinstance(arguments, dict) else {}
    tool = str(tool or "").lower()
    act = _first_str(args, "action", "do", "op").lower()
    act = act.replace("-", "_").replace(" ", "")
    if tool == "screenshot":
        return {"action": "screenshot"}
    if tool == "mouse":
        # 无显式 action 的鼠标调用按"点击"处理（与 desktop_control.click 同档）
        return {"action": act or "click", "target": _first_str(args, "target", "path", "file")}
    if tool == "keyboard":
        combo = _first_str(args, "keys", "hotkey", "combo", "shortcut", "key")
        text = _first_str(args, "text", "string", "content", "value")
        if combo:
            return {"action": "hotkey", "keys": combo}
        if text:
            return {"action": "type", "text": text}
        if act:
            return {"action": act}
        return {"action": "__unresolved__"}
    return None


def _unified_desktop_risk(tool: str, arguments: Any, pol: dict,
                          orig_action_risk: Callable) -> Optional[dict]:
    norm = normalize_desktop_action(tool, arguments)
    if norm is None:
        return None
    act = str(norm.get("action") or "")
    if act == "__unresolved__":
        lvl = str(pol.get("unknown_action_risk") or "medium").lower()
        if lvl not in _RISK_LEVELS:
            lvl = "medium"
        return {
            "risk": lvl, "tool": tool, "classified": True, "unified": True,
            "reason": (f"[审批归一] {tool} 未给出可判定的动作/文本/组合键内容，"
                       f"与 desktop_control 未知动作同档（{lvl}，保守确认）"),
        }
    override = (pol.get("action_risk") or {}).get(act)
    if isinstance(override, str) and override.lower() in _RISK_LEVELS:
        return {
            "risk": override.lower(), "tool": tool, "classified": True, "unified": True,
            "reason": (f"[审批归一] {tool}:{act} 命中外置策略表 "
                       f"data/desktop_policy_ext.json.action_risk -> {override.lower()}"),
        }
    try:
        base = orig_action_risk("desktop_control", norm)
    except Exception as exc:  # noqa: BLE001
        logger.debug("桌面动作基础分级失败（%s），回退原分级", exc)
        return None
    if not isinstance(base, dict):
        return None
    level = str(base.get("risk") or "medium").lower()
    return {
        "risk": level, "tool": tool, "classified": True, "unified": True,
        "reason": f"[审批归一] {tool}:{act} 与 desktop_control 同动作同档：{base.get('reason')}",
    }


def _rebind_aliases(old_obj: Any, new_obj: Any, attr: str) -> list:
    """把 `from ... import <attr>` 产生的模块级别名重绑到新实现。

    approval_gate.classify 被多个模块以 `from .approval_gate import classify`
    方式引用；只改 approval_gate 模块属性无法覆盖这些别名，会留下"一处放行一处拦截"。
    """
    hits: list[str] = []
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod_name.startswith("backend.policy_loader"):
            continue
        try:
            cur = getattr(mod, attr, None)
        except Exception:  # noqa: BLE001
            continue
        if cur is old_obj:
            try:
                setattr(mod, attr, new_obj)
                hits.append(mod_name)
            except Exception:  # noqa: BLE001
                continue
    return hits


def install_desktop_policy(force: bool = False) -> dict:
    """挂载审批定级统一（幂等）。返回安装结果，供实测与报告读取。"""
    global _INSTALLED, _INSTALL_INFO
    with _LOCK:
        if not bool(getattr(config, "DESKTOP_POLICY_UNIFY_ENABLED", True)):
            return {"installed": False,
                    "reason": "config.DESKTOP_POLICY_UNIFY_ENABLED=False（一键回退原行为）"}
        pol = _desktop_policy()
        if not bool(pol.get("enabled", True)):
            return {"installed": False, "reason": "data/desktop_policy_ext.json enabled=false"}
        if _INSTALLED and not force:
            return dict(_INSTALL_INFO)
        try:
            from .security import approval_gate as ag
        except Exception as exc:  # noqa: BLE001
            return {"installed": False, "reason": f"approval_gate 导入失败：{exc}"}

        orig_classify = _ORIG.get("classify") or ag.classify
        orig_action_risk = _ORIG.get("_desktop_action_risk") or ag._desktop_action_risk
        _ORIG["classify"] = orig_classify
        _ORIG["_desktop_action_risk"] = orig_action_risk

        unified = {str(t).lower() for t in (pol.get("unified_tools") or [])}
        unchanged = {str(t).lower() for t in (pol.get("unchanged_tools") or [])}

        def classify_unified(action: Any) -> dict:
            res = orig_classify(action)
            try:
                if not isinstance(res, dict) or res.get("risk") == "critical":
                    return res
                act = action if isinstance(action, dict) else {}
                tool = str(act.get("tool") or "").lower()
                if tool not in unified or tool in unchanged:
                    return res
                unified_res = _unified_desktop_risk(
                    tool, act.get("arguments"), _desktop_policy(), orig_action_risk)
                return unified_res or res
            except Exception as exc:  # noqa: BLE001
                logger.debug("审批归一异常，回退原分级：%s", exc)
                return res

        ag.classify = classify_unified
        rebound = _rebind_aliases(orig_classify, classify_unified, "classify")
        _INSTALLED = True
        _INSTALL_INFO = {
            "installed": True,
            "unified_tools": sorted(unified),
            "unchanged_tools": sorted(unchanged),
            "rebound_modules": rebound,
            "policy_file": os.path.join(project_root(), _POLICY_DIR, "desktop_policy_ext.json"),
        }
        logger.info("审批定级统一已挂载：%s", _INSTALL_INFO)
        return dict(_INSTALL_INFO)


def status() -> dict:
    return {"installed": _INSTALLED, "info": dict(_INSTALL_INFO),
            "cache_entries": len(_CACHE)}
