"""DuckDuckGo 单引擎——优先 duckduckgo-search 库；库不可用/失败时自实现 html POST 兜底。"""

from __future__ import annotations

from bs4 import BeautifulSoup

from .base import SearchEngine, _norm_item, build_headers, get_session
__all__ = ["DDGEngine"]

try:
    from duckduckgo_search import DDGS
    _HAS_DDGS = True
except Exception:  # noqa: BLE001
    _HAS_DDGS = False

_HTML_POST_URL = "https://html.duckduckgo.com/html/"


class DDGEngine(SearchEngine):
    name = "ddg"
    label = "DuckDuckGo"

    def _from_lib(self, query: str, max_results: int) -> list[dict] | None:
        if not _HAS_DDGS:
            return None
        try:
            results = []
            with DDGS(timeout=self.timeout) as ddg:
                for row in ddg.text(query, max_results=max_results):
                    title = (row.get("title") or "").strip()
                    href = (row.get("href") or "").strip()
                    body = (row.get("body") or "").strip()
                    if title and href:
                        results.append(_norm_item(title, href, body, "duckduckgo"))
            return results
        except Exception:  # noqa: BLE001  库本身需连 duckduckgo.com，失败走 POST 兜底
            return None

    def _from_post(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = get_session().post(
            _HTML_POST_URL, data={"q": query},
            headers=build_headers(), timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        soup = BeautifulSoup(decode_text(resp), "html.parser")
        items: list[dict] = []
        for r in soup.select(".result"):
            a = r.select_one(".result__a")
            href = (a.get("href") or "").strip() if a else ""
            if not a or not href:
                continue
            snip = r.select_one(".result__snippet")
            snippet = snip.get_text(" ", strip=True) if snip else ""
            items.append(_norm_item(a.get_text(" ", strip=True), href, snippet, "duckduckgo"))
            if len(items) >= max_results:
                break
        return items

    def search_items(self, query: str, max_results: int) -> list[dict]:
        try:
            items = self._from_lib(query, max_results)
            if items:
                return items
        except Exception:  # noqa: BLE001
            pass
        return self._from_post(query, max_results)
