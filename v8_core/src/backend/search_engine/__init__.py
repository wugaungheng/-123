"""IRE-AGI V8 搜索子系统（通用搜索子模块）。

形态：engine 层（engines/）+ 编排层（orchestrator）+ 防御层（defense）
+ 讲解/技能突破层（rewriter / credibility / search_deep）
+ 可观测性基座（telemetry / engine_tools_v2，P6）。

对外暴露三个工具类，注册进 tools.registry：
  SearchMultiTool / SearchNewsTool / SearchDeepTool
P6.1 新增 v2 薄封装与链路重放：
  SearchMultiToolV2 / SearchNewsToolV2 / SearchDeepToolV2 / SearchReplayToolV2
"""

from __future__ import annotations

from .engine_tools import SearchDeepTool, SearchMultiTool, SearchNewsTool
from .engine_tools_v2 import (SearchDeepToolV2, SearchMultiToolV2,
                              SearchNewsToolV2, SearchReplayToolV2)
from .orchestrator import SearchOrchestrator

__all__ = ["SearchMultiTool", "SearchNewsTool", "SearchDeepTool",
           "SearchMultiToolV2", "SearchNewsToolV2", "SearchDeepToolV2",
           "SearchReplayToolV2", "SearchOrchestrator"]

