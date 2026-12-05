"""新闻 RSS 单引擎——feedparser 聚合多个免费新闻 RSS 源（时效结构化）。

2026-09-14 修复（P7 搜索修复）：
  1) 根因：bing-news `format=rss` 对本机无 cookie 请求返回 HTML 页（实测 HTTP 200
     content-type=text/html），feedparser 必然 0 条 —— 不再把它当成功主源，改为
     “识别 HTML 即失败、不阻塞”，google-news 与 bing-news 保留为“海外按词 RSS
     主轴（配置 SEARCH_PROXY 后可解锁）”。
  2) 新增无代理可直连的海外整站主题源（npr/techcrunch/the-verge/venturebeat-ai，
     2026-09-14 实测均 200 可解析、内容含英文与海外立场），抓全站后按查询关键词
     本地过滤，保证“最新 AI 新闻”类查询对题，不再一搜就掉进国内源。
  3) 国内兜底源升级：排序改为 oschina → solidot → sspai → ithome（质量/广告角度），
     全部支持本地关键词过滤；并剔除标题含促销/广告词（领券/秒杀/优惠…）的条目，
     缓解“垃圾广告”观感。
  4) 入口按词过滤兜底：所有主线/兜底源统一过 _match 过滤；海外强过滤（不过滤不出
h结果），国内兜底过滤后若空则取“泛化最新”并标注，保证常见查询有非空对题结果、
  不再空转降级 web_search。
  5) 代理接线点：_feed 读取 self.proxy（SearchEngine.__init__ 已注入
     config.SEARCH_PROXY）；SEARCH_PROXY 非空时走 urllib ProxyHandler，可解锁
     google-news/bing-news 等海外按词 RSS。
"""

from __future__ import annotations

import html
import re
import urllib.parse

import feedparser

from .base import SearchEngine, _norm_item
__all__ = ["NewsEngine"]


def _bing_news_rss(query: str) -> str:
    return "https://www.bing.com/news/search?%s&format=rss" % urllib.parse.urlencode({"q": query})


def _google_news_rss(query: str) -> str:
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode({"q": query})


# 国内科技媒体整站/频道列表页 HTML 兜底（P7 修复二：海外 RSS 不可达且国内 RSS 解析
# 为空时的最后一层保险）。article_hint 为文章链接路径的正则特征，用于过滤导航/首页链接，
# 保证“今日要闻/AI 新闻”类泛化词也能从真实文章页返回（标题+URL+来源+时间）。
_DOMESTIC_HTML_FALLBACKS = [
    ("ithome-列表页", "https://www.ithome.com/", r"/0/\d+/\d+\.htm"),
    ("solidot-列表页", "https://www.solidot.org/", r"story\?sid=\d+"),
    ("oschina-列表页", "https://www.oschina.net/news/", r"/news/\d+"),
]


