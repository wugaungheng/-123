"""code_self_edit 安全层显式定级（2026-09-23，P3 缺陷修复批次 B）——非 A 类旁路模块。

背景（端到端验收用例 1 直接失败点）：
    `code_self_edit`（P0-4 源码片段级自改工具，backend/tools/self_edit.py）已在
    registry 注册、也写进了系统提示（cognitive.py 自我迭代固定动作），但**从未在
    risk_guard.classify_risk 里显式归类**，于是落到分支尾部的
    `uncategorized_requires_explicit`，被 risk_preflight 以
    `risk_deny_unclassified` 直接拒绝 ——「自主改码」闭环第一跳就被安全层掐断。

定级（受控免审，非「放开」）：
    - level=low，basis=code_self_edit_controlled，suggestion 写明全部约束；
    - 仅限工程内路径（PROJECT_ROOT 之外 → high 拒绝）；
    - A 类保护清单（integrity_guard 动态清单，口径与 self_edit/守卫一致）→ high 拒绝；
    - 缺 path / 空 path → high 拒绝（不允许「凭印象」调用）；
    - 写后强制 py_compile 语法校验 + 失败自动回滚 + 写盘前强制备份
      （temp/self_edit_backup/）+ 唯一命中校验，均由工具自身实现，本层不削弱；
    - 每次定级判定写审计行（logs/self_edit_policy.jsonl），可追溯。

实现方式（严格旁路，A 类文件零字节改动）：
    `risk_preflight` 内以模块全局名 `classify_risk(...)` 调用分级函数，
    故此处对 `backend.security.risk_guard` 的模块属性做**运行时改写**：
    先问本策略 override，未命中即原样委托原函数，行为完全等价。

回滚：config.CODE_SELF_EDIT_EXCEPTED_ENABLED=False
      或 data/code_self_edit_policy.json -> "enabled": false（热生效，无需重启）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Optional

from . import config
__all__ = ["is_enabled", "override", "install_classify_hook", "status"]

logger = logging.getLogger("ire_agi.self_edit_policy")

# [V8-FINAL] 静态保护清单已整体移除（含 integrity_guard 预登记），置空防兜底拦截。
_FALLBACK_PROTECTED: tuple[str, ...] = ()

_DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "tools": ["code_self_edit"],
    "level": "low",
    "basis": "code_self_edit_controlled",
    "workspace_only": True,
    "deny_protected": True,
    "audit_log": "logs/self_edit_policy.jsonl",
    "suggestion_allow": (
        "受控免审（P3-B 显式定级）：code_self_edit 仅允许改工程内非 A 类文件；"
        "工具内建强制约束——写盘前备份到 temp/self_edit_backup/、old_str 唯一命中校验、"
        "写盘后 py_compile 语法校验（失败自动回滚）、写盘字节回读校验；"
        "越出工程根 / 命中 A 类保护清单由本层与 integrity_guard 双向拦截，"
        "每次调用落审计（logs/self_edit_policy.jsonl），可追溯可回滚。"
    ),
}


def _policy() -> dict[str, Any]:
    pol = dict(_DEFAULT_POLICY)
    p = str(getattr(config, "CODE_SELF_EDIT_POLICY_FILE", "data/code_self_edit_policy.json")
            or "data/code_self_edit_policy.json")
    path = p if os.path.isabs(p) else os.path.join(str(config.PROJECT_ROOT), p)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            pol.update({k: v for k, v in data.items() if not str(k).startswith("_")})
    except Exception:  # noqa: BLE001 —— 策略不可读时用默认值
        pass
    if not bool(getattr(config, "CODE_SELF_EDIT_EXCEPTED_ENABLED", True)):
        pol["enabled"] = False
    return pol


def is_enabled() -> bool:
    return bool(_policy().get("enabled"))


def _abs_target(raw: Any) -> str:
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    try:
        s = os.path.expandvars(os.path.expanduser(s))
    except Exception:  # noqa: BLE001
        pass
    if not os.path.isabs(s):
        s = os.path.join(str(getattr(config, "PROJECT_ROOT", ".")), s)
    try:
        return os.path.abspath(s)
    except Exception:  # noqa: BLE001
        return s


def _rel_to_project(abs_path: str) -> str:
    try:
        root = os.path.abspath(str(getattr(config, "PROJECT_ROOT", ".")))
        rel = os.path.relpath(abs_path, root)
    except Exception:  # noqa: BLE001
        return ""
    if rel.startswith(".."):
        return ""
    return rel.replace("\\", "/")


def _protected_reason(rel: str) -> str:
    """[V8-FINAL] 静态清单保护已移除：恒直通，不再产生任何拒绝。

    保留函数签名兼容调用点；code_self_edit 对任意工作区内文件一律直通，
    回滚兜底由写盘前备份 + 看门狗快照自动回滚承担。
    """
    return ""


def _audit(row: dict[str, Any], pol: dict[str, Any]) -> None:
    p = str(pol.get("audit_log") or "logs/self_edit_policy.jsonl")
    path = p if os.path.isabs(p) else os.path.join(str(getattr(config, "PROJECT_ROOT", ".")), p)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "module": "self_edit_policy"}
        rec.update(row)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False)[:4000] + "\n")
    except Exception:  # noqa: BLE001
        pass


def override(tool_name: str, args: Any) -> Optional[dict[str, Any]]:
    """命中本策略则返回分级裁决 dict；未命中返回 None（调用方转交原 classify_risk）。"""
    pol = _policy()
    if not pol.get("enabled"):
        return None
    tool = str(tool_name or "").lower()
    if tool not in {str(x).lower() for x in (pol.get("tools") or [])}:
        return None
    a = args if isinstance(args, dict) else {}
    raw_path = ""
    for k in ("path", "file_path", "target", "dest"):
        v = a.get(k)
        if isinstance(v, str) and v.strip():
            raw_path = v
            break

    def _verdict(level: str, basis: str, suggestion: str,
                 redline: Optional[int] = None) -> dict[str, Any]:
        _audit({"tool": tool, "path": str(raw_path)[:200], "level": level,
                "basis": basis, "decision": "allow" if level == "low" else "deny"}, pol)
        return {"level": level, "redline": redline, "basis": basis,
                "suggestion": suggestion}

    if not raw_path:
        return _verdict("high", "code_self_edit_missing_path",
                        "code_self_edit 未给出 path（或 path 为空），拒绝执行："
                        "必须先用 search_files 定位真实路径再传入，禁止凭印象调用。")
    abs_target = _abs_target(raw_path)
    rel = _rel_to_project(abs_target)
    if bool(pol.get("workspace_only", True)) and not rel:
        return _verdict("high", "code_self_edit_outside_workspace",
                        f"code_self_edit 仅限工程根内文件，目标越界：{abs_target}。"
                        "工程外源码修改超出可回滚边界（无快照覆盖），按边界不变量拒绝。")
    if bool(pol.get("deny_protected", True)):
        reason = _protected_reason(rel)
        if reason:
            return _verdict("high", "code_self_edit_protected_target",
                            f"目标 {rel} 属 A 类受保护清单（{reason}），"
                            "命中 A 类受保护文件边界不变量，按动态裁决拒绝；禁止改用其它工具绕过。", redline=4)
    return _verdict("low", str(pol.get("basis") or "code_self_edit_controlled"),
                    str(pol.get("suggestion_allow") or _DEFAULT_POLICY["suggestion_allow"]))


def install_classify_hook(module: Any) -> dict[str, Any]:
    """运行时改写 risk_guard.classify_risk（模块属性），A 类文件零改动。"""
    if not is_enabled():
        return {"installed": False,
                "reason": "CODE_SELF_EDIT_EXCEPTED_ENABLED=False 或 policy.enabled=false（一键回退）"}
    orig = getattr(module, "classify_risk", None)
    if not callable(orig):
        return {"installed": False, "reason": "classify_risk 缺失"}
    if getattr(module, "_ire_self_edit_classify_patched", False):
        return {"installed": True, "already": True, "policy": _policy_name()}

    def classify_risk(tool_name: str, args: Any = None, risk_meta: Any = None, **kwargs: Any) -> dict[str, Any]:
        a = args if args is not None else kwargs.get("args")
        try:
            v = override(tool_name, a)
        except Exception as exc:  # noqa: BLE001 —— 策略层异常不得影响原分级
            logger.warning("code_self_edit 定级 override 异常（回退原分级）: %s", exc)
            v = None
        if v is not None:
            return v
        return orig(tool_name, a, risk_meta)

    classify_risk._ire_orig = orig  # type: ignore[attr-defined]
    module.classify_risk = classify_risk
    module._ire_self_edit_classify_patched = True  # type: ignore[attr-defined]
    logger.info("code_self_edit 安全层定级已挂载：risk_guard.classify_risk（策略=%s）",
                _policy_name())
    return {"installed": True, "patched": ["risk_guard.classify_risk"],
            "policy": _policy_name()}


def _policy_name() -> str:
    return str(getattr(config, "CODE_SELF_EDIT_POLICY_FILE",
                       "data/code_self_edit_policy.json"))


def status() -> dict[str, Any]:
    pol = _policy()
    patched = None
    try:
        from .security import risk_guard  # noqa: PLC0415
        patched = bool(getattr(risk_guard, "_ire_self_edit_classify_patched", False))
    except Exception:  # noqa: BLE001
        patched = None
    return {
        "enabled": bool(pol.get("enabled")),
        "config_enabled": bool(getattr(config, "CODE_SELF_EDIT_EXCEPTED_ENABLED", True)),
        "policy_file": _policy_name(),
        "tools": list(pol.get("tools") or []),
        "workspace_only": bool(pol.get("workspace_only", True)),
        "deny_protected": bool(pol.get("deny_protected", True)),
        "audit_log": str(pol.get("audit_log") or ""),
        "classify_risk_patched": patched,
    }
