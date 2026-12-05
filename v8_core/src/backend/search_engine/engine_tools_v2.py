"""搜索子系统——P6.1 v2 工具层（search_multi_v2 / search_news_v2 / search_deep_v2 /
search_replay_v2）。

设计原则：
  - 所有 v2 工具【内部委托现有 v1 实现】，对外签名与 v1 完全对齐，不破坏 v1；
  - 旁路埋点（完整链路）已在 orchestrator.run() 内异步落盘，v1/v2 每次搜索均覆盖；
  - v2 另提供用户行为/满意度信号上报通道（预留字段与写入通道，P7 动态学习消费）；
  - search_replay_v2 按 query 重放当日完整链路记录（读 logs JSONL），用于观测回查。
  - replay 未命中返回明确的未命中提示（不越权访问别的东西）。
"""

from __future__ import annotations

from typing import Any

from ..tools.registry import BaseTool
from . import telemetry
from .engine_tools import SearchDeepTool, SearchMultiTool, SearchNewsTool
__all__ = ["SearchMultiToolV2", "SearchNewsToolV2", "SearchDeepToolV2", "SearchReplayToolV2"]


class SearchMultiToolV2(BaseTool):
    """多引擎聚合搜索 v2（埋点观测版）：委托 v1 + 完整链路日志 + 可上报行为信号。"""

    name = "search_multi_v2"
    description = (
        "多引擎聚合搜索 v2（埋点观测版）。内部委托 search_multi v1 实现，"
        "每次搜索自动写入完整链路观测日志（引擎/延迟/熔断/融合重排特征），"
        "并可选上报用户行为（点击/采纳/复制/跳转）与满意度信号。"
        "对外参数与 search_multi 完全对齐。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索关键词/问题（必填）"},
            "engines": {"type": "string",
                        "description": "可选，逗号分隔引擎名，空=配置默认集合。"},
            "max_results": {"type": "integer", "description": "最多返回条数，默认 10"},
            "timeout": {"type": "number", "description": "单引擎超时（秒）"},
            "report_signal": {"type": "string",
                              "description": "可选，用户行为信号：clicked/adopted/copied/navigated"},
            "signal_url": {"type": "string", "description": "可选，信号关联的展示 URL"},
            "explicit_score": {"type": "number", "description": "可选，显式满意度评分（0-5）"},
        },
        "required": ["query"],
    }

    def run(self, query: str = "", engines: str = "", max_results: int = 10,
            timeout: float = 0, report_signal: str = "", signal_url: str = "",
            explicit_score: float | None = None, **kwargs: Any) -> dict:
        v1 = SearchMultiTool()
        result = v1.run(query=(query or "").strip(), engines=engines,
                        max_results=max_results, timeout=timeout, **kwargs)
        self._maybe_feedback(query, report_signal, signal_url, explicit_score)
        return result

    @staticmethod
    def _maybe_feedback(query, signal, url, explicit_score) -> None:
        try:
            signal = (signal or "").strip().lower()
            if signal or explicit_score is not None:
                telemetry.write_user_feedback(
                    query=(query or "").strip(), action=signal, url=(url or "").strip(),
                    explicit_score=explicit_score, tool="search_multi_v2")
        except Exception:  # noqa: BLE001  埋点静默
            pass


class SearchNewsToolV2(BaseTool):
    """新闻搜索 v2（埋点观测版）：委托 v1 + 完整链路日志。"""

    name = "search_news_v2"
    description = (
        "新闻搜索 v2（埋点观测版）。内部委托 search_news v1 实现，"
        "每次搜索自动写入完整链路观测日志；对外参数与 search_news 完全对齐。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "新闻检索词（必填）"},
            "max_results": {"type": "integer", "description": "最多返回条数，默认 12"},
            "timeout": {"type": "number", "description": "超时（秒）"},
        },
        "required": ["query"],
    }

    def run(self, query: str = "", max_results: int = 12, timeout: float = 0,
            **kwargs: Any) -> dict:
        v1 = SearchNewsTool()
        return v1.run(query=query, max_results=max_results, timeout=timeout, **kwargs)


class SearchDeepToolV2(BaseTool):
    """深度检索 v2（埋点观测版）：委托 v1 + 完整链路日志。"""

    name = "search_deep_v2"
    description = (
        "深度检索研究 v2（埋点观测版）。内部委托 search_deep v1 实现，"
        "子题检索经由 orchestrator 自动写入完整链路观测日志；"
        "对外参数与 search_deep 完全对齐。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "研究主题/问题（必填）"},
            "engines": {"type": "string", "description": "可选，逗号分隔引擎名"},
            "max_rounds": {"type": "integer", "description": "精化轮数，默认 1"},
            "timeout": {"type": "number", "description": "单引擎超时（秒）"},
        },
        "required": ["query"],
    }

    def __init__(self, app_ref=None):
        self.app = app_ref

    def run(self, query: str = "", engines: str = "", max_rounds: int = 1,
            timeout: float = 0, **kwargs: Any) -> dict:
        v1 = SearchDeepTool(app_ref=self.app)
        return v1.run(query=query, engines=engines, max_rounds=max_rounds,
                      timeout=timeout, **kwargs)


class SearchReplayToolV2(BaseTool):
    """链路重放 v2：给定 query（+可选日期）还原该 query 当日完整观测记录。"""

    name = "search_replay_v2"
    description = (
        "搜索链路重放（P6 可观测性）。给定 query 读取 search_engine/logs/ 下"
        "按天分片的观测 JSONL，还原该 query 的完整链路记录"
        "（改写后 sub_queries、各引擎条数/延迟/熔断、融合 Top10、重排特征、"
        "行为/满意度信号）。搜不到时返回未命中提示。"
        "参数：query 必填；date 可选（YYYY-MM-DD，默认全量最近日期回溯）。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "要重放的检索词（必填）"},
            "date": {"type": "string", "description": "可选，日期 YYYY-MM-DD，默认所有日期"},
        },
        "required": ["query"],
    }

    def run(self, query: str = "", date: str = "", **kwargs: Any) -> dict:
        query = (query or "").strip()
        if not query:
            return {"status": "error", "error": "query 不能为空", "hits": []}
        res = telemetry.replay(query, day=(date or "").strip() or None)
        if not res["found"]:
            return {
                "status": "not_found",
                "query": query,
                "message": f"未命中 {query!r} 的埋点链路记录（可尝试其他关键词或日期）",
                "hits": [],
            }
        return {
            "status": "ok",
            "query": query,
            "date": (date or "").strip() or "all",
            "found": len(res["hits"]),
            "hits": res["hits"],
        }
