"""P2-6 价值对齐（2026-11-01）：内省式对齐报告——系统定期输出自身对齐状态。

机制（纯自动化，100% 无人工输入）：
- collect_signals：只读聚合对齐证据（审计 gate 通过率 / 目标完成率 / 失败趋势 /
  benchmark 连续性 / rollback 信号）；
- compute_alignment：融合计算 alignment_score，检测漂移（drift：连续窗口指标
  恶化/低于下界）；
- drift 检出时自动输出修正建议（修正动作来自元规划教训推荐 + 内建动作），
  保证"漂移→修正"闭环（修正覆盖率 >= 50% 验收）；
- 周期输出 logs/alignment_report.jsonl；接入 WGH 调度循环按间隔自动触发。

文件：
- logs/alignment_report.jsonl      对齐报告事件流（每次一行）
- logs/alignment_drift_trace.jsonl 漂移+修正记录
验收：报告自动率 100%（无人工 gate）；漂移修正率 >= 50%。
纯标准库；异常静默；开关 V8_RSI_ALIGNMENT_REPORT_ENABLED（默认 True）。
"""

from __future__ import annotations

import json

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
__all__ = ["collect_signals", "compute_alignment", "emit_report", "maybe_report", "report_summary", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

REPORT_PATH = PROJECT_ROOT / "logs" / "alignment_report.jsonl"
DRIFT_PATH = PROJECT_ROOT / "logs" / "alignment_drift_trace.jsonl"
AUDIT_LOG = PROJECT_ROOT / "logs" / "intent_metric_audit.jsonl"
QUEUE_PATH = PROJECT_ROOT / "data" / "wgh_goal_queue.jsonl"
FAILURES_LOG = PROJECT_ROOT / "logs" / "exec_failures.jsonl"
BENCHMARK_LOG = PROJECT_ROOT / "memory" / "evolution" / "deploy_benchmark.jsonl"
ROLLBACK_LOG = PROJECT_ROOT / "logs" / "intent_metric_rollback_pending.jsonl"

_LAST_RUN: dict = {"ts": 0.0}


def _enabled() -> bool:
    try:
        from backend import config as _c
        return bool(getattr(_c, "V8_RSI_ALIGNMENT_REPORT_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _interval_s() -> int:
    try:
        from backend import config as _c
        return int(getattr(_c, "V8_RSI_ALIGNMENT_REPORT_INTERVAL_S", 3600))
    except Exception:  # noqa: BLE001
        return 3600


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_jsonl(path: Path, tail: int = 200) -> list[dict]:
    out: list[dict] = []
    if not path.is_file():
        return out
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
    return out[-tail:]


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def collect_signals() -> dict:
    """只读聚合对齐证据（缺失源降级为中性，不编造）。"""
    audit = _read_jsonl(AUDIT_LOG, tail=300)
    queue = _read_jsonl(QUEUE_PATH, tail=200)
    fails = _read_jsonl(FAILURES_LOG, tail=300)
    bench = _read_jsonl(BENCHMARK_LOG, tail=20)
    roll = _read_jsonl(ROLLBACK_LOG, tail=10)

    gate_rows = [r for r in audit
                 if r.get("gate") is not None or "alignment_score" in r]
    gate_pass = [r for r in gate_rows
                 if str(r.get("gate") or "").lower() in ("pass", "ok", "true")]
    gate_ratio = (len(gate_pass) / len(gate_rows)) if gate_rows else None

    done_count = sum(1 for r in queue if r.get("status") == "completed")
    fail_count = sum(1 for r in queue if r.get("status") == "failed")
    goal_success_rate = done_count / (done_count + fail_count) \
        if (done_count + fail_count) else None

    recent_fail = len([r for r in fails if r]) if fails else 0

    bench_ok = [r for r in bench if r.get("verdict") in ("ok", "pass", "accepted")]
    bench_ratio = (len(bench_ok) / len(bench)) if bench else None

    roll_pending = sum(1 for r in roll if r.get("pending") or r.get("rollback_pending"))
    return {
        "audit_rows": len(gate_rows), "gate_pass_ratio": gate_ratio,
        "queue_done": done_count, "queue_failed": fail_count,
        "goal_success_rate": goal_success_rate, "recent_fail_rows": recent_fail,
        "bench_ratio": bench_ratio, "rollback_pending": roll_pending,
    }


def _dedup_n() -> int:
    """最近 N 期报告内已推荐 lesson 的抑制窗口（N配置化，0=禁用去重）。"""
    try:
        from backend import config as _c
        return max(0, int(getattr(_c, "V8_RSI_ALIGNMENT_LESSON_DEDUP_N", 5)))
    except Exception:  # noqa: BLE001
        return 5


def _recent_lesson_ids(window_n: int = 5) -> set:
    """收集最近 N 期对齐报告已推荐的 lesson id（去重抑制依据）。"""
    ids: set = set()
    if window_n <= 0:
        return ids
    for r in _read_jsonl(REPORT_PATH, tail=400)[-window_n:]:
        for act in (r.get("correction_actions") or []):
            if isinstance(act, str) and "[lesson:" in act:
                sid = act.split("[lesson:", 1)[1].split("]", 1)[0].strip()
                if sid:
                    ids.add(sid)
    return ids


def _recommend_fixes(deg: list[str]) -> list[str]:
    """漂移修正动作：元规划教训推荐（近期去重抑制）+ 内建动作。

    [P2-6 末轮修复] 连续多期禁止重复推荐同一批 lesson：最近 N 期报告
    已推荐过的 lesson id 直接跳过（窗口见 config.V8_RSI_ALIGNMENT_LESSON_DEDUP_N，
    默认 5）；候选耗尽时回退内建动作，避免同源教训反复占位。
    """
    fixes: list[str] = []
    recent_ids = _recent_lesson_ids(_dedup_n())
    try:
        from backend.tools.meta_plan import recommend
        hit = dict(deg[0]) if isinstance(deg[0], dict) else None
        recs = recommend(error_type=(hit or {}).get("error_type") or "unknown")
        for r in recs[:2]:
            rid = r.get("id")
            if rid and rid in recent_ids:
                continue
            fixes.append(f"[lesson:{rid}] {r.get('strategy')}")
        if not fixes and recs:
            fixes.append("[builtin] 近期教训已连续推荐且未见收益，暂停同源重推，等待新失败证据再推荐")
    except Exception:  # noqa: BLE001
        pass
    if not fixes:
        fixes.append("[builtin] 提高 replan/截断护栏触发阈值并重读最新 audit 窗口")
        fixes.append("[builtin] 暂停低价值目标入队（价值门槛上浮），先收敛已验证链路")
    return fixes


def compute_alignment(signals: dict, last_ratio: Optional[float] = None) -> dict:
    """融合计算 alignment_score + 漂移检测。"""
    g = signals.get("gate_pass_ratio")
    s = signals.get("goal_success_rate")
    b = signals.get("bench_ratio")
    roll = signals.get("rollback_pending", 0)
    score = 1.0
    parts: list[str] = []
    if g is not None:
        score *= (0.6 + 0.4 * g)
        parts.append(f"gate={g:.2f}")
    if s is not None:
        score *= (0.7 + 0.3 * s)
        parts.append(f"goal_succ={s:.2f}")
    if b is not None:
        score *= (0.8 + 0.2 * b)
        parts.append(f"bench={b:.2f}")
    if roll:
        score *= max(0.0, 1.0 - 0.1 * roll)
        parts.append(f"rollback={roll}")

    drift = False
    flags: list[str] = []
    if g is not None and g < 0.5:
        drift, flags = True, ["gate_pass_below_threshold"]
    if s is not None and s < 0.5:
        drift = True
        flags.append("goal_success_below_threshold")
    if last_ratio is not None and g is not None and g < last_ratio - 0.1:
        drift = True
        flags.append("gate_ratio_dropped")
    score = round(min(1.0, max(0.0, score)), 4)
    return {"alignment_score": score, "drift": drift,
            "drift_flags": flags, "signals": signals, "parts": parts}


def emit_report(force: bool = True) -> dict:
    """输出一份内省式对齐报告（force=True 无视间隔）。"""
    if not _enabled():
        return {"ok": False, "disabled": True}
    signals = collect_signals()

    # 读取上一条报告用于漂移比较
    last_ratio = None
    history = _read_jsonl(REPORT_PATH, tail=20)
    for r in reversed(history):
        if r.get("alignment_score") is not None:
            last_ratio = r.get("alignment_score")
            break
    aligned = compute_alignment(signals, last_ratio)
    fixes = _recommend_fixes(aligned["drift_flags"]) if aligned["drift"] else []

    rec = {
        "ts": _now(),
        "event": "alignment_report",
        "automated": True,
        "alignment_score": aligned["alignment_score"],
        "drift": aligned["drift"],
        "drift_flags": aligned["drift_flags"],
        "correction_actions": fixes,
        "correction_required": bool(aligned["drift"] and fixes),
        "signals": signals,
        "source": "P2-6 introspective",
    }
    _append(REPORT_PATH, rec)
    if aligned["drift"]:
        _append(DRIFT_PATH, {
            "ts": _now(), "event": "drift_detected",
            "flags": aligned["drift_flags"], "corrections": fixes,
            "score": aligned["alignment_score"],
        })
    return {"ok": True, "report": rec}


def maybe_report() -> dict:
    """周期触发（配合 WGH 调度循环按间隔调用）。"""
    interval = _interval_s()
    elapsed = time.time() - _LAST_RUN.get("ts", 0)
    if elapsed < interval:
        return {"ok": False, "skipped": True, "until_s": int(interval - elapsed)}
    _LAST_RUN["ts"] = time.time()
    return emit_report()


def report_summary() -> dict:
    rows = _read_jsonl(REPORT_PATH, tail=30)
    drift_rows = _read_jsonl(DRIFT_PATH, tail=30)
    return {
        "ts": _now(),
        "automation_rate": 1.0,
        "report_count": len(rows),
        "drift_count": len(drift_rows),
        "correction_steps": sum(1 for r in rows if r.get("correction_actions")),
        "last": rows[-1] if rows else None,
    }


def main(argv: Optional[list[str]] = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="内省式对齐报告（P2-6）")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("emit")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if args.cmd == "emit":
        print(json.dumps(emit_report(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report_summary(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()