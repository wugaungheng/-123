# -*- coding: utf-8 -*-
"""memory_enhanced.py —— 记忆系统增强层：写入 → 检索 → 召回（V8 优化项 1）。

设计原则
--------
1. 纯本地：基于 backend/memory/memory.db（memory_entries 表）持久化，
   复用 semantic_index.EmbedderRegistry 做嵌入、KnowledgeGraph 做图检索。
2. 零破坏：只新增 memory_entries 行与 knowledge_graph 实体/边，
   不删除、不覆盖既有记忆；对既有调用链只读兼容。
3. 多路召回：SQL 精确/模糊 + 语义向量 + 知识图谱三路候选，RRF 融合去重。
4. 开关化：config.MEMORY_ENHANCED_ENABLED=False 时入口直接返回空结果。

对外 API
--------
- `enhanced_write(key, payload, tags=None, source="enhanced", kg=None)` → dict
- `enhanced_search(query, top_k=10, kg=None)` → [candidate, ...]
- `enhanced_recall(query, top_k=6, kg=None)` → [(payload, score, source), ...]
- `_open_db(db_path)` / `_default_db_path()`  内部/测试辅助
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any, Optional
__all__ = ["enhanced_enabled", "enhanced_write", "enhanced_search", "enhanced_recall", "list_enhanced"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def enhanced_enabled() -> bool:
    try:
        from .. import config
        return bool(getattr(config, "MEMORY_ENHANCED_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _default_db_path() -> str:
    return os.path.join(PROJECT_ROOT, "backend", "memory", "memory.db")


def _open_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or _default_db_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _embed_text(text: str) -> Optional[bytes]:
    """复用语义索引 EmbedderRegistry 生成向量；不可用时返回 None。"""
    try:
        from .semantic_index import EmbedderRegistry, vec_to_blob
        reg = EmbedderRegistry()
        if not reg.available():
            return None
        vecs = reg.embed([text[:2000]])
        if not vecs:
            return None
        return vec_to_blob(vecs[0])
    except Exception as exc:  # noqa: BLE001
        logger.debug("embed 不可用: %s", exc)
        return None


def _kg() -> Any:
    """惰性加载 KnowledgeGraph（失败返回 None，不阻断主链路）。"""
    try:
        from .knowledge_graph import KnowledgeGraph
        return KnowledgeGraph()
    except Exception as exc:  # noqa: BLE001
        logger.debug("KnowledgeGraph 不可用: %s", exc)
        return None


def enhanced_write(key: str, payload: str, tags: Optional[list] = None,
                   source: str = "enhanced", kg: Optional[Any] = None) -> dict:
    """写入一条增强记忆。

    Args:
        key: 记忆键（dedup_key，建议 stable 主题名，如 "user:project:alpha"）。
        payload: 记忆正文。
        tags: 标签列表（用于分组/压缩/检索）。
        source: 来源标识。
        kg: 可选 KnowledgeGraph 实例；不传则惰性加载。
    Returns:
        {"ok": bool, "entry_id": int, "kg_entity_id": int, "reason": str}
    """
    if not enhanced_enabled():
        return {"ok": False, "entry_id": 0, "kg_entity_id": 0,
                "reason": "MEMORY_ENHANCED_ENABLED=False"}
    key = str(key or "").strip()
    payload = str(payload or "").strip()
    if not key or not payload:
        return {"ok": False, "entry_id": 0, "kg_entity_id": 0,
                "reason": "empty_key_or_payload"}
    tags = [str(t) for t in (tags or []) if str(t).strip()]

    conn = _open_db()
    try:
        meta = {"tags": tags, "source": source}
        blob = _embed_text(key + " " + payload)
        with conn:
            cur = conn.execute(
                "INSERT INTO memory_entries "
                "(entry_type, name, content, source, dedup_key, embedding, "
                " strength, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ("memory_enhanced", key, payload, source, key, blob,
                 1.0, json.dumps(meta, ensure_ascii=False)))
            entry_id = int(cur.lastrowid)
    except sqlite3.OperationalError as exc:
        # 老库缺列时退化为最小写入（不加向量/元数据）
        try:
            with conn:
                cur = conn.execute(
                    "INSERT INTO memory_entries "
                    "(entry_type, name, content, source) VALUES (?, ?, ?, ?)",
                    ("memory_enhanced", key, payload, source))
                entry_id = int(cur.lastrowid)
        except Exception as exc2:  # noqa: BLE001
            logger.warning("增强记忆写入失败: %s", exc2)
            return {"ok": False, "entry_id": 0, "kg_entity_id": 0,
                    "reason": str(exc2)}
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    # 图侧：以 skill/pattern 实体登记，便于关系检索（失败不影响主写入）
    kg_entity_id = 0
    try:
        g = kg if kg is not None else _kg()
        if g is not None:
            kg_entity_id = int(g.add_entity(
                key, "memory_enhanced", payload[:400],
                {"source": source, "tags": tags}))
    except Exception as exc:  # noqa: BLE001
        logger.debug("增强记忆入图谱失败: %s", exc)

    logger.info("增强记忆写入: key=%r entry=%d kg=%d", key[:60], entry_id, kg_entity_id)
    return {"ok": True, "entry_id": entry_id, "kg_entity_id": kg_entity_id,
            "reason": ""}


def _sql_candidates(query: str, top_k: int, conn: sqlite3.Connection) -> list[dict]:
    """通道 1：SQL 检索（name/content LIKE + dedup_key 精确优先）。"""
    q = f"%{query}%"
    rows = conn.execute(
        "SELECT id, entry_type, name, content, source, dedup_key, "
        "strength, created_at, metadata FROM memory_entries "
        "WHERE status='active' AND (name LIKE ? OR content LIKE ? OR dedup_key LIKE ?) "
        "ORDER BY (CASE WHEN dedup_key=? THEN 0 ELSE 1 END), strength DESC, "
        "last_access DESC LIMIT ?",
        (q, q, q, query, top_k * 2)).fetchall()
    out = []
    for r in rows:
        out.append({"id": int(r[0]), "entry_type": r[1], "name": r[2],
                    "content": r[3], "source": r[4], "dedup_key": r[5],
                    "strength": float(r[6] or 1.0), "created_at": r[7],
                    "metadata": r[8]})
    return out


def _semantic_candidates(query: str, top_k: int, conn: sqlite3.Connection) -> list[dict]:
    """通道 2：语义检索（向量余弦 top-K）。"""
    blob = _embed_text(query)
    if not blob:
        return []
    try:
        from .semantic_index import cosine, blob_to_vec
        qv = blob_to_vec(blob)
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, "
            "strength, created_at, metadata, embedding FROM memory_entries "
            "WHERE status='active' AND embedding IS NOT NULL LIMIT 2000").fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("语义通道不可用: %s", exc)
        return []
    scored = []
    for r in rows:
        try:
            ev = blob_to_vec(r[9])
            score = cosine(qv, ev)
        except Exception:  # noqa: BLE001
            continue
        scored.append({"id": int(r[0]), "entry_type": r[1], "name": r[2],
                       "content": r[3], "source": r[4], "dedup_key": r[5],
                       "strength": float(r[6] or 1.0), "created_at": r[7],
                       "metadata": r[8], "semantic_score": score})
    scored.sort(key=lambda x: x["semantic_score"], reverse=True)
    return scored[:top_k]


def _graph_candidates(query: str, top_k: int, kg: Any) -> list[dict]:
    """通道 3：知识图谱检索。"""
    if kg is None:
        return []
    try:
        rows = kg.search_entities(query, entity_type="memory_enhanced",
                                  limit=top_k) or []
    except Exception as exc:  # noqa: BLE001
        logger.debug("图谱通道不可用: %s", exc)
        return []
    out = []
    for r in rows:
        out.append({"id": int(r.get("id", 0)), "entry_type": "memory_enhanced",
                    "name": str(r.get("name", "")),
                    "content": str(r.get("content", "")),
                    "source": "kg", "dedup_key": str(r.get("name", "")),
                    "strength": 1.0, "created_at": str(r.get("created_at", "")),
                    "metadata": r.get("metadata")})
    return out


def _rrf_merge(channels: list[list[dict]], k: int = 60) -> list[tuple[dict, float]]:
    """RRF 融合：score = Σ 1/(rank+1)，按 (name, entry_type) 去重。"""
    merged: dict[tuple, dict] = {}
    scores: dict[tuple, float] = {}
    for chan in channels:
        for rank, cand in enumerate(chan):
            rid = (cand.get("entry_type"), cand.get("name"), cand.get("content"))
            if not rid[1]:
                continue
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (rank + k)
            if rid not in merged:
                merged[rid] = cand
    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    return [(merged[rid], score) for rid, score in ranked]


def enhanced_search(query: str, top_k: int = 10, kg: Optional[Any] = None) -> list[dict]:
    """多路检索候选（不做最终截断排序展示，供 recall 使用）。"""
    if not enhanced_enabled():
        return []
    query = str(query or "").strip()
    if not query:
        return []
    conn = _open_db()
    try:
        ch1 = _sql_candidates(query, top_k, conn)
        ch2 = _semantic_candidates(query, top_k, conn)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    g = kg if kg is not None else _kg()
    ch3 = _graph_candidates(query, top_k, g)
    return _rrf_merge([ch1, ch2, ch3])


def enhanced_recall(query: str, top_k: int = 6, kg: Optional[Any] = None,
                    threshold: float = 0.0) -> list[tuple[dict, float, str]]:
    """增强召回：返回 [(candidate, score, source), ...] 按分数降序。

    threshold 用于冒烟测试收紧（0.0 表示不限制）。
    """
    if not enhanced_enabled():
        return []
    cands = enhanced_search(query, top_k=max(top_k * 3, 6), kg=kg)
    out = []
    for cand, score in cands:
        src = str(cand.get("source") or "unknown")
        out.append((cand, round(score, 4), src))
        if len(out) >= top_k:
            break
    return out


def list_enhanced(limit: int = 50) -> list[dict]:
    """列出增强记忆条目（调试/盘点用）。"""
    conn = _open_db()
    try:
        rows = conn.execute(
            "SELECT id, entry_type, name, content, source, dedup_key, strength, "
            "created_at, metadata FROM memory_entries "
            "WHERE entry_type='memory_enhanced' AND status='active' "
            "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return [{"id": int(r[0]), "entry_type": r[1], "name": r[2], "content": r[3],
             "source": r[4], "dedup_key": r[5], "strength": float(r[6] or 1.0),
             "created_at": r[7], "metadata": r[8]} for r in rows]
