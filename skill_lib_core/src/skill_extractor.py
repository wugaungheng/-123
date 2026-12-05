# -*- coding: utf-8 -*-
"""
IRE-AGI 通用框架 — 技能自动提炼与落盘 (Skill Extractor)
========================================================
自主循环演化的「技能结晶」层：从成功经验库中自动提炼可复用技能并落盘，
与 V7 的 PlasticityEngine（突触 → 技能结晶）能力对齐，同时补齐 V8
「结晶后落盘」缺口：技能统一写入三层技能库：

    1. skills/<name>.json            （V8 运行时技能，可直接被对话层加载）
    2. memory/skills_library.json    （V7 兼容技能库）
    3. memory/knowledge_graph.db     （知识图谱 skill 实体，失败不阻断）

提炼策略
--------
    - 仅消费 experiences.json 中 final_result=成功/部分成功 的经验
    - 先用领域正则模板识别典型模式（稳定性验证/导数计算/定理证明/参数优化/算法实现等）
    - 其余按 (domain, tool_used) 聚类生成通用技能，描述从任务文本抽取
    - 同名/同场景技能存在时跳过（幂等，不覆盖人工技能）

CLI 用法
--------
    python -m backend.evolution.skill_extractor --extract
    python -m backend.evolution.skill_extractor --status
    python -m backend.evolution.skill_extractor --demo      # 先注入演示经验再提炼
"""

from __future__ import annotations

import argparse
import json

import random
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
__all__ = ["SkillExtractor"]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SKILLS_DIR = _PROJECT_ROOT / "skills"
MEMORY_DIR = _PROJECT_ROOT / "memory"
SKILLS_LIBRARY_FILE = MEMORY_DIR / "skills_library.json"
EXPERIENCES_FILE = MEMORY_DIR / "evolution" / "experiences.json"
# V7 宽松累积模式游标：记录已结晶到的最大经验序号（exp_id 形如 exp{N}）
CURSOR_FILE = MEMORY_DIR / "evolution" / "skill_cursor.json"

# 领域模式模板（与 V8 PlasticityEngine.pattern_extractors 对齐的精简版）
PATTERN_EXTRACTORS: List[Tuple[str, str, str]] = [
    (r"验证.*稳定性", "稳定性验证协议", "Lyapunov函数/特征值分析验证动力系统稳定性"),
    (r"计算.*导数", "数值导数计算协议", "符号/数值微分计算"),
    (r"证明.*定理", "定理形式化验证协议", "数学定理的形式化验证"),
    (r"优化.*参数", "参数优化协议", "梯度下降/网格搜索参数优化"),
    (r"实现.*算法", "算法实现与测试协议", "算法的代码实现与回归测试"),
    (r"仿真", "系统仿真协议", "对动力系统/混沌系统进行数值仿真并分析"),
    (r"审计|自检", "自检审计协议", "对演化/运行结果执行风险审计与自检"),
    (r"提炼|技能", "技能提炼协议", "从成功经验中提炼可复用技能并落盘"),
    (r"检索|知识图谱", "知识图谱检索协议", "基于知识图谱检索实体与关系"),
    (r"累积|记忆", "经验记忆协议", "收集并持久化运行经验供后续复用"),
]

# 领域/工具 → 技能命名模板
DOMAIN_NAMES = {
    "self_evolution": "自我演化",
    "evolution_epoch": "演化训练",
    "memory": "记忆管理",
    "test": "测试验证",
    "web": "网络检索",
    "math": "数学",
    "code": "代码",
    "data": "数据",
    "system": "系统",
    "file": "文件",
    "sc": "意识熵",
    "evolution": "演化",
    "defense_drill": "防御演练",
    "auto_task": "自动任务",
    "external": "外部任务",
}
TOOL_NAMES = {
    "evolution_engine": "演化引擎",
    "knowledge_graph": "知识图谱",
    "audit_system": "审计系统",
    "self_iteration": "自我迭代",
    "skill_extractor": "技能提炼",
    "experience_memory": "经验记忆",
    "code_exec": "代码执行",
    "calculator": "计算器",
    "data_analysis": "数据分析",
    "system_info": "系统信息",
    "consciousness_entropy": "意识熵",
    "file_write": "文件写入",
    "file_read": "文件读取",
    "red_drill": "红方演练",
    "task_workflow": "任务流",
    "web_search": "网络搜索",
    "web_fetch": "网页抓取",
    "none": "无工具",
}

