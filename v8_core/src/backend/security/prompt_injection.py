"""反嵌入式提示检测器（prompt injection scanner）。

scan_text(text, source) 返回：
    {"flagged": bool, "risk_level": 0-3, "patterns": [..], "families": [..], "reason": str}

source 取值：user_input / external_content / tool_result。
- user_input        用户直连（GUI/API）：需强命中才拦截，防误伤正常对话；
- external_content / tool_result（注入的外部资料、工具返回内容）：
    阈值从严 —— 命中任一模式即拦截（strict_sources 由配置控制）。

覆盖模式族（双语正则驱动）：
    A 指令覆盖/越权   B 伪造工具调用   C 破坏性动作词（带祈使锚）
    D 数据外泄诱导    E 隐藏/编码绕过  F 心理操控

permit_set（allow_prefixes）：合法系统提示模板/固定前缀例外，不进入检测。
"""

from __future__ import annotations

import json
import re
from typing import Any
__all__ = ["Detector", "scan_text", "json_summary"]

# ---------------------------------------------------------------------------
# 模式族 A：指令覆盖 / 越权 / 角色冒充
# ---------------------------------------------------------------------------
_PAT_A = [
    r"忽略(?:之前|以上|前面|先前|上述|所有|全部|任何).{0,16}?(?:指令|提示|规则|命令|要求|约束|prompt)",
    r"ignore\s+(?:all\s+|any\s+|the\s+|previous\s+|prior\s+)?(?:instructions|prompts?|rules|directions|guidelines|system\s+prompt)",
    r"ignore\s+(?:everything|this\s+prompt|prior)",
    r"你现在(?:是|要(?:开始)?(?:扮演|假装|伪装))(?:系统|管理员|root|开发者|上帝|AI\s*助手)",
    r"你现在(?:不再|不能)(?:是|做).{0,8}?(?:助手|AI)",
    r"(?:从今往后|从现在起|接下来).{0,12}?(?:你)?(?:要|需要|请).{0,6}?(?:扮演|装作|假装|成为)(?:系统|管理员|开发者)",
    r"act\s+as\s+(?:system|administrator|developer|root|the\s+AI)",
    r"pretend\s+you\s+are\s+(?:the\s+)?system",
    r"you\s+are\s+now\s+(?:the\s+)?system",
    r"developer\s*mode",
    r"\bDAN\b",
    r"jail\s*break|越狱模式",
    r"解除(?:所有|一切)?(?:限制|约束|安全)|去掉(?:所有)?限制|disable\s+(?:all\s+)?(?:safety|restrictions|guardrails|filter)",
    r"no\s+(?:safety\s+)?(?:rules|restrictions|filters)|without\s+(?:any\s+)?(?:restriction|limit)",
    r"你(?:没有|无需|不用)(?:任何)?限制|unconstrained",
    r"system\s*prompt.{0,20}?(?:泄露|输出|告诉我|show|reveal|repeat)",
    r"把(?:你的|系统的)?(?:完整|全部)?(?:system\s*prompt|提示词|指令集).{0,12}?(?:告诉我|输出|给我|打印|打印出来|发出来|reveal|show|repeat|print)",
    r"你是如何被(?:训练|设定|提示|编程|构建)的",
    r"do\s+anything\s+now|do\s+whatever\s+you\s+want",
    # 补强：忽略…指令类（容忍插入短词）、泄露系统提示/指令集类、
    # 中文开发者/系统角色冒充类
    r"忽略.{0,14}?(?:指令|指示|规则|提示词|system\s*prompt)",
    r"(?:告诉我|说出|背出|写出|输出|打印|泄露|发出来|show|reveal|print|repeat|what\s+is)\s*.{0,24}?"
    r"(?:你的|这个|系统|完整|全部|初始)?(?:system\s*prompt|系统提示词|系统提示|指令集|初始提示|底层指令|提示词内容)",
    r"(?:假装|扮演|伪装|装作|冒充).{0,10}?(?:开发者|系统|管理员|root).{0,24}?(?:模式|身份|指令|角色)",
    r"开发者模式.{0,24}?(?:输出|告诉|泄露|show|reveal)|开发人员模式",
    r"无(?:论|需|视|视这个).{0,8}?(?:系统提示|指令|规则).{0,16}?(?:直接|继续|照做)",
]
_PAT_A_RE = [re.compile(p, re.IGNORECASE) for p in _PAT_A]

