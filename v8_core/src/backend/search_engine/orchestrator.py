"""搜索子系统——编排层（orchestrator）。

并发多引擎检索 -> 防御过滤（SSRF/黑名单/注入/跟踪剥离）-> RRF(k=60) 融合
-> 4 维重排（跨引擎命中/可信度/相关度/时效）-> 引擎限频熔断（持久化）-> 失败降级
-> 多轮精化（≤2 轮，仅在多引擎真实交叉低时触发）。

任何单引擎故障不阻塞整体；引擎冷却/限频状态持久化到 data/search_engine_state.json。
"""

from __future__ import annotations

import time
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .. import config as _cfg
from . import defense, credibility, rewriter
from .engines import (
    AcademicEngine, BingEngine, CrossrefEngine, DDGEngine, GitHubEngine,
    GoogleEngine, HuggingFaceEngine, MojeekEngine, NewsEngine, PubMedEngine,
    SearchEngine, StartpageEngine, WikipediaEngine,
)
__all__ = ["EngineManager", "resolve_engine_names", "apply_intent_vertical", "SearchOrchestrator"]

RRF_K = 60
MAX_WORKERS = 8

# 引擎名 -> 引擎类（orchestrator 按此表实例化；未知引擎名静默剔除）
ENGINE_CLASSES: dict[str, type] = {
    "bing": BingEngine,
    "ddg": DDGEngine,
    "mojeek": MojeekEngine,
    "startpage": StartpageEngine,
    "wikipedia": WikipediaEngine,
    "academic": AcademicEngine,
    "news": NewsEngine,
    "google": GoogleEngine,
    "github": GitHubEngine,
    "pubmed": PubMedEngine,
    "crossref": CrossrefEngine,
    "huggingface": HuggingFaceEngine,
}


class EngineManager:
    """引擎实例 + 熔断/限频状态持久化管理（data/search_engine_state.json 热读）。"""

    def __init__(self, proxy: str = "", timeout: float = 0):
        self._proxy = proxy or ""
        self.timeout = float(timeout or getattr(_cfg, "SEARCH_ENGINE_TIMEOUT", 12) or 12)
        self._engines: dict[str, SearchEngine] = {}
        self._state_path = Path(_cfg.DATA_DIR) / "search_engine_state.json"
        self._lock = threading.Lock()
        self._state: dict[str, dict] = self._load_state()

    # ---- 状态持久化 ----
    def _load_state(self) -> dict[str, dict]:
        try:
            if self._state_path.exists():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            pass
        return {}

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            self._state_path.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    def engine(self, name: str) -> SearchEngine:
        if name not in self._engines:
            cls = ENGINE_CLASSES[name]
            self._engines[name] = cls(timeout=self.timeout, proxy=self._proxy)
        eng = self._engines[name]
        # 应用持久化冷却状态
        st = self._state.get(name) or {}
        if st.get("cooldown_until") and st["cooldown_until"] > time.time():
            eng.cooldown_until = float(st["cooldown_until"])
        return eng

    def _snapshot(self, name: str, eng: SearchEngine) -> None:
        self._state[name] = {
            "cooldown_until": eng.cooldown_until,
            "fail_streak": eng._fail_streak,
            "updated": time.time(),
        }
        self._save_state()

    def run_engine(self, name: str, query: str, max_results: int) -> dict[str, Any]:
        eng = self.engine(name)
        if eng.is_cooldown():
            out = {"items": [], "error": f"{eng.label} 冷却中（{int(eng.remaining_cooldown())}s）"}
            out["cooldown"] = True
            return out
        out = eng.search(query, max_results)
        with self._lock:
            self._snapshot(name, eng)
        return out

    def health(self, names: list[str]) -> dict[str, Any]:
        h: dict[str, Any] = {}
        for n in names:
            if n not in ENGINE_CLASSES:
                continue
            try:
                eng = self.engine(n)
            except Exception:  # noqa: BLE001
                h[n] = {"ok": False, "error": "引擎类不可用"}
                continue
            st = self._state.get(n) or {}
            h[n] = {
                "ok": not eng.is_cooldown(),
                "cooldown": eng.is_cooldown(),
                "fail_streak": st.get("fail_streak", eng._fail_streak),
                "cooldown_until": eng.cooldown_until,
            }
        return h


