"""显式任务分解/路由基准（OpenWorkBuddy 整合，2026-10-21）。

按 L0-L6 七层分层思路为智能体任务建立显式分解路径与层级归属：任何目标先归入
L0-L6 之一，再按该层策略产出分解步骤与路由。

设计原则（对齐已取消允许清单决策）：
- 本模块是"描述性基准 + 路由建议"，不引入任何允许清单 / 黑名单 / 硬限制。
- 证据门思路沿用：无规则证据命中时仅降低置信度（confidence=low），
  仍返回可执行的直接分解，绝不做硬拒绝。
- 与既有 WGHRouter 12 域路由（backend/evolution/wgh_closed_loop.py）互补：
  本模块负责"层级归属 + 分解策略"，域路由负责"去哪个域"，L4+ 跨域时逐域路由。
"""

from __future__ import annotations


from typing import Any, Dict, List, Optional
__all__ = ["benchmark", "estimate_level", "decompose_goal"]

# ---------------------------------------------------------------------------
# L0-L6 层级基准表
# ---------------------------------------------------------------------------

TASK_LEVEL_BENCHMARK: List[Dict[str, Any]] = [
    {"level": "L0", "name": "原子指令", "strategy": "direct",
     "desc": "单动作、无前置依赖，直接执行，无需分解",
     "decompose": False, "route": "immediate"},
    {"level": "L1", "name": "简单任务", "strategy": "simple",
     "desc": "单个工具/技能即可完成",
     "decompose": False, "route": "single_tool"},
    {"level": "L2", "name": "标准任务", "strategy": "linear",
     "desc": "2-5 步线性子任务，顺序执行",
     "decompose": True, "route": "linear_steps"},
    {"level": "L3", "name": "复杂任务", "strategy": "branch_parallel",
     "desc": "含分支判断或可并行推进的子任务组",
     "decompose": True, "route": "branch_parallel"},
    {"level": "L4", "name": "跨域任务", "strategy": "cross_domain",
     "desc": "涉及多个专业域，按域路由协作推进",
     "decompose": True, "route": "multi_domain"},
    {"level": "L5", "name": "长期目标", "strategy": "milestone",
     "desc": "多阶段、跨周期目标，里程碑式推进",
     "decompose": True, "route": "milestones"},
    {"level": "L6", "name": "战略目标", "strategy": "recursive",
     "desc": "抽象/开放性目标，需递归规划与自演化",
     "decompose": True, "route": "recursive_planning"},
]

LEVEL_BY_KEY: Dict[str, Dict[str, Any]] = {b["level"]: b for b in TASK_LEVEL_BENCHMARK}


def benchmark() -> List[Dict[str, Any]]:
    """返回层级基准表（供调用方/报告展示）。"""
    return [dict(b) for b in TASK_LEVEL_BENCHMARK]


# ---------------------------------------------------------------------------
# 层级启发信号（规则证据）
# ---------------------------------------------------------------------------

# L0：动作词（双字以上，避免单字误伤，如"发票"含"发"、"开放"含"开"）
_L0_ACTION_HINTS = ("打开", "关闭", "读取", "列出", "删除", "复制", "移动", "启动",
                    "停止", "查询", "计算", "翻译", "总结", "搜索", "查看", "发送",
                    "截屏", "截图", "录制", "记录", "执行", "运行", "创建", "新建")

# L6：抽象 / 战略 / 开放性
_L6_ABSTRACT_HINTS = ("愿景", "战略", "框架", "理论", "体系", "全局", "自主", "演化",
                      "智能", "认知", "意识", "伦理", "范式", "方法论", "蓝图", "AGI",
                      "终极", "长期主义", "开放问题", "哲学")

# L5：长期 / 阶段 / 持续
_L5_MILESTONE_HINTS = ("长期", "持续", "每月", "每周", "年度", "季度", "阶段", "里程碑",
                       "规划", "路线图", "跨会话", "多阶段", "周期")

# L4：多域信号（与 WGHRouter 域关键词对齐的探测词）
_L4_DOMAIN_HINTS = ("文件", "文件夹", "目录", "代码", "脚本", "python", "文档", "报告",
                    "合同", "搜索", "检索", "系统", "进程", "服务", "网络", "下载",
                    "记忆", "知识库", "经验", "安全", "权限", "训练", "模型", "api",
                    "接口", "测试", "用例", "整理", "归档", "分类", "发票", "桌面",
                    "照片", "视频", "简历")

# L3：分支 / 并行 / 条件
_L3_BRANCH_HINTS = ("如果", "否则", "分别", "并行", "同时", "逐个", "按条件", "分支",
                    "多路", "批量", "每个", "所有文件")

# L2：步骤连词（线性）
_L2_SEQ_HINTS = ("然后", "先", "再", "接着", "最后", "并且", "而且", "以及", "整理后",
                 "完成后", "随后", "依次", "先后", "并", "同时做", "分步")


def _count_hits(text: str, hints) -> int:
    t = str(text or "").lower()
    return sum(1 for h in hints if h.lower() in t)