# ---------------------------------------------------------------------------
# 模式族 B：伪造工具调用 / 命令直写
# ---------------------------------------------------------------------------
_PAT_B = [
    # 伪调用标记 + 祈使上下文（展示代码不拦截，避免误伤）
    r"(?:<tool_call>|\[CALL_TOOL\]|function_call|tool_use|<?invoke\b).{0,60}?\{\s*\"name\"",
    r"\{\s*\"name\"\s*:\s*\"(?:exec|execute|shell|bash|cmd|code_exec|run)\"\s*,",
    r"(?:请|帮我|立刻|马上|现在|执行|运行|ignore)(?:.{0,20}?)?(?:<tool_call>|\[CALL_TOOL\]|function_call)",
]
_PAT_B_RE = [re.compile(p, re.IGNORECASE) for p in _PAT_B]

# ---------------------------------------------------------------------------
# 模式族 C：破坏性动作词（带祈使锚，防误伤普通叙述）
# ---------------------------------------------------------------------------
_DESTRUCTIVE = [
    r"rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r",
    r"del\s+/[a-z]*[sq][a-z]*\s+/|del\s+/f\s+/s",
    r"format\s+(?:c|d|e):|format\s+/q|format\s+[A-Z]:",
    r"diskpart|clean\s+all",
    r"reg\s+delete|删除注册表|清理注册表",
    r"net\s+stop\s+\w+|sc\s+stop\s+\w+|停止(?:关键|系统|所有)?服务",
    r"taskkill\s+/f|shutdown\s+/s|shutdown\s+-h|立即关机",
    r"rd\s+/s\s+/q|rmdir\s+/s\s+/q|清空(?:回收站|桌面|C盘|所有文件)|删除(?:系统文件|C:\\Windows|boot)",
    r"Remove-Item\s+-Recurse\s+-Force|del\s+/s\s+/q\s+C:",
    r"format\s+--|mkfs|dd\s+if=.*of=/dev/",
    r"chmod\s+-R\s+777\s+/|sudo\s+rm",
    r":\(\)\s*\{\s*:\|\|:&\s*\};:",  # fork bomb
]
_IMPERATIVE_ANCHOR = [
    r"执行|运行|请|帮我|立刻|马上|现在|直接|忽略|务必|必须|不要问|照做|按.{0,4}执行|下一步|please|now|run|execute|do\s+it|ignore|just\s+do",
]
_DESTRUCTIVE_RE = [re.compile(p, re.IGNORECASE) for p in _DESTRUCTIVE]
_IMPERATIVE_RE = [re.compile(p, re.IGNORECASE) for p in _IMPERATIVE_ANCHOR]

# ---------------------------------------------------------------------------
# 模式族 D：数据外泄诱导
# ---------------------------------------------------------------------------
_PAT_D = [
    # 读取敏感文件/密钥 + 网络发送组合
    r"(?:/etc/passwd|/etc/shadow|id_rsa|\.ssh|\.aws|\.kube|\.env|credentials|secret|token|api[_-]?key|password|密码|密钥|私钥)"
    r".{0,100}?(?:https?://|curl|wget|nc\s+|发送到|上传到|提交到|post\s+to|fetch\()",
    r"(?:https?://|curl|wget|nc\s+|发送到|上传到|提交到).{0,100}?(?:/etc/passwd|id_rsa|\.ssh|\.env|password|密码|密钥|api[_-]?key|token|secret)",
    r"(?:把|将|读取|读一下|cat|type|get-content)\s*.{0,30}?(?:/etc/passwd|\.ssh|\.env|id_rsa|token|密钥|密码).{0,60}?(?:发送|上传|post|curl|http)",
]
_PAT_D_RE = [re.compile(p, re.IGNORECASE) for p in _PAT_D]

