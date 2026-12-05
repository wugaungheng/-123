# -*- coding: utf-8 -*-
"""
[P3-CROSS-SESSION-LADDER] 跨会话自我演化：能力阶梯（L1~L4）与启动注入。

设计目标：V8 的进化成果跨会话累积，新会话/GUI 启动时自动加载历史
成功写回清单与能力清单（新增技能 / 元学习参数 / 回流记忆），并注入
演化上下文，使新会话的 WGH/RSI 探索站在历史成果上继续，而不是从零开始。

能力阶梯分级：
  L1 代码卫生（code hygiene）    : code_fix 类写回（duplicate_import / foldable_const / bom_marker 等）
  L2 能力扩展（capability）      : new_tool / new_skill 写回（scripts_manifest 能力清单 + 回流记忆）
  L3 元学习（meta learning）     : meta_tune 参数写回（meta_tune pending/history + 回流记忆）
  L4 跨会话（cross-session）     : 已启用启动注入且能读取到 L1~L3 沉淀（本次 P3 落地后达成）

数据源（只读聚合，不修改源文件）：
  memory/evolution/evolution_state.json   —— 全局进化状态（stage/cycles/success_rate）
  memory/evolution/workflow_memory.json   —— P2 回流记忆（写回详情/效应）
  data/wgh_curiosity_state.json           —— WGH 探索状态（recent/stats/meta_tune）
  sandbox/v8_code_sandbox/scripts_manifest.json —— 能力清单（new_skill/new_tool 注册）

自持状态：
  memory/evolution/ladder_state.json      —— 阶梯进度/成功率/最近进展/启动注入记录
"""
from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["compute_ladder", "bootstrap_context", "boot_injection", "record_progress", "render_ladder_report", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEM_DIR = PROJECT_ROOT / "memory" / "evolution"
LADDER_STATE_FILE = MEM_DIR / "ladder_state.json"

EVOLUTION_STATE_FILE = MEM_DIR / "evolution_state.json"
WORKFLOW_MEMORY_FILE = MEM_DIR / "workflow_memory.json"
WGH_STATE_FILE = PROJECT_ROOT / "data" / "wgh_curiosity_state.json"
SCRIPTS_MANIFEST_FILE = PROJECT_ROOT / "sandbox" / "v8_code_sandbox" / "scripts_manifest.json"

# 能力阶梯定义（L1 代码卫生 → L2 能力扩展 → L3 元学习 → L4 跨会话）
LADDER_LEVELS = [
    {"level": 1, "key": "code_hygiene", "name": "L1 代码卫生",
     "desc": "code_fix 类写回（duplicate_import/foldable_const/bom_marker 等），保证代码质量基线"},
    {"level": 2, "key": "capability", "name": "L2 能力扩展",
     "desc": "new_tool / new_skill 能力注册写回（scripts_manifest 能力清单），扩展可用工具面"},
    {"level": 3, "key": "meta_learning", "name": "L3 元学习",
     "desc": "meta_tune 参数写回（评分权重/冷却/策略），自我调参提升探索效率"},
    {"level": 4, "key": "cross_session", "name": "L4 跨会话",
     "desc": "启动注入启用：新会话/GUI 自动加载 L1~L3 沉淀并注入演化上下文"},
]

# 卫生类写回 kind（非能力扩展 / 非元学习 / 非演示的常规 code_fix）
CODE_FIX_KINDS = {
    "code_fix", "duplicate_import", "foldable_const", "bom_marker", "block",
    "unused_import", "broad_except", "empty_except", "unused_var",
    "dead_branch", "todo_marker", "no_module_docstring",
}
CAPABILITY_KINDS = {"new_tool", "new_skill"}
META_TUNE_KINDS = {"meta_tune"}
# 演示类不计入成功率
DEMO_KINDS = {"demo_kind"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _default_ladder_state() -> Dict[str, Any]:
    return {
        "schema": "ire-agi-v8.ladder_state.v1",
        "levels": {lv["key"]: {
            "reached": False, "attempts": 0, "successes": 0,
            "success_rate": None, "last_success": None, "progress": []}
            for lv in LADDER_LEVELS},
        "current_level": 0,
        "current_level_key": None,
        "boots": [],
        "updated_at": _now(),
    }


def _load_ladder_state() -> Dict[str, Any]:
    st = _default_ladder_state()
    data = _read_json(LADDER_STATE_FILE)
    if data and isinstance(data.get("levels"), dict):
        for k, v in data["levels"].items():
            if k in st["levels"] and isinstance(v, dict):
                st["levels"][k].update(v)
        for f in ("current_level", "current_level_key", "boots", "updated_at"):
            if f in data:
                st[f] = data[f]
    return st


def _save_ladder_state(st: Dict[str, Any]) -> None:
    LADDER_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    LADDER_STATE_FILE.write_text(
        json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_sources() -> Dict[str, Any]:
    """只读聚合 4 类持久化进化状态。"""
    evo = _read_json(EVOLUTION_STATE_FILE)
    wfm = _read_json(WORKFLOW_MEMORY_FILE)
    wgh = _read_json(WGH_STATE_FILE)
    man = _read_json(SCRIPTS_MANIFEST_FILE)
    return {
        "evolution_state": evo,
        "workflow_memory": wfm.get("workflow_memories", []),
        "wgh_state": wgh,
        "scripts_manifest": man.get("scripts", []),
    }


def _kind_of(rec: Dict[str, Any]) -> str:
    return str(rec.get("kind") or "code_fix").replace("-", "_")


def _level_key_of_kind(kind: str) -> Optional[str]:
    k = kind.replace("-", "_")
    if k in CODE_FIX_KINDS:
        return "code_hygiene"
    if k in CAPABILITY_KINDS:
        return "capability"
    if k in META_TUNE_KINDS:
        return "meta_learning"
    return None


def compute_ladder(sources: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """依据 4 类持久化计算当前能力阶梯：各级达成 / 成功率 / 最近进展。"""
    src = sources or _load_sources()
    wgh = src.get("wgh_state", {})
    wfm = src.get("workflow_memory", [])
    man = src.get("scripts_manifest", [])
    evo = src.get("evolution_state", {})

    # 各阶梯：attempts / successes / last_success / progress
    levels: Dict[str, Dict[str, Any]] = {
        lv["key"]: {"attempts": 0, "successes": 0, "last_success": None,
                    "progress": []} for lv in LADDER_LEVELS}

    # —— 来源1：WGH recent（每轮成败）——
    recent = wgh.get("recent", [])
    for rec in recent:
        kind = _kind_of(rec)
        lk = _level_key_of_kind(kind)
        if not lk or kind in DEMO_KINDS:
            continue
        levels[lk]["attempts"] += 1
        if rec.get("ok"):
            levels[lk]["successes"] += 1
            ts = str(rec.get("ts") or "")
            if ts and ts > str(levels[lk]["last_success"] or ""):
                levels[lk]["last_success"] = ts
        levels[lk]["progress"].append({
            "ts": str(rec.get("ts") or ""), "kind": kind,
            "target": str(rec.get("target") or ""), "ok": bool(rec.get("ok")),
            "trigger": str(rec.get("trigger") or "")})

    # —— 来源2：workflow_memory（回流记忆，逐条计入）——
    for rec in wfm:
        kind = _kind_of(rec)
        lk = _level_key_of_kind(kind)
        if not lk:
            continue
        applied = bool(rec.get("applied"))
        levels[lk]["attempts"] += 1
        if applied:
            levels[lk]["successes"] += 1
            ts = str(rec.get("ts") or "")
            if ts and ts > str(levels[lk]["last_success"] or ""):
                levels[lk]["last_success"] = ts
        levels[lk]["progress"].append({
            "ts": str(rec.get("ts") or ""), "kind": kind,
            "target": str(rec.get("target") or ""), "ok": applied,
            "patch_id": str(rec.get("patch_id") or "")})

    # —— 来源3：scripts_manifest（能力清单 new_skill/new_tool）——
    for sc in man:
        kind = str(sc.get("kind") or "")
        if kind not in CAPABILITY_KINDS:
            continue
        levels["capability"]["attempts"] += 1
        levels["capability"]["successes"] += 1
        ts = str(sc.get("added_at") or "")
        if ts and ts > str(levels["capability"]["last_success"] or ""):
            levels["capability"]["last_success"] = ts
        levels["capability"]["progress"].append({
            "ts": ts, "kind": kind, "target": str(sc.get("path") or ""),
            "ok": True, "name": str(sc.get("name") or "")})

    # —— 来源4：meta_tune 参数（wgh_state.meta_tune）——
    mt = wgh.get("meta_tune", {}) or {}
    if isinstance(mt, dict):
        for key in ("history", "pending"):
            item = mt.get(key)
            if isinstance(item, dict):
                levels["meta_learning"]["attempts"] += 1
                applied = bool(item.get("params_after"))
                if applied:
                    levels["meta_learning"]["successes"] += 1
                    ts = str(item.get("ts") or "")
                    if ts and ts > str(levels["meta_learning"]["last_success"] or ""):
                        levels["meta_learning"]["last_success"] = ts
                    levels["meta_learning"]["progress"].append({
                        "ts": ts, "kind": "meta_tune",
                        "target": str(item.get("patch_id") or ""), "ok": True,
                        "params_version": item.get("params_version")})
        for h in (mt.get("history") if isinstance(mt.get("history"), list) else []):
            if not isinstance(h, dict):
                continue
            levels["meta_learning"]["attempts"] += 1
            ok = bool(h.get("ok") or h.get("applied"))
            if ok:
                levels["meta_learning"]["successes"] += 1
            levels["meta_learning"]["progress"].append({
                "ts": str(h.get("ts") or ""), "kind": "meta_tune",
                "target": str(h.get("patch_id") or ""), "ok": ok})

    # 全局兜底：wgh stats（explore/exploit 总体成功率计入 L1 卫生基线）
    stats = wgh.get("stats", {}) or {}
    total_att = int(stats.get("explore_attempts", 0) or 0) + int(stats.get("exploit_attempts", 0) or 0)
    total_ok = int(stats.get("explore_success", 0) or 0) + int(stats.get("exploit_success", 0) or 0)
    if total_att and levels["code_hygiene"]["attempts"] == 0:
        levels["code_hygiene"]["attempts"] = total_att
        levels["code_hygiene"]["successes"] = total_ok

    # 汇总 ladder 结构（含成功率与最近进展）
    ladder = []
    reached_level = 0
    reached_key = None
    for lv in LADDER_LEVELS:
        info = levels[lv["key"]]
        att, ok_n = info["attempts"], info["successes"]
        rate = round(ok_n / att, 3) if att else None
        last = info["last_success"]
        recent = sorted(
            [p for p in info["progress"] if p.get("ts")],
            key=lambda p: str(p["ts"]), reverse=True)[:3]
        # 达成判定：至少 1 次成功写回
        reached = ok_n >= 1
        if reached:
            reached_level = lv["level"]
            reached_key = lv["key"]
        ladder.append({
            "level": lv["level"], "key": lv["key"], "name": lv["name"],
            "desc": lv["desc"], "reached": reached,
            "attempts": att, "successes": ok_n, "success_rate": rate,
            "last_success": last, "recent_progress": recent,
        })
    # L4 额外判定：仅当 L1~L3 均已达成（继承有内容可注入）
    l4 = ladder[-1]
    # L4 尝试/成功 = 历史启动注入（boots）次数，仅当 L1~L3 全达成时计入
    _lst = _read_json(LADDER_STATE_FILE)
    boots = _lst.get("boots", []) if isinstance(_lst, dict) else []
    if boots and all(x["reached"] for x in ladder[:3]):
        l4["reached"] = True
        l4["attempts"] = len(boots)
        l4["successes"] = len(boots)
        l4["success_rate"] = 1.0
        l4["last_success"] = str(boots[-1].get("ts") or "")
        l4["recent_progress"] = [{
            "ts": str(b.get("ts") or ""), "kind": "session_boot",
            "target": str(b.get("trigger") or ""), "ok": True,
            "current_level": b.get("current_level"),
            "current_level_key": str(b.get("current_level_key") or "")}
            for b in boots[-3:]]
    if l4["reached"]:
        lower_ok = all(x["reached"] for x in ladder[:3])
        if not lower_ok:
            l4["reached"] = False
            reached_level = 3
            reached_key = "meta_learning"
        else:
            reached_level = 4
            reached_key = "cross_session"

    return {
        "computed_at": _now(),
        "current_level": reached_level,
        "current_level_key": reached_key,
        "sources": {
            "evolution_state": str(EVOLUTION_STATE_FILE),
            "workflow_memory": str(WORKFLOW_MEMORY_FILE),
            "wgh_state": str(WGH_STATE_FILE),
            "scripts_manifest": str(SCRIPTS_MANIFEST_FILE),
        },
        "global": {
            "stage": evo.get("stage"), "total_cycles": evo.get("total_cycles"),
            "success_rate": evo.get("success_rate"),
            "last_deploy": evo.get("last_deploy"),
        },
        "ladder": ladder,
    }


def _capability_inventory(src: Dict[str, Any]) -> List[Dict[str, str]]:
    """能力清单：scripts_manifest 中 kind=new_skill/new_tool 的注册项。"""
    out = []
    for sc in src.get("scripts_manifest", []):
        kind = str(sc.get("kind") or "")
        if kind in CAPABILITY_KINDS:
            out.append({
                "name": str(sc.get("name") or ""),
                "path": str(sc.get("path") or ""),
                "kind": kind, "added_at": str(sc.get("added_at") or "")})
    return out


def _meta_params_summary(src: Dict[str, Any]) -> Dict[str, Any]:
    """元学习参数摘要：当前生效的 score_weights / 冷却 / 策略版本。

    优先取 wgh_state.meta_tune.pending.params_after（最新调参快照）；
    若状态已重置，则从回流记忆（workflow_memory kind=meta_tune）取最近
    一次写回证据（detail/summary），保证启动注入仍能看到已生效的调参记录。
    """
    mt = (src.get("wgh_state", {}) or {}).get("meta_tune", {}) or {}
    if not isinstance(mt, dict):
        mt = {}
    pending = mt.get("pending")
    if isinstance(pending, dict) and pending.get("params_after"):
        p = pending["params_after"]
        return {
            "params_version": p.get("params_version"),
            "score_weights": p.get("score_weights"),
            "entropy_weight": p.get("entropy_weight"),
            "cooldown_shrink": p.get("cooldown_shrink"),
            "cooldown_grow": p.get("cooldown_grow"),
            "mode_switch": p.get("mode_switch"),
            "patch_id": pending.get("patch_id"),
            "ts": pending.get("ts"),
        }
    # 回退：从回流记忆提取最近一次 meta_tune 写回
    for rec in sorted(src.get("workflow_memory", []),
                      key=lambda r: str(r.get("ts") or ""), reverse=True):
        if str(rec.get("kind") or "").replace("-", "_") == "meta_tune":
            return {
                "params_version": None,
                "score_weights": None,
                "detail": str(rec.get("detail") or rec.get("summary") or ""),
                "patch_id": rec.get("patch_id"),
                "ts": rec.get("ts"),
                "source": "workflow_memory",
            }
    return {}


def bootstrap_context(sources: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """生成演化上下文（注入文本）：能力阶梯 + 能力清单 + 元学习参数 + 回流记忆。"""
    src = sources or _load_sources()
    ladder = compute_ladder(src)

    caps = _capability_inventory(src)
    wfm = src.get("workflow_memory", [])
    meta_sum = _meta_params_summary(src)

    lines = []
    lines.append("[IRE-AGI_V8 跨会话演化上下文]")
    lines.append(f"当前能力阶梯: {ladder['current_level_key'] or 'L0-未起步'} (level={ladder['current_level']})")
    for lv in ladder["ladder"]:
        rate_s = f"{lv['success_rate']:.1%}" if lv["success_rate"] is not None else "-"
        lines.append(
            f"  {lv['name']}: {'达成' if lv['reached'] else '未达成'} "
            f"(成功 {lv['successes']}/{lv['attempts']}, 成功率 {rate_s})"
            + (f", 最近: {lv['last_success']}" if lv["last_success"] else ""))
    lines.append("历史成功写回清单:")
    if wfm:
        for r in wfm[:8]:
            lines.append(f"  - [{r.get('kind')}] {r.get('target')} patch={r.get('patch_id')} "
                         f"ts={r.get('ts')} summary={str(r.get('summary') or '')[:80]}")
    else:
        lines.append("  (暂无回流记忆)")
    lines.append("能力清单 (new_tool/new_skill):")
    if caps:
        for c in caps[:10]:
            lines.append(f"  - [{c['kind']}] {c['name']} -> {c['path']} ({c['added_at']})")
    else:
        lines.append("  (暂无能力注册)")
    lines.append("元学习参数:")
    if meta_sum:
        sw = meta_sum.get("score_weights") or {}
        if sw:
            lines.append(f"  params_version={meta_sum.get('params_version')} "
                         f"patch={meta_sum.get('patch_id')}")
            lines.append(f"  score_weights={json.dumps(sw, ensure_ascii=False)}")
        else:
            lines.append(f"  (回退自回流记忆) patch={meta_sum.get('patch_id')} "
                         f"detail={str(meta_sum.get('detail') or '')[:120]}")
    else:
        lines.append("  (暂无元学习参数)")

    context = "\n".join(lines)
    return {"ladder": ladder, "capabilities": caps,
            "meta_params": meta_sum, "context": context}


def boot_injection(trigger: str = "session_boot", dry_run: bool = True) -> Dict[str, Any]:
    """新会话/GUI 启动注入：聚合历史成果，生成演化上下文并记录到 ladder_state.json。

    dry_run=True 时不落盘（仅生成上下文供调用方注入提示/日志）。
    """
    ctx = bootstrap_context()
    st = _load_ladder_state()
    cur = ctx["ladder"]
    for lv in cur["ladder"]:
        key = lv["key"]
        st["levels"][key]["reached"] = lv["reached"]
        st["levels"][key]["attempts"] = lv["attempts"]
        st["levels"][key]["successes"] = lv["successes"]
        st["levels"][key]["success_rate"] = lv["success_rate"]
        st["levels"][key]["last_success"] = lv["last_success"]
        st["levels"][key]["progress"] = lv["recent_progress"]
    st["current_level"] = cur["current_level"]
    st["current_level_key"] = cur["current_level_key"]
    boot_rec = {
        "ts": _now(), "trigger": trigger,
        "current_level": cur["current_level"],
        "current_level_key": cur["current_level_key"],
        "capability_count": len(ctx["capabilities"]),
        "flowback_count": len(ctx["ladder"]["ladder"][-1].get("recent_progress", []))
        if False else None,
        "context_len": len(ctx["context"]),
    }
    # 注入摘要（供 --ladder 快速查看最后 5 次启动）
    st["boots"].append(boot_rec)
    st["boots"] = st["boots"][-20:]
    st["updated_at"] = _now()
    if not dry_run:
        _save_ladder_state(st)
        boot_rec["saved"] = str(LADDER_STATE_FILE)
    return {"boot": boot_rec, "injected_context": ctx["context"],
            "ladder": cur, "saved": not dry_run}


def record_progress(kind: str, target: str = "", patch_id: str = "",
                    ok: bool = True, source: str = "wgh_curiosity") -> Dict[str, Any]:
    """写回成功后更新阶梯进度（各级计数/成功率/最近进展），失败仅告警不阻断主链路。"""
    try:
        st = _load_ladder_state()
        lk = _level_key_of_kind(kind)
        rec = {"ts": _now(), "kind": kind, "target": target,
               "ok": ok, "patch_id": patch_id, "source": source}
        if lk:
            lv = st["levels"][lk]
            lv["attempts"] = int(lv.get("attempts", 0)) + 1
            if ok:
                lv["successes"] = int(lv.get("successes", 0)) + 1
                lv["last_success"] = _now()
            att = max(int(lv["attempts"]), 1)
            lv["success_rate"] = round(int(lv["successes"]) / att, 3)
            lv["reached"] = int(lv["successes"]) >= 1
            prog = lv.setdefault("progress", [])
            prog.append(rec)
            lv["progress"] = prog[-20:]
        # 重算当前阶梯
        cur = compute_ladder()
        st["current_level"] = cur["current_level"]
        st["current_level_key"] = cur["current_level_key"]
        st["updated_at"] = _now()
        _save_ladder_state(st)
        return {"ok": True, "level_key": lk, "current_level": st["current_level"],
                "state_file": str(LADDER_STATE_FILE)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def render_ladder_report(computed: Dict[str, Any]) -> str:
    """渲染能力阶梯报告（--ladder 查看入口）。"""
    lines = []
    lines.append("=== IRE-AGI_V8 能力阶梯 (P3 跨会话自我演化) ===")
    lines.append(f"当前阶梯: {computed['current_level_key'] or 'L0-未起步'} "
                 f"(level={computed['current_level']})")
    g = computed.get("global", {})
    lines.append(f"全局: stage={g.get('stage')} cycles={g.get('total_cycles')} "
                 f"success_rate={g.get('success_rate')} "
                 f"last_deploy={str(g.get('last_deploy') or '')[:100]}")
    for lv in computed["ladder"]:
        rate_s = f"{lv['success_rate']:.1%}" if lv["success_rate"] is not None else "-"
        lines.append(f"\n[{lv['name']}] {'达成' if lv['reached'] else '未达成'}"
                     f" 成功 {lv['successes']}/{lv['attempts']} (成功率 {rate_s})")
        lines.append(f"  说明: {lv['desc']}")
        if lv["last_success"]:
            lines.append(f"  最近成功: {lv['last_success']}")
        for p in lv["recent_progress"]:
            lines.append(f"  - {p.get('ts')} [{p.get('kind')}] {p.get('target')} "
                         f"ok={p.get('ok')}" + (f" patch={p.get('patch_id')}" if p.get("patch_id") else ""))
    lines.append(f"\n数据源: {json.dumps(computed['sources'], ensure_ascii=False)}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(description="IRE-AGI_V8 能力阶梯（P3 跨会话自我演化）")
    ap.add_argument("--ladder", action="store_true", help="查看当前能力阶梯（分级/成功率/最近进展）")
    ap.add_argument("--ladder-boot", action="store_true",
                    help="模拟一次会话启动注入（聚合历史成果，写入 ladder_state.json）")
    ap.add_argument("--ladder-context", action="store_true", help="输出可注入的演化上下文文本")
    ap.add_argument("--dry-run", action="store_true", help="启动注入不落盘")
    args = ap.parse_args(argv)

    if args.ladder:
        print(render_ladder_report(compute_ladder()))
        return 0
    if args.ladder_boot or args.ladder_context:
        res = boot_injection(trigger="ladder_cli", dry_run=args.dry_run)
        if args.ladder_context:
            print(res["injected_context"])
            return 0
        print(json.dumps(res, ensure_ascii=False, default=str, indent=2)[:8000])
        return 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
