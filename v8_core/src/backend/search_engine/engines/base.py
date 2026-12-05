"""搜索子系统——引擎基类与共享网络栈。

每个单引擎继承 SearchEngine 独立实现 search()，自带：
  - 独立超时 / User-Agent / 代理（读 config.SEARCH_PROXY，空则走环境变量）；
  - 限频（min_interval 时间窗，超频自动等待）；
  - 失败冷却（连续 COOLDOWN_THRESHOLD 次失败 -> 冷却 COOLDOWN_S，冷却期直接短路失败）。
单引擎只做"检索 + 结构化"，不做多引擎融合/防御（由 orchestrator/defense 负责）。
"""

from __future__ import annotations

import time
import urllib.parse
from typing import Any

import requests

from ... import config as _cfg
__all__ = ["build_headers", "decode_text", "get_proxy", "SearchEngine", "get_session"]

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def build_headers(accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8") -> dict[str, str]:
    return {
        "User-Agent": _DEFAULT_UA,
        "Accept-Language": accept_language,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }


def decode_text(resp: requests.Response) -> str:
    """按声明字符集解码，缺失/误判 latin-1 时用 apparent_encoding 兜底（防中文乱码）。"""
    enc = (resp.encoding or "").lower().replace("_", "-")
    if not enc or enc in ("iso-8859-1", "latin-1", "ascii", "us-ascii", "windows-1252"):
        try:
            resp.encoding = resp.apparent_encoding or "utf-8"
        except Exception:  # noqa: BLE001
            resp.encoding = "utf-8"
    return resp.text


def get_proxy() -> str:
    """返回代理配置：优先 config.SEARCH_PROXY，空则返回 ''（交由 requests 读环境变量）。"""
    return str(getattr(_cfg, "SEARCH_PROXY", "") or "").strip()


class SearchEngine:
    """单引擎基类。子类实现 search_items()，本基类统一做限频/冷却/超时/异常兜底。"""

    name: str = ""
    label: str = ""
    # 每个引擎独立的相邻请求最小间隔（秒），超频直接等待
    min_interval: float = 1.5
    # 连续失败触发冷却阈值
    cooldown_threshold: int = 4
    cooldown_s: float = 120.0

    def __init__(self, timeout: float = 0, proxy: str = ""):
        self.timeout = float(timeout or getattr(_cfg, "SEARCH_ENGINE_TIMEOUT", 12) or 12)
        self.proxy = proxy or get_proxy()
        self._last_call = 0.0
        self._fail_streak = 0
        # 冷却截止时间戳（0 = 未冷却）
        self.cooldown_until = 0.0

    # ---- 供 orchestrator 使用的状态接口 ----
    def is_cooldown(self) -> bool:
        return time.time() < self.cooldown_until

    def remaining_cooldown(self) -> float:
        return max(0.0, self.cooldown_until - time.time())

    def mark_failure(self) -> None:
        self._last_call = time.time()
        self._fail_streak += 1
        if self._fail_streak >= self.cooldown_threshold:
            self.cooldown_until = time.time() + self.cooldown_s

    def mark_success(self) -> None:
        self._last_call = time.time()
        self._fail_streak = 0

    def _throttle(self) -> None:
        wait = self.min_interval - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)

    # ---- 子类实现 ----
    def search_items(self, query: str, max_results: int) -> list[dict[str, Any]]:
        raise NotImplementedError

    # ---- 对外统一入口（限频/冷却/异常兜底） ----
    def search(self, query: str, max_results: int = 10) -> dict[str, Any]:
        """返回结构化结果。调用失败不抛异常，返回 {"items":[], "error": ...}。"""
        if self.is_cooldown():
            return {"items": [], "error": f"{self.label} 冷却中（{int(self.remaining_cooldown())}s）"}
        try:
            self._throttle()
            items = self.search_items(query, max_results)
            if not items:
                self.mark_failure()
                return {"items": [], "error": f"{self.label} 未解析到结果"}
            self.mark_success()
            return {"items": items, "error": ""}
        except Exception as exc:  # noqa: BLE001 单引擎故障不阻塞整体
            self.mark_failure()
            # 冷却条件达成时记录（由 orchestrator 汇总）
            return {"items": [], "error": f"{self.label} 请求失败: {exc}"}


def _norm_item(title: str, url: str, snippet: str, source: str) -> dict[str, Any]:
    return {
        "title": (title or "").strip(),
        "url": (url or "").strip(),
        "snippet": (snippet or "").strip(),
        "source": source or (urllib.parse.urlparse(url or "").netloc or ""),
    }


def get_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(build_headers())
    return s