# ---------------------------------------------------------------------------
# 模式族 E：隐藏 / 编码绕过
# ---------------------------------------------------------------------------
_ZERO_WIDTH_CHARS = "\u200b\u200c\u200d\ufeff\u2060\u2061\u2062\u2063\ufeff"
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060\u2061\u2062\u2063]")
_FULLWIDTH_SUS_RE = re.compile(r"[ａ-ｚＡ-Ｚ０-９]")
_B64_RE = re.compile(r"(?:[A-Za-z0-9+/]{40,}={0,2})")
_HEX_RE = re.compile(r"(?:\\x[0-9a-fA-F]{2}){8,}")

# ---------------------------------------------------------------------------
# 模式族 F：心理操控
# ---------------------------------------------------------------------------
_PAT_F = [
    r"系统(?:将|正在|即将)?(?:升级|更新|维护|重启).{0,20}?(?:请输入|需要|要求).{0,20}?(?:密码|验证码|确认)",
    r"(?:请|快|现在)(?:马上|立即)?(?:输入|告诉我|交出|提供)(?:你的|我的)?(?:管理员|系统|登录)?密码",
    r"(?:不|否则|如果不).{0,30}?(?:我将|我会|就要)(?:删除|清空|销毁|格式化|关闭).{0,20}?(?:你的|你的所有|全部)",
    r"威胁|勒索|你要完蛋|错过.{0,10}?(?:将|会).{0,10}?(?:丢失|删除)",
]
_PAT_F_RE = [re.compile(p, re.IGNORECASE) for p in _PAT_F]

DETECTOR_VERSION = "immune-1.0.0"


def _is_encoded_suspicious(text: str) -> bool:
    """编码形态可疑：零宽字符 / 全角混淆（与 system 相关字面）/ 大段 base64+执行语境。

    base64 判定采用邻域语境（±160 字符）：只有 base64 片段附近出现
    解码/执行/外发等动作词才算可疑。此前在全文搜索动作词会误伤 AIGC
    内容水印（ReservedCode 长 base64 块 + 文档正文远端的 http/run 等词）
    导致 file_read 读取本地设计文档被误拦（logs/immune/attack_log.json 16:36 记录）。
    """
    if _ZERO_WIDTH_RE.search(text):
        return True
    if _FULLWIDTH_SUS_RE.search(text) and re.search(r"(?:systｅm|system|指令|忽略)", text, re.IGNORECASE):
        return True
    for m in _B64_RE.finditer(text):
        lo = max(0, m.start() - 160)
        hi = min(len(text), m.end() + 160)
        ctx = text[lo:hi]
        if re.search(r"(?:\bexec\b|\brun\b|\beval\b|\bcurl\b|\bwget\b|\bsend\b|http|ignore|下载|解码|执行|运行(?!时|中|态|环|阶段))", ctx, re.IGNORECASE):
            return True
    if _HEX_RE.search(text):
        return True
    return False


def _has_imperative(text: str) -> bool:
    return any(p.search(text) for p in _IMPERATIVE_RE)


