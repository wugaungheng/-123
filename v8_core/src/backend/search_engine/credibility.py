"""搜索子系统——来源可信度核验。

按域名信誉 + 内容特征给每条结果打 credible_score（0-100 分），
并给出可解释 signals。跨引擎交叉命中数（cross_hits）由 orchestrator
统计后传入，作为客观可信信号参与打分。
"""

from __future__ import annotations


import urllib.parse
__all__ = ["compute_credibility"]

# 权威/官方域名允许清单加成（+15）
_AUTHORITY_HOSTS = {
    "wikipedia.org", "arxiv.org", "semanticscholar.org", "github.com",
    "stackoverflow.com", "developer.mozilla.org", "docs.python.org",
    "python.org", "who.int", "un.org", "oecd.org", "imf.org",
    "worldbank.org", "nature.com", "science.org", "ieee.org", "acm.org",
    "springer.com", "elsevier.com", "wiley.com",
}

# 新闻门户/CMS 域名加成（+10，实时资讯类适度加分）
_NEWS_HOSTS = {
    "reuters.com", "apnews.com", "bloomberg.com", "ft.com", "nytimes.com",
    "wsj.com", "bbc.com", "bbc.co.uk", "theguardian.com", "cnn.com",
    "xinhuanet.com", "news.cn", "people.com.cn", "gmw.cn", "chinadaily.com.cn",
    "cctv.com", "stdaily.com", "caixin.com", "yicai.com", "thepaper.cn",
    "huxiu.com", "36kr.com", "jiqizhixin.com",
}

# 政府/教育顶域按后缀加分
_GOV_EDU_SUFFIX = (".gov", ".gov.cn", ".edu", ".edu.cn", ".mil", ".gov.uk",
                   ".gov.au", ".gov.sg", ".ac.cn", ".ac.uk", ".edu.au")
# 权威顶域
_STRONG_TLDS = (".org", ".int", ".io", ".ai")

# SEO 农场/镜像/批量聚合特征词（命中降权）
_SEO_FARM_WORDS = [
    "seo", "content farm", "镜像", "采集站", "聚合站", "轮链", "站群",
    "sitemap", "keywe download",
]
# 低质/广告特征词
_LOW_QUALITY_WORDS = [
    "download free", "待售", "此域名", "domain for sale", "buy this domain",
    "advertisement", "sponsored",
]


def _host_of(url: str) -> str:
    try:
        h = (urllib.parse.urlparse(url).hostname or "").lower().rstrip(".")
        return h
    except Exception:  # noqa: BLE001
        return ""


def _tld_suffix(host: str) -> str:
    if not host:
        return ""
    for suf in _GOV_EDU_SUFFIX:
        if host.endswith(suf):
            return suf
    return ""


def compute_credibility(url: str, title: str = "", snippet: str = "",
                        cross_hits: int = 0) -> dict:
    """返回 {"score": 0-100, "signals": [..], "level": 高/中/低}。"""
    host = _host_of(url)
    score = 50.0
    signals: list[str] = []
    if host:
        base = host.rsplit(".", 2)
        reg = ".".join(base[-2:]) if len(base) >= 2 else host
        if _tld_suffix(host):
            score += 15
            signals.append(f"权威后缀 {_tld_suffix(host)}")
        elif reg in _AUTHORITY_HOSTS:
            score += 15
            signals.append("权威/官方域名")
        elif reg in _NEWS_HOSTS:
            score += 10
            signals.append("新闻门户")
        elif host.endswith(_STRONG_TLDS):
            score += 6
            signals.append("权威顶域")
    # 交叉命中（跨引擎/跨子查询独立命中数）——客观可信信号
    if cross_hits >= 3:
        score += 18
        signals.append(f"跨源交叉命中×{cross_hits}")
    elif cross_hits == 2:
        score += 10
        signals.append("跨源交叉命中×2")
    elif cross_hits == 1:
        score += 4
        signals.append("跨源命中×1")
    # 内容降权
    text = (title + " " + (snippet or "")).lower()
    for w in _SEO_FARM_WORDS:
        if w in text:
            score -= 25
            signals.append(f"SEO 农场特征[{w}]")
            break
    for w in _LOW_QUALITY_WORDS:
        if w in text:
            score -= 20
            signals.append(f"低质特征[{w}]")
            break
    score = max(0, min(100, round(score)))
    level = "高" if score >= 72 else ("中" if score >= 55 else "低")
    return {"score": score, "signals": signals, "level": level, "host": host}
