# -*- coding: utf-8 -*-
"""P2-3 关系挖掘（2026-09-20）：让知识图谱从"孤立节点"变成有边可走。

背景（改造前实测）
------------------
- entities 567 行（experience 467 / skill 95 / 其他 5），relations **仅 1 行**
  （1 derived_from 2，2026-08-24 遗留）；图谱事实上是"一堆孤立节点"。
- 写入侧 `add_entity` / `_insert_memory` 从不建边，唯一边源是
  `law_decoder.py` 的 contains/similar，覆盖不到存量数据。

设计原则
--------
1. **纯离线**：只用 SQLite + 已落库的本地向量（bge-m3 1024 维 / 本地 n-gram
   哈希），零外部 API、零联网、零 Key。
2. **零破坏**：只 **新增** relations 行，不删/不改既有行；依赖
   idx_rel_unique(source_id, target_id, relation_type) 唯一索引 +
   `INSERT OR IGNORE` 天然幂等，重复执行不产生重复边。
3. **两端必须都是 entities.id**：relations 表带 FOREIGN KEY REFERENCES
   entities(id)（P1-1 迁移加固），故 memory_entries 行不直接入边——
   需要连记忆时，连到 entities 里的对应实体。
4. **开关化**：config.MEMORY_P2_3_ENABLED=False 时所有入口直接返回 0，
   行为与改造前完全一致（等价一键回滚）。

关系类型（relation_type）
------------------------
- `co_occurs`    同一条实体的名称/正文里共同出现的两个实体（廉价、零向量依赖）
- `similar_to`   向量近邻（语义相近，余弦 >= 阈值；让"话题"成簇）
- `same_source`  同源（同一来源文件/批次产生的技能或经验）
- `in_domain`    技能 → 领域概念实体（arxiv / github / wps / 通用 ...）
- `mentions`     实体正文/名称显式提到另一个实体（写入即链接的即时通道）
- `derived_from` 派生/因果（P2-3.1，2026-09-20）：技能分蘖（专精←经验）、
                 经验归并、训练任务链、显式来源线索——"后来的/更专的"派生自
                 "先前的/更泛的"（source 派生自 target；改造前全库仅 1 条遗留边）

P2-3.1 派生通道（2026-09-20 加固）
--------------------------------
改造前实测：relations 中 derived_from **仅 1 行**（1→2，2026-08-24 遗留），
因果/派生链路缺失，图谱只能做"同话题"扩散，无法回答"从哪来/由什么派生"。
本通道只 **新增** derived_from 边，纯离线（SQLite + 库内真实文本），
关闭 MEMORY_RELATION_DERIVED_ENABLED 后 mine_derived 直接返回 0，
行为与加固前完全一致（等价一键回滚）。
"""
from __future__ import annotations

import json
import logging
import re
import struct
from typing import Any, Iterable, Optional
__all__ = ["p2_3_enabled", "blob_to_vec", "cosine", "insert_edge", "mine_cooccur", "mine_similar", "mine_same_source", "mine_skill_domain", "link_new_entity", "p2_3_derived_enabled", "mine_derived", "mine_all"]

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# 关系类型常量
# --------------------------------------------------------------------------
REL_COOCCUR = "co_occurs"
REL_SIMILAR = "similar_to"
REL_SAME_SOURCE = "same_source"
REL_IN_DOMAIN = "in_domain"
REL_MENTIONS = "mentions"
REL_DERIVED = "derived_from"   # P2-3.1 派生/因果通道（2026-09-20）

# --------------------------------------------------------------------------
# 默认阈值（config 可覆盖，见 backend/config.py 的 P2-3 段）
# --------------------------------------------------------------------------
DEFAULT_SIM_THRESHOLD = 0.70   # 余弦阈值（0.70 为本机实测"同话题"分界）
DEFAULT_SIM_TOP_K = 3          # 每个节点最多保留的语义近邻数（控制边数膨胀）
DEFAULT_COOCCUR_MAX = 4        # 每个节点最多保留的共现邻居数
NAME_MIN_LEN = 4               # 参与共现匹配的实体名最短长度（去噪）
CONTENT_SCAN_CHARS = 1200      # 正文参与共现匹配的最大字符数（控时）

