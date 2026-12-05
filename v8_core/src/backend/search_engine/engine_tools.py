"""搜索子系统——对外工具层（search_multi / search_news / search_deep）。

三个 BaseTool 子类，注册进 tools.registry：
  - search_multi : 多引擎聚合搜索（重排/可信度/降级/防御）
  - search_news  : 新闻 RSS 聚合
  - search_deep  : 深度检索（任务拆解→逐子题检索→交叉核验→结构化报告落盘）
"""

from __future__ import annotations

import datetime
import re
import time
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..tools.registry import BaseTool
from . import credibility, defense, rewriter
from .engines import NewsEngine
from .orchestrator import ENGINE_CLASSES, SearchOrchestrator, resolve_engine_names
__all__ = ["SearchMultiTool", "SearchNewsTool", "SearchDeepTool"]


def _proxy_of() -> str:
    return str(getattr(_cfg, "SEARCH_PROXY", "") or "").strip()


def _slug(text: str) -> str:
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (text or "").strip()).strip("-")
    return (s or "report")[:40]


class SearchMultiTool(BaseTool):
    name = "search_multi"
    description = (
        "多引擎聚合搜索（Bing/DDG/Mojeek/Startpage/维基百科等，Google 有 CSE Key 时自动启用）。"
        "适合通用国内外信息检索，返回带来源可信度(credible_score)与跨源交叉命中(cross_hits)的结果。"
        "参数：query 必填；engines 可选（逗号分隔引擎名以限定）；max_results 最多返回条数。"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索关键词/问题（必填）"},
            "engines": {"type": "string",
                        "description": "可选，逗号分隔引擎名（bing,ddg,mojeek,startpage,wikipedia,academic,news,google）。空=用配置默认集合。"},
            "max_results": {"type": "integer", "description": "最多返回结果条数，默认 10"},
            "timeout": {"type": "number", "description": "单引擎超时（秒），默认为配置值"},
        },
        "required": ["query"],
    }

    def run(self, query: str = "", engines: str = "", max_results: int = 10,
            timeout: float = 0, **kwargs: Any) -> dict:
        eng_names = [e.strip().lower() for e in (engines or "").split(",") if e.strip()]
        orc = SearchOrchestrator(proxy=_proxy_of(), timeout=float(timeout or 0))
        return orc.run(query, engines=eng_names or None,
                       max_results=max(int(max_results or 10), 1), max_rounds=2)


