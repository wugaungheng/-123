"""Hugging Face Hub 开放源——官方公开 REST API（无需 Key）。

检索公开的模型 / 数据集 / Spaces：
- GET /api/models?search=&limit=           （公开模型）
- GET /api/datasets?search=&limit=         （公开数据集）
- GET /api/spaces?search=&limit=           （公开 Spaces）
仅命中公开仓库；不涉及私有仓库、付费墙或登录墙内容。限频适中，尊重 Hub 公开 rate limit。
"""

from __future__ import annotations

import logging

from .base import SearchEngine, _norm_item, get_session
__all__ = ["HuggingFaceEngine"]

logger = logging.getLogger("ire_agi.search.engines.huggingface")

_HF_API = "https://huggingface.co/api"


class HuggingFaceEngine(SearchEngine):
    name = "huggingface"
    label = "HuggingFace"
    min_interval = 1.5

    def _proxies(self):
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _category_items(self, category: str, query: str, max_results: int) -> list[dict]:
        """category: models | datasets | spaces。返回公开仓库条目。"""
        resp = get_session().get(
            f"{_HF_API}/{category}",
            params={"search": query, "limit": min(max_results, 8)},
            timeout=self.timeout, proxies=self._proxies())
        resp.raise_for_status()
        out: list[dict] = []
        for obj in resp.json() or []:
            rid = str(obj.get("id") or obj.get("modelId") or "").strip()
            if not rid:
                continue
            url = f"https://huggingface.co/{rid}"
            bit = [category]
            for k in ("downloads", "likes", "lastModified"):
                v = obj.get(k)
                if v is not None:
                    bit.append(f"{k}={v}")
            out.append(_norm_item(rid, url, " ".join(bit), "huggingface"))
        return out

    def search_items(self, query: str, max_results: int) -> list[dict]:
        out: list[dict] = []
        for cat in ("models", "datasets", "spaces"):
            try:
                out.extend(self._category_items(cat, query, max_results))
            except Exception as exc:  # noqa: BLE001 单类失败仅降级，不断整体
                logger.warning("HuggingFace %s 检索失败（降级）: %s", cat, exc)
        # 去重
        seen, dedup = set(), []
        for it in out:
            key = (it.get("url") or "").strip().lower()
            if key and key not in seen:
                seen.add(key)
                dedup.append(it)
        return dedup
