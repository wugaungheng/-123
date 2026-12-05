"""网络工具集：打开网址、联网搜索、网页正文抓取。"""

from __future__ import annotations

import datetime as _dt
import re
import time
import urllib.parse
import webbrowser
from typing import Any

import requests
from bs4 import BeautifulSoup

from .. import config
from .registry import BaseTool, ToolError
from .web_query import extract_search_query
__all__ = ["OpenUrlTool", "WebSearchTool", "WebFetchTool"]

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_SEARCH_URL = "https://www.bing.com/search"

# 陈旧阈值：时效类查询中，超过该天数的条目视为“较早”，沉底展示（不删除，保召回）
_STALE_DAYS = 120
# “最新/新闻”类强时效查询：超过该天数的旧文直接从展示列表剔除（而非沉底仍占位）。
# 2026-09 用户回归：问“最新的AI新闻”返回列表仍夹着 5 天前的聚合旧页，
# 观感是“给的是旧内容”；7 天内条目已能满足“最新资讯”诉求。
_NEWS_MAX_AGE_DAYS = 7
# 剔除旧文时保底展示条数，避免把结果裁空
_NEWS_MIN_KEEP = 4

_DATE_FULL_RE = re.compile(r"(\d{4})\s*[年/\-.]\s*(\d{1,2})\s*[月/\-.]\s*(\d{1,2})\s*[日号]?")
_DATE_MD_RE = re.compile(r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_DATE_URL_RE = re.compile(r"/(\d{4})/(\d{2})(\d{2})/")
# 词典/字词讲解类标题特征（“人工（汉语词汇）_百度百科”“结果 的解释-汉语国学”等）
_DICT_TITLE_RE = re.compile(
    r"(汉语词汇|汉语词语|词语解释|是什么意思|什么意思|怎么读|读音|发音|"
    r"多音词|词典|组词|近义词|反义词|的解释|字怎么|组成一个字|说文解字|拼音)"
)
_DICT_HOST_RE = re.compile(
    r"(hanyuguoxue|zdic\.net|guoxue|chengyu\.|hanzi|baike\.baidu\.com|"
    r"baike\.com|zhidao\.baidu\.com|cp\.baidu\.com|wannianli|rili\.)"
)


def _decode_response(resp: requests.Response) -> str:
    """按声明字符集解码，缺失/误判 latin-1 时用 apparent_encoding 兜底，防中文乱码。"""
    enc = (resp.encoding or "").lower().replace("_", "-")
    if not enc or enc in ("iso-8859-1", "latin-1", "ascii", "us-ascii", "windows-1252"):
        try:
            resp.encoding = resp.apparent_encoding or "utf-8"
        except Exception:  # noqa: BLE001
            resp.encoding = "utf-8"
    return resp.text


def _looks_garbled(text: str) -> bool:
    """粗检正文是否乱码/解码失败：替换符或经典乱码串密度过高即判定。"""
    if not text:
        return True
    bad = text.count("\ufffd") + text.count("锟斤拷") + text.count("鈥")
    return bad > 0 and bad / max(len(text), 1) > 0.002


def _extract_item_date(item: dict[str, str]) -> tuple[str, int]:
    """从结果的 snippet/title/url 中提取发布日期，返回 (原文日期串, 时间戳)。

    无法识别返回 ("", 0)。供时效类查询做“新近优先”排序与旧文沉底。
    """
    text = (item.get("snippet", "") + "\n" + item.get("title", "")).strip()
    url = item.get("url", "")
    now = _dt.datetime.now()
    m = _DATE_FULL_RE.search(text)
    if not m:
        m = _DATE_URL_RE.search(url)
        if m:
            try:
                d = _dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
                return f"{m.group(1)}年{m.group(2)}月{m.group(3)}日", int(_dt.datetime(d.year, d.month, d.day).timestamp())
            except Exception:  # noqa: BLE001
                pass
    if not m:
        m = _DATE_MD_RE.search(text)
        if m:
            try:
                month, day = int(m.group(1)), int(m.group(2))
                year = now.year
                d = _dt.date(year, month, day)
                if d > now.date():  # 未来日期视为去年（多为跨年内容）
                    d = _dt.date(year - 1, month, day)
                return f"{d.year}年{month}月{day}日", int(_dt.datetime(d.year, d.month, d.day).timestamp())
            except Exception:  # noqa: BLE001
                return "", 0
    if m:
        try:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
            d = _dt.date(year, month, day)
            return f"{year}年{month}月{day}日", int(_dt.datetime(d.year, d.month, d.day).timestamp())
        except Exception:  # noqa: BLE001
            return "", 0
    return "", 0


def _real_url(href: str) -> str:
    """还原搜索结果中的真实 URL（兼容 DDG 跳转链接与 Bing 直链）。"""
    if not href:
        return ""
    if href.startswith(("http://", "https://")):
        return href
    q = urllib.parse.urlparse(href)
    if q.path.startswith(("/l/", "/d/", "/search")):
        params = urllib.parse.parse_qs(q.query)
        for key in ("uddg", "u", "ru", "url"):
            if key in params and params[key]:
                return params[key][0]
    return href


class OpenUrlTool(BaseTool):
    """在系统默认浏览器中打开指定网址。"""

    name = "open_url"
    description = "在系统默认浏览器中打开指定网址（用户可立即看到网页）。"
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要打开的网址，如 https://www.example.com"},
        },
        "required": ["url"],
    }

    def run(self, url: str = "") -> Any:
        if not url:
            raise ToolError("缺少 url 参数")
        url = url.strip().strip("'\"")
        if not re.match(r"^https?://", url, re.IGNORECASE):
            url = "https://" + url
        # 浏览器弹窗总闸（2026-09-10 用户要求）：默认禁止任何"自动打开浏览器窗口"
        # 的行为，需 config.AUTO_OPEN_BROWSER_ENABLED=True 才放行（重启生效）。
        if not getattr(config, "AUTO_OPEN_BROWSER_ENABLED", False):
            raise ToolError(
                "浏览器自动弹窗已停用（config.AUTO_OPEN_BROWSER_ENABLED=False）："
                f"未打开 {url}。如需允许自动弹出浏览器，请把该开关改为 True 后重启程序。"
            )
        try:
            opened = webbrowser.open(url, new=2)
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"打开浏览器失败: {exc}") from exc
        if not opened:
            raise ToolError("浏览器打开失败，请检查默认浏览器设置")
        return {"url": url, "status": "opened"}


