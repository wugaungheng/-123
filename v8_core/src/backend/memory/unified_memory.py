# -*- coding: utf-8 -*-
"""统一记忆系统（V8 整合升级 阶段8）。

整合四类记忆源：
  - short     短期记忆：memory_entries 活跃条目按最近写入排序
  - long      长期记忆：memory_entries 含归档沉淀（include_archived=True）
  - experience经验记忆：memory/evolution/experiences.json 关键词过滤
  - graph     知识图谱：KnowledgeGraph.search_hybrid（语义+关键词+关系桥接）

对外提供统一 query() 接口（memory_type: all/short/long/experience/graph），
并提供 remember() / remember_experience() 写入入口，供 cognitive.py 可选接入。

约束：只新增不删除；不改变既有模块行为；所有数据源均为真实落盘存储。
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["UnifiedMemory"]

logger = logging.getLogger(__name__)


class UnifiedMemory:
    """统一记忆系统：聚合短期/长期/经验/图谱记忆，提供统一查询接口。"""

    def __init__(
        self,
        db_path: Optional[str] = None,
        experiences_file: Optional[str] = None,
        verbose: bool = True,
    ) -> None:
        self.db_path = db_path
        self.verbose = verbose
        self._kg: Any = None
        if experiences_file:
            self.experiences_file = Path(experiences_file)
        else:
            try:
                from backend.evolution.experience_memory import EXPERIENCES_FILE
                self.experiences_file = Path(EXPERIENCES_FILE)
            except Exception:  # noqa: BLE001
                root = Path(__file__).resolve().parent.parent.parent
                self.experiences_file = (
                    root / "memory" / "evolution" / "experiences.json"
                )

    # ------------------------------------------------------------------
    # 内部数据源
    # ------------------------------------------------------------------
    def _get_kg(self) -> Any:
        """懒加载 KnowledgeGraph（保持与既有召回链路同一数据源）。"""
        if self._kg is None:
            from backend.memory.knowledge_graph import KnowledgeGraph
            self._kg = KnowledgeGraph(db_path=self.db_path)
        return self._kg

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[UnifiedMemory] {msg}")

    def _load_experiences(self) -> List[Dict[str, Any]]:
        try:
            with open(self.experiences_file, encoding="utf-8") as f:
                lib = json.load(f)
            return lib.get("experiences", []) or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("UnifiedMemory 读取经验库失败: %s", exc)
            return []

    # ------------------------------------------------------------------
    # 分源查询
    # ------------------------------------------------------------------
    def _query_short(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """短期记忆：活跃条目关键词召回，按最近写入优先。"""
        kg = self._get_kg()
        rows = kg.search_memory(text, limit=max(limit * 3, 10))
        rows = sorted(
            rows, key=lambda r: str(r.get("created_at") or ""), reverse=True
        )
        return rows[:limit]

    def _query_long(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """长期记忆：多源聚合召回（memory_entries 含归档 + 知识图谱实体）。

        P1（2026-10-13）修复：原实现依赖整串 LIKE（search_memory），查询词
        与条目文本无连续子串重叠时恒为空；现按空白/标点切词后逐词 OR 召回
        （任一词命中即召回），并追加 entities 关键词召回，保证长期记忆真正
        参与决策召回。
        """
        kg = self._get_kg()
        conn = getattr(kg, "_conn", None)
        words = [w for w in re.split(r"[\s,，。;；:：/、()（）]+", str(text or ""))
                 if w.strip()]
        out: List[Dict[str, Any]] = []
        seen: set = set()

        def _push(row: Dict[str, Any], source: str) -> None:
            _id = row.get("id")
            _k = (source, int(_id) if _id is not None
                  else str(row.get("name") or "") + str(row.get("content") or ""))
            if _k in seen:
                return
            seen.add(_k)
            row["_long_source"] = source
            out.append(row)

        if conn is not None and words:
            # 记忆条目路：active + archived 全量，逐词 OR，长期层/归档优先
            _clauses = []
            _params: list = []
            for w in words:
                _clauses.append("(name LIKE ? OR content LIKE ?)")
                _params += [f"%{w}%", f"%{w}%"]
            _sql = ("SELECT id, entry_type, name, content, source, strength, "
                    "layer, status, created_at, last_access, metadata "
                    "FROM memory_entries WHERE (" + " OR ".join(_clauses) + ") "
                    "ORDER BY (layer='long_term') DESC, "
                    "(status='archived') DESC, COALESCE(last_access, created_at) DESC "
                    "LIMIT ?")
            _params.append(int(max(limit * 3, 10)))
            try:
                with (kg._lock if hasattr(kg, "_lock")
                       else contextlib.nullcontext()):
                    for row in conn.execute(_sql, _params).fetchall():
                        _push(dict(zip(
                            ["id", "entry_type", "name", "content", "source",
                             "strength", "layer", "status", "created_at",
                             "last_access", "metadata"], row)), "memory")
            except Exception as exc:  # noqa: BLE001
                logger.debug("UnifiedMemory._query_long 记忆路跳过: %s", exc)
            # 实体路：entities 逐词 OR
            try:
                _ec = []
                _ep: list = []
                for w in words:
                    _ec.append("(name LIKE ? OR content LIKE ?)")
                    _ep += [f"%{w}%", f"%{w}%"]
                _esql = ("SELECT id, name, entity_type, content FROM entities "
                         "WHERE (" + " OR ".join(_ec) + ") LIMIT ?")
                _ep.append(int(max(limit * 2, 6)))
                with (kg._lock if hasattr(kg, "_lock")
                       else contextlib.nullcontext()):
                    for row in conn.execute(_esql, _ep).fetchall():
                        _push(dict(zip(["id", "name", "entity_type", "content"],
                                       row)), "entity")
            except Exception as exc:  # noqa: BLE001
                logger.debug("UnifiedMemory._query_long 实体路跳过: %s", exc)
        else:
            # 无连接或空查询：回退原 search_memory 语义
            try:
                for row in kg.search_memory(text, limit=max(limit * 3, 10),
                                            include_archived=True):
                    _push(row, "memory")
            except Exception as exc:  # noqa: BLE001
                logger.debug("UnifiedMemory._query_long 回退跳过: %s", exc)

        def _rank(r: Dict[str, Any]) -> tuple:
            layer = str(r.get("layer") or "")
            status = str(r.get("status") or "")
            _lt = 0 if (layer == "long_term" or status == "archived") else 1
            _ts = str(r.get("created_at") or r.get("updated_at") or "")
            return (_lt, _ts)
        out.sort(key=_rank)
        return out[:limit]

    def _query_experience(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """经验记忆：experiences.json 关键词匹配打分。"""
        q = (text or "").strip().lower()
        toks = [t for t in q.split() if t]
        scored: List[tuple] = []
        for rec in self._load_experiences():
            blob = " ".join(
                str(rec.get(k, "")) for k in (
                    "task", "task_description", "final_result", "domain",
                    "tool_used", "source")
            ).lower()
            score = sum(1 for t in toks if t in blob)
            if toks and score == 0:
                continue
            scored.append((score, str(rec.get("ts") or ""), rec))
        scored.sort(key=lambda x: (-x[0], x[1]), reverse=False)
        return [r for _, _, r in scored[:limit]]

    def _query_graph(self, text: str, limit: int = 5) -> List[Dict[str, Any]]:
        """知识图谱：语义 + 关键词 + 关系桥接三路混合召回。"""
        kg = self._get_kg()
        return kg.search_hybrid(text, limit=limit)

    # ------------------------------------------------------------------
    # 统一查询接口
    # ------------------------------------------------------------------
    def query(
        self,
        text: str,
        memory_type: str = "all",
        limit: int = 5,
    ) -> Dict[str, Any]:
        """统一记忆查询。

        :param text:        查询文本
        :param memory_type: all / short / long / experience / graph
        :param limit:       每类返回条数上限
        :return: {short, long, experience, graph, counts, success}
        """
        result: Dict[str, Any] = {"query": text, "memory_type": memory_type}
        if memory_type in ("all", "short"):
            result["short"] = self._query_short(text, limit=limit)
        if memory_type in ("all", "long"):
            result["long"] = self._query_long(text, limit=limit)
        if memory_type in ("all", "experience"):
            result["experience"] = self._query_experience(text, limit=limit)
        if memory_type in ("all", "graph"):
            result["graph"] = self._query_graph(text, limit=limit)
        result["counts"] = {
            k: len(v) for k, v in result.items()
            if k in ("short", "long", "experience", "graph")
        }
        result["success"] = bool(sum(result["counts"].values()))
        return result

    # ------------------------------------------------------------------
    # 写入入口
    # ------------------------------------------------------------------
    def remember(
        self,
        name: str,
        content: str,
        entry_type: str = "memory",
        layer: Optional[str] = None,
    ) -> Dict[str, Any]:
        """写入一条短期/长期记忆（底层走 KnowledgeGraph.add_memory）。"""
        kg = self._get_kg()
        try:
            rec = kg.add_memory(entry_type=entry_type, name=name, content=content)
            if layer and rec.get("id"):
                kg.set_memory_layer(rec["id"], layer)
            self._log(f"已写入记忆 [{entry_type}] {name}")
            return {"ok": True, "record": rec}
        except Exception as exc:  # noqa: BLE001
            logger.warning("UnifiedMemory.remember 失败: %s", exc)
            return {"ok": False, "error": str(exc)}

    def remember_experience(
        self,
        task: str,
        final_result: str,
        domain: str = "unified_memory",
        tool_used: str = "unified_memory",
        success: bool = True,
        source: str = "unified_memory",
    ) -> Dict[str, Any]:
        """沉淀一条经验记忆（底层走 ExperienceMemory.add_experience）。"""
        try:
            from backend.evolution.experience_memory import ExperienceMemory
            em = ExperienceMemory(verbose=False)
            return em.add_experience(
                {
                    "task": task,
                    "domain": domain,
                    "tool_used": tool_used,
                    "task_description": task,
                    "final_result": final_result,
                    "success": success,
                },
                source=source,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("UnifiedMemory.remember_experience 失败: %s", exc)
            return {"added": False, "error": str(exc)}

    # ------------------------------------------------------------------
    # P1（2026-10-13）：长期记忆写入与短期→长期转移
    # ------------------------------------------------------------------
    def _sql_exec(self, sql: str, params: tuple = ()) -> int:
        """在 KnowledgeGraph 连接上执行写 SQL（复用其连接与锁，失败保守返回 0）。"""
        kg = self._get_kg()
        conn = getattr(kg, "_conn", None)
        lock = getattr(kg, "_lock", None)
        if conn is None:
            return 0
        try:
            if lock is not None:
                with lock:
                    cur = conn.execute(sql, params)
                    conn.commit()
                    return max(int(cur.rowcount or 0), 0)
            cur = conn.execute(sql, params)
            conn.commit()
            return max(int(cur.rowcount or 0), 0)
        except Exception as exc:  # noqa: BLE001
            logger.warning("UnifiedMemory._sql_exec 失败: %s", exc)
            return 0

    def remember_long_term(
        self,
        name: str,
        content: str,
        entry_type: str = "fact",
        source: str = "long_term",
    ) -> Dict[str, Any]:
        """写入一条长期记忆（跨会话沉淀知识）。

        三层落盘：
          1. memory_entries：layer='long_term' 且 status='archived'（移出短期
             主召回，query('long') 含归档召回命中）；
          2. entities：同名知识实体（供 _query_long 实体路召回与图谱检索）；
          3. 幂等：同一内容主键命中既有条目时合并不重复堆叠。
        返回 {ok, id, merged, record}。
        """
        kg = self._get_kg()
        try:
            mid, merged = kg.add_memory(
                entry_type=entry_type, name=name, content=content,
                source=source, meta={"layer": "long_term"},
            )
            if not mid:
                return {"ok": False, "merged": bool(merged),
                        "error": "govern_filtered_or_noop"}
            # 长期条目置 archived + layer='long_term'：短期召回（status='active'）
            # 不再命中，长期召回（include_archived=True）命中 —— 语义"短期→长期"。
            self._sql_exec(
                "UPDATE memory_entries SET status='archived', "
                "layer='long_term', archived_at=datetime('now'), "
                "updated_at=datetime('now') WHERE id=?", (int(mid),))
            # 实体层：同名实体写入（存在则保留既有，幂等）
            try:
                kg.add_entity(name[:120], entry_type, content[:800])
            except Exception as exc:  # noqa: BLE001
                logger.debug("remember_long_term 实体写入跳过: %s", exc)
            self._log(f"已写入长期记忆 [{entry_type}] {name}")
            return {"ok": True, "id": int(mid), "merged": bool(merged),
                    "record": {"id": int(mid), "name": name, "content": content}}
        except Exception as exc:  # noqa: BLE001
            logger.warning("UnifiedMemory.remember_long_term 失败: %s", exc)
            return {"ok": False, "error": str(exc)}

    def promote_short_to_long(self, entry_id: int) -> bool:
        """将单条短期记忆提升为长期（archived + layer='long_term'）。

        提升后该条目从短期 active 召回移出，进入长期召回（include_archived）。
        """
        try:
            n = self._sql_exec(
                "UPDATE memory_entries SET status='archived', "
                "layer='long_term', archived_at=datetime('now'), "
                "updated_at=datetime('now'), "
                "metadata=json_set(COALESCE(NULLIF(metadata,''),'{}'), "
                "'$.long_term_promoted_at', datetime('now')) "
                "WHERE id=? AND status='active'", (int(entry_id),))
            return n > 0
        except Exception as exc:  # noqa: BLE001
            logger.warning("promote_short_to_long 失败 id=%s: %s",
                           entry_id, exc)
            return False

    def run_long_term_promotion(self, min_count: int = 3,
                                limit: int = 100) -> Dict[str, Any]:
        """短期→长期计数转移：同主题短期记忆出现 >=min_count 次时归档为长期。

        主题口径：name 归一化（去空白/小写/截 40 字符），name 为空取 content
        前 40 字符。对每组主题取最近一条 content 聚合写入长期记忆，并保证
        幂等（长期层已存在的同名主题不再重复沉淀）。
        返回 {ok, promoted, total_groups, details:[{topic, count}]}。
        """
        kg = self._get_kg()
        conn = getattr(kg, "_conn", None)
        if conn is None:
            return {"ok": False, "error": "no_kg_conn"}
        try:
            with (kg._lock if hasattr(kg, "_lock")
                   else contextlib.nullcontext()):
                rows = conn.execute(
                    "SELECT id, name, content, entry_type, created_at "
                    "FROM memory_entries WHERE status='active' AND "
                    "COALESCE(layer,'') NOT IN ('long_term','core') "
                    "ORDER BY COALESCE(updated_at, created_at) DESC LIMIT ?",
                    (int(limit),)).fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("run_long_term_promotion 读取失败: %s", exc)
            return {"ok": False, "error": str(exc)}

        def _norm_topic(r) -> str:
            # 主题归一化：去空白/小写 → 剥离尾部序号变体（第N次/纯数字/括号序号）
            # 使"温度控制策略优化 第0/1/2次讨论"归并为同一主题。
            s = re.sub(r"\s+", "", str(r[1] or "")).lower()
            s = re.sub(r"第\d+[次回轮]?", "", s)   # 剥离任意位置的 第N次/第N回/第N轮
            s = re.sub(r"\d+$", "", s)
            s = re.sub(r"[（(][^)）]*[)）]$", "", s)
            if s:
                return s[:40]
            return re.sub(r"\s+", "", str(r[2] or ""))[:40].lower()
        groups: Dict[str, List] = {}
        for row in rows:
            topic = _norm_topic(row)
            if not topic:
                continue
            groups.setdefault(topic, []).append(row)
        # 已存在于长期层的主题（幂等防重）
        try:
            with (kg._lock if hasattr(kg, "_lock")
                   else contextlib.nullcontext()):
                _existing = {
                    str(x[0]) for x in conn.execute(
                        "SELECT name FROM memory_entries WHERE layer='long_term'"
                    ).fetchall()}
        except Exception:  # noqa: BLE001
            _existing = set()
        promoted = 0
        details: List[Dict[str, Any]] = []
        for topic, items in groups.items():
            if len(items) < max(int(min_count), 1):
                continue
            _norm_existing = {re.sub(r"\s+", "", str(e)).lower()[:40]
                              for e in _existing}
            if topic in _norm_existing:
                continue
            best = items[0]
            content = (f"主题「{best[1] or topic}」多次出现（{len(items)} 次），"
                       f"最近内容：{str(best[2] or '')[:500]}")
            r = self.remember_long_term(
                name=(str(best[1] or "")[:100] or f"主题沉淀·{topic}"),
                content=content, entry_type="fact", source="long_term_promotion")
            if r.get("ok"):
                promoted += 1
                details.append({"topic": topic, "count": len(items),
                                "id": r.get("id")})
                # 原始短期条目同步归档为长期层（彻底完成"短期→长期转移"）
                for row in items:
                    self.promote_short_to_long(int(row[0]))
        return {"ok": True, "promoted": promoted,
                "total_groups": len(groups), "details": details}

    def sediment_turn(self, user_text: str, reply_text: str,
                      write_short: bool = False) -> Dict[str, Any]:
        """对话轮次沉淀入口：短期写入 + 长期知识写入 + 计数转移。

        P1（2026-10-13）打通跨会话沉淀链路：reply 有实义结论时写入长期记忆
        （remember_long_term，含实体层），随后执行一次短期→长期计数转移。
        write_short=False 时仅补长期链路，短期写入仍由调用方原 remember 负责，
        不改变既有行为。
        """
        _res: Dict[str, Any] = {"ok": True}
        if write_short and user_text:
            _res["short"] = self.remember(
                name=str(user_text)[:120], content=str(user_text)[:2000],
                entry_type="memory", layer=None)
        _reply = str(reply_text or "").strip()
        _user = str(user_text or "").strip()
        if _reply and len(_reply) >= 30:
            _title = (_user[:30] or "对话沉淀")[:100].replace("\n", " ")
            _res["long"] = self.remember_long_term(
                name="对话沉淀·" + _title,
                content=f"用户：{_user[:200]}\n结论：{_reply[:800]}",
                entry_type="fact", source="cognitive_chat_long")
        try:
            _res["promotion"] = self.run_long_term_promotion(min_count=3)
        except Exception as exc:  # noqa: BLE001
            _res["promotion"] = {"ok": False, "error": str(exc)}
        return _res

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        try:
            kg = self._get_kg()
            kg_stats = kg.stats() if hasattr(kg, "stats") else {}
        except Exception:  # noqa: BLE001
            kg_stats = {}
        exp = self._load_experiences()
        # P1（2026-10-13）修复：KnowledgeGraph.stats() 键名为 memory/memory_active
        # （非 memory_entries），原取键恒为 None 导致 long_term_entries 恒 0。
        _total = int(kg_stats.get("memory") or 0)
        _active = int(kg_stats.get("memory_active") or 0)
        return {
            "long_term_entries": _total,
            "long_term_active": _active,
            "long_term_archived": max(_total - _active, 0),
            "experience_entries": len(exp),
            "kg_entities": kg_stats.get("entities") or 0,
            "kg_relations": kg_stats.get("relations") or 0,
        }
