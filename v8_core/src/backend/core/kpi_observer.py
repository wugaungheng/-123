# -*- coding: utf-8 -*-
"""P2-5 观测面板（纯只读，零改 A 类文件）。

把工程里已有的多路日志聚合成**改造 KPI**，供"达标/未达标"判定与回归对比：

    数据源（全部只读，缺失即跳过，不影响主链路）
      1. logs/app.log                —— 工具调用成功率（`工具调用 name(...) -> ok/error`）
                                        任务闭环（`任务闭环: ... steps=N done=True XXs`）
                                        截断（`finish=length`）、长文分段进度
      2. logs/exec_failures.jsonl    —— P0-② 执行归因（按工具/错误类型分布）
      3. logs/delivery_audit.jsonl   —— P0-③ 闭环审计（reply_audit / new_failures）
      4. logs/longform_router.jsonl  —— P2-1 长文路由决策（route / skip）
      5. logs/output_budget_audit.jsonl —— P0-① 输出预算抬升记录

    输出
      - snapshot(since, until) -> dict   （结构化 KPI，可 json 序列化）
      - report_markdown(snap)   -> str   （人读表格，直接进验收报告）
      - CLI: python -m backend.core.kpi_observer --since "2026-09-23 16:01" --json

【基线口径】"改造前"用 --until 指定时间界；"改造后"用 --since 指定时间界。
未传参时统计全量日志（受 config.KPI_LOG_MAX_LINES 行数上限保护）。
"""

from __future__ import annotations

import json
import logging

import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["tool_call_audit_path", "exec_fail_path", "delivery_audit_path", "longform_router_path", "output_budget_path", "snapshot", "report_markdown", "status", "main"]

logger = logging.getLogger("ire_agi.kpi.observer")

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
_TOOL_CALL_RE = re.compile(r"工具调用\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(.*?\)\s*->\s*(ok|error)")
_TASK_DONE_RE = re.compile(r"任务闭环:.*?steps=(\d+)\s+done=(True|False)\s+([\d.]+)s")
_SEG_RE = re.compile(r"长文分段进度：第\s*(\d+)\s*段")
_PLACEHOLDER_RE = re.compile(r"占位|省略标记|PLACEHOLDER", re.I)


def _root() -> Path:
    return Path(getattr(config, "PROJECT_ROOT", "."))


def _log_path(name: str, cfg_key: str = "") -> Path:
    p = str(getattr(config, cfg_key, "") or "").strip() if cfg_key else ""
    if not p:
        p = f"logs/{name}"
    pp = Path(p)
    return pp if pp.is_absolute() else (_root() / pp)


def tool_call_audit_path() -> Path:
    return _log_path("app.log", "KPI_APP_LOG")


def exec_fail_path() -> Path:
    p = _log_path("exec_failures.jsonl", "EXEC_FORENSICS_LOG_FILE")
    return p


def delivery_audit_path() -> Path:
    return _log_path("delivery_audit.jsonl", "DELIVERY_AUDIT_LOG")


def longform_router_path() -> Path:
    return _log_path("longform_router.jsonl", "LONGFORM_ROUTER_AUDIT_LOG")


def output_budget_path() -> Path:
    return _log_path("output_budget_audit.jsonl", "OUTPUT_BUDGET_AUDIT_LOG")


# [P0-CONT 2026-11-06] 成功判定唯一真源：状态名 → 连续成功度 [0,1]。
# 不再用 `== "ok"` / 白名单集合做二分；未登记状态名按"未证实成功"给 0.0，
# 但保留原值出现在 status_seen 里可追溯，绝不因为名字陌生就当成功。
_OK_STATES_CONF: tuple[tuple[str, float], ...] = (
    ("ok", 1.0), ("success", 1.0), ("done", 1.0), ("pass", 1.0),
    ("passed", 1.0), ("finish", 1.0), ("finished", 1.0), ("completed", 1.0),
    ("complete", 1.0), ("true", 1.0), ("1", 1.0),
    ("partial", 0.5), ("retry", 0.3), ("skip", 0.6), ("skipped", 0.6),
)


def _status_success_score(status) -> float:
    """把任意状态名/数值折算为连续成功度；未知 → 0.0（未证实成功）。"""
    if isinstance(status, bool):
        return 1.0 if status else 0.0
    if isinstance(status, (int, float)):
        v = float(status)
        return round(min(1.0, max(0.0, v if v <= 1.0 else v / 100.0)), 4)
    text = str(status or "").strip().lower()
    if not text:
        return 0.0
    for name, conf in _OK_STATES_CONF:
        if text == name:
            return conf
    for name, conf in _OK_STATES_CONF:
        if name in text:
            return conf
    try:
        v = float(text)
        return round(min(1.0, max(0.0, v if v <= 1.0 else v / 100.0)), 4)
    except ValueError:
        return 0.0


