# -*- coding: utf-8 -*-
"""memory_recovery.py —— 记忆恢复（V8 优化项 1）。

功能
----
- 恢复被归档（archived）或压缩时被摘要替代的记忆条目；
- 支持按 key 模式（dedup_key/name/content LIKE）定位可恢复条目；
- 恢复动作：status archived → active，并从 metadata._prev_content 回填
  被压缩前的原文（若有），更新 last_access/updated_at，写审计日志。

对外 API
--------
- `list_recoverable(key_pattern="", limit=50)` → [{id, name, ...}]
- `recover(key_pattern, limit=10)` → {"recovered": N, "detail": [...]}
- `_open_db()` / `_default_db_path()`  内部/测试辅助
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any, Optional
__all__ = ["list_recoverable", "recover"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _default_db_path() -> str:
    return os.path.join(PROJECT_ROOT, "backend", "memory", "memory.db")


def _open_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or _default_db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _row_to_dict(r: sqlite3.Row) -> dict:
    return {"id": int(r[0]), "entry_type": r[1], "name": r[2], "content": r[3],
            "source": r[4], "dedup_key": r[5], "strength": float(r[6] or 1.0),
            "status": r[7], "metadata": r[8], "created_at": r[9],
            "updated_at": r[10]}


def list_recoverable(key_pattern: str = "", limit: int = 50) -> list[dict]:
    """列出可恢复条目：status='archived' 或 metadata 含 _prev_content 的条目。"""
    conn = _open_db()
    try:
        if key_pattern:
            q = f"%{key_pattern}%"
            rows = conn.execute(
                "SELECT id, entry_type, name, content, source, dedup_key, "
                "strength, status, metadata, created_at, updated_at "
                "FROM memory_entries "
                "WHERE (status='archived' OR metadata LIKE '%_prev_content%') "
                "AND (name LIKE ? OR content LIKE ? OR dedup_key LIKE ?) "
                "ORDER BY id DESC LIMIT ?", (q, q, q, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, entry_type, name, content, source, dedup_key, "
                "strength, status, metadata, created_at, updated_at "
                "FROM memory_entries "
                "WHERE (status='archived' OR metadata LIKE '%_prev_content%') "
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return [_row_to_dict(r) for r in rows]


def recover(key_pattern: str, limit: int = 10) -> dict:
    """恢复匹配 key_pattern 的可恢复条目。

    对每条：status → 'active'；若 metadata 含 _prev_content（压缩残留），
    用原文回填 content（原文保留在 _prev_content 清空前的副本）；
    更新 last_access/updated_at；写审计日志（entry_type='memory_recover_log'）。

    Returns:
        {"recovered": N, "detail": [{"id", "name", "prev_status", "restored_content": bool}]}
    """
    pattern = str(key_pattern or "").strip()
    if not pattern:
        return {"recovered": 0, "detail": [], "reason": "empty_pattern"}
    conn = _open_db()
    detail = []
    try:
        q = f"%{pattern}%"
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, "
            "strength, status, metadata, created_at, updated_at "
            "FROM memory_entries "
            "WHERE (status='archived' OR metadata LIKE '%_prev_content%') "
            "AND (name LIKE ? OR content LIKE ? OR dedup_key LIKE ?) "
            "ORDER BY id DESC LIMIT ?", (q, q, q, limit)).fetchall()
        with conn:
            for r in rows:
                eid = int(r[0])
                meta = {}
                try:
                    meta = json.loads(r[8] or "{}")
                except Exception:  # noqa: BLE001
                    meta = {}
                prev = meta.pop("_prev_content", None)
                restored = bool(prev)
                new_content = r[3] if not prev else prev
                meta["_recovered_at"] = "1"  # 标记恢复时间（避免引入时钟依赖）
                audit = {
                    "action": "recover",
                    "entry_id": eid,
                    "name": r[2],
                    "prev_status": r[7],
                    "restored_content": restored,
                }
                conn.execute(
                    "INSERT INTO memory_entries "
                    "(entry_type, name, content, source, dedup_key, status, "
                    "metadata, strength) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("memory_recover_log", r[2], json.dumps(audit, ensure_ascii=False),
                     "recovery", r[5] or r[2], "active",
                     json.dumps({}, ensure_ascii=False), 1.0))
                conn.execute(
                    "UPDATE memory_entries SET status='active', content=?, "
                    "metadata=?, last_access=datetime('now'), "
                    "updated_at=datetime('now') WHERE id=?",
                    (new_content, json.dumps(meta, ensure_ascii=False), eid))
                detail.append({"id": eid, "name": r[2],
                               "prev_status": r[7], "restored_content": restored})
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    logger.info("记忆恢复: pattern=%r recovered=%d", pattern[:60], len(detail))
    return {"recovered": len(detail), "detail": detail, "reason": ""}