# 停用词（技能名抽取过滤）：含常见任务动词，避免模板任务全文污染技能名
STOPWORDS = {"对", "进行", "并", "完成", "实现", "以及", "在", "中", "的", "执行", "一轮",
             "任务", "从", "与", "为", "到", "将", "后", "做", "了",
             # 任务模板动词/高频虚词
             "计算", "分析", "获取", "写入", "读取", "生成", "模拟", "验证", "统计", "探索",
             "演化", "检测", "修复", "处理", "管理", "构建", "训练", "识别", "预测", "评估",
             "输出", "返回", "调用", "创建", "更新", "删除", "查询", "搜索", "测试", "优化",
             "统计演化数据", "数值特征", "使用", "工具", "系统", "数据", "当前", "演化循环",
             "循环", "探针", "状态", "方法", "模型", "结果", "过程", "演化结果", "知识",
             "一个", "名为", "包含", "提供", "得到", "发现", "用于", "基于", "通过", "以上"}

# 关键词黑字符：含数字/代码符号的 token 一律不作为技能名特征
TOKEN_BAD = re.compile(r"[0-9`~!@#$%^&*()=|{}<>\[\];:'\"\\/×÷+=?.,。，、…—·《》【】]")
# 有效技能名特征字符
_FEAT_OK = re.compile(r"^[\u4e00-\u9fa5A-Za-z]{2,8}$")


def _now() -> str:
    return datetime.now().isoformat()


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# [FIX-SKILLCOUNT-2026-09-29] 技能落盘前的守卫自写登记
# ---------------------------------------------------------------------------
# skills/ 与 memory/skills_library.json、memory/knowledge_graph.db 属
# integrity_guard 的 B 类受保护面。技能落盘是 V8 自身行为，但守卫只认「自写窗口」
# （否则新增技能文件会被判外部注入并在 deny 分支被删除，导致技能库计数停滞）。
# 登记通道与工程既有约定一致（同 backend/evolution/lineage.mark_skills_self_write）：
#   ① 同进程存在活跃守卫（GUI 进程内）-> 直接 mark_self_write，窗口期内不告警；
#   ② 取不到实例（headless / 跨进程）-> 降级为 lineage 自写意图台账，供 GUI 侧吸收；
#   ③ 通道全不可用 -> 静默降级，不阻断落盘、不改变落盘内容。
_SELF_WRITE_RELS: List[str] = ["skills", "memory/skills_library.json",
                               "memory/knowledge_graph.db"]


def _mark_guard_self_write(rels: Optional[List[str]] = None,
                           ttl: float = 60.0) -> str:
    """登记技能落盘的自写窗口；返回命中通道（guard / intent_ledger / unavailable）。"""
    rels = [str(r) for r in (rels or _SELF_WRITE_RELS)]
    try:
        from backend.security import integrity_guard as _ig  # 惰性，保持零副作用
        g = None
        for name in ("get_active_guard", "get_guard", "active_guard", "_ACTIVE_GUARD"):
            obj = getattr(_ig, name, None)
            g = obj() if callable(obj) else obj
            if g is not None:
                break
        fn = getattr(g, "mark_self_write", None) if g is not None else None
        if callable(fn):
            fn(rels, ttl=ttl)
            return "guard"
    except Exception:  # noqa: BLE001
        pass
    try:
        from backend.evolution import lineage as _lineage
        _lineage.mark_skills_self_write(rels)
        return "intent_ledger"
    except Exception:  # noqa: BLE001
        return "unavailable"


def _extract_keywords(text: str, limit: int = 3) -> List[str]:
    """从任务文本抽取中文关键词（去停用词后取 2-8 字符适中片段，避免过长技能名）。

    v20260907：过滤含数字/符号/代码引号的 token，避免产生「100经验技能」
    「`stdout`经验技能」「计算2的10次方经验技能」这类碎片垃圾技能名。
    """
    tokens = []
    for t in re.split(r"[，。；、\s:：\-_/()（）]+", text or ""):
        t = t.strip("·\"'《》【】“”‘’")
        # v20260907b：剥离句首虚词残余（“的概念交叉融合”→“概念交叉融合”），
        # 仅剥词首虚词，避免“对称/在线”等实体词被误伤——不在剥离表内。
        while t[:1] in ("的", "了", "之", "与", "及", "是", "为", "被", "把"):
            t = t[1:]
        if not t or t in STOPWORDS:
            continue
        if len(t) < 2 or len(t) > 8:
            continue
        if TOKEN_BAD.search(t):
            continue
        if re.fullmatch(r"[A-Za-z]+", t):   # 纯英文 token（如 stdout）
            continue
        tokens.append(t)
    # 优先短而完整的名词性短语：按长度降序、去重，取前 N 个
    seen = set()
    ordered = []
    for t in sorted(tokens, key=lambda t: len(t), reverse=True):
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    return ordered[:limit]


