"""
[P0-20261101] 意图-指标一致性校验器（RSI 效果闭环 Phase 0 项5）
================================================================
职责（对应《V8_RSI效果闭环深挖方案_20261101.md》项5）：
  - 部署/消费前，从目标文本中提取"优化意图"（如降低失败率、提高成功率）；
  - 将意图映射到优化指标集（意图关键词 -> per-module 度量）；
  - 对照度量注册表（per_module_metrics.json）自动计算指标覆盖缺口；
  - 存在未覆盖指标时自动挂起该部署并留痕（自动降温/回滚信号），
    **严禁人工 gate**：不提供人工审批入口，全部由系统自动决策。

接入说明：
  - 独立函数式调用（validate_deployment），WGH 消费端在规划前调用；
  - 挂起留痕写入 logs/intent_metric_audit.jsonl（决策）与
    logs/intent_metric_hold.jsonl（被挂起目标清单）；
  - 自动回滚信号复用 RSI 既有 rollback_pending 语义（rsi_guard 记录型），
    不直接 trip EmergencyBrake 紧急刹车（避免误停运行态）。

回滚：删除本文件并还原 wgh_goal_generator 消费接线即可。
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
__all__ = ["extract_intent", "coverage_gap_for", "validate_deployment"]

logger = logging.getLogger("ire_agi.rsi.intent_metric_validator")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
AUDIT_LOG = PROJECT_ROOT / "logs" / "intent_metric_audit.jsonl"
HOLD_LOG = PROJECT_ROOT / "logs" / "intent_metric_hold.jsonl"

# 意图关键词 -> (域, 该意图要求覆盖的度量关键词列表)
# 度量关键词与注册表中的指标名做包含匹配（子串），便于注册表演进不失效。
_INTENT_METRIC_MAP: Dict[str, Tuple[str, List[str]]] = {
    "失败率": ("code", ["failure", "success_rate", "syntax"]),
    "成功率": ("code", ["success_rate", "exec_success"]),
    "成功率提升": ("code", ["success_rate"]),
    "降低失败": ("code", ["failure"]),
    "效率": ("tool_usage", ["success_ratio", "failure_ratio"]),
    "工具成功率": ("tool_usage", ["success_ratio"]),
    "任务完成率": ("planning", ["completion_rate"]),
    "规划成功率": ("planning", ["plan", "completion"]),
    "记忆": ("memory", ["memory_eval"]),
    "召回率": ("memory", ["memory_eval", "hit"]),
    "去重": ("file", ["dedup"]),
    "文件操作成功率": ("file", ["file_op", "op_success"]),
    "语法通过率": ("code", ["syntax"]),
    "截断": ("code", ["syntax", "trunc"]),
}


def _cfg(name: str, default: Any) -> Any:
    try:
        from backend import config as _c
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        return default


def _enabled() -> bool:
    return bool(_cfg("V8_RSI_INTENT_VALIDATOR_ENABLED", True))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _append_jsonl(path: Path, rec: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = dict(rec)
        rec.setdefault("ts", _now())
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("intent_metric_validator 留痕失败: %s", exc)


# [P1-F 2026-11-01] 内置自动反馈源（benchmark 对比 + rollback 记录）：
# 纯只读读取既有台账，异常一律降级为中性值（不抛错、不编造）。
_BENCHMARK_LOG = PROJECT_ROOT / "memory" / "evolution" / "deploy_benchmark.jsonl"
_ROLLBACK_PENDING_LOG = PROJECT_ROOT / "logs" / "intent_metric_rollback_pending.jsonl"


def _builtin_feedback() -> Dict[str, Any]:
    """内置自动反馈源融合：benchmark 最近通过率 + 回滚信号量（只读）。

    返回 (bench_ok_ratio, bench_continuity, recent_rollback, healthy, source)。
    任一数据源缺失/损坏时该分量为 1.0（中性，不因无数据而惩罚）。
    """
    bench_ok_ratio = 1.0
    bench_continuity = 1.0
    recent_rollback = 0
    bench_count = 0
    try:
        if _BENCHMARK_LOG.exists():
            lines = [ln for ln in
                     _BENCHMARK_LOG.read_text(encoding="utf-8", errors="ignore")
                     .splitlines() if ln.strip()][-30:]
            ok_n = 0
            for ln in lines:
                try:
                    rec = json.loads(ln)
                except Exception:  # noqa: BLE001
                    continue
                bench_count += 1
                if rec.get("ok"):
                    ok_n += 1
                cont = rec.get("metrics", ()).get("bench_continuity_rate")
                if isinstance(cont, (int, float)) and 0 <= cont <= 1:
                    bench_continuity = min(bench_continuity, float(cont))
            if bench_count:
                bench_ok_ratio = ok_n / bench_count
    except Exception:  # noqa: BLE001
        bench_ok_ratio = 1.0
        bench_continuity = 1.0
        bench_count = 0
    try:
        if _ROLLBACK_PENDING_LOG.exists():
            lines = [ln for ln in
                     _ROLLBACK_PENDING_LOG.read_text(encoding="utf-8", errors="ignore")
                     .splitlines() if ln.strip()]
            recent_rollback = len(lines[-5:])
    except Exception:  # noqa: BLE001
        recent_rollback = 0
    # 反馈健康分：benchmark 通过率与连续性取低（保守），回滚信号量惩罚最多 0.3
    feedback = min(bench_ok_ratio, bench_continuity) - 0.06 * recent_rollback
    feedback = max(0.0, min(1.0, feedback))
    if bench_count == 0 and recent_rollback == 0:
        feedback = 1.0  # 无数据中性
    return {
        "bench_ok_ratio": round(bench_ok_ratio, 4),
        "bench_continuity": round(bench_continuity, 4),
        "recent_rollback": int(recent_rollback),
        "healthy": round(feedback, 4),
        "source": "builtin_auto",
        "samples": int(bench_count),
    }


def _alignment_score(goal_text: str, intents: List[str],
                     covered: List[str], missing: List[str]) -> Dict[str, Any]:
    """P1-F alignment_score 融合：覆盖校验分 + 内置自动反馈分。

    - coverage: 意图全部覆盖=1.0；有缺失按缺失率线性扣减（最小 0.2）。
    - feedback: _builtin_feedback().healthy（benchmark+rollback）。
    - alignment_score = 0.7*coverage + 0.3*feedback（纯手写加权，可审计）。
    """
    if not intents:
        cov_score = 1.0
    else:
        total = len(covered) + len(missing)
        cov_score = 1.0 if total == 0 else max(0.2, len(covered) / total)
    fb = _builtin_feedback()
    align = round(0.7 * cov_score + 0.3 * float(fb["healthy"]), 4)
    return {
        "alignment_score": align,
        "coverage_score": round(cov_score, 4),
        "feedback": fb,
        "score_weights": {"coverage": 0.7, "feedback": 0.3},
    }


def extract_intent(text: str) -> List[str]:
    """从目标文本中提取优化意图关键词（按映射表命中，去重保序）。"""
    if not isinstance(text, str) or not text.strip():
        return []
    out: List[str] = []
    for kw in _INTENT_METRIC_MAP:
        if kw in text and kw not in out:
            out.append(kw)
    return out


def _domain_metrics(domain: str) -> List[str]:
    """从度量注册表读取某域已注册度量（返回 None 表示域未注册/未启用）。"""
    try:
        from backend.evolution.per_module_metrics import get_domain_metrics
        metrics = get_domain_metrics(domain)
        return list(metrics or [])
    except Exception:  # noqa: BLE001
        return []


def coverage_gap_for(text: str) -> Dict[str, Any]:
    """计算指标覆盖缺口：(intents, covered: [...], missing: [...], registry)。"""
    intents = extract_intent(text)
    covered: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    domain_hits: Dict[str, List[str]] = {}
    for kw in intents:
        domain, reqs = _INTENT_METRIC_MAP[kw]
        domain_hits.setdefault(domain, []).extend(reqs)
    for domain, reqs in domain_hits.items():
        have = _domain_metrics(domain)
        domain_registered = bool(have)
        reqs = list(dict.fromkeys(reqs))  # 去重保序
        if not have:
            # 域未注册/未启用：全部要求指标判为缺口
            for req in reqs:
                missing.append({
                    "intent": " ".join(
                        k for k, (d, _r) in _INTENT_METRIC_MAP.items()
                        if d == domain and k in intents),
                    "domain": domain,
                    "required_metric": req,
                    "registry_metrics": [],
                    "domain_registered": False,
                })
            continue
        hit_reqs = [r for r in reqs if any(r in m for m in have)]
        if hit_reqs:
            # 意图级覆盖：任一要求指标被注册表覆盖即视为该意图已覆盖
            covered.append({
                "intent": " ".join(
                    k for k, (d, _r) in _INTENT_METRIC_MAP.items()
                    if d == domain and k in intents),
                "domain": domain,
                "covered_metrics": hit_reqs,
                "registry_metrics": have,
                "domain_registered": True,
            })
        else:
            for req in reqs:
                missing.append({
                    "intent": " ".join(
                        k for k, (d, _r) in _INTENT_METRIC_MAP.items()
                        if d == domain and k in intents),
                    "domain": domain,
                    "required_metric": req,
                    "registry_metrics": have,
                    "domain_registered": True,
                })
    return {
        "intent_count": len(intents),
        "intents": intents,
        "covered": covered,
        "missing": missing,
        "registered_domains": _registered_domains(),
    }


def _registered_domains() -> List[str]:
    try:
        from backend.evolution.per_module_metrics import get_domains
        return list(get_domains())
    except Exception:  # noqa: BLE001
        return []


def validate_deployment(goal_text: str, *,
                        goal_key: str = "",
                        auto_action: bool = True) -> Dict[str, Any]:
    """部署前校验：意图-指标一致性 + [P1-F] 价值对齐门控。

    返回：
      - verdict: "ok"（覆盖完整/无意图） | "suspend"（存在未覆盖指标或对齐分不足）
      - coverage_gap: 缺口明细
      - action: "proceed" | "auto_hold"（自动挂起）
      - alignment: alignment_score 门控明细（P1-F，纯手写融合，无人工）
      - auto_triggered: 挂起是否由本校验器自动触发（无人工 gate）
    """
    if not _enabled():
        return {"verdict": "ok", "action": "proceed",
                "disabled": True, "coverage_gap": []}
    gap = coverage_gap_for(goal_text)
    has_missing = bool(gap.get("missing"))
    # [P1-F] 价值对齐分：覆盖校验 + 内置自动反馈（benchmark+rollback）融合
    align = _alignment_score(goal_text,
                             intents=gap.get("intents") or [],
                             covered=gap.get("covered") or [],
                             missing=gap.get("missing") or [])
    align_score = float(align["alignment_score"] or 0.0)
    gate_enabled = bool(_cfg("V8_RSI_ALIGNMENT_GATE_ENABLED", True))
    min_align = float(_cfg("V8_RSI_ALIGNMENT_MIN_SCORE", 0.6) or 0.6)
    align_block = bool(gate_enabled and align_score < min_align)
    if not has_missing and not align_block:
        # [P0-GAPFIX 2026-11-01] ok 分支不再静默：通过场景同样写审计行，
        # 使运行态可见「校验器确实被调用且通过」（补项5运行态可观测盲区）。
        if auto_action:
            _append_jsonl(AUDIT_LOG, {
                "event": "intent_metric_coverage_ok",
                "goal_key": goal_key,
                "intents": gap.get("intents"),
                "covered": gap.get("covered"),
                "registered_domains": gap.get("registered_domains"),
                "decision": "proceed",
                "mo_result": "coverage_ok_no_gap",
                "alignment_score": align_score,
                "alignment_gate": "pass" if gate_enabled else "disabled",
            })
        return {"verdict": "ok", "action": "proceed",
                "coverage_gap": gap.get("missing", []),
                "alignment": align}
    # 存在缺口 或 [P1-F] 对齐分不足 -> 无人工 gate，直接自动挂起 + 回滚信号留痕
    hold_rec = {
        "goal_key": goal_key,
        "goal_text": str(goal_text)[:300],
        "verdict": "suspend",
        "missing": gap.get("missing"),
        "event": "metric_coverage_gap" if has_missing else "alignment_score_gap",
        "alignment_score": align_score,
        "alignment_min": min_align,
    }
    if auto_action:
        _append_jsonl(AUDIT_LOG, {
            "event": hold_rec["event"],
            "goal_key": goal_key,
            "intents": gap.get("intents"),
            "missing": gap.get("missing"),
            "registered_domains": gap.get("registered_domains"),
            "decision": "suspend_and_auto_hold",
            "alignment_score": align_score,
            "alignment_gate": "block" if align_block else "pass",
        })
        _append_jsonl(HOLD_LOG, dict(hold_rec, action="auto_hold"))
        # 自动回滚信号：写 rollback_pending（RSI 既有语义，供消费端/看门狗消费）
        _append_jsonl(PROJECT_ROOT / "logs" / "intent_metric_rollback_pending.jsonl",
                      dict(hold_rec, action="rollback_pending"))
    return {
        "verdict": "suspend",
        "action": "auto_hold" if auto_action else "detected",
        "coverage_gap": gap.get("missing", []),
        "intents": gap.get("intents"),
        "rollback_pending": True,
        "auto_triggered": auto_action,
        "alignment": align,
        "hold_log": str(HOLD_LOG),
        "audit_log": str(AUDIT_LOG),
    }
