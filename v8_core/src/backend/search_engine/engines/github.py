"""GitHub 仓库/代码源——GitHub Search API（仓库 / 代码 / README）。

- 仓库搜索: GET /search/repositories（公开，未认证限 10 req/min）
- 代码搜索: GET /search/code（需认证 token，见 config.GITHUB_TOKEN_ENV；未配置
  token 时自动降级回仓库搜索，并在 degrade_note 中如实提示，不影响整体搜索链路）
- README 抓取: GET /repos/{owner}/{repo}/readme（对 base64 解码后返回内容片段）

严格遵守 API rate limit：触发限流（403/429/502/503）时静默返回空/降级，
不阻塞整体、不抛异常。合规：仅搜公开仓库与代码，不碰私有/登录墙内容。
"""

from __future__ import annotations

import base64
import logging
import os
from typing import Any

from backend import config as _cfg   # 绝对导入：规避 search_engine 包部分初始化循环
from ..rewriter import classify_intent
from .base import SearchEngine, _norm_item, get_session
__all__ = ["GitHubEngine"]

logger = logging.getLogger("ire_agi.search.engines.github")

_GITHUB_SEARCH_REPO = "https://api.github.com/search/repositories"
_GITHUB_SEARCH_CODE = "https://api.github.com/search/code"
_ACCEPT_API = "application/vnd.github+json"
_ACCEPT_CODE = "application/vnd.github.text-match+json"


def _github_token() -> str:
    """从 config.GITHUB_TOKEN_ENV 指定的环境变量读取认证 token（无则空串）。"""
    env_name = getattr(_cfg, "GITHUB_TOKEN_ENV", "") or "GITHUB_TOKEN"
    return (os.environ.get(env_name) or "").strip()


def _rl_cfg(name: str, default):
    try:
        return getattr(_cfg, name, default)
    except Exception:  # noqa: BLE001
        return default


def _parse_rate_headers(resp) -> dict[str, Any]:
    """[V8-EXT-KNOW 2026-11-04 改造5] 解析 X-RateLimit-* / Retry-After（缺失为 None）。"""
    out: dict[str, Any] = {"rate_limit": None, "rate_remaining": None,
                           "rate_reset": None, "retry_after_s": None}
    try:
        h = getattr(resp, "headers", None) or {}
        for key, field in (("X-RateLimit-Limit", "rate_limit"),
                           ("X-RateLimit-Remaining", "rate_remaining"),
                           ("X-RateLimit-Reset", "rate_reset"),
                           ("Retry-After", "retry_after_s")):
            v = h.get(key)
            if v not in (None, ""):
                try:
                    out[field] = int(str(v).strip())
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    return out


def _backoff_seconds(attempt: int, hint_s: Any = None) -> float:
    base = float(_rl_cfg("GITHUB_BACKOFF_BASE_S", 3.0) or 3.0)
    cap = float(_rl_cfg("GITHUB_RETRY_MAX_WAIT_S", 20.0) or 20.0)
    wait = max(0.0, base * (2 ** max(0, attempt - 1)))
    try:
        if hint_s is not None and int(hint_s) > 0:
            wait = max(wait, float(int(hint_s)))
    except Exception:  # noqa: BLE001
        pass
    return min(wait, cap)