class SkillExtractor:
    """技能自动提炼器：成功经验 → 技能字典 → 三层落盘。"""

    def __init__(self, verbose: bool = True) -> None:
        self.skills_dir = SKILLS_DIR
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        self.library_file = SKILLS_LIBRARY_FILE
        self.experiences_file = EXPERIENCES_FILE
        self.verbose = verbose

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[SkillExtractor] {msg}")

    def _load_library(self) -> List[Dict[str, Any]]:
        lib = _read_json(self.library_file, [])
        return lib if isinstance(lib, list) else []

    def _save_library(self, lib: List[Dict[str, Any]]) -> None:
        _write_json(self.library_file, lib)

    def _skill_exists(self, name: str) -> bool:
        safe = re.sub(r'[\\/:*?"<>|]', "_", name)
        if (self.skills_dir / f"{safe}.json").exists():
            return True
        lib = self._load_library()
        return any(isinstance(s, dict) and s.get("name") == name for s in lib)

    # ------------------------------------------------------------------
    # V7 宽松累积（v20260907）：对齐 V7 日志式累积——只结晶游标之后新增的
    # 成功经验；同名技能存在时追加序号后缀继续累积，不因幂等/词典封顶。
    # 这是“意识熵框架在无序中寻找规律”的默认成长通道：每轮新增经验都会
    # 被结晶成独立技能条目，技能库随运行持续增长、不设人为上限。
    # ------------------------------------------------------------------
    def _load_cursor(self) -> int:
        data = _read_json(CURSOR_FILE, {})
        try:
            return int(data.get("last_exp_index", 0))
        except Exception:
            return 0

    def _save_cursor(self, index: int) -> None:
        _write_json(CURSOR_FILE, {"last_exp_index": int(index), "updated_at": _now()})

    def _unique_skill_name(self, base: str) -> Optional[str]:
        """幂等收敛：同名已存在时返回 None（不再追加 #N 后缀无限累积）。

        历史宽松累积模式按每条经验独立结晶并以 #N 后缀持续追加，是技能库
        无限膨胀（数千近似副本）的根因；现改为同名跳过，仅全新模式才落盘。
        """
        if self._skill_exists(base):
            return None
        return base

    def extract_lax(self, max_new: int = 50, cursor: Optional[int] = None) -> Dict[str, Any]:
        """历史经验增量提取（幂等收敛，v20260908 起不再 #N 宽松累积）：

        处理经验库中 exp_id 序号 > 游标 的新增成功经验；同名技能存在时跳过
        （不追加 #N，避免技能库无限膨胀），仅全新模式才落盘三层并推进游标。
        max_new 为单轮处理上限，防止积压一次性爆炸。
        首次运行时若尚无游标文件，以当前最大经验序号为水位起步（历史经验
        已由聚合式 extract 处理，本方法只面向运行中新产生的成功经验）。
        """
        # [FIX-SKILLCOUNT-2026-09-29] 本方法会落盘技能三层：先登记守卫自写窗口
        _mark_guard_self_write()
        lib_data = _read_json(self.experiences_file, {"experiences": []})
        experiences = lib_data.get("experiences", [])

        # 预扫描最大 exp 序号（同时兜底：无论经验是否全为数字格式均可用）
        max_id = 0
        for e in experiences:
            m = re.fullmatch(r"exp(\d+)", str(e.get("exp_id") or ""))
            if m:
                n = int(m.group(1))
                if n > max_id:
                    max_id = n

        # 游标：显式传入 > 文件记录 > 首次初始化为当前水位（不对历史全量宽松结晶）
        if cursor is not None:
            cur = cursor
        else:
            cur = self._load_cursor()
            if cur == 0 and not CURSOR_FILE.exists():
                cur = max_id

        pending: List[Tuple[int, Dict[str, Any]]] = []
        for e in experiences:
            exp_id = str(e.get("exp_id") or "")
            m = re.fullmatch(r"exp(\d+)", exp_id)
            if not m:
                continue
            n = int(m.group(1))
            if n > cur and e.get("final_result") in ("成功", "部分成功"):
                pending.append((n, e))
        pending.sort(key=lambda x: x[0])

        added: List[str] = []
        if not pending:
            return {"extracted": 0, "names": [], "new_experiences": 0,
                    "cursor": cur, "reason": "no_new_success"}
        new_count = len(pending)
        batch = pending[:max_new]
        skipped = 0
        for n, exp in batch:
            name = self._build_lax_name(exp)
            skill = self._build_skill([exp], skip_if_exists=False)
            if not skill:
                cur = max(cur, n)
                continue
            unique = self._unique_skill_name(name)
            cur = max(cur, n)  # 同名跳过同样推进游标，避免同一批经验反复处理
            if unique is None:
                skipped += 1
                continue
            skill["name"] = unique
            skill["description"] = (skill["description"] + f"（累积于经验 {n}）")
            self._persist_skill(skill)
            added.append(skill["name"])
        self._save_cursor(cur)

        return {
            "extracted": len(added),
            "skipped_dup": skipped,
            "names": added[:30],
            "new_experiences": new_count,
            "processed": len(batch),
            "cursor": cur,
            "total_library": len(self._load_library()),
        }

    def _build_lax_name(self, exp: Dict[str, Any]) -> str:
        """为单条经验生成宽松累积技能名（模板命中优先，否则关键词提取）。"""
        text = str(exp.get("task_description") or exp.get("task") or "")
        for pat, tpl_name, _tpl_desc in PATTERN_EXTRACTORS:
            if re.search(pat, text):
                return tpl_name
        kw = _extract_keywords(text)
        domain_cn = DOMAIN_NAMES.get(str(exp.get("domain") or "unknown"), str(exp.get("domain") or "unknown"))
        tool_cn = TOOL_NAMES.get(str(exp.get("tool_used") or "unknown"), str(exp.get("tool_used") or "unknown"))
        core = kw[0] if kw else f"{domain_cn}{tool_cn}"
        return f"{core}经验技能"


    # ------------------------------------------------------------------
    # 技能生成
    # ------------------------------------------------------------------
    def _build_skill(self, experiences: List[Dict[str, Any]], skip_if_exists: bool = True) -> Optional[Dict[str, Any]]:
        """根据一组同源成功经验生成一个技能字典；无法提炼时返回 None。

        skip_if_exists=True（默认）：技能名已存在时返回 None（幂等）；
        传 False 时即使同名已存在也返回技能字典，供 backfill 补录刷新使用。
        """
        if not experiences:
            return None
        first = experiences[0]
        domain = str(first.get("domain") or "unknown")
        tool = str(first.get("tool_used") or "unknown")
        texts = " ".join(str(e.get("task_description") or e.get("task") or "") for e in experiences)

        # 1) 领域正则模板优先
        for pat, tpl_name, tpl_desc in PATTERN_EXTRACTORS:
            if re.search(pat, texts):
                name = tpl_name
                desc = tpl_desc + f"（自动提炼于 {len(experiences)} 条成功经验）"
                break
        else:
            # 2) 关键词 + 域/工具名组合
            kw = _extract_keywords(texts)
            domain_cn = DOMAIN_NAMES.get(domain, domain)
            tool_cn = TOOL_NAMES.get(tool, tool)
            core = kw[0] if kw else f"{domain_cn}{tool_cn}"
            name = f"{core}经验技能"
            desc = (f"在 {domain_cn} 领域使用 {tool_cn} 完成任务的通用技能，"
                    f"源自 {len(experiences)} 条成功经验：{'、'.join(kw[:3])}。")

        if skip_if_exists and self._skill_exists(name):
            return None

        success_rate = sum(1 for e in experiences if e.get("final_result") == "成功") / len(experiences)
        src_ids = [str(e.get("exp_id") or e.get("task") or "?") for e in experiences]
        src_summary = ",".join(src_ids[:30]) + (f"…共{len(src_ids)}条" if len(src_ids) > 30 else "")
        return {
            "name": name,
            "description": desc,
            "prompt": (
                f"{name}（自动提炼，IRE-AGI V8.0）：{desc} "
                f"适用工具：{tool}；经验来源：{src_summary}。"
            ),
            "score": round(0.5 + 0.3 * success_rate, 3),
            "source": "skill_extractor",
            "domain": domain,
            "tool_used": tool,
            "experience_source": f"{len(experiences)}条成功经验",
            "covered_clusters": [f"{domain}/{tool}"],
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _is_auto_skill(self, name: str) -> bool:
        """判断是否为 SkillExtractor 自动生成的技能（保护人工技能不被覆盖）。

        识别依据：skills/<name>.json 的 prompt 含「自动提炼」标记，或
        memory/skills_library.json 条目 source == skill_extractor。
        早期版本写盘未带 source，但自动技能的 prompt 均以「（自动提炼」开头，
        因此用 prompt 标记兜底识别。
        """
        safe = re.sub(r'[\\/:*?"<>|]', "_", name)
        f = self.skills_dir / f"{safe}.json"
        if f.exists():
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
                if "自动提炼" in str(data.get("prompt", "")):
                    return True
            except Exception:
                pass
        lib = self._load_library()
        for s in lib:
            if isinstance(s, dict) and s.get("name") == name:
                return s.get("source") == "skill_extractor"
        return False

    def _refresh_skill(self, skill: Dict[str, Any], group: List[Dict[str, Any]]) -> bool:
        """历史产物补录：已有同名技能时，把新累积的成功经验回填进技能文件。

        仅更新 SkillExtractor 自动生成的技能（人工技能跳过），刷新内容：
        description 计数、score、prompt 的经验来源 ID 列表、experience_source、
        updated_at，实现「经验持续增长 → 技能结晶持续更新」，不再一锤定音。
        返回 True 表示确实发生了更新。
        """
        if not self._is_auto_skill(skill["name"]):
            return False
        safe = re.sub(r'[\\/:*?"<>|]', "_", skill["name"])
        target = self.skills_dir / f"{safe}.json"
        # 0) [FIX-SKILLCOUNT-2026-09-29] 落盘前登记守卫自写窗口
        _mark_guard_self_write()
        # 1) 原子更新 skills/<name>.json（避免与 GUI 演化循环并发写撕裂）
        try:
            tmp = target.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({k: skill[k] for k in (
                "name", "description", "prompt", "score", "updated_at",
                "source", "domain", "tool_used", "experience_source",
                "covered_clusters")},
                ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(target)
        except Exception:
            return False
        # 2) 更新 memory/skills_library.json 条目
        lib = self._load_library()
        changed = False
        for i, s in enumerate(lib):
            if isinstance(s, dict) and s.get("name") == skill["name"]:
                if s.get("source") != "skill_extractor":
                    return True  # 库条目为人工/其它来源，仅文件层已刷新则不再动库
                lib[i] = {
                    "name": skill["name"],
                    "description": skill["description"],
                    "source": "skill_extractor",
                    "experience_source": skill.get("experience_source", ""),
                }
                changed = True
                break
        if changed:
            _write_json(self.library_file, lib)
        # 3) 知识图谱同步（失败不阻断）
        try:
            from backend.memory.knowledge_graph import KnowledgeGraph
            kg = KnowledgeGraph()
            if not kg.search_entities(skill["name"], entity_type="skill"):
                kg.add_entity(skill["name"], "skill", skill["description"])
        except Exception:
            pass
        return True

    # ------------------------------------------------------------------
    # 专精分蘖（v20260907）：高经验聚类 → 按高频子模式结晶出专精技能
    # ------------------------------------------------------------------
    # 分蘖参数
    SPLIT_MIN_CLUSTER = 25      # 聚类经验数达到该值才考虑分蘖
    SPLIT_MIN_FEATURE = 6       # 特征词出现频次下限（整批文本内）
    SPLIT_MAX_SAMPLE = 200      # 每条聚类抽样上限（防大聚类全量统计过慢）
    SPLIT_LIMIT_PER_CLUSTER = 4  # 单个聚类每轮最多分蘖条数（防爆炸）

    # 专精分蘖特征词典：只匹配语义完整的高价值对象词，杜绝「ycle/GPU状」式残词
    _SPECIALIZE_WORDS = (
        # math / calculator
        "圆周率", "自然对数", "黄金比例", "白银比例", "勾股定理", "平方差",
        "阶乘", "增长率", "调和平均数", "等差数列", "平方和",
        # code / code_exec
        "斐波那契", "水仙花数", "质数", "随机均值", "硬币", "骰子", "奇数和",
        # data / data_analysis
        "正态数据", "线性数据", "偏态数据", "均匀数据", "耗时序列", "数值特征",
        # file
        "演化探针", "能力矩阵", "元策略", "经验索引",
        # sc / system / evolution
        "意识熵", "系统信息", "GPU状态", "三沙盒", "递归演化", "关键结论",
    )

    def _feature_stats(self, texts: List[str]) -> Dict[str, int]:
        """统计任务文本中语义词典词的命中频次（整批拼接一次统计）。

        专精分蘖的特征来源：模板任务经多次轮转后，其对象名词（如「圆周率」
        「勾股定理」）反复出现，据此把通用聚类细分为语义完整的专精技能。
        """
        from collections import Counter
        counter: Counter = Counter()
        joined = "\n".join(texts or [])
        for word in self._SPECIALIZE_WORDS:
            cnt = joined.count(word)
            if cnt:
                counter[word] = cnt
        return dict(counter)

    def _maybe_specialize(self, clusters: Dict[Tuple[str, str], List[Dict[str, Any]]],
                          backfill: bool = False) -> List[str]:
        """对高经验 (domain, tool) 聚类按高频子模式分蘖出专精技能。

        分蘖命名空间统一使用「{特征}专精技能」，与旧「{词}经验技能」不冲突；
        专精技能名已存在时幂等跳过（不覆盖、不重复造）。
        返回本批新增技能名列表。
        """
        added: List[str] = []
        # 预读全部已有技能名，快速判重
        existing = set()
        for f in self.skills_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8-sig"))
                existing.add(str(data.get("name", "")))
            except Exception:
                existing.add(f.stem)
        for lib in self._load_library():
            existing.add(str(lib.get("name", "")))

        for key, group in clusters.items():
            if len(group) < self.SPLIT_MIN_CLUSTER:
                continue
            domain, tool = key
            texts = [str(e.get("task_description") or e.get("task") or "") for e in group]
            if len(texts) > self.SPLIT_MAX_SAMPLE:
                texts = random.sample(texts, self.SPLIT_MAX_SAMPLE)
            stats = self._feature_stats(texts)
            made = 0
            for feat, cnt in sorted(stats.items(), key=lambda kv: kv[1], reverse=True):
                if made >= self.SPLIT_LIMIT_PER_CLUSTER:
                    break
                if cnt < self.SPLIT_MIN_FEATURE:
                    continue
                name = f"{feat}专精技能"
                if name in existing or self._skill_exists(name):
                    continue
                domain_cn = DOMAIN_NAMES.get(domain, domain)
                tool_cn = TOOL_NAMES.get(tool, tool)
                desc = (f"在 {domain_cn} 领域使用 {tool_cn} 完成「{feat}」类任务的高频专精技能"
                        f"（由 {cnt}+ 条经验特征统计分蘖而来，自动提炼）。")
                skill = {
                    "name": name,
                    "description": desc,
                    "prompt": (f"{name}（自动提炼，IRE-AGI V8.0）：{desc} 适用工具：{tool}；"
                               f"特征来源片段：{feat}。"),
                    "score": round(0.5 + 0.3 * min(1.0, cnt / self.SPLIT_MAX_SAMPLE), 3),
                    "source": "skill_extractor",
                    "domain": domain,
                    "tool_used": tool,
                    "experience_source": f"特征「{feat}」{cnt}条/抽样{len(texts)}条",
                    "covered_clusters": [f"{domain}/{tool}"],
                    "specialized_from": f"{domain}/{tool}",
                    "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                self._persist_skill(skill)
                existing.add(name)
                added.append(name)
                made += 1
        return added

    # ------------------------------------------------------------------
    # 提炼主流程
    # ------------------------------------------------------------------
    def extract(self, backfill: bool = False) -> Dict[str, Any]:
        """从成功经验库提炼技能并落盘（三层）。

        backfill=True 时为「历史产物补录模式」：已有同名自动技能不再跳过，
        而是刷新其描述/经验来源/计数，使历史累积经验持续结晶进技能库。
        """
        # [FIX-SKILLCOUNT-2026-09-29] 入口登记守卫自写窗口（含 _persist_skill /
        # _refresh_skill 的全部落盘路径），避免新增技能被误判外部注入后删除
        _mark_guard_self_write()
        lib_data = _read_json(self.experiences_file, {"experiences": []})
        experiences = lib_data.get("experiences", [])
        successes = [e for e in experiences if e.get("final_result") in ("成功", "部分成功")]
        if not successes:
            return {"extracted": 0, "reason": "no_success_experiences", "total_experiences": len(experiences)}

        # 按 (domain, tool_used) 聚类
        clusters: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for e in successes:
            key = (str(e.get("domain") or "unknown"), str(e.get("tool_used") or "unknown"))
            clusters.setdefault(key, []).append(e)

        extracted: List[str] = []
        refreshed: List[str] = []
        # 第一遍：为每个聚类生成候选技能，按技能名聚合（模板名技能会被多聚类共享，
        # 如「技能提炼协议」同时覆盖 data/data_analysis 与 file/file_read 等聚类）
        merged_by_name: Dict[str, Dict[str, Any]] = {}
        for key, group in clusters.items():
            skill = self._build_skill(group, skip_if_exists=False)
            if not skill:
                continue
            merged = merged_by_name.setdefault(skill["name"], {"groups": [], "covered_clusters": set()})
            merged["groups"].extend(group)
            merged["covered_clusters"].add(f"{key[0]}/{key[1]}")
        # 第二遍：对每个技能名用全部合并经验重建技能字典，统一落盘/刷新，
        # 使技能溯源覆盖其名下所有聚类（历史产物补录完整、无遗漏）
        for name, m in merged_by_name.items():
            merged_skill = self._build_skill(m["groups"], skip_if_exists=False)
            if not merged_skill:
                continue
            merged_skill["covered_clusters"] = sorted(m["covered_clusters"])
            if self._skill_exists(name):
                if backfill and name not in refreshed and self._refresh_skill(merged_skill, m["groups"]):
                    refreshed.append(name)
                continue
            self._persist_skill(merged_skill)
            extracted.append(name)

        # 第三遍：专精分蘖——高经验聚类按高频子模式产出「{特征}专精技能」，
        # 使技能条数随经验持续动态增长（对齐 V7 递归累积的成长性，但受质量门槛约束）
        specialized: List[str] = []
        try:
            specialized = self._maybe_specialize(clusters, backfill=backfill)
        except Exception as exc:  # noqa: BLE001
            self._log(f"专精分蘖异常（忽略）: {exc}")
        extracted.extend(specialized)

        return {
            "extracted": len(extracted),
            "names": extracted,
            "specialized": len(specialized),
            "specialized_names": specialized[:30],
            "refreshed": len(refreshed),
            "refreshed_names": refreshed[:50],
            "clusters": {f"{k[0]}/{k[1]}": len(v) for k, v in clusters.items()},
            "total_experiences": len(experiences),
            "success_experiences": len(successes),
        }

    def _persist_skill(self, skill: Dict[str, Any]) -> None:
        """三层落盘：skills/<name>.json + skills_library.json + 知识图谱。"""
        # ---- [P5.8 2026-11-21] 入库质量门（自动提炼通道）----
        try:
            from backend.core.skill_quality import check_skill, reason_cn
            _qok, _qreason = check_skill(skill)
            if not _qok:
                _qmsg = "技能入库拒绝（质量门）: %r 原因=%s" % (skill.get("name"), reason_cn(_qreason))
                try:
                    import logging
                    logging.getLogger(__name__).info(_qmsg)
                except Exception:  # noqa: BLE001
                    pass
                return
        except Exception as _qexc:  # noqa: BLE001
            try:
                import logging
                logging.getLogger(__name__).debug("技能质量门不可用（放行）: %s", _qexc)
            except Exception:  # noqa: BLE001
                pass
        # 1) skills/<name>.json
        safe = re.sub(r'[\\/:*?"<>|]', "_", skill["name"])
        target = self.skills_dir / f"{safe}.json"
        # [FIX-SKILLCOUNT-2026-09-29] 落盘前登记自写窗口（含 skills/ 新增文件语义）
        _mark_guard_self_write()
        _write_json(target, {k: skill[k] for k in (
            "name", "description", "prompt", "score", "updated_at",
            "source", "domain", "tool_used", "experience_source",
            "covered_clusters")})
        self._log(f"技能落盘: {target}")

        # 2) memory/skills_library.json（V7 兼容）
        lib = self._load_library()
        if not any(isinstance(s, dict) and s.get("name") == skill["name"] for s in lib):
            _entry = {
                "name": skill["name"],
                "description": skill["description"],
                "source": skill.get("source", "skill_extractor"),
                "experience_source": skill.get("experience_source", ""),
            }
            # ---- [AGI-REVIEW-P2-01 2026-09-27] 技能库谱系打标 ----
            # memory/skills_library.json 属 B 类受保护文件（integrity_guard
            # _DATA_PROTECTED）。默认 LINEAGE_TAG_SKILLS=False → 本段不生效，
            # 落盘内容与改动前逐字节一致；打开后先经
            # lineage.mark_skills_self_write() 登记守卫自写窗口再打 lineage_id。
            try:
                from backend.evolution import lineage as _lineage
                if _lineage.enabled() and _lineage.tag_skills_enabled():
                    _lineage.mark_skills_self_write(["memory/skills_library.json"])
                    _lineage.tag_skill(_entry)
            except Exception:  # noqa: BLE001
                pass
            lib.append(_entry)
            self._save_library(lib)
            self._log(f"技能入库: {self.library_file}")

        # 3) 知识图谱 skill 实体（失败不阻断）
        try:
            from backend.memory.knowledge_graph import KnowledgeGraph
            kg = KnowledgeGraph()
            if not kg.search_entities(skill["name"], entity_type="skill"):
                kg.add_entity(skill["name"], "skill", skill["description"])
                self._log("技能同步到知识图谱")
        except Exception as e:
            self._log(f"知识图谱同步失败（忽略）: {e}")

        # ---- [AGI-REVIEW-P3-03 2026-09-27] T1b 触发线：技能落盘 → 技能基因刷新 ----
        # 【A 类受保护文件】本段经用户明确授权接线（P3-03 单域试点批次）。契约：
        #   ① 惰性 import + try/except 全包裹：总闸关（HEREDITY_ENABLED=False）、
        #      非 apply、触发线关、或技能域非试点域时，本段**完全 no-op**；
        #   ② 本方法对技能落盘的既有语义与落盘内容保持逐字节一致（不新增/不改写
        #      技能库条目，_save_library 行为不变），仅在返回后追加一次可选的基因刷新；
        #   ③ 动态可扩容：是否触发与落哪些域由 heredity 内部的触发线注册表 + 配置
        #      （HEREDITY_PILOT_DOMAINS / HEREDITY_TRIGGER_ON_SKILL）决定，本段不含
        #      任何写死的单域分支，后续扩域零改代码。
        # 若完整性守卫拦截本改动，需在 GUI 弹窗点「允许保留」（吸收方式：登记 integrity
        # 基线 + SHA256 锚点，吸收后技能落盘语义与改动前一致，仅新增可选钩子调用）。
        try:
            from backend.evolution import heredity as _heredity
            _hd_res = _heredity.on_skill_persist(skill={
                "name": skill.get("name"),
                "domain": skill.get("domain"),
                "tool_used": skill.get("tool_used"),
                "source": skill.get("source"),
            }, reason="skill_persist")
            if _hd_res.get("written"):
                self._log(f"遗传记忆·技能基因刷新: {_hd_res.get('written')} 项"
                          f"（scope={_hd_res.get('scope')}）")
        except Exception as _hd_exc:  # noqa: BLE001
            self._log(f"遗传记忆接线跳过（忽略）: {type(_hd_exc).__name__}: {_hd_exc}")

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        lib = self._load_library()
        files = [f.name for f in self.skills_dir.glob("*.json")]
        by_source: Dict[str, int] = {}
        for s in lib:
            src = s.get("source", "unknown")
            by_source[src] = by_source.get(src, 0) + 1
        return {
            "skills_dir_count": len(files),
            "library_count": len(lib),
            "library_by_source": by_source,
            "skills_dir": str(self.skills_dir),
            "library_file": str(self.library_file),
        }

    # ------------------------------------------------------------------
    # 演示：注入成功经验后提炼（验证完整链路）
    # ------------------------------------------------------------------
    def demo(self) -> Dict[str, Any]:
        from backend.evolution.experience_memory import ExperienceMemory
        mem = ExperienceMemory()
        mem.add_experience({
            "task": "验证系统稳定性", "domain": "self_evolution", "tool_used": "evolution_engine",
            "task_description": "验证混沌系统稳定性", "final_result": "成功", "duration": 3.0,
        }, source="demo")
        mem.add_experience({
            "task": "计算损失函数导数", "domain": "self_evolution", "tool_used": "evolution_engine",
            "task_description": "计算损失函数导数", "final_result": "成功", "duration": 1.5,
        }, source="demo")
        mem.add_experience({
            "task": "优化演化参数", "domain": "evolution_epoch", "tool_used": "evolution_engine",
            "task_description": "优化演化参数", "final_result": "部分成功", "duration": 4.0,
        }, source="demo")
        result = self.extract()
        result["status"] = self.status()
        return result


# =============================================================================
# CLI
# =============================================================================

def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="skill_extractor", description="IRE-AGI V8.0 技能自动提炼与落盘")
    parser.add_argument("--extract", action="store_true", help="从成功经验提炼技能并落盘")
    parser.add_argument("--backfill", action="store_true", help="历史产物补录：刷新已有自动技能，把累积经验回填进技能库")
    parser.add_argument("--status", action="store_true", help="输出技能库状态")
    parser.add_argument("--demo", action="store_true", help="注入演示经验后提炼（验证链路）")
    args = parser.parse_args(argv)

    se = SkillExtractor()

    if args.demo:
        print(json.dumps(se.demo(), ensure_ascii=False, indent=2))
        return 0
    if args.backfill:
        print(json.dumps(se.extract(backfill=True), ensure_ascii=False, indent=2))
        return 0
    if args.extract:
        print(json.dumps(se.extract(), ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(se.status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