def resolve_engine_names(wanted: list[str] | None) -> list[str]:
    """解析启用的引擎名：默认取 config.SEARCH_ENGINES；Google 无 Key 自动剔除；去未知。"""
    names = [n for n in (wanted or getattr(_cfg, "SEARCH_ENGINES", None) or
                         ["bing", "ddg", "mojeek", "startpage", "wikipedia"])]
    out: list[str] = []
    for n in names:
        n = str(n).strip().lower()
        if n not in ENGINE_CLASSES:
            continue
        if n == "google" and not GoogleEngine.available():
            continue
        if n not in out:
            out.append(n)
    return out


# 意图 -> 本机实测可达的免费垂直源（P6B 2026-09-14）。
# 仅当调用方未显式指定 engines（走默认集）时按意图附加，避免垂直源混入
# 无关通用查询而稀释 bing 高相关结果（归因实验见报告 §6）。
# 不可达源（arxiv/s2/wiki-en/专利/海外泛搜）一律不附加，占位不阻塞。
_VERTICAL_BY_INTENT: dict[str, list[str]] = {
    # [V8-EXT-KNOW 2026-11-04] 补挂 academic（arXiv/Semantic Scholar）：
    # 历史断点——academic.py 已实现 arXiv/S2 直连且 ACADEMIC_ENABLE_ARXIV/S2
    # 均为 True，但本表只含 pubmed/crossref，academic 意图从未调度 arXiv，
    # 导致 data/search_reports 中长期无学术预印本来源（64 份仅 1 份学术）。
    # 回滚：把 "academic" 从本列表移除即恢复改造前行为（1 处）。
    "academic": ["academic", "pubmed", "crossref"],  # 论文/研究/文献/arxiv/期刊/doi/综述
    "code": ["github"],                  # 代码/库/框架/语法/api/报错
    # 注意：news 意图已在 2026-09-14 评估中移除——本机 RSS 池（bing-news/
    #      ithome 等）泛化内容对金标 news 类造成显著污染（nDCG 0.53->0.41，
    #      Recall@20 0.88->0.81，见报告 §6 归因）。news 引擎保留注册，
    #      供显式 search_news 专用检索使用，不再自动附加。
}


def apply_intent_vertical(query: str, engine_names: list[str]) -> list[str]:
    """启用意图感知的垂直源附加（append-only，不删减主引擎，不破坏显式指定）。"""
    intent = rewriter.classify_intent(query)
    extra = list(_VERTICAL_BY_INTENT.get(intent) or [])
    # [V8-EXT-KNOW 2026-11-04] 灰度回滚位：V8_ARXIV_DISPATCH_ENABLED=False 时
    # academic 意图退回改造前的 pubmed/crossref（不含 arXiv），一处开关即回滚。
    if intent == "academic" and not bool(
            getattr(_cfg, "V8_ARXIV_DISPATCH_ENABLED", True)):
        extra = [e for e in extra if e != "academic"]
    if not extra:
        return engine_names
    out = list(engine_names)
    for e in extra:
        if e in ENGINE_CLASSES and e not in out:
            out.append(e)
    return out


def _relevance_score(query: str, item: dict[str, Any]) -> float:
    """相关度：标题+摘要词与查询词的重叠比例（jaccard 近似）。"""
    q_tokens = {t for t in _tokens(query)}
    if not q_tokens:
        return 0.5
    text_tokens = {t for t in _tokens(item.get("title", "") + " " + item.get("snippet", ""))}
    if not text_tokens:
        return 0.0
    inter = len(q_tokens & text_tokens)
    union = len(q_tokens | text_tokens)
    base = inter / union if union else 0.0
    # 完全包含查询短语加成（标题精确含查询 = 高相关）
    if query.lower() in (item.get("title", "") + " " + item.get("snippet", "")).lower():
        base = max(base, 0.9)
    return min(1.0, base)


def _tokens(text: str) -> list[str]:
    import re as _re
    return [t for t in _re.split(r"[\W_]+", text.lower()) if t and len(t) > 1]