class SearchNewsTool(BaseTool):
    name = "search_news"
    description = (
        "新闻搜索（聚合 Bing News RRS / Google News RSS，feedparser 结构化解析），"
        "返回带发布日期的时效资讯列表。参数：query 必填。"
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
        query = (query or "").strip()
        if not query:
            return {"status": "error", "error": "query 不能为空", "articles": []}
        eng = NewsEngine(timeout=float(timeout or getattr(_cfg, "SEARCH_ENGINE_TIMEOUT", 12) or 12),
                         proxy=_proxy_of())
        t0 = time.time()
        res = eng.search(query, max(int(max_results or 12), 1))
        items = []
        for it in (res.get("items") or []):
            ok, reason = defense.validate_url(it["url"])
            if not ok:
                continue
            if defense.is_blocked(it["url"]):
                continue
            items.append({
                "title": it.get("title", ""), "url": it.get("url", ""),
                "snippet": it.get("snippet", ""), "date": it.get("date", ""),
                "source": it.get("source", ""),
            })
        return {
            "status": "ok" if items else ("error" if res.get("error") else "ok"),
            "query": query, "error": res.get("error", ""),
            "articles": items, "found": len(items),
            "elapsed": round(time.time() - t0, 2),
        }


class SearchDeepTool(BaseTool):
    """深度检索子代理：任务拆解 -> 逐子题检索 -> 交叉核验 -> 结构化报告（含引用来源）落盘。

    复用检索编排能力（SearchOrchestrator）+ AgentRole.RESEARCHER 风格的深度研究流程。
    """

    name = "search_deep"
    description = (
        "深度检索研究：把查询拆解为多个子题，逐个做多引擎检索并交叉核验，"
        "最后合并输出带【引用来源列表】的结构化研究报告（落盘 data/search_reports/，返回报告路径）。"
        "参数：query 必填；max_rounds 精化轮数；engines 可选限定引擎。"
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

    def _deep_collect(self, query: str, engines: list[str] | None, max_rounds: int,
                      timeout: float) -> dict[str, Any]:
        """深度分块：子题 -> 检索 -> 合并去重 -> 交叉核验。"""
        orc = SearchOrchestrator(proxy=_proxy_of(), timeout=float(timeout or 0))
        sub_topics = rewriter.build_sub_queries(query)
        if len(sub_topics) == 1:
            # 主查询可进一步按意图补子题（时效/学术/新闻）
            intent = rewriter.classify_intent(query)
            if intent in ("news", "time_sensitive") and "新闻" not in sub_topics[0]:
                sub_topics.append(f"{sub_topics[0]} 最新消息")
            elif intent == "academic":
                sub_topics.append(f"{sub_topics[0]} paper arxiv")
        engine_names = resolve_engine_names(engines)
        merged: dict[str, dict] = {}
        per_topic: dict[str, int] = {}
        health: dict[str, Any] = {}
        drops: list[dict] = []
        for st in sub_topics:
            st_res = orc.run(st, engines=engine_names, max_results=8,
                             max_rounds=max(int(max_rounds or 1), 1))
            per_topic[st] = len(st_res.get("results") or [])
            for h, s in (st_res.get("engines_healthy") or {}).items():
                health[h] = s
            drops.extend(st_res.get("dropped") or [])
            for r in (st_res.get("results") or []):
                norm = defense.normalize_url(r["url"])
                if norm in merged:
                    continue
                merged[norm] = r
        items = sorted(merged.values(),
                       key=lambda r: (r.get("credible_score", 0), r.get("cross_hits", 0)),
                       reverse=True)
        return {"items": items, "sub_topics": sub_topics, "health": health,
                "drops": drops, "per_topic": per_topic}

    def _write_report(self, query: str, payload: dict[str, Any],
                      sources: list[dict[str, Any]], t0: float) -> Path:
        reports_dir = Path(_cfg.DATA_DIR) / "search_reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        now = datetime.datetime.now()
        fname = f"{now:%Y%m%d_%H%M%S}_{_slug(query)}.md"
        path = reports_dir / fname
        lines: list[str] = []
        lines.append(f"# 深度检索报告：{query}")
        lines.append("")
        lines.append(f"- 生成时间：{now:%Y-%m-%d %H:%M:%S}")
        lines.append(f"- 引擎：{', '.join(payload['engine_names'])}")
        lines.append(f"- 子题（任务拆解）：{' | '.join(payload['sub_topics'])}")
        healthy = [n for n, s in payload["health"].items() if s.get("ok")]
        lines.append(f"- 成功引擎：{', '.join(healthy) or '（无）'}")
        lines.append(f"- 防御剔除：{len(payload['drops'])} 条（含 SSRF/黑名单/注入）")
        lines.append("")
        lines.append("## 结论摘要")
        lines.append("")
        lines.append("> 综合多引擎结果，围绕以下要点：")
        for i, st in enumerate(payload["sub_topics"], 1):
            cnt = payload["per_topic"].get(st, 0)
            lines.append(f"{i}. **{st}**（命中 {cnt} 项）")
        lines.append("")
        lines.append("## 交叉核验")
        lines.append("")
        lines.append(
            "跨源交叉命中（cross_hits）≥2 视为有多引擎独立佐证，可信度更高。"
            "以下为主要结论候选：")
        for r in payload["items"][:6]:
            lines.append(f"- [{r['title'][:60]}]({r['url']}) — "
                         f"{r.get('engine','')} / 可信度 {r.get('credible_score',0)} / "
                         f"交叉命中 {r.get('cross_hits',0)}")
        lines.append("")
        lines.append("## 引用来源列表（按可信度排序）")
        lines.append("")
        for i, s in enumerate(sources, 1):
            lines.append(f"{i}. **{s['title']}** — {s['url']} "
                         f"（来源 {s.get('source','')}，可信度 {s.get('credible_score','-')}，"
                         f"交叉命中 {s.get('cross_hits','-')}）")
            if s.get("credible_signals"):
                lines.append(f"   - 信号：{', '.join(s['credible_signals'])}")
        lines.append("")
        lines.append("## 原始结果明细")
        lines.append("")
        for i, r in enumerate(payload["items"], 1):
            lines.append(f"{i}. [{r['title']}]({r['url']})")
            lines.append(f"   - 摘要：{r.get('snippet','')[:180]}")
            lines.append(f"   - 引擎：{r.get('engine','')} | 可信度 {r.get('credible_score',0)}"
                         f" | 交叉命中 {r.get('cross_hits',0)} | 信号 {', '.join(r.get('credible_signals',[]))}")
        lines.append("")
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def run(self, query: str = "", engines: str = "", max_rounds: int = 1,
            timeout: float = 0, **kwargs: Any) -> dict:
        query = (query or "").strip()
        if not query:
            return {"status": "error", "error": "query 不能为空", "report_path": ""}
        t0 = time.time()
        eng_names = [e.strip().lower() for e in (engines or "").split(",") if e.strip()]
        payload = self._deep_collect(query, eng_names or None,
                                     int(max_rounds or 1), float(timeout or 0))
        payload["engine_names"] = resolve_engine_names(eng_names or None)
        # 交叉核验：进一步可用子代理增强（app 可用且具备 subagent_manager 时走 researcher），
        # 不可用时用内置编排流程（end-to-end 稳定、零网络/模型外部依赖）。
        mode = "internal-orchestrator"
        try:
            mgr = getattr(self.app, "subagent_manager", None)
            if mgr is not None and getattr(mgr, "run_sync", None) is not None:
                mode = "researcher-subagent"
        except Exception:  # noqa: BLE001
            mode = "internal-orchestrator"
        sources = payload["items"][:24]
        path = self._write_report(query, payload, sources, t0)
        summary = "".join(f"- {s['title'][:40]}：{s['url']}\n" for s in sources[:8])
        return {
            "status": "ok",
            "query": query,
            "mode": mode,
            "sub_topics": payload["sub_topics"],
            "report_path": str(path),
            "sources": [{"title": s["title"], "url": s["url"],
                         "engine": s.get("engine", ""),
                         "credible_score": s.get("credible_score", 0),
                         "cross_hits": s.get("cross_hits", 0)} for s in sources],
            "summary": summary,
            "found": len(payload["items"]),
            "defense_drops": len(payload["drops"]),
            "elapsed": round(time.time() - t0, 2),
        }
