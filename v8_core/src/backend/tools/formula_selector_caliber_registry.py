# -*- coding: utf-8 -*-
"""架构A R59 落码件 · S3_K4a「读法B」口径登记（旁挂注册表）

性质声明（不得改写）：
  * 本模块是**候选口径层**登记件，只登记"读数口径/联合约束取舍"两条声明（D-1/D-2），
    **不做任何目标级裁定**，禁止被引用为"架构A 已打通"。
  * 默认关：`enabled()` 仅在 config.FORMULA_SELECTOR_CALIBER_REGISTRY_ENABLED 为 True 时返回 True；
    关闭态 `declared_calibers()` 返回空列表 ⇒ 不产生任何读数。
  * **旁挂式落码，零消费方**：本模块不被 formula_selector / gate_hardening 导入，
    因此其存在不改变任何既有判定（开/关都不改）。一键回滚 = 删除本文件。
  * 纯计算：不 import backend.core.entropy / backend.evolution.engine；
    不读写 coupling.jsonl / sc_live.jsonl / law_scores.json / evolution_state.json。
  * D-2 已显式放弃 C4（c 为常数）；任何引用本登记的结论必须同时引用 D-2。
"""

from __future__ import annotations

from typing import Any, Dict, List
__all__ = ["enabled", "declared_calibers", "annotation", "consumer_enabled", "consumer_view"]

REGISTRY_VERSION = "R59"
ENABLED_FLAG = "FORMULA_SELECTOR_CALIBER_REGISTRY_ENABLED"
TARGET = "S3_K4a"

DECLARED: List[Dict[str, str]] = [
    {"id": "D-1", "clause": "读数口径 := 读法B（c(r)=λ/r，随动）",
     "effect_on": "S3_K4a 的 u(r)=c·r/λ 恒等（ε=0）；实现读数改为 c=λ/r"},
    {"id": "D-2", "clause": "联合约束 C4（c 为常数）显式放弃（留痕）",
     "effect_on": "span_c 不再要求 =1，允许 span_c = R = 102.02067183462532"},
]

BOUNDARY = ("候选口径层登记 / 未升格：目标级 state 恒为『不通过』；"
            "禁止表述为架构A已打通；引用本登记必须同时引用 D-2")

EVIDENCE = {
    "C1_可得": True,
    "C2_residual_max_abs": 0.0,
    "C2_tol": 1e-16,
    "C2_pass": True,
    "C4_span_c": 102.02067183462532,
    "C4_pass": False,
    "upload_state_off": "不通过",
    "upload_state_on_hardening": "不通过",
    "r59_evidence": "R59_实跑证据_20261009.json",
}


def _cfg():
    try:
        from backend import config as _c  # 惰性导入，避免 import 期副作用
        return _c
    except Exception:  # noqa: BLE001
        return None


def enabled() -> bool:
    c = _cfg()
    return bool(getattr(c, ENABLED_FLAG, False)) if c is not None else False


def declared_calibers() -> List[Dict[str, str]]:
    """默认关 ⇒ 返回 []（不产生任何读数）。"""
    return [dict(x) for x in DECLARED] if enabled() else []


def annotation(target: str = "") -> Dict[str, Any]:
    """纯注解：把登记内容以只读字段形式附在结果旁，**不修改任何判定字段**。"""
    if not enabled() or (target and target != TARGET):
        return {}
    return {"declared_calibers": declared_calibers(),
            "declared_caliber_scope": "候选口径层",
            "candidate_caliber_only": True,
            "boundary": BOUNDARY,
            "evidence": dict(EVIDENCE)}




# ── R70 · P-2 只读消费端（默认关；消费 ≠ 升格，命中 R70 准入条 1）──────────────
#   语义：R69 只做到「登记可被读取（注解）」；R70 增加「只读消费」——
#         消费端读取 run_selection 的判定字段做**一致性核验**，输出 consumer_verdict。
#   严格边界：不修改任何判定字段；consumer_verdict ∈ {consumed_consistent,
#         consumed_conflict, not_consumed}，属候选口径层自洽性，禁止升格。
CONSUMER_FLAG = "FORMULA_SELECTOR_CALIBER_CONSUMER_ENABLED"


def consumer_enabled() -> bool:
    c = _cfg()
    return bool(getattr(c, CONSUMER_FLAG, False)) if c is not None else False


def _caliber_span_kernel(span: Any) -> Dict[str, Any]:
    """R71（只读、纯计算）：把已登记口径展开为 (span_c, span_u) 核向量。

    D-1（读数口径 := 读法B）：c(r)=λ/r 随动 ⇒ span_c = 实跑 span_x（>1）；
                              u(r)=c·r/λ 恒等 ⇒ span_u = 1。
    D-2（显式放弃 C4）：不再要求 span_c = 1（仅留痕）⇒ 核向量不构成闭合判据。
    边界：本函数只做读数展开，不参与选型、不改判定字段。
    """
    if span is None:
        return {"built": False, "reason": "span_x 缺席（上传层未开启 ⇒ 降级）"}
    _s = float(span)
    return {"built": True,
            "calibers": [
                {"id": "D-1", "span_c": _s, "span_u": 1.0, "follow": bool(_s > 1.0),
                 "requires_span_c_eq_1": False},
                {"id": "D-2", "span_c": _s, "span_u": 1.0, "follow": bool(_s > 1.0),
                 "requires_span_c_eq_1": False, "c4_waived": True}],
            "registry_span_c": float(EVIDENCE["C4_span_c"]),
            "scope": "候选口径层（只读核向量；不参与选型；不升格）"}