# 参与关系挖掘的实体类型允许清单（test 类噪声节点不连边）
TYPE_SCOPE = ("experience", "skill", "concept", "framework", "project", "person")

# 噪声实体名（与 knowledge_graph._quality_ok 同源的保守黑名单）
_NOISE_NAMES = {"test", "测试", "?", "？", "hello", "hi", "你好", "aaa", "sss"}

# 技能 → 领域概念 的规则表（前缀/关键词 → 领域实体名）
_DOMAIN_RULES = (
    (("arxiv_",), "论文检索与文献综述"),
    (("github_",), "开源代码与工程实践"),
    (("wps_", "doc_"), "文档处理与办公自动化"),
    (("web_", "http_", "url_"), "网络与协议处理"),
    (("sys_", "path_", "proc_"), "系统与环境运维"),
    (("mem_", "kg_", "memory_"), "记忆与知识图谱"),
    (("sec_", "risk_", "auth_"), "安全与风险控制"),
)


def p2_3_enabled() -> bool:
    """P2-3 总开关（读取失败按开启处理，但任一异常都不会抛出）。"""
    try:
        from .. import config
        return bool(getattr(config, "MEMORY_P2_3_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _cfg(name: str, default: Any) -> Any:
    try:
        from .. import config
        return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        return default


# --------------------------------------------------------------------------
# 向量工具（纯标准库；numpy 可用时自动加速）
# --------------------------------------------------------------------------
def blob_to_vec(blob: Any) -> Optional[list]:
    """BLOB → float 列表（float32 小端；与 knowledge_graph.blob_to_vec 等价）。"""
    if not blob:
        return None
    try:
        n = len(blob) // 4
        if n <= 0:
            return None
        return list(struct.unpack("<%df" % n, blob[: n * 4]))
    except Exception:  # noqa: BLE001
        return None


def cosine(a: Iterable[float], b: Iterable[float]) -> float:
    """余弦相似度（纯 Python，缺 numpy 时的兜底）。"""
    a = list(a)
    b = list(b)
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / ((na ** 0.5) * (nb ** 0.5))


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _usable_name(name: Any) -> bool:
    """实体名是否适合参与共现匹配（去噪声、去过短）。"""
    s = str(name or "").strip()
    if len(s) < NAME_MIN_LEN:
        return False
    if s.lower() in _NOISE_NAMES:
        return False
    if not re.search(r"[\w\u4e00-\u9fff]", s):
        return False
    return True


# --------------------------------------------------------------------------
# 边写入
# --------------------------------------------------------------------------
def insert_edge(conn, src: int, dst: int, relation_type: str,
                weight: float = 1.0) -> int:
    """幂等写边；返回 1=新增，0=已存在/被跳过/失败。

    依赖 idx_rel_unique(源,目标,类型) 唯一索引与 INSERT OR IGNORE，
    重复调用不会产生重复边；任一异常都被吞掉（挖掘失败不得影响主链路）。
    """
    try:
        src, dst = int(src), int(dst)
        if src <= 0 or dst <= 0 or src == dst:
            return 0
        cur = conn.execute(
            "INSERT OR IGNORE INTO relations "
            "(source_id, target_id, relation_type, weight) VALUES (?, ?, ?, ?)",
            (src, dst, str(relation_type), float(weight)))
        return 1 if int(cur.rowcount or 0) > 0 else 0
    except Exception as exc:  # noqa: BLE001
        logger.debug("写关系失败(%s->%s,%s): %s", src, dst, relation_type, exc)
        return 0


def _entity_index(conn) -> list:
    """[(id, name, entity_type, content)]（允许清单类型，排除 test 噪声）。"""
    ph = ",".join("?" * len(TYPE_SCOPE))
    rows = conn.execute(
        f"SELECT id, name, entity_type, COALESCE(content,'') FROM entities "
        f"WHERE entity_type IN ({ph})", TYPE_SCOPE).fetchall()
    return [(int(r[0]), str(r[1] or ""), str(r[2] or ""), str(r[3] or ""))
            for r in rows]


# --------------------------------------------------------------------------
# 通道 1：共现（零向量依赖，可用于"写入即链接"）
# --------------------------------------------------------------------------
def mine_cooccur(conn, max_per_entity: Optional[int] = None,
                 target_id: Optional[int] = None,
                 target_name: Optional[str] = None,
                 target_content: Optional[str] = None) -> int:
    """共现挖掘：实体的名称+正文里出现另一个实体名 → 建 co_occurs 边。

    target_id 非 None 时只挖"该实体 vs 全库"（写入即链接的即时通道）；
    否则全量两两挖掘（存量补边）。返回新增边数。
    """
    cap = int(max_per_entity if max_per_entity is not None
              else _cfg("MEMORY_RELATION_COOCCUR_MAX", DEFAULT_COOCCUR_MAX))
    rows = _entity_index(conn)
    if not rows:
        return 0
    cand = [(eid, name) for eid, name, _t, _c in rows if _usable_name(name)]
    added = 0

    if target_id is not None:
        src_pool = [(int(target_id), str(target_name or ""),
                     str(target_content or ""))]
    else:
        src_pool = [(eid, name, content) for eid, name, _t, content in rows]

    for eid, name, content in src_pool:
        text = _norm(name) + "\n" + _norm(content[:CONTENT_SCAN_CHARS])
        if len(text) < 6:
            continue
        hit = 0
        for oid, oname in cand:
            if oid == eid:
                continue
            if hit >= cap:
                break
            on = _norm(oname)
            if len(on) < NAME_MIN_LEN:
                continue
            if on in text:
                added += insert_edge(conn, eid, oid, REL_COOCCUR, 1.0)
                hit += 1
        # 反向：对方正文若不包含本实体名，补一条 mentions（体现"被提及"）
    return added


# --------------------------------------------------------------------------
# 通道 2：语义近邻（需向量；存量库 567/567 已有向量）
# --------------------------------------------------------------------------
def mine_similar(conn, threshold: Optional[float] = None,
                 top_k: Optional[int] = None) -> int:
    """向量近邻边：每个节点取 top-k 个余弦 >= 阈值的邻居，建 similar_to 边。

    numpy 可用时走矩阵乘法（567×1024 规模约 0.1s），否则纯 Python 兜底。
    """
    thr = float(threshold if threshold is not None
                else _cfg("MEMORY_RELATION_SIM_THRESHOLD", DEFAULT_SIM_THRESHOLD))
    k = int(top_k if top_k is not None
            else _cfg("MEMORY_RELATION_SIM_TOP_K", DEFAULT_SIM_TOP_K))
    rows = conn.execute(
        "SELECT id, LENGTH(embedding), embedding FROM entities "
        "WHERE embedding IS NOT NULL AND LENGTH(embedding)>0").fetchall()
    if len(rows) < 2:
        return 0
    ids = [int(r[0]) for r in rows]
    blobs = [r[2] for r in rows]
    # 维度一致性校验：混用不同维度向量时直接放弃本通道（宁缺勿错）
    dims = {len(b) for b in blobs if b}
    if len(dims) != 1:
        logger.warning("相似边跳过：向量维度不一致 %s", dims)
        return 0

    added = 0
    try:
        import numpy as np  # type: ignore
        mat = np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), -1)
        norm = np.linalg.norm(mat, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        unit = mat / norm
        sim = unit @ unit.T
        np.fill_diagonal(sim, -1.0)
        for i, eid in enumerate(ids):
            order = np.argsort(-sim[i])[:k]
            for j in order:
                s = float(sim[i][j])
                if s >= thr:
                    added += insert_edge(conn, eid, ids[int(j)], REL_SIMILAR,
                                         round(s, 4))
    except ImportError:
        vecs = [blob_to_vec(b) for b in blobs]
        for i, eid in enumerate(ids):
            scored = []
            for j, oid in enumerate(ids):
                if i == j or vecs[j] is None:
                    continue
                s = cosine(vecs[i], vecs[j])
                if s >= thr:
                    scored.append((s, oid))
            scored.sort(key=lambda x: -x[0])
            for s, oid in scored[:k]:
                added += insert_edge(conn, eid, oid, REL_SIMILAR, round(s, 4))
    return added


# --------------------------------------------------------------------------
# 通道 3：同源（技能 source / 经验来源批次）
# --------------------------------------------------------------------------
def mine_same_source(conn, max_group: int = 60) -> int:
    """同源聚类：metadata.source 相同的实体两两相连（组内超过上限只连前 N 个）。"""
    added = 0
    groups: dict = {}
    for eid, md in conn.execute(
            "SELECT id, COALESCE(metadata,'{}') FROM entities").fetchall():
        try:
            obj = json.loads(md) if isinstance(md, str) else (md or {})
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(obj, dict):
            continue
        src = str(obj.get("source") or "").strip()
        if not src:
            continue
        groups.setdefault(src, []).append(int(eid))
    for src, members in groups.items():
        if len(members) < 2:
            continue
        anchor = members[0]
        for other in members[1:max_group]:
            added += insert_edge(conn, anchor, other, REL_SAME_SOURCE, 1.0)
    return added


# --------------------------------------------------------------------------
# 通道 4：技能 → 领域概念（把技能挂到可检索的概念节点上）
# --------------------------------------------------------------------------
def _domain_for(name: str) -> str:
    low = str(name or "").lower()
    for prefixes, domain in _DOMAIN_RULES:
        for p in prefixes:
            if low.startswith(p):
                return domain
    return "通用能力与工具"


def mine_skill_domain(conn) -> int:
    """技能 → 领域概念实体（概念实体不存在则新建），返回新增边数。"""
    added = 0
    rows = conn.execute(
        "SELECT id, name FROM entities WHERE entity_type='skill'").fetchall()
    cache: dict = {}
    for eid, name in rows:
        domain = _domain_for(str(name or ""))
        did = cache.get(domain)
        if did is None:
            row = conn.execute(
                "SELECT id FROM entities WHERE name=? AND entity_type='concept'",
                (domain,)).fetchone()
            if row:
                did = int(row[0])
            else:
                cur = conn.execute(
                    "INSERT INTO entities (name, entity_type, content, metadata) "
                    "VALUES (?, 'concept', ?, ?)",
                    (domain, f"技能领域聚类：{domain}",
                     json.dumps({"auto": "p2_3_skill_domain"},
                                ensure_ascii=False)))
                did = int(cur.lastrowid)
            cache[domain] = did
        added += insert_edge(conn, int(eid), did, REL_IN_DOMAIN, 1.0)
    return added


# --------------------------------------------------------------------------
# 写入即链接（供 KnowledgeGraph.add_entity / add_memory 调用）
# --------------------------------------------------------------------------
def link_new_entity(conn, entity_id: int, name: str, entity_type: str,
                    content: str = "", max_neighbors: Optional[int] = None) -> int:
    """写入即链接（即时通道，零向量依赖，不阻塞主写入链路）。

    新实体入库后立刻：
      ① 扫全库既有实体，凡其名出现在新实体正文里 → co_occurs（新 → 旧）；
      ② 反向：新实体名出现在既有实体正文里的 → co_occurs（旧 → 新）；
      ③ 给技能类实体挂 in_domain 领域概念边。
    """
    if not p2_3_enabled():
        return 0
    etype = str(entity_type or "").strip()
    if etype not in TYPE_SCOPE:
        return 0
    cap = int(max_neighbors if max_neighbors is not None
              else _cfg("MEMORY_RELATION_LINK_MAX", DEFAULT_COOCCUR_MAX))
    added = 0
    try:
        text = _norm(name) + "\n" + _norm(str(content or "")[:CONTENT_SCAN_CHARS])
        rows = _entity_index(conn)
        hit = 0
        for oid, oname, _ot, ocontent in rows:
            if oid == int(entity_id) or not _usable_name(oname):
                continue
            if hit >= cap:
                break
            on = _norm(oname)
            if on in text:
                added += insert_edge(conn, int(entity_id), oid, REL_COOCCUR, 1.0)
                hit += 1
                continue
            # 反向：既有实体正文提到新实体名
            newn = _norm(name)
            if len(newn) >= NAME_MIN_LEN and newn in _norm(ocontent[:CONTENT_SCAN_CHARS]):
                added += insert_edge(conn, oid, int(entity_id), REL_COOCCUR, 1.0)
                hit += 1
        if etype == "skill":
            domain = _domain_for(str(name or ""))
            row = conn.execute(
                "SELECT id FROM entities WHERE name=? AND entity_type='concept'",
                (domain,)).fetchone()
            if row:
                added += insert_edge(conn, int(entity_id), int(row[0]),
                                     REL_IN_DOMAIN, 1.0)
    except Exception as exc:  # noqa: BLE001
        logger.debug("写入即链接失败（不阻断写入）: %s", exc)
    return added


# --------------------------------------------------------------------------
# 通道 5：派生 / 因果（P2-3.1，2026-09-20）——补强 derived_from（改造前仅 1 条）
# --------------------------------------------------------------------------
DERIVED_RULES = ("skill_specialization", "experience_merge",
                 "task_chain", "text_origin")
DERIVED_NAME_MIN_LEN = 5        # R4 参与匹配的实体名最短长度（去噪）
DERIVED_CORE_MIN_LEN = 3        # 技能核心词最短长度
DERIVED_SCAN_CHARS = 4000       # 参与来源线索扫描的正文最大字符数

_SKILL_TYPE_RE = re.compile(r"(专精技能|经验技能|技能)$")
_SKILL_VERB_RE = re.compile(
    r"^(?:分析|识别|构建|处理|实现|完成|掌握|使用|优化|开发|编写|设计|读取|"
    r"验证|计算|写入|训练|生成|检测|修复|演练|触发|提取|记录)")
_BRACKET_RE = re.compile(r"[（(【\[][^）)】\]]*[)）】\]]")
_DERIVED_CUES = ("派生自", "衍生自", "提炼自", "总结自", "源自", "源于",
                 "来自于", "来源于", "来源：", "来源:")
_DERIVED_ORIGIN_TYPES = ("skill", "experience", "concept", "framework", "project")
_DERIVED_NAME_MAX_LEN = 40      # 来源线索规则只对"短标识符型"实体生效（排会话长文本）
_DERIVED_CUE_WINDOW = 14        # 实体名与线索词的最大相邻距离（归一化字符）
_TASK_RANK_RE = re.compile(r"训练任务\s*(\d+)\s*[.\-]\s*(\d+)")
_EXP_ORIGIN_RE = re.compile(r"源自\s*(\d+)\s*条[^\n：:]{0,24}[：:]([^\n]{0,240})")


def p2_3_derived_enabled() -> bool:
    """P2-3.1 派生通道开关（P2-3 总开关关闭时一并关闭）。"""
    if not p2_3_enabled():
        return False
    try:
        v = _cfg("MEMORY_RELATION_DERIVED_ENABLED", True)
    except Exception:  # noqa: BLE001
        return True
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off", "none")
    return bool(v)


def _derived_max_per_node() -> int:
    try:
        return int(_cfg("MEMORY_RELATION_DERIVED_MAX_PER_NODE", 4))
    except Exception:  # noqa: BLE001
        return 4


def _derived_rules_enabled() -> tuple:
    cfg = _cfg("MEMORY_RELATION_DERIVED_RULES", list(DERIVED_RULES))
    if isinstance(cfg, str):
        cfg = [x.strip() for x in cfg.split(",") if x.strip()]
    if not cfg:
        cfg = list(DERIVED_RULES)
    return tuple(str(x) for x in cfg)


def _skill_core(name: Any) -> str:
    """技能核心词：去括号、去"专精/经验技能"后缀、去动词前缀后归一化。

    例："正态数据专精技能" → "正态数据"；"分析正态数据经验技能" → "正态数据"。
    """
    s = _BRACKET_RE.sub("", str(name or "").strip())
    s = _SKILL_TYPE_RE.sub("", s)
    s = _SKILL_VERB_RE.sub("", s)
    return _norm(s)


def mine_derived(conn, max_per_node: Optional[int] = None,
                 rules: Optional[Iterable[str]] = None,
                 dry_run: bool = False) -> dict:
    """派生/因果边挖掘（P2-3.1）：只新增 derived_from 行，幂等、可回滚。

    规则（全部基于库内真实文本，零 LLM / 零联网 / 零外部 API）：
      R1 skill_specialization：同核心词的「X 专精技能」←「…X… 经验技能」
      R2 experience_merge    ：经验技能正文「源自 N 条成功经验：A、B…」中的
                               A/B 若对应库内「技能」 → 经验技能 ← 该技能
      R3 task_chain          ：训练任务 X.Y 按序号升序，后继 ← 前驱
      R4 text_origin         ：产出型实体正文里「派生自/源自/提炼自/来源：…」
                               线索紧邻（±14 字符）出现的其它实体名 → 本实体 ← 该实体
    边方向：source 派生自 target（与遗留边 1 derived_from 2 一致）。
    """
    stats = {"skill_specialization": 0, "experience_merge": 0,
             "task_chain": 0, "text_origin": 0, "total": 0,
             "derived_before": 0, "derived_after": 0,
             "dry_run": bool(dry_run), "pairs": []}
    if not p2_3_derived_enabled():
        stats["skipped"] = "MEMORY_RELATION_DERIVED_ENABLED=False"
        return stats
    cap = int(max_per_node if max_per_node is not None else _derived_max_per_node())
    use = _derived_rules_enabled() if rules is None else tuple(str(x) for x in rules)
    stats["rules"] = list(use)
    stats["derived_before"] = int(conn.execute(
        "SELECT COUNT(*) FROM relations WHERE relation_type=?",
        (REL_DERIVED,)).fetchone()[0])
    rows = _entity_index(conn)
    names = [(eid, name) for eid, name, _t, _c in rows if _usable_name(name)]
    core_map = {eid: _skill_core(name) for eid, name in names}
    type_map = {eid: etype for eid, _n, etype, _c in rows}

    def _keep(src: int, dst: int, weight: float, rule: str) -> int:
        n = insert_edge(conn, src, dst, REL_DERIVED, weight)
        if n:
            stats[rule] = int(stats.get(rule, 0)) + 1
            stats["pairs"].append({"source": int(src), "target": int(dst),
                                   "rule": rule})
        return n

    # ---- R1 技能分蘖：专精技能 ← 经验技能（核心词包含） ----
    if "skill_specialization" in use:
        spec, exp = [], []
        for eid, name, etype, _c in rows:
            if etype != "skill":
                continue
            core = _skill_core(name)
            if len(core) < DERIVED_CORE_MIN_LEN:
                continue
            if "专精技能" in str(name):
                spec.append((eid, core))
            elif "经验技能" in str(name):
                exp.append((eid, core))
        for sid, score in spec:
            hit = 0
            cand = sorted(((len(ecore), eid) for eid, ecore in exp
                           if eid != sid and (score in ecore or ecore in score)),
                          key=lambda x: -x[0])
            for _l, eid in cand:
                if hit >= cap:
                    break
                if _keep(sid, eid, 0.9, "skill_specialization"):
                    hit += 1

    # ---- R2 经验归并：经验技能正文列举的成功经验 → 对应技能 ← 经验技能 ----
    if "experience_merge" in use:
        for eid, name, etype, content in rows:
            if etype != "skill" or "经验技能" not in str(name):
                continue
            hit = 0
            for m in _EXP_ORIGIN_RE.finditer(str(content or "")):
                for raw in re.split(r"[、,，/／;；]", m.group(2)):
                    if hit >= cap:
                        break
                    core = _skill_core(raw)
                    if len(core) < DERIVED_CORE_MIN_LEN:
                        continue
                    for oid, ocore in core_map.items():
                        # 只认库内技能作为"成功经验来源"，且必须有核心词重叠
                        if oid == eid or type_map.get(oid) != "skill":
                            continue
                        if len(ocore) < DERIVED_CORE_MIN_LEN:
                            continue
                        if ocore == core:
                            _same = True
                        else:
                            _short, _long = ((ocore, core) if len(ocore) < len(core)
                                             else (core, ocore))
                            # 短侧 >= 4 字且长度差 <= 6，避免"增长率"这类 3 字泛化误配
                            _same = (len(_short) >= 4 and _short in _long
                                     and len(_long) - len(_short) <= 6)
                        if _same:
                            # 方向：归并出的经验技能 ← 其列举的成功经验技能
                            if _keep(eid, oid, 0.8, "experience_merge"):
                                hit += 1
                            break

    # ---- R3 训练任务链：后继任务 ← 前驱任务 ----
    if "task_chain" in use:
        chain = []
        for eid, name, _etype, _c in rows:
            m = _TASK_RANK_RE.search(str(name or ""))
            if not m:
                continue
            chain.append((int(m.group(1)), int(m.group(2)), eid))
        chain.sort(key=lambda x: (x[0], x[1]))
        prev = None
        for _X, _Y, eid in chain:
            if prev is not None and _keep(eid, prev, 1.0, "task_chain"):
                pass
            prev = eid

    # ---- R4 显式来源线索：正文线索窗口内的其它实体名 ----
    if "text_origin" in use:
        for eid, name, etype, content in rows:
            sname = str(name or "")
            # 只对"可复用产出型实体"建来源边，排除整段会话文本类噪声节点
            if etype not in _DERIVED_ORIGIN_TYPES:
                continue
            if len(sname) > _DERIVED_NAME_MAX_LEN or "\n" in sname:
                continue
            text = _norm(str(content or "")[:DERIVED_SCAN_CHARS])
            if not text or not any(c in text for c in _DERIVED_CUES):
                continue
            hit = 0
            for oid, oname in names:
                if hit >= cap:
                    break
                if oid == eid or type_map.get(oid) not in _DERIVED_ORIGIN_TYPES:
                    continue
                on = _norm(oname)
                if len(on) < DERIVED_NAME_MIN_LEN or len(on) > len(sname):
                    continue
                pos = text.find(on)
                if pos < 0:
                    continue
                # 线索词必须紧邻实体名（前后 _DERIVED_CUE_WINDOW 字符内）
                window = text[max(0, pos - _DERIVED_CUE_WINDOW):
                              pos + len(on) + _DERIVED_CUE_WINDOW]
                if any(c in window for c in _DERIVED_CUES):
                    if _keep(eid, oid, 0.7, "text_origin"):
                        hit += 1

    stats["derived_after"] = int(conn.execute(
        "SELECT COUNT(*) FROM relations WHERE relation_type=?",
        (REL_DERIVED,)).fetchone()[0])
    stats["total"] = int(sum(int(stats[k]) for k in DERIVED_RULES))
    stats["relations_delta"] = int(stats["derived_after"] - stats["derived_before"])
    if len(stats["pairs"]) > 200:
        stats["pairs"] = stats["pairs"][:200]
        stats["pairs_truncated"] = True
    if dry_run:
        conn.rollback()
    return stats


# --------------------------------------------------------------------------
# 编排：存量全量补边
# --------------------------------------------------------------------------
def mine_all(conn, *, similar: bool = True, cooccur: bool = True,
             same_source: bool = True, skill_domain: bool = True,
             derived: bool = True, dry_run: bool = False) -> dict:
    """全量补边编排；返回各通道新增边数与合计（dry_run 只统计不提交）。

    derived（P2-3.1，默认 True）为新增的可选通道，关闭后行为与加固前一致。
    """
    stats = {"co_occurs": 0, "similar_to": 0, "same_source": 0,
             "in_domain": 0, "derived_from": 0, "total": 0,
             "dry_run": bool(dry_run)}
    if not p2_3_enabled():
        stats["skipped"] = "MEMORY_P2_3_ENABLED=False"
        return stats
    before = conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
    try:
        conn.execute("PRAGMA foreign_keys=ON")
    except Exception:  # noqa: BLE001
        pass
    if cooccur:
        stats["co_occurs"] = mine_cooccur(conn)
    if skill_domain:
        stats["in_domain"] = mine_skill_domain(conn)
    if same_source:
        stats["same_source"] = mine_same_source(conn)
    if similar:
        stats["similar_to"] = mine_similar(conn)
    if derived:
        d = mine_derived(conn, dry_run=dry_run)
        stats["derived_from"] = int(d.get("total", 0))
        stats["derived_detail"] = {k: v for k, v in d.items() if k != "pairs"}
    if dry_run:
        conn.rollback()
    else:
        conn.commit()
    after = conn.execute("SELECT COUNT(*) FROM relations").fetchone()[0]
    stats["relations_before"] = int(before)
    stats["relations_after"] = int(after)
    stats["total"] = int(after - before) if not dry_run else int(sum(
        v for k, v in stats.items() if k in
        ("co_occurs", "similar_to", "same_source", "in_domain",
         "derived_from")))
    return stats
