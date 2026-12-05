"""学术源单引擎——arXiv API (ATOM) + Semantic Scholar Graph（免费公开 REST，无 Key）。

修复记录（2026-09-14 增量）：
- arXiv：默认启用；改用 https 端点 + 显式 User-Agent，search_query 双引号包裹
  query 提升检索精度；出口网关 5xx 时幂等重试一次（GET 无副作用）。
- S2：无 Key 走公开 Graph endpoint（100 req/5min），显式 User-Agent 规避默认 UA 403；
  openAccessPdf 字段用于论文 PDF（download 工具可消费 pdf_url）。
- 修复此前 _arxiv 被二次调用造成重复请求、S2 失败被静默吞掉的问题：
  两源分别 try/except、各自打日志，单源失败仅降级不断整体；结果按标题去重。

合规：仅查询公开元数据与开放全文链接，不碰付费墙/登录墙内容。
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET

from backend import config as _cfg   # 绝对导入：规避 search_engine 包部分初始化循环
from .base import SearchEngine, _norm_item, get_session
__all__ = ["AcademicEngine"]

logger = logging.getLogger("ire_agi.search.engines.academic")

_ARXIV_NS = {"a": "http://www.w3.org/2005/Atom"}
_ARXIV_API = "https://export.arxiv.org/api/query"   # https，避免 http 降级/SNI 问题
_S2_API = "https://api.semanticscholar.org/graph/v1/paper/search"
_ARXIV_UA = "ire-agi-search/1.0 (academic; arXiv API)"


def _pdf_from_arxiv_abs(abs_url: str) -> str:
    """arXiv abs URL -> PDF URL（download 工具据此落盘）。"""
    u = (abs_url or "").strip()
    return u.replace("/abs/", "/pdf/") if "/abs/" in u else ""


class AcademicEngine(SearchEngine):
    name = "academic"
    label = "Academic(arXiv/S2)"
    min_interval = 3.0  # 尊重学术 API 速率限制

    def __init__(self, timeout: float = 0, proxy: str = ""):
        super().__init__(timeout=timeout, proxy=proxy)
        # 真实读取 config 开关（验收 grep）
        self.enable_arxiv = bool(getattr(_cfg, "ACADEMIC_ENABLE_ARXIV", True))
        self.enable_s2 = bool(getattr(_cfg, "ACADEMIC_ENABLE_S2", True))

    def _proxies(self):
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _arxiv(self, query: str, max_results: int) -> list[dict]:
        sq = (query or "").strip()
        # [V8-EXT-KNOW 2026-11-04] arXiv 检索式只接受拉丁字符，中文词会导致 0 命中：
        # 先剥离 CJK 与全角标点，只保留英文/arXiv 字段词；剥离后为空则跳过本源，
        # 不再发出必然空结果的请求（英文 query 行为不变）。
        sq = re.sub(r"[\u3400-\u9fff\u3000-\u303f\uff01-\uff60]+", " ", sq)
        # 用户 query 里的 "arxiv"/"arxiv.org" 是来源限定词而非检索词，留在短语里
        # 会把整句变成 arXiv 全字段精确匹配而 0 命中：此处剔除。
        sq = re.sub(r"\barxiv(?:\.org)?\b", " ", sq, flags=re.I)
        sq = re.sub(r"\s+", " ", sq).strip()
        if not sq:
            logger.info("arXiv 查询剥离中文后为空，跳过 arXiv 源（避免无效请求）")
            return []
        # 已带 arxiv 前缀字段（all:/ti:/au:/abs:/cat:）则直接用，否则加引号精确匹配
        head = sq[:5].lower()
        if not any(head.startswith(p) for p in ("all:", "ti:", "au:", "abs:", "cat:")):
            sq = f'"{sq}"'
        hdrs = {"User-Agent": _ARXIV_UA}
        params = {"search_query": sq, "start": 0, "max_results": min(max_results, 6)}
        to = min(float(self.timeout) + 8, 30)

        def _get():
            return get_session().get(_ARXIV_API, headers=hdrs, params=params,
                                     timeout=to, proxies=self._proxies())

        resp = _get()
        if resp.status_code >= 500:  # arXiv 网关偶发 5xx：幂等 GET 重试一次
            resp = _get()
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        items: list[dict] = []
        for entry in root.findall("a:entry", _ARXIV_NS):
            title = (entry.findtext("a:title", default="", namespaces=_ARXIV_NS) or "").strip()
            link = entry.find("a:id", _ARXIV_NS)
            url = link.text.strip() if link is not None else ""
            summary = (entry.findtext("a:summary", default="", namespaces=_ARXIV_NS) or "").strip()
            if title and url:
                it = _norm_item(title.replace("\n", " "), url,
                                summary[:300].replace("\n", " "), "arxiv")
                it["pdf_url"] = _pdf_from_arxiv_abs(url)      # 供 download 消费
                it["downloadable"] = bool(it["pdf_url"])
                items.append(it)
        return items

    def _s2(self, query: str, max_results: int) -> list[dict]:
        resp = get_session().get(
            _S2_API,
            headers={"User-Agent": "ire-agi-search/1.0 (academic; S2 Graph API)"},
            params={"query": query, "limit": min(max_results, 8),
                    "fields": "title,url,abstract,openAccessPdf"},
            timeout=self.timeout, proxies=self._proxies())
        if resp.status_code == 429:   # 限频 100 req/5min：本片降级，不抛异常
            logger.warning("Semantic Scholar 限频(429)，本片降级返回空")
            return []
        resp.raise_for_status()
        data = resp.json()
        items: list[dict] = []
        for p in (data.get("data") or []):
            title = (p.get("title") or "").strip()
            url = (p.get("url") or "").strip()
            if not url:
                continue
            it = _norm_item(title, url, (p.get("abstract") or "")[:300], "semanticscholar")
            oap = p.get("openAccessPdf") or {}
            pdf = (oap.get("url") or "") if isinstance(oap, dict) else ""
            it["pdf_url"] = pdf
            it["downloadable"] = bool(pdf)
            items.append(it)
        return items

    def search_items(self, query: str, max_results: int) -> list[dict]:
        out: list[dict] = []
        sources = [("_arxiv", self._arxiv, self.enable_arxiv),
                   ("_s2", self._s2, self.enable_s2)]
        for name, fn, enabled in sources:
            if not enabled:
                logger.info("学术源 %s 已由配置关闭（ACADEMIC_ENABLE_*），跳过", name)
                continue
            try:
                out.extend(fn(query, max_results))
            except Exception as exc:  # noqa: BLE001 单源失败仅降级，不断整体
                logger.warning("学术源 %s 失败（降级，不影响整体）: %s", name, exc)
        # 按标题去重（arxiv 与 S2 可能命中同一论文）
        seen, dedup = set(), []
        for it in out:
            key = (it.get("title") or "").strip().lower()
            if key and key not in seen:
                seen.add(key)
                dedup.append(it)
        return dedup
