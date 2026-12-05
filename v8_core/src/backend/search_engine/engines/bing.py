"""Bing 单引擎——复用 V8 web.py 既有解析思路（li.b_algo + 宽松回退），自包含实现。"""

from __future__ import annotations

from bs4 import BeautifulSoup

from .base import SearchEngine, _norm_item, build_headers, decode_text, get_proxy, get_session
__all__ = ["BingEngine"]


class BingEngine(SearchEngine):
    name = "bing"
    label = "Bing"
    _SEARCH_URL = "https://www.bing.com/search"

    def _items_from_html(self, html: str, max_results: int) -> list[dict]:
        soup = BeautifulSoup(html, "html.parser")
        items: list[dict] = []
        for li in soup.select("li.b_algo"):
            a = li.select_one("h2 a")
            href = (a.get("href") or "").strip() if a else ""
            if not a or not href:
                continue
            title = a.get_text(" ", strip=True)
            cap = li.select_one(".b_caption p") or li.select_one("p")
            snippet = cap.get_text(" ", strip=True) if cap else ""
            items.append(_norm_item(title, href, snippet, "bing"))
            if len(items) >= max_results:
                break
        if not items:  # 宽松回退：任意 h2 a
            for h2 in soup.select("h2"):
                a = h2.select_one("a")
                href = (a.get("href") or "").strip() if a else ""
                if not a or not href:
                    continue
                items.append(_norm_item(h2.get_text(" ", strip=True), href, "", "bing"))
                if len(items) >= max_results:
                    break
        return items

    def search_items(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = get_session().get(
            self._SEARCH_URL, params={"q": query},
            headers=build_headers(), timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        return self._items_from_html(decode_text(resp), max_results)
