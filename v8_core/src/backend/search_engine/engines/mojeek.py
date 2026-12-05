"""Mojeek 单引擎——独立索引，对爬取较宽容。解析 .results-standard 下的 .result。"""

from __future__ import annotations

from bs4 import BeautifulSoup

from .base import SearchEngine, _norm_item, build_headers, decode_text, get_session
__all__ = ["MojeekEngine"]


class MojeekEngine(SearchEngine):
    name = "mojeek"
    label = "Mojeek"
    _SEARCH_URL = "https://www.mojeek.com/search"

    def search_items(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = get_session().get(
            self._SEARCH_URL, params={"q": query},
            headers=build_headers(), timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        soup = BeautifulSoup(decode_text(resp), "html.parser")
        items: list[dict] = []
        # 主结构 ul.results-standard > li.result；宽松回退任意 .results-standard li
        results = soup.select("ul.results-standard li")
        if not results:
            results = soup.select(".results-standard li")
        for li in results:
            a = li.select_one("a.title") or li.select_one("h2 a") or li.select_one("a")
            href = (a.get("href") or "").strip() if a else ""
            if not a or not href or href.startswith("#"):
                continue
            title = a.get_text(" ", strip=True)
            snip = li.select_one(".s") or li.select_one("p")
            snippet = snip.get_text(" ", strip=True) if snip else ""
            items.append(_norm_item(title, href, snippet, "mojeek"))
            if len(items) >= max_results:
                break
        return items
