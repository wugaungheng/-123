# -*- coding: utf-8 -*-
"""P3 时序重排 —— 召回层组合逻辑（新文件，2026-09-26）。

职责：把 ``temporal_graph`` 的纯函数编排成检索可直接消费的结构。
本模块不访问数据库、不依赖 config，全部参数由调用方（``knowledge_graph``）注入，
因此可在开关关闭时被完全旁路（调用方不进入本模块即等价于改造前）。

引用位置：
  * ``knowledge_graph._p3_apply_temporal``  —— :func:`rescore_semantic` + :func:`gate_semantic`
  * ``knowledge_graph._p3_hybrid_temporal`` —— :func:`time_channel_ranks` + :func:`gate_pool`
"""
from typing import Any, Optional

try:  # 包内引用（生产路径）
    from .temporal_graph import is_closed, parse_ts, now_utc
except Exception:  # noqa: BLE001  # 兜底：脚本/独立运行
    from backend.memory.temporal_graph import is_closed, parse_ts, now_utc  # type: ignore

__all__ = ["rescore_semantic", "time_channel_ranks", "gate_semantic", "gate_pool"]


def rescore_semantic(scored: Any, weight: Any = 0.25, halflife_days: Any = 180.0,
                     floor: Any = 0.85, tables: Any = ("memory",), now=None) -> list:
    """P3-2：对 ``(score, eid, name, etype, content, created, table, seq)`` 元组重打时分。

    * 仅对 ``table in tables`` 的行乘时序权重（默认只动 memory 行，entity 行原样）；
    * 时间缺失的行由 ``weight_score`` 返回原分（不惩罚）；
    * 元组结构 / 下标语义与改造前完全一致，仅第 0 位分值被重算。
    """
    if weight is None:
        return list(scored)
    allow = tuple(tables or ("memory",))
    out = []
    for row in scored or []:
        try:
            score, eid, name, etype, content, created, table, seq = row
        except Exception:  # noqa: BLE001
            out.append(row)
            continue
        if str(table) not in allow:
            out.append(row)
            continue
        factor = _factor(created, halflife_days, floor, now)
        try:
            base = float(score or 0.0)
        except Exception:  # noqa: BLE001
            base = 0.0
        try:
            w = max(0.0, min(1.0, float(weight)))
        except Exception:  # noqa: BLE001
            w = 0.0
        out.append((base * (1.0 - w + w * factor), eid, name, etype, content,
                    created, table, seq))
    return out


def _factor(created_at: Any, halflife_days: Any, floor: Any, now) -> float:
    try:
        from .temporal_graph import recency_factor
    except Exception:  # noqa: BLE001
        from backend.memory.temporal_graph import recency_factor  # type: ignore
    return recency_factor(created_at, halflife_days, floor, now)


def time_channel_ranks(candidates: Any, now=None, only_with_ts: bool = True,
                       tiebreak_by_id: bool = True) -> dict:
    """P3-3：时效通道排名（时间倒序；时间缺失者不参与投票）。

    candidates: 可迭代 ``(key, item)`` 或含 ``id``/``created_at`` 的 dict 序列。
    返回 ``{key: rank}``（rank 从 1 开始，越小越新）。
    """
    import datetime as _dt
    rows = []
    for entry in candidates or []:
        if isinstance(entry, tuple) and len(entry) == 2:
            key, item = entry
        else:
            key, item = None, entry
        if not isinstance(item, dict):
            continue
        ts = parse_ts(item.get("created_at"))
        if ts is None and only_with_ts:
            continue
        try:
            ident = int(item.get("id") or 0)
        except Exception:  # noqa: BLE001
            ident = 0
        if key is None:
            key = item.get("key") or "%s:%s" % (item.get("source") or "memory", ident)
        # 时间缺失（仅 only_with_ts=False 时才会出现）排在最后，按 id 兜底
        rank_key = ts if ts is not None else _dt.datetime.min
        rows.append((key, rank_key, ident if tiebreak_by_id else 0))
    rows.sort(key=lambda x: (x[1], x[2]), reverse=True)
    return {key: idx for idx, (key, _ts, _ident) in enumerate(rows, 1)}


def gate_semantic(scored: Any, marks: Any, mode: str = "shadow",
                  intent: bool = False) -> tuple:
    """P3-4：语义候选的失效过滤。

    * marks: ``{id: (valid_from, valid_to)}``；未登记的行视为"开窗"（不过滤）；
    * intent=True（查询含回溯意图）→ 完全不过滤（只统计）；
    * mode='shadow' → 只统计不过滤（不改变结果）；'enforce' → 真剔除。
    返回 ``(rows, would_drop_ids, dropped_ids)``。
    """
    rows = list(scored or [])
    expired = []
    for row in rows:
        try:
            eid = int(row[1])
        except Exception:  # noqa: BLE001
            continue
        window = marks.get(eid)
        if window and is_closed(window[1] if isinstance(window, (tuple, list))
                                else None):
            expired.append(eid)
    if intent or str(mode) != "enforce" or not expired:
        return rows, expired, []
    bad = set(expired)
    kept = [row for row in rows
            if not _row_id_in(row, bad)]
    return kept, expired, expired


def _row_id_in(row: Any, bad: set) -> bool:
    try:
        return int(row[1]) in bad
    except Exception:  # noqa: BLE001
        return False


def gate_pool(pool: Any, marks: Any, mode: str = "shadow",
              intent: bool = False) -> tuple:
    """P3-4：RRF 池内失效条目剔除。

    只剔除 ``source == 'memory'`` 且窗口已关闭的条目；entity 行无窗口语义，保留。
    返回 ``(pool, would_drop_keys, dropped_keys)``；shadow 档不真剔除（保持池原样）。
    **原地修改传入的 pool**（调用方可见），避免拷贝导致剔除失效。
    """
    pool = pool if pool is not None else {}
    expired = []
    for key, ent in pool.items():
        try:
            item = ent.get("item") or {}
            if str(item.get("source") or "memory") != "memory":
                continue
            eid = int(item.get("id") or 0)
        except Exception:  # noqa: BLE001
            continue
        window = marks.get(eid)
        if window and is_closed(window[1] if isinstance(window, (tuple, list))
                                else None):
            expired.append(key)
    if intent or str(mode) != "enforce" or not expired:
        return pool, expired, []
    for key in expired:
        pool.pop(key, None)
    return pool, expired, expired
