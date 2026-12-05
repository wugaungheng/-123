# -*- coding: utf-8 -*-
"""memory_compressor.py —— 记忆压缩摘要（V8 优化项 1）。

功能
----
- 按主题（tags 交集 / dedup_key 前缀）对多条增强记忆做压缩摘要；
- 压缩动作零删除：原条目标记 status='compressed'、原文移入
  metadata._prev_content，生成 summary 条目（entry_type='memory_compressed'，
  metadata.source_keys 记录被压缩条目 id 列表）；
- 支持解压 expand()：把摘要条目标记 archived、恢复原文到原条目。

对外 API
--------
- `compress(keys, max_tokens=400, group_by="prefix")` → {"groups": N, "detail": [...]}
- `list_compressed(limit=50)` → [summary 条目, ...]
- `expand(summary_id)` → {"restored": N, "detail": [...]}
- `_open_db()` / `_default_db_path()`  内部/测试辅助
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from typing import Any, Optional
__all__ = ["compress", "list_compressed", "expand"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

_MAX_TOKENS_DEFAULT = 400


def _default_db_path() -> str:
    return os.path.join(PROJECT_ROOT, "backend", "memory", "memory.db")


def _open_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or _default_db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _truncate(text: str, max_tokens: int) -> str:
    """按字符预算近似截断（中文按字、英文按词估算）。"""
    text = str(text or "").strip()
    if not text:
        return ""
    if max_tokens <= 0:
        return text
    budget = max_tokens * 2  # 字符预算（中英混排近似）
    if len(text) <= budget:
        return text
    return text[:budget] + " ……（已压缩）"


def _group_key(entry: dict, group_by: str) -> str:
    """分组键：prefix 取 dedup_key 首段（: 或 / 分隔）；tags 取首个标签。"""
    dk = str(entry.get("dedup_key") or entry.get("name") or "")
    if group_by == "tags":
        try:
            meta = json.loads(entry.get("metadata") or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        tags = meta.get("tags") or []
        return str(tags[0]) if tags else dk
    seg = re.split(r"[:/]", dk)[0]
    return seg or dk


def _candidate_rows(conn: sqlite3.Connection, keys: Optional[list] = None,
                    limit: int = 2000) -> list[dict]:
    if keys:
        marks = ",".join("?" for _ in keys)
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, "
            "strength, status, metadata, created_at FROM memory_entries "
            f"WHERE status='active' AND entry_type='memory_enhanced' "
            f"AND dedup_key IN ({marks}) LIMIT ?",
            (*keys, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, "
            "strength, status, metadata, created_at FROM memory_entries "
            "WHERE status='active' AND entry_type='memory_enhanced' "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        out.append({"id": int(r[0]), "entry_type": r[1], "name": r[2],
                    "content": r[3], "source": r[4], "dedup_key": r[5],
                    "strength": float(r[6] or 1.0), "status": r[7],
                    "metadata": r[8], "created_at": r[9]})
    return out


def compress(keys: Optional[list] = None, max_tokens: int = _MAX_TOKENS_DEFAULT,
             group_by: str = "prefix", limit: int = 2000) -> dict:
    """压缩摘要。

    Args:
        keys: 限定 dedup_key 列表；None 表示压缩全部增强记忆。
        max_tokens: 摘要长度预算（字符近似）。
        group_by: 分组方式 "prefix"（dedup_key 首段）或 "tags"。
    Returns:
        {"groups": N, "compressed_entries": M, "summaries": [...]}
    """
    conn = _open_db()
    try:
        rows = _candidate_rows(conn, keys, limit)
        groups: dict[str, list[dict]] = {}
        for e in rows:
            g = _group_key(e, group_by)
            groups.setdefault(g, []).append(e)

        summaries = []
        total_compressed = 0
        with conn:
            for g, entries in sorted(groups.items()):
                ids = [int(e["id"]) for e in entries]
                titles = "\n".join(f"- {e['name']}: {str(e['content'])[:200]}"
                                   for e in entries)
                digest = _truncate(titles, max_tokens)
                meta = {"group": g, "source_keys": ids,
                        "group_by": group_by, "count": len(ids)}
                conn.execute(
                    "INSERT INTO memory_entries "
                    "(entry_type, name, content, source, dedup_key, status, "
                    "metadata, strength) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("memory_compressed", f"summary:{g}", digest, "compressor",
                     f"summary:{g}", "active",
                     json.dumps(meta, ensure_ascii=False), 1.0))
                summary_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
                for e in entries:
                    e_meta = {}
                    try:
                        e_meta = json.loads(e.get("metadata") or "{}")
                    except Exception:  # noqa: BLE001
                        e_meta = {}
                    e_meta["_prev_content"] = e.get("content") or ""
                    e_meta["_compressed_by"] = summary_id
                    conn.execute(
                        "UPDATE memory_entries SET status='compressed', "
                        "metadata=?, updated_at=datetime('now') WHERE id=?",
                        (json.dumps(e_meta, ensure_ascii=False), e["id"]))
                summaries.append({"summary_id": summary_id, "group": g,
                                  "source_ids": ids, "digest": digest})
                total_compressed += len(ids)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    logger.info("记忆压缩: groups=%d entries=%d", len(summaries), total_compressed)
    return {"groups": len(summaries), "compressed_entries": total_compressed,
            "summaries": summaries}


def list_compressed(limit: int = 50) -> list[dict]:
    conn = _open_db()
    try:
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, "
            "strength, status, metadata, created_at FROM memory_entries "
            "WHERE entry_type='memory_compressed' AND status='active' "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return [{"id": int(r[0]), "entry_type": r[1], "name": r[2], "content": r[3],
             "source": r[4], "dedup_key": r[5], "strength": float(r[6] or 1.0),
             "status": r[7], "metadata": r[8], "created_at": r[9]} for r in rows]


def expand(summary_id: int) -> dict:
    """解压：把 summary 标记 archived，恢复各源条目原文与 active 状态。

    Returns:
        {"restored": N, "detail": [{"id", "name"}]}
    """
    conn = _open_db()
    detail = []
    try:
        row = conn.execute(
            "SELECT id, metadata FROM memory_entries "
            "WHERE entry_type='memory_compressed' AND id=?", (int(summary_id),)
        ).fetchone()
        if not row:
            return {"restored": 0, "detail": [], "reason": "summary_not_found"}
        meta = {}
        try:
            meta = json.loads(row[1] or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        source_ids = meta.get("source_keys") or []
        with conn:
            for eid in source_ids:
                erow = conn.execute(
                    "SELECT id, name, metadata FROM memory_entries WHERE id=?",
                    (int(eid),)).fetchone()
                if not erow:
                    continue
                e_meta = {}
                try:
                    e_meta = json.loads(erow[2] or "{}")
                except Exception:  # noqa: BLE001
                    e_meta = {}
                prev = e_meta.pop("_prev_content", None)
                e_meta.pop("_compressed_by", None)
                conn.execute(
                    "UPDATE memory_entries SET status='active', content=?, "
                    "metadata=?, updated_at=datetime('now') WHERE id=?",
                    (prev if prev is not None else "", 
                     json.dumps(e_meta, ensure_ascii=False), int(eid)))
                detail.append({"id": int(eid), "name": erow[1]})
            conn.execute(
                "UPDATE memory_entries SET status='archived', "
                "updated_at=datetime('now') WHERE id=?",
                (int(summary_id),))
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return {"restored": len(detail), "detail": detail, "reason": ""}