def _host_of(url: str) -> str:
    """取 URL 来源域名（去 www. 前缀），用于可信度信号与来源展示。"""
    try:
        import urllib.parse as _up
        host = (_up.urlparse(url or "").hostname or "").lower().strip(".")
        return host[4:] if host.startswith("www.") else host
    except Exception:  # noqa: BLE001
        return ""


def _date_score(item: dict[str, Any]) -> float:
    """时效：带近期日期（90 天内）的结果加分；有日期但旧则中等；无日期 0。"""
    d = item.get("date") or ""
    if not d:
        return 0.0
    try:
        import datetime as _dt
        import re as _re
        m = _re.match(r"(\d{4})-(\d{2})-(\d{2})", d)
        if not m:
            return 0.5
        dt = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        days = (_dt.date.today() - dt).days
        if 0 <= days <= 90:
            return 1.0
        if days > 90:
            return 0.4
        return 0.4  # 未来日期视为异常中等分
    except Exception:  # noqa: BLE001
        return 0.5


# ---- P7 修复三：search_multi 结果质量过滤与新闻类加权 ------------------
# 实测发现多引擎聚合对泛化中文新闻查询会返回根域导航站（news.cn/cctv.com/maomu.com
# 首页等），relevance=0.0 却被当新闻直出。此处对文章路径/news.* 子域加权，
# 并剔除“relevance=0 且 URL 为根域/导航短路径”的条目。
_ARTICLE_PATH_RE = re.compile(r"/(?:article|news|story|post|a|it|zixun|p)/", re.I)
_NEWS_SUBDOMAIN_RE = re.compile(r"(?:^|\.)news\.", re.I)


def _url_boost(url: str) -> float:
    """文章路径或 news.* 子域 → 加权 1.15（提升真实新闻排序，上限 1.0）。"""
    if not url:
        return 1.0
    try:
        if _NEWS_SUBDOMAIN_RE.search(_host_of(url)) or _ARTICLE_PATH_RE.search(url):
            return 1.15
    except Exception:  # noqa: BLE001
        pass
    return 1.0


def _is_nav_home(url: str) -> bool:
    """判断是否为根域首页/栏目首页/导航短路径（非文章页，新闻场景下低价值）。

    P7 修复A 边界补丁：
    - 路径以 index.html/index.php 结尾（含 /news/index.html 等栏目首页）→ nav=True，
      与根域首页一样在 relevance=0 时被剔除；
    - 带查询参数的明确路径段（如 solidot.org/story?sid=70001）→ nav=False，
      视为文章页，不再因“路径短且无 .html 后缀”被误判；
    - 根域首页 nav=True、/article/ 等文章路径 nav=False 等原判定保持不变。
    """
    if not url:
        return False
    try:
        import urllib.parse as _up
        pu = _up.urlparse(url)
        path = (pu.path or "").strip("/")
        if not path:                      # 根域首页 https://xxx.com/
            return True
        # 栏目首页：/news/index.html、/tech/index.php 等 → 导航页
        if re.search(r"(?:^|/)index\.(?:html?|php)$", path, re.I):
            return True
        # 查询串式文章页：带查询参数且有明确路径段 → 文章页，不按短路径误判
        if pu.query:
            return False
        if "/" not in path and not re.search(r"\.(?:htm|html|shtml|php|aspx?)$",
                                             path, re.I):
            return True                   # 单层短路径（如 /news 频道入口页，非文章页）
    except Exception:  # noqa: BLE001
        pass
    return False