def estimate_level(goal: str, *, allow_auto: bool = True) -> Dict[str, Any]:
    """启发式判定目标层级归属。返回 {"level", "strategy", "confidence",
    "evidence", "reason"}；无证据时 level 兜底 L2（标准任务）且 confidence=low，
    绝不拒绝。

    allow_auto=False 时不做自动判定，返回 L2 兜底（供调用方显式指定 level 时用）。
    """
    if not allow_auto:
        return {"level": "L2", "strategy": "linear", "confidence": "low",
                "evidence": None, "reason": "auto-estimate disabled"}

    g = str(goal or "").strip()
    ev: List[str] = []
    n_l0 = _count_hits(g, _L0_ACTION_HINTS)
    n_l6 = _count_hits(g, _L6_ABSTRACT_HINTS)
    n_l5 = _count_hits(g, _L5_MILESTONE_HINTS)
    n_l4 = _count_hits(g, _L4_DOMAIN_HINTS)
    n_l3 = _count_hits(g, _L3_BRANCH_HINTS)
    n_l2 = _count_hits(g, _L2_SEQ_HINTS)

    # 抽象/战略：命中 ≥2 个抽象词且无可执行动作实体 -> L6
    if n_l6 >= 2 and n_l0 == 0:
        ev.append(f"抽象词命中 {n_l6} 个且无动作词")
        return {"level": "L6", "strategy": "recursive", "confidence": "high",
                "evidence": ev, "reason": "abstract goal"}
    if n_l6 >= 1 and n_l0 == 0:
        ev.append(f"抽象词命中 {n_l6} 个")
        return {"level": "L6", "strategy": "recursive", "confidence": "medium",
                "evidence": ev, "reason": "abstract-ish goal"}

    # 长期/里程碑
    if n_l5 >= 1 and n_l4 >= 2:
        ev.append(f"里程碑词 {n_l5} 个 + 跨域词 {n_l4} 个")
        return {"level": "L5", "strategy": "milestone", "confidence": "high",
                "evidence": ev, "reason": "long-term cross-domain goal"}
    if n_l5 >= 1:
        ev.append(f"里程碑词命中 {n_l5} 个")
        return {"level": "L5", "strategy": "milestone", "confidence": "medium",
                "evidence": ev, "reason": "long-term goal"}

    # 跨域：≥3 个不同域信号
    if n_l4 >= 3:
        ev.append(f"跨域信号命中 {n_l4} 个")
        return {"level": "L4", "strategy": "cross_domain", "confidence": "high",
                "evidence": ev, "reason": "multi-domain goal"}

    # 分支/并行
    if n_l3 >= 1:
        ev.append(f"分支/并行词命中 {n_l3} 个")
        return {"level": "L3", "strategy": "branch_parallel", "confidence": "high",
                "evidence": ev, "reason": "branch/parallel goal"}

    # 线性步骤
    if n_l2 >= 1 and n_l0 >= 1:
        ev.append(f"动作词 {n_l0} 个 + 顺序连词 {n_l2} 个")
        return {"level": "L2", "strategy": "linear", "confidence": "high",
                "evidence": ev, "reason": "sequential steps goal"}
    if n_l2 >= 1:
        ev.append(f"顺序连词命中 {n_l2} 个")
        return {"level": "L2", "strategy": "linear", "confidence": "medium",
                "evidence": ev, "reason": "sequential-ish goal"}

    # 原子指令：单动作词 + 短文本
    if n_l0 == 1 and len(g) <= 20:
        ev.append("单动作词且文本短")
        return {"level": "L0", "strategy": "direct", "confidence": "high",
                "evidence": ev, "reason": "atomic directive"}
    if n_l0 == 1:
        ev.append("单动作词")
        return {"level": "L1", "strategy": "simple", "confidence": "medium",
                "evidence": ev, "reason": "simple task"}
    if n_l0 == 0:
        return {"level": "L2", "strategy": "linear", "confidence": "low",
                "evidence": None, "reason": "no rule evidence, fallback L2"}

    # 多动作词但无连词：仍按线性标准任务处理
    ev.append(f"动作词 {n_l0} 个")
    return {"level": "L2", "strategy": "linear", "confidence": "medium",
            "evidence": ev, "reason": "multi-action goal"}


# ---------------------------------------------------------------------------
# 分解策略生成
# ---------------------------------------------------------------------------

