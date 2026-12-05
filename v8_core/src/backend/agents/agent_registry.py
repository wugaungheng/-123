"""智能体分工体系注册表（V8-2：智能体分工体系注册表）。

与 backend/tools/registry.py（工具注册）解耦：本模块只负责【子代理专业域】的
登记、查询与任务匹配；工具注册仍由 registry.py / dynamic_registry.py 承担，
二者互不依赖（agent_registry 不 import tools.registry，registry 也不 import 本模块）。

六大专业域（方案 §2）：
    system_ops      系统运维
    code_dev        代码开发
    data_eng        数据工程
    network_sec     网络安全
    knowledge_mgmt  知识管理
    auto_test       自动化测试

设计要点：
- AgentSpec：domain/name/description/tools/skills/prompt_template/risk_level。
- AGENT_DOMAINS：内置 6 域注册表（真实落盘常量，冒烟可枚举）。
- register_agent/get_agent/list_agents：注册表读写（运行时扩展）。
- match_agent(task)：按任务文本关键词/工具集匹配最适专业域，无命中回退 "main"，
  与 subagent_manager.wgh_route_task 的旧 6 域（file/system/app/browser/search/main）
  保持兼容（新专业域注册表为独立一层，不覆盖旧链路）。
"""

from __future__ import annotations


from typing import Any, Dict, List, Optional