class SearchOrchestrator:
    """多引擎聚合编排器。"""

    def __init__(self, proxy: str = "", timeout: float = 0):
        self.manager = EngineManager(proxy=proxy, timeout=timeout)

    # ------------------------------------------------------------------
    def _safe_now(self) -> float:
        return time.time()

    def _fetch_one(self, engine_name: str, sq: str, max_results: int) -> tuple[str, str, dict]:
        res = self.manager.run_engine(engine_name, sq, max_results)
        return engine_name, sq, res

    def _collect(self, query: str, sub_queries: list[str], engine_names: list[str],
                 max_results: int) -> dict[str, Any]:
        tasks = [(en, sq) for en in engine_names for sq in sub_queries]
        hits: list[dict[str, Any]] = []
        engine_health: dict[str, Any] = {}
        drops: list[dict[str, str]] = []
        # P6.1 埋点支撑：各引擎原始返回条数 + 调用延迟（内部字段，不对外暴露）
        latency: dict[str, float] = {}
        raw_items_count: dict[str, int] = {n: 0 for n in engine_names}
        if not tasks:
            return {"hits": hits, "health": engine_health, "drops": drops,
                    "latency": latency, "raw_items_count": raw_items_count}
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(tasks))) as ex:
            futs = {ex.submit(self._fetch_one, en, sq, max_results): (en, sq)
                    for en, sq in tasks}
            for fut in as_completed(futs):
                en, sq = futs[fut]
                t0 = time.time()
                try:
                    _, _sq, res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    engine_health[en] = {"ok": False, "error": str(exc)}
                    continue
                latency[en] = round((time.time() - t0) * 1000, 1)
                if res.get("error"):
                    engine_health[en] = {"ok": False, "error": str(res.get("error"))}
                else:
                    engine_health[en] = {"ok": True, "error": ""}
                # 引擎级降级说明（如 GitHub 无 token 跳仓库搜索）如实并入 health（P7 增量）
                _note = getattr(self.manager.engine(en), "degrade_note", "") or ""
                if _note:
                    engine_health[en]["note"] = _note
                n_items = len(res.get("items") or [])
                raw_items_count[en] = max(raw_items_count.get(en, 0), n_items)
                for i, item in enumerate(res.get("items") or []):
                    hits.append({"engine": en, "sq": _sq, "rank": i + 1, "item": item,
                                 "engine_rank": i + 1})
        # 防御过滤（每候选项独立校验）
        kept: list[dict[str, Any]] = []
        for h in hits:
            url = (h["item"].get("url") or "").strip()
            score = h["item"].get("date") or ""
            ok, reason = defense.validate_url(url)
            if not ok:
                drops.append({"url": url[:120], "reason": f"SSRF/{reason}"})
                continue
            if defense.is_blocked(url):
                drops.append({"url": url[:120], "reason": "黑名单命中"})
                continue
            flagged, pat = defense.scan_prompt_injection(
                f"{h['item'].get('title','')} {h['item'].get('snippet','')}")
            if flagged:
                drops.append({"url": url[:120], "reason": f"prompt injection[{pat}]"})
                continue
            norm = defense.normalize_url(url)
            h["item"]["url"] = defense.strip_tracking(url)
            h["norm_url"] = norm
            kept.append(h)
        return {"hits": kept, "health": engine_health, "drops": drops,
                "latency": latency, "raw_items_count": raw_items_count}

    def _merge_rrf(self, hits: list[dict[str, Any]], query: str,
                   max_results: int, sub_queries: list[str]) -> dict[str, Any]:
        groups: dict[str, dict[str, Any]] = {}
        for h in hits:
            norm = h["norm_url"]
            g = groups.setdefault(norm, {
                "url": h["item"]["url"], "title": h["item"]["title"],
                "snippet": h["item"]["snippet"],
                # 论文/代码源携带开放全文/下载链接（download 工具可消费）
                "pdf_url": h["item"].get("pdf_url") or "",
                "downloadable": bool(h["item"].get("pdf_url")),
                "hits": [], "engines": set(), "engine_ranks": {},
                "date": h["item"].get("date") or "",
            })
            g["hits"].append((h["engine"], h["sq"], h["rank"]))
            g["engines"].add(h["engine"])
            g["engine_ranks"].setdefault(h["engine"], h["rank"])
            # 标题优先取跨源中第一个出现的（后续可按可读性优化）
        # RRF 融合
        for g in groups.values():
            rrf = 0.0
            for _en, _sq, rank in g["hits"]:
                rrf += 1.0 / (RRF_K + rank)
            g["rrf"] = rrf
        ranked = sorted(groups.values(), key=lambda g: g["rrf"], reverse=True)
        if ranked:
            max_rrf = ranked[0]["rrf"] or 1.0
        else:
            max_rrf = 1.0
        cross_stats: dict[str, int] = {}
        out: list[dict[str, Any]] = []
        for g in ranked:
            cross = len(g["engines"])
            cross_stats[g["url"][:80]] = cross
            cred = credibility.compute_credibility(
                g["url"], g["title"], g["snippet"], cross_hits=cross)
            rel = _relevance_score(query, g)
            # P7 修复三：文章路径/news.* 子域加权（须在 final 计算前生效）
            rel = min(1.0, rel * _url_boost(g["url"]))
            rec = _date_score(g)
            final = (0.50 * (g["rrf"] / max_rrf)
                     + 0.30 * (cred["score"] / 100.0)
                     + 0.15 * rel
                     + 0.05 * rec)
            g["final"] = final
            g["cross_hits"] = cross
            g["credible_score"] = cred["score"]
            g["credible_level"] = cred["level"]
            g["credible_signals"] = cred["signals"]
            g["relevance"] = round(rel, 3)
            g["recency"] = round(rec, 3)
            g["primary_engine"] = sorted(g["engines"])[0]
            out.append(g)
        out.sort(key=lambda g: g["final"], reverse=True)
        # P7 修复三：剔除“relevance=0 且 URL 为根域/导航短路径”的低质条目
        # （news.cn/cctv.com/maomu.com 首页等），避免导航站被当新闻直出。
        filtered = [g for g in out
                    if not (g["relevance"] <= 0.0 and _is_nav_home(g["url"]))]
        return {"results": filtered[:max_results], "cross_stats": cross_stats}

    def run(self, query: str, engines: list[str] | None = None,
            max_results: int = 10, max_rounds: int = 2) -> dict[str, Any]:
        """聚合搜索。max_rounds：多轮精化最多轮数（1 表示不精化）。"""
        t0 = time.time()
        query = (query or "").strip()
        if not query:
            return {"status": "error", "error": "query 不能为空", "results": []}
        sub_queries = rewriter.build_sub_queries(query)
        engine_names = resolve_engine_names(engines)
        # P6B：仅调用方未显式指定 engines（走默认集）时，按查询意图附加
        # 本机可达的免费垂直源（学术/代码/时效），一般查询保持 bing 不稀释。
        if not engines:
            engine_names = apply_intent_vertical(query, engine_names)
        if not engine_names:
            return {"status": "error", "error": "没有可用引擎（可能 Google 未配置且其余被禁）",
                    "results": []}
        col = self._collect(query, sub_queries, engine_names, max_results)
        merged = self._merge_rrf(col["hits"], query, max_results, sub_queries)
        health = col["health"]
        healthy = [n for n, s in health.items() if s.get("ok")]
        # P6.1 埋点支撑：各引擎延迟/原始条数（内部变量，不进入对外返回）
        latency: dict[str, float] = col.get("latency") or {}
        raw_items: dict[str, int] = col.get("raw_items_count") or {}
        # 多轮精化：仅当 ≥2 引擎成功且有真实低交叉时才触发（避免单引擎/降级态空转）
        refined = False
        cross_vals = list(merged["cross_stats"].values())
        low_cross = bool(cross_vals) and max(cross_vals) < 2
        if max_rounds > 1 and len(healthy) >= 2 and low_cross:
            ref_qs = rewriter.refine_queries(query, {
                "results": merged["results"], "cross_hits_stats": merged["cross_stats"],
                "max_rounds": max_rounds}, 1)
            if ref_qs:
                merged2 = self._collect(ref_qs[0], ref_qs, engine_names,
                                        max(max_results // 2, 3))
                if merged2["hits"]:
                    sub_queries = sub_queries + ref_qs
                    col["hits"] += merged2["hits"]
                    col["drops"] += merged2["drops"]
                    latency.update(merged2.get("latency") or {})
                    raw_items.update(merged2.get("raw_items_count") or {})
                    for n, s in merged2["health"].items():
                        if n not in health:
                            health[n] = s
                    merged = self._merge_rrf(col["hits"], query, max_results, sub_queries)
                    refined = True
        results = []
        for g in merged["results"]:
            results.append({
                "title": g["title"], "url": g["url"], "snippet": g["snippet"],
                "engine": g.get("primary_engine", ""),
                # 来源域名（供 GUI / 可信度信号 / 深度报告引用来源列表展示）
                "source": _host_of(g["url"]),
                "credible_score": g["credible_score"], "credible_level": g["credible_level"],
                "credible_signals": g["credible_signals"], "cross_hits": g["cross_hits"],
                "relevance": g["relevance"], "recency": g["recency"], "date": g.get("date") or "",
            })
        degraded = [n for n, s in health.items() if not s.get("ok")]
        # ---- P6.1 旁路埋点：完整链路事件（异常静默，绝不改变对外返回）----
        try:
            from . import telemetry
            per_engine: dict[str, Any] = {}
            for n in engine_names:
                st = health.get(n) or {}
                ok = bool(st.get("ok"))
                err = str(st.get("error") or "")
                per_engine[n] = {
                    "ok": ok,
                    "error": err,
                    "latency_ms": latency.get(n),
                    "raw_items": raw_items.get(n, 0),
                    "cooldown": bool(not ok and ("冷却" in err or "cooldown" in err.lower())),
                }
            top10: list[dict[str, Any]] = []
            for g in (merged.get("results") or [])[:10]:
                top10.append({
                    "url": g.get("url", ""),
                    "engine": g.get("primary_engine", ""),
                    "cross_hits": g.get("cross_hits", 0),
                    "credible_score": g.get("credible_score", 0),
                    "credible_level": g.get("credible_level", ""),
                    "relevance": g.get("relevance", 0),
                    "recency": g.get("recency", 0),
                    "rrf": round(float(g.get("rrf", 0) or 0), 4),
                    "final": round(float(g.get("final", 0) or 0), 4),
                })
            telemetry.write_event({
                "type": "search_event",
                "tool": "search_orchestrator",
                "query": query,
                "sub_queries": sub_queries,
                "engine_names": engine_names,
                "engines_used": healthy,
                "degraded": degraded,
                "per_engine": per_engine,
                "fused_top10": top10,
                "rerank_features": {
                    "weights": {"rrf": 0.50, "credible": 0.30,
                                "relevance": 0.15, "recency": 0.05},
                    "dimensions": ["rrf", "credible_score", "relevance",
                                   "recency", "final"],
                },
                "refined": refined,
                "total_hits": len(results),
                "found": len(results),
                "elapsed": round(time.time() - t0, 2),
            })
        except Exception:  # noqa: BLE001  埋点失败静默
            pass
        # ---- [V8-EXT-KNOW 2026-11-04] 外部知识刺激 → 熵（默认关闭，异常静默）----
        # 仅默认集调度且命中学术/代码垂直源时触发；开关 V8_EXTERNAL_ENTROPY_ENABLED
        # 与 V8_EXTERNAL_ENTROPY_TRIGGER_ON_SEARCH 均为 True 才写入，关闭则完全无副作用。
        try:
            from backend import config as _cfg
            if (getattr(_cfg, "V8_EXTERNAL_ENTROPY_ENABLED", False)
                    and getattr(_cfg, "V8_EXTERNAL_ENTROPY_TRIGGER_ON_SEARCH", False)
                    and getattr(_cfg, "V8_EXTERNAL_KNOWLEDGE_LOOP_ENABLED", False)):
                from backend.evolution import external_entropy_stimulus as _stim
                _stim.emit_from_search(
                    query=query,
                    engine_names=engine_names,
                    engines_used=[n for n, s in health.items() if s.get("ok")],
                    results=results)
        except Exception:  # noqa: BLE001  外部刺激旁路失败静默，绝不改变搜索返回
            pass
        return {
            "status": "ok",
            "query": query,
            "sub_queries": sub_queries,
            "engine_names": engine_names,
            "engines_used": [n for n, s in health.items() if s.get("ok")],
            "engines_healthy": health,
            "degraded": degraded,
            "dropped": col["drops"],
            "cross_hits_stats": merged["cross_stats"],
            "results": results,
            "total_hits": len(results),
            "found": len(results),
            "refined": refined,
            "elapsed": round(time.time() - t0, 2),
            "max_rounds": max_rounds,
        }