class GitHubEngine(SearchEngine):
    name = "github"
    label = "GitHub"
    min_interval = 6.0  # 无 token 的 search 端点限 10 req/min，留足余量

    def __init__(self, timeout: float = 0, proxy: str = ""):
        super().__init__(timeout=timeout, proxy=proxy)
        # 供 orchestrator 合并到 per-engine health（如实告知降级/未启用原因）
        self.degrade_note = ""
        # 深度检索开关与 token（真实读取 config / 环境变量，见验收）
        self.code_enabled = bool(getattr(_cfg, "GITHUB_SEARCH_CODE_ENABLED", True))
        self.token = _github_token()

    # ---- 私有辅助 ----
    def _proxies(self):
        return {"http": self.proxy, "https": self.proxy} if self.proxy else None

    def _get_with_backoff(self, url: str, headers: dict[str, str],
                          params: dict, tag: str):
        """[V8-EXT-KNOW 2026-11-04 改造5] 带限速感知与退避重试的 GET。

        · 读 X-RateLimit-* / Retry-After 并写日志（rate_remaining/reset 可见）；
        · 403/429 按 GITHUB_RETRY_MAX_ATTEMPTS 指数退避重试（单次等待受
          GITHUB_RETRY_MAX_WAIT_S 上限约束，不无界等待）；
        · 最终失败不静默：记录真实原因到日志与 self.degrade_note，返回 None
          由上层降级（保持原"不阻塞整体搜索链路"的契约）。
        · GITHUB_RATE_LIMIT_ENABLED=False 时完全退回旧的单次请求行为。
        """
        enabled = bool(_rl_cfg("GITHUB_RATE_LIMIT_ENABLED", True))
        try:
            attempts = max(1, min(2, int(_rl_cfg("GITHUB_RETRY_MAX_ATTEMPTS", 2) or 2))) \
                if enabled else 1
        except Exception:  # noqa: BLE001
            attempts = 1
        last_note = ""
        for attempt in range(1, attempts + 1):
            resp = get_session().get(url, headers=headers, params=params,
                                     timeout=self.timeout, proxies=self._proxies())
            rh = _parse_rate_headers(resp) if enabled else {}
            if enabled and (rh.get("rate_remaining") is not None
                            or rh.get("rate_reset") is not None):
                logger.info("GitHub %s 配额: remaining=%s reset=%s limit=%s",
                            tag, rh.get("rate_remaining"), rh.get("rate_reset"),
                            rh.get("rate_limit"))
            if resp.status_code in (403, 429) and attempt < attempts:
                wait = _backoff_seconds(attempt, rh.get("retry_after_s"))
                logger.warning("GitHub %s 触发限流(HTTP %s)，%.1fs 后重试(%d/%d)"
                               "（remaining=%s reset=%s）",
                               tag, resp.status_code, wait, attempt, attempts,
                               rh.get("rate_remaining"), rh.get("rate_reset"))
                try:
                    import time as _t
                    _t.sleep(wait)
                except Exception:  # noqa: BLE001
                    pass
                continue
            if resp.status_code in (403, 429, 502, 503):
                last_note = (f"{tag} 受限 HTTP {resp.status_code}"
                             f"（remaining={rh.get('rate_remaining')}"
                             f" reset={rh.get('rate_reset')} 尝试 {attempt}/{attempts}）")
                logger.warning("GitHub %s 受限(HTTP %s)，返回空；%s",
                               tag, resp.status_code, last_note)
                if not self.degrade_note:
                    self.degrade_note = last_note
                return None
            return resp
        if last_note and not self.degrade_note:
            self.degrade_note = last_note
        return None

    def _auth_headers(self, accept: str) -> dict[str, str]:
        h = {"Accept": accept}
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    # ---- 仓库搜索（公开，无需 token）----
    def _search_repos(self, query: str, max_results: int) -> list[dict]:
        resp = self._get_with_backoff(
            _GITHUB_SEARCH_REPO, self._auth_headers(_ACCEPT_API),
            {"q": query, "per_page": min(max_results, 10)}, "仓库搜索")
        if resp is None:
            return []
        resp.raise_for_status()
        data = resp.json()
        items: list[dict] = []
        for repo in (data.get("items") or []):
            name = (repo.get("full_name") or "").strip()
            url = (repo.get("html_url") or "").strip()
            desc = (repo.get("description") or "")[:300].strip()
            if name and url:
                items.append(_norm_item(name, url, desc, "github"))
        return items

    # ---- 代码搜索（需 token；失败/无命中由上层降级仓库搜索）----
    def _search_code(self, query: str, max_results: int) -> list[dict]:
        resp = self._get_with_backoff(
            _GITHUB_SEARCH_CODE, self._auth_headers(_ACCEPT_CODE),
            {"q": query, "per_page": min(max_results, 10)}, "代码搜索")
        if resp is None:
            # 限流/退避耗尽：如实降级（不静默），由 search_items 回退仓库搜索
            return []
        if resp.status_code in (401, 403, 422):
            logger.warning("GitHub Code Search 被拒(HTTP %s)：token 无效或无 code 搜索权限",
                           resp.status_code)
            raise PermissionError(f"code search 拒绝 HTTP {resp.status_code}")
        if resp.status_code in (429, 502, 503):
            return []
        resp.raise_for_status()
        data = resp.json()
        items: list[dict] = []
        for hit in (data.get("items") or []):
            name = (hit.get("name") or "").strip()
            repo = ((hit.get("repository") or {}).get("full_name") or "").strip()
            path = (hit.get("path") or "").strip()
            html = (hit.get("html_url") or "").strip()
            frags = [(tm.get("fragment") or "").replace("\n", " ")[:160]
                     for tm in (hit.get("text_matches") or [])][:2]
            if not name or not repo:
                continue
            title = f"{repo}:{path or name}"
            url = html or f"https://github.com/{repo}/blob/master/{path}"
            snippet = f"[Code] {name} ({repo})"
            if frags:
                snippet += " | " + " | ".join(frags)
            items.append(_norm_item(title, url, snippet, "github-code"))
        return items

    # ---- README 抓取：GET /repos/{owner}/{repo}/readme（base64 解码内容片段）----
    def fetch_readme(self, owner_repo: str, max_chars: int = 2000) -> dict[str, Any]:
        """返回 {"ok":bool,"url":str,"path":str,"content":str,"truncated":bool,"error":str}。"""
        path = (owner_repo or "").strip().strip("/")
        if not path or "/" not in path:
            return {"ok": False, "error": "需要 owner/repo 格式"}
        try:
            resp = self._get_with_backoff(
                f"https://api.github.com/repos/{path}/readme",
                self._auth_headers(_ACCEPT_API), {}, "README")
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"README 请求异常: {exc}"}
        if resp is None:
            return {"ok": False, "error": f"README 请求受限（{self.degrade_note or '限流/服务不可用'}）"}
        if resp.status_code == 404:
            return {"ok": False, "error": f"仓库 {path} 无 README 或不存在"}
        try:
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"README 解析失败: {exc}"}
        content = ""
        if data.get("encoding") == "base64" and data.get("content"):
            try:
                content = base64.b64decode(str(data["content"])).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                content = ""
        truncated = len(content) > max_chars
        return {"ok": True, "url": data.get("html_url", ""),
                "path": data.get("path", "README.md"),
                "content": content[:max_chars], "truncated": truncated,
                "license": ((data.get("license") or {}).get("spdx_id", "") or ""),
                "error": ""}

    # ---- 对外搜索入口：code 意图触发深度检索，无 token 降级仓库搜索 ----
    def search_items(self, query: str, max_results: int) -> list[dict]:
        intent = classify_intent(query)
        if intent == "code" and self.code_enabled:
            if not self.token:
                self.degrade_note = (
                    "未配置 GitHub token（环境变量 GITHUB_TOKEN），GitHub Code Search "
                    "无法使用，已降级为仓库搜索（Code Search 需认证 token）")
                logger.warning("GitHubEngine: %s", self.degrade_note)
                return self._search_repos(query, max_results)
            try:
                items = self._search_code(query, max_results)
                if items:
                    return items
                logger.info("GitHub Code Search 无命中，回退仓库搜索补充召回")
            except Exception as exc:  # noqa: BLE001
                self.degrade_note = f"GitHub Code Search 失败({exc})，已降级为仓库搜索"
                logger.warning("GitHubEngine: %s", self.degrade_note)
        return self._search_repos(query, max_results)