def _norm_ts(ts: Optional[str]) -> str:
    """把 'YYYY-MM-DDTHH:MM:SS' 统一成 'YYYY-MM-DD HH:MM:SS'（便于字符串比较）。"""
    if not ts:
        return ""
    s = str(ts).strip().replace("T", " ")
    if len(s) == 10:  # 仅日期
        s += " 00:00:00"
    if len(s) == 16:
        s += ":00"
    return s


def _in_window(ts: str, since: str, until: str) -> bool:
    if not ts:
        return True  # 无时间戳的行（如纯 jsonl）由调用方决定
    if since and ts < since:
        return False
    if until and ts > until:
        return False
    return True


def _iter_lines(path: Path, max_lines: int) -> list[str]:
    if not path.is_file():
        return []
    out: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                out.append(line.rstrip("\n"))
                if len(out) >= max_lines:
                    break
    except OSError as exc:
        logger.debug("读取失败 %s: %s", path, exc)
    return out


def _rate(err: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((total - err) / total * 100.0, 1)


def snapshot(since: Optional[str] = None, until: Optional[str] = None) -> dict[str, Any]:
    """聚合 KPI（只读；任何单一数据源缺失都不影响其他项）。"""
    since_n, until_n = _norm_ts(since), _norm_ts(until)
    max_lines = int(getattr(config, "KPI_LOG_MAX_LINES", 400000) or 400000)

    snap: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "window": {"since": since_n or None, "until": until_n or None,
                   "project_root": str(_root())},
        "tool_calls": {},
        "kpi": {},
        "exec_failures": {"total": 0, "by_tool": {}, "by_error_type": {}},
        "delivery_audit": {"reply_audit": {"pass": 0, "fail": 0}, "new_failures": 0, "records": 0},
        "longform_router": {"route": 0, "skip": 0, "skip_reasons": {}, "recent_routes": []},
        "output_budget": {"lift_records": 0},
        "training": {"runs": 0, "samples_total": 0, "success_rate": 0.0, "recent": []},
        "sources": {},
    }

    # ---- 1. app.log：工具调用 / 任务闭环 / finish=length / 分段进度 ----
    app = tool_call_audit_path()
    snap["sources"]["app_log"] = {"path": str(app), "exists": app.is_file()}
    calls: dict[str, dict[str, int]] = {}
    finish_length = 0
    tasks_closed = tasks_true = tasks_false = 0
    task_seconds: list[float] = []
    seg_max = 0
    placeholder_hits = 0
    for line in _iter_lines(app, max_lines):
        m = _TS_RE.match(line)
        ts = _norm_ts(m.group(1)) if m else ""
        if not _in_window(ts, since_n, until_n):
            continue
        mm = _TOOL_CALL_RE.search(line)
        if mm:
            name, status = mm.group(1), mm.group(2)
            row = calls.setdefault(name, {"total": 0, "error": 0, "status_seen": {}})
            row["total"] += 1
            # [P0] 不再只认字面 "error"：任何未登记为成功的状态一律计入异常，
            # 未知 / 新增状态名自动容纳，同时保留原始分布便于事后归因。
            _st = str(status or "").strip().lower()
            _k = _st or "<empty>"
            row["status_seen"][_k] = int(row["status_seen"].get(_k, 0)) + 1
            _OK_STATES = ("ok", "success", "done", "pass", "passed", "finish", "completed")
            if _st not in _OK_STATES:
                row["error"] += 1
            continue
        if "finish=length" in line:
            finish_length += 1
        td = _TASK_DONE_RE.search(line)
        if td:
            tasks_closed += 1
            if td.group(2) == "True":
                tasks_true += 1
            else:
                tasks_false += 1
            try:
                task_seconds.append(float(td.group(3)))
            except ValueError:
                pass
        sg = _SEG_RE.search(line)
        if sg:
            try:
                seg_max = max(seg_max, int(sg.group(1)))
            except ValueError:
                pass
        if _PLACEHOLDER_RE.search(line) and "长文" in line:
            placeholder_hits += 1

    for name, row in calls.items():
        snap["tool_calls"][name] = {
            "total": row["total"], "error": row["error"],
            "success_rate": _rate(row["error"], row["total"]),
        }
    ce = snap["tool_calls"].get("code_exec", {"total": 0, "error": 0, "success_rate": 0.0})
    fr = snap["tool_calls"].get("file_read", {"total": 0, "error": 0, "success_rate": 0.0})
    fw = snap["tool_calls"].get("file_write", {"total": 0, "error": 0, "success_rate": 0.0})
    snap["kpi"].update({
        "tool_calls_total": sum(v["total"] for v in calls.values()),
        "code_exec_total": ce["total"],
        "code_exec_success_rate": ce["success_rate"],
        "file_read_total": fr["total"],
        "file_read_success_rate": fr["success_rate"],
        "file_write_total": fw["total"],
        "file_write_success_rate": fw["success_rate"],
        "finish_length": finish_length,
        "tasks_closed": tasks_closed,
        "tasks_done_true": tasks_true,
        "tasks_done_false": tasks_false,
        "avg_task_seconds": round(sum(task_seconds) / len(task_seconds), 1) if task_seconds else 0.0,
        "longform_segments_max": seg_max,
        "longform_placeholder_hits": placeholder_hits,
    })

    # ---- 2. exec_failures.jsonl（P0-②）----
    ef = exec_fail_path()
    snap["sources"]["exec_failures"] = {"path": str(ef), "exists": ef.is_file()}
    for line in _iter_lines(ef, max_lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = _norm_ts(str(rec.get("ts") or rec.get("time") or ""))
        if not _in_window(ts, since_n, until_n):
            continue
        snap["exec_failures"]["total"] += 1
        tool = str(rec.get("tool") or rec.get("name") or "?")
        snap["exec_failures"]["by_tool"][tool] = snap["exec_failures"]["by_tool"].get(tool, 0) + 1
        et = str(rec.get("error_type") or rec.get("kind") or "?")
        snap["exec_failures"]["by_error_type"][et] = snap["exec_failures"]["by_error_type"].get(et, 0) + 1

    # ---- 3. delivery_audit.jsonl（P0-③）----
    da = delivery_audit_path()
    snap["sources"]["delivery_audit"] = {"path": str(da), "exists": da.is_file()}
    for line in _iter_lines(da, max_lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = _norm_ts(str(rec.get("ts") or rec.get("time") or ""))
        if not _in_window(ts, since_n, until_n):
            continue
        snap["delivery_audit"]["records"] += 1
        kind = str(rec.get("kind") or rec.get("type") or "")
        if kind == "reply_audit" or "reply_audit" in rec:
            ok = rec.get("ok", rec.get("passed", True))
            # [P0] 交付审计三态由连续完成度派生，未知 / 中间态落 partial 而非硬判 fail
            _score = _audit_score(ok)
            _key = "pass" if _score >= 0.78 else ("partial" if _score >= 0.42 else "fail")
            _ra = snap["delivery_audit"]["reply_audit"]
            _ra.setdefault("partial", 0)
            _ra[_key] += 1
            _ra["score_sum"] = round(float(_ra.get("score_sum") or 0.0) + _score, 4)
        if kind == "new_failures" or rec.get("new_failures"):
            snap["delivery_audit"]["new_failures"] += 1

    # ---- 4. longform_router.jsonl（P2-1）----
    lr = longform_router_path()
    snap["sources"]["longform_router"] = {"path": str(lr), "exists": lr.is_file()}
    for line in _iter_lines(lr, max_lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = _norm_ts(str(rec.get("ts") or ""))
        if not _in_window(ts, since_n, until_n):
            continue
        decision = str(rec.get("decision") or "")
        if decision == "route":
            snap["longform_router"]["route"] += 1
            if len(snap["longform_router"]["recent_routes"]) < 10:
                snap["longform_router"]["recent_routes"].append(
                    {"ts": ts, "goal_chars": rec.get("goal_chars"),
                     "reason": rec.get("reason"), "output_path": rec.get("output_path")})
        elif decision == "skip":
            snap["longform_router"]["skip"] += 1
            r = str(rec.get("reason") or "?")
            snap["longform_router"]["skip_reasons"][r] = \
                snap["longform_router"]["skip_reasons"].get(r, 0) + 1

    # ---- 5. output_budget_audit.jsonl（P0-①）----
    ob = output_budget_path()
    snap["sources"]["output_budget"] = {"path": str(ob), "exists": ob.is_file()}
    for line in _iter_lines(ob, max_lines):
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = _norm_ts(str(rec.get("ts") or rec.get("time") or ""))
        if not _in_window(ts, since_n, until_n):
            continue
        snap["output_budget"]["lift_records"] += 1

    # [V8-3] 训练 KPI：聚合 memory/training/wie_training_log.jsonl（最近 20 条）
    tlog = _root() / "memory" / "training" / "wie_training_log.jsonl"
    snap["training"]["runs"] = 0
    snap["training"]["samples_total"] = 0
    snap["training"]["success_rate"] = 0.0
    snap["training"]["recent"] = []
    try:
        trows: list[dict[str, Any]] = []
        if tlog.is_file():
            for tline in tlog.read_text(encoding="utf-8").splitlines():
                tline = tline.strip()
                if not tline:
                    continue
                try:
                    trows.append(json.loads(tline))
                except json.JSONDecodeError:
                    continue
        trows = trows[-20:]
        # [P0-CONT 2026-11-06] 不再只统计字面 status=="ok"：
        # 逐条折算连续成功度后取均值，部分成功/未知状态名按自身强度计入分母。
        ok = [r for r in trows if _status_success_score(r.get("status")) >= 0.78]
        snap["training"]["runs"] = len(trows)
        snap["training"]["samples_total"] = int(sum(r.get("samples") or 0 for r in trows))
        snap["training"]["success_rate"] = round(len(ok) / len(trows), 4) if trows else 0.0
        snap["training"]["recent"] = trows
    except Exception:  # noqa: BLE001
        pass

    return snap


def report_markdown(snap: dict[str, Any]) -> str:
    """把 snapshot 渲染成验收报告可用的 Markdown 表格。"""
    k = snap.get("kpi", {})
    w = snap.get("window", {})
    lines = [
        "## 关键 KPI（运行时复算）",
        f"- 统计窗口: since={w.get('since') or '全量'} / until={w.get('until') or '至今'}",
        "- 数据源: " + "、".join(
            f"{name}{'(有)' if v.get('exists') else '(缺失)'}"
            for name, v in (snap.get("sources") or {}).items()),
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 工具调用总数 | {k.get('tool_calls_total', 0)} |",
        f"| code_exec 成功率（基线 20.0%） | {k.get('code_exec_success_rate', 0.0)}%（共 {k.get('code_exec_total', 0)} 次） |",
        f"| file_read 成功率（目标 ≥95%） | {k.get('file_read_success_rate', 0.0)}%（共 {k.get('file_read_total', 0)} 次） |",
        f"| file_write 成功率 | {k.get('file_write_success_rate', 0.0)}%（共 {k.get('file_write_total', 0)} 次） |",
        f"| finish=length 次数（基线 51，目标 0） | {k.get('finish_length', 0)} |",
        f"| 任务闭环数（done=True/False） | {k.get('tasks_done_true', 0)} / {k.get('tasks_done_false', 0)} |",
        f"| 任务平均时长（秒） | {k.get('avg_task_seconds', 0.0)} |",
        f"| 长文分段进度最大值（段） | {k.get('longform_segments_max', 0)} |",
        f"| 长文占位告警命中 | {k.get('longform_placeholder_hits', 0)} |",
        f"| 执行失败归因条数（P0-②） | {(snap.get('exec_failures') or {}).get('total', 0)} |",
        f"| 闭环审计记录 / new_failures（P0-③） | {(snap.get('delivery_audit') or {}).get('records', 0)} / {(snap.get('delivery_audit') or {}).get('new_failures', 0)} |",
        f"| 长文路由 route/skip（P2-1） | {(snap.get('longform_router') or {}).get('route', 0)} / {(snap.get('longform_router') or {}).get('skip', 0)} |",
        f"| 输出预算抬升记录（P0-①） | {(snap.get('output_budget') or {}).get('lift_records', 0)} |",
    ]
    ef = snap.get("exec_failures") or {}
    if ef.get("by_tool"):
        lines += ["", "### 执行失败分布（按工具）", "| 工具 | 次数 |", "| --- | --- |"]
        for name, cnt in sorted(ef["by_tool"].items(), key=lambda x: -x[1])[:10]:
            lines.append(f"| {name} | {cnt} |")
    lr = snap.get("longform_router") or {}
    if lr.get("recent_routes"):
        lines += ["", "### 长文路由最近决策（P2-1）", "| 时间 | 目标字数 | 触发原因 | 输出路径 |", "| --- | --- | --- | --- |"]
        for r in lr["recent_routes"]:
            lines.append(f"| {r.get('ts')} | {r.get('goal_chars')} | {r.get('reason')} | {r.get('output_path')} |")
    return "\n".join(lines)


def status() -> dict:
    """给运行时挂载总线用的轻量状态。"""
    return {
        "sources": {name: p.is_file() for name, p in (
            ("app_log", tool_call_audit_path()),
            ("exec_failures", exec_fail_path()),
            ("delivery_audit", delivery_audit_path()),
            ("longform_router", longform_router_path()),
            ("output_budget", output_budget_path()),
        )},
        "window_supported": True,
    }


def _parse_argv(argv: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--") and i + 1 < len(argv) and not argv[i + 1].startswith("--"):
            out[a[2:]] = argv[i + 1]
            i += 2
        elif a.startswith("--"):
            out[a[2:]] = "1"
            i += 1
        else:
            i += 1
    return out


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    opts = _parse_argv(argv)
    snap = snapshot(opts.get("since"), opts.get("until"))
    if opts.get("json"):
        print(json.dumps(snap, ensure_ascii=False, indent=2))
    else:
        print(report_markdown(snap))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