# ── [V8-VARIANT e29906970_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29906970_probe_60
    import time as _v8_time_e29906970_probe_60
    _V8_T0_e29906970_probe_60 = _v8_time_e29906970_probe_60.monotonic()
    _V8_BUDGET_e29906970_probe_60 = 60.0

    def _v8_report_e29906970_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29906970_probe_60.monotonic() - _V8_T0_e29906970_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29906970_probe_60) and _used > _V8_BUDGET_e29906970_probe_60
        print("[V8-VARIANT e29906970_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29906970_probe_60, _over), flush=True)

    _v8_atexit_e29906970_probe_60.register(_v8_report_e29906970_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["AgentSpec", "register_agent", "unregister_agent", "sync_agents_from_dicts", "get_agent", "list_agents", "match_agent"]

# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


# [P0-CONT 2026-11-06] 权限 → 连续风险分（唯一真源），标签由分派生。
_PERM_TOKEN_SCORE: tuple[tuple[str, float], ...] = (
    ("admin", 0.86), ("root", 0.86), ("sudo", 0.86), ("write", 0.62),
    ("readwrite", 0.62), ("rw", 0.62), ("exec", 0.80), ("delete", 0.90),
    ("net", 0.55), ("remote", 0.60), ("read", 0.22), ("ro", 0.22),
    ("none", 0.05), ("deny", 0.05), ("", 0.38),
)


def _perm_risk_score(perm: str) -> float:
    """权限字符串 → [0,1] 连续分：取词根最高分；未知词根给中带 0.50（保守不判低）。"""
    text = str(perm or "").strip().lower()
    if not text:
        return 0.38
    best = None
    for tok, sc in _PERM_TOKEN_SCORE:
        if tok and tok in text:
            best = sc if best is None else max(best, sc)
    return 0.50 if best is None else best


def _perm_risk_of(perm: str) -> str:
    """连续分 → 等级标签（low<0.42 / medium<0.78 / high<0.95 / critical）。"""
    v = _perm_risk_score(perm)
    if v >= 0.95:
        return "critical"
    if v >= 0.78:
        return "high"
    if v >= 0.42:
        return "medium"
    return "low"


class AgentSpec:
    """专业域子代理规格：注册表登记的最小完整单元。"""

    __slots__ = (
        "domain", "name", "description", "tools", "skills",
        "prompt_template", "risk_level",
    )

    def __init__(
        self,
        domain: str,
        name: str,
        description: str = "",
        tools: Optional[List[str]] = None,
        skills: Optional[List[str]] = None,
        prompt_template: str = "",
        risk_level: str = "low",
    ) -> None:
        self.domain = (domain or "").strip().lower()
        self.name = name
        self.description = description
        self.tools = list(tools or [])
        self.skills = list(skills or [])
        self.prompt_template = prompt_template
        self.risk_level = risk_level

    def to_dict(self) -> dict:
        return {
            "domain": self.domain,
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools),
            "skills": list(self.skills),
            "prompt_template": self.prompt_template,
            "risk_level": self.risk_level,
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"<AgentSpec {self.domain}: {self.name}>"


# ---------------------------------------------------------------------------
# 六大专业域内置注册表
# ---------------------------------------------------------------------------

AGENT_DOMAINS: Dict[str, AgentSpec] = {
    "system_ops": AgentSpec(
        domain="system_ops",
        name="系统运维智能体",
        description="系统运维/资源监控/进程服务管理/系统排障",
        tools=["system_info", "wsl_executor", "code_exec", "system_check",
               "file_read", "file_write", "search_files"],
        skills=["系统运维专精技能", "GPU状态专精技能", "真实环境快照探测技能（env_probe）"],
        prompt_template=(
            "你是「系统运维智能体」，专精 Windows 系统运维、资源监控与排障。"
            "涉及注册表/服务/删除等系统关键操作必须先确认；禁止破坏性系统指令。"
        ),
        risk_level="medium",
    ),
    "code_dev": AgentSpec(
        domain="code_dev",
        name="代码开发智能体",
        description="代码编写/调试/重构/脚本开发/接口实现",
        tools=["code_exec", "file_write", "file_read", "verify_artifact",
               "wsl_executor", "search_files"],
        skills=["代码开发专精技能", "系统代码执行经验技能", "代码代码执行经验技能"],
        prompt_template=(
            "你是「代码开发智能体」，专精代码编写、调试与重构。"
            "产出代码必须语法完整、可直接运行，并附带错误处理与验证步骤。"
        ),
        risk_level="medium",
    ),
    "data_eng": AgentSpec(
        domain="data_eng",
        name="数据工程智能体",
        description="数据处理/清洗/转换/统计分析/表格汇总/ETL",
        tools=["file_read", "file_write", "code_exec", "wsl_executor",
               "search_files", "data_analysis", "calculator"],
        skills=["数据工程专精技能", "偏态数据专精技能", "数据数据分析经验技能"],
        prompt_template=(
            "你是「数据工程智能体」，专精数据清洗、转换、统计分析与汇总。"
            "结论必须基于真实数据，禁止凭样本/名称推测；输出结构化为表格或清单。"
        ),
        risk_level="low",
    ),
    "network_sec": AgentSpec(
        domain="network_sec",
        name="网络安全智能体",
        description="安全检测/漏洞分析/攻防演练/风险防护/凭据保护",
        tools=["wsl_executor", "file_read", "web_fetch", "code_exec",
               "system_info", "search_files"],
        skills=["网络安全专精技能", "工具调用红线分级拦截技能（risk_guard）",
                "认证暴破行为识别与熔断", "自适应规避行为识别"],
        prompt_template=(
            "你是「网络安全智能体」，专精安全检测、漏洞分析与攻防防护。"
            "不绕过安全验证机制；涉及凭据/密钥类信息严格保护；所有演练操作需授权。"
        ),
        risk_level="high",
    ),
    "knowledge_mgmt": AgentSpec(
        domain="knowledge_mgmt",
        name="知识管理智能体",
        description="知识沉淀/技能管理/记忆检索/文档归档/问答总结",
        tools=["file_read", "file_write", "search_files", "web_search",
               "code_exec", "memory_search_v2", "document_read"],
        skills=["知识管理专精技能", "经验记忆协议", "技能提炼协议",
                "信息检索协议", "经验索引专精技能"],
        prompt_template=(
            "你是「知识管理智能体」，专精知识沉淀、技能登记与记忆检索。"
            "检索结果基于真实文件与索引，禁止编造；归档遵循既有目录结构。"
        ),
        risk_level="low",
    ),
    "auto_test": AgentSpec(
        domain="auto_test",
        name="自动化测试智能体",
        description="测试用例设计/自动化执行/回归验证/冒烟检查",
        tools=["code_exec", "wsl_executor", "file_read", "file_write",
               "verify_artifact", "system_info", "system_check"],
        skills=["自动化测试专精技能", "验证核验协议", "稳定性验证协议",
                "验证失败避坑技能", "全功能自检"],
        prompt_template=(
            "你是「自动化测试智能体」，专精测试用例设计、自动化执行与回归验证。"
            "测试必须逐项输出结果证据（成功/失败+一句话说明），缺项不得宣告完成。"
        ),
        risk_level="low",
    ),
}

# 域中文名 → 域 key（供 match_agent 与外部展示）
DOMAIN_ALIASES: Dict[str, str] = {
    "系统运维": "system_ops", "运维": "system_ops",
    "代码开发": "code_dev", "开发": "code_dev", "编程": "code_dev",
    "数据工程": "data_eng", "数据处理": "data_eng", "数据": "data_eng",
    "网络安全": "network_sec", "安全": "network_sec",
    "知识管理": "knowledge_mgmt", "知识": "knowledge_mgmt",
    "自动化测试": "auto_test", "测试": "auto_test",
}

# 任务文本 → 域关键词命中规则（优先级：显式域名 > 关键词 > 默认 main）
_DOMAIN_KEYWORDS: Dict[str, List[str]] = {
    "system_ops": [
        "cpu", "内存", "磁盘", "进程", "服务", "系统", "运维", "排障", "驱动",
        "防火墙", "蓝屏", "注册表", "cmd", "powershell", "资源占用", "启动项",
        "任务管理器", "环境变量", "开机自启", "性能监控", "日志排查", "宕机",
    ],
    "code_dev": [
        "代码", "脚本", "python", "编程", "开发", "重构", "函数", "算法",
        "写程序", "源码", "bug", "调试", "接口", "实现", "编译", "依赖",
        "git", "commit", "pull", "模块", "类", "def",
    ],
    "data_eng": [
        "数据", "csv", "excel", "表格", "清洗", "etl", "数据库", "sql",
        "导入导出", "统计", "汇总", "转换", "数据分析", "处理数据", "pandas",
        "归一化", "特征", "json解析", "报表生成",
    ],
    "network_sec": [
        "安全", "漏洞", "渗透", "攻击", "防护", "加密", "木马", "病毒",
        "钓鱼", "权限", "越权", "认证", "暴破", "网络安全", "入侵", "扫描端口",
        "凭据", "泄露", "零信任",
    ],
    "knowledge_mgmt": [
        "知识", "记忆", "技能", "文档", "知识库", "检索", "沉淀", "总结",
        "归档", "经验", "整理", "问答", "回顾", "复习", "记录", "索引",
    ],
    "auto_test": [
        "测试", "用例", "冒烟", "pytest", "回归", "自动化测试", "验证",
        "断言", "性能测试", "单元测试", "覆盖率", "全功能自检", "test",
    ],
}

_REG_DOMAINS: Dict[str, AgentSpec] = dict(AGENT_DOMAINS)


# ---------------------------------------------------------------------------
# 注册表读写
# ---------------------------------------------------------------------------


def register_agent(spec: AgentSpec) -> AgentSpec:
    """登记/覆盖一个专业域子代理规格。返回登记的 spec。"""
    if not isinstance(spec, AgentSpec):
        raise TypeError("spec 必须是 AgentSpec 实例")
    _REG_DOMAINS[spec.domain] = spec
    # [P2-DYNSYNC 2026-10-24] agents 域事件走全局 domain_bus（fail-safe）
    try:
        import logging, time as _t
        from ..core.domain_bus import get_domain_bus
        get_domain_bus().publish("agents.register", {
            "agent": spec.domain, "at": _t.strftime("%Y-%m-%d %H:%M:%S"),
        })
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning("agent 注册事件发布失败（fail-safe）: %s", exc)
    return spec


def unregister_agent(domain: str) -> bool:
    """[P1-DYNSYNC 2026-10-24] 热卸载一个运行时挂载的子代理规格。

    内置 6 域（AGENT_DOMAINS）不可卸载（防误伤基线）；仅移除运行时增量。
    返回是否确实移除。
    """
    d = (domain or "").strip().lower()
    if d in AGENT_DOMAINS:
        return False
    removed = _REG_DOMAINS.pop(d, None) is not None
    if removed:
        # [P2-DYNSYNC 2026-10-24] agents 域事件走全局 domain_bus（fail-safe）
        try:
            import logging, time as _t
            from ..core.domain_bus import get_domain_bus
            get_domain_bus().publish("agents.unregister", {
                "agent": d, "at": _t.strftime("%Y-%m-%d %H:%M:%S"),
            })
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("agent 卸载事件发布失败（fail-safe）: %s", exc)
    return removed


def sync_agents_from_dicts(agents: Dict[str, Dict[str, Any]],
                           *, remove_missing: bool = False) -> Dict[str, Any]:
    """[P1-DYNSYNC 2026-10-24] 从 state 字典批量同步/挂载子代理定义到注册表。

    agents: {name: {"name","description","tools","permission_level",...}}，
    与 data/subagent_state.json 的 agents 段同构。幂等：同名覆盖更新。
    remove_missing=True 时移除已不在 state 中的运行时 agent（内置域不受影响）；
    默认 False（只挂载/更新，不删其它来源的运行时注册）。
    返回 {"registered", "updated", "removed", "total"} 统计。
    """
    registered = updated = removed = 0
    seen: set = set()
    for name, data in (agents or {}).items():
        if not isinstance(data, dict):
            continue
        nm = str(data.get("name") or name or "").strip()
        if not nm:
            continue
        seen.add(nm)
        domain = nm.lower()
        tools = [str(t) for t in (data.get("tools") or []) if t]
        perm = str(data.get("permission_level") or "").lower()
        # [P0-CONT 2026-11-06] 权限名不再二分：由连续权限分派生风险等级。
        # 未知/新增权限名（如 readonly2 / scoped / sandboxed）不再被无条件压成 low，
        # 而是按词根给出保守分（含 write/admin/exec 词根 → 高带），无反证才判低。
        risk = _perm_risk_of(perm)
        spec = AgentSpec(
            domain=domain,
            name=nm,
            description=str(data.get("description") or ""),
            tools=tools,
            skills=[],
            prompt_template=str(data.get("prompt_template") or ""),
            risk_level=risk,
        )
        existed = domain in _REG_DOMAINS
        _REG_DOMAINS[domain] = spec
        if existed:
            updated += 1
        else:
            registered += 1
    # 可选：卸载已不在 state 中的运行时 agent（内置域不受影响）
    if remove_missing:
        for d in list(_REG_DOMAINS.keys()):
            if d not in AGENT_DOMAINS and d not in seen:
                if unregister_agent(d):
                    removed += 1
    return {"registered": registered, "updated": updated,
            "removed": removed, "total": len(_REG_DOMAINS)}


def get_agent(domain: str) -> Optional[AgentSpec]:
    """按域 key 取规格；支持中文别名（如 "网络安全" → network_sec）。"""
    d = (domain or "").strip().lower()
    if d in _REG_DOMAINS:
        return _REG_DOMAINS[d]
    if d in DOMAIN_ALIASES:
        return _REG_DOMAINS.get(DOMAIN_ALIASES[d])
    # 中文域直接匹配（如 "网络安全"）
    for key, alias in DOMAIN_ALIASES.items():
        if alias == d and key in _REG_DOMAINS:
            return _REG_DOMAINS[key]
    return None


def list_agents() -> List[AgentSpec]:
    """返回全部已注册规格（按 AGENT_DOMAINS 定义顺序）。"""
    order = list(AGENT_DOMAINS.keys())
    specs = list(_REG_DOMAINS.values())
    specs.sort(key=lambda s: order.index(s.domain) if s.domain in order else 999)
    return specs


# ---------------------------------------------------------------------------
# 任务 → 专业域匹配
# ---------------------------------------------------------------------------


def match_agent(task: str, tools: Optional[List[str]] = None) -> AgentSpec:
    """按任务文本（可叠加工具集提示）匹配最适专业域。

    优先级：显式域别名命中 > 关键词命中（取命中关键词数最多者）> 默认 main 兜底。
    返回 AgentSpec；未匹配时返回 domain="main" 的通用规格（兼容旧链路）。
    """
    t = str(task or "")
    tl = t.lower()

    # 1) 显式域别名（"交给网络安全智能体" / "系统运维域"）
    for alias, key in DOMAIN_ALIASES.items():
        if alias in t:
            spec = _REG_DOMAINS.get(key)
            if spec:
                return spec

    # 2) 关键词命中打分（至少 2 个关键词才算有效域信号，避免通用任务误报专业域）
    best_key, best_score = None, 0
    for key, kws in _DOMAIN_KEYWORDS.items():
        if key not in _REG_DOMAINS:
            continue
        score = sum(1 for kw in kws if kw in tl)
        if score > best_score:
            best_key, best_score = key, score
    if best_score >= 2:
        return _REG_DOMAINS[best_key]

    # 3) 工具集加权：关键词信号弱时，域工具重叠 >= 2 才选域
    #   （单工具如 file_read 不足以判定专业域，通用任务应回退 main）
    if tools:
        tool_names = {str(x).lower() for x in tools}
        best_key, best_score = None, 0
        for key, spec in _REG_DOMAINS.items():
            overlap = len(tool_names & {x.lower() for x in spec.tools})
            if overlap > best_score:
                best_key, best_score = key, overlap
        if best_key and best_score >= 2:
            return _REG_DOMAINS[best_key]

    # 4) 兜底：main（通用协调域，与 wgh_route_task 语义一致）
    return AgentSpec(
        domain="main",
        name="主智能体",
        description="认知决策/协调调度/通用任务",
        tools=["file_read", "file_write", "web_search", "system_info",
               "code_exec", "subagent"],
        skills=[],
        prompt_template="你是「主智能体」，负责认知决策与协调调度，必要时委派专业域子代理。",
        risk_level="low",
    )