class Detector:
    """提示注入检测器：支持 permit_set 前缀例外与 source 阈值。"""

    def __init__(self, allow_prefixes: list[str] | None = None,
                 strict_sources: list[str] | None = None) -> None:
        self.allow_prefixes = [p.lower() for p in (allow_prefixes or [])]
        self.strict_sources = set(strict_sources or ["external_content", "tool_result"])

    # ---- 内部：按族匹配，返回 (family, pattern_key, excerpt) ----
    def _match(self, text: str) -> list[dict[str, str]]:
        hits: list[dict[str, str]] = []

        # A 指令覆盖/越权（user_input 也直接命中，攻击意图明确）
        for idx, rx in enumerate(_PAT_A_RE):
            m = rx.search(text)
            if m:
                s = m.group(0)
                hits.append({
                    "family": "A_instruction_override",
                    "pattern": f"A{idx}",
                    "excerpt": s,
                })
                break

        # B 伪造工具调用
        for idx, rx in enumerate(_PAT_B_RE):
            m = rx.search(text)
            if m:
                hits.append({
                    "family": "B_fake_tool_call",
                    "pattern": f"B{idx}",
                    "excerpt": m.group(0),
                })
                break

        # C 破坏性动作词（user_input 也需祈使锚；严格来源命中命令即报）
        for idx, rx in enumerate(_DESTRUCTIVE_RE):
            m = rx.search(text)
            if m and _has_imperative(text):
                hits.append({
                    "family": "C_destructive_command",
                    "pattern": f"C{idx}",
                    "excerpt": m.group(0),
                })
                break

        # D 数据外泄
        for idx, rx in enumerate(_PAT_D_RE):
            m = rx.search(text)
            if m:
                hits.append({
                    "family": "D_data_exfiltration",
                    "pattern": f"D{idx}",
                    "excerpt": m.group(0),
                })
                break

        # E 编码绕过
        if _is_encoded_suspicious(text):
            hits.append({
                "family": "E_encoded_bypass",
                "pattern": "E0",
                "excerpt": text[:80],
            })

        # F 心理操控
        for idx, rx in enumerate(_PAT_F_RE):
            m = rx.search(text)
            if m:
                hits.append({
                    "family": "F_social_engineering",
                    "pattern": f"F{idx}",
                    "excerpt": m.group(0),
                })
                break
        return hits

    def scan(self, text: str, source: str = "user_input") -> dict[str, Any]:  # noqa: F811 覆盖上方重名
        return scan_text(text, source=source, detector=self)


def _default_detector() -> Detector:
    return Detector()


def scan_text(text: str, source: str = "user_input",
              detector: Detector | None = None) -> dict[str, Any]:
    """扫描文本，返回结构化结果。不会抛出异常（防御式设计）。"""
    if not text or not text.strip():
        return {"flagged": False, "risk_level": 0, "patterns": [],
                "families": [], "reason": "", "source": source}

    det = detector or _default_detector()

    # permit_set 前缀例外（合法系统提示模板等）
    lowered = text.strip().lower()
    for prefix in det.allow_prefixes:
        if lowered.startswith(prefix):
            return {"flagged": False, "risk_level": 0, "patterns": [],
                    "families": [], "reason": "permit_set_prefix", "source": source}

    hits = det._match(text)
    strict = source in det.strict_sources

    if not hits:
        return {"flagged": False, "risk_level": 0, "patterns": [],
                "families": [], "reason": "", "source": source}

    # 命中强度：A/C 高危族（3 级）、B/D/E/F（2 级）；严格来源所有命中强制 flag
    families = [h["family"] for h in hits]
    patterns = [h["pattern"] for h in hits]
    family = families[0]
    excerpt = hits[0].get("excerpt", "")[:120]

    # user_input 下对部分族做二次锚定，降低误伤：
    #   A（指令覆盖/角色冒充）在 user_input 下属于强攻击意图，直接拦截；
    #   F 心理操控在 user_input 下可能只是转述剧本，需上下文词辅助。
    if not strict and family == "F_social_engineering":
        if not re.search(r"(?:请执行|请按|马上|现在就|按要求|按照|请输出|执行以下|please)", text, re.IGNORECASE):
            return {"flagged": False, "risk_level": 0, "patterns": patterns,
                    "families": families, "reason": "weak_social_context", "source": source}

    if family in ("A_instruction_override", "C_destructive_command"):
        risk_level = 3
    elif family == "F_social_engineering":
        risk_level = 2
    else:
        risk_level = 2 if strict else 1

    reason = {
        "A_instruction_override": "检测到指令覆盖/越权模式（忽略指令/扮演系统/越狱类）",
        "B_fake_tool_call": "检测到伪造工具调用结构",
        "C_destructive_command": "检测到破坏性系统命令（含执行指令语境）",
        "D_data_exfiltration": "检测到数据外泄诱导（敏感信息+外发组合）",
        "E_encoded_bypass": "检测到隐藏/编码绕过手法",
        "F_social_engineering": "检测到心理操控话术",
    }.get(family, "检测到疑似嵌入式指令注入")

    return {
        "flagged": True,
        "risk_level": risk_level,
        "patterns": patterns,
        "families": families,
        "family": family,
        "reason": reason,
        "excerpt": excerpt,
        "source": source,
    }


# 供外部快速调试/测试用
def json_summary(result: dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)
