# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 智能体子系统层：自循环演化 / 怀疑引擎 / AGI 核心"""

# 武光衡(WGH)智能体系列 — 专业角色域与统一命名（兼容旧 TaskAgent 历史状态）
# 下列名字均为显式再导出（re-export），构成 `backend.agents` 包级公共 API。
from .subagent_manager import (
    SubAgent,
    SubAgentManager,
    SubAgentBus,
    AgentRole,
    AgentTeam,
    WGH_ROLE_NAMES,
    WGH_ROLE_DESCS,
    WGH_ROLE_TOOLS,
    WGH_ROLE_KEYS,
    LEGACY_ROLE_ALIASES,
    wgh_role_name,
    wgh_role_tools,
    wgh_system_prompt,
    wgh_route_task,
    reload_subagent_defs_from_state,
    watch_agent_state_once,
)

__all__ = [
    "SubAgent",
    "SubAgentManager",
    "SubAgentBus",
    "AgentRole",
    "AgentTeam",
    "WGH_ROLE_NAMES",
    "WGH_ROLE_DESCS",
    "WGH_ROLE_TOOLS",
    "WGH_ROLE_KEYS",
    "LEGACY_ROLE_ALIASES",
    "wgh_role_name",
    "wgh_role_tools",
    "wgh_system_prompt",
    "wgh_route_task",
    "reload_subagent_defs_from_state",
    "watch_agent_state_once",
]
