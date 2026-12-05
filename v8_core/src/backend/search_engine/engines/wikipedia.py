"""维基百科单引擎——OpenSearch API + REST summary（高可信、热词/概念命中极佳）。"""

from __future__ import annotations

import re

from .base import SearchEngine, _norm_item, get_session, get_proxy
__all__ = ["WikipediaEngine"]

_CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")


class WikipediaEngine(SearchEngine):
    name = "wikipedia"
    label = "Wikipedia"

    def search_items(self, query: str, max_results: int) -> list[dict]:
        lang = "zh" if _CHINESE_RE.search(query) else "en"
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        api = f"https://{lang}.wikipedia.org/w/api.php"
        params = {
            "action": "opensearch", "search": query, "limit": max_results,
            "format": "json", "namespace": 0, "redirects": "resolve",
        }
        resp = get_session().get(api, params=params, timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        data = resp.json()  # [query, [titles], [descs/blob], [urls]]
        titles = data[1] if len(data) > 1 else []
        descs = data[2] if len(data) > 2 else []
        urls = data[3] if len(data) > 3 else []
        items: list[dict] = []
        for t, d, u in zip(titles, descs, urls):
            items.append(_norm_item(t, u, d or "", "wikipedia-" + lang))
        # 若标题命中但无描述，用 extracts 增强 top1 摘要
        if items and not items[0]["snippet"]:
            try:
                eparams = {
                    "action": "query", "titles": titles[0], "prop": "extracts",
                    "exintro": "1", "explaintext": "1", "format": "json",
                    "redirects": "1",
                }
                eresp = get_session().get(api, params=eparams, timeout=self.timeout, proxies=proxies)
                edata = eresp.json()
                pages = ((edata.get("query") or {}).get("pages") or {})
                for page in pages.values():
                    if page.get("extract"):
                        items[0]["snippet"] = page["extract"][:300]
                        break
            except Exception:  # noqa: BLE001
                pass
        return items