class WebSearchTool(BaseTool):
    """联网搜索网页，返回标题、摘要与链接列表。"""

    name = "web_search"
    description = "联网搜索网页，返回最多 10 条标题、摘要与链接。时效类查询（最新/今日/近期/新闻/趋势）会自动按发布日期新近优先排序。"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": (
                "搜索查询词。必须完整保留用户原句意图，禁止截断/改写为单一词汇"
                "（如只搜“人工”或“结果”）；歧义主题可加英文双引号精确匹配。"
                "示例：用户问“2026年人工智能最新发展趋势”时，query 传"
                "“2026年人工智能最新发展趋势”，不要拆成“人工智能”。"
            )},
        },
        "required": ["query"],
    }

    @staticmethod
    def _bing_items(html: str) -> list[dict[str, str]]:
        """解析 Bing 搜索结果（b_algo），带宽松回退（克隆 V7 _parse_bing 思路）。"""
        soup = BeautifulSoup(html, "html.parser")
        results: list[dict[str, str]] = []
        for node in soup.select("li.b_algo"):
            a = node.select_one("h2 a")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            link = _real_url(a.get("href", ""))
            snip = node.select_one(".b_caption p") or node.select_one("p")
            snippet = snip.get_text(" ", strip=True) if snip else ""
            if title and link:
                results.append({
                    "title": title,
                    "url": link,
                    "snippet": snippet,
                    "source": urllib.parse.urlparse(link).netloc or "",
                })
        if not results:  # 宽松回退：整页 h2 链接
            for a in soup.select("h2 a"):
                title = a.get_text(" ", strip=True)
                link = _real_url(a.get("href", ""))
                if title and link and "bing.com" not in link:
                    results.append({
                        "title": title,
                        "url": link,
                        "snippet": "",
                        "source": urllib.parse.urlparse(link).netloc or "",
                    })
        return results[:10]

    @staticmethod
    def _baidu_items(html: str) -> list[dict[str, str]]:
        """解析百度搜索结果（h3 标题 + 摘要），验证/限流页返回空（克隆 V7 _parse_baidu 思路）。"""
        if len(html) < 10000 or ("安全验证" in html and len(html) < 200000):
            return []
        soup = BeautifulSoup(html, "html.parser")
        results: list[dict[str, str]] = []
        for node in soup.select("div.result, div.c-container"):
            a = node.select_one("h3 a")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            link = _real_url(a.get("href", ""))
            if not title or not link or len(title) < 2:
                continue
            if "baidu.com" in link and ("/s?" in link or "/favicon" in link):
                continue
            snip = node.select_one(".content-right_8Zs40, .c-span-last, .c-abstract, span")
            snippet = snip.get_text(" ", strip=True) if snip else ""
            if len(snippet) > 200:
                snippet = snippet[:200]
            results.append({
                "title": title,
                "url": link,
                "snippet": snippet,
                "source": urllib.parse.urlparse(link).netloc or "",
            })
        if not results:  # 宽松回退
            for a in soup.select("h3 a"):
                title = a.get_text(" ", strip=True)
                link = _real_url(a.get("href", ""))
                if title and link and len(title) >= 3 and "baidu.com" not in link:
                    results.append({
                        "title": title,
                        "url": link,
                        "snippet": "",
                        "source": urllib.parse.urlparse(link).netloc or "",
                    })
        return results[:10]

    def run(self, query: str = "", timeout: int = 10, max_retries: int = 1) -> Any:
        """P3-3：统一超时重试 + 状态化返回 + 结果质量校验。

        成功 status='ok'；失败/空结果 status='error' + error 原因，
        存量键（query/results/found/engine/note/time_filtered/hidden_concept/detail）
        全部保留，上层按 status 或 results 均能正确消费。
        """
        if not query:
            raise ToolError("缺少 query 参数")
        timeout = min(max(int(timeout), 3), 30)
        max_retries = max(int(max_retries), 0)
        # 搜索词清洗（克隆 V7 _extract_search_query：动词切片+去请求语+去时间词）
        search_query = extract_search_query(query)
        if not search_query:
            search_query = query
        # 时效类查询（新闻/最新/今天等）自动限定近 30 天，避免返回陈旧内容
        time_filtered = bool(re.search(r"(新闻|最新|最近|今天|昨日|昨天|本周|本月|近期|今日)", query))
        params: dict[str, str] = {"q": search_query}
        if time_filtered:
            params["qft"] = "+filterui:age-lt-43200"
        engine = ""
        results: list[dict[str, str]] = []
        last_err = ""
        # ── Bing 主引擎（统一重试：max_retries 次退避重试，替代原单次静默失败） ──
        for attempt in range(max_retries + 1):
            try:
                resp = requests.get(_SEARCH_URL, params=params, headers=_HEADERS,
                                    timeout=timeout)
                if resp.status_code == 200:
                    items = self._bing_items(resp.text)
                    if items:
                        results, engine = items, "Bing"
                        break
                    last_err = "Bing 响应 200 但未解析出结果"
                else:
                    last_err = f"Bing 返回状态码 {resp.status_code}"
            except Exception as exc:  # noqa: BLE001 超时/网络异常
                last_err = f"Bing 请求失败: {exc}"
            if attempt < max_retries:
                time.sleep(0.5 * (attempt + 1))
        # ── Bing 失败/解析空，回退百度（克隆 V7：百度对中文整句易限流，仅作兜底） ──
        # 百度兜底总闸（2026-09-10 用户要求）：用户反馈"百度搜索数据好垃圾"，
        # 默认关闭（config.WEB_SEARCH_BAIDU_FALLBACK=False），只走 Bing。
        if not results and getattr(config, "WEB_SEARCH_BAIDU_FALLBACK", False):
            try:
                resp = requests.get(
                    "https://www.baidu.com/s",
                    params={"wd": search_query, "rn": 10},
                    headers=_HEADERS,
                    timeout=timeout,
                )
                if resp.status_code == 200:
                    items = self._baidu_items(resp.text)
                    if items:
                        results, engine = items, "百度"
                else:
                    last_err += f"；百度返回状态码 {resp.status_code}"
            except Exception as exc:  # noqa: BLE001
                last_err += f"；百度请求失败: {exc}"
        if not results:
            return {
                "query": query, "results": [], "found": False, "engine": engine,
                "time_filtered": time_filtered, "status": "error",
                "error": last_err or "WebSearchTool 未解析到有效结果",
                "note": "Bing 与百度均未解析到有效结果",
            }
        # 词典污染闸门：检索意图不是词典/释义，但引擎返回结果过半是词典/字词类词条
        # （如 query=“失败”被理解成字词检索，首页全是“失败(汉语词语)_百度百科”“失败 的解释-
        # 汉语国学”），直接判定检索意图未命中，禁止把整页词典内容贴给用户充数
        # （2026-09 GUI 回归教训：模型把“搜索失败，未找到AI趋势报告”整句当 query，
        # 搜出词典“失败”词条仍原样发出，用户看到“不经思考乱发内容”）。
        if len(results) >= 4 and not re.search(
                r"(词典|词义|释义|拼音|读音|词语|汉字|翻译|是什么意思|啥意思|什么意思|的解释|的意思)",
                search_query,
        ):
            _dict_hits = sum(
                1 for r in results
                if (_DICT_TITLE_RE.search(r.get("title", ""))
                    or _DICT_HOST_RE.search(r.get("url", "")))
            )
            if _dict_hits >= max(3, int(len(results) * 0.5)):
                return {
                    "query": query, "results": [], "found": False, "engine": engine,
                    "time_filtered": time_filtered, "status": "error",
                    "error": f"引擎返回 {_dict_hits}/{len(results)} 条为词典/字词类结果，"
                             "与当前检索意图不符，已停止输出，可换更明确的关键词重试",
                    "note": f"引擎返回 {_dict_hits}/{len(results)} 条为词典/字词类结果，"
                            "与当前检索意图不符，已停止输出，可换更明确的关键词重试",
                }
        # 结果质量校验：剔除空壳条目（标题或链接为空/乱码），全部为空则判失败并给出原因。
        clean: list[dict[str, str]] = []
        for r in results:
            title = str(r.get("title", "")).strip()
            url = str(r.get("url", "")).strip()
            if not title or not url or _looks_garbled(title):
                continue
            clean.append(r)
        dropped = len(results) - len(clean)
        results = clean
        if not results:
            return {
                "query": query, "results": [], "found": False, "engine": engine,
                "time_filtered": time_filtered, "status": "error",
                "error": "搜索解析结果全部为空壳（无标题/链接或乱码），已判失败"
                         + (f"，剔除 {dropped} 条无效项" if dropped else ""),
                "note": ("搜索解析结果全部为空壳（无标题/链接或乱码），已判失败"
                         + (f"，剔除 {dropped} 条无效项" if dropped else "")),
            }
        # 时效/新闻类查询：先主题裁剪（概念/词典/百科/教程类在主题相关结果足够时移出展示列表，
        # 对齐 V7 输出聚焦主题而非“沉底仍在 5-9 位占屏”），再按发布日期“新近优先”排序，
        # 旧文沉底——搜索结果“有时间观念”，首屏是近期内容而非旧报告。
        hidden_concept = 0
        if time_filtered:
            before = len(results)
            results = self._trim_off_topic(results)
            results = self._order_by_recency(results)
            # “最新/新闻”类强时效查询：超 7 天旧文直接移出展示列表（保底 >=4 条），
            # 解决“搜最新 AI 新闻仍夹 5 天前旧聚合页”的用户观感
            dropped_stale = self._drop_stale_news(results)
            if dropped_stale:
                results = dropped_stale
            hidden_concept = before - len(results)
        out: dict[str, Any] = {"query": query, "results": results, "found": True,
                               "engine": engine, "time_filtered": time_filtered,
                               "status": "ok"}
        if dropped:
            out["dropped_garbage"] = dropped
        if hidden_concept:
            out["hidden_concept"] = hidden_concept
        # 自动抓取前 1 条可访问结果正文（克隆 V7 _web_search_fast 正文预取），
        # 为后续总结提供真实上下文，避免 LLM 仅凭标题推断/编造
        detail = self._fetch_first_detail(results)
        if detail:
            out["detail"] = detail
        return out

    @staticmethod
    def _is_concept_item(item: dict[str, str]) -> bool:
        """判定是否为概念科普/百科/教程类条目（非新闻资讯）。

        命中条件：URL 落在知乎/博客园/CSDN/百度百科等科普社区，或标题带“什么是/一文/教程/百科/
        区别/指南/入门/科普”等概念解析特征。新闻门户与资讯站不算概念条目。
        """
        url = item.get("url", "")
        title = item.get("title", "")
        concept_hosts = (
            "zhuanlan.zhihu.com", "www.cnblogs.com", "blog.csdn.net",
            "baike.baidu.com", "zhihu.com", "www.zhihu.com",
        )
        if any(h in url for h in concept_hosts):
            return True
        # 词典/字词讲解类（“人工（汉语词汇）_百度百科”“结果 的解释-汉语国学”等）
        # 纯语言学内容对行业/趋势类检索是强噪音，直接归为概念条目。
        if _DICT_TITLE_RE.search(title) or _DICT_HOST_RE.search(url):
            return True
        concept_re = re.compile(
            r"(什么是|一文|教程|指南|终极|详解|百科|别再|傻傻|分不清|区别|搞懂|入门|科普|"
            r"从零|完全解读|一文讲清|一文讲清楚|终极指南)"
        )
        return bool(concept_re.search(title))

    @staticmethod
    def _order_by_recency(results: list[dict[str, str]]) -> list[dict[str, str]]:
        """时效类查询的“新近优先”排序：把带发布日期且不过旧的结果按时间倒序前置。

        三级稳定排序（不动原始相对顺序的索引，仅在层内重排）：
          层 0：有日期且距今 <= _STALE_DAYS 天 → 按日期倒序（最新在前）；
          层 1：无发布日期 → 保持引擎返回顺序（时间不明的放中段）；
          层 2：有日期但已超过 _STALE_DAYS 天 → 沉底（旧文不删但后置）。
        让“最新/新闻/趋势”类检索首屏看到的是真正新近内容，而不是旧报告占位。
        """
        now_ts = _dt.datetime.now().timestamp()
        day = 86400.0
        dated = []
        for item in results:
            date_str, ts = _extract_item_date(item)
            item["date"] = date_str
            item["date_ts"] = ts
            if ts:
                age_days = max(0.0, (now_ts - ts) / day)
                # 层 0：新近（<=阈值）→ 最前，按日期倒序；层 2：过旧 → 沉底
                level = 0 if age_days <= _STALE_DAYS else 2
                dated.append((level, -ts, item))
            else:
                dated.append((1, 0, item))  # 层 1：无日期，保持原序
        # 层 0 与层 2 内部按 -ts（较新在前）；层 1 内 key 相同保持原序
        dated.sort(key=lambda t: (t[0], t[1]))
        return [item for _, _, item in dated]

    @staticmethod
    def _drop_stale_news(results: list[dict[str, str]]) -> list[dict[str, str]]:
        """强时效查询的旧文剔除：移出超过 _NEWS_MAX_AGE_DAYS 天且带明确日期的条目。

        仅当移除后剩余条数 >= _NEWS_MIN_KEEP 时才执行（保底展示，避免裁空）；
        无日期条目无法判断新旧，一律保留。入参 items 需已带 date_ts（_order_by_recency 产物）。
        """
        now_ts = _dt.datetime.now().timestamp()
        day = 86400.0
        fresh = []
        old = []
        for item in results:
            ts = item.get("date_ts") or 0
            if ts and (now_ts - ts) / day > _NEWS_MAX_AGE_DAYS:
                old.append(item)
            else:
                fresh.append(item)
        if old and len(fresh) >= _NEWS_MIN_KEEP:
            return fresh
        return results

    @staticmethod
    def _trim_off_topic(results: list[dict[str, str]]) -> list[dict[str, str]]:
        """时效/新闻类查询的主题聚焦裁剪：概念科普/百科/教程类条目若占满列表后半段，
        在主题相关（新闻/资讯等）结果足够时直接移出展示列表（而非仅沉底仍占 5-9 位），
        对齐 V7 搜索输出“结果高度聚焦主题”的观感。

        保底策略：仅当主题相关结果 >= 3 条时才裁剪；否则保留原列表（交给 _order_news_first
        沉底处理），避免把搜索结果裁到空列表。裁剪不改变主题相关条目的原始相对顺序。
        """
        if len(results) <= 3:
            return results
        on_topic = [r for r in results if not WebSearchTool._is_concept_item(r)]
        if len(on_topic) >= 3:
            return on_topic
        return results

    @staticmethod
    def _order_news_first(results: list[dict[str, str]]) -> list[dict[str, str]]:
        """新闻域前置、概念/百科/教程沉底（稳定排序，不删除条目）。

        仅改变展示顺序：新闻门户/资讯站优先，普通站其次，标题带“什么是/一文/教程/百科”等
        概念特征或落在知乎/博客园/CSDN 的沉底，避免时效查询首屏被概念科普占满。
        """
        news_domains = (
            "qq.com", "163.com", "sina.com.cn", "sohu.com", "ifeng.com",
            "huanqiu.com", "chinanews.com.cn", "thepaper.cn", "xinhuanet.com",
            "people.com.cn", "cctv.com", "caixin.com", "yicai.com", "cnr.cn",
            "gmw.cn", "stdaily.com", "36kr.com", "jiqizhixin.com",
            "leiphone.com", "ithome.com", "ce.cn", "china.com.cn", "eastday.com",
        )
        concept_re = re.compile(
            r"(什么是|一文|教程|指南|终极|详解|百科|别再|傻傻|分不清|区别|搞懂|入门|科普|"
            r"从零|完全解读|一文讲清|一文讲清楚)"
        )
        concept_hosts = ("zhuanlan.zhihu.com", "www.cnblogs.com", "blog.csdn.net", "baike.baidu.com", "zhihu.com")

        def sort_key(item: dict[str, str]) -> tuple[int, int]:
            url = item.get("url", "")
            title = item.get("title", "")
            host = urllib.parse.urlparse(url).netloc.lower()
            if host.startswith("www."):
                host = host[4:]
            if any(host == d or host.endswith("." + d) for d in news_domains):
                return (0, 0)
            if concept_re.search(title) or any(h in url for h in concept_hosts):
                return (2, 1)
            return (1, 0)

        return sorted(results, key=sort_key)

    @staticmethod
    def _fetch_first_detail(results: list[dict[str, str]]) -> str:
        """抓取结果列表中第一条可访问链接的正文纯文本（超时 6s，失败静默跳过）。"""
        for item in results[:3]:
            url = item.get("url", "")
            if not url or url.startswith((
                "https://www.bing.com", "https://cn.bing.com",
                "https://www.baidu.com", "https://baike.baidu.com",
                "https://zhuanlan.zhihu.com", "https://www.cnblogs.com",
                "https://blog.csdn.net",
            )):
                continue
            try:
                resp = requests.get(url, headers=_HEADERS, timeout=6)
                if resp.status_code != 200:
                    continue
                html = _decode_response(resp)
                if _looks_garbled(html):
                    continue
                soup = BeautifulSoup(html, "html.parser")
                for tag in soup(["script", "style", "noscript", "nav", "footer", "header", "aside"]):
                    tag.decompose()
                paras = [
                    p.get_text(" ", strip=True)
                    for p in soup.find_all("p")
                    if len(p.get_text(" ", strip=True)) >= 10
                ]
                if paras:
                    content = "\n".join(paras[:15])
                    if not _looks_garbled(content):
                        return content[:2000]
                text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True)).strip()
                if len(text) >= 30 and not _looks_garbled(text):
                    return text[:1500]
            except Exception:  # noqa: BLE001 反爬/超时/解码失败均跳过
                continue
        return ""


