"""P2-3 自主目标（2026-11-01）：层次化目标——高层长期目标→子目标分解。

依赖链位置：自主目标层。在 wgh 自主目标之上增加"高层目标-子目标"两层结构：
高层目标（long-horizon、多里程碑）跨 session 持久化登记，子目标以普通
wgh 目标形式入队执行，执行事件回写 trace。

文件：
- data/hierarchical_goals.jsonl   高层目标 + 子目标定义（登记即持久化）
- logs/hierarchical_trace.jsonl   执行事件流（子目标生成/完成/里程碑判定）
- output 可由 report() 汇总

验收：高层目标跨 session >= 1 条、里程碑 >=3 个。
纯标准库；异常静默；开关 V8_RSI_HIERARCHICAL_GOALS_ENABLED（默认 True）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
__all__ = ["register_high_level", "decompose_high_level", "record_subgoal_activity", "report", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

GOALS_PATH = PROJECT_ROOT / "data" / "hierarchical_goals.jsonl"
TRACE_PATH = PROJECT_ROOT / "logs" / "hierarchical_trace.jsonl"


def _enabled() -> bool:
    try:
        from .. import config as _c
        return bool(getattr(_c, "V8_RSI_HIERARCHICAL_GOALS_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _load_goals() -> list[dict]:
    if not GOALS_PATH.is_file():
        return []
    out: list[dict] = []
    with open(GOALS_PATH, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    return out


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def register_high_level(goal_id: str, summary: str,
                        horizon_s: int = 7 * 86400,
                        milestones: Optional[list[str]] = None) -> dict:
    """登记一个高层长期目标（跨 session 持久化）。"""
    rec = {
        "ts": _now(),
        "goal_id": goal_id,
        "summary": summary,
        "horizon_s": int(horizon_s),
        "deadline": (datetime.now() + timedelta(seconds=int(horizon_s)))
                    .isoformat(timespec="seconds"),
        "milestones": [str(m) for m in (milestones or [])],
        "subgoals": [],
        "subgoal_done": 0,
    }
    _append(GOALS_PATH, rec)
    _append(TRACE_PATH, {
        "ts": _now(), "event": "high_level_registered",
        "goal_id": goal_id, "summary": summary,
        "milestone_count": len(rec["milestones"]),
    })
    return rec


def decompose_high_level(goal_id: str, sub_goals: list[dict]) -> dict:
    """将高层目标分解为子目标清单（子目标带依赖/验收语义）。"""
    goals = _load_goals()
    idx = next((i for i, g in enumerate(goals)
                if g.get("goal_id") == goal_id), None)
    if idx is None:
        return {"ok": False, "reason": "high_level_goal_not_found",
                "goal_id": goal_id}
    subs = []
    for i, sg in enumerate(sub_goals or []):
        subs.append({
            "sub_id": f"{goal_id}::s{i + 1}",
            "milestone_idx": int(sg.get("milestone_idx") or 1),
            "summary": str(sg.get("summary") or ""),
            "metric": str(sg.get("metric") or ""),
            "done": False,
        })
    goals[idx]["subgoals"] = subs
    goals[idx]["subgoal_total"] = len(subs)
    try:
        GOALS_PATH.write_text(
            "\n".join(json.dumps(g, ensure_ascii=False) for g in goals) + "\n",
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "write_failed", "goal_id": goal_id}
    _append(TRACE_PATH, {
        "ts": _now(), "event": "decomposed", "goal_id": goal_id,
        "subgoal_count": len(subs),
        "subgoals": [s["sub_id"] for s in subs],
    })
    return {"ok": True, "goal_id": goal_id, "subgoals": subs}


def record_subgoal_activity(goal_id: str, sub_id: str,
                            event: str = "generated") -> dict:
    """子目标入队/完成事件回写；按里程碑统计完成数并判定里程碑达成。"""
    if not _enabled():
        return {"ok": False, "disabled": True}
    goals = _load_goals()
    idx = next((i for i, g in enumerate(goals)
                if g.get("goal_id") == goal_id), None)
    if idx is None:
        return {"ok": False, "reason": "high_level_goal_not_found"}
    done_after = False
    if event == "done":
        subs = goals[idx].get("subgoals") or []
        for s in subs:
            if s.get("sub_id") == sub_id and not s.get("done"):
                s["done"] = True
                goals[idx]["subgoal_done"] = sum(1 for x in subs if x.get("done"))
    _append(TRACE_PATH, {
        "ts": _now(), "event": event, "goal_id": goal_id, "sub_id": sub_id,
    })
    if goals[idx]["subgoal_done"] >= (goals[idx].get("subgoal_total") or 0) > 0:
        done_prev = not goals[idx].get("milestone_all_done")
        goals[idx]["milestone_all_done"] = True
        _append(TRACE_PATH, {
            "ts": _now(), "event": "milestone_all_complete",
            "goal_id": goal_id,
            "done_count": goals[idx]["subgoal_done"],
            "total": goals[idx].get("subgoal_total"),
        })
    try:
        GOALS_PATH.write_text(
            "\n".join(json.dumps(g, ensure_ascii=False) for g in goals) + "\n",
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "goal_id": goal_id, "sub_id": sub_id,
            "done": goals[idx]["subgoal_done"],
            "milestone_all_done": bool(goals[idx].get("milestone_all_done"))}


def report() -> dict:
    """汇总层次化目标状态（验收统计：高目标数 / 里程碑数 / 完成数）。"""
    goals = _load_goals()
    total_ms = sum(len(g.get("milestones") or []) for g in goals)
    done_ms = sum(1 for g in goals for _ in (g.get("milestones") or [])
                  if g.get("milestone_all_done"))
    return {
        "ts": _now(),
        "high_level_goals": len(goals),
        "total_milestones": total_ms,
        "done_milestones": done_ms,
        "goals": [{"goal_id": g.get("goal_id"), "summary": g.get("summary"),
                   "milestones": len(g.get("milestones") or []),
                   "subgoals": len(g.get("subgoals") or []),
                   "subgoal_done": g.get("subgoal_done", 0),
                   "complete": bool(g.get("milestone_all_done"))} for g in goals],
    }


def main(argv: Optional[list[str]] = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="层次化目标管理（P2-3）")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("register")
    r.add_argument("--id", required=True)
    r.add_argument("--summary", required=True)
    r.add_argument("--milestones", nargs="*", default=[])
    r.add_argument("--horizon-s", type=int, default=7 * 86400)
    d = sub.add_parser("decompose")
    d.add_argument("--id", required=True)
    d.add_argument("--sub", nargs="+", required=True)  # "milestone_idx:summary:metric"
    s = sub.add_parser("done")
    s.add_argument("--id", required=True)
    s.add_argument("--sub", required=True)
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if args.cmd == "register":
        print(json.dumps(register_high_level(args.id, args.summary,
                                             args.horizon_s, args.milestones),
                         ensure_ascii=False, indent=2))
    elif args.cmd == "decompose":
        subs = []
        for token in args.sub:
            parts = token.split(":", 2)
            subs.append({"milestone_idx": int(parts[0]),
                         "summary": parts[1] if len(parts) > 1 else "",
                         "metric": parts[2] if len(parts) > 2 else ""})
        print(json.dumps(decompose_high_level(args.id, subs),
                         ensure_ascii=False, indent=2))
    elif args.cmd == "done":
        print(json.dumps(record_subgoal_activity(args.id, args.sub, "done"),
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()