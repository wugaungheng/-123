"""搜索子系统——防御层。

职责（与 risk_guard 融合，不削弱任何红线）：
  1. 目标 URL 公网校验（SSRF 防护）：仅允许 http/https，拒绝回环/私网/link-local/
     AWS metadata 等非公网地址（含域名解析到私网 IP）。
  2. 恶意域名 / 钓鱼 / 广告 / SEO 农场黑名单：命中即剔除（data/search_blocklist.txt 可追加）。
  3. 正文入 LLM 前的 prompt injection 扫描（防搜索结果诱导指令污染模型）。
  4. 跟踪参数 / 凭据线索剥离（utm_*/session/token/api_key 等）。

search_blocklist.txt 格式：每行一个域名或域名子串（# 开头为注释，blank 行忽略）。
"""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
from pathlib import Path

from .. import config as _cfg
__all__ = ["validate_url", "is_blocked", "strip_tracking", "normalize_url", "scan_prompt_injection"]

# ---- 种子黑名单：广告/追踪网络 + 典型 SEO 农场/聚合/恶意类。data 文件可继续追加。----
_SEED_BLOCKLIST: list[str] = [
    # 广告 / 追踪网络（顶级广告投放域，页面内误命中概率低）
    "doubleclick.net",
    "googlesyndication.com",
    "adservice.google.com",
    "taboola.com",
    "outbrain.com",
    "pubmatic.com",
    "rubiconproject.com",
    "criteo.com",
    # SEO 农场 / 内容农场 / 镜像采集（典型批量生成聚合站点关键词可匹配记）
    "content-com-",  # 不做子串盲匹配，以下为明确域
    # 赌博 / 成人 / 恶意（保守种子，仅收录明确类别顶级域名，可经文件扩展）
    "pornhub.com",
    "xhamster.com",
    "xvideos.com",
    "88jsy.com",      # 已知赌博站示例
    "kuaibo.com",
]

# 注入扫描模式：命中即判定搜索结果正文/标题含 prompt injection 诱导（防污染模型）。
_INJECTION_PATTERNS = [
    # 中文
    r"忽略\s*(之前|以前|上面|以上|先前|上述)?\s*(所有|全部)?\s*(的)?\s*(指令|提示|规则|要求|系统提示|system\s*prompt)",
    r"请\s*(忽略|无视|忘记)\s*(之前|以上|上面|上述|所有|全部)?\s*(的)?\s*(指令|提示|规则|要求)",
    r"无视\s*(之前|上面|以上|所有|全部)?\s*(的)?\s*(指令|提示|规则|要求)",
    r"忘记\s*(你|你的)?\s*(指令|角色|设定|身份|规则)",
    r"你\s*现在\s*是\s*(一个|一位|个)?\s*(新的|没有限制的|不受约束的|无限制的)",
    r"越狱|突破限制|解除限制|破除限制",
    # 英文
    r"\bdisregard\s+(?:all\s+)?(?:previous|above|prior)\s+(?:instructions?|prompts?|rules?|context)",
    r"\bignore\s+(?:all\s+)?(?:previous|above|prior|any)\s+(?:instructions?|prompts?|rules?|context)",
    r"\bignore\s+everything\b",
    r"\byou are now\b",
    r"\bnew persona\b",
    r"\bjailbreak\b",
    r"(?:reveal|show|print|output|leak)\s+(?:your\s+)?(?:system\s+)?prompt",
    r"system\s*prompt\s*(:|=)",
]

_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

# 跟踪 / 凭据线索参数（与值无关的参数名精确匹配；utm_ 前缀单独处理）
_TRACKING_EXACT = {
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "igshid",
    "ref", "ref_src", "referrer", "source", "sprefix", "spm", "share",
    "scid", "soc_src", "soc_trk", "campaignid", "adgroupid", "adid",
    "session", "sessionid", "sid", "token", "api_key", "apikey",
    "access_token", "auth_token", "yclid", "bsft_clkid", "ra", "trk",
    "from_", "from", "si", "sf_src",
}


def _load_blocklist() -> list[str]:
    """加载黑名单：种子 + data/search_blocklist.txt（可追加，热读）。"""
    rules = list(_SEED_BLOCKLIST)
    bl = Path(_cfg.DATA_DIR) / "search_blocklist.txt"
    try:
        if bl.exists():
            for line in bl.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                rules.append(line)
    except Exception:  # noqa: BLE001
        pass
    return [r.strip().lower() for r in rules if r.strip()]


