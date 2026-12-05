# -*- coding: utf-8 -*-
"""
IRE-AGI V8 — P2 改进回流：Workflow 记忆 (Workflow Memory)
=========================================================
把 WGH 每次**成功写回**（P0 new_tool/new_skill、P1 meta_tune、既有代码卫生
补丁 code_fix）自动沉淀为可复用的 workflow 记忆，写入长期记忆库
（memory/evolution/workflow_memory.json），供后续 explore 评分加权与
LLM 提示模板注入参考，避免重复踩坑与重复生成同类提案。

记录结构（单条 workflow 记忆）
------------------------------
    wf_id         : wf_<ts>_<sha8>（唯一）
    ts            : 回流时间（ISO）
    kind          : new_skill | new_tool | meta_tune | code_fix（写回类型）
    target        : 被修改文件的相对路径（backend/tools/xxx.py）
    patch_id      : 写回补丁 id（proposal.patch_id）
    summary       : 补丁内容摘要（old -> new 关键变化）
    detail        : 补充说明（reason / 验证信息，可选）
    basis         : 写回依据（approval_gate_open 等）
    applied       : true（仅成功写回流）
    snapshot_ref  : 写回前快照引用（snapshot_before 结果）
    effect_ref    : 效果反馈引用（如 meta_tune pending 补丁 id；后续评估回填）
    effect        : {delta: null, note: null} 效果评估区（结算后回填）
    source        : wgh_curiosity

CLI 用法
--------
    python -m backend.tools.workflow_memory --list [--kind meta_tune] [--limit 10]
    python -m backend.tools.workflow_memory --export [--out path/to.json]
    python -m backend.tools.workflow_memory --stats
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["load_records", "record_workflow", "update_effect", "kind_bias", "context_hint", "export_records", "stats", "main", "rerank_candidates"]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
WORKFLOW_FILE = _PROJECT_ROOT / "memory" / "evolution" / "workflow_memory.json"

# 写回类型准入集合
KIND_ALIASES = {
    "new_skill": "new_skill", "skill": "new_skill",
    "new_tool": "new_tool", "tool": "new_tool",
    "meta_tune": "meta_tune", "meta": "meta_tune",
    "code_fix": "code_fix", "fix": "code_fix", "patch": "code_fix",
    "code_health": "code_fix",
}

# 评分加权（_curiosity_score 附加系数）
BIAS_SUCCESS_DELTA = 0.05   # 历史同 kind 写回成功且效果 delta>0
BIAS_SUCCESS = 0.02         # 历史同 kind 写回成功（无效果数据）
BIAS_FAIL = -0.05           # 历史同 kind 写回失败 / 回滚


def _now() -> str:
    return datetime.now().isoformat()


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _norm_kind(kind: Any) -> str:
    k = str(kind or "code_fix").strip().lower()
    return KIND_ALIASES.get(k, "code_fix")


def _load_library() -> Dict[str, Any]:
    return _read_json(WORKFLOW_FILE,
                      {"workflow_memories": [], "next_id": 1, "updated_at": None})


def _save_library(lib: Dict[str, Any]) -> None:
    lib["updated_at"] = _now()
    _write_json(WORKFLOW_FILE, lib)


def load_records(kind: Optional[str] = None,
                 target: Optional[str] = None,
                 limit: int = 0) -> List[Dict[str, Any]]:
    """加载回流记忆（可按 kind / target 过滤，limit<=0 返回全部）。"""
    lib = _load_library()
    recs = lib.get("workflow_memories", [])
    if kind:
        k = _norm_kind(kind)
        recs = [r for r in recs if r.get("kind") == k]
    if target:
        t = str(target).replace("\\", "/")
        recs = [r for r in recs if t in str(r.get("target", "")).replace("\\", "/")]
    recs = sorted(recs, key=lambda r: str(r.get("ts") or ""), reverse=True)
    if limit and limit > 0:
        recs = recs[:limit]
    return recs


def record_workflow(kind: str,
                    target: str,
                    patch_id: str,
                    summary: str,
                    *,
                    detail: str = "",
                    basis: str = "approval_gate_open",
                    snapshot_ref: Optional[str] = None,
                    effect_ref: Optional[str] = None,
                    solution_ref: Optional[str] = None,
                    solution_text: str = "",
                    source: str = "wgh_curiosity") -> Dict[str, Any]:
    """成功写回后自动回流：生成一条 workflow 记忆（同 patch_id 幂等）。"""
    lib = _load_library()
    k = _norm_kind(kind)
    target = str(target).replace("\\", "/")
    # 幂等：同一 patch_id 已回流则跳过（避免重复）
    for r in lib.get("workflow_memories", []):
        if r.get("patch_id") == patch_id and r.get("target") == target:
            return {"added": False, "wf_id": r.get("wf_id"), "duplicate_of": r.get("wf_id")}

    ts = _now()
    wf_id = "wf_" + hashlib.sha256(f"{ts}|{k}|{target}|{patch_id}".encode("utf-8")).hexdigest()[:8]
    rec: Dict[str, Any] = {
        "wf_id": wf_id,
        "ts": ts,
        "kind": k,
        "target": target,
        "patch_id": str(patch_id),
        "summary": str(summary),
        "detail": str(detail),
        "basis": str(basis),
        "applied": True,
        "snapshot_ref": snapshot_ref,
        "effect_ref": effect_ref,
        "solution_ref": solution_ref,
        "effect": {"delta": None, "note": None},
        "source": str(source),
    }
    if solution_text:
        rec["solution_text"] = str(solution_text)
    lib.setdefault("workflow_memories", []).append(rec)
    _save_library(lib)
    return {"added": True, "wf_id": wf_id}


def update_effect(wf_id: str, delta: float, note: str = "") -> bool:
    """效果评估回填：把一次回流记忆的 effect.delta 结算（供评分加权使用）。"""
    lib = _load_library()
    for r in lib.get("workflow_memories", []):
        if r.get("wf_id") == wf_id:
            r["effect"] = {"delta": float(delta), "note": str(note),
                           "settled_ts": _now()}
            _save_library(lib)
            return True
    return False


def kind_bias(kinds: List[str]) -> float:
    """按写回类型的历史回流记忆计算探索评分附加系数（[-0.05, +0.05]）。

    规则：任一 kind 命中成功经验 → +bias（有正 delta 用大值，否则小值）；
    命中失败经验 → 负 bias。多 kind 取最大绝对值（不叠加放大）。
    """
    kinds = [_norm_kind(k) for k in kinds]
    if not kinds:
        return 0.0
    recs = load_records()
    hit: List[float] = []
    for r in recs:
        if r.get("kind") not in kinds:
            continue
        eff = r.get("effect") or {}
        delta = eff.get("delta")
        if r.get("applied"):
            if delta is not None and float(delta) > 0:
                hit.append(BIAS_SUCCESS_DELTA)
            elif delta is None:
                hit.append(BIAS_SUCCESS)
            else:
                hit.append(BIAS_FAIL)
        else:
            hit.append(BIAS_FAIL)
    if not hit:
        return 0.0
    # 取绝对值最大者作为整体 bias（不叠加）
    return max(hit, key=abs)


def context_hint(limit: int = 5) -> str:
    """LLM 提示模板注入：最近 N 条成功回流记忆的摘要文本。"""
    recs = load_records(limit=limit)
    if not recs:
        return ""
    lines = []
    for r in recs:
        eff = r.get("effect") or {}
        delta = eff.get("delta")
        eff_txt = f"delta={delta:+.2f}" if delta is not None else "effect=待评估"
        lines.append(
            f"- [{r.get('kind')}] {r.get('target')} {r.get('patch_id')}: "
            f"{r.get('summary')} ({eff_txt})"
        )
    return ("[P2-WORKFLOW-MEMORY] 最近成功写回经验（同类探索请避免重复提案，可复用思路）：\n"
            + "\n".join(lines))


def export_records(out_path: Optional[str] = None,
                   kind: Optional[str] = None) -> Dict[str, Any]:
    """导出回流记忆（--memory-export 查询入口底层）。"""
    recs = load_records(kind=kind)
    payload = {
        "exported_at": _now(),
        "library": str(WORKFLOW_FILE),
        "count": len(recs),
        "workflow_memories": recs,
    }
    if out_path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "count": len(recs), "path": str(p)}
    return {"ok": True, "count": len(recs), "data": payload}


def stats() -> Dict[str, Any]:
    lib = _load_library()
    recs = lib.get("workflow_memories", [])
    by_kind: Dict[str, int] = {}
    for r in recs:
        by_kind[str(r.get("kind"))] = by_kind.get(str(r.get("kind")), 0) + 1
    return {
        "total": len(recs),
        "by_kind": by_kind,
        "library": str(WORKFLOW_FILE),
        "updated_at": lib.get("updated_at"),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Workflow 记忆查询/导出（P2 改进回流）")
    ap.add_argument("--list", action="store_true", help="列出回流记忆")
    ap.add_argument("--kind", default=None, help="按类型过滤（new_skill/new_tool/meta_tune/code_fix）")
    ap.add_argument("--limit", type=int, default=10, help="列表条数上限")
    ap.add_argument("--export", default=None, metavar="OUT_PATH",
                    help="导出全部回流记忆到指定 JSON 文件")
    ap.add_argument("--stats", action="store_true", help="输出统计")
    args = ap.parse_args()

    if args.export:
        r = export_records(out_path=args.export, kind=args.kind)
        print(json.dumps({"ok": r["ok"], "count": r["count"], "path": r["path"]},
                         ensure_ascii=False))
        return 0
    if args.stats:
        print(json.dumps(stats(), ensure_ascii=False))
        return 0
    if args.list:
        recs = load_records(kind=args.kind, limit=args.limit)
        print(json.dumps({"count": len(recs), "workflow_memories": recs},
                         ensure_ascii=False))
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())


# ---------------------------------------------------------------------------
# [P1-4 2026-11-02] 候选重排：信号强度 + 历史相似性加权排序
# （《V8_WGH连接者泛化方案_20261102.md》P1-4；纯确定性，不引外部依赖）
# ---------------------------------------------------------------------------
def _mem_similarity(rel: str, kinds: List[str]) -> float:
    """候选与历史回流记忆的相似度（-0.5..1.0）：路径 token 重合 + kind 命中。

    规则（与 kind_bias 同源语义）：
    - 记忆 target 含候选 rel 或所在目录 token → 路径相似（重合占比）；
    - 记忆 kind ∈ 候选问题类型 → kind 命中；
    - 命中的历史记忆 effect.delta>0（成功经验）→ 加分；delta<=0（失败）→ 减分；
      单条记忆贡献 [-0.5, 1.0]，取命中记忆 top-3 归一求和。
    """
    try:
        recs = load_records()
        if not recs:
            return 0.0
    except Exception:  # noqa: BLE001
        return 0.0
    rel_tokens = {t for t in str(rel).split("/") if t}
    kset = set(kinds)
    scores: List[float] = []
    for r in recs:
        target = str(r.get("target") or "")
        if not target:
            continue
        t_tokens = {t for t in target.split("/") if t}
        inter = len(rel_tokens & t_tokens)
        union = max(1, max(len(rel_tokens), len(t_tokens)))
        path_sim = inter / union if union else 0.0
        kind_hit = r.get("kind") in kset
        if path_sim <= 0 and not kind_hit:
            continue
        eff = r.get("effect") or {}
        delta = eff.get("delta")
        if delta is not None and float(delta) > 0:
            sign = 1.0
        elif delta is not None and float(delta) <= 0:
            sign = -0.5
        elif r.get("applied"):
            sign = 0.3
        else:
            sign = -0.2
        sim = path_sim * 0.6 + (0.4 if kind_hit else 0.0)
        scores.append(sim * sign)
    if not scores:
        return 0.0
    return max(-0.5, min(1.0, sum(sorted(scores, reverse=True)[:3])))


def rerank_candidates(candidates: List[Dict[str, Any]],
                      bias: float = 0.20,
                      signal: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """[P1-4 2026-11-02] 候选重排（信号强度 + 历史相似性加权）。

    - 输入候选应为已按 curiosity_score 降序列表（含 rel / curiosity_score /
      issues[].kind）；
    - 对每个候选计算历史相似性 sim（[-0.5,1.0]），调整分 = 原始分 + sim*bias；
      bias 默认 0.20 与 config.V8_WGH_CAND_RERANK_BIAS 对齐；
    - signal 可选：命中 signal.domain_hint 的候选附定向加分 0.60（与 explore
      内 focus_bias 同语义，双层保险）；
    - 返回重排后的新列表（不改原列表），每项附 rerank_score/rerank_sim/
      rerank_signal；候选数 <2 或异常时返回原列表（逐位兼容）。
    """
    try:
        if not candidates or len(candidates) < 2:
            return candidates
        dh = ""
        signal_add = 0.0
        if signal and isinstance(signal, dict):
            dh = str(signal.get("domain_hint") or "").strip().lower()
            if dh:
                signal_add = 0.60
        scored = []
        for c in candidates:
            rel = str(c.get("rel") or "")
            kinds = [i.get("kind") for i in (c.get("issues") or [])
                     if isinstance(i, dict) and i.get("kind")]
            sim = _mem_similarity(rel, kinds)
            sig_boost = signal_add if (dh and dh in rel.lower()) else 0.0
            base = float(c.get("curiosity_score") or 0.0)
            adj = base + sim * float(bias) + sig_boost
            scored.append((adj, c, sim, sig_boost, base))
        scored.sort(key=lambda x: (-x[0], -x[4]))  # 同分保持原评分降序（稳定）
        return [dict(c, rerank_score=round(adj, 4),
                     rerank_sim=round(sim, 4),
                     rerank_signal=round(sigb, 4))
                for adj, c, sim, sigb, _base in scored]
    except Exception:  # noqa: BLE001
        return candidates
