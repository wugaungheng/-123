"""Startpage 单引擎——Google 搜索结果中转代理（无 Key 时的近似 Google 兜底）。

POST https://www.startpage.com/sp/search，解析 .w-gl__result（宽松回退 .result）。
"""

from __future__ import annotations

from bs4 import BeautifulSoup

from .base import SearchEngine, _norm_item, build_headers, decode_text, get_session
__all__ = ["StartpageEngine"]


class StartpageEngine(SearchEngine):
    name = "startpage"
    label = "Startpage"
    _POST_URL = "https://www.startpage.com/sp/search"
    min_interval = 2.0  # 反爬敏感，稍微放宽容限

    def search_items(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = get_session().post(
            self._POST_URL, data={"query": query},
            headers=build_headers(), timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        soup = BeautifulSoup(decode_text(resp), "html.parser")
        items: list[dict] = []
        results = soup.select(".w-gl__result")
        if not results:
            results = soup.select(".result")
        for r in results:
            a = r.select_one("a.result__a") or r.select_one("h2 a") or r.select_one("a")
            href = (a.get("href") or "").strip() if a else ""
            if not a or not href or href.startswith("/"):
                continue
            title = a.get_text(" ", strip=True)
            snip = r.select_one(".result__snippet") or r.select_one("p")
            snippet = snip.get_text(" ", strip=True) if snip else ""
            items.append(_norm_item(title, href, snippet, "startpage"))
            if len(items) >= max_results:
                break
        return items