class NewsEngine(SearchEngine):
    name = "news"
    label = "NewsRSS"
    min_interval = 2.0

    # 海外按词 RSS 主轴：服务端按 q 过滤，代理可达才真正生效（无代理超时/HTML 自动跳过）。
    # google-news 海外交互密、易超时，硬时限 5s 短路；bing-news 无 cookie 返回 HTML，10s 冲一次。
    _OVERSEAS_QUERY_FEEDS = [
        ("bing-news", _bing_news_rss, None),
        ("google-news", _google_news_rss, 5.0),
    ]

    # 海外整站主题源（无代理可直连、质量高、无广告）——抓全站后本地按关键词过滤。
    # 2026-09-14 实测全部 200 且 feedparser 正常解析。
    _OVERSEAS_SITE_FEEDS = [
        ("npr-news", "https://feeds.npr.org/1001/rss.xml"),
        ("techcrunch", "https://techcrunch.com/feed/"),
        ("the-verge", "https://www.theverge.com/rss/index.xml"),
        ("venturebeat-ai", "https://venturebeat.com/category/ai/feed/"),
    ]

    # 国内直连时效兜底源（不支持服务端按词过滤，本地 _match 过滤后兜底）。
    # 排序=质量/广告观感优先：oschina/solidot 干货多 → sspai → ithome（正文广告多、标题营销味，排最后）。
    _DOMESTIC_FALLBACK_FEEDS = [
        ("oschina-兜底", "https://www.oschina.net/news/rss"),
        ("solidot-兜底", "https://www.solidot.org/index.rss"),
        ("sspai-兜底", "https://sspai.com/feed"),
        ("ithome-兜底", "https://www.ithome.com/rss/"),
    ]

    # 新闻检索问句里的无信息量停用词（“最新/今日/新闻”等），过滤关键词时不参与匹配
    _QUERY_STOP_WORDS = (
        "最新", "今日", "今天", "昨天", "昨日", "本周", "本月", "新闻", "资讯", "要闻",
        "头条", "快讯", "热点", "时事", "消息", "动态", "进展", "国内", "国际", "全球",
        "有什么", "有哪些", "什么", "一下", "给我", "帮我", "请", "关于", "有关", "看看",
    )

    # 明显促销/广告词，命中标题即剔除（缓解“垃圾广告”观感）
    _AD_TITLE_RE = re.compile(
        r"(广告|推广|促销|优惠|秒杀|限时|领券|免费送|免费领|返现|福利|抽奖|砍价|"
        r"拼团|大促|直降|折上折|签到送|抽签|红包)"
    )

    def _feed(self, url: str, max_results: int, source_label: str,
              timeout: float | None = None) -> list[dict]:
        """抓取并解析单条 RSS。

        支持代理：self.proxy 非空时用 urllib ProxyHandler 构造 opener（SEARCH_PROXY
        接线点），否则直连。强制单源总时限（线程 + Future.result(timeout)），
        海外源超时/解析失败立即放弃，不拖慢整体。
        """
        import urllib.request
        from concurrent.futures import ThreadPoolExecutor
        tmo = float(timeout or self.timeout or 12)
        opener = None
        if self.proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
            )

        def _grab():
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                              "Accept": "application/rss+xml, application/xml, text/xml, */*"})
            if opener is not None:
                with opener.open(req, timeout=tmo) as resp:
                    return resp.read(), (resp.headers.get_content_charset() or "utf-8")
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                return resp.read(), (resp.headers.get_content_charset() or "utf-8")

        ex = ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_grab)
        try:
            raw, enc = fut.result(timeout=tmo)
        except Exception:  # noqa: BLE001  超时/失败：立即放弃，不等待僵尸线程（wait=False）
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        ex.shutdown(wait=False)
        try:
            body = raw.decode(enc, errors="ignore")
        except Exception:  # noqa: BLE001
            body = raw.decode("utf-8", errors="ignore")
        # 非 XML（如 bing 返回 HTML 反爬页）→ 直接判失败
        if not body.lstrip().startswith(("<rss", "<?xml", "<feed")):
            return []
        parsed = feedparser.parse(body)
        if getattr(parsed, "bozo", True) and not getattr(parsed, "entries", None):
            return []
        items: list[dict] = []
        for e in parsed.entries[:max_results]:
            title = (getattr(e, "title", "") or "").strip()
            link = (getattr(e, "link", "") or "").strip()
            if not title or not link:
                continue
            if self._AD_TITLE_RE.search(title):
                continue  # 剔除促销/广告标题
            summary = (getattr(e, "summary", "") or "")[:300].strip()
            dtype = getattr(e, "published_parsed", None) or getattr(e, "updated_parsed", None)
            date = ""
            if dtype:
                try:
                    import time as _t
                    date = _t.strftime("%Y-%m-%d", dtype)
                except Exception:  # noqa: BLE001
                    date = ""
            item = _norm_item(title, link, summary, source_label)
            item["date"] = date
            items.append(item)
        return items

    # P7 修复二：国内科技媒体整站/频道列表页 HTML 解析兜底。
    # 当海外 RSS 不可达、国内 RSS 兜底也解析为空时，直接抓列表页 <a> 结构提取真实文章
    # （标题+URL+来源+时间），保证“今日要闻/AI 新闻”类泛化词不空转。
    def _fetch_html_list(self, url: str, source_label: str, article_hint: str,
                         timeout: float = 8.0, max_items: int = 40) -> list[dict]:
        import urllib.request
        from concurrent.futures import ThreadPoolExecutor
        from urllib.parse import urljoin
        tmo = float(timeout or 8.0)
        opener = None
        if self.proxy:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
            )

        def _grab():
            req = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                              "Accept": "text/html,application/xhtml+xml,*/*"})
            if opener is not None:
                with opener.open(req, timeout=tmo) as resp:
                    return resp.read(), (resp.headers.get_content_charset() or "utf-8")
            with urllib.request.urlopen(req, timeout=tmo) as resp:
                return resp.read(), (resp.headers.get_content_charset() or "utf-8")

        ex = ThreadPoolExecutor(max_workers=1)
        fut = ex.submit(_grab)
        try:
            raw, enc = fut.result(timeout=tmo + 1.0)
        except Exception:  # noqa: BLE001
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        ex.shutdown(wait=False)
        try:
            body = raw.decode(enc, errors="ignore")
        except Exception:  # noqa: BLE001
            body = raw.decode("utf-8", errors="ignore")
        hint = re.compile(article_hint, re.I)
        items: list[dict] = []
        seen: set[str] = set()
        for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                             body, re.S | re.I):
            href = html.unescape(m.group(1)).strip()
            title = html.unescape(re.sub(r"<[^>]+>", "", m.group(2))).strip()
            title = re.sub(r"\s+", " ", title)
            if len(title) < 6 or not hint.search(href):
                continue
            if href.startswith("//"):
                href = "https:" + href
            elif href.startswith("/"):
                href = urljoin(url, href)
            if not href.lower().startswith(("http://", "https://")):
                continue
            if href in seen:
                continue
            if self._AD_TITLE_RE.search(title):
                continue
            seen.add(href)
            item = _norm_item(title, href, "", source_label)
            ctx = body[max(0, m.start() - 60):m.end() + 60]
            dm = re.search(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})", ctx)
            item["date"] = ("%s-%02d-%02d" % (dm.group(1), int(dm.group(2)),
                                              int(dm.group(3)))) if dm else ""
            items.append(item)
            if len(items) >= max_items:
                break
        return items

    # ------------------------------------------------------------------
    # 入口按词过滤：从查询提关键词，对 title/snippet 做不区分大小写子串匹配
    # 返回 (all_kws, en_kws)：
    #  - all_kws：英文词 + 拆 2 字滑窗的中文词（OR 匹配，供国内兜底源用）
    #  - en_kws ：仅英文词（供海外英文整站源用——纯中文查询对英文标题必然 0 命中，直接跳过）
    # ------------------------------------------------------------------
    @staticmethod
    def _keywords(query: str) -> tuple[list[str], list[str]]:
        s = (query or "").lower()
        kws = [w for w in re.findall(r"[a-z][a-z0-9+\-.]*", s) if len(w) >= 2]
        cn = re.sub(r"[^\u4e00-\u9fff]", "", s)
        for wd in NewsEngine._QUERY_STOP_WORDS:
            cn = cn.replace(wd, "")
        cn = cn.strip()
        cn_parts: list[str] = []
        if len(cn) >= 2:
            cn_parts.append(cn)
            if len(cn) >= 3:
                # 2 字滑窗：覆盖“苹果 发布”这类分散词，避免整串强过滤导致 0 召回
                cn_parts.extend(cn[i:i + 2] for i in range(len(cn) - 1))
        cn_parts = [p for p in cn_parts if len(p) >= 2 and p not in NewsEngine._QUERY_STOP_WORDS]
        return kws + cn_parts, kws

    @staticmethod
    def _match(item: dict, kws: list[str]) -> bool:
        if not kws:
            return True  # 无有效关键词 → 不强过滤（泛化时讯）
        hay = (item.get("title", "") + " " + item.get("snippet", "")).lower()
        return any(k in hay for k in kws)

    # ------------------------------------------------------------------
    # 主检索
    # ------------------------------------------------------------------
    def search_items(self, query: str, max_results: int) -> list[dict]:
        all_kws, en_kws = self._keywords(query)
        out: list[dict] = []
        seen: set = set()

        def _push(items: list[dict], fkws: list[str]) -> int:
            n = 0
            for it in items:
                url = it.get("url", "")
                if not url or url in seen:
                    continue
                seen.add(url)
                if fkws and not self._match(it, fkws):
                    continue
                out.append(it)
                n += 1
                if len(out) >= max_results:
                    break
            return n

        # 1) 海外按词 RSS（google/bing）——代理可达才命中；HTML/超时自动跳过
        for label, builder, tmo in self._OVERSEAS_QUERY_FEEDS:
            try:
                got = self._feed(builder(query), max_results, label, timeout=tmo)
                _push(got, all_kws)
                if len(out) >= max_results:
                    break
            except Exception:  # noqa: BLE001  单源失败不阻塞
                continue
        # 2) 海外整站主题源（无代理可直连）——只按英文词过滤（命中即对题）；
        #    纯中文查询（en_kws 为空）对英文标题必然 0 命中，直接跳过不浪费 4×10s
        if en_kws and len(out) < max_results:
            for label, src in self._OVERSEAS_SITE_FEEDS:
                try:
                    got = self._feed(src, max(max_results, 30), label, timeout=10.0)
                    _push(got, en_kws)
                    if len(out) >= max_results:
                        break
                except Exception:  # noqa: BLE001
                    continue
        # 3) 国内兜底源（中文/英文全词 OR 过滤；过滤后仍缺则取“泛化最新”保证不空转）
        if len(out) < max_results:
            for label, src in self._DOMESTIC_FALLBACK_FEEDS:
                try:
                    got = self._feed(src, max(max_results, 40), label, timeout=8.0)
                    # 先尝试强过滤命中
                    need = max_results - len(out)
                    hit = [it for it in got if self._match(it, all_kws)][:need]
                    _push(hit, all_kws)
                    if len(out) < max_results:
                        # 泛化补齐：取最新不过滤（已剔除广告），命中不足时保证非空、不空转
                        miss = max_results - len(out)
                        filler = [it for it in got if it.get("url") not in seen][:miss]
                        for it in filler:
                            if not it.get("url") or it["url"] in seen:
                                continue
                            seen.add(it["url"])
                            src_tag = f"{label}-泛化"
                            it["source"] = f"{it.get('source','')}/{src_tag}"
                            out.append(it)
                            if len(out) >= max_results:
                                break
                    if len(out) >= max_results:
                        break
                except Exception:  # noqa: BLE001
                    continue
        # 3.5) HTML 列表页兜底（P7 修复二）：海外 RSS 不可达且国内 RSS 解析为空时，
        #     直接解析国内科技媒体列表页 HTML，保证“今日要闻/AI 新闻”泛化词有真实新闻返回。
        if len(out) < max_results:
            for label, src, hint in _DOMESTIC_HTML_FALLBACKS:
                try:
                    got = self._fetch_html_list(src, label, hint, timeout=8.0)
                    if not got:
                        continue
                    need = max_results - len(out)
                    hit = [it for it in got if self._match(it, all_kws)][:need]
                    _push(hit, all_kws)
                    if len(out) < max_results:
                        miss = max_results - len(out)
                        filler = [it for it in got if it.get("url") not in seen][:miss]
                        for it in filler:
                            if not it.get("url") or it["url"] in seen:
                                continue
                            seen.add(it["url"])
                            it["source"] = f"{it.get('source','')}/{label}-泛化"
                            out.append(it)
                            if len(out) >= max_results:
                                break
                    if len(out) >= max_results:
                        break
                except Exception:  # noqa: BLE001
                    continue
        return out[:max_results]