def consumer_view(target: str, selector_output: Any) -> Dict[str, Any]:
    """只读消费：核验 D-1（读法B 随动）与 D-2（C4 已放弃）是否与判定字段自洽。

    只读三项检查（不参与选型、不回写判定）：
      V1 登记可得（declared_calibers 非空）
      V2 读法B 随动成立：c(r) 跨程 span_x > 1（随动抽头；若上传层给出则核验）
      V3 C4 已显式放弃：上传层 c_is_constant 不为 True（D-2）
    证据强度：上传层未开启（target_level_criterion 缺席）⇒ 标 degraded（仍为只读消费）。
    """
    if not consumer_enabled() or (target and target != TARGET):
        return {}
    so = selector_output if isinstance(selector_output, dict) else {}
    declared = declared_calibers()
    tl = so.get("target_level_criterion") or {}
    pl = tl.get("probe_layer") or {}
    c_is_const = tl.get("c_is_constant")
    try:
        span = float(pl.get("c_follow_span_x"))
    except Exception:  # noqa: BLE001
        span = None
    checks = {
        "V1_declared_available": bool(declared),
        "V2_reading_B_follow": (span is None) or (span > 1.0),
        "V3_C4_explicitly_dropped": (c_is_const is not True),
    }
    ok = all(checks.values())
    degraded = not bool(tl)
    # ── R71 扩展核验（只读；不进入 checks/consumer_verdict）────────────────────
    _kernel = _caliber_span_kernel(span)
    _c4_up = None
    for _c in (tl.get("criteria") or []):
        if isinstance(_c, dict) and _c.get("cid_label") == "C4":
            _c4_up = _c.get("ok")
    ext_checks = {
        "V4_span_kernel_built": bool(_kernel.get("built")),
        "V5_C4_waiver_matches_upload": (None if (_c4_up is None or not declared)
                                        else bool(_c4_up is False)),
        "V6_registry_span_matches_live": (None if (span is None or not declared)
                                          else bool(abs(float(span)
                                                        - float(EVIDENCE["C4_span_c"]))
                                                    <= 1e-9)),
    }
    _ext_judged = {k: v for k, v in ext_checks.items() if v is not None}
    # R71 修正（v2）：上传层缺席 ⇒ 无核可比，判「降级不适用」，不得误标为冲突。
    if not _kernel.get("built"):
        _ved = "not_applicable_ext"
    elif _ext_judged and all(_ext_judged.values()):
        _ved = "consumed_consistent_ext"
    else:
        _ved = "consumed_conflict_ext"
    return {
        "consumer": "P-2 只读消费端（R70）",
        "consumer_flag": CONSUMER_FLAG,
        "consumed_calibers": [d["id"] for d in declared],
        "checks": checks,
        "consumer_verdict": ("consumed_consistent" if ok else "consumed_conflict"),
        "evidence_strength": ("degraded_no_upload_layer" if degraded else "full"),
        "span_x": span,
        "c_is_constant": c_is_const,
        "read_only": True,
        "scope": "候选口径层（只读核验；不改判定字段；不升格为目标级裁定）",
        "note": ("消费端只读核验 D-1/D-2 与判定字段的自洽性；"
                 "引用 D-1「读数口径 := 读法B」时必须同时引用 D-2「显式放弃 C4-c 常数」；"
                 "禁止据此表述为架构A已打通"),
        # ── R71（准入条 1）：V2 扩展为「多口径 span 核验」（纯只读增量）─────────
        #   语义：原 V2 只核验「span>1（随动成立）」；本扩展把已登记口径展开为
        #         (span_c, span_u) 核向量，并做两项账实一致核验：
        #           V5  D-2（放弃 C4）须与上传层 C4.ok == False 一致；
        #           V6  注册表登记 span_c 须与实跑 span_x 一致（账实一致）。
        #   严格边界：新键**不进入** checks/consumer_verdict（原五项逐位不变），
        #             全部为只读核验，禁止升格。
        "caliber_span_kernel": _caliber_span_kernel(span),
        "extended_checks": ext_checks,
        "consumer_verdict_extended": _ved,
        "extended_scope_note": ("R71 扩展核验（多口径 span 核 + 账实一致）："
                               "只读；判定字段与 R70 五项 checks 逐位不变；"
                               "consumer_verdict_extended 属候选口径层自洽性，不得升格"),
    }
