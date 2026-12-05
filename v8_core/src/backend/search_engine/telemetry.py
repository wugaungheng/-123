"""搜索子系统——可观测性埋点基座（P6.1）。

职责（全部为旁路，绝不改变任何工具对外行为）：
  1. 完整链路事件写入：每次搜索把 query / 改写后 sub_queries / 引擎列表 /
     各引擎条数·延迟·熔断 / 融合后 Top10 / 重排特征 / 用户行为信号占位 /
     满意度信号占位，按天分片落盘到 backend/search_engine/logs/YYYY-MM-DD/
     search_events.jsonl（追加写，线程安全）。
  2. 用户行为/满意度信号写入通道（预留接口，GUI/上层可按需调用）。
  3. replay：给定 query（+ 可选日期）还原当日该 query 的完整记录，供
     search_replay_v2 工具消费。

日志是"只增不改"的旁路数据，埋点任何异常都保持静默（try/except），
绝不影响搜索结果返回，也不回写任何引擎状态。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any
__all__ = ["write_event", "write_user_feedback", "replay"]

# 埋点根目录：backend/search_engine/logs/（按天分片）
LOGS_DIR = Path(__file__).resolve().parent / "logs"

# 日志内保留天数（超过即视为可清理，不自动删除，仅 README 说明）
LOG_RETENTION_DAYS = 30

# 用户行为信号预留字段（暂无实际采集端点，先落占位 null）
USER_SIGNAL_KEYS = ("clicked", "adopted", "copied", "navigated")

# 满意度信号预留字段（显式评分 + 隐式停留时长）
SATISFACTION_KEYS = ("explicit_score", "stay_seconds")

_lock = threading.Lock()


def _utc_ts_iso() -> str:
    """返回本地时间的 ISO 文本（YYYY-MM-DDTHH:MM:SS）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


def _day_dir(day: str | None = None) -> Path:
    """当天分片目录 logs/YYYY-MM-DD/。"""
    day = day or _utc_ts_iso()[:10]
    d = LOGS_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    return d


def _event_file(day: str | None = None) -> Path:
    return _day_dir(day) / "search_events.jsonl"


def _norm_query(query: str) -> str:
    """query 归一化：小写 + 压缩空白，用于 replay 匹配。"""
    return re.sub(r"\s+", " ", (query or "").strip()).lower()


def _json_default(o: Any) -> Any:
    """JSON 序列化兜底（set -> list，其它无法序列化的转 str）。"""
    if isinstance(o, (set, tuple)):
        return list(o)
    return str(o)


def write_event(record: dict[str, Any]) -> str:
    """追加一条链路事件到当日 JSONL，返回 event_id。

    任何异常静默（埋点不得影响检索链路）。
    """
    record = dict(record or {})
    event_id = str(uuid.uuid4())
    record.setdefault("event_id", event_id)
    record.setdefault("ts", _utc_ts_iso())
    record.setdefault("type", "search_event")
    # 预留信号位：确保字段存在（值为 None 表示暂未采集）
    us = record.setdefault("user_signals", {})
    for k in USER_SIGNAL_KEYS:
        us.setdefault(k, None)
    sat = record.setdefault("satisfaction", {})
    for k in SATISFACTION_KEYS:
        sat.setdefault(k, None)
    try:
        line = json.dumps(record, ensure_ascii=False, default=_json_default)
        path = _event_file()
        with _lock:
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:  # noqa: BLE001  埋点必须静默
        pass
    return event_id


def write_user_feedback(
    query: str,
    action: str = "",
    url: str = "",
    explicit_score: float | None = None,
    stay_seconds: float | None = None,
    tool: str = "search_multi_v2",
    **extra: Any,
) -> str:
    """用户行为/满意度信号写入通道（预留，P6 未接入真实端点）。

    真实 GUI/业务侧可在用户点击/采纳/复制/跳转结果、或显式评分/停留时调用
    本函数，把信号与对应 query（+url）关联落盘，供 P7 动态学习消费。
    无信号时各项为 None。
    """
    sat: dict[str, Any] = {"explicit_score": None, "stay_seconds": None}
    if explicit_score is not None:
        sat["explicit_score"] = float(explicit_score)
    if stay_seconds is not None:
        sat["stay_seconds"] = float(stay_seconds)
    record: dict[str, Any] = {
        "type": "user_feedback",
        "query": query,
        "tool": tool,
        "action": action,
        "url": url,
        "user_signals": {
            "clicked": (1 if action == "clicked" else None),
            "adopted": (1 if action == "adopted" else None),
            "copied": (1 if action == "copied" else None),
            "navigated": (1 if action == "navigated" else None),
        },
        "satisfaction": sat,
    }
    record.update(extra)
    return write_event(record)


def replay(query: str, day: str | None = None) -> dict[str, Any]:
    """按 query（+可选日期 YYYY-MM-DD）重放当日完整链路记录。

    返回：
      {"found": bool, "hits": [{type, ts, tool, query, ...原记录字段...}]}
    搜不到时 found=False 且 hits 为空（由工具层转成未命中提示）。
    """
    q = _norm_query(query)
    if not q:
        return {"found": False, "hits": []}
    if day:
        dirs = [LOGS_DIR / str(day)]
    else:
        dirs = sorted(LOGS_DIR.glob("20*/"), reverse=True) if LOGS_DIR.exists() else []
    hits: list[dict[str, Any]] = []
    for d in dirs:
        fp = d / "search_events.jsonl"
        if not fp.exists():
            continue
        prev_day = d.name.replace("-", "")[:8]
        with _lock:
            with fp.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:  # noqa: BLE001
                        continue
                    if _norm_query(rec.get("query", "")) != q:
                        continue
                    rec.setdefault("day", d.name)
                    rec.setdefault("storage_day", prev_day)
                    hits.append(rec)
    hits.sort(key=lambda r: str(r.get("ts", "")), reverse=True)
    return {"found": bool(hits), "hits": hits}
