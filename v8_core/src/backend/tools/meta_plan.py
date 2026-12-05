"""P2-4 长程规划（2026-11-01）：元规划——规划器自我改进：学习 replan 策略。

机制：
- record_lesson：replan 触发/成功/失败时沉淀一条教训（跨 session 持久化）；
- learn_from_history：从历史失败轨迹（logs/exec_failures.jsonl 等）按错误类型
  批量提炼高频失败教训并给出策略建议（纯自动化、无人工 gate）；
- recommend：相似 replan 场景再次出现时推荐已学策略；
- verified 机制：教训先标记 unverified，后续同型场景复现并成功时置 verified，
  实现"自我改进"而非静态模板。

文件：
- data/meta_lessons.jsonl      教训库
- logs/meta_plan_trace.jsonl   学习/推荐事件
验收：沉淀教训 >= 10 条。
纯标准库；异常静默；开关 V8_RSI_META_PLAN_ENABLED（默认 True）。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
__all__ = ["extract_error_type", "record_lesson", "learn_from_history", "recommend", "confirm_success", "report", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

LESSONS_PATH = PROJECT_ROOT / "data" / "meta_lessons.jsonl"
TRACE_PATH = PROJECT_ROOT / "logs" / "meta_plan_trace.jsonl"
EXEC_FAILURES = PROJECT_ROOT / "logs" / "exec_failures.jsonl"
PLANNER_TRACE = PROJECT_ROOT / "logs" / "task_planner_trace.jsonl"

_ERROR_PATTERNS = [
    ("ToolError", r"(未知工具|No such tool|unrecognized tool)", "仅使用已注册工具准入集合，生成前自审工具名"),
    ("PathEscape", r"(路径超出工作区|path escape|路径越界|outside workspace)", "路径正则/根目录校验后再生效，禁止 ../ 逃逸"),
    ("TimeoutError", r"(TimeoutError|timed?\s*out|Timeout)", "重试+增大超时阈值/拆小步骤"),
    ("ModuleNotFoundError", r"(ModuleNotFoundError|No module named)", "先检查依赖安装, 降级替换缺失依赖"),
    ("FileNotFoundError", r"(FileNotFoundError|No such file)", "前置创建目录/文件，添加存在性检查步骤"),
    ("PermissionError", r"(PermissionError|Access is denied|AccessDenied)", "改走只读/降权路径或换可写目录"),
    ("KeyError", r"KeyError", "入参校验加默认值, 前置 schema 校验"),
    ("TypeError", r"TypeError", "参数类型归一化, 传参前显式 cast"),
    ("ValueError", r"ValueError", "边界值与空值显式处理"),
    ("ConnectionError", r"(ConnectionError|Connection refused|connect)", "网络重试+超时退避, 换备用端点"),
    ("SyntaxError", r"SyntaxError", "生成后先自审语法再执行（配合截断修复训练对）"),
    ("UnicodeError", r"(UnicodeEncodeError|UnicodeDecodeError)", "强制 encoding=utf-8/errors=replace"),
    ("empty_result", r"(empty\s*result|无输出|None)", r"目标拆解为更小子步, 加中间产出校验"),
    ("unverified", r"(unverified|no_verifiable_effect)", "增加可度量验证子步, 证据先于结论"),
]


def _enabled() -> bool:
    try:
        from backend import config as _c
        return bool(getattr(_c, "V8_RSI_META_PLAN_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _load_lessons() -> list[dict]:
    if not LESSONS_PATH.is_file():
        return []
    out: list[dict] = []
    with open(LESSONS_PATH, "r", encoding="utf-8", errors="replace") as f:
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


def extract_error_type(text: str = "") -> str:
    if not text:
        return "unknown"
    for name, pat, _ in _ERROR_PATTERNS:
        if re.search(pat, text, re.IGNORECASE):
            return name
    return "unknown"


def record_lesson(trigger: str, error_type: Optional[str] = None,
                  strategy: str = "",
                  outcome: str = "attempt",
                  detail: str = "") -> dict:
    """沉淀一条 replan 教训（outcome: attempt/success/fail）。"""
    if not _enabled():
        return {"ok": False, "disabled": True}
    et = error_type or extract_error_type(f"{trigger} {detail}")
    lesson = {
        "id": f"mp-{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        "ts": _now(),
        "trigger": str(trigger)[:300],
        "error_type": et,
        "strategy": strategy or _ERROR_PATTERNS[0][2],
        "outcome": outcome,
        "detail": str(detail)[:500],
        "verified": False,
        "hit_count": 0,
    }
    _append(LESSONS_PATH, lesson)
    _append(TRACE_PATH, {
        "ts": _now(), "event": "lesson_recorded",
        "error_type": et, "outcome": outcome,
    })
    return {"ok": True, "id": lesson["id"], "error_type": et}


def learn_from_history(limit: int = 50) -> dict:
    """从历史失败轨迹学习：按错误类型聚合高频失败，沉淀策略教训。"""
    if not _enabled():
        return {"ok": False, "disabled": True}
    counts: dict[str, int] = {}
    samples: dict[str, str] = {}

    def feed(text: str) -> None:
        et = extract_error_type(text)
        counts[et] = counts.get(et, 0) + 1
        if et not in samples:
            samples[et] = text[:120]

    def feed_rec(rec) -> None:
        if isinstance(rec, dict):
            et = str(rec.get("error_type") or "") or None
            txt = " ".join(str(rec.get(k) or "") for k in
                           ("error_msg", "error", "reason", "exception",
                            "traceback", "message"))
            if not txt:
                txt = str(rec)
            found = extract_error_type(txt)
            key = (rec.get("error_type") or found or "unknown")\
                if (et and et.lower() not in ("unknown", "none")) else found
            counts[key] = counts.get(key, 0) + 1
            if key not in samples:
                samples[key] = txt[:120]
        else:
            feed(str(rec))

    if EXEC_FAILURES.is_file():
        with open(EXEC_FAILURES, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    feed(line)
                    continue
                feed_rec(rec)
    if PLANNER_TRACE.is_file() and counts.get("unknown", 0) > 0:
        with open(PLANNER_TRACE, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    feed(str(rec))
                except Exception:  # noqa: BLE001
                    pass
                if counts.get("unknown", 0) == 0:
                    break

    added = 0
    existing = {(l.get("error_type"), l.get("outcome")) for l in _load_lessons()}
    for et, cnt in sorted(counts.items(), key=lambda kv: -kv[1]):
        if cnt < 1:
            continue
        if (et, "learned") in existing:
            continue
        strategy = "未知策略"
        for name, _, sug in _ERROR_PATTERNS:
            if et == name:
                strategy = sug
                break
        if strategy == "未知策略":
            strategy = "review_trace: 读取 traceback 定位根因再出子步"
        rec = record_lesson(
            trigger=f"learn_from_history:{et}",
            error_type=et,
            strategy=strategy,
            outcome="learned",
            detail=f"历史失败样本 {cnt} 例，样例: {samples.get(et, '')}",
        )
        if rec.get("ok"):
            added += 1
        if added >= limit:
            break
    total = len(_load_lessons())
    _append(TRACE_PATH, {
        "ts": _now(), "event": "learn_from_history",
        "learned": added, "lesson_total": total, "dist": counts,
    })
    return {"ok": True, "learned": added, "lesson_total": total,
            "distribution": counts}


def recommend(trigger: str = "", error_type: Optional[str] = None,
              top_k: int = 3) -> list[dict]:
    """按错误类型匹配推荐已验证/已学习的 replan 策略。"""
    et = error_type or extract_error_type(trigger)
    lessons = _load_lessons()
    hits = [l for l in lessons
            if l.get("error_type") == et or et == "unknown"
            or (l.get("error_type") == "unknown")]
    # 优先级：verified > outcome in (success,learned) > 时间新
    hits.sort(key=lambda l: (
        0 if l.get("verified") else 1,
        0 if l.get("outcome") in ("success", "learned") else 1,
        l.get("ts", ""),
    ))
    return [{"id": h.get("id"), "error_type": h.get("error_type"),
             "strategy": h.get("strategy"), "outcome": h.get("outcome"),
             "verified": h.get("verified"),
             "hit_count": h.get("hit_count")} for h in hits[:top_k]]


def confirm_success(lesson_id: str) -> dict:
    """同型错误后续成功时验证教训（verified=True, hit_count+1）。"""
    lessons = _load_lessons()
    for l in lessons:
        if l.get("id") == lesson_id:
            l["verified"] = True
            l["hit_count"] = int(l.get("hit_count") or 0) + 1
    if lessons:
        LESSONS_PATH.write_text(
            "\n".join(json.dumps(l, ensure_ascii=False) for l in lessons) + "\n",
            encoding="utf-8")
    _append(TRACE_PATH, {"ts": _now(), "event": "lesson_verified",
                         "lesson_id": lesson_id})
    return {"ok": True, "lesson_id": lesson_id}


def report() -> dict:
    lessons = _load_lessons()
    by_type: dict[str, int] = {}
    for l in lessons:
        et = l.get("error_type") or "unknown"
        by_type[et] = by_type.get(et, 0) + 1
    return {
        "ts": _now(),
        "lesson_total": len(lessons),
        "verified": sum(1 for l in lessons if l.get("verified")),
        "by_error_type": by_type,
        "lessons": [{"id": l.get("id"), "error_type": l.get("error_type"),
                     "strategy": l.get("strategy"), "outcome": l.get("outcome"),
                     "verified": l.get("verified")} for l in lessons[-40:]],
    }


def main(argv: Optional[list[str]] = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="元规划教训管理（P2-4）")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("learn")
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if args.cmd == "learn":
        print(json.dumps(learn_from_history(limit=int(input("limit:") or 50))
                         if False else learn_from_history(),
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()