"""Google 单引擎——可插拔。需 config.SEARCH_GOOGLE_CSE_KEY + SEARCH_GOOGLE_CSE_CX。

无 Key 时 orchestrator 不会实例化本引擎（自动跳过），保证零 Key 也可用。
"""

from __future__ import annotations

from .base import SearchEngine, _norm_item, get_session
from ... import config as _cfg
__all__ = ["GoogleEngine"]


class GoogleEngine(SearchEngine):
    name = "google"
    label = "Google (CSE)"
    _API = "https://www.googleapis.com/customsearch/v1"

    @classmethod
    def available(cls) -> bool:
        return bool(getattr(_cfg, "SEARCH_GOOGLE_CSE_KEY", "") and
                    getattr(_cfg, "SEARCH_GOOGLE_CSE_CX", ""))

    def search_items(self, query: str, max_results: int) -> list[dict]:
        if not self.available():
            raise RuntimeError("未配置 SEARCH_GOOGLE_CSE_KEY/CX，Google 引擎不可用")
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        resp = get_session().get(
            self._API,
            params={"key": getattr(_cfg, "SEARCH_GOOGLE_CSE_KEY", ""),
                    "cx": getattr(_cfg, "SEARCH_GOOGLE_CSE_CX", ""),
                    "q": query, "num": min(max_results, 10)},
            timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        data = resp.json()
        items: list[dict] = []
        for it in (data.get("items") or []):
            title = (it.get("title") or "").strip()
            link = (it.get("link") or "").strip()
            snip = (it.get("snippet") or "").strip()
            if title and link:
                items.append(_norm_item(title, link, snip, "google-cse"))
        return items
