# -*- coding: utf-8 -*-
"""P2-4 技能入图谱（2026-09-20）：把磁盘技能库与知识图谱 skill 实体对齐。

背景（改造前实测）
------------------
- 磁盘 `skills/*.json` 147 个技能文件、`memory/skills_library.json` 126 条；
- 图谱 `entities(entity_type='skill')` 仅 95 条 → **缺口 53 条**从未入图谱；
- 根因：`SkillExtractor._persist_skill` 只在"新提炼技能"时同步一次图谱，
  存量技能（外部导入 / 早期版本落盘 / v7 迁移）从未被动对账补录。

设计原则
--------
1. 纯离线：只读磁盘 json + 本地 SQLite，零外部 API。
2. 零破坏：只 **新增** 缺失的 skill 实体（已存在则不覆盖正文），
   并对全部 skill 实体补 in_domain 关系；不删任何行。
3. 开关化：config.MEMORY_P2_4_ENABLED=False 时入口直接 return 空统计。
4. 幂等：重复执行不产生重复实体/边（entities 按 (name, entity_type) 判重，
   边靠 idx_rel_unique 唯一索引）。

对外 API
--------
- `collect_disk_skills(root)`      → {name: {...}}（磁盘 + library 合并视图）
- `sync_all(kg, root, ...)`        → 统计 dict（补齐 + 建边）
- `ensure_skill(kg, name, desc, metadata)` → 单技能入图谱（供 _persist_skill 调用）
- `verify_retrieval(kg, samples)`  → 技能可被关系/语义检索命中的验证
"""
from __future__ import annotations

