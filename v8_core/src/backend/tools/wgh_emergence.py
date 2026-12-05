"""wgh_emergence: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# backend/tools/wgh_emergence.py
# WGH 涌现发现模块（V3 深化 2026-10-23）
# 职责：扫描历史探索记录（proposal_apply.jsonl / curiosity_log.jsonl /
#       curiosity_verify_log.jsonl），自动检测并输出涌现事件。
# 事件类型：
#   new_type_first_seen        新改进类型首次出现（此前未出现过的模板/类别）
#   distribution_shift         改进类型分布结构性变化（某类占比突变）
#   convergence_same_target    同目标多轮收敛（同一文件多次改进趋向稳定）
#   unexpected_success         意外成功（低好奇心评分但写回成功）
# 输出：sandbox/v8_code_sandbox/emergence_events.json（结构化为
#       {scanned_at, event_count, events:[{type, ts, evidence, files}]}）
# 安全：全程只读原始记录，绝不修改历史 jsonl；事件文件每次扫描重算覆盖。
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List
__all__ = ["detect_new_type_first_seen", "detect_distribution_shift", "detect_convergence_same_target", "detect_unexpected_success", "scan_emergence", "save_emergence_events", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SANDBOX_DIR = PROJECT_ROOT / "sandbox" / "v8_code_sandbox"
CURIOSITY_LOG = SANDBOX_DIR / "curiosity_log.jsonl"
VERIFY_LOG = SANDBOX_DIR / "curiosity_verify_log.jsonl"
PROPOSAL_LOG = SANDBOX_DIR / "proposal_apply.jsonl"
EMERGENCE_EVENTS = SANDBOX_DIR / "emergence_events.json"

# 分布突变判定阈值：最新窗口与历史占比差达到该值即判定
SHIFT_THRESHOLD = 0.30
# 收敛判定阈值：同一目标改进次数达到该值
CONVERGE_MIN_HITS = 3
# 意外成功评分阈值：top_targets 中低于该分数（或低于中位数）的目标
LOW_SCORE = 20.0


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """读取 jsonl 全部行（只读，损坏行跳过）。"""
    rows: List[Dict[str, Any]] = []
    try:
        if not path.exists():
            return rows
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        return []
    return rows


def _event(etype: str, ts: str, evidence: str, files: List[str]) -> Dict[str, Any]:
    return {"type": etype, "ts": ts, "evidence": evidence, "files": files}


def _target_rel(item: Dict[str, Any]) -> str:
    """从条目中提取目标相对路径，兼容 explore/writeback/verify/proposal。"""
    t = item.get("target")
    if t:
        return str(t)
    for tgt in (item.get("top_targets") or []):
        rel = tgt.get("rel")
        if rel:
            return str(rel)
    return "--"


def detect_new_type_first_seen(verify_rows: List[Dict[str, Any]],
                               prop_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """新改进类型首次出现：按时间排序后，此前未出现过的 kind 首次出现。"""
    seq: List[Dict[str, Any]] = []
    for r in verify_rows:
        if r.get("kind"):
            seq.append({"ts": r.get("ts", ""), "kind": r.get("kind"),
                        "target": _target_rel(r), "ok": r.get("ok")})
    for r in prop_rows:
        # proposal 无 kind 字段，跳过；类型序列以 verify_log 为准
        continue
    seq.sort(key=lambda x: str(x.get("ts", "")))
    seen: set = set()
    events: List[Dict[str, Any]] = []
    for s in seq:
        k = s["kind"]
        if k not in seen:
            seen.add(k)
            ev_files = [s["target"]] if s["target"] != "--" else []
            events.append(_event(
                "new_type_first_seen", str(s["ts"]),
                "改进类型 " + str(k) + " 首次出现（目标 " + str(s["target"]) +
                "，验证 " + ("通过" if s.get("ok") else "失败") + "）", ev_files))
    return events


def detect_distribution_shift(verify_rows: List[Dict[str, Any]],
                              window: int = 5) -> List[Dict[str, Any]]:
    """改进类型分布结构性变化：最近 window 条 vs 此前全部，某类占比突变。"""
    kinds = [str(r.get("kind")) for r in verify_rows if r.get("kind")]
    if len(kinds) < window + 3:
        return []
    hist = kinds[:-window]
    win = kinds[-window:]
    events: List[Dict[str, Any]] = []
    for k in sorted(set(hist) | set(win)):
        h_ratio = hist.count(k) / len(hist)
        w_ratio = win.count(k) / len(win)
        if abs(w_ratio - h_ratio) >= SHIFT_THRESHOLD:
            latest = verify_rows[-1]
            files = sorted({str(_target_rel(r)) for r in verify_rows[-window:]
                            if str(r.get("kind")) == k})
            events.append(_event(
                "distribution_shift", str(latest.get("ts", "")),
                "类型 " + str(k) + " 占比从历史 " + str(round(h_ratio * 100)) +
                "% 变为最近窗口 " + str(round(w_ratio * 100)) +
                "%（窗口 " + str(window) + " 条），分布结构突变", files))
    return events


def detect_convergence_same_target(verify_rows: List[Dict[str, Any]],
                                   prop_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """同目标多轮收敛：同一目标改进次数 >= CONVERGE_MIN_HITS，且末轮验证通过。"""
    by_target: Dict[str, List[Dict[str, Any]]] = {}
    for r in verify_rows:
        rel = _target_rel(r)
        if rel != "--":
            by_target.setdefault(rel, []).append(r)
    for r in prop_rows:
        rel = _target_rel(r)
        if rel != "--":
            by_target.setdefault(rel, []).append(r)

    events: List[Dict[str, Any]] = []
    for rel, rows in by_target.items():
        if len(rows) < CONVERGE_MIN_HITS:
            continue
        seq = sorted(rows, key=lambda x: str(x.get("ts", "")))
        last = seq[-1]
        ok_flag = last.get("ok") is True or last.get("applied") is True
        if ok_flag:
            patch_ids = [str(r.get("patch_id", "-")) for r in rows if r.get("patch_id")]
            events.append(_event(
                "convergence_same_target", str(last.get("ts", "")),
                "同一目标 " + rel + " 共 " + str(len(rows)) +
                " 轮改进后收敛（末轮验证/写回成功；patch " +
                ",".join(patch_ids[-3:]) + "）", [rel]))
    return events


def detect_unexpected_success(curiosity_rows: List[Dict[str, Any]],
                              prop_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """意外成功：探索阶段低好奇心评分目标，后续出现写回成功。"""
    low_scored: Dict[str, Dict[str, Any]] = {}
    for r in curiosity_rows:
        if r.get("phase") != "explore":
            continue
        for tgt in (r.get("top_targets") or []):
            rel = tgt.get("rel")
            score = tgt.get("score", 0) or 0
            try:
                score = float(score)
            except Exception:  # noqa: BLE001
                continue
            if rel and score < LOW_SCORE:
                low_scored.setdefault(str(rel), {"score": score, "ts": r.get("ts", "")})

    events: List[Dict[str, Any]] = []
    for rel, info in low_scored.items():
        hit = [p for p in prop_rows if _target_rel(p) == rel and p.get("applied") is True]
        if hit:
            last = hit[-1]
            events.append(_event(
                "unexpected_success", str(last.get("ts", "")),
                "低好奇心评分目标 " + rel + "（评分 " + str(round(info["score"], 1)) +
                " < " + str(LOW_SCORE) + "）意外写回成功（patch " +
                str(last.get("patch_id", "--")) + "）", [rel]))
    return events


def scan_emergence() -> Dict[str, Any]:
    """扫描全部历史记录，聚合四类涌现事件（只读）。"""
    curiosity_rows = _read_jsonl(CURIOSITY_LOG)
    verify_rows = _read_jsonl(VERIFY_LOG)
    prop_rows = _read_jsonl(PROPOSAL_LOG)

    events: List[Dict[str, Any]] = []
    events.extend(detect_new_type_first_seen(verify_rows, prop_rows))
    events.extend(detect_distribution_shift(verify_rows))
    events.extend(detect_convergence_same_target(verify_rows, prop_rows))
    events.extend(detect_unexpected_success(curiosity_rows, prop_rows))

    # 按时间排序，类型分组合并输出
    events.sort(key=lambda x: str(x.get("ts", "")))
    result = {
        "scanned_at": __import__("datetime").datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "sources": {
            "curiosity_log.jsonl": len(curiosity_rows),
            "curiosity_verify_log.jsonl": len(verify_rows),
            "proposal_apply.jsonl": len(prop_rows),
        },
        "event_count": len(events),
        "events": events,
    }
    return result


def save_emergence_events(result: Dict[str, Any]) -> Path:
    """落盘 emergence_events.json（覆盖式，原始记录不变）。"""
    EMERGENCE_EVENTS.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return EMERGENCE_EVENTS


def main() -> None:
    result = scan_emergence()
    path = save_emergence_events(result)
    print("扫描完成，事件数：" + str(result["event_count"]))
    print("输出：" + str(path))
    for ev in result["events"]:
        print("  [" + ev["type"] + "] " + ev["ts"] + " - " + ev["evidence"])


if __name__ == "__main__":
    main()
