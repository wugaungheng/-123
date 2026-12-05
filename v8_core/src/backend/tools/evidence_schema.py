# -*- coding: utf-8 -*-
"""统一证据结构 schema 与校验器（evidence_schema）——P2 通用框架化。

将各域证据对齐为统一结构：
    {
      "verification":  str,   # 验证结论：sandbox_passed / selfcheck_passed /
                               #             manual_approved / unit_test_passed
      "checks":        list,  # 校验项列表（非空为强校验，source_code 必填）
      "provenance":    str,   # 来源/沙箱路径（可选）
      "attested_at":   str,   # 见证时间戳 ISO 格式（可选）
      "artifact_hash": str,   # 产物 sha256 hex（可选，如存在必须为 64 位 hex）
    }

对齐域：
- P0 沙箱验证证据（ingest 候选）：verification=sandbox_passed + checks 非空；
- RSI 证据门（self_iteration source_code 部署）：verification=sandbox_passed
  且 checks 非空（不降级，SC_RSI_SOURCE_CODE_EVIDENCE_REQUIRED 默认 True）；
- P1 能力注册证据（DynamicCapabilityRegistry.register meta["evidence"]）；
- P2 插件登记证据（plugins_engine 注册插件时构建并校验）。

validate_evidence() 供 ingest / 部署 / 登记入口统一复用：证据不合格不得进入
部署管线。校验器为纯函数，无副作用，可安全在沙箱/验收脚本中调用。
"""

from __future__ import annotations

import re
from typing import Any
__all__ = ["normalize_evidence", "validate_evidence", "build_evidence"]

# 统一证据结构 schema（字段 -> 说明/约束）
EVIDENCE_SCHEMA: dict[str, dict[str, Any]] = {
    "verification": {
        "type": "str",
        "enum": ("sandbox_passed", "selfcheck_passed",
                 "manual_approved", "unit_test_passed"),
        "required": True,
        "desc": "验证结论标识",
    },
    "checks": {
        "type": "list[str]",
        "required": True,
        "non_empty_for": ("source_code",),
        "desc": "校验项列表（沙箱验证项/自检项/人工核验项）",
    },
    "provenance": {
        "type": "str",
        "required": False,
        "desc": "来源路径/沙箱路径/生成记录",
    },
    "attested_at": {
        "type": "str(ISO8601)",
        "required": False,
        "desc": "见证时间戳",
    },
    "artifact_hash": {
        "type": "str(sha256 hex)",
        "required": False,
        "pattern": r"^[0-9a-fA-F]{64}$",
        "desc": "产物 sha256 摘要（如提供必须合法）",
    },
}

_VERIFICATION_VALUES = EVIDENCE_SCHEMA["verification"]["enum"]
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def normalize_evidence(evidence: Any) -> dict[str, Any]:
    """将证据对象规范化为 dict（非 dict 返回空 dict）。"""
    return dict(evidence) if isinstance(evidence, dict) else {}


def validate_evidence(evidence: Any, mode: str = "generic") -> tuple[bool, str]:
    """统一证据校验器：证据不合格返回 (False, 原因)，合格返回 (True, "ok")。

    mode:
      - "generic"      通用校验：verification 合法 + checks 合法（可为空）。
      - "source_code"  RSI 证据门：verification 必须 sandbox_passed 且 checks
                        非空（与 self_iteration 原判定等价，不降级）。
      - "plugin"       插件登记：同 generic + artifact_hash 若提供必须 sha256。
    """
    ev = normalize_evidence(evidence)

    # 1) verification 必须存在且合法
    v = ev.get("verification")
    if not isinstance(v, str) or v not in _VERIFICATION_VALUES:
        return False, ("verification 缺失或不合法（须为 "
                       + "/".join(_VERIFICATION_VALUES) + "）")

    # 2) checks 必须为 list；source_code 模式要求非空
    checks = ev.get("checks")
    if not isinstance(checks, list):
        return False, "checks 必须为非空列表"
    if mode == "source_code" and not checks:
        return False, "source_code 证据要求 checks 非空（沙箱验证项列表）"
    for c in checks:
        if not isinstance(c, str) or not c.strip():
            return False, "checks 元素必须为非空字符串"

    # 3) source_code 模式：verification 必须 sandbox_passed（证据门不降级）
    if mode == "source_code" and v != "sandbox_passed":
        return False, "source_code 证据要求 verification=sandbox_passed"

    # 4) 可选字段：provenance / attested_at / artifact_hash
    prov = ev.get("provenance")
    if prov is not None and (not isinstance(prov, str) or not prov.strip()):
        return False, "provenance 必须为非空字符串（可省略）"
    att = ev.get("attested_at")
    if att is not None and (not isinstance(att, str) or not att.strip()):
        return False, "attested_at 必须为非空字符串（可省略）"
    ah = ev.get("artifact_hash")
    if ah is not None:
        if not isinstance(ah, str) or not _SHA256_RE.match(ah):
            return False, "artifact_hash 必须为 64 位 sha256 hex（可省略）"

    # 5) 可选强校验（所有模式）：若提供 artifact_hash 同样校验
    if mode == "plugin" and ah is None:
        # 插件登记不强制 hash，但若提供则上面已校验
        pass

    return True, "ok"


def build_evidence(verification: str, checks: list[str],
                   provenance: str = "",
                   attested_at: str = "",
                   artifact_hash: str = "") -> dict[str, Any]:
    """构造统一证据结构（字段缺失自动省略，不产生空键）。"""
    ev: dict[str, Any] = {"verification": verification, "checks": list(checks)}
    if provenance:
        ev["provenance"] = provenance
    if attested_at:
        ev["attested_at"] = attested_at
    if artifact_hash:
        ev["artifact_hash"] = artifact_hash
    return ev