import glob
import json
import logging
import os
from typing import Any, Optional
__all__ = ["p2_4_enabled", "collect_disk_skills", "sync_library_index", "ensure_skill", "sync_all", "verify_retrieval"]

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def p2_4_enabled() -> bool:
    try:
        from .. import config
        return bool(getattr(config, "MEMORY_P2_4_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _read_json(path: str) -> Optional[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else None
    except Exception:  # noqa: BLE001
        return None


def collect_disk_skills(root: Optional[str] = None) -> dict:
    """合并磁盘 `skills/*.json` 与 `memory/skills_library.json` 的技能视图。

    返回 {name: {"description":..., "source":..., "path":...}}；
    磁盘文件优先（磁盘是技能产物的真实落点）。
    """
    root = root or PROJECT_ROOT
    out: dict = {}
    lib_path = os.path.join(root, "memory", "skills_library.json")
    try:
        with open(lib_path, encoding="utf-8") as f:
            lib = json.load(f)
        if isinstance(lib, list):
            for item in lib:
                if not isinstance(item, dict):
                    continue
                n = str(item.get("name") or "").strip()
                if n and n not in out:
                    out[n] = {"description": str(item.get("description") or ""),
                              "source": "skills_library.json", "path": lib_path}
    except Exception as exc:  # noqa: BLE001
        logger.debug("skills_library.json 读取失败: %s", exc)

    for path in sorted(glob.glob(os.path.join(root, "skills", "*.json"))):
        obj = _read_json(path)
        if not obj:
            continue
        n = str(obj.get("name") or os.path.splitext(
            os.path.basename(path))[0]).strip()
        if not n:
            continue
        out[n] = {"description": str(obj.get("description") or ""),
                  "source": "skills/", "path": path,
                  "score": obj.get("score"), "quality": obj.get("quality"),
                  "prompt": str(obj.get("prompt") or "")}
    return out


def sync_library_index(root: Optional[str] = None) -> dict:
    """双份存储统一（V8-1，2026-10-12）：以磁盘 skills/*.json 为准，
    把缺失条目补进 memory/skills_library.json 索引（只补不删，幂等）。

    背景：此前 skills_library.json（dict 索引）与 skills/*.json（技能文件）
    各自演化，索引缺条目 → match_skills 直接喂 dict 时 100% 零召回。
    本函数补齐索引缺口，配合 skill_matcher 的 dict 兼容修复恢复召回。

    Returns:
        {"disk": N, "library_before": M, "added": A, "library_after": K,
         "skipped": 说明}
    """
    root = root or PROJECT_ROOT
    lib_path = os.path.join(root, "memory", "skills_library.json")
    stats = {"disk": 0, "library_before": 0, "added": 0,
             "library_after": 0, "skipped": None}
    disk = collect_disk_skills(root)
    stats["disk"] = len(disk)
    try:
        with open(lib_path, encoding="utf-8") as f:
            lib = json.load(f)
    except Exception as exc:  # noqa: BLE001
        logger.warning("skills_library.json 读取失败，跳过同步: %s", exc)
        stats["skipped"] = str(exc)
        return stats
    if not isinstance(lib, list):
        stats["skipped"] = "library_not_list"
        return stats
    stats["library_before"] = len(lib)
    known = {str(item.get("name") or "").strip() for item in lib
             if isinstance(item, dict)}
    added = []
    for name in sorted(disk):
        if name in known:
            continue
        meta = disk[name]
        item = {"name": name,
                "description": str(meta.get("description") or name),
                "source": "skills/",
                "path": os.path.basename(str(meta.get("path") or ""))}
        if meta.get("prompt"):
            item["prompt"] = str(meta.get("prompt"))
        lib.append(item)
        added.append(name)
    if added:
        tmp_path = lib_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(lib, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, lib_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("skills_library.json 写回失败: %s", exc)
            stats["skipped"] = f"write_failed: {exc}"
            return stats
    stats["added"] = len(added)
    stats["library_after"] = len(lib)
    logger.info("技能库双份同步: disk=%d added=%d library=%d",
                stats["disk"], stats["added"], stats["library_after"])
    return stats


def _existing_skill_ids(kg) -> dict:
    """图谱中已有 skill 实体名 → id。"""
    rows = kg.search_entities("", entity_type="skill", limit=100000)
    return {str(r.get("name")): int(r.get("id")) for r in rows}


def ensure_skill(kg, name: str, description: str = "",
                 metadata: Optional[dict] = None) -> int:
    """单技能入图谱（幂等）；返回实体 id。开关关闭时返回 0。"""
    if not p2_4_enabled():
        return 0
    n = str(name or "").strip()
    if not n:
        return 0
    md = dict(metadata or {})
    md.setdefault("source", "p2_4_sync")
    try:
        eid = int(kg.add_entity(n, "skill", str(description or n)[:400], md))
    except Exception as exc:  # noqa: BLE001
        logger.debug("技能入图谱失败 %s: %s", n, exc)
        return 0
    # 补领域边（P2-3 通道，开关关闭时内部自动跳过）
    try:
        from .relation_miner import link_new_entity
        conn = getattr(kg, "_conn", None)
        if conn is not None:
            link_new_entity(conn, eid, n, "skill", str(description or ""))
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("技能领域边补建跳过: %s", exc)
    return eid


def sync_all(kg, root: Optional[str] = None, *, build_relations: bool = True,
             mine_similar: bool = False) -> dict:
    """全量对账：磁盘技能 → 图谱 skill 实体补齐 + 领域边。

    返回 {"disk_total":N,"in_graph_before":M,"added":A,"in_graph_after":K,
          "edges_in_domain":E,"missing":[...]}
    """
    stats = {"disk_total": 0, "in_graph_before": 0, "added": 0,
             "in_graph_after": 0, "edges_in_domain": 0, "missing": [],
             "skipped": None}
    if not p2_4_enabled():
        stats["skipped"] = "MEMORY_P2_4_ENABLED=False"
        return stats
    disk = collect_disk_skills(root)
    stats["disk_total"] = len(disk)
    before = _existing_skill_ids(kg)
    stats["in_graph_before"] = len(before)
    for name, meta in disk.items():
        if name in before:
            continue
        eid = ensure_skill(kg, name, meta.get("description") or name, {
            "source": meta.get("source") or "disk_scan",
            "path": os.path.basename(str(meta.get("path") or "")),
            "quality": meta.get("quality"),
        })
        if eid:
            stats["added"] += 1
            before[name] = eid
    after = _existing_skill_ids(kg)
    stats["in_graph_after"] = len(after)
    stats["missing"] = sorted(set(disk) - set(after))

    if build_relations:
        try:
            from .relation_miner import mine_skill_domain, mine_same_source
            conn = getattr(kg, "_conn", None)
            if conn is not None:
                stats["edges_in_domain"] = mine_skill_domain(conn) \
                    + mine_same_source(conn)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能领域边构建失败（不影响补齐）: %s", exc)
    if mine_similar:
        try:
            from .relation_miner import mine_similar as _ms
            conn = getattr(kg, "_conn", None)
            if conn is not None:
                stats["edges_similar"] = _ms(conn)
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能语义边构建失败: %s", exc)
    return stats


def verify_retrieval(kg, samples: Optional[list] = None,
                     top_k: int = 6) -> dict:
    """技能检索命中验证：语义检索 / 关系扩展两条通道各命中多少样本技能。

    samples 为空时从图谱随机取（按 id 升序取前 N 个 skill）代表性样本。
    返回 {"samples":N,"semantic_hit":a,"relation_hit":b,"detail":[...]}
    """
    from .relation_miner import REL_IN_DOMAIN  # noqa: F401  (常量引用即校验导入)
    rows = kg.search_entities("", entity_type="skill", limit=100000)
    by_id = {int(r.get("id")): str(r.get("name")) for r in rows}
    if samples is None:
        ids = sorted(by_id)[:12] if by_id else []
    else:
        name2id = {v: k for k, v in by_id.items()}
        ids = [name2id[s] for s in samples if s in name2id]
    detail = []
    sem_hit = rel_hit = 0
    for eid in ids:
        name = by_id[eid]
        q = name[:24]
        hits = [h.get("name") for h in kg.search_semantic(q, limit=top_k)]
        ok_sem = name in hits
        rels = kg.query_relations(eid, hops=1)
        ok_rel = len(rels) > 0
        if ok_sem:
            sem_hit += 1
        if ok_rel:
            rel_hit += 1
        detail.append({"id": eid, "name": name, "semantic_hit": ok_sem,
                       "relation_degree": len(rels)})
    return {"samples": len(ids), "semantic_hit": sem_hit,
            "relation_hit": rel_hit, "detail": detail}