class WebFetchTool(BaseTool):
    """抓取指定网页正文并提取纯文本。"""

    name = "web_fetch"
    description = "抓取指定网页的正文纯文本（UTF-8/智能编码识别，超时10秒，自动去除导航/脚本/广告，最多 3000 字符）。"
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": (
                "要抓取的网址，如 https://example.com/article。"
                "抓取前必须先核验该页标题/摘要与目标主题相关，"
                "词典/词条/概念解释类页面禁止抓取，顺延下一条。"
            )},
        },
        "required": ["url"],
    }

    def run(self, url: str = "", timeout: int = 10, max_retries: int = 2) -> Any:
        if not url:
            raise ToolError("缺少 url 参数")
        url = url.strip().strip("'\"")
        if not url.startswith(("http://", "https://")):
            raise ToolError("仅允许 http/https 协议")
        timeout = min(max(int(timeout), 3), 30)
        max_retries = max(int(max_retries), 0)

        def _fetch_requests() -> tuple[int, str]:
            """主通道：requests（带超时，编码智能识别）。非200也返回状态码。"""
            resp = requests.get(url, headers=_HEADERS, timeout=timeout)
            if resp.status_code != 200:
                return resp.status_code, ""
            return resp.status_code, _decode_response(resp)

        def _fetch_fallback() -> tuple[int, str]:
            """降级通道：urllib.request（带 UA 与超时），requests 通道失败时使用。"""
            import urllib.request
            req = urllib.request.Request(url, headers=_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                code = resp.getcode()
                body = resp.read().decode("utf-8", errors="replace")
            return code, body

        html: str | None = None
        last_err = ""
        # 重试 max_retries 次（含首次共 max_retries+1 次，默认 3 次尝试）
        for _attempt in range(max_retries + 1):
            for fetcher in (_fetch_requests, _fetch_fallback):
                try:
                    code, body = fetcher()
                except Exception as exc:  # noqa: BLE001
                    last_err = f"请求失败: {exc}"
                    continue
                if code != 200:
                    last_err = f"网页返回状态码 {code}"
                    continue
                html = body
                break
            if html is not None:
                break
            time.sleep(0.3 * (_attempt + 1))  # 重试间隙退避，降低被反爬限流概率
        if html is None:
            # 重试耗尽仍未拿到 200：返回显式错误结果而非抛异常
            return {"url": url, "title": "", "content": "",
                    "status": "error", "error": last_err or "多次抓取失败（请求异常/非200）"}
        if _looks_garbled(html):
            return {"url": url, "title": "", "content": "",
                    "status": "error", "error": "网页内容解码异常（乱码），请更换目标页面"}
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            tag.decompose()
        title = soup.title.get_text(strip=True) if soup.title else ""
        lines = [ln.strip() for ln in soup.get_text("\n", strip=True).splitlines() if ln.strip()]
        text = "\n".join(lines)
        if not text.strip():
            return {"url": url, "title": "", "content": "",
                    "status": "error", "error": "网页正文为空，未能提取有效内容"}
        if _looks_garbled(text):
            return {"url": url, "title": "", "content": "",
                    "status": "error", "error": "网页正文乱码，未能提取有效内容"}
        # 结果质量校验：无标题且正文过短（<20 字符）视为非正文页（登录墙/空白/跳转页）
        if not title and len(text.strip()) < 20:
            return {"url": url, "title": "", "content": "",
                    "status": "error",
                    "error": "网页正文过短（疑似登录墙/空白页/跳转页），无法提取有效内容"}
        if len(text) > 3000:
            text = text[:3000] + "\n……[内容过长已截断]"
        return {"url": url, "title": title, "content": text, "status": "ok"}
