# -*- coding: utf-8 -*-
"""
IRE-AGI v8.0 Subsystem — 自循环演化引擎
Self-Cyclic Evolution Engine: 7 Agents → Strong AGI Framework

    KnowledgeDiscoveryAgent  →  外部知识获取 (arXiv/GitHub/HN)
    TaskDiversificationAgent →  任务多元化 + 难度自适应
    MetaLearningAgent        →  元学习 + 策略优化
    SelfReflectionAgent      →  自我反思 + 能力矩阵
    MemoryConsolidationAgent →  记忆整理 + 技能去重
    CrossDomainSynthesisAgent→  跨域合成 + 类比推理
    AnomalyDetectionAgent    →  异常检测 + 系统健康

    编排: EvolutionOrchestrator — 统一演化循环
"""

import os
import re
import json
import math
import time
import random
import urllib.request
import urllib.error
import threading

from datetime import datetime
from typing import Dict, List, Optional, Any, Tuple, Set
from dataclasses import dataclass, field
from collections import deque, defaultdict

# ── [V8-VARIANT e29912422_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912422_probe_60
    import time as _v8_time_e29912422_probe_60
    _V8_T0_e29912422_probe_60 = _v8_time_e29912422_probe_60.monotonic()
    _V8_BUDGET_e29912422_probe_60 = 60.0

    def _v8_report_e29912422_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912422_probe_60.monotonic() - _V8_T0_e29912422_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912422_probe_60) and _used > _V8_BUDGET_e29912422_probe_60
        print("[V8-VARIANT e29912422_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912422_probe_60, _over), flush=True)

    _v8_atexit_e29912422_probe_60.register(_v8_report_e29912422_probe_60)
except Exception:  # noqa: BLE001
    pass


# =============================================================================
# Config
# =============================================================================

# 数据目录统一收敛到项目根 memory/ 下，禁止写入系统根目录
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_EVO_DIR = os.path.join(_PROJECT_ROOT, "memory", "evolution")
_DATA_DIR = os.path.join(_PROJECT_ROOT, "memory")
os.makedirs(_EVO_DIR, exist_ok=True)
os.makedirs(_DATA_DIR, exist_ok=True)

EVOLUTION_STATE_FILE = os.path.join(_EVO_DIR, "evolution_state.json")
CAPABILITY_MATRIX_FILE = os.path.join(_EVO_DIR, "capability_matrix.json")
SYNTHESIS_LOG_FILE = os.path.join(_EVO_DIR, "synthesis_log.json")
LEARNING_REPORT_FILE = os.path.join(_EVO_DIR, "learning_report.json")
META_STRATEGY_FILE = os.path.join(_EVO_DIR, "meta_strategy.json")

def _p1_emit(node: str, kind: str, metrics=None, summary=None) -> None:
    """P1 全链路熵埋点入口（失败静默）。

    埋点只记结构化摘要与统计特征（类型 / 严重度 / 计数），不落用户原文。
    """
    try:
        from ..core.entropy_bus import emit_event
        emit_event(node, kind, metrics, summary)
    except Exception:  # noqa: BLE001
        pass


_ANOMALY_LOG_CACHE: Dict[str, Any] = {}


def _anomaly_log_path() -> str:
    """P1：anomaly_log 路径解析（带缓存）。

    默认 ``memory/evolution/anomaly_log.json``；当 config.ANOMALY_LOG_REDIRECT
    为 True 时改指向 config.ANOMALY_LOG_PATH（相对项目根）。该开关用于验收/测试
    与真实数据隔离——避免探针跑出的同内容重写污染主日志（其仅 mtime 变化）。
    """
    redirect = False
    rel = ""
    try:
        from .. import config as _cfg
        redirect = bool(getattr(_cfg, "ANOMALY_LOG_REDIRECT", False))
        rel = str(getattr(_cfg, "ANOMALY_LOG_PATH", "") or "").strip()
    except Exception:  # noqa: BLE001
        pass
    key = (redirect, rel)
    if _ANOMALY_LOG_CACHE.get("key") == key and _ANOMALY_LOG_CACHE.get("path"):
        return str(_ANOMALY_LOG_CACHE["path"])
    if redirect and rel:
        path = rel if os.path.isabs(rel) else os.path.join(_PROJECT_ROOT, rel)
    else:
        path = os.path.join(_EVO_DIR, "anomaly_log.json")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    except OSError:
        pass
    _ANOMALY_LOG_CACHE["key"] = key
    _ANOMALY_LOG_CACHE["path"] = path
    return path


# 兼容既有引用（启动时按配置解析一次；读写函数内部仍走 _anomaly_log_path()）
ANOMALY_LOG_FILE = _anomaly_log_path()


# =============================================================================
# Data Classes
# =============================================================================

@dataclass
class Discovery:
    source: str          # "arxiv" / "github" / "hackernews"
    title: str
    url: str
    abstract: str = ""
    keywords: List[str] = field(default_factory=list)
    domain: str = "unknown"
    novelty_score: float = 0.0
    discovered_at: str = field(default_factory=lambda: datetime.now().isoformat())

@dataclass
class TaskTemplate:
    domain: str
    difficulty: float          # 0.0-1.0
    template_type: str         # "verify" / "explore" / "synthesize" / "optimize"
    description: str
    tools_required: List[str] = field(default_factory=list)
    estimated_sc_impact: float = 0.0

@dataclass
class CapabilityScore:
    domain: str
    score: float               # 0.0-1.0 该域的掌握程度
    experience_count: int = 0
    success_rate: float = 0.0
    last_explored: str = ""
    skill_saturation: float = 0.0  # 技能饱和危险度

# [P0-CONT 2026-11-06] 严重度连续刻度（唯一真源）：连续分 → 语义标签。
# 标签只用于展示/兼容，分桶与状态判定一律由连续分派生；未知名自动落入中带。
_SEV_SCALE: tuple[tuple[float, str], ...] = (
    (0.0, "low"), (0.42, "medium"), (0.78, "high"), (0.95, "critical"))
_SEV_NAME_SEED: Dict[str, float] = {name: edge for edge, name in _SEV_SCALE}
_SEV_UNKNOWN_SEED: float = 0.58


def _sev_label(score: float) -> str:
    label = _SEV_SCALE[0][1]
    try:
        s = float(score)
    except (TypeError, ValueError):
        return label
    for edge, name in _SEV_SCALE:
        if s >= edge:
            label = name
    return label


def _sev_score_of(rec: Any) -> float:
    """异常记录连续严重度：优先取记录自带的 severity_score；
    否则由 severity 名映射（未知名 → 中带 0.58，不丢弃、不当作无异常）。"""
    # [P0-CONT 2026-11-06 修] 入参不再只认对象属性：dict / 纯档名 / 纯数值
    # 都能折算，否则把 dict 形状的异常命中传进来时会恒定返回中带 0.58，
    # 造成"连续化表面生效、实际所有记录同分"的隐性退化。
    if isinstance(rec, (int, float)) and not isinstance(rec, bool):
        return max(0.0, min(1.0, float(rec)))
    if isinstance(rec, str):
        return _SEV_NAME_SEED.get(rec.strip().lower(), _SEV_UNKNOWN_SEED)
    getter = (rec.get if isinstance(rec, dict) else
              (lambda k, d=None: getattr(rec, k, d)))
    try:
        raw = getter("severity_score", None)
        s = float(raw) if raw is not None else 0.0
        if s > 0.0:
            return max(0.0, min(1.0, s))
    except (TypeError, ValueError):
        pass
    name = str(getter("severity", "") or "").strip().lower()
    return _SEV_NAME_SEED.get(name, _SEV_UNKNOWN_SEED)


@dataclass
class AnomalyRecord:
    anomaly_type: str          # "sc_drop" / "repeated_failure" / "domain_locking" / "stagnation"
    severity: str              # "critical" / "high" / "medium" / "low"（标签，仅展示）
    description: str
    detected_metrics: Dict
    suggested_action: str = ""
    detected_at: str = field(default_factory=lambda: datetime.now().isoformat())
    # [P0-CONT] 连续严重度 ∈[0,1]；0.0 表示未显式给出，由 severity 名回落映射
    severity_score: float = 0.0


# =============================================================================
# Agent 1: KnowledgeDiscoveryAgent — 外部知识获取
# =============================================================================

class KnowledgeDiscoveryAgent:
    """
    从 arXiv, GitHub, Hacker News 获取最新知识。
    关键词池轮换 + 去重 + 域映射。
    """

    ARXIV_API = "http://export.arxiv.org/api/query?search_query=all:{keyword}&start=0&max_results=3&sortBy=submittedDate&sortOrder=descending"
    GITHUB_API = "https://api.github.com/search/repositories?q={keyword}+pushed:>2025-01-01&sort=updated&order=desc&per_page=3"
    HN_TOP = "https://hacker-news.firebaseio.com/v0/topstories.json"
    HN_ITEM = "https://hacker-news.firebaseio.com/v0/item/{id}.json"

    KEYWORD_POOLS = {
        "math_physics": ["consciousness entropy", "nonlinear dynamics", "information field theory",
                         "quantum cognition", "topological data analysis", "phase transition", "emergent computation"],
        "cs_ai":       ["artificial general intelligence", "self-modifying code", "meta learning",
                         "recursive self-improvement", "neural architecture search", "foundation model reasoning"],
        "cognitive":   ["cognitive architecture", "active inference", "predictive processing",
                         "consciousness study", "free energy principle", "embodied cognition"],
        "philosophy":  ["philosophy of mind", "emergence theory", "complexity theory",
                         "self-reference paradox", "information ontology"],
    }

    def __init__(self):
        self._lock = threading.Lock()
        self.discovered: List[Discovery] = []
        self._seen_urls: Set[str] = set()
        self._keyword_index: Dict[str, int] = defaultdict(int)
        self._load_state()

    def _load_state(self):
        """加载已有发现记录进行去重"""
        if os.path.exists(LEARNING_REPORT_FILE):
            try:
                with open(LEARNING_REPORT_FILE, 'r', encoding='utf-8') as f:
                    report = json.load(f)
                    for item in report.get("discoveries", []):
                        self._seen_urls.add(item.get("url", ""))
                    for item in report.get("papers", []):
                        self._seen_urls.add(item.get("url", ""))
                    for item in report.get("repos", []):
                        self._seen_urls.add(item.get("url", ""))
            except Exception:
                pass

    def _map_to_domain(self, text: str) -> str:
        text_lower = text.lower()
        if any(kw in text_lower for kw in ["math", "physics", "dynamics", "entropy", "field theory"]):
            return "math_physics"
        if any(kw in text_lower for kw in ["neural", "learning", "agi", "transformer", "llm", "agent"]):
            return "cs_ai"
        if any(kw in text_lower for kw in ["cognit", "conscious", "brain", "mind", "perception"]):
            return "cognitive"
        if any(kw in text_lower for kw in ["philosoph", "ethic", "ontology", "epistem"]):
            return "philosophy"
        return "interdisciplinary"

    def _round_robin_keywords(self, count: int = 3) -> List[str]:
        """轮换关键词池，保证多样性"""
        keywords = []
        pools = list(self.KEYWORD_POOLS.keys())
        for i in range(count):
            pool = pools[(self._keyword_index["_pool_round"] + i) % len(pools)]
            pool_kw = self.KEYWORD_POOLS[pool]
            kw = pool_kw[self._keyword_index[pool] % len(pool_kw)]
            self._keyword_index[pool] += 1
            keywords.append(kw)
        self._keyword_index["_pool_round"] += 1
        return keywords

    def discover_papers(self) -> List[Discovery]:
        keywords = self._round_robin_keywords(3)
        results = []
        for kw in keywords:
            try:
                url = self.ARXIV_API.format(keyword=urllib.request.quote(kw))
                req = urllib.request.Request(url, headers={"User-Agent": "IRE-AGI/8.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read().decode('utf-8')

                entries = re.findall(
                    r'<entry>(.*?)</entry>', data, re.DOTALL
                )
                for entry in entries[:2]:
                    title_m = re.search(r'<title>(.*?)</title>', entry, re.DOTALL)
                    link_m = re.search(r'<id>(.*?)</id>', entry)
                    summary_m = re.search(r'<summary>(.*?)</summary>', entry, re.DOTALL)

                    if not title_m or not link_m:
                        continue
                    title = re.sub(r'\s+', ' ', title_m.group(1).strip())
                    link = link_m.group(1).strip()
                    if link in self._seen_urls:
                        continue
                    summary = re.sub(r'\s+', ' ', summary_m.group(1).strip())[:300] if summary_m else ""

                    disc = Discovery(
                        source="arxiv",
                        title=title,
                        url=link,
                        abstract=summary,
                        keywords=[kw],
                        domain=self._map_to_domain(title + " " + summary),
                        novelty_score=random.uniform(0.3, 0.9)
                    )
                    self._seen_urls.add(link)
                    self.discovered.append(disc)
                    results.append(disc)
                    print(f"  [Discovery] arXiv: {title[:60]}...")
            except Exception as e:
                print(f"  [Discovery] arXiv '{kw}' failed: {e}")
        return results

    def discover_repos(self) -> List[Discovery]:
        keywords = self._round_robin_keywords(2)
        results = []
        for kw in keywords:
            try:
                url = self.GITHUB_API.format(keyword=urllib.request.quote(kw))
                req = urllib.request.Request(url, headers={
                    "User-Agent": "IRE-AGI/8.0",
                    "Accept": "application/vnd.github.v3+json"
                })
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode('utf-8'))

                for item in data.get("items", [])[:2]:
                    link = item.get("html_url", "")
                    if link in self._seen_urls:
                        continue
                    disc = Discovery(
                        source="github",
                        title=item.get("full_name", ""),
                        url=link,
                        abstract=item.get("description", "") or "",
                        keywords=[kw],
                        domain=self._map_to_domain(
                            (item.get("description", "") or "") + " " + (item.get("language", "") or "")
                        ),
                        novelty_score=random.uniform(0.3, 0.9)
                    )
                    self._seen_urls.add(link)
                    self.discovered.append(disc)
                    results.append(disc)
                    print(f"  [Discovery] GitHub: {disc.title}")
            except Exception as e:
                print(f"  [Discovery] GitHub '{kw}' failed: {e}")
        return results

    def discover_news(self, max_items: int = 3) -> List[Discovery]:
        try:
            req = urllib.request.Request(self.HN_TOP, headers={"User-Agent": "IRE-AGI/8.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                story_ids = json.loads(resp.read().decode('utf-8'))[:30]

            results = []
            for sid in story_ids:
                if len(results) >= max_items:
                    break
                try:
                    item_url = self.HN_ITEM.format(id=sid)
                    req2 = urllib.request.Request(item_url, headers={"User-Agent": "IRE-AGI/8.0"})
                    with urllib.request.urlopen(req2, timeout=8) as resp2:
                        item = json.loads(resp2.read().decode('utf-8'))
                    title = item.get("title", "")
                    url = item.get("url", f"https://news.ycombinator.com/item?id={sid}")
                    if url in self._seen_urls:
                        continue
                    disc = Discovery(
                        source="hackernews",
                        title=title,
                        url=url,
                        domain=self._map_to_domain(title),
                        novelty_score=random.uniform(0.1, 0.7)
                    )
                    self._seen_urls.add(url)
                    self.discovered.append(disc)
                    results.append(disc)
                    print(f"  [Discovery] HN: {title[:60]}...")
                except Exception:
                    continue
            return results
        except Exception as e:
            print(f"  [Discovery] HN failed: {e}")
            return []

    def run_discovery_cycle(self) -> Dict:
        papers = self.discover_papers()
        repos = self.discover_repos()
        news = self.discover_news(max_items=1)

        report = {
            "timestamp": datetime.now().isoformat(),
            "total_discovered": len(papers) + len(repos) + len(news),
            "papers_count": len(papers),
            "repos_count": len(repos),
            "news_count": len(news),
            "papers": [{"title": d.title, "url": d.url, "domain": d.domain} for d in papers],
            "repos": [{"title": d.title, "url": d.url, "domain": d.domain} for d in repos],
            "news": [{"title": d.title, "url": d.url} for d in news],
            "domains_covered": list(set(d.domain for d in papers + repos + news)),
        }
        return report


# =============================================================================
# Agent 2: TaskDiversificationAgent — 任务多元化 + 难度自适应
# =============================================================================

class TaskDiversificationAgent:
    """
    基于当前系统状态生成跨域多元任务。
    难度随 S_c 和成功历史自适应调节。
    """

    DOMAINS = [
        "linear_algebra", "calculus", "probability", "statistics",
        "number_theory", "combinatorics", "graph_theory", "topology",
        "differential_equations", "complex_analysis", "real_analysis",
        "numerical_methods", "optimization", "game_theory",
        "information_theory", "coding_theory", "cryptography",
        "logic", "set_theory", "category_theory",
        "quantum_mechanics", "thermodynamics", "electromagnetism",
        "fluid_mechanics", "statistical_mechanics", "classical_mechanics",
        "relativity", "particle_physics",
        "algorithms", "data_structures", "complexity_theory",
        "automata_theory", "compiler_design", "operating_systems",
        "distributed_systems", "database_systems",
        "machine_learning", "deep_learning", "reinforcement_learning",
        "natural_language_processing", "computer_vision", "robotics",
        "control_systems", "optimal_control", "dynamical_systems",
        "signal_processing", "active_inference", "nonlinear_control",
        "moral_philosophy", "cognitive_science", "complexity_science",
        "information_ontology", "self_referential_systems",
    ]

    TASK_TYPES = {
        "verify": {
            "weight": 0.30,
            "templates": [
                "验证 {domain} 中 {concept} 的关键性质，用数值方法验证理论预期",
                "对 {domain} 的核心定理 {theorem} 构造反例检验边界条件",
                "系统性地验证 {domain} 中 {concept} 在不同初始条件下的稳定性",
            ],
            "tools": ["code_executor", "calculator"],
            "difficulty_base": 0.3,
        },
        "explore": {
            "weight": 0.35,
            "templates": [
                "探索 {domain} 中尚未覆盖的子领域 {subdomain}，建立基础认知模型",
                "在 {domain} 中发现一个反直觉现象，用 {tool} 验证并解释",
                "尝试将 {domain_A} 的方法迁移到 {domain_B}，检验适用性",
            ],
            "tools": ["code_executor", "data_analysis"],
            "difficulty_base": 0.55,
        },
        "synthesize": {
            "weight": 0.20,
            "templates": [
                "寻找 {domain_A} 与 {domain_B} 之间的深层数学结构同构",
                "将多个 {domain} 的概念统一到一个更抽象的框架下",
                "用 {domain} 的视角重新解释 S_c 意识熵公式的某项",
            ],
            "tools": ["code_executor", "data_analysis", "calculator"],
            "difficulty_base": 0.75,
        },
        "optimize": {
            "weight": 0.15,
            "templates": [
                "优化 {domain} 中 {concept} 的计算效率，压缩至少 30% 开销",
                "重新推导 {domain} 中 {concept} 的简化形式，减少复杂度",
                "设计 {domain} 的自适应参数调节策略，使成功率提升",
            ],
            "tools": ["code_executor", "data_analysis"],
            "difficulty_base": 0.65,
        },
    }

    CONCEPTS = ["相空间", "不动点", "Lyapunov函数", "分岔", "极限环", "吸引子",
                "熵产生率", "自由能", "协方差矩阵", "特征谱", "不变测度",
                "信息瓶颈", "互信息", "复杂度泛函", "热力学极限"]

    SUBDOMAINS = {
        "dynamical_systems": ["混沌同步", "耦合振子", "时滞系统", "脉冲微分方程"],
        "information_theory": ["率失真理论", "信道容量", "信息几何", "最大熵原理"],
        "machine_learning": ["元学习", "对比学习", "扩散模型", "神经ODE"],
        "cognitive_science": ["预测加工", "全局工作空间", "整合信息论", "自由能原理"],
    }

    def __init__(self):
        self.recent_task_types: deque = deque(maxlen=10)
        self.recent_domains: deque = deque(maxlen=20)
        self._generation_count = 0

    def generate_tasks(
        self,
        sc_value: float,
        covered_domains: Set[str],
        capability_scores: Dict[str, CapabilityScore],
        count: int = 5,
    ) -> List[TaskTemplate]:
        """
        根据 S_c、已覆盖域、能力矩阵，生成多元任务。
        难度随 S_c 自适应：S_c 越高难度越大。
        """

        # 批次2（2026-09-22）口径重标定：S_c 为 3.0 感知熵 [0,1] 口径时，旧 nats
        # 门（3.0/1.5）永不成立 → 策略权重恒落 else 分支（探索/合成被永久压制）。
        # 按 P0-3 阶段表同源锚点折算；SC_STAGE_SCALE="nats" 时原值返回。
        try:
            from backend.core.trust_guard import sc_gate_threshold as _sc_gate, sc_stage_target as _sc_target
        except Exception:  # noqa: BLE001 —— helper 不可用时保持旧阈值
            def _sc_gate(_v):
                return float(_v)
            def _sc_target(_v):
                return float(_v)
        _sc_hi_gate, _sc_mid_gate = _sc_target(3.0), _sc_target(1.5)
        _sc_mid_anchor = _sc_target(2.5)   # 难度锚点：normalized 0.5 / nats 2.5

        # 确定策略权重
        if sc_value > _sc_hi_gate:
            weights = {"verify": 0.10, "explore": 0.30, "synthesize": 0.40, "optimize": 0.20}
        elif sc_value > _sc_mid_gate:
            weights = {"verify": 0.20, "explore": 0.40, "synthesize": 0.25, "optimize": 0.15}
        else:
            weights = {"verify": 0.40, "explore": 0.35, "synthesize": 0.10, "optimize": 0.15}

        # 防重复：最近5次同一类型则降权
        recent_types = list(self.recent_task_types)
        for t in weights:
            if len(recent_types) >= 5 and recent_types[-5:].count(t) >= 5:
                weights[t] *= 0.2

        # 标准化权重
        total_w = sum(weights.values())
        weights = {k: v / total_w for k, v in weights.items()}

        # 域选择：优先未覆盖域
        all_domains = set(self.DOMAINS)
        unexplored = all_domains - set(covered_domains)
        weights_domain = {}
        for d in all_domains:
            if d in unexplored:
                weights_domain[d] = 3.0
            else:
                cs = capability_scores.get(d)
                if cs:
                    # 成熟域降权
                    weights_domain[d] = max(0.3, 1.5 - cs.score)
                else:
                    weights_domain[d] = 1.0

        # [DYN 2026-11-07] 难度天花板取统一刻度 critical（V8_RISK_EDGE_CRITICAL 可覆盖），不再写死 0.95
        try:
            from backend.core.dynamic_mapping import edge_of as _dm_edge_of
            _difficulty_ceiling = float(_dm_edge_of("critical", 0.95))
        except Exception:
            _difficulty_ceiling = 0.95

        tasks = []
        for _ in range(count):
            # 选任务类型
            task_type = random.choices(list(weights.keys()), weights=list(weights.values()))[0]
            tdef = self.TASK_TYPES[task_type]

            # 选域
            domain_candidates = list(weights_domain.keys())
            domain_ws = [weights_domain[d] for d in domain_candidates]
            domain = random.choices(domain_candidates, weights=domain_ws)[0]

            # 难度
            # 批次2：难度基准锚点随口径走（normalized 0.5 / nats 2.5 同一语义锚）
            difficulty = min(_difficulty_ceiling, tdef["difficulty_base"] + (sc_value - _sc_mid_anchor) * 0.08 + random.uniform(-0.1, 0.1))

            # 生成描述
            template = random.choice(tdef["templates"])
            domain_B = random.choice(list(all_domains - {domain}))
            concept = random.choice(self.CONCEPTS)
            subdomain = ""
            if domain in self.SUBDOMAINS:
                subdomain = random.choice(self.SUBDOMAINS[domain])

            desc = template.format(
                domain=domain, domain_A=domain, domain_B=domain_B,
                concept=concept, subdomain=subdomain or "核心概念",
                tool=random.choice(tdef["tools"]), theorem="核心定理"
            )

            task = TaskTemplate(
                domain=domain,
                difficulty=difficulty,
                template_type=task_type,
                description=desc,
                tools_required=tdef["tools"],
                estimated_sc_impact=0.01 + difficulty * 0.03,
            )
            tasks.append(task)
            self.recent_task_types.append(task_type)
            self.recent_domains.append(domain)
            self._generation_count += 1

        return tasks

    def detect_domain_locking(self) -> Optional[str]:
        """检测域锁定：最近20个任务是否过于集中在少数域"""
        recent = list(self.recent_domains)
        if len(recent) < 10:
            return None
        counter = defaultdict(int)
        for d in recent:
            counter[d] += 1
        if max(counter.values()) >= 8:
            return max(counter, key=counter.get)
        return None


# =============================================================================
# DeadLoopBreaker — 死循环检测 + 自动强纠
# =============================================================================

class DeadLoopBreaker:
    """
    专治死循环三大模式：
    1. 语义词重复 — 同一任务文本反复出现
    2. 域锁定 — 同一域连续过多轮
    3. 失败重试循环 — 同一域+同一错误反复失败

    策略：检测 → 告警 → 自动强制纠偏（无需人工干预）
    """

    def __init__(self, max_text_similarity: int = 3, max_same_domain: int = 8,
                 max_same_failure: int = 5):
        self.task_texts: deque = deque(maxlen=50)         # (text_hash, count)
        self.domain_sequence: deque = deque(maxlen=30)     # 域序列
        self.failure_map: Dict[str, int] = {}              # domain:error_type → count
        self.max_text_similarity = max_text_similarity
        self.max_same_domain = max_same_domain
        self.max_same_failure = max_same_failure
        self.forced_actions: List[Dict] = []               # 已执行的强制纠偏

    def feed_task(self, task_description: str, domain: str):
        """记录每个生成的任务"""
        # 文本哈希（取前60字符做模糊匹配）
        text_key = self._normalize(task_description[:60])
        self.task_texts.append(text_key)

        # 域序列
        self.domain_sequence.append(domain)

    def feed_failure(self, domain: str, error_type: str):
        """记录失败"""
        key = f"{domain}|{error_type}"
        self.failure_map[key] = self.failure_map.get(key, 0) + 1

    def feed_success(self, domain: str):
        """成功时衰减该域的失败计数"""
        for key in list(self.failure_map.keys()):
            if key.startswith(f"{domain}|"):
                self.failure_map[key] = max(0, self.failure_map[key] - 1)

    def _normalize(self, text: str) -> str:
        """轻量归一化：去空格 + 去标点 + 取前40字"""
        import string
        t = text.replace(' ', '').translate(str.maketrans('', '', string.punctuation))
        return t[:40]

    def check_dead_loop(self) -> Optional[Dict]:
        """
        综合检测死循环，返回挂起的强制纠偏动作。

        优先级：文本重复 > 失败重试 > 域锁定
        """
        # ── 检测 1: 任务文本高度相似 ──
        if len(self.task_texts) >= 10:
            recent = list(self.task_texts)
            counter: Dict[str, int] = {}
            for t in recent[-15:]:
                counter[t] = counter.get(t, 0) + 1
            for norm_text, count in counter.items():
                if count >= self.max_text_similarity:
                    return {
                        "pattern": "dead_loop_text_repeat",
                        "severity": "critical",
                        "detail": f"最近15个任务中，相同文本出现 {count} 次",
                        "auto_action": "force_task_pool_reset",
                        "action_detail": "清空任务池，强制生成16个跨域多元任务（6领域 × 2-3任务）",
                        "escalation_level": 3,  # 0=suggest, 1=warn, 2=modify, 3=force_reset
                    }

        # ── 检测 2: 失败重试死循环 ──
        dead_failures = {k: v for k, v in self.failure_map.items()
                        if v >= self.max_same_failure}
        if dead_failures:
            worst_key = max(dead_failures, key=dead_failures.get)
            domain, error = worst_key.split("|", 1)
            return {
                "pattern": "dead_loop_failure_retry",
                "severity": "high",
                "detail": f"域 [{domain}] 上重复失败 {dead_failures[worst_key]} 次（错误: {error}）",
                "auto_action": "force_skip_domain",
                "action_detail": f"强制剔除域 [{domain}]，至少 10 轮内不再生成该域任务",
                "target_domain": domain,
                "escalation_level": 2,
            }

        # ── 检测 3: 域锁定 ──
        if len(self.domain_sequence) >= 15:
            from collections import Counter as C
            recent = list(self.domain_sequence)[-15:]
            counter = C(recent)
            top_domain, top_count = counter.most_common(1)[0]
            if top_count >= self.max_same_domain:
                return {
                    "pattern": "dead_loop_domain_locking",
                    "severity": "medium",
                    "detail": f"域 [{top_domain}] 占据最近15轮中的 {top_count} 次",
                    "auto_action": "force_domain_rotation",
                    "action_detail": f"暂停域 [{top_domain}]，强制轮转到未探索域",
                    "target_domain": top_domain,
                    "escalation_level": 1,
                }

        return None  # 无死循环

    def generate_forced_tasks(self, banned_domains: Set[str] = None) -> List:
        """强制生成16个跨域多元任务（认知电击模式）"""
        banned_domains = banned_domains or set()

        CORE_DOMAINS = {
            "数学基础":   ["证明素数有无穷多个", "推导贝叶斯定理并举例说明",
                          "验证Riemann假设在10^6以内的数值表现"],
            "物理模型":   ["数值求解双摆混沌系统并绘制相图",
                          "模拟Ising模型的相变行为", "验证Maxwell方程组的规范不变性"],
            "计算机科学": ["实现一个自我修复的代码沙盒框架",
                          "分析Transformer注意力机制的数学性质",
                          "设计一个分布式共识协议的简化版本"],
            "认知科学":   ["模拟预测加工（Predictive Processing）的信息流动",
                          "对比全局工作空间理论与整合信息论的异同",
                          "分析神经可塑性与Hebbian学习的数学模型"],
            "控制论":     ["设计自适应PID控制器并测试鲁棒性",
                          "模拟Lyapunov稳定性在非线性系统的应用"],
            "交叉领域":   ["探索信息熵与热力学熵的形式统一",
                          "将动力系统相空间概念映射到深度学习梯度流"],
        }

        tasks = []
        for domain, templates in CORE_DOMAINS.items():
            if domain not in banned_domains:
                for tmpl in templates:
                    tasks.append({
                        "domain": domain,
                        "description": tmpl,
                        "phase": "emergence" if "交叉" in domain or "认知" in domain else "exploration",
                        "type": "forced_reset",
                    })
        return tasks

    def execute_escalation(self, detection: Dict) -> Dict:
        """执行自动纠偏，返回执行结果"""
        action = detection["auto_action"]
        result = {
            "action": action,
            "timestamp": datetime.now().isoformat(),
            "trigger": detection["pattern"],
            "detail": detection["action_detail"],
        }

        if action == "force_task_pool_reset":
            tasks = self.generate_forced_tasks()
            result["new_tasks"] = tasks
            result["task_count"] = len(tasks)
            self.forced_actions.append(result)

        elif action == "force_skip_domain":
            target = detection["target_domain"]
            tasks = self.generate_forced_tasks(banned_domains={target})
            result["new_tasks"] = tasks
            result["banned_domain"] = target
            result["task_count"] = len(tasks)
            self.forced_actions.append(result)

        elif action == "force_domain_rotation":
            target = detection["target_domain"]
            tasks = self.generate_forced_tasks(banned_domains={target})
            result["new_tasks"] = tasks
            result["paused_domain"] = target
            result["task_count"] = len(tasks)
            self.forced_actions.append(result)

        return result

    def reset_counters(self):
        """认知电击后重置计数"""
        self.task_texts.clear()
        self.failure_map.clear()
        print("[DeadLoopBreaker] 计数器已重置（认知电击）")


# =============================================================================
# Agent 3: MetaLearningAgent — 元学习 + 策略优化
# =============================================================================

class MetaLearningAgent:
    """
    从执行历史中学习最优策略。
    - 工具选择优化
    - 学习率/参数调优建议
    - 成功模式提取
    """

    def __init__(self):
        self.strategy_log: List[Dict] = []
        self.tool_effectiveness: Dict[str, List[float]] = defaultdict(list)
        self.domain_best_tool: Dict[str, str] = {}
        self._load_strategy()

    def _load_strategy(self):
        if os.path.exists(META_STRATEGY_FILE):
            try:
                with open(META_STRATEGY_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    self.domain_best_tool = data.get("domain_best_tool", {})
                    self.strategy_log = data.get("strategy_log", [])[-100:]
            except Exception:
                pass

    def _save_strategy(self):
        try:
            with open(META_STRATEGY_FILE, 'w', encoding='utf-8') as f:
                json.dump({
                    "domain_best_tool": self.domain_best_tool,
                    "strategy_log": self.strategy_log[-100:],
                    "updated_at": datetime.now().isoformat(),
                }, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def ingest_execution(self, task: str, domain: str, tool_used: str, success: bool, duration: float):
        """接收一次执行记录，更新策略"""
        score = 1.0 if success else 0.0
        if duration > 0:
            score -= 0.1 * math.log(max(1, duration / 10))  # 惩罚慢执行
        self.tool_effectiveness[(domain, tool_used)].append(score)

        # 更新域最佳工具
        best_tool = None
        best_score = -1
        for (d, t), scores in self.tool_effectiveness.items():
            if d == domain:
                avg = sum(scores[-10:]) / len(scores[-10:])
                if avg > best_score:
                    best_score = avg
                    best_tool = t
        if best_tool:
            self.domain_best_tool[domain] = best_tool

        entry = {
            "timestamp": datetime.now().isoformat(),
            "domain": domain,
            "tool": tool_used,
            "success": success,
            "duration": duration,
            "task": task[:100],
        }
        self.strategy_log.append(entry)
        if len(self.strategy_log) > 200:
            self.strategy_log = self.strategy_log[-200:]

        self._save_strategy()

    def recommend_tool(self, domain: str) -> str:
        """为指定域推荐最佳工具"""
        return self.domain_best_tool.get(domain, "code_executor")

    def analyze_success_patterns(self) -> Dict:
        """分析成功模式"""
        successes = [e for e in self.strategy_log[-50:] if e["success"]]
        if not successes:
            return {"patterns": [], "insight": "数据不足，无法提取成功模式"}

        # 按域统计成功率
        domain_success = defaultdict(lambda: {"success": 0, "total": 0})
        for e in self.strategy_log[-50:]:
            ds = domain_success[e["domain"]]
            ds["total"] += 1
            if e["success"]:
                ds["success"] += 1

        patterns = []
        for domain, stats in domain_success.items():
            rate = stats["success"] / max(1, stats["total"])
            if rate > 0.7 and stats["total"] >= 3:
                patterns.append({
                    "domain": domain,
                    "success_rate": round(rate, 3),
                    "recommended_tool": self.recommend_tool(domain),
                    "samples": stats["total"],
                })

        # 识别弱域
        weak_domains = []
        for domain, stats in domain_success.items():
            rate = stats["success"] / max(1, stats["total"])
            if rate < 0.4 and stats["total"] >= 3:
                weak_domains.append(domain)

        return {
            "patterns": patterns,
            "weak_domains": weak_domains,
            "total_analyzed": len(successes),
            "insight": f"提取到 {len(patterns)} 个强模式, {len(weak_domains)} 个弱域需补强",
        }

    def suggest_parameter_tuning(self, sc_history: List[float]) -> Dict:
        """基于 S_c 历史建议参数调优"""
        if len(sc_history) < 10:
            return {"suggestion": "数据不足"}

        recent = sc_history[-10:]
        avg_sc = sum(recent) / len(recent)
        trend = recent[-1] - recent[0]

        suggestions = {}

        if trend < -0.1:
            suggestions["curiosity"] = "提升好奇心到 7+，增加探索比例"
        elif trend > 0.3:
            suggestions["curiosity"] = "保持当前好奇心，增加合成任务比例"
        else:
            suggestions["curiosity"] = "微调至 5-6，保持探索-利用平衡"

        # 批次2（2026-09-22）口径重标定：avg_sc 为 3.0 感知熵 [0,1] 口径时，
        # 旧 nats 表（1.0/2.5）的门永不成立（接线"通而不动"）。按 P0-3 阶段表
        # 同源锚点折算（nats 1.0≡0.25 / 2.5≡0.5）；SC_STAGE_SCALE="nats" 时原值。
        try:
            from backend.core.trust_guard import sc_gate_threshold as _sc_gate, sc_stage_target as _sc_target
        except Exception:  # noqa: BLE001 —— helper 不可用时保持旧阈值
            def _sc_gate(_v):
                return float(_v)
            def _sc_target(_v):
                return float(_v)
        _sc_lo, _sc_hi = _sc_target(1.0), _sc_target(2.5)
        if avg_sc < _sc_lo:
            suggestions["learning_rate"] = "降低学习率，增加巩固训练"
            suggestions["task_mix"] = "增加 verify 类型任务至 50%"
        elif avg_sc > _sc_hi:
            suggestions["learning_rate"] = "适度提高学习率，加速演化"
            suggestions["task_mix"] = "增加 synthesize 类型任务至 40%"

        return suggestions


# =============================================================================
# Agent 4: SelfReflectionAgent — 自我反思 + 能力矩阵
# =============================================================================

class SelfReflectionAgent:
    """
    周期性评估自身能力矩阵。
    识别弱点、生成补强计划、检测认知偏差。
    """

    def __init__(self):
        self.capability_matrix: Dict[str, CapabilityScore] = {}
        self.reflection_log: List[Dict] = []
        self.bias_alerts: List[str] = []
        self._load_matrix()

    def _load_matrix(self):
        if os.path.exists(CAPABILITY_MATRIX_FILE):
            try:
                with open(CAPABILITY_MATRIX_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for domain, scores in data.get("matrix", {}).items():
                        self.capability_matrix[domain] = CapabilityScore(
                            domain=domain,
                            score=scores.get("score", 0.5),
                            experience_count=scores.get("experience_count", 0),
                            success_rate=scores.get("success_rate", 0.0),
                            last_explored=scores.get("last_explored", ""),
                            skill_saturation=scores.get("skill_saturation", 0.0),
                        )
            except Exception:
                pass

    def _save_matrix(self):
        try:
            data = {
                "matrix": {
                    domain: {
                        "score": cs.score,
                        "experience_count": cs.experience_count,
                        "success_rate": cs.success_rate,
                        "last_explored": cs.last_explored,
                        "skill_saturation": cs.skill_saturation,
                    }
                    for domain, cs in self.capability_matrix.items()
                },
                "updated_at": datetime.now().isoformat(),
            }
            with open(CAPABILITY_MATRIX_FILE, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def update_domain(self, domain: str, success: bool):
        """更新某个域的掌握分数"""
        if domain not in self.capability_matrix:
            self.capability_matrix[domain] = CapabilityScore(domain=domain, score=0.5)

        cs = self.capability_matrix[domain]
        cs.experience_count += 1
        cs.last_explored = datetime.now().isoformat()

        # 指数移动平均更新分数
        alpha = 0.1
        target = 1.0 if success else 0.0
        cs.score = (1 - alpha) * cs.score + alpha * target

        # 成功率
        old_successes = cs.success_rate * (cs.experience_count - 1)
        cs.success_rate = (old_successes + (1.0 if success else 0.0)) / cs.experience_count

        # 技能饱和危险度：[DYN 2026-11-07] 去掉"经验>10 且分数<0.5 → +0.05、分数>0.7 → -0.1"
        # 三处绝对档。饱和改为连续量：投入饱和度（经验量相对本矩阵经验中位数的饱和曲线）
        # × 掌握缺口（1-score），更新步长随样本量按 1/sqrt 衰减；分数一涨，缺口自动收窄，
        # 饱和自然回落，不再依赖"越过 0.7 才掉头"的开关。
        try:
            from backend.core.dynamic_mapping import env_float
            _counts = sorted(c.experience_count for c in self.capability_matrix.values()
                             if c.experience_count > 0) or [cs.experience_count]
            _med = float(_counts[len(_counts) // 2])
            n_ref = max(1.0, env_float("V8_SUBSYS_SAT_N_REF", _med))
            n_weight = 1.0 - math.exp(-float(cs.experience_count) / n_ref)
            sat_target = n_weight * max(0.0, 1.0 - float(cs.score))
            beta = 0.5 / math.sqrt(1.0 + float(cs.experience_count))
            cs.skill_saturation = min(1.0, max(0.0, float(cs.skill_saturation)
                                            + beta * (sat_target - float(cs.skill_saturation))))
        except Exception:
            pass

        self._save_matrix()

    def run_reflection(self) -> Dict:
        """执行一次完整自我反思"""
        now = datetime.now().isoformat()

        # 分类域
        strong = []
        weak = []
        stagnant = []
        # [DYN 2026-11-07] 强/弱项不再按绝对 0.7/0.4 切：改在本轮有效样本的分布内取位次
        # （强项=上游分位、弱项=下游分位），边界由数据本身决定；分布退化时回退参考刻度。
        # [DYN 2026-11-07 第二批] 同时去掉"experience_count >= 3 才入池"的准入门槛：
        # 有经验就参与，样本量只作为切分权重（权重小→影响不了切点），不再当准入条件。
        from backend.core.dynamic_mapping import edge_of, fallback_split, weighted_cuts
        pool = {d: c for d, c in self.capability_matrix.items()
                if c.experience_count > 0}
        _weights = [float(max(1, c.experience_count)) for c in pool.values()]
        cuts = weighted_cuts([c.score for c in pool.values()], _weights)
        if cuts.get("usable"):
            low_cut, high_cut = float(cuts["low"]), float(cuts["high"])
        else:
            low_cut, high_cut = fallback_split()
        # 饱和域同样只按本轮饱和度分布的上游切点判定，不再用绝对 0.5 阈值；
        # 地板取统一刻度 medium（可 V8_RISK_EDGE_MEDIUM 覆盖），避免"全都很低时也硬选一个饱和域"
        _sat_cuts = weighted_cuts([c.skill_saturation for c in pool.values()], _weights)
        _sat_floor = float(edge_of("medium", 0.42))
        sat_cut = max(_sat_floor, float(_sat_cuts["high"])) if _sat_cuts.get("usable") else _sat_floor
        _spread = max(0.02, float(high_cut) - float(low_cut))
        for domain, cs in pool.items():
            if cs.score >= high_cut:
                strong.append(domain)
            elif cs.score <= low_cut:
                weak.append(domain)
            if float(cs.skill_saturation) > 0.0 and float(cs.skill_saturation) >= sat_cut:
                stagnant.append(domain)

        # 生成认知偏差检测
        self._detect_biases()

        # 生成补强计划
        # 补强计划：[DYN 2026-11-07] 目标分不再写死 0.6（=高位切点已是动态量），
        # 周期不再用 20/3/5 这类魔数，而是按本轮强弱间距推出的"每轮典型进步幅度"折算。
        _step = max(1e-3, _spread / 2.0)
        reinforcement_plan = []
        for domain in weak[:5]:
            _cur = float(self.capability_matrix[domain].score)
            _target = min(1.0, max(float(high_cut), _cur + _step))
            reinforcement_plan.append({
                "domain": domain,
                "current_score": round(_cur, 3),
                "suggested_action": "增加该域探索任务，调低难度从基础定理开始",
                "target_score": round(_target, 3),
                "estimated_cycles": max(2, int(math.ceil((_target - _cur) / _step))),
            })

        for domain in stagnant[:3]:
            if domain not in weak:
                _cs = self.capability_matrix[domain]
                _over = max(0.0, float(_cs.skill_saturation) - sat_cut)
                _target = min(1.0, float(_cs.score) + _step)
                reinforcement_plan.append({
                    "domain": domain,
                    "current_score": round(float(_cs.score), 3),
                    "suggested_action": "技能饱和——引入新的子领域或跨域组合任务",
                    "target_score": round(_target, 3),
                    "estimated_cycles": max(2, int(math.ceil(
                        max(_over, _step) / max(1e-3, _step / 2.0)))),
                })

        reflection = {
            "timestamp": now,
            "total_domains": len(self.capability_matrix),
            "strong_domains": strong,
            "weak_domains": weak,
            "stagnant_domains": stagnant,
            "bias_alerts": self.bias_alerts[-5:],
            "reinforcement_plan": reinforcement_plan,
            "insight": self._generate_insight(strong, weak, stagnant),
        }
        self.reflection_log.append(reflection)
        if len(self.reflection_log) > 50:
            self.reflection_log = self.reflection_log[-50:]

        return reflection

    def _detect_biases(self):
        """检测常见认知偏差（阈值取自数据分布或统一刻度，不写死倍数/绝对分）"""
        now = datetime.now().isoformat()
        from backend.core.dynamic_mapping import (env_float, fallback_split,
                                                  tier_of_score, weighted_cuts)

        # 偏差1：覆盖域过窄 —— 参考下限可运行时覆盖（V8_SUBSYS_MIN_DOMAINS），不写死 5
        _min_domains = env_float("V8_SUBSYS_MIN_DOMAINS", 5.0)
        if len(self.capability_matrix) < _min_domains:
            alert = (f"[{now}] 域覆盖过窄：仅 {len(self.capability_matrix)} 个域"
                     f"（参考下限 {_min_domains:.1f}），需扩展探索范围")
            if alert not in self.bias_alerts:
                self.bias_alerts.append(alert)

        # 偏差2：舒适区效应 —— 强弱沿用同一套加权位次切分，失衡度做成 -1..+1 连续量，
        # 再由统一刻度判定是否达 high（不再用"强域数 > 弱域数×3"的固定倍数）
        pool = {d: c for d, c in self.capability_matrix.items() if c.experience_count > 0}
        if pool:
            _w = [float(max(1, c.experience_count)) for c in pool.values()]
            _cuts = weighted_cuts([c.score for c in pool.values()], _w)
            if _cuts.get("usable"):
                _lo, _hi = float(_cuts["low"]), float(_cuts["high"])
            else:
                _lo, _hi = fallback_split()
            w_strong = sum(w for c, w in zip(pool.values(), _w) if c.score >= _hi)
            w_weak = sum(w for c, w in zip(pool.values(), _w) if c.score <= _lo)
            if (w_strong + w_weak) > 0.0:
                skew = (w_strong - w_weak) / (w_strong + w_weak)  # -1 全弱 … +1 全强
                if str(tier_of_score((skew + 1.0) / 2.0)["tier"]) in ("high", "critical"):
                    alert = (f"[{now}] 认知偏差：强域经验权重 {w_strong:.0f} 远高于"
                             f"弱域 {w_weak:.0f}，存在舒适区效应")
                    if alert not in self.bias_alerts:
                        self.bias_alerts.append(alert)

        # 偏差3：单一强域霸榜 —— 强域在近几轮反思中的出现占比连续化，达高刻度才告警
        if len(self.reflection_log) >= 3:
            _win = len(self.reflection_log[-5:])
            recent_strong = [d for r in self.reflection_log[-5:] for d in r.get("strong_domains", [])]
            if recent_strong:
                from collections import Counter
                _top, _cnt = Counter(recent_strong).most_common(1)[0]
                _share = _cnt / float(max(1, _win))
                if str(tier_of_score(_share)["tier"]) in ("high", "critical"):
                    alert = (f"[{now}] 认知偏差：强域 {_top} 在近 {_win} 轮反思中反复霸榜"
                             f"（占比 {_share:.2f}）")
                    if alert not in self.bias_alerts:
                        self.bias_alerts.append(alert)

        if len(self.bias_alerts) > 20:
            self.bias_alerts = self.bias_alerts[-20:]

    def _generate_insight(self, strong: List[str], weak: List[str], stagnant: List[str]) -> str:
        parts = []
        if strong:
            parts.append(f"{len(strong)} 个强域")
        if weak:
            parts.append(f"{len(weak)} 个弱域需补强")
        if stagnant:
            parts.append(f"{len(stagnant)} 个域技能饱和")
        if not parts:
            return "数据不足，继续演化"
        return " | ".join(parts)

    def get_covered_domains(self) -> Set[str]:
        return set(self.capability_matrix.keys())


# =============================================================================
# Agent 5: MemoryConsolidationAgent — 记忆整理 + 技能去重
# =============================================================================

class MemoryConsolidationAgent:
    """
    周期性整理记忆：
    - 经验聚类压缩
    - 技能去重合并
    - 关键洞察提取
    """

    def __init__(self):
        self.consolidation_log: List[Dict] = []

    def consolidate_experiences(self, experiences: List[Dict]) -> Dict:
        """聚类压缩经验"""
        if len(experiences) < 10:
            return {"action": "skip", "reason": "经验数量不足"}

        # 按域分组
        by_domain = defaultdict(list)
        for exp in experiences:
            domain = exp.get("domain", "unknown")
            by_domain[domain].append(exp)

        # 统计
        domain_stats = {}
        for domain, exps in by_domain.items():
            success_rate = sum(1 for e in exps if e.get("final_result") == "成功") / len(exps)
            avg_duration = sum(e.get("duration", 0) for e in exps) / len(exps)
            domain_stats[domain] = {
                "count": len(exps),
                "success_rate": round(success_rate, 3),
                "avg_duration": round(avg_duration, 1),
            }

        result = {
            "timestamp": datetime.now().isoformat(),
            "total_experiences": len(experiences),
            "domains_covered": len(by_domain),
            "domain_stats": domain_stats,
            "recommendation": self._recommend_compression(domain_stats),
        }
        self.consolidation_log.append(result)
        return result

    def deduplicate_skills(self, skills: List[Dict]) -> Dict:
        """技能去重合并"""
        if len(skills) < 3:
            return {"action": "skip", "reason": "技能数量不足"}

        # 按适用场景聚类
        clusters = defaultdict(list)
        for skill in skills:
            scenario = skill.get("applicable_scenario", skill.get("skill_id", "unknown"))
            # 简化聚类：提取关键词
            keywords = re.findall(r'[\u4e00-\u9fa5]{2,4}', scenario)
            if keywords:
                key = keywords[0]
            else:
                key = scenario[:20]
            clusters[key].append(skill)

        # 找出可合并的簇
        merges = []
        for key, cluster in clusters.items():
            if len(cluster) >= 2:
                merges.append({
                    "cluster_key": key,
                    "skill_ids": [s.get("skill_id", "?") for s in cluster],
                    "merged_name": f"merged_skill_{key}",
                    "success_count": sum(s.get("success_count", 0) for s in cluster),
                })

        result = {
            "timestamp": datetime.now().isoformat(),
            "total_skills": len(skills),
            "clusters": len(clusters),
            "mergable": len(merges),
            "suggested_merges": merges[:5],
        }
        self.consolidation_log.append(result)
        return result

    def _recommend_compression(self, domain_stats: Dict) -> str:
        high_volume = [d for d, s in domain_stats.items() if s["count"] > 20]
        if high_volume:
            return f"建议对 {', '.join(high_volume[:3])} 等 {len(high_volume)} 个高容量域做经验压缩"
        return "当前各域经验量适中，暂不需要压缩"

    def extract_insights(self, experiences: List[Dict], skills: List[Dict]) -> List[Dict]:
        """从经验中提取关键洞察"""
        insights = []
        if experiences:
            total = len(experiences)
            success_count = sum(1 for e in experiences if e.get("final_result") == "成功")
            if total > 0:
                insights.append({
                    "type": "success_rate",
                    "value": round(success_count / total, 3),
                    "description": f"全局成功率 {success_count}/{total}"
                })

            domains = set(e.get("domain", "unknown") for e in experiences)
            insights.append({
                "type": "domain_coverage",
                "value": len(domains),
                "description": f"覆盖 {len(domains)} 个领域"
            })

        if skills:
            avg_confidence = sum(s.get("synaptic_confidence", 0) for s in skills) / len(skills)
            insights.append({
                "type": "skill_confidence",
                "value": round(avg_confidence, 3),
                "description": f"平均技能置信度: {avg_confidence:.3f}",
            })

        return insights


# =============================================================================
# Agent 6: CrossDomainSynthesisAgent — 跨域合成 + 类比推理
# =============================================================================

class CrossDomainSynthesisAgent:
    """
    发现不同领域间的深层联系。
    - 概念类比
    - 数学结构同构检测
    - 理论迁移假设生成
    """

    # 已知的跨域类比映射
    KNOWN_ANALOGIES = [
        ("dynamical_systems", "machine_learning", "相空间流 ↔ 梯度下降轨迹"),
        ("thermodynamics", "information_theory", "热力学熵 ↔ 信息熵"),
        ("quantum_mechanics", "cognitive_science", "波函数坍缩 ↔ 意识决策"),
        ("statistical_mechanics", "deep_learning", "配分函数 ↔ 归一化因子"),
        ("control_systems", "reinforcement_learning", "Lyapunov函数 ↔ 价值函数"),
        ("differential_equations", "neural_ode", "数值积分 ↔ 残差网络"),
        ("game_theory", "evolutionary_biology", "纳什均衡 ↔ 进化稳定策略"),
        ("category_theory", "programming", "函子 ↔ 泛型编程"),
    ]

    def __init__(self):
        self.synthesis_log: List[Dict] = []
        self._load_synthesis_log()

    def _load_synthesis_log(self):
        if os.path.exists(SYNTHESIS_LOG_FILE):
            try:
                with open(SYNTHESIS_LOG_FILE, 'r', encoding='utf-8') as f:
                    self.synthesis_log = json.load(f)
            except Exception:
                pass

    def _save_synthesis_log(self):
        try:
            with open(SYNTHESIS_LOG_FILE, 'w', encoding='utf-8') as f:
                json.dump(self.synthesis_log[-100:], f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def suggest_cross_domain_task(
        self, strong_domains: List[str], weak_domains: List[str]
    ) -> Optional[Dict]:
        """基于强域与弱域的组合，生成跨域合成任务建议"""

        if not strong_domains or not weak_domains:
            return None

        # 寻找已知类比中涉及强域+弱域的组合
        for (a, b, analogy) in self.KNOWN_ANALOGIES:
            if (a in strong_domains and b in weak_domains) or (b in strong_domains and a in weak_domains):
                strong = a if a in strong_domains else b
                weak = a if a in weak_domains else b
                suggestion = {
                    "timestamp": datetime.now().isoformat(),
                    "type": "cross_domain_synthesis",
                    "strong_domain": strong,
                    "weak_domain": weak,
                    "analogy": analogy,
                    "task": f"利用 {strong} 中已掌握的概念（{analogy.split('↔')[0].strip()}），"
                           f"类比解释 {weak} 中的对应概念（{analogy.split('↔')[1].strip()}），"
                           "并验证类比的数学严谨性",
                    "priority": "high",
                }
                self.synthesis_log.append(suggestion)
                self._save_synthesis_log()
                return suggestion

        # 无已知类比：尝试生成探索性建议
        suggestion = {
            "timestamp": datetime.now().isoformat(),
            "type": "exploratory_synthesis",
            "strong_domain": random.choice(strong_domains),
            "weak_domain": random.choice(weak_domains),
            "analogy": "待发现",
            "task": f"探索 {(strong_domains[0])} 与 {(weak_domains[0])} 之间可能的数学结构同构，"
                   "尝试将前者的核心方法迁移到后者并验证",
            "priority": "medium",
        }
        self.synthesis_log.append(suggestion)
        self._save_synthesis_log()
        return suggestion

    def detect_isomorphism(self, domain_a: str, domain_b: str) -> Dict:
        """检测两个域之间的同构/类比关系"""
        for (a, b, analogy) in self.KNOWN_ANALOGIES:
            if (a == domain_a and b == domain_b) or (a == domain_b and b == domain_a):
                return {"found": True, "analogy": analogy, "confidence": 0.8}
        return {"found": False, "analogy": "", "confidence": 0.0}


# =============================================================================
# Agent 7: AnomalyDetectionAgent — 异常检测 + 系统健康
# =============================================================================

class AnomalyDetectionAgent:
    """
    监控系统异常：
    - S_c 异常波动
    - 重复失败模式
    - 域锁定
    - 演化停滞
    - 资源泄漏
    """

    def __init__(self):
        self.anomalies: List[AnomalyRecord] = []
        self.sc_history: deque = deque(maxlen=50)
        self.failure_patterns: Dict[str, int] = defaultdict(int)
        self._load_log()

    def _load_log(self):
        # P1：走 _anomaly_log_path()（支持 ANOMALY_LOG_REDIRECT 重定向）
        path = _anomaly_log_path()
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    for a in data[-20:]:
                        self.anomalies.append(AnomalyRecord(**a))
            except Exception:
                pass

    def _save_log(self):
        try:
            with open(_anomaly_log_path(), 'w', encoding='utf-8') as f:
                json.dump([{
                    "anomaly_type": a.anomaly_type,
                    "severity": a.severity,
                    "description": a.description,
                    "detected_metrics": a.detected_metrics,
                    "suggested_action": a.suggested_action,
                    "detected_at": a.detected_at,
                } for a in self.anomalies[-50:]], f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def feed_sc(self, sc_value: float):
        self.sc_history.append({"value": sc_value, "time": datetime.now().isoformat()})

    def feed_failure(self, domain: str, error_type: str):
        key = f"{domain}:{error_type}"
        self.failure_patterns[key] += 1

    def check_all(self, state: Dict) -> List[AnomalyRecord]:
        """执行全面异常检测"""
        new_anomalies = []

        # 1. S_c 异常下降
        sc_anomaly = self._check_sc_anomaly()
        if sc_anomaly:
            new_anomalies.append(sc_anomaly)

        # 2. 重复失败模式
        fail_anomaly = self._check_repeated_failures()
        if fail_anomaly:
            new_anomalies.append(fail_anomaly)

        # 3. 域锁定检测
        lock_anomaly = self._check_domain_locking(state)
        if lock_anomaly:
            new_anomalies.append(lock_anomaly)

        # 4. 演化停滞
        stagnation_anomaly = self._check_stagnation(state)
        if stagnation_anomaly:
            new_anomalies.append(stagnation_anomaly)

        # 5. P1.5：S_c 序列可信性（离群 / 突增 / 伪造值：越界、僵死常量、占位值主导）
        integrity_anomaly = self._check_sc_integrity()
        if integrity_anomaly:
            new_anomalies.append(integrity_anomaly)

        self.anomalies.extend(new_anomalies)
        self._save_log()
        # P1 埋点：异常检测结果（只记类型/严重度/计数，不落描述原文）
        if new_anomalies:
            _p1_emit("error", "error",
                     metrics={"ok": False, "anomaly_count": len(new_anomalies)},
                     summary={"types": [a.anomaly_type for a in new_anomalies],
                              "severities": [a.severity for a in new_anomalies]})
        return new_anomalies

    def _check_sc_integrity(self) -> Optional[AnomalyRecord]:
        """P1.5：S_c 序列可信性检测（离群 / 突增 / 伪造值）。

        复用 trust_guard.detect_series_anomalies —— 稳健 MAD z 分数判离群、
        相邻跳变比判突增、越界 / 常量僵死 / 占位值(0.0/0.1)主导判伪造值。
        守卫内部已把每条命中落盘 anomaly_events.jsonl 并广播到熵事件总线，
        此处折算成 AnomalyRecord 纳入既有 anomaly_log，使 GUI / 健康报告可见。
        """
        try:
            try:
                from backend.core.trust_guard import detect_series_anomalies
            except Exception:  # noqa: BLE001
                from ..core.trust_guard import detect_series_anomalies  # type: ignore
        except Exception:  # noqa: BLE001
            return None
        try:
            vals = [s.get("value") for s in self.sc_history]
            found = detect_series_anomalies(vals, source="anomaly_agent", field="S_c")
        except Exception:  # noqa: BLE001
            return None
        if not found:
            return None
        # [P0-CONT 2026-11-06] 严重度不再由"是否存在 high 这一种档名"二分决定：
        # 取所有命中的连续严重度最大值（未知名按中带计），标签由刻度派生。
        def _hit_score(r):
            if hasattr(r, "severity"):
                return _sev_score_of(r)
            name = str((r or {}).get("severity", "") or "").strip().lower()
            return _SEV_NAME_SEED.get(name, _SEV_UNKNOWN_SEED)

        _sev_max = max([_hit_score(r) for r in found] or [0.0])
        return AnomalyRecord(
            anomaly_type="sc_integrity",
            severity=_sev_label(_sev_max),
            severity_score=round(float(_sev_max), 4),
            description="S_c 序列可信性异常: " + "；".join(
                f"{r.get('kind')}（{r.get('detail')}）" for r in found[:3]),
            detected_metrics={"kinds": [str(r.get("kind")) for r in found],
                              "n_recent": len(vals[-20:]),
                              "samples": [round(float(v), 6) for v in vals[-5:]
                                          if isinstance(v, (int, float))]},
            suggested_action="核对写入侧范围校验与数据来源，排查自喂回灌 / 占位值 / 量纲混用",
        )

    def _check_sc_anomaly(self) -> Optional[AnomalyRecord]:
        if len(self.sc_history) < 5:
            return None
        values = [s["value"] for s in list(self.sc_history)[-5:]]
        avg = sum(values) / len(values)

        # 检测陡降
        if values[0] > 1.0 and values[-1] < 0.5:
            return AnomalyRecord(
                anomaly_type="sc_drop",
                severity="high",
                description=f"S_c 陡降: {values[0]:.3f} → {values[-1]:.3f}（最近5次均值: {avg:.3f}）",
                detected_metrics={"sc_values": values, "avg": avg},
                suggested_action="检查任务池是否单一化，增加探索性任务比例",
            )

        # 检测持续过低
        if avg < 0.3 and len(self.sc_history) >= 10:
            recent10 = [s["value"] for s in list(self.sc_history)[-10:]]
            if max(recent10) < 0.5:
                return AnomalyRecord(
                    anomaly_type="sc_drop",
                    severity="critical",
                    description=f"S_c 持续过低: 最近10次最大值 {max(recent10):.3f} < 0.5",
                    detected_metrics={"sc_values": recent10, "avg": sum(recent10) / len(recent10)},
                    suggested_action="紧急：执行认知电击——重置任务池，引入跨域多元任务",
                )

        return None

    def _check_repeated_failures(self) -> Optional[AnomalyRecord]:
        recurring = {k: v for k, v in self.failure_patterns.items() if v >= 3}
        if not recurring:
            return None

        worst = max(recurring, key=recurring.get)
        return AnomalyRecord(
            anomaly_type="repeated_failure",
            severity="medium",
            description=f"重复失败模式: {worst} (共 {recurring[worst]} 次)",
            detected_metrics={"failure_patterns": dict(recurring)},
            suggested_action=f"降低 {worst.split(':')[0]} 域任务难度，或更换工具",
        )

    def _check_domain_locking(self, state: Dict) -> Optional[AnomalyRecord]:
        recent_domains = state.get("recent_domains", [])
        if len(recent_domains) < 10:
            return None
        from collections import Counter
        counter = Counter(recent_domains)
        top_count = counter.most_common(1)[0][1] if counter else 0
        if top_count >= 8:
            return AnomalyRecord(
                anomaly_type="domain_locking",
                severity="medium",
                description=f"域锁定: {counter.most_common(1)[0][0]} 占据 {top_count}/{len(recent_domains)} 任务",
                detected_metrics={"domain_counts": dict(counter.most_common(5))},
                suggested_action="强制切换至未探索域，打破域锁定",
            )
        return None

    def _check_stagnation(self, state: Dict) -> Optional[AnomalyRecord]:
        if len(self.sc_history) < 15:
            return None
        values = [s["value"] for s in list(self.sc_history)[-15:]]
        if max(values) - min(values) < 0.1:
            return AnomalyRecord(
                anomaly_type="stagnation",
                severity="low",
                description=f"演化停滞: S_c 在 [{min(values):.3f}, {max(values):.3f}] 窄幅波动 15 周期",
                detected_metrics={"sc_range": [min(values), max(values)], "sc_values": values},
                suggested_action="增加 curiosity_level，引入 high-novelty 任务",
            )
        return None

    def get_health_report(self) -> Dict:
        recent = [a for a in self.anomalies[-10:] if
                  (datetime.now() - datetime.fromisoformat(a.detected_at)).total_seconds() < 3600 * 24]

        # [P0-CONT 2026-11-06] 统计不再按 severity 字符串等值过滤：
        # 每条异常先折算连续严重度，再按刻度分桶，未知档名不会从报表里蒸发。
        buckets: Dict[str, int] = {name: 0 for _e, name in _SEV_SCALE}
        scores: list[float] = []
        for a in recent:
            s = _sev_score_of(a)
            scores.append(s)
            buckets[_sev_label(s)] = buckets.get(_sev_label(s), 0) + 1
        peak = max(scores) if scores else 0.0
        from backend.core.dynamic_mapping import tier_label
        status = tier_label(peak, names={"low": "healthy", "medium": "caution",
                                         "high": "warning", "critical": "critical"})

        return {
            "status": status,
            "total_anomalies_24h": len(recent),
            "critical": buckets.get("critical", 0),
            "high": buckets.get("high", 0),
            "medium": buckets.get("medium", 0),
            "low": buckets.get("low", 0),
            "peak_severity_score": round(peak, 4),
            "mean_severity_score": round(sum(scores) / len(scores), 4) if scores else 0.0,
            "latest_alerts": [
                {"type": a.anomaly_type, "severity": a.severity,
                 "severity_score": round(_sev_score_of(a), 4),
                 "desc": a.description[:100]}
                for a in recent[-5:]
            ],
        }


# =============================================================================
# EvolutionOrchestrator — 演化编排器
# =============================================================================

class EvolutionOrchestrator:
    """
    自循环演化引擎的总编排器。
    调度 7 个 Agent，管理阶段转换，生成报告。
    """

    # 旧表：2.0 理论熵（nats）口径，仅 SC_STAGE_SCALE="nats" 时启用（保留原语义）
    STAGE_THRESHOLDS = {
        "solidification": {"sc_max": 1.0, "description": "巩固基础"},
        "exploration":    {"sc_min": 1.0, "sc_max": 2.5, "description": "探索新域"},
        "emergence":      {"sc_min": 2.5, "description": "涌现合成"},
    }

    @staticmethod
    def _normalized_stage_thresholds() -> Dict:
        """P0-3（2026-09-21）：3.0 感知熵 [0,1] 口径阶段阈值（与 SC_STATE_* 同源）。

        原表按 2.0 理论熵 nats 量级（1.0/2.5）设定，而 run_cycle 实际收到的是
        3.0 归一化感知熵（0~1）——量纲错配导致 stage 永停 solidification。
        此表复用 SC_STATE_ZEN/STABLE（0.25/0.5）作边界，与 GUI 指标同一真源。
        """
        zen, stable = 0.25, 0.5
        try:
            from backend import config as _cfg
            zen = float(getattr(_cfg, "SC_STATE_ZEN", zen) or zen)
            stable = float(getattr(_cfg, "SC_STATE_STABLE", stable) or stable)
        except Exception:  # noqa: BLE001
            pass
        return {
            "solidification": {"sc_max": zen, "description": "巩固基础"},
            "exploration": {"sc_min": zen, "sc_max": stable, "description": "探索新域"},
            "emergence": {"sc_min": stable, "description": "涌现合成"},
        }

    def _active_stage_thresholds(self) -> Dict:
        """按输入口径选阈值表（config.SC_STAGE_SCALE: normalized | nats）。"""
        try:
            from backend import config as _cfg
            if str(getattr(_cfg, "SC_STAGE_SCALE", "normalized")
                   or "").strip().lower() == "nats":
                return self.STAGE_THRESHOLDS
        except Exception:  # noqa: BLE001
            pass
        return self._normalized_stage_thresholds()

    def __init__(self, app_ref=None):
        self.app = app_ref
        self._lock = threading.Lock()

        # 7 个 Agent + DeadLoopBreaker
        self.knowledge = KnowledgeDiscoveryAgent()
        self.diversifier = TaskDiversificationAgent()
        self.meta_learner = MetaLearningAgent()
        self.reflector = SelfReflectionAgent()
        self.consolidator = MemoryConsolidationAgent()
        self.synthesizer = CrossDomainSynthesisAgent()
        self.anomaly_detector = AnomalyDetectionAgent()
        self.loop_breaker = DeadLoopBreaker()

        # 状态
        self.stage = "solidification"
        self.total_cycles = 0
        # P0-3（2026-09-21）：最近一轮 S_c 三态（REAL/STALE/NO_DATA），与
        # trust_guard.derive_sc_state 单一派生同源；NO_DATA/STALE 不入历史、不推阶段
        self.last_sc_state = "NO_DATA"
        self.sc_history: List[float] = []
        self.tasks_generated = 0
        self.tasks_completed = 0
        self.discovery_count = 0
        self.synthesis_count = 0
        self.stagnation_counter = 0
        self._task_pool_path = os.path.join(_EVO_DIR, "task_pool.json")

        self._load_evolution_state()

    def _load_evolution_state(self):
        if os.path.exists(EVOLUTION_STATE_FILE):
            try:
                with open(EVOLUTION_STATE_FILE, 'r', encoding='utf-8') as f:
                    state = json.load(f)
                    self.stage = state.get("stage", "solidification")
                    self.total_cycles = state.get("total_cycles", 0)
                    self.sc_history = state.get("sc_history", [])[-100:]
                    self.tasks_generated = state.get("tasks_generated", 0)
                    self.tasks_completed = state.get("tasks_completed", 0)
                    self.discovery_count = state.get("discovery_count", 0)
                    self.synthesis_count = state.get("synthesis_count", 0)
                print(f"[Orchestrator] 加载演化状态: stage={self.stage}, cycles={self.total_cycles}")
            except Exception as e:
                print(f"[Orchestrator] 加载状态失败: {e}")

    def _save_evolution_state(self):
        """保存演化状态（2026-09-20 修复：合并写，防状态位被整体覆盖）。

        背景：原实现整体覆盖 evolution_state.json，会把 SelfIterationEngine
        P1-7 闭环写入的 self_iteration / success_rate / last_deploy 等键抹掉，
        并以内存快照回写 tasks_generated / tasks_completed，使闭环累计计数回退
        （deploy_log 多条 state_flag 写入的 self_iteration 键在状态文件中消失）。
        修复：先读磁盘现状 → 仅覆盖本编排器自管的键 → 未知键原样保留 →
        tasks_* 单调计数取 max(内存, 磁盘)，不清零、不回退。
        """
        try:
            state = {}
            if os.path.exists(EVOLUTION_STATE_FILE):
                try:
                    with open(EVOLUTION_STATE_FILE, 'r', encoding='utf-8') as f:
                        state = json.load(f) or {}
                except Exception:
                    state = {}
            state.update({
                "stage": self.stage,
                "total_cycles": self.total_cycles,
                "sc_history": self.sc_history[-100:],
                "tasks_generated": max(int(state.get("tasks_generated", 0) or 0),
                                       int(self.tasks_generated or 0)),
                "tasks_completed": max(int(state.get("tasks_completed", 0) or 0),
                                       int(self.tasks_completed or 0)),
                "discovery_count": self.discovery_count,
                "synthesis_count": self.synthesis_count,
                "updated_at": datetime.now().isoformat(),
            })
            with open(EVOLUTION_STATE_FILE, 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[Orchestrator] 保存状态失败: {e}")

    def _update_stage(self, sc_value: Optional[float]):
        """按 S_c 更新演化阶段（P0-3：非 REAL 三态一律不推进阶段）。"""
        if sc_value is None:
            self.last_sc_state = "NO_DATA"
            return
        try:
            from backend.core.trust_guard import derive_sc_state as _derive
            _st = _derive(sc_value, source="orchestrator.stage", field="S_c")
            if _st.get("state") != "REAL":
                self.last_sc_state = str(_st.get("state"))
                return
            self.last_sc_state = "REAL"
            sc_value = float(_st.get("value"))
        except Exception:  # noqa: BLE001
            pass
        th = self._active_stage_thresholds()
        previous = self.stage
        if sc_value < th["solidification"]["sc_max"]:
            self.stage = "solidification"
        elif sc_value < th["exploration"]["sc_max"]:
            self.stage = "exploration"
        else:
            self.stage = "emergence"

        if self.stage != previous:
            print(f"[Orchestrator] 阶段跃迁: {previous} → {self.stage} (S_c={sc_value:.4f})")

    def run_cycle(self, sc_value: Optional[float] = None,
                  experiences: List[Dict] = None,
                  skills: List[Dict] = None) -> Dict:
        """
        执行一次完整的自循环演化周期。

        Args:
            sc_value: 当前 S_c 值；为 None 表示本轮无新鲜真实熵样本，
                      P0.6 语义下**跳过 sc_history 写入与阶段推进**（断开自喂闭环）
            experiences: 经验列表
            skills: 技能列表

        Returns:
            cycle_report: 本周期报告
        """
        with self._lock:
            self.total_cycles += 1
            # P0.6 + P0-3：无新鲜真实熵样本（NO_DATA / STALE）时跳过写入，避免
            # "读旧值→原样回灌"的自喂闭环；三态经单一派生函数判定，0.0 不得顶替。
            _sc_state = "NO_DATA"
            if sc_value is not None:
                try:
                    from backend.core.trust_guard import derive_sc_state as _derive_rc
                    _st_rc = _derive_rc(sc_value,
                                        source="orchestrator.run_cycle", field="S_c")
                    _sc_state = str(_st_rc.get("state", "NO_DATA"))
                    if _sc_state == "REAL":
                        sc_value = float(_st_rc.get("value"))
                except Exception:  # noqa: BLE001
                    _sc_state = "REAL"
            self.last_sc_state = _sc_state
            if _sc_state == "REAL":
                self.sc_history.append(sc_value)
                self.anomaly_detector.feed_sc(sc_value)
                self._update_stage(sc_value)

            experiences = experiences or []
            skills = skills or []

            cycle_report = {
                "cycle": self.total_cycles,
                "stage": self.stage,
                "sc_value": sc_value,
                "timestamp": datetime.now().isoformat(),
                "agents_activated": [],
                "discoveries": 0,
                "tasks_generated": 0,
                "anomalies": [],
                "synthesis": None,
                "reinforcement_plan": [],
            }

            # ── Phase 0: 死循环检测 (每周期最优先) ──
            dead_loop = self.loop_breaker.check_dead_loop()
            if dead_loop:
                cycle_report["dead_loop_detected"] = True
                cycle_report["dead_loop_pattern"] = dead_loop["pattern"]
                cycle_report["dead_loop_severity"] = dead_loop["severity"]
                # 自动强制纠偏
                escalation = self.loop_breaker.execute_escalation(dead_loop)
                cycle_report["auto_escalation"] = escalation
                # 将新任务注入任务池
                if "new_tasks" in escalation:
                    with open(self._task_pool_path, 'w', encoding='utf-8') as f:
                        json.dump(escalation["new_tasks"], f, indent=2, ensure_ascii=False)
                    cycle_report["tasks_generated"] = len(escalation["new_tasks"])
                    cycle_report["agents_activated"].append("dead_loop_breaker")
                    self.loop_breaker.reset_counters()
                    # 重置演化停滞标记
                    self.stagnation_counter = 0
                    return cycle_report  # 死循环周跳过正常流程

            # ── Phase 1: 异常检测 (每周期) ──
            anomalies = self.anomaly_detector.check_all({
                "recent_domains": list(self.diversifier.recent_domains),
                "sc_value": sc_value,
            })
            cycle_report["anomalies"] = [
                {"type": a.anomaly_type, "severity": a.severity, "desc": a.description}
                for a in anomalies
            ]

            # 批次2（2026-09-22）口径重标定：本方法收到的 sc_value 为 3.0 感知熵
            # [0,1] 口径时，旧 nats 门（1.5/2.0）永不成立 → 知识发现/跨域合成被永久
            # 压制（接线"通而不动"）。按 P0-3 阶段表同源锚点折算；nats 口径原值。
            try:
                from backend.core.trust_guard import sc_gate_threshold as _sc_gate, sc_stage_target as _sc_target
            except Exception:  # noqa: BLE001 —— helper 不可用时保持旧阈值
                def _sc_gate(_v):
                    return float(_v)
                def _sc_target(_v):
                    return float(_v)
            _sc_discovery_gate, _sc_synthesis_gate = _sc_target(1.5), _sc_target(2.0)

            # ── Phase 2: 知识发现 (S_c > 1.5 且无紧急异常) ──
            has_critical = any(a.severity == "critical" for a in anomalies)
            # P0.6：无新鲜熵样本时 sc_value 为 None，此处不得参与数值比较
            if sc_value is not None and sc_value > _sc_discovery_gate and not has_critical and self.total_cycles % 3 == 0:
                discovery_report = self.knowledge.run_discovery_cycle()
                cycle_report["discoveries"] = discovery_report["total_discovered"]
                cycle_report["agents_activated"].append("knowledge_discovery")
                self.discovery_count += discovery_report["total_discovered"]
                # 保存学习报告
                self._save_learning_report(discovery_report)

            # ── Phase 3: 自我反思 (每 5 周期) ──
            if self.total_cycles % 5 == 0:
                reflection = self.reflector.run_reflection()
                cycle_report["reinforcement_plan"] = reflection.get("reinforcement_plan", [])
                cycle_report["agents_activated"].append("self_reflection")
                cycle_report["reflection_insight"] = reflection.get("insight", "")

            # ── Phase 4: 跨域合成 (S_c > 2.0 + 反思后) ──
            # P0.6：同上，sc_value 为 None 时不做数值比较
            if sc_value is not None and sc_value > _sc_synthesis_gate and self.total_cycles % 7 == 0:
                reflection = getattr(self, '_last_reflection', None) or {}
                strong = reflection.get("strong_domains", [])
                weak = reflection.get("weak_domains", [])
                if strong and weak:
                    synthesis = self.synthesizer.suggest_cross_domain_task(strong, weak)
                    cycle_report["synthesis"] = synthesis
                    cycle_report["agents_activated"].append("cross_domain_synthesis")
                    if synthesis:
                        self.synthesis_count += 1

            # ── Phase 5: 记忆整理 (每 10 周期) ──
            if self.total_cycles % 10 == 0 and len(experiences) > 10:
                consol_report = self.consolidator.consolidate_experiences(experiences)
                dedup_report = self.consolidator.deduplicate_skills(skills)
                cycle_report["consolidation"] = {
                    "experiences_consolidated": consol_report.get("total_experiences", 0),
                    "skills_analyzed": dedup_report.get("total_skills", 0),
                    "mergable_groups": dedup_report.get("mergable", 0),
                }
                cycle_report["agents_activated"].append("memory_consolidation")

                # 提取关键洞察
                insights = self.consolidator.extract_insights(experiences, skills)
                cycle_report["insights"] = insights

            # ── Phase 6: 元学习分析 (每 15 周期) ──
            if self.total_cycles % 15 == 0:
                meta_report = self.meta_learner.analyze_success_patterns()
                tuning = self.meta_learner.suggest_parameter_tuning(self.sc_history)
                cycle_report["meta_learning"] = {
                    "patterns": len(meta_report.get("patterns", [])),
                    "weak_domains": meta_report.get("weak_domains", []),
                    "parameter_suggestions": tuning,
                }
                cycle_report["agents_activated"].append("meta_learning")

            self._save_evolution_state()

            # 缓存最近一次反思
            if self.total_cycles % 5 == 0:
                self._last_reflection = reflection

            return cycle_report

    def generate_tasks(self, sc_value: float, count: int = 5) -> List[TaskTemplate]:
        """生成多元化任务"""
        tasks = self.diversifier.generate_tasks(
            sc_value=sc_value,
            covered_domains=self.reflector.get_covered_domains(),
            capability_scores=self.reflector.capability_matrix,
            count=count,
        )
        self.tasks_generated += len(tasks)
        # 喂入 DeadLoopBreaker
        for t in tasks:
            self.loop_breaker.feed_task(t.description, t.domain)
        self._save_evolution_state()
        return tasks

    def on_task_completed(self, domain: str, success: bool, tool_used: str = "",
                          duration: float = 0, task_desc: str = "", error_type: str = ""):
        """任务完成回调"""
        self.tasks_completed += 1
        self.reflector.update_domain(domain, success)
        # 死循环检测
        if success:
            self.loop_breaker.feed_success(domain)
        else:
            self.loop_breaker.feed_failure(domain, error_type or "unknown")
        if tool_used:
            self.meta_learner.ingest_execution(
                task=task_desc, domain=domain, tool_used=tool_used,
                success=success, duration=duration
            )
        if not success:
            self.anomaly_detector.feed_failure(domain, "execution_failure")
        self._save_evolution_state()

    def get_stage_guidance(self) -> str:
        """获取当前阶段指导"""
        if self.stage == "solidification":
            return "加固基础域，验证核心定理，建立稳定认知框架"
        elif self.stage == "exploration":
            return "拓展新域，提高 S_c，增加探索和合成任务比例"
        elif self.stage == "emergence":
            return "跨域涌现合成，寻找深层统一理论，最大化 S_c"
        return ""

    def _save_learning_report(self, discovery_report: Dict):
        """保存学习报告"""
        try:
            if os.path.exists(LEARNING_REPORT_FILE):
                with open(LEARNING_REPORT_FILE, 'r', encoding='utf-8') as f:
                    existing = json.load(f)
            else:
                existing = {"discoveries": [], "papers": [], "repos": [], "news": []}

            existing["timestamp"] = datetime.now().isoformat()
            existing["discoveries"].extend(
                discovery_report.get("papers", []) +
                discovery_report.get("repos", []) +
                discovery_report.get("news", [])
            )
            existing["papers"].extend(discovery_report.get("papers", []))
            existing["repos"].extend(discovery_report.get("repos", []))
            existing["news"].extend(discovery_report.get("news", []))
            existing["total_discovered"] = len(existing["discoveries"])

            # 去重
            seen = set()
            uniq = []
            for d in existing["discoveries"]:
                key = d.get("url", str(d))
                if key not in seen:
                    seen.add(key)
                    uniq.append(d)
            existing["discoveries"] = uniq[-200:]

            with open(LEARNING_REPORT_FILE, 'w', encoding='utf-8') as f:
                json.dump(existing, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[Orchestrator] 保存学习报告失败: {e}")

    def generate_full_report(self) -> Dict:
        """生成完整演化报告"""
        health = self.anomaly_detector.get_health_report()
        reflection = self.reflector.run_reflection()

        return {
            "timestamp": datetime.now().isoformat(),
            "stage": self.stage,
            "total_cycles": self.total_cycles,
            "tasks_generated": self.tasks_generated,
            "tasks_completed": self.tasks_completed,
            "discoveries_total": self.discovery_count,
            "syntheses_total": self.synthesis_count,
            "sc_history": self.sc_history[-20:],
            "latest_sc": self.sc_history[-1] if self.sc_history else 0,
            "health": health,
            "capability_matrix": {
                d: {
                    "score": round(cs.score, 3),
                    "exp_count": cs.experience_count,
                    "success_rate": round(cs.success_rate, 3),
                    "saturation": round(cs.skill_saturation, 3),
                }
                for d, cs in reflection.get("_raw_matrix", {}).items()
            } if hasattr(reflection, "items") else {},
            "strong_domains": reflection.get("strong_domains", []),
            "weak_domains": reflection.get("weak_domains", []),
            "stage_guidance": self.get_stage_guidance(),
            "reinforcement_plan": reflection.get("reinforcement_plan", []),
        }

    def inject_experience(self, experience: Dict):
        """从 IRE-AGI 主循环注入经验"""
        domain = experience.get("domain", "unknown")
        success = experience.get("final_result") == "成功"
        tool = experience.get("tool_used", "unknown")
        duration = experience.get("duration", 0)
        task_desc = experience.get("task_description", "")

        self.on_task_completed(
            domain=domain, success=success,
            tool_used=tool, duration=duration,
            task_desc=task_desc,
        )

    def get_status_message(self) -> str:
        """获取状态摘要消息"""
        health = self.anomaly_detector.get_health_report()
        status_emoji = {"healthy": "◎", "caution": "◉", "warning": "◉", "critical": "●"}
        emoji = status_emoji.get(health["status"], "○")

        return (
            f"{emoji} 阶段:{self.stage} | 周期:{self.total_cycles} | "
            f"S_c:{self.sc_history[-1]:.4f}" if self.sc_history else f"○ 阶段:{self.stage} | 周期:{self.total_cycles}"
        )


# =============================================================================
# Integration — 供 IREAGIAppV7 调用
# =============================================================================

# 全局单例
_orchestrator: Optional[EvolutionOrchestrator] = None


def get_orchestrator(app_ref=None) -> EvolutionOrchestrator:
    """获取全局演化编排器单例"""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = EvolutionOrchestrator(app_ref=app_ref)
        print("[Subsystem] 自循环演化引擎已初始化")
        print("[Subsystem] 7 Agents: KnowledgeDiscovery | TaskDiversification | MetaLearning")
        print("[Subsystem]             SelfReflection | MemoryConsolidation | CrossDomainSynthesis | AnomalyDetection")
        # 第一批接线（2026-09-21）：self_iteration 由"仅 CLI --attach"改为主链路挂载
        # （单例构建即尝试挂载，幂等；默认 observe 只回报信号不改码）。挂载失败静默
        # 降级——自迭代不可用不得阻断演化主链路。
        try:
            from backend import config as _cfg_att
            if bool(getattr(_cfg_att, "SELF_ITER_AUTO_ATTACH_ENABLED", True)):
                from backend.evolution.self_iteration import (
                    attach_to_orchestrator as _attach_si)
                _att = _attach_si()
                print("[Subsystem] self_iteration 挂载: attached=%s mode=%s reason=%s"
                      % (_att.get("attached"), _att.get("mode", "-"),
                         _att.get("reason", "-")))
        except Exception as _att_err:  # noqa: BLE001
            print("[Subsystem] self_iteration 挂载跳过: %s" % str(_att_err)[:100])
    return _orchestrator


__all__ = [
    "EvolutionOrchestrator",
    "KnowledgeDiscoveryAgent",
    "TaskDiversificationAgent",
    "MetaLearningAgent",
    "SelfReflectionAgent",
    "MemoryConsolidationAgent",
    "CrossDomainSynthesisAgent",
    "AnomalyDetectionAgent",
    "DeadLoopBreaker",
    "get_orchestrator",
    "TaskTemplate",
    "Discovery",
]