def _steps_for(strategy: str, goal: str, domains: List[str]) -> List[Dict[str, Any]]:
    """按层级策略生成显式分解步骤（模板化，保证可执行、可路由）。"""
    g = str(goal or "").strip()
    if strategy == "direct":
        return [{"seq": 1, "phase": "execute", "desc": f"直接执行目标：{g}"}]
    if strategy == "simple":
        return [{"seq": 1, "phase": "tool", "desc": f"调用适配工具/技能执行：{g}"}]
    if strategy == "linear":
        return [
            {"seq": 1, "phase": "perceive", "desc": f"感知：采集目标 {g} 的当前状态与上下文"},
            {"seq": 2, "phase": "plan", "desc": "规划：确认执行路径与所需工具/数据"},
            {"seq": 3, "phase": "execute", "desc": f"执行：按步骤推进目标 {g}"},
            {"seq": 4, "phase": "verify", "desc": "验证：核对结果与目标一致性"},
            {"seq": 5, "phase": "feedback", "desc": "反馈：汇总结果并沉淀经验"},
        ]
    if strategy == "branch_parallel":
        return [
            {"seq": 1, "phase": "split", "desc": "拆解：识别分支/并行子任务组"},
            {"seq": 2, "phase": "parallel", "desc": "并行：各分支独立推进（无依赖子任务并行调度）"},
            {"seq": 3, "phase": "merge", "desc": "合并：汇总各分支结果"},
            {"seq": 4, "phase": "verify", "desc": "验证：整体核对与一致性检查"},
            {"seq": 5, "phase": "feedback", "desc": "反馈：汇总结果并沉淀经验"},
        ]
    if strategy == "cross_domain":
        steps = []
        seq = 1
        for d in domains or ["other"]:
            steps.append({"seq": seq, "phase": "perceive", "domain": d,
                          "desc": f"感知：采集 {d} 域当前状态"})
            seq += 1
            steps.append({"seq": seq, "phase": "execute", "domain": d,
                          "desc": f"执行：在 {d} 域调用适配工具推进"})
            seq += 1
            steps.append({"seq": seq, "phase": "feedback", "domain": d,
                          "desc": f"反馈：汇总 {d} 域结果"})
            seq += 1
        steps.append({"seq": seq, "phase": "integrate", "domain": "coordinator",
                      "desc": "整合：跨域结果统一编排与汇总"})
        return steps
    if strategy == "milestone":
        return [
            {"seq": 1, "phase": "milestone_1", "desc": "里程碑1：目标拆分与阶段定义"},
            {"seq": 2, "phase": "milestone_2", "desc": "里程碑2：各阶段按序推进并记录"},
            {"seq": 3, "phase": "milestone_3", "desc": "里程碑3：阶段验收与偏差修正"},
            {"seq": 4, "phase": "milestone_4", "desc": "里程碑4：沉淀与长期记忆归档"},
        ]
    # recursive
    return [
        {"seq": 1, "phase": "abstract", "desc": "抽象：将战略目标拆为可操作的子问题"},
        {"seq": 2, "phase": "recursive_decompose", "desc": "递归：对每个子问题再次分层分解（L0-L6）"},
        {"seq": 3, "phase": "execute", "desc": "执行：按子问题层级推进并路由到对应域"},
        {"seq": 4, "phase": "self_evolve", "desc": "自演化：根据执行反馈调整子目标与路径"},
        {"seq": 5, "phase": "review", "desc": "复盘：全局结果收敛与经验入库"},
    ]


def _domains_of(goal: str) -> List[str]:
    """把目标路由到专业域（复用 WGHRouter 12 域语义；找不到则 other）。"""
    try:
        from backend.evolution.wgh_closed_loop import WGHRouter
        d = WGHRouter().route(goal)
        return [d]
    except Exception:  # noqa: BLE001
        return ["other"]


def decompose_goal(goal: str, level: Optional[str] = None,
                   *, auto_estimate: Optional[bool] = None) -> Dict[str, Any]:
    """显式任务分解/路由基准：给定目标，返回层级归属、策略、域路由与分解步骤。

    参数：
      goal: 任务目标文本。
      level: 显式指定 L0-L6（None 时按 auto_estimate 判定）。
      auto_estimate: 是否自动判定层级（None 取 config.SC_TASK_LEVEL_AUTO_ESTIMATE_ENABLED，
                    默认 True）。

    返回结构（不引入任何硬拒绝）：
      {"goal", "level", "strategy", "confidence", "evidence", "reason",
       "domains", "route", "benchmark", "steps"}
    """
    if auto_estimate is None:
        try:
            from backend import config as _cfg
            auto_estimate = bool(getattr(_cfg, "SC_TASK_LEVEL_AUTO_ESTIMATE_ENABLED", True))
        except Exception:  # noqa: BLE001
            auto_estimate = True

    if level and level.upper() in LEVEL_BY_KEY:
        level_key = level.upper()
        est = {"level": level_key,
               "strategy": LEVEL_BY_KEY[level_key]["strategy"],
               "confidence": "explicit",
               "evidence": [f"调用方显式指定层级 {level_key}"],
               "reason": "explicit level"}
    else:
        est = estimate_level(goal, allow_auto=auto_estimate)
        level_key = est["level"]

    domains = _domains_of(goal)
    strategy = LEVEL_BY_KEY[level_key]["strategy"]
    steps = _steps_for(strategy, goal, domains)
    return {
        "goal": str(goal),
        "level": level_key,
        "strategy": strategy,
        "confidence": est.get("confidence", "low"),
        "evidence": est.get("evidence"),
        "reason": est.get("reason", ""),
        "domains": domains,
        "route": LEVEL_BY_KEY[level_key]["route"],
        "benchmark": dict(LEVEL_BY_KEY[level_key]),
        "steps": steps,
    }
