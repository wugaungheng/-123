"""Crossref works API 学术源（无需 Key；Polite Pool 建议带 mailto）。

返回 DOI 文献元数据（标题/DOI/URL/出版商/年份），
对学术 / 英文论文类查询补充召回与交叉命中。无引用计数滥用、限频适中。
"""

from __future__ import annotations

from .base import SearchEngine, _norm_item, get_session
__all__ = ["CrossrefEngine"]

_CROSSREF = "https://api.crossref.org/works"


class CrossrefEngine(SearchEngine):
    name = "crossref"
    label = "Crossref"
    min_interval = 1.5

    def search_items(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        limit = min(max_results, 10)
        resp = get_session().get(
            _CROSSREF,
            params={"query": query, "rows": limit, "mailto": "dev@localhost"},
            timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        items = ((resp.json().get("message") or {}).get("items")) or []
        out: list[dict] = []
        for it in items:
            title = ""
            for t in (it.get("title") or []):
                if t and str(t).strip():
                    title = str(t).strip()
                    break
            url = (it.get("URL") or "").strip()
            if not url:
                doi = (it.get("DOI") or "").strip()
                url = f"https://doi.org/{doi}" if doi else ""
            if not title or not url:
                continue
            pub = (it.get("publisher") or "").strip()
            year = ""
            try:
                issued = ((it.get("issued") or {}).get("date-parts")) or []
                if issued and issued[0]:
                    year = str(issued[0][0])
            except Exception:  # noqa: BLE001
                year = ""
            snippet = " ".join(x for x in (pub, year) if x).strip()
            out.append(_norm_item(title, url, snippet, "crossref"))
            if len(out) >= limit:
                break
        return out
