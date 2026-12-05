"""PubMed E-utilities 学术源（无需 Key，官方限 3 req/s）。

两段式：esearch 拿 PMID -> esummary 拿标题/DOI/期刊；
严格限频（min_interval=1.0s），单接口失败由基类兜底不阻塞整体。
"""

from __future__ import annotations

from .base import SearchEngine, _norm_item, get_session
__all__ = ["PubMedEngine"]

_ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
_ESUMMARY = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"


class PubMedEngine(SearchEngine):
    name = "pubmed"
    label = "PubMed"
    min_interval = 1.0  # 官方 3 req/s，留余量

    def search_items(self, query: str, max_results: int) -> list[dict]:
        proxies = {"http": self.proxy, "https": self.proxy} if self.proxy else None
        s = get_session()
        limit = min(max_results, 8)
        resp = s.get(_ESEARCH, params={"db": "pubmed", "term": query,
                                       "retmode": "json", "retmax": limit},
                     timeout=self.timeout, proxies=proxies)
        resp.raise_for_status()
        ids = ((resp.json().get("esearchresult") or {}).get("idlist")) or []
        if not ids:
            return []
        sresp = s.get(_ESUMMARY, params={"db": "pubmed", "id": ",".join(ids),
                                         "retmode": "json"},
                      timeout=self.timeout, proxies=proxies)
        sresp.raise_for_status()
        data = (sresp.json().get("result") or {})
        items: list[dict] = []
        for uid in ids:
            rec = data.get(str(uid)) or {}
            title = (rec.get("title") or "").strip()
            if not title:
                continue
            url = f"https://pubmed.ncbi.nlm.nih.gov/{uid}/"
            # 摘要（abstract 可能为 list[{label,text}]）、期刊名作为 snippet
            abstract = ""
            try:
                abs_part = rec.get("abstract") or []
                abstract = " ".join(str(a.get("text", "") if isinstance(a, dict) else a)
                                    for a in abs_part)[:300]
            except Exception:  # noqa: BLE001
                abstract = ""
            journal = (rec.get("fulljournalname")
                       or rec.get("source") or "").strip()
            summary = (abstract or journal or "PubMed")
            items.append(_norm_item(title, url, summary, "pubmed"))
            if len(items) >= limit:
                break
        return items