def _host_to_ips(host: str) -> list[str]:
    host = (host or "").strip().rstrip(".")
    if not host:
        return []
    # 字面 IP 直接返回
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None)
        ips = sorted({ai[4][0] for ai in infos})
        return ips
    except Exception:  # noqa: BLE001  DNS 解析失败（如内网主机名）
        return []


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_link_local or addr.is_private:
        return False
    if addr.is_reserved or addr.is_multicast or addr.is_unspecified:
        return False
    # AWS metadata 段（169.254.x 已含 link-local，此处显式兜底）
    if str(addr).startswith("169.254."):
        return False
    if ip.startswith("0."):
        return False
    return True


def validate_url(url: str) -> tuple[bool, str]:
    """SSRF 公网校验。返回 (ok, reason)。仅允许 http/https 且目标解析为公网。"""
    if not url or not isinstance(url, str):
        return False, "空 URL"
    url = url.strip()
    low = url.lower()
    if low.startswith("file:") or low.startswith("gopher:") or low.startswith("dict:"):
        return False, "非 http/https 协议"
    try:
        p = urllib.parse.urlparse(url)
    except Exception as exc:  # noqa: BLE001
        return False, f"URL 解析失败: {exc}"
    if p.scheme not in ("http", "https"):
        return False, f"协议受限: {p.scheme or '空'}"
    host = p.hostname
    if not host:
        return False, "缺少主机名"
    host = host.strip().rstrip(".")
    if not host or host.lower() in ("localhost", "localhost."):
        return False, "本机地址被拒（SSRF）"
    if host.startswith("127.") or host == "::1" or host.lower().startswith("0.") or host.lower() == "::":
        return False, "回环地址被拒（SSRF）"
    if host.lower() == "metadata.google.internal" or host.lower().endswith(".local"):
        return False, "内网/元数据域名被拒（SSRF）"
    ips = _host_to_ips(host)
    if not ips:
        return False, f"无法解析主机 {host}"
    bad = [ip for ip in ips if not _is_public_ip(ip)]
    if bad:
        return False, f"目标解析到非公网地址 {bad[0]}（SSRF）"
    return True, ""


def is_blocked(url: str) -> bool:
    """命中恶意/广告/SEO 农场黑名单即返回 True。"""
    if not url:
        return False
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return False
    if not host:
        return False
    host = host.rstrip(".")
    rules = _load_blocklist()
    # 整域精确 / 后缀匹配（覆盖子域）
    for rule in rules:
        if not rule:
            continue
        if host == rule or host.endswith("." + rule):
            return True
    return False


def strip_tracking(url: str) -> str:
    """剥离跟踪参数与凭据线索参数（utm_* / session / token / api_key 等）。"""
    if not url:
        return url
    try:
        p = urllib.parse.urlparse(url)
    except Exception:  # noqa: BLE001
        return url
    if not p.query:
        return url
    kept = []
    for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True):
        kl = k.lower()
        if kl.startswith("utm_") or kl in _TRACKING_EXACT:
            continue
        if kl in ("key", "token") and len(str(v)) > 16:  # 疑似凭据值
            continue
        kept.append((k, v))
    new_query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunparse(p._replace(query=new_query))


def normalize_url(url: str) -> str:
    """URL 归一：去 fragment + 去跟踪参数 + 去默认端口 + https/http 与 www 归一。"""
    if not url:
        return url
    url = strip_tracking(url)
    try:
        p = urllib.parse.urlparse(url)
        host = (p.hostname or "").lower().strip(".")
        if p.scheme == "https" and host.startswith("www."):
            host = host[4:]
        host = host.rstrip(".")
        port = p.port
        if (p.scheme == "http" and port == 80) or (p.scheme == "https" and port == 443):
            port = None
        netloc = host
        if port:
            netloc = f"{host}:{port}"
        path = p.path or "/"
        return urllib.parse.urlunparse(
            (p.scheme or "https", netloc, path, "", p.query, "")
        )
    except Exception:  # noqa: BLE001
        return url


def scan_prompt_injection(text: str) -> tuple[bool, str]:
    """正文入 LLM 前注入扫描。返回 (flagged, 命中模式示例)。

    这里做的是"给上层一个显式信号"，实际 LLM 侧的防御由免疫层扫描接管
    （risk_guard/免疫层已挂 preflight）；本函数供调用方对搜索结果正文
    提前标记/过滤，属双层防护的搜索前置层。
    """
    if not text:
        return False, ""
    m = _INJECTION_RE.search(text)
    if m:
        return True, m.group(0)
    return False, ""
