"""技能注册与匹配（V8-2：技能注册匹配，与工具注册解耦）。

- 复用 backend/core/skill_matcher.match_skills 的 dict 召回能力（V8-1 已修复
  _skill_field 兼容 Skill 对象与 dict，本模块直接喂 dict 技能即可召回）。
- 登记技能归属域：register_skill(entry, domain) 维护 domain → [技能] 索引。
- domain_skills(domain)：返回某专业域可用技能清单（来自 agent_registry 内置
  6 域技能绑定 + 运行时注册项）。
- 与 backend/tools/registry.py 完全解耦：技能注册不触碰工具注册表。
"""

from __future__ import annotations

import os
import json
from typing import Any, Dict, List, Optional

from ..core.skill_matcher import match_skills
from .agent_registry import AGENT_DOMAINS

# ── [V8-VARIANT e29912455_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912455_probe_60
    import time as _v8_time_e29912455_probe_60
    _V8_T0_e29912455_probe_60 = _v8_time_e29912455_probe_60.monotonic()
    _V8_BUDGET_e29912455_probe_60 = 60.0

    def _v8_report_e29912455_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912455_probe_60.monotonic() - _V8_T0_e29912455_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912455_probe_60) and _used > _V8_BUDGET_e29912455_probe_60
        print("[V8-VARIANT e29912455_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912455_probe_60, _over), flush=True)

    _v8_atexit_e29912455_probe_60.register(_v8_report_e29912455_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["register_skill", "unregister_skill", "search_skills", "domain_skills", "load_builtin_domains"]

# ---------------------------------------------------------------------------
# 登记表
# ---------------------------------------------------------------------------

# skill_name -> entry（entry 为 dict，含 name/description/prompt/domain 等字段）
SKILL_REGISTRY: Dict[str, dict] = {}

# domain -> [skill_name, ...]（登记顺序）
DOMAIN_SKILLS: Dict[str, List[str]] = {}


def _to_entry(skill: Any, domain: Optional[str] = None) -> dict:
    """把 Skill 对象 / dict 规整为登记条目（dict 形态，供 match_skills 直接召回）。"""
    if isinstance(skill, dict):
        entry = dict(skill)
    else:
        entry = {}
        for k in ("name", "description", "prompt", "domain", "score",
                  "updated_at", "source", "tool_used", "experience_source"):
            v = getattr(skill, k, None)
            if v is not None:
                entry[k] = v
    entry.setdefault("name", entry.get("name", "") or "unnamed_skill")
    if domain:
        entry["domain"] = domain
    return entry


def register_skill(entry: Any, domain: Optional[str] = None) -> str:
    """登记一个技能（dict 或 Skill 对象）。

    domain 优先取显式参数；其次取 entry 的 domain 字段；再次按名称/描述关键词
    推断归属域；推断不到则登记到 knowledge_mgmt（知识管理域默认收纳）。
    返回技能名。
    """
    e = _to_entry(entry, domain)
    name = e.get("name", "") or "unnamed_skill"
    d = e.get("domain", "") or ""
    if not d or d not in AGENT_DOMAINS:
        d = _infer_domain(name + " " + e.get("description", ""))
    e["domain"] = d
    SKILL_REGISTRY[name] = e
    if d not in DOMAIN_SKILLS:
        DOMAIN_SKILLS[d] = []
    if name not in DOMAIN_SKILLS[d]:
        DOMAIN_SKILLS[d].append(name)
    return name


def unregister_skill(name: str) -> bool:
    """[P1-DYNSYNC 2026-10-24] 热卸载技能（从登记表与域索引移除）。

    与 register_skill 幂等覆盖语义配套：删除技能定义文件 / 显式卸载时调用。
    仅作用于内存登记（SKILL_REGISTRY / DOMAIN_SKILLS），不触碰磁盘。
    返回是否确实移除。
    """
    name = str(name or "").strip()
    if not name:
        return False
    entry = SKILL_REGISTRY.pop(name, None)
    if entry is None:
        return False
    d = entry.get("domain") or ""
    if d in DOMAIN_SKILLS and name in DOMAIN_SKILLS[d]:
        DOMAIN_SKILLS[d].remove(name)
    return True


def _infer_domain(text: str) -> str:
    """按关键词粗略推断技能归属域（fallback：knowledge_mgmt）。"""
    t = str(text or "")
    rules = {
        "system_ops": ["系统", "运维", "cpu", "内存", "磁盘", "进程", "服务", "gpu", "system"],
        "code_dev": ["代码", "编程", "脚本", "python", "开发", "编码", "code", "编译"],
        "data_eng": ["数据", "csv", "excel", "统计", "清洗", "etl", "pandas", "data"],
        "network_sec": ["安全", "漏洞", "攻击", "防护", "渗透", "暴破", "security"],
        "auto_test": ["测试", "用例", "冒烟", "pytest", "回归", "test", "验证"],
        "knowledge_mgmt": ["知识", "记忆", "技能", "文档", "检索", "协议", "经验", "索引"],
    }
    best, best_n = "knowledge_mgmt", 0
    for d, kws in rules.items():
        n = sum(1 for k in kws if k.lower() in t.lower())
        if n > best_n:
            best, best_n = d, n
    return best


def _load_library_index(root: Optional[str] = None) -> int:
    """把 memory/skills_library.json（dict 索引）整库登记进注册表（幂等）。

    返回本次新登记数量。skills_library.json 为 list[dict]（V8-1 已统一为
    162 条 list[dict] 结构），每条含 name/description 等字段。
    """
    base = root or os.path.join(os.path.dirname(__file__), "..", "..")
    lib = os.path.join(base, "memory", "skills_library.json")
    if not os.path.exists(lib):
        return 0
    try:
        with open(lib, "r", encoding="utf-8") as f:
            items = json.load(f)
    except Exception:  # noqa: BLE001
        return 0
    if not isinstance(items, list):
        return 0
    n = 0
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("name")
        if not name or name in SKILL_REGISTRY:
            continue
        register_skill(it)
        n += 1
    return n


def search_skills(query: str, top_k: int = 6, min_score: float = 0.25) -> List[tuple]:
    """按任务文本召回技能（内存注册表优先，KG skills 门面表兜底）。

    兜底链路（2026-11-13 外区经验回流接线）：本地注册表命中不足 top_k 时，
    从知识图谱 `skills` 表（磁盘技能 + 提炼技能已由 experience_backflow 回流）
    补齐，避免"只提炼不使用"的单向闭环。
    """
    entries = list(SKILL_REGISTRY.values())
    hits = match_skills(query, entries, top_k=top_k, min_score=min_score) if entries else []
    if len(hits) >= top_k:
        return hits

    class _KgSkill:
        __slots__ = ("name", "description", "prompt")

        def __init__(self, d: dict) -> None:
            self.name = str(d.get("name") or "")
            self.description = str(d.get("summary") or "")
            self.prompt = str(d.get("content") or "")

    try:
        from ..memory import experience_backflow as _bf
        seen = {str(getattr(sk, "name", "") if not isinstance(sk, dict) else sk.get("name"))
                for sk, _ in hits}
        for row in _bf.recall_skills(query, limit=top_k * 2):
            n = str(row.get("name") or "")
            if not n or n in seen:
                continue
            hits.append((_KgSkill(row), round(max(float(min_score), 0.3), 4)))
            seen.add(n)
            if len(hits) >= top_k:
                break
    except Exception:  # noqa: BLE001 - 兜底失败不影响主召回
        pass
    return hits[:top_k]


def domain_skills(domain: str, *, include_library: bool = True) -> List[dict]:
    """返回某专业域可用技能清单（dict 条目列表）。

    优先级：agent_registry 内置域技能绑定 > 运行时 register_skill 登记项。
    include_library=True 时首次调用自动整库加载 skills_library.json 索引。
    """
    d = (domain or "").strip().lower()
    if d not in AGENT_DOMAINS:
        # 中文别名兼容
        from .agent_registry import DOMAIN_ALIASES
        d = DOMAIN_ALIASES.get(d, d)
        if d not in AGENT_DOMAINS:
            return []

    if include_library and not _LIB_LOADED_FLAG[0]:
        _load_library_index()
        _LIB_LOADED_FLAG[0] = True

    # 内置绑定（agent_registry.AGENT_DOMAINS[d].skills）
    bound = set(AGENT_DOMAINS[d].skills)
    # 运行时登记项（含整库加载后按 domain 索引）
    runtime = set(DOMAIN_SKILLS.get(d, []))
    names = [n for n in AGENT_DOMAINS[d].skills if n in SKILL_REGISTRY]
    for n in runtime:
        if n not in names:
            names.append(n)
    out: List[dict] = []
    for n in names:
        e = SKILL_REGISTRY.get(n)
        if e:
            out.append(dict(e))
    return out


# 惰性整库加载标记（进程内一次）
_LIB_LOADED_FLAG: List[bool] = [False]


def load_builtin_domains(root: Optional[str] = None) -> int:
    """主动加载：先整库登记 skills_library.json，再登记 6 域专精技能文件。

    root: 项目根目录（缺省自动推断 backend/agents/../../）。
    返回新登记技能数。冒烟/初始化时调用一次即可。
    """
    n = _load_library_index(root)
    base = root or os.path.join(os.path.dirname(__file__), "..", "..")
    # 6 域专精技能文件（skills/ 目录，dict 格式与 skills_library 同构）
    domain_files = {
        "system_ops": "系统运维专精技能.json",
        "code_dev": "代码开发专精技能.json",
        "data_eng": "数据工程专精技能.json",
        "network_sec": "网络安全专精技能.json",
        "knowledge_mgmt": "知识管理专精技能.json",
        "auto_test": "自动化测试专精技能.json",
    }
    for d, fname in domain_files.items():
        fp = os.path.join(base, "skills", fname)
        if not os.path.exists(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                it = json.load(f)
            if isinstance(it, dict) and it.get("name"):
                it["domain"] = d
                if it["name"] not in SKILL_REGISTRY:
                    register_skill(it)
                    n += 1
        except Exception:  # noqa: BLE001
            continue
    _LIB_LOADED_FLAG[0] = True
    return n


# 模块导入时不做磁盘 I/O（保持零副作用）；显式调用 load_builtin_domains 加载。
