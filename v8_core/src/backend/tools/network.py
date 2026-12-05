"""网络请求工具：执行受控的 HTTP GET 请求。

P3-3 外部知识加固（2026-09-13）：
- 统一超时重试：timeout 收敛到 [1, 30] 秒，失败按 max_retries 次重试（退避），
  与 web.py 的 WebFetchTool 策略对齐，避免高失败率的单次裸请求；
- 编码智能识别：复用 web.py `_decode_response`（apparent_encoding 兜底），
  修复响应无 charset 声明时 resp.text 按 latin-1 解码产生的中文乱码；
- 状态化返回：成功 status='ok'，失败 status='error' + error 原因，
  遵循「存量字段保留 + 新增字段累加」协议，失败不抛异常；
- 结果质量校验：非 200 / 空内容 / 乱码正文一律判定失败并给出明确原因。

P4-2 网络默认值（2026-10-18，工具健康检查与熔断机制）：
- DNS：使用系统 resolver（requests 不暴露 DNS 超时），由整体超时与
  健康检查 `_network_probe`（socket.getaddrinfo，3s）兜底；
- 代理：trust_env=True + proxies=None，默认读取环境变量
  HTTP_PROXY / HTTPS_PROXY / NO_PROXY（requests 标准行为）；
- 超时：连接/握手 5s 与读取 30s（用户参数）分离，避免长内容被连接超时误杀。
"""

from __future__ import annotations

import time
from typing import Any

import requests

from .registry import BaseTool, ToolError
from .web import _decode_response, _looks_garbled
__all__ = ["NetworkRequestTool"]

_HEADERS = {
    "User-Agent": "IRE-AGI-V8/1.0 (compatible; network_request)",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# P4-2：网络默认值（秒）。DNS 探测超时见 call_wrapper._network_probe（3s）。
_CONNECT_TIMEOUT = 5     # 连接 / TLS 握手超时（与读取分离，读长内容不被误杀）
_DNS_PROBE_TIMEOUT = 3   # DNS 解析探测超时（健康检查用）


class NetworkRequestTool(BaseTool):
    """发送 HTTP GET 请求获取文本内容。"""

    name = "network_request"
    description = "发送 HTTP GET 请求，返回状态码与文本内容（最多 2000 字符）。"
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要访问的 URL，如 https://example.com"},
            "timeout": {"type": "integer", "description": "单次请求超时秒数，默认 10（1~30）"},
            "max_retries": {"type": "integer", "description": "失败重试次数，默认 2（含首次共 3 次尝试）"},
        },
        "required": ["url"],
    }

    def run(self, url: str = "", timeout: int = 10, max_retries: int = 2) -> Any:
        if not url:
            raise ToolError("缺少 url 参数")
        url = str(url).strip().strip("'\"")
        if not url.startswith(("http://", "https://")):
            raise ToolError("仅允许 http/https 协议")
        timeout = min(max(int(timeout), 1), 30)
        max_retries = max(int(max_retries), 0)

        last_err = ""
        for attempt in range(max_retries + 1):
            try:
                # [P0-2 2026-11-06] trust_env 是 Session 构造/属性参数，不能作为
                # requests.get(...) 关键字传入（会抛 Session.request() got an
                # unexpected keyword argument 'trust_env'）。改为显式构造 Session
                # 并设置 session.trust_env = True，等价保留「读取环境代理」语义。
                _sess = requests.Session()
                _sess.trust_env = True   # 读取 HTTP(S)_PROXY / NO_PROXY 环境代理
                resp = _sess.get(
                    url,
                    timeout=(_CONNECT_TIMEOUT, timeout),  # (连接/握手, 读取)
                    headers=_HEADERS,
                    allow_redirects=True,
                )
            except requests.RequestException as exc:
                last_err = f"请求失败: {exc}"
                if attempt < max_retries:
                    time.sleep(0.4 * (attempt + 1))  # 退避：0.4s / 0.8s ...
                    continue
                return {"url": url, "status_code": 0, "content_type": "",
                        "content": "", "status": "error",
                        "error": f"{last_err}（已重试 {max_retries} 次）"}
            if resp.status_code != 200:
                last_err = f"网页返回状态码 {resp.status_code}"
                if attempt < max_retries:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                return {"url": url, "status_code": resp.status_code,
                        "content_type": (getattr(resp, "headers", None) or {}).get("content-type", ""),
                        "content": "", "status": "error", "error": last_err}
            try:
                text = _decode_response(resp)
            except Exception as exc:  # noqa: BLE001
                return {"url": url, "status_code": resp.status_code,
                        "content_type": (getattr(resp, "headers", None) or {}).get("content-type", ""),
                        "content": "", "status": "error",
                        "error": f"响应解码失败: {exc}"}
            if not text or not text.strip():
                return {"url": url, "status_code": resp.status_code,
                        "content_type": (getattr(resp, "headers", None) or {}).get("content-type", ""),
                        "content": "", "status": "error",
                        "error": "响应内容为空，未能获取有效文本"}
            if _looks_garbled(text):
                return {"url": url, "status_code": resp.status_code,
                        "content_type": (getattr(resp, "headers", None) or {}).get("content-type", ""),
                        "content": "", "status": "error",
                        "error": "响应内容解码异常（乱码），请更换目标页面"}
            return {
                "url": url,
                "status_code": resp.status_code,
                "content_type": (getattr(resp, "headers", None) or {}).get("content-type", ""),
                "content": text[:2000],
                "status": "ok",
            }
        return {"url": url, "status_code": 0, "content_type": "",
                "content": "", "status": "error", "error": last_err or "请求失败"}
