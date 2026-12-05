# -*- coding: utf-8 -*-
"""外区经验 → 技能/知识回流桥（2026-11-13，闭环打通第 2 断点）

────────────────────────────────────────────────────────────────────
【断点实测】
  · KG `entities(entity_type='skill')` = 221、`skills/*.json` = 212、
    `memory/skills_library.json` = 188，但 KG **`skills` 门面表 = 0 条**；
  · KG `patterns` 表 = 0 条；
  · 根因：`KnowledgeGraph.register_skill / register_pattern` 全库**零调用方**
    （`_persist_skill` 只写 entities 不写门面表），`memory/evolution/
    experiences.json` 累计 17580 条成功/失败经验（domain / tool_used /
    final_result / outcome_score）从未被提炼成可复用模式；
  · 即"经验 → 技能 → 检索"这条链在写入口处断开，技能只落磁盘，门面表
    与模式表永久为空，召回侧 `search_skills_table / search_patterns_table`
    查不到任何东西。

【修复（纯新增，零改 A 类文件）】
  1. `sync_skills_table()`  磁盘技能 + library + 图谱 skill 实体 → `skills` 表
                             （幂等，按 name 判重）
  2. `distill_patterns()`   经验库按 (domain, tool_used) 聚合成效能模式：
                              高成功率 → ACCEPT 规则（优先选该工具）
                              低成功率 → AVOID 规则（换工具/降权）
                             跨域通用工具 → GENERALIZE 规则
                             写入 `patterns` 表（pattern 字段存 JSON 规则）
  3. `patch_skill_extractor()` 包 `SkillExtractor._persist_skill`：新技能落盘
                             即同步进门面表（顺带节流刷新模式），异常一律吞掉
  4. `boot()`               启动一次对账（幂等），失败仅记日志，不影响启动

【开关 / 回滚】
  data/experience_backflow.json -> {"enabled": false}（热生效，无需重启）
  或 config.EXPERIENCE_BACKFLOW_ENABLED = False（缺失时默认 True）

【对外 API】
  enabled / boot / sync_skills_table / distill_patterns /
  patch_skill_extractor / status / recall_skills / recall_patterns
────────────────────────────────────────────────────────────────────
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

__all__ = [
    "enabled",
    "boot",
    "sync_skills_table",
    "distill_patterns",
    "patch_skill_extractor",
    "status",
    "recall_skills",
    "recall_patterns",
]

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
STATE_FILE = os.path.join(PROJECT_ROOT, "data", "experience_backflow.json")
SKILLS_DIR = os.path.join(PROJECT_ROOT, "skills")
SKILLS_LIBRARY_FILE = os.path.join(PROJECT_ROOT, "memory", "skills_library.json")
EXPERIENCES_FILE = os.path.join(PROJECT_ROOT, "memory", "evolution",
                                "experiences.json")

_LOCK = threading.RLock()
_LAST_PATTERN_TS = [0.0]
_PATCHED = [False]

# 模式提炼阈值
MIN_SUPPORT = 4          # 单 (domain, tool) 最少样本数
ACCEPT_RATE = 0.75       # 建议采用阈值
AVOID_RATE = 0.30        # 建议回避阈值
MAX_PATTERNS = 400       # 单轮入库上限


# ────────────────────────────── 开关与工具 ──────────────────────────────
def _read_state() -> Dict[str, Any]:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(**kw: Any) -> None:
    st = _read_state()
    st.update(kw)
    st["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:  # noqa: BLE001
        pass


def enabled() -> bool:
    """双开关：config 打底（默认 True）+ 状态文件热生效覆盖。"""
    try:
        from backend import config
        base = bool(getattr(config, "EXPERIENCE_BACKFLOW_ENABLED", True))
    except Exception:  # noqa: BLE001
        base = True
    st = _read_state()
    if "enabled" in st:
        try:
            return bool(st["enabled"])
        except Exception:  # noqa: BLE001
            return base
    return base


def _kg():
    from backend.memory.knowledge_graph import KnowledgeGraph
    return KnowledgeGraph()


def _read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def _safe_name(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "").strip())


# ─────────────────────── 1) 磁盘/图谱技能 → skills 表 ───────────────────────
def _disk_skills() -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    lib = _read_json(SKILLS_LIBRARY_FILE, [])
    if isinstance(lib, list):
        for it in lib:
            if not isinstance(it, dict):
                continue
            n = _safe_name(it.get("name"))
            if not n:
                continue
            out.setdefault(n, {
                "name": n,
                "summary": str(it.get("description") or "")[:500],
                "source": str(it.get("source") or "skills_library"),
                "content": str(it.get("experience_source") or ""),
            })
    try:
        for fn in os.listdir(SKILLS_DIR):
            if not fn.endswith(".json"):
                continue
            obj = _read_json(os.path.join(SKILLS_DIR, fn), None)
            if not isinstance(obj, dict):
                continue
            n = _safe_name(obj.get("name") or os.path.splitext(fn)[0])
            if not n:
                continue
            prompt = str(obj.get("prompt") or "")
            out[n] = {
                "name": n,
                "summary": str(obj.get("description") or "")[:500],
                "source": str(obj.get("source") or "skills_dir"),
                "content": prompt[:4000],
                "tags": [t for t in (obj.get("domain"), obj.get("tool_used"))
                         if t],
            }
    except Exception as exc:  # noqa: BLE001
        logger.warning("experience_backflow: 扫描 skills 目录失败: %s", exc)
    return out


def _graph_skill_entities(kg) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    try:
        con = kg._conn  # noqa: SLF001 - 只读查询，无写副作用
        rows = con.execute(
            "SELECT name, content FROM entities WHERE entity_type='skill'"
        ).fetchall()
        for r in rows:
            n = _safe_name(r[0])
            if n:
                out.setdefault(n, {"name": n, "summary": str(r[1] or "")[:500],
                                   "source": "kg_entity", "content": ""})
    except Exception as exc:  # noqa: BLE001
        logger.debug("experience_backflow: 读 skill 实体失败: %s", exc)
    return out


def sync_skills_table(kg=None, limit: Optional[int] = None) -> Dict[str, Any]:
    """磁盘技能 + library + 图谱实体 → KG `skills` 门面表（幂等 upsert）。"""
    kg = kg or _kg()
    merged: Dict[str, Dict[str, Any]] = {}
    for src in (_graph_skill_entities(kg), _disk_skills()):
        for n, d in src.items():
            cur = merged.get(n)
            if not cur:
                merged[n] = d
                continue
            # 磁盘优先（正文更全）
            if len(d.get("content") or "") >= len(cur.get("content") or ""):
                tags = list({*(cur.get("tags") or []), *(d.get("tags") or [])})
                merged[n] = {**cur, **d, "tags": tags}

    names = sorted(merged)[:limit] if limit else sorted(merged)
    written = 0
    for n in names:
        d = merged[n]
        tags = d.get("tags") or _infer_tags(d)
        try:
            kg.register_skill_edge(
                name=n,
                summary=d.get("summary") or "",
                tags=list(tags) if not isinstance(tags, list) else tags,
                source=d.get("source") or "backflow",
                content=d.get("content") or "",
            )
            written += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("experience_backflow: register_skill 失败 %s: %s", n, exc)
    res = {"candidates": len(merged), "written": written}
    _write_state(last_skill_sync=res, last_skill_sync_ts=time.time())
    return res


def _infer_tags(d: Dict[str, Any]) -> List[str]:
    tags: List[str] = []
    src = str(d.get("source") or "")
    if src:
        tags.append(src[:40])
    name = str(d.get("name") or "")
    for tok in re.split(r"[_\-\s]+", name)[:4]:
        if tok:
            tags.append(tok[:24])
    return tags[:6]


# ───────────────────────── 2) 经验库 → patterns 表 ─────────────────────────
def _load_experiences() -> List[Dict[str, Any]]:
    data = _read_json(EXPERIENCES_FILE, {"experiences": []})
    ex = data.get("experiences", []) if isinstance(data, dict) else data
    return ex if isinstance(ex, list) else []


def _rate(bucket: Dict[str, Any]) -> float:
    n = bucket["n"]
    return (bucket["ok"] / n) if n else 0.0


def distill_patterns(kg=None, min_support: int = MIN_SUPPORT,
                     max_patterns: int = MAX_PATTERNS) -> Dict[str, Any]:
    """经验库 → (domain, tool) 效能模式 → `patterns` 表（幂等，按 name 判重）。"""
    kg = kg or _kg()
    exps = _load_experiences()
    agg: Dict[tuple, Dict[str, Any]] = defaultdict(
        lambda: {"n": 0, "ok": 0, "score": 0.0, "last_ts": ""})
    tool_all: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"n": 0, "ok": 0, "domains": set()})

    for e in exps:
        if not isinstance(e, dict):
            continue
        dom = _safe_name(e.get("domain")) or "unknown"
        tool = _safe_name(e.get("tool_used")) or "unknown"
        ok = e.get("success")
        if ok is None:
            ok = str(e.get("final_result") or "").startswith("成功")
        ok = bool(ok)
        try:
            score = float(e.get("outcome_score") or 0.0)
        except Exception:  # noqa: BLE001
            score = 0.0
        b = agg[(dom, tool)]
        b["n"] += 1
        b["ok"] += 1 if ok else 0
        b["score"] += score
        ts = str(e.get("ts") or "")
        if ts > b["last_ts"]:
            b["last_ts"] = ts
        t = tool_all[tool]
        t["n"] += 1
        t["ok"] += 1 if ok else 0
        t["domains"].add(dom)

    rows: List[Dict[str, Any]] = []
    for (dom, tool), b in agg.items():
        n = b["n"]
        if n < min_support:
            continue
        r = _rate(b)
        avg = b["score"] / n if n else 0.0
        if r >= ACCEPT_RATE:
            kind, verdict = "ACCEPT", "优先选用"
        elif r <= AVOID_RATE:
            kind, verdict = "AVOID", "换用其它工具或提高校验"
        else:
            continue
        name = f"{kind}:{dom}/{tool}"
        rule = {
            "if": {"domain": dom, "tool": tool},
            "then": {"action": verdict, "kind": kind},
            "stats": {"n": n, "success_rate": round(r, 3),
                      "avg_outcome_score": round(avg, 3)},
            "last_seen": b["last_ts"],
            "version": 1,
        }
        rows.append({
            "name": name,
            "pattern": json.dumps(rule, ensure_ascii=False),
            "summary": (f"域 {dom} 使用 {tool}：{n} 次，成功率 {r:.0%}，"
                        f"均值 {avg:.2f} → {verdict}"),
            "tags": [dom, tool, kind],
            "source": "experience_backflow",
        })

    # 跨域通用工具（在多域都保持高成功率）
    for tool, t in tool_all.items():
        n = t["n"]
        if n < min_support * 2 or len(t["domains"]) < 3:
            continue
        r = t["ok"] / n
        if r < ACCEPT_RATE:
            continue
        name = f"GENERALIZE:{tool}"
        rule = {
            "if": {"tool": tool, "domains_covered": len(t["domains"])},
            "then": {"action": "跨域通用工具，缺专用方案时优先兜底", "kind": "GENERALIZE"},
            "stats": {"n": n, "success_rate": round(r, 3),
                      "domains": sorted(t["domains"])[:12]},
            "version": 1,
        }
        rows.append({
            "name": name,
            "pattern": json.dumps(rule, ensure_ascii=False),
            "summary": f"工具 {tool} 覆盖 {len(t['domains'])} 个域、{n} 次，"
                       f"成功率 {r:.0%} → 可用作通用兜底",
            "tags": [tool, "GENERALIZE"],
            "source": "experience_backflow",
        })

    rows.sort(key=lambda x: -json.loads(x["pattern"])["stats"]["n"])
    rows = rows[:max_patterns]
    written = 0
    for r in rows:
        try:
            kg.register_pattern_edge(name=r["name"], pattern=r["pattern"],
                                summary=r["summary"], tags=list(r["tags"]),
                                source=r["source"])
            written += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("experience_backflow: register_pattern 失败 %s: %s",
                         r["name"], exc)
    res = {"experiences": len(exps), "candidates": len(rows), "written": written}
    _write_state(last_pattern_sync=res, last_pattern_sync_ts=time.time())
    _LAST_PATTERN_TS[0] = time.time()
    return res


# ───────────────────── 3) 新技能落盘即入表（钩子） ─────────────────────
def patch_skill_extractor(refresh_interval: float = 300.0) -> bool:
    """包 SkillExtractor._persist_skill：落盘后同步门面表；幂等。"""
    if _PATCHED[0] or not enabled():
        return _PATCHED[0]
    try:
        from backend.evolution.skill_extractor import SkillExtractor
    except Exception as exc:  # noqa: BLE001
        logger.warning("experience_backflow: 导入 SkillExtractor 失败: %s", exc)
        return False
    orig = SkillExtractor._persist_skill
    if getattr(orig, "_backflow_wrapped", False):
        _PATCHED[0] = True
        return True

    def _wrapped(self, skill, *a, **kw):
        out = orig(self, skill, *a, **kw)
        try:
            kg = _kg()
            name = _safe_name((skill or {}).get("name"))
            if name:
                kg.register_skill_edge(
                    name=name,
                    summary=str(skill.get("description") or "")[:500],
                    tags=[str(skill.get("domain") or ""),
                          str(skill.get("tool_used") or "")],
                    source=str(skill.get("source") or "skill_extractor"),
                    content=str(skill.get("prompt") or "")[:4000],
                )
            # 节流刷新模式（经验库随后续演化持续增长）
            if time.time() - _LAST_PATTERN_TS[0] > refresh_interval:
                distill_patterns(kg)
        except Exception as exc:  # noqa: BLE001
            logger.debug("experience_backflow: 落盘钩子跳过: %s", exc)
        return out

    _wrapped._backflow_wrapped = True  # type: ignore[attr-defined]
    try:
        SkillExtractor._persist_skill = _wrapped
        _PATCHED[0] = True
        _write_state(hook_patched=True, hook_ts=time.time())
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("experience_backflow: 挂载钩子失败: %s", exc)
        return False


# ───────────────────────── 4) 启动对账 / 状态 / 召回 ─────────────────────────
def boot(force: bool = False) -> Dict[str, Any]:
    """启动一次回流对账（幂等）；失败仅记日志。force=True 忽略开关。"""
    if not force and not enabled():
        return {"enabled": False, "skipped": True}
    with _LOCK:
        out: Dict[str, Any] = {"enabled": True}
        try:
            out["skills"] = sync_skills_table()
        except Exception as exc:  # noqa: BLE001
            out["skills_error"] = f"{type(exc).__name__}: {exc}"
        try:
            out["patterns"] = distill_patterns()
        except Exception as exc:  # noqa: BLE001
            out["patterns_error"] = f"{type(exc).__name__}: {exc}"
        try:
            out["hook"] = patch_skill_extractor()
        except Exception as exc:  # noqa: BLE001
            out["hook_error"] = f"{type(exc).__name__}: {exc}"
        _write_state(last_boot=out, last_boot_ts=time.time())
        return out


def status() -> Dict[str, Any]:
    """回流状态：门面表/模式表行数、开关、最近对账结果。"""
    out: Dict[str, Any] = {"enabled": enabled(), "hook_patched": _PATCHED[0]}
    try:
        kg = _kg()
        con = kg._conn  # noqa: SLF001
        out["skills_table"] = con.execute(
            "SELECT COUNT(*) FROM skills").fetchone()[0]
        out["patterns_table"] = con.execute(
            "SELECT COUNT(*) FROM patterns").fetchone()[0]
        out["exp_entities"] = con.execute(
            "SELECT COUNT(*) FROM entities WHERE entity_type='experience'"
        ).fetchone()[0]
    except Exception as exc:  # noqa: BLE001
        out["db_error"] = f"{type(exc).__name__}: {exc}"
    st = _read_state()
    out["last_boot"] = st.get("last_boot")
    out["last_pattern_sync"] = st.get("last_pattern_sync")
    return out


def _query_terms(query: str) -> List[str]:
    """把查询切成可 LIKE 的检索词（英文/数字串 + 中文 2-4 字片段）。"""
    q = str(query or "")
    terms: List[str] = []
    terms += re.findall(r"[A-Za-z][A-Za-z0-9_\-\.]{1,40}", q)
    for seg in re.findall(r"[\u4e00-\u9fa5]{2,}", q):
        terms.append(seg)
        for k in (4, 3, 2):
            for i in range(0, max(0, len(seg) - k + 1), max(1, k - 1)):
                frag = seg[i:i + k]
                if len(frag) == k:
                    terms.append(frag)
    seen, out = set(), []
    for x in terms:
        x = x.strip()
        if len(x) < 2 or x in seen:
            continue
        seen.add(x)
        out.append(x)
    return out[:8]


def recall_skills(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """从门面表召回技能：多词 LIKE 合并去重（供认知/演化链复用）。"""
    try:
        kg = _kg()
    except Exception:  # noqa: BLE001
        return []
    got: Dict[Any, Dict[str, Any]] = {}
    for term in (_query_terms(query) or [query]):
        try:
            for r in kg.search_skills_table(term, limit=limit):
                got.setdefault(r.get("id"), r)
        except Exception:  # noqa: BLE001
            continue
        if len(got) >= limit:
            break
    return list(got.values())[:limit]


def recall_patterns(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """从模式表召回可执行规则（ACCEPT/AVOID/GENERALIZE），多词合并去重。"""
    try:
        kg = _kg()
    except Exception:  # noqa: BLE001
        return []
    got: Dict[Any, Dict[str, Any]] = {}
    for term in (_query_terms(query) or [query]):
        try:
            for r in kg.search_patterns_table(term, limit=limit):
                got.setdefault(r.get("id"), r)
        except Exception:  # noqa: BLE001
            continue
    return list(got.values())[:limit]
