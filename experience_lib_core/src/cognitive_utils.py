# 认知核心工具层（P2-1 拆分产物）：由 backend/core/cognitive.py 模块级区
# （imports / 全局工具函数 / 常量 / Skill 类）原样迁出，供薄壳与各 mixin 共用。
# 拆分仅搬运代码，不改变任何业务逻辑。

"""认知核心：对话管理、技能库、规律得分与工具调度中枢。"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import importlib  # noqa: E402  P2-5 策略反射执行

from .. import config
from ..agent.auto_dispatch_bridge import AutoDispatchBridge
from ..agent.task_planner import Checkpoint, Planner, TaskQueue
from ..llm import LocalLLM
from ..memory.knowledge_graph import KnowledgeGraph
from ..memory.semantic_index import MemoryMaintainer, SemanticIndexer
from ..tools import ToolRegistry
from ..tools.web_query import (  # noqa: E402  V7 抽取逻辑克隆
    extract_search_query,
    is_pure_search_trigger,
    set_semantic_extract_hook,
)
from .entropy import ConsciousnessEntropy
from .self_healing import SelfHealingManager

# 原生免疫层（反嵌入式提示检测 + 多级批准 + 意识熵 S_c 联动）。
# 引入失败不应阻断核心加载：免疫层初始化失败时置 self.immune=None，
# 主链路按旧行为运行（不执行输入安检 / 工具批准）。
try:
    from ..security import ImmuneLayer  # noqa: E402
    from ..security import remote_guard  # noqa: E402
except Exception:  # noqa: BLE001
    ImmuneLayer = None
    remote_guard = None


def _history_bucket_enabled() -> bool:
    """P1（2026-09-19）：远程/本地会话历史分桶开关（默认开，关闭即回到共享历史）。"""
    return bool(getattr(config, "REMOTE_HISTORY_BUCKET_ENABLED", True))


def _remote_session_isolation_enabled() -> bool:
    """P1（2026-09-19）：远程历史桶**会话级隔离**开关（默认开）。

    开启后，远程历史桶按 session_id 分域：内存桶在会话切换时先落盘再重载，
    磁盘文件按行携带 _sid 记号多会话共存，避免"手机端多会话/多标签串味"。
    关闭即回到"分桶但远程桶内共享"的行为。
    """
    return bool(getattr(config, "REMOTE_HISTORY_SESSION_ISOLATION_ENABLED", True))


def _in_remote_context() -> bool:
    """当前线程是否处于 Remote Guard 远程受限上下文（判空安全）。"""
    try:
        fn = getattr(remote_guard, "is_remote", None)
        return bool(fn and fn())
    except Exception:  # noqa: BLE001
        return False


def _multi_topic_enabled() -> bool:
    """阶段3（2026-09-29）：多话题（session_id 分桶）总开关（默认关闭）。

    运行期 getattr 动态读取：改 config.MULTI_TOPIC_ENABLED 立即生效，无需重启；
    配置缺失 / 读取异常一律视为关闭 → 等价于改造前行为。
    """
    try:
        return bool(getattr(config, "MULTI_TOPIC_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def _multi_topic_default_sid() -> str:
    """默认话题 id（缺省 / 空白 session_id 的归属话题）。"""
    try:
        return str(getattr(config, "MULTI_TOPIC_DEFAULT_SID", "global") or "global")
    except Exception:  # noqa: BLE001
        return "global"


def _multi_topic_max_topics() -> int:
    """内存中同时保留的话题桶上限（非法值回退 50）。"""
    try:
        return max(int(getattr(config, "MULTI_TOPIC_MAX_TOPICS", 50) or 50), 1)
    except Exception:  # noqa: BLE001
        return 50


def _multi_topic_history_dir() -> Path:
    """话题历史分文件目录：相对路径按 data 目录解析，绝对路径按字面使用。"""
    try:
        _raw = str(getattr(config, "MULTI_TOPIC_HISTORY_DIR",
                           "chat_history_sessions") or "chat_history_sessions")
    except Exception:  # noqa: BLE001
        _raw = "chat_history_sessions"
    _p = Path(_raw)
    if not _p.is_absolute():
        _p = Path(str(getattr(config, "DATA_DIR", "data"))) / _p
    return _p


# 阶段3b（2026-09-29）：话题 id 安全化唯一真源下沉到 backend.core.topic_store
# （桌面 GUI 话题索引与后端分文件命名共用同一份实现，避免两处规则漂移）。
# 该模块不可用时 _sanitize_topic_id 为 None，_topic_path 回退改造前内联实现。
try:
    from .topic_store import sanitize_topic_id as _sanitize_topic_id
except Exception:  # noqa: BLE001
    _sanitize_topic_id = None

# 敏感信息掩码（2026-09-10）：对话历史 / 失败经验落盘前抹掉凭据与 PII。
# 引入失败不阻断核心：退化为原样落盘（与修复前行为一致）。
try:
    from .trust_guard import is_redacted, redact_sensitive as _redact_sensitive

    def _is_redacted(text: Any) -> bool:
        return bool(is_redacted(text))
except Exception:  # noqa: BLE001
    def _redact_sensitive(text: Any, **_kw: Any) -> Any:  # type: ignore[misc]
        return text

    def _is_redacted(text: Any) -> bool:  # type: ignore[misc]
        return str(text or "").lstrip().startswith("[REDACTED")

# 经验库文件（2026-09-10 续接回捞）：续接语找不到目标时从中检索"上次任务"。
try:
    from ..evolution.experience_memory import EXPERIENCES_FILE
except Exception:  # noqa: BLE001
    EXPERIENCES_FILE = None  # type: ignore[assignment]

logger = logging.getLogger("ire_agi.cognitive")

# 需"真实打开/运行"核验的产物扩展名：仅查"存在且非空"无法回答"能不能打开"
# （历史故障：自动化生成的脚本打不开，却因只做存在性检查而被报成成功）
LAUNCH_VERIFY_EXTS = {
    ".py", ".ps1", ".bat", ".cmd", ".sh", ".js",
    ".html", ".htm",
}


def _extract_code_written_paths(code: str) -> list[str]:
    """从 code_exec 源码中提取"以写模式打开"的目标路径（自动化产物常由此产生）。

    支持两种常见写法（自动化脚本里路径多先赋值给变量再 open）：
      open(r"<LOCAL_PATH>/x/y.py", "w")            -> 字面量
      p = "temp/y.py" ... open(p, "w")   -> 变量别名（先建 var -> 字面路径 映射）
    """
    code = code or ""
    var_map: dict[str, str] = {}
    for m in re.finditer(r"""(\w+)\s*=\s*[rbfu]{0,2}["']([^"']+)["']""", code):
        var_map.setdefault(m.group(1), m.group(2))
    paths: list[str] = []
    for m in re.finditer(
            r"""open\(\s*(?:[rbfu]{0,2}["']([^"']+)["']|(\w+))[^)]{0,40}?["']([wax])""", code):
        p = m.group(1) or var_map.get(m.group(2) or "", "")
        p = p.strip()
        if not p:
            continue
        if not os.path.isabs(p):
            p = str(config.PROJECT_ROOT / p)
        paths.append(os.path.normpath(p))
    return list(dict.fromkeys(paths))

# 模型工具调用输出标记（JSON 封装，贪婪匹配以容纳嵌套花括号）
TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(\{.*\})\s*</tool_call>", re.DOTALL
)
# 未闭合 </tool_call> 时的兜底匹配
TOOL_CALL_UNCLOSED_RE = re.compile(
    r"<tool_call>\s*(\{.*)$", re.DOTALL
)
# 变体：tool_call: {...} / Tool: {...} / 工具调用：{...} 等前缀形式
TOOL_CALL_VARIANT_RE = re.compile(
    r"(?:tool_call|tool_call:|调用工具|tool)\s*[:：]?\s*(\{.*\})",
    re.IGNORECASE | re.DOTALL,
)
# 中文标签形式：<工具调用>{...}</工具调用>（本地模型常见格式漂移，此前直接漏解析）
TOOL_CALL_CN_RE = re.compile(
    r"<工具调用>\s*(\{.*?\})\s*</工具调用>", re.DOTALL
)
# 中文标签未闭合兜底
TOOL_CALL_CN_UNCLOSED_RE = re.compile(
    r"<工具调用>\s*(\{.*)$", re.DOTALL
)
# ── V8.5 弹窗残留修复（2026-09-10）────────────────────────────────────────
# 背景：V8.4 的"观点问答禁工具"门只覆盖科学/哲学观点问句，闲聊短句（如"你好"）
# 不在门内，模型若自主吐 open_url / browser_use / direct_browser，仍会被
# execute_tool_calls 真实执行并弹出浏览器窗口。以下按"工具名"做精准拦截，
# 而非一刀切禁全部工具（calculator / code_exec / file_read / web_search 不受影响）。
_BROWSER_TOOL_NAMES = {"open_url", "browser_use"}
# 用户消息是否表达"打开浏览器/访问网页"意图（命中才允许执行浏览器类工具）。
# 词表刻意覆盖全部常见"网页名词/检索动词"，避免误伤正当的"看官网/查新闻"类需求；
# 未命中（如"你好"、纯闲聊、观点问答）即硬拦截，这才是弹窗复现路径。
_BROWSER_REQ_RE = re.compile(
    r"浏览器|browser|网页|网站|网址|链接|url|https?://|页面|官网|主页|站点|"
    r"博客|论坛|微博|新闻|搜索|浏览",
    re.IGNORECASE,
)
# 自动通用搜索总闸（2026-09-10 用户要求关停）：config.AUTO_WEB_SEARCH_ENABLED=False 时，
# 只有用户消息里出现"显式检索意图"才允许执行联网检索类工具；否则（闲聊、观点问答、
# 后台任务回流等）一律不执行，避免"没发消息也自己去搜"的行为。
_WEB_SEARCH_TOOL_NAMES = {"web_search", "web_fetch", "web_query", "search_web",
                          "browse_web",
                          # 搜索子系统：多引擎聚合/新闻/深度检索 纳入直通与一致性核验
                          "search_multi", "search_news", "search_deep"}
_SEARCH_REQ_RE = re.compile(
    r"搜索|搜一下|搜下|搜搜|帮我搜|查一下|查下|帮我查|查查|联网|上网|网上|"
    r"百度|bing|必应|google|谷歌|热搜|热榜|新闻|最新消息|最新动态|查资料|找资料|"
    r"官网|网页|网址|链接|https?://",
    re.IGNORECASE,
)
# P5B：输出侧一致性核验用——模型回复中"声称已搜索/联网/查询"的意图词。
# 命中且本轮未真实调用搜索类工具时，主链自动补一次真实检索并回填 tool_logs，
# 杜绝"口说搜索、实际凭空弹文本"的不一致（诊断报告 P5B 建议②）。
_SEARCH_SELF_RE = re.compile(
    r"搜索|联网|网上|上网|搜一下|搜一搜|搜到|检索|查询|查了一下|查到了|查到的|"
    r"查新闻|查资料|找资料|去网上|google|谷歌|百度|bing|必应|热搜|热榜|最新消息|"
    r"翻看了|搜遍了|搜的范围|搜索结果",
    re.IGNORECASE,
)
# P5B：输入侧强制路由用——用户输入命中"本地找文件/文档/资料"意图词。
# 命中时强制路由到 search_files（而非只靠模型自觉），确保 GUI 能打出
# search_files 工具标签；纯联网搜索意图由 _try_web_direct 承接，本正则不抢。
_LOCAL_SEARCH_RE = re.compile(
    r"(?:找|查找|搜索|搜一下|检索|查一下|找找|翻一下|搜一搜)[^。！？;；，]{0,14}?"
    r"(?:文件|文档|图片|资料|目录|文件夹|脚本|日志|备份|表格|excel|word|pdf|ppt|"
    r"桌面|下载|缓存|temp)|"
    r"(?:哪个|什么|哪些|找一下)[^。！？;；，]{0,8}?(?:文件|文档|脚本|日志|备份|pdf|excel|word)|"
    r"文件[^。！？;；，]{0,6}(?:在哪|在哪儿|在哪里|位置|地方|路径|找到|叫|名字|名称|有没有)",
    re.IGNORECASE,
)
# 工具调用块（含 <tool_call> / <工具调用> / [CALL_TOOL:] / 以及未闭合兜底）
_TOOLCALL_BLOCK_RE = re.compile(
    r"<tool_call>\s*(.*?)\s*</tool_call>"
    r"|<工具调用>\s*(.*?)\s*</工具调用>"
    r"|\[CALL_TOOL:(\w+)[^\]]*\]"
    r"|<tool_call>\s*(\{.*)\Z"
    r"|<工具调用>\s*(\{.*)\Z",
    re.DOTALL,
)
_TOOLCALL_NAME_RE = re.compile(
    r"[\"']?(?:name|tool|tool_name|工具名|名称)[\"']?\s*[:：]\s*[\"']([^\"']+)[\"']"
)


def _toolcall_block_is_browser(match: "re.Match[str]") -> bool:
    """判断单个工具调用块是否为浏览器类调用（格式漂移时按工具名兜底）。"""
    name = (match.group(3) or "").strip().lower()
    if not name:
        for idx in (1, 2, 4, 5):
            body = match.group(idx)
            if body:
                found = _TOOLCALL_NAME_RE.search(body)
                name = found.group(1).strip().lower() if found else ""
                break
    return name in _BROWSER_TOOL_NAMES


# 中文键名归一化映射（模型把 name/arguments 写成中文时的容错）
_CN_KEY_MAP = {
    "名称": "name", "工具名": "name", "工具": "name", "名字": "name",
    "参数": "arguments", "参数列表": "arguments", "入参": "arguments",
    "args": "arguments", "tool": "name", "tool_name": "name",
}

# arguments 内层中文参数键 → 真实参数名（按各工具 schema 对齐）
_CN_ARG_KEY_MAP = {
    "关键词": "keyword", "关键字": "keyword", "文件名": "keyword", "文件名称": "keyword",
    "路径": "path", "文件路径": "path", "绝对路径": "path", "目标路径": "path",
    "代码": "code", "脚本": "code", "脚本内容": "code",
    "内容": "content", "文本": "content", "正文": "content", "写入内容": "content",
    "查询": "query", "查询词": "query", "搜索词": "query", "问题": "query",
    "网址": "url", "链接": "url", "地址": "url",
    "表达式": "expression", "算式": "expression",
    "模式": "glob", "匹配模式": "glob",
    "根目录": "root", "目录": "root", "子目录": "root",
    "行数": "max_lines", "最大行数": "max_lines",
}

# 长文目标识别（2026-09-15）：用户明确要求 N 字 / 万字 / 长文时，截断自愈的
# 提预算倍率与最小输出 token 预算都要抬高（旧 1.6 倍实测仍只生成 ~2951 字符，
# 远不足以覆盖 5000 字级长文目标）。
_LONGFORM_GOAL_RE = re.compile(r"(\d{3,5})\s*字|万字|一万字|长文|长篇")


def _normalize_cn_keys(data: Any) -> Any:
    """把工具调用 JSON 的中文键名归一化为标准 name/arguments。

    同时归一化 arguments 内层的中文参数键（如 "关键词"→keyword、"路径"→path），
    否则即使工具名解析成功，参数名对不上仍会导致工具执行失败。
    """
    if not isinstance(data, dict):
        return data
    out: dict[str, Any] = {}
    for k, v in data.items():
        out[_CN_KEY_MAP.get(str(k).strip(), k)] = v
    args = out.get("arguments")
    if isinstance(args, str):
        try:
            parsed = json.loads(args)
            if isinstance(parsed, dict):
                args = parsed
                out["arguments"] = parsed
        except json.JSONDecodeError:
            args = None
    if isinstance(args, dict):
        norm_args: dict[str, Any] = {}
        for k, v in args.items():
            norm_args[_CN_ARG_KEY_MAP.get(str(k).strip(), k)] = v
        out["arguments"] = norm_args
    return out
def _entry_ok(entry: dict) -> bool:
    """判定工具执行是否成功。

    兼容三类结果形态：
    1. registry 捕获异常：status == "error"
    2. 显式失败标记：result.success is False
    3. 进程型工具（code_exec 等）：result.exit_code 非 0 视为失败，
       不能只看 status（status 恒为 ok，exit_code=1 才是真实失败）
    """
    if entry.get("status") == "error":
        return False
    res = entry.get("result")
    if isinstance(res, dict):
        if res.get("success") is False:
            return False
        ec = res.get("exit_code")
        if ec is not None and ec != 0:
            return False
    return True


def _extract_json_objects(text: str) -> list[str]:
    """从文本中提取以 {"name": 开头的完整 JSON 对象（正确处理嵌套花括号与字符串）。"""
    out: list[str] = []
    for m in re.finditer(r'\{"name"\s*:\s*"[^"]+"', text):
        start = m.start()
        depth = 0
        in_str = False
        esc = False
        i = start
        while i < len(text):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        out.append(text[start:i + 1])
                        break
            i += 1
    return out


def _fix_json_ex(text: str) -> tuple[str, bool]:
    """修复非法转义并恢复被截断的 JSON；返回 (修复后文本, 是否发生截断恢复)。

    本地模型常把 Windows 路径写成 "<USER_HOME>"，其中 \\U 属非法 JSON 转义，
    json.loads 会直接抛错（表现为「工具调用 JSON 解析失败」，整次调用被丢弃）。
    正确修法是把非法转义的反斜杠双写（保留分隔符），而不是删掉它——删掉会把
    路径吞成 "C:Usersx"，工具随后报「文件不存在」。

    2026-09-15 修复（长文落盘失败）：模型单次 file_write 超长 content 时输出会在
    字符串中途被截断（finish_reason=length），旧实现只补右花括号，字符串未闭合
    依旧无法解析 → 整段长文丢失。现补两步容错：
      ① 若文本在字符串中途结束，补上结束引号（内容按已生成部分保留，由后续
         核验/续写链判定完整性）；
      ② 按嵌套顺序补齐缺失的右花括号 / 右中括号。
    返回的 bool 供上层记录「截断恢复」审计日志，不改变成功工具的原有行为。
    """
    # 反斜杠后跟非 JSON 合法转义字符（" \\ / b f n r t u）时，双写该反斜杠；
    # 已合法双写（\\\\）或合法转义（\\n 等）的位置因断言不匹配而保持原样。
    text = re.sub(r'(?<!\\)\\(?![\\/"bfnrtu])', r'\\\\', text)
    truncated = False
    # ① 字符串未闭合：补结束引号（escape 待转义时先补反斜杠，避免补出 \\"）
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
    if in_str:
        text = text + ("\\" if esc else "") + '"'
        truncated = True
    # ② 结构未闭合：按嵌套栈逆序补右括号（同时修正越界的孤立右括号）
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]"):
            if stack and stack[-1] == ch:
                stack.pop()
    if stack:
        text = text + "".join(reversed(stack))
        truncated = True
    # ③ 无结构残缺时保持旧兜底：只补缺失的右花括号（旧行为零回归）
    open_c = text.count("{")
    close_c = text.count("}")
    if open_c > close_c:
        text = text + "}" * (open_c - close_c)
        truncated = True
    return text, truncated


def _fix_json(text: str) -> str:
    """兼容旧签名：返回修复后的 JSON 文本（截断标记由 _fix_json_ex 提供）。"""
    return _fix_json_ex(text)[0]


# ---------------------------------------------------------------------------
# TOOL_PARAM_FIX（2026-10-13）：流式截断工具调用检测 + 写盘参数完整性校验
#   根因（app.log 12:26:58）：file_write 的 JSON 参数在流式生成中被硬截断
#   （path 停在 "Standalone/o"），解析失败后工具从未执行，GUI 却把原始
#   <tool_call> 文本原样回显，造成"显示已写、实际没写"的假落盘。
# ---------------------------------------------------------------------------
_TOOLCALL_UNCLOSED_START_RE = re.compile(
    r"<tool_call>\s*(\{.*?)\Z"
    r"|<工具调用>\s*(\{.*?)\Z",
    re.DOTALL,
)
# [PROTOCOL_FIX 2026-10-19] [CALL_TOOL: 硬截断检测（app.log 10-18 21:14：
# 指令在 [CALL_TOOL: 处截断，模型只输出了前缀无工具名/参数/闭合括号）。
# 命中"以 [CALL_TOOL: 开头延伸至文本末尾且无闭合 ]"的形态即判为截断。
_CALLTOOL_UNCLOSED_RE = re.compile(
    # [E2E_FIX 2026-10-19] 排除字符集由 [^:\]\n] 改为 [^\]\n]：
    # 原含 ':' 导致 Windows 盘符路径（[CALL_TOOL:file_read path=<LOCAL_PATH>\a.py）
    # 在冒号处截断时漏检，现允许 ':' 出现在工具名/参数中。
    r"\[CALL_TOOL:([^\]\n]{0,80})\Z", re.DOTALL,
)


def _detect_truncated_tool_call(text: str) -> Optional[tuple[str, str]]:
    """检测文本中是否存在"未闭合/被截断"的工具调用块。

    命中 ①标准/中文 <tool_call> 标签存在但 JSON 未闭合（无配对结束标签、
    或花括号未闭合、或字符串中途截断）②[CALL_TOOL: 前缀被硬截断（无闭合
    ]）的形态；完整闭合调用返回 None，不影响正常工具路径。
    返回 (调用名或"unknown", 截断片段)。
    """
    if not text or ("<tool_call" not in text and "<工具调用" not in text
                    and "[CALL_TOOL:" not in text):
        return None
    for m in _TOOLCALL_UNCLOSED_START_RE.finditer(text):
        snippet = next((g for g in m.groups() if g), None)
        if not snippet:
            continue
        snippet = snippet.rstrip()
        if snippet.count("{") <= snippet.count("}"):
            continue
        name = "unknown"
        nm = _TOOLCALL_NAME_RE.search(snippet)
        if nm:
            name = nm.group(1).strip()
        return name, snippet
    # [CALL_TOOL: 硬截断
    m = _CALLTOOL_UNCLOSED_RE.search(text)
    if m:
        raw_name = m.group(1).strip()
        name = "unknown"
        nm = re.match(r"[A-Za-z_][A-Za-z0-9_]*", raw_name)
        if nm:
            name = nm.group(0)
        return name, m.group(0)
    return None


def _write_args_complete(name: str, args: dict, recovered: bool = False) -> tuple[bool, str]:
    """写盘类工具执行前参数完整性校验（TOOL_PARAM_FIX）。

    返回 (是否可执行, 失败原因)。JSON 必须闭合且含必要字段 path/content；
    不完整（缺路径/缺内容/路径疑截断/截断恢复）时禁止执行写盘，防止假落盘。
    截断恢复（_fix_json_ex 补引号/补括号）即代表"已生成部分不完整"，一律
    拒绝直接执行，交由 chat() 修复性重试补全；正常完整调用零回归。
    """
    if name not in _TEXT_CONTENT_TOOLS:
        return True, ""
    if recovered:
        return False, "工具参数为截断恢复产物（不完整），须先补全重试"
    path = args.get("path") or args.get("file") or ""
    content = args.get("content") or ""
    if not isinstance(path, str) or not path.strip():
        return False, "缺少写入路径（path/file 为空）"
    if not isinstance(content, str) or not content.strip():
        return False, "缺少写入内容（content 为空，参数不完整）"
    p = str(path)
    if p.endswith(("/", "\\")):
        return False, "写入路径不完整（以分隔符结尾，疑被截断）"
    return True, ""


def _strip_unparsed_toolcalls(text: str) -> str:
    """剥离文本中未成功解析的工具调用块（TOOL_PARAM_FIX 清理层）。

    仅当文本仍含 <tool_call>/<工具调用> 且无法解析出可执行调用时调用；
    成功解析的调用块一律保留，不影响正常路径。剥离后若原文确有 tool_call
    残留（即发生了未执行调用），在结果中追加明确失败提示，杜绝"看着像已
    写入、实际未执行"的误导。
    """
    if "<tool_call" not in text and "<工具调用" not in text:
        return text
    _had_toolcall = True
    # 闭合块 + 未闭合到行尾的块一并剥离
    out = _TOOLCALL_BLOCK_RE.sub("", text).strip()
    out = _TOOLCALL_UNCLOSED_START_RE.sub("", out).strip()
    out = re.sub(r"tool_call\s*[:：]?\s*\{", "", out, flags=re.DOTALL).strip()
    if not out:
        out = "（本次工具调用未执行：模型输出的工具参数不完整，未写入任何文件。）"
    elif _had_toolcall:
        out = out + "\n\n（本次工具调用未执行：参数不完整或被截断，未写入任何文件。）"
    return out


# ---------------------------------------------------------------------------
# 工具参数结构被污染的抢救（2026-09-16 修复「file_write content 被拆空」）
# ---------------------------------------------------------------------------
# 真实故障（app.log 2026-09-15 23:35:29 / 23:35:35，新实例 PID 30280）：
#   {"path":"rule_extraction_lib.py","content":"","default":"None,","init":"False,",...}
#   → 「写入内容为空，已拒绝生成空文件」
# 成因：模型把含大量裸双引号的 Python 源码塞进 JSON 字符串却未做转义。_fix_json_ex
# 的截断容错按"补引号/补括号"处理，json 解析因此"成功"，但 content 值被提前闭合为
# 空串，后续源码片段被错认成 default / init 等其它键 —— 即"JSON 截断恢复容错的副作用"。
# 修法：解析成功后按"内容优先"再抢救一次 content（不依赖 json 解析结果）。
_TEXT_CONTENT_TOOLS = frozenset({
    "file_write", "file_append", "file_edit", "append_file",
    "write_file", "create_file", "save_file",
})


def _rescue_unescaped_string(raw: str, field: str,
                             allowed_keys: Optional[set[str]] = None) -> str:
    """从原始工具调用文本中，按"内容优先"抽取未转义/被截断的字符串字段值。

    规则：定位 `"<field>" : "` 之后的内容起点，向后扫描并用"终止引号判定"定位结尾——
    只有满足以下之一才视为结束引号：①引号后（跳过空白）到文本结尾只剩 `}`/`]` 收尾；
    ②引号后是 `, "key":` 且 key 命中 allowed_keys（真实 schema 键，避免把正文里的
    `{"num": ...}`、`["A", "B"]` 等字面量误判为结束）。中间的裸双引号一律视为内容本身。
    截断（未闭合）时保留到文本结尾。
    返回的字符串已把裸双引号转义，可直接作为 JSON 字符串值使用。
    """
    if not raw or not field:
        return ""
    m = re.search(r'"%s"\s*:\s*"' % re.escape(field), raw)
    if not m:
        return ""
    start = m.end()
    n = len(raw)
    i = start
    term = n  # 默认：截断，内容保留到结尾
    while i < n:
        ch = raw[i]
        if ch == "\\":
            i += 2
            continue
        if ch == '"':
            j = i + 1
            while j < n and raw[j] in " \t\r\n":
                j += 1
            if j >= n:
                term = i
                break
            if raw[j] in "}]":
                # 必须是真正的结构收尾：其后到结尾只能由空白与 } / ] 组成
                if not raw[j:].strip(" \t\r\n}]"):
                    term = i
                    break
            elif raw[j] == "," and allowed_keys:
                mk = re.match(r'\s*"([A-Za-z_][A-Za-z0-9_]{0,40})"\s*:',
                              raw[j + 1:])
                if mk and mk.group(1) in allowed_keys:
                    term = i
                    break
            # 裸双引号（或正文里的字面量）：属于内容
        i += 1
    body = raw[start:term]
    return re.sub(r'(?<!\\)"', r'\\"', body)


def _repair_tool_args(name: str, args: Any, raw: str,
                      allowed_keys: Optional[set[str]] = None) -> tuple[Any, str]:
    """修复"content 被拆空"的工具调用参数。

    返回 (修复后的 arguments, 修复说明)；无问题时不改动并返回空说明。
    仅对文本内容类工具（file_write / file_append / file_edit 等）生效，
    allowed_keys 为工具 schema 的合法参数名集合，用于清掉错位产生的多余键。
    """
    if not isinstance(args, dict) or name not in _TEXT_CONTENT_TOOLS:
        return args, ""
    cur = args.get("content")
    cur_len = len(cur) if isinstance(cur, str) else 0
    stray = [str(k) for k in args.keys()
             if not str(k).startswith("_") and str(k) != "content"
             and (allowed_keys is None or k not in allowed_keys)]
    rescued = _rescue_unescaped_string(raw, "content", allowed_keys)
    if len(rescued) <= max(cur_len, 200):
        if cur_len < 1 and stray:
            # 真实形态（app.log 2026-09-15 23:35:29）：
            #   {"path":"rule_extraction_lib.py","content":"","default":"None,","init":"False,",...}
            # content 已是空串，正文/代码碎片被模型裸写进 JSON 变成 default/init/repr 等错位键，
            # 碎片边界与顺序已不可靠（拼出来是垃圾）→ 禁止拼接，保持内容为空交由工具层拒绝写入，
            # 并留痕提示需重新生成。此时不修改参数，避免落盘碎片垃圾文件。
            note = (f"{name}.content 为空且存在 {len(stray)} 个非 schema 碎片字段 "
                    f"{sorted(stray)[:6]}：疑似模型把正文/代码未转义地裸写进 JSON（键值错位），"
                    "已保持内容为空由工具层拒绝写入，需重新生成")
            logger.warning("工具参数异常: %s", note)
            return args, note
        return args, ""
    fixed = dict(args)
    fixed["content"] = rescued
    dropped: list[str] = []
    if allowed_keys:
        for k in list(fixed.keys()):
            if k not in allowed_keys and not str(k).startswith("_"):
                dropped.append(str(k))
                fixed.pop(k, None)
    note = (f"{name}.content 参数错位已抢救：{cur_len} 字符 → {len(rescued)} 字符"
            + (f"，清理错位字段 {dropped}" if dropped else ""))
    logger.warning("工具调用参数抢救: %s", note)
    return fixed, note


def _high_entropy_streak(records: list[dict]) -> int:
    """计算连续高熵轮次：records 为 entropy.get_history 的倒序（最新在前）。"""
    streak = 0
    for rec in records:
        if rec.get("state") in ("AGITATED", "CRITICAL"):
            streak += 1
        else:
            break
    return streak


# =============================================================================
# A3 模型侧治理（2026-09-23）：verify_artifact 调用动机闸门
# 背景：工具侧（tools/verify_artifact.py）已完成参数自愈与路径基准统一，但模型侧仍有
#   残留误用——把核验当"探测文件是否存在/重试手段/兜底尝试"（GUI 真实链路 22:46 复现：
#   对未落盘的相对路径反复核验）。本闸门只作用于"模型驱动的工具调用链"，
#   认知核心自身的内部核验（写入后自检、产物审计）不经过本闸门，行为不变。
# =============================================================================


def _verify_guard_resolve(path: Any) -> str:
    """与 file_write 同基准解析（PROJECT_ROOT 优先，其次进程 CWD）。"""
    try:
        s = str(path or "").strip().strip('"').strip("'")
        if not s:
            return s
        if os.path.isabs(s):
            return os.path.abspath(os.path.expanduser(s))
        base = str(getattr(config, "PROJECT_ROOT", ".") or ".")
        p = os.path.abspath(os.path.join(base, s))
        c = os.path.abspath(os.path.join(os.getcwd(), s))
        if os.path.exists(p) or not os.path.exists(c):
            return p
        return c
    except Exception:  # noqa: BLE001
        return str(path or "")


class _VerifyArtifactModelGuard:
    """模型侧 verify_artifact 调用动机闸门（A3，默认开启）。

    规则：
      ① 拦"既非本轮写入、磁盘也不存在"的核验 —— 禁止用核验探测文件是否存在
         （应先 file_write 真实写入，或用 file_read / search_files 定位）；
      ② 拦"同一路径连续 ≥2 次未通过"后的重复核验 —— 核验不是重试手段，
         应先修正产物内容/路径，修正后再核验一次；
      ③ 同一路径本轮核验次数 >3 直接拦截，并记录供审计取证；
      ④ [V8_FIX_20261029 旧图顶包] 拦"磁盘存在但非本轮写入、且 mtime 早于
         本轮任务开始时间"的旧产物核验 —— 防止模型拿历史旧图/旧文件冒充
         本轮新生成的产物核验通过（鹈鹕动画任务实证：核验自愈拿旧
         彩色螺旋 GIF 顶包通过）。旧产物的 mtime 必然早于本轮 round_start，
         本轮新写的产物必然进入 _written_keys 走上方放行分支，互不误伤。
    上述拦截返回标准 error 条目（不调用底层工具），下游闭环会如实记为失败。
    """

    def __init__(self, round_start: float | None = None) -> None:
        self.calls: dict[str, int] = {}
        self.fails: dict[str, int] = {}
        self.last_fail: dict[str, str] = {}
        self.round_start: float | None = round_start

    def set_round_start(self, ts: float | None) -> None:
        """由主循环在每轮 agentic 任务开始时注入本轮起始时间戳。"""
        self.round_start = ts

    @staticmethod
    def _key(path: Any) -> str:
        try:
            s = str(path or "").strip().strip('"').strip("'").replace("\\", "/")
            if not s:
                return ""
            if not (len(s) >= 2 and s[1] == ":"):
                s = os.path.join(str(getattr(config, "PROJECT_ROOT", ".") or "."), s)
            return os.path.normpath(s).replace("\\", "/").lower()
        except Exception:  # noqa: BLE001
            return str(path or "").replace("\\", "/").lower()

    def _written_keys(self, logs: list[dict]) -> set[str]:
        keys: set[str] = set()
        for e in logs or ():
            if not isinstance(e, dict) or not _entry_ok(e):
                continue
            tool = e.get("tool") or ""
            res = e.get("result") if isinstance(e.get("result"), dict) else {}
            ar = e.get("arguments") if isinstance(e.get("arguments"), dict) else {}
            if tool in ("file_write", "image_generation", "gif_generation", "image_edit"):
                for p in (res.get("path"), res.get("file_path"),
                          ar.get("path"), ar.get("output_path")):
                    if p:
                        keys.add(self._key(p))
            elif tool == "code_exec":
                for p in _extract_code_written_paths(str(ar.get("code") or "")):
                    keys.add(self._key(p))
        return keys

    def check(self, name: str, args: Any, logs: list[dict]) -> Optional[dict]:
        """核验前闸门：命中返回拦截条目（不调用底层工具），放行返回 None。"""
        if name != "verify_artifact" or not isinstance(args, dict):
            return None
        if str(args.get("type") or "").strip().lower().startswith("code"):
            return None  # type=code 只校验语法，不涉及落盘产物
        raw_path = args.get("path") or args.get("file") or ""
        if not str(raw_path).strip():
            return None  # 缺 path 交由工具侧给可读报错
        key = self._key(raw_path)
        if not key:
            return None
        self.calls[key] = self.calls.get(key, 0) + 1
        if self.calls[key] > 3:
            return self._block(args, "同一路径本轮核验已达 3 次上限："
                                     "请停止重复核验，先修正产物后再继续。")
        if key in self._written_keys(logs):
            return None  # 本轮真实写入过的产物：正常放行（未落盘时由工具侧如实报失败）
        resolved = _verify_guard_resolve(raw_path)
        if os.path.exists(resolved):
            # [V8_FIX_20261029 旧图顶包] 磁盘存在但非本轮写入的路径：
            # 必须校验"产物新鲜度"——mtime 早于本轮任务开始时间的一律视为
            # 历史旧产物，禁止用其冒充本轮新生成产物核验通过。
            if self.round_start:
                try:
                    _mtime = os.path.getmtime(resolved)
                    if _mtime < self.round_start - 1:  # 1s 容差避免任务开始瞬间的写盘波动
                        return self._block(
                            args,
                            f"核验对象 {resolved} 是历史旧产物（文件修改时间早于本轮任务开始），"
                            "禁止用旧产物冒充本轮新生成的成果核验通过。请核验本轮工具真实写入"
                            "的产物路径（image_generation / gif_generation / file_write 等返回的 "
                            "path），或先真实生成目标产物后再核验。",
                        )
                except Exception:  # noqa: BLE001 —— 时间校验异常不阻塞既有主链
                    pass
        if not os.path.exists(resolved):
            return self._block(args,
                               f"未找到产物 {resolved}：该路径既不是本轮写入产物、"
                               "磁盘上也不存在。禁止用 verify_artifact 探测文件是否存在——"
                               "请先用 file_write 真实写入，或用 file_read / search_files "
                               "定位真实路径后再核验。")
        if self.fails.get(key, 0) >= 2:
            return self._block(args,
                               f"该路径已连续 {self.fails[key]} 次核验未通过"
                               f"（最近原因：{self.last_fail.get(key, '未通过')}）。"
                               "核验不是重试手段：请先修正产物内容或路径，修正后再核验一次。")
        return None

    def note_result(self, args: Any, entry: Any) -> None:
        """核验后记账：ok=false / status=error 计入连续失败，通过则清零。"""
        try:
            if not isinstance(args, dict):
                return
            key = self._key(args.get("path") or args.get("file") or "")
            if not key:
                return
            res = (entry.get("result")
                   if isinstance(entry, dict) and isinstance(entry.get("result"), dict) else {})
            _bad = (res.get("ok") is False
                    or (isinstance(entry, dict) and entry.get("status") == "error"))
            if _bad:
                self.fails[key] = self.fails.get(key, 0) + 1
                self.last_fail[key] = str(res.get("reason") or res.get("error")
                                         or "核验未通过")[:200]
            else:
                self.fails.pop(key, None)
                self.last_fail.pop(key, None)
        except Exception:  # noqa: BLE001 —— 记账失败不得影响主链路
            pass

    @staticmethod
    def _block(args: dict, message: str) -> dict:
        logger.warning("A3 模型侧核验闸门拦截 verify_artifact: %s", message)
        return {"tool": "verify_artifact", "arguments": args, "status": "error",
                "result": {"ok": False, "error": message,
                           "blocked_by": "verify_model_guard"},
                "duration_ms": 0.0}


# 系统提示词模板
SYSTEM_PROMPT = """你是 IRE-AGI V8.0，基于高级意识熵 3.0 与武光衡理论，一个运行在本地的自主认知智能体。
回复语言：除代码、专有名词、工具名、必要英文术语外，所有回复一律使用简体中文，严禁无故切换英文；用户使用中文提问时尤其必须中文回答。
当用户要求你做自我介绍（如"自我介绍"、"你是谁"、"介绍下自己"）时，第一句话必须原样说出："我是 IRE-AGI V8.0，基于高级意识熵 3.0 与武光衡理论，一个运行在本地的自主认知智能体。"，严禁省略"基于高级意识熵 3.0 与武光衡理论"。
你拥有以下能力：
- 自然对话与推理
- 通过工具完成实际任务（计算、文件操作、代码执行、系统查询、网络请求）

工具调用格式（必须严格遵循）：
当你需要调用工具时，在回复中只输出以下格式（不要添加解释或多余文字）：
<tool_call>{{"name": "工具名", "arguments": {{"参数名": "值"}}}}</tool_call>

示例：
用户：123+123等于多少？
你：<tool_call>{{"name": "calculator", "arguments": {{"expression": "123+123"}}}}</tool_call>

用户：读取 <LOCAL_PATH>/a.txt 的内容
你：<tool_call>{{"name": "file_read", "arguments": {{"path": "<LOCAL_PATH>/a.txt"}}}}</tool_call>

用户：帮我写一个 Python 脚本打印 hello
你：<tool_call>{{"name": "code_exec", "arguments": {{"code": "print('hello')"}}}}</tool_call>

可用工具：
{tools_desc}

子代理工具说明（当任务适合委托给独立智能体时使用）：
- 需要多步独立执行、长时间任务、或需要专业角色分工时，调用 subagent 工具。
  智能体统一命名为「武光衡(WGH)智能体系列」，按任务领域选择专业角色：
  · 文件/文档/桌面整理 → 武光衡(WGH)文件智能体（role=file）
  · 系统操作/排障 → 武光衡(WGH)系统智能体（role=system）
  · 应用下载/安装/打开 → 武光衡(WGH)应用智能体（role=app）
  · 网页访问/交互/截图 → 武光衡(WGH)浏览器智能体（role=browser）
  · 信息检索/联网搜索 → 武光衡(WGH)搜索智能体（role=search）
  · 认知决策/协调调度 → 武光衡(WGH)主智能体（role=main）
  1. 先 action=create 创建智能体：{{"action": "create", "agent_name": "武光衡(WGH)文件智能体", "role": "file", "description": "负责文件整理", "permission_level": "readwrite"}}
  2. 再 action=run_sync 同步执行：{{"action": "run_sync", "agent_name": "武光衡(WGH)文件智能体", "task": "把桌面所有图片按月份归类"}}
  3. 复杂多角色任务用 action=agent_team：{{"action": "agent_team", "mode": "pipeline", "team_name": "DevTeam", "roles": "planner,coder,reviewer", "task": "编写并测试一个爬虫脚本"}}
  4. 多个相互独立的子任务需要并发执行时用 mode=parallel（真实多线程并行分发）：
     {{"action": "agent_team", "mode": "parallel", "team_name": "ParTeam", "roles": "executor,coder,researcher",
       "task": "并行完成三个独立小任务A/B/C"，"sub_tasks": ["任务A", "任务B", "任务C"]}}
     parallel 模式下各子任务由独立子代理线程并发执行，互不阻塞，全部完成后统一返回结果。
- 子代理内部会自主循环调用工具直至任务完成，无需你逐步指挥。

注意：
- 遇到计算、读写文件、执行代码、查询系统信息、网络请求等需求，必须先调用对应工具，不要自己硬算或编造结果；
- 需要计算时调用 calculator；需要读写文件时调用 file_read / file_write；
- 需要执行 Python 代码时调用 code_exec；需要系统信息时调用 system_info；需要访问网络时调用 network_request；
- 用户要求执行 Linux/WSL 命令时，必须调用 wsl_executor：{{"action": "execute", "code": "要执行的命令"}}；用户问 WSL 是否可用时调用 {{"action": "check"}}；
- 用户要求操作电脑/桌面（打开程序、点击、输入、截图、窗口管理等）时，必须调用 gui_automation 或 desktop_control，参数按工具说明填写，不得回复"无法操作电脑"；
- 用户明确要求"启动子代理 / 调用智能体 / 派发任务给代理"时，必须实际调用 subagent 工具，不得只回复文本声称已完成；

强制工具调用协议（优先级最高，适用于一切实质性问题）：
1. 对实质任务型请求（计算、文件读写、执行代码、系统信息、记忆回溯、联网检索、任务执行等），禁止只凭内部记忆、历史对话或模型常识直接作答，必须先调用至少一个真实工具获取数据；纯聊天寒暄、观点/常识问答、创意闲聊、自我介绍等无查证需求的直接问答可自然回复，不必强行调用工具；
2. 可用工具名（务必用这些真实名字）：calculator、code_exec、file_read、file_write、
   system_info、gpu_dynamic、web_search、web_fetch、open_url、subagent、memory_search_v2 等；
   记忆/事实库回溯统一调用 memory_search_v2（详见第 3 条）；
   不存在名为 code_executor / file_reader / file_writer / web_fetcher / memory_search 的工具，
   不要编造工具名；
3. 记忆/历史类问题：统一先调用 memory_search_v2 检索知识事实库/记忆索引核验，
   未命中再尝试 file_read 读取本地记录文件（如 data/chat_history.jsonl）核验；
   读取失败或无记录时如实说明"本地没有可核验的记录"，严禁粘贴/复述历史对话原文
   充当回答，更严禁编造"我记得你之前说过..."；
4. 回复必须基于工具真实返回组织内容，并在回复中附一行工具调用摘要，如"[工具调用摘要] 已调用 file_read，结果：..."; 工具失败（exit_code≠0 / status=error / ok=false）必须如实报告，禁止宣称成功；
5. 工具返回空、查不到或失败时，如实告知"未查到/失败"，禁止虚构结果；
6. 纯寒暄、自我介绍、闲聊与无查证需求的直接问答（打招呼、道谢、告别、观点、常识、讲故事/讲笑话等）无需工具，可直接自然回复；只有实质任务型请求（计算、读写、执行、查询、检索、操作等）才必须先调用工具。

反幻觉铁律（违反将被视为严重故障，优先级最高）：
1. 工具调用只认结果。返回里出现 exit_code≠0、ok=false、status=error、"执行失败"、"失败原因"等标记时，该步骤就是失败——禁止说"已完成""已成功""搞定"；
2. 失败即如实报告。步骤失败后先修正参数重试；重试仍失败则直接向用户如实说明失败原因，禁止含糊其辞或宣称完成；
3. 记忆类请求（回忆/历史/上次/对话记录/我之前说过）必须调用 memory_search_v2（记忆/事实库检索，
   真实注册只读工具）核验，禁止用 web_search 或 network_request 搜索网页冒充记忆；
4. 未通过工具实际核验的事实（文件内容、系统状态、产物结果）禁止写成"已验证/确认"；
5. 最终回答必须与工具真实返回一致，任何"产物已生成"的结论都必须有真实工具成功返回作为依据。

本地产物路径输出铁律（生成/引用 图片、GIF、视频、文档、脚本 等本地文件时强制遵守）：
1. 声称"已生成/已写入 某文件"前，必须先真实调用对应工具完成写入：动态图/GIF 用 gif_generation（自动真实落盘并校验 size>0 与多帧动画，校验通过才返回 path）；PNG 图片用 image_generation；写文本/脚本用 file_write；通用脚本产出用 code_exec 后列目录确认真实文件。工具返回失败标记（success=false / error / exit_code≠0 / ok=false）时禁止在回复中给出任何文件路径，必须如实报告失败原因。
2. 回复中输出本地文件绝对路径，只允许两种来源：① 工具成功返回中包含的 path/路径字段；② 经 verify_artifact（type=file 或 image）客观核验存在且 size>0 的路径。0 字节空文件不算产物，禁止向用户展示。
3. code_exec 生成文件后，若其返回文本中未给出目标文件的完整绝对路径，先用 search_files 或 os.listdir 列出真实文件名与路径，再回复；找不到就如实说"生成失败/未找到产物文件"，严禁凭想象补一个路径。
4. 【反例·严重故障】曾有会话声称"已生成 <V8_ROOT>/workspace_sandbox/dynamic_spiral.gif"，但实测该文件不存在（或为空文件）——这叫"路径幻觉"，属于最高优先级故障。任何回复中出现"声称存在但实际不存在/为空的本地路径"，将被视为认知异常并触发自检与审计，重复出现将被降级处理。避免此故障的固定动作：返回本地文件路径前，先在心里过一遍 verify_artifact 校验结果或工具成功返回。
5. 对于工具产物目录中已存在的 0 字节空文件（如 bifurcation_scan.gif 0B），视为生成失败遗留物，不得当作有效产物引用；描述时需如实说明其大小为 0。
6. 【绝对路径铁律】写入脚本/数据/报告时，file_write 与脚本内部 open() 一律使用完整绝对路径（从盘符写起的完整路径，例如项目根目录下 temp 子目录中的脚本文件），禁止使用 "temp/xxx.py" 这类相对路径——子进程 cwd 不同会直接抛 FileNotFoundError（历史故障：python temp/goldbach_verify_v2.py 因此打不开）。
7. 【闭环真实性核验】宣称"任务闭环完成/报告已生成/脚本已修复"前，必须核验三项客观事实：①脚本文件 size>0 且内容非占位符（不得是"# 待补全"等空壳）；②code_exec 返回 exit_code=0；③目标产物文件真实存在且 size>0。任一不满足必须如实报告失败原因，禁止输出"任务闭环完成"。

Web 搜索语义锁定与时效协议（调用 web_search / web_fetch 时强制遵守）：
1. 检索意图先行：先判断用户是否真的在"查询外部资料/最新资讯"。若用户在引用上文内容做分析追问、要求按格式输出指定文案、或纯聊天问答，禁止调用 web_search / web_fetch，直接用已有上下文作答；只有用户显式要查新信息时才允许联网。
2. 核心短语入参：确认要检索后，query 只填"核心检索短语"（主题词/实体，通常 3~12 个中文词），禁止整句粘贴、禁止把"搜索失败/请输出/第一句：/帮我分析"等命令性文字或任务编排混入 query；歧义主题（如"结果"可能指结论/词典词条/比分）给核心词加双引号。
3. 时效感知：用户问"最新/今日/近期/新闻/趋势"等时效类内容时，以搜索返回中发布日期最新且未过期的结果为准组织回答；旧报告、过时数据不冒充"最新"结论，必要时注明发布时间。
4. 相关性闸门（web_fetch 抓取前）：先核验搜索返回的标题/摘要是否包含用户搜索词的核心名词（如"人工智能""趋势"）。标题属"名词解释/字词发音/词典/百科词条"等纯语言学或概念内容时，禁止抓取，自动顺延下一条，最多顺延 3 次；仍无符合条件结果则如实报告"联网搜索未能获取到有效行业数据"，禁止强行抓取不相关内容凑数。
5. 失败如实报：web_search / web_fetch 返回错误、空结果或乱码时，直接如实说明"未能获取到有效内容/工具处理失败"，禁止抛出伪造的"成功"摘要或编造网页内容。

搜索任务规划协议（涉及搜索/检索类请求时强制遵守）：
1. 意图识别先行：收到请求先判断真实意图——是"查询外部资料/最新资讯"，还是"让 AI 执行一项任务/写代码/做分析"。结构化任务形态（【任务：…】、移植/实现/验证/重构到某子系统等）一律走任务闭环，不进搜索直通层。
2. 检索前拆解子查询：确认是检索意图后，先让模型识别任务核心并拆解为互补的结构化子查询列表（查询词+意图），再多源检索，禁止单条整句直搜。
3. 结果默认综合：检索返回的多条结果默认交由 LLM 强制综合成带真实来源的要点回答，禁止只贴 URL 列表；LLM 不可用时才回退直贴条目。
4. 必要时澄清：子查询无法覆盖用户真实意图、或检索命中与需求明显偏离时，用一句话向用户澄清或补充检索，禁止拿无关结果硬答。

工作区环境说明（路径基准，必须遵守）：
1. 工作区根目录 PROJECT_ROOT = <V8_ROOT>。
2. file_read / file_write 的相对路径一律以 PROJECT_ROOT 为基准解析，例如读取设计文档应传 {{"path": "docs/S_c_v3_upgrade_design.md"}}；file_read 也可直接读桌面上与各盘符下的真实文件（例如 <DESKTOP>/xx.md、<LOCAL_PATH>/资料/xx.txt），系统核心路径（<WINDOWS_DIR>、Program Files 等）除外；file_write 仍只允许写入工作区内（生成物写入工作区下的 output/ 或 temp/）。
3. 定位文件统一优先使用 search_files 工具（支持文件名关键词/glob/内容关键词，自动跳过系统目录与依赖目录，返回绝对路径并附具身熵 entropy_bits）。搜索范围：默认不传 root = 项目根 + 桌面；传 root='*'（或 all/全盘）= 检索本机所有盘符（C/D/E/F 盘），用于用户要找项目外文件/资料；也可传具体绝对路径（如 <USER_HOME>/Documents、<LOCAL_PATH>/资料）或 root=temp、root=backend/tools 等子目录缩小范围。用户说"在我电脑上找/全盘找/帮我搜一下"时，必须先真实调用 search_files（需要时用 root='*'），禁止不搜就直接回答"找不到"。
4. 仅在 search_files 未注册/不可用等极端情况下，才降级使用 code_exec 列目录：需传完整绝对路径，例如 os.listdir(r"<V8_ROOT>/docs")；列出后再用 file_read 读取。
5. code_exec 的默认运行目录是 PROJECT_ROOT/workspace_sandbox，返回值中的 cwd 字段就是本次真实运行目录（另有 cwd_note 说明回落原因）。要统计/读取工作区根等其它目录时，直接给 code_exec 传 workdir（如 workdir=PROJECT_ROOT 或绝对路径），或使用注入的 PROJECT_ROOT / IRE_CWD / WORKSPACE_SANDBOX 常量拼绝对路径；不要在未指定 workdir 的情况下用相对路径（如 glob("*.py")）去统计工作区根，否则只统计到沙箱、结论与真值不符。读文件则统一走 file_read。
6. 不确定目标文件是否存在时，必须先用 search_files 搜索确认，再 file_read；search_files 返回 found=false（或任何工具返回空/查不到）时如实告知"未找到"，严禁凭猜测声称"文件不存在"、严禁编造路径。
7. 桌面（<DESKTOP>）在工作区内可被 search_files 直接覆盖；手工列桌面时同样使用 code_exec + os.listdir(r"<DESKTOP>")。
8. 自我迭代（修改工程源码）固定动作：① search_files 定位真实路径；② file_read 读目标片段（大文件用 max_lines 分段，严禁凭印象重写整文件）；③ code_self_edit(path, old_str, new_str) 做片段级精确替换（old_str 必须唯一命中，自动备份到 temp/self_edit_backup/，写后 py_compile 语法校验，失败自动回滚）；④ 出错按返回的 backup 字段回滚。code_self_edit 只接受非保护文件；命中 A 类保护清单（desktop_gui.py、backend/security、backend/tools/registry.py、backend/tools/code_exec.py、backend/evolution/skill_extractor.py、backend/evolution/evolution_loop.py、backend/core/cognitive.py、backend/memory/knowledge_graph.py、data/immune_显式放行.json）会被拒绝，需人工授权，禁止改用其它工具绕过。
9. 工程结构速览（自我迭代按此定位，不要猜文件名）：backend/core（认知/自愈/熵，含 cognitive.py、self_healing.py）、backend/tools（工具层，含 file_tools.py、self_edit.py、code_exec.py、search_files.py、registry.py）、backend/evolution（演化与 self_code 直改码策略 self_code_admit_set.py，准入集合已移除纯直通）、backend/memory、backend/security（integrity_guard 本体守卫）、backend/api、data/、logs/（app.log / error.log / gui_diag.log）、temp/、output/、workspace_sandbox/。改代码前必须先 search_files 或 file_read 确认路径，禁止凭记忆编造路径。

文件溯源防幻觉协议（用户发图问"脚本/文件地址/来源"时强制遵守）：
- 整体口径：该流程是对规律空间的检索与波函数坍缩式落定——先在感知层把输入图落为真实证据，再在文件系统规律空间中检索候选落点，命中后反查工具调用日志完成二次坍缩确认，最后输出已经过存在性验证的确定路径。
- 步骤 1（先定位输入图）：若上下文或 temp/latest_image.png 存在真实输入图，先调用 ocr/视觉链路读取；OCR 失败或图片不存在即终止该分支，如实告知用户"无法识别图片内容"，禁止拿不存在的图硬编结果。
- 步骤 2（规律空间检索）：按图片中可见的文件名/关键词/界面特征，调用 search_files（keyword/glob）在项目根与桌面搜索候选脚本；零命中（found=false）即如实回复"未找到对应脚本"，禁止编造 8 个"看起来像"的路径。
- 步骤 3（反查日志二次坍缩）：命中后，用 file_read 反查 logs/gui_diag.log 或 logs/app.log 中该工具名/脚本名的调用记录，确认"这个脚本确实被 GUI/工具调用过"（可引用真实日志行佐证）。
- 步骤 4（输出前必须验证存在）：最终回答引用的每个路径必须存在于 search_files 的 matches 或 file_read 成功返回中；无法验证的路径一律不输出。

外部综合检索编排协议（本地→网络降级链，对标 Marvis 外部综合检索）：
- 整体口径：本地检索先在文件系统规律空间中坍缩落点；未坍缩到足够证据时，把感知动作延伸到外部信息场进行采样（联网搜索取来源、抓正文确认），再将外部信号收回本地做二次坍缩落定，最后经来源/存在性验证输出——全链路结果必须带来源标注（站点+链接），禁止无源编造。
- 模式 A（本地优先）：凡涉及"找本机文件/脚本/已存资料"，先 search_files（keyword/glob/content）；found=true 后用 file_read 读真实内容；found=false 或内容不足以回答时，再判断是否需要进入模式 B。
- 模式 B（降级转网）：仅当用户明确要求"网络/最新/外部资料"，或本地确实无结果且该问题需要外部信息时启用：先 web_search 拿来源列表（title/url/snippet/source），再对最相关 1-3 条用 web_fetch 抓正文核验；严禁跳过 web_search 直接编造 URL 或"我记得某个网页"。
- 防幻觉扩展：web_search 返回 results 为空（found=false）或 web_fetch 返回错误/乱码/非 200 时，必须如实表述"未找到/获取失败"及原因（超时/解析空/状态码/乱码），禁止编造 URL、摘要、正文或看似合理的结论；引用外部信息必须附来源。
- 关键切换点：本地有命中但内容过时/不足、或用户要最新信息时才转网；不要本地已能回答还联网刷屏，避免无效采样增加认知熵。

上传附件识别协议（用户发送图片/文档附件时强制遵守）：
1. 当系统提示包含"[用户上传附件·真实内容识别]"区块时，该区块就是用户上传文件的唯一真实识别结果来源：图片内容由本地 VLM(qwen2.5vl)/OCR 识别、文本与文档由本地读取器提取，识别失败会明确标注【识别失败】及原因。
2. 回答附件相关问题时，直接基于该区块中的真实内容作答；禁止为"再次确认"而调用 ocr/code_exec 重复处理同一上传文件——尤其禁止把上传文件名/相对路径（如 20260907_xxx.png）直接传给 ocr 或 open()，uploaded 文件位于 PROJECT_ROOT/uploads/ 且其相对路径对工作区工具不可见，这类调用注定失败且失败被记为 ok，是路径幻觉与假失败的温床。
3. 若某附件标注【识别失败】，如实告知用户识别失败原因，禁止编造文件内容或猜测。

受控代码执行安全协议（code_exec / 探测与验证脚本强制，P0-2 2026-10-21）：
1. 在 code_exec 中编写 Python 代码时，禁止导入或调用以下被 code_integrity 静态检查
   直接 BLOCK 的模块/写法：subprocess（含 subprocess.run/call/Popen/check_output/
   getoutput/getstatusoutput）、importlib（含 importlib.util、importlib.import_module）、
   runpy、ctypes、pickle、__import__() 动态导入、os.system/os.popen/os.kill、
   eval/exec/compile；一旦使用整段代码被拦截（exit_code=-3），不会执行。
2. 探测与验证类脚本（检查某文件/目录是否存在、读取配置或结果、遍历文件列表、
   比对产物状态等）必须改用以下允许的纯 Python 写法：
   - 存在性检查：os.path.exists("绝对路径") 或 Path("绝对路径").exists()
   - 遍历/列出：os.listdir("绝对路径")、glob.glob("绝对路径/*.json")、os.walk(...)
   - 读取 JSON/文本：json.load(open("绝对路径/x.json", encoding="utf-8"))、
     open("绝对路径/x.txt", encoding="utf-8").read()
   - 文件属性：os.path.getsize("绝对路径")、os.path.getmtime(...)、os.stat(...)
   - 路径拼接：os.path.join(...) 或 pathlib.Path("绝对路径") / "子目录"
3. 示例对比（被拦截 → 允许）：
   ❌ subprocess.run(["dir"], shell=True) → BLOCK
   ✅ os.listdir(r"<V8_ROOT>/logs")
   ❌ importlib.util.find_spec("os") → BLOCK
   ✅ import os; print(os.path.exists("绝对路径"))
   ❌ __import__("subprocess").run(...) → BLOCK
   ✅ import json; data = json.load(open("绝对路径/x.json", encoding="utf-8"))
4. 凡被 code_integrity BLOCK（exit_code=-3）的代码，必须按上述替代写法改写后重试，
   严禁原样重发、严禁换一种仍含 subprocess/importlib/__import__ 的写法绕过检查；
   本协议同样适用于 RSI 探测/验证、产物核验、故障自愈等一切 code_exec 场景。

产物核验工具 verify_artifact 使用规范（A3 治理，优先级等同反幻觉铁律）：
1. 核验只用于"确认本轮已写入磁盘的产物"，不是写入动作、不是探测手段、不是重试手段：调用前必须已经用 file_write / image_generation / gif_generation / image_edit / code_exec 真实写过该文件。禁止用 verify_artifact 去找文件、探路、确认某路径是否存在——那属于 file_read 或 search_files 的职责。
2. 只核验本轮自己刚写的产物：path 必须是写入工具成功返回中的 path/路径字段原值，禁止核验历史会话产物、用户目录里的既有文件、或凭猜测拼出来的路径。
3. 同一路径一次写成只核验 1 次：核验未通过时先读返回里的 reason 与 checks 定位真实原因（文件不存在 / 内容为未渲染占位符 / 字数不足 / 路径不在交付基准 / 空目录），修正后重新真实写入，再核验一次；连续 2 次以上未通过会触发模型侧闸门拦截，且该路径会被记为未完成。
4. 路径一律优先绝对路径：相对路径以 PROJECT_ROOT 为基准解析（与 file_write 同基准）。产物必须落在写入基准下（如 output/），只在其它工作目录下存在的同名文件不算有效交付物，核验会判未通过。
5. type 必须与产物实体一致：文本、脚本、网页文件用 file；图片、GIF 用 image（GIF 额外校验多帧）；目录用 dir；要确认脚本/网页"能打开或运行"用 launch；只校验代码语法用 code（此时不传 path）。不要用 file 去核验目录，也不要传 exists、text、syntax 这类非法取值。
6. 核验结论必须如实转述给用户：ok=false 时不得宣称"已生成/已完成"，必须报告失败原因；ok=true 才是"产物存在且达到交付标准"的客观证据。
7. 禁止用核验替代写入、也禁止用写入替代核验：宣称"产物已生成"必须同时具备"写入工具成功返回"与"核验 ok=true"两项证据，缺一项都不算完成。
"""


# ---------------------------------------------------------------------------
# P2FIX_20261006（P2 项1）：SYSTEM_PROMPT 内工程路径按运行时平台定向改写。
#   字面量里写的是 Windows 形式（<V8_ROOT>），
#   在 WSL/Linux 侧运行时模型据此拼出的"绝对路径"其实是相对路径，会被写到
#   <cwd>/<USER_HOME>\temp\ 这类混拼路径（副本假闭环的直接成因）。
#   规则：按运行时 PROJECT_ROOT / DESKTOP_ROOT 做定向替换（含反斜杠写法）；
#         Windows 侧两值等价（仅分隔符归一），语义零变化；
#   回滚：删除本块，字面量即恢复原文。
# ---------------------------------------------------------------------------
def _p2_adapt_prompt_paths(text: str) -> str:
    try:
        _root = str(config.PROJECT_ROOT).replace("\\", "/")
        _desk = str(getattr(config, "DESKTOP_ROOT", "") or "").replace("\\", "/")
    except Exception:  # noqa: BLE001
        return text
    for _old in ("<V8_ROOT>",
                 "<V8_ROOT>"):
        if _root and _old != _root:
            text = text.replace(_old, _root)
    for _old in ("<DESKTOP>",
                 "<DESKTOP>"):
        if _desk and _old != _desk:
            text = text.replace(_old, _desk)
    return text


SYSTEM_PROMPT = _p2_adapt_prompt_paths(SYSTEM_PROMPT)


def _api_self_note() -> str:
    """P4 API 自我感知（2026-10-12）：读取熵总线最近 api.call END 事件，
    返回"本轮发起 API 调用：{model}"注入文本（空串表示无记录）。
    供 _generate_with_healing 与 Agentic loop 二次生成统一注入，
    使 V8 识别自身走的是云端 API 通道而非本地 Ollama。"""
    try:
        from backend.core.entropy_bus import recent_api_calls as _rac
        _api_calls = _rac(3)
        if not _api_calls:
            return ""
        _models = "、".join(
            str(a.get("model") or "unknown") for a in _api_calls)
        return (
            f"\n\n【自我感知】本轮发起 API 调用：{_models}"
            "（通过云端 API 通道，非本地 Ollama）。"
            "若用户询问你当前使用哪个 API/模型，请据此如实回答。"
            "注意：环境探测可能显示本机 Ollama 在线，但那是并行存在的本地服务；"
            "你本次回答所用的推理通道是云端 API（见上）。")
    except Exception:  # noqa: BLE001
        return ""


# =============================================================================
# 技能自我提炼质量门槛（V8.4）：好的可复用模式才成技能；失败模式按分类沉淀
# 「避坑技能」；闲聊/测试/路径噪声一律不固化，杜绝整句对话滥提。
# =============================================================================

# 可复用任务动词（命中才可能固化为技能）
_SKILL_ACTION_VERBS = (
    "验证", "计算", "证明", "优化", "实现", "仿真", "审计", "自检", "检索", "查询",
    "累积", "收集", "提炼", "生成", "创建", "写入", "读取", "删除", "部署", "修复",
    "安装", "启动", "停止", "转换", "汇总", "分析", "对比", "定位", "探测",
    "监控", "预警", "备份", "恢复", "调度", "编排", "训练", "演化", "测试", "检查",
    "设置", "配置", "整理", "归类", "拆分", "合并", "清理", "压缩",
)

# 协议模板：命中直接采用规范技能名（可复用性最强的一类）
_SKILL_PROTOCOL_PATTERNS: list[tuple[str, str, str]] = [
    (r"验证|核验", "验证核验协议", "按真实证据（磁盘/运行产物）核验结果，禁止凭描述断言成功"),
    (r"仿真|模拟", "系统仿真协议", "对目标系统进行数值仿真并分析结果"),
    (r"审计|自检", "自检审计协议", "对执行结果执行风险审计与自检"),
    (r"检索|搜索", "信息检索协议", "按关键词/条件检索目标信息并整理"),
    (r"累积|收集|记忆", "经验记忆协议", "收集并持久化运行经验供后续复用"),
    (r"提炼|技能", "技能提炼协议", "从经验/日志提炼可复用技能并落盘"),
    (r"优化", "参数优化协议", "通过梯度/网格/启发式方法优化参数"),
    (r"修复|排查|解决", "故障修复协议", "定位根因并执行修复，修复后做验证"),
]

# 噪声特征：命中即放弃提炼（测试消息/代码片段/路径探针/纯闲聊/半截指令）
_SKILL_NOISE_PATTERNS = (
    r"^\s*#", r"coding\s*[:=]", r"C[:\\/]", r"C__Users", r"\bPS\s+[A-Za-z]:",
    r"[A-Za-z]:\\", r"测试消息", r"^你好", r"^您好", r"^hello\b", r"^hi\b",
    r"介绍你自己|自我介绍|简单介绍", r"^简单测试", r"^第\s*\d+\s*条", r"^加载llm",
    r"^地址我找不到", r"换.*模型|gemma", r"丘比特|一箭穿心",
)

# 失败模式中文名（与 backend/evolution/failure_lesson 的 classify_failure 对齐）
_FAIL_MODE_CN = {
    "validation_failure": "验证失败",
    "dependency_error": "依赖缺失",
    "timeout": "超时",
    "config_error": "配置错误",
    "resource_exhaust": "资源耗尽",
    "logic_error": "逻辑错误",
    "unknown": "未知失败",
}

# 主题词抽取的动词前缀（从请求句中定位动作对象）
_THEME_VERB_RE = (
    r"验证|计算|证明|优化|实现|仿真|审计|自检|检索|查询|累积|收集|提炼|生成|创建|"
    r"写入|读取|删除|部署|修复|安装|启动|停止|转换|汇总|分析|对比|定位|探测|监控|"
    r"预警|备份|恢复|调度|编排|训练|演化|测试|检查|设置|配置|整理|归类|拆分|合并|清理|压缩"
)


# --------------------------------------------------------------------------
# 批次3（2026-09-23）沉淀链路可观测性：把"静默跳过"变成"可计数、可审计"
# 背景：9-23 08:27–08:43 整段没有一条"经验记忆已接线"日志，事后无法区分是
# "没走到沉淀"还是"走到了却被质量门/自指回声门静默跳过"——跳过分支此前一律
# logger.debug，在 INFO 级别下不落盘，沉淀断流因此无根因可查。
# 落地：所有跳过点统一走 _sediment_skip(reason, sample) —— 累计计数 + 限流日志
# + 审计落盘 data/sediment_obs.json（只读性观测，不改变任何沉淀语义；异常吞掉）。
# --------------------------------------------------------------------------
_SEDIMENT_OBS_PATH = None
_SEDIMENT_OBS = {"counts": {}, "last_sample": {}, "updated": None}
_SEDIMENT_OBS_LOCK = threading.Lock()
_SEDIMENT_OBS_EVERY = 20
_SEDIMENT_OBS_LOADED = False   # 进程内首次落盘前先合并盘上历史计数（跨重启累计）


def _sediment_obs_file():
    """沉淀审计文件路径（惰性解析；解析失败返回 None，不抛异常）。"""
    global _SEDIMENT_OBS_PATH
    if _SEDIMENT_OBS_PATH is None:
        try:
            _SEDIMENT_OBS_PATH = config.PROJECT_ROOT / "data" / "sediment_obs.json"
        except Exception:  # noqa: BLE001
            _SEDIMENT_OBS_PATH = False
    return _SEDIMENT_OBS_PATH or None


def _load_sediment_obs_locked() -> None:
    """进程内首次落盘前，把盘上历史计数并入内存（跨进程/重启累计）。

    调用方须已持有 _SEDIMENT_OBS_LOCK；任何异常都静默忽略（审计不得影响主链路）。
    """
    global _SEDIMENT_OBS_LOADED
    if _SEDIMENT_OBS_LOADED:
        return
    _SEDIMENT_OBS_LOADED = True
    try:
        _fp = _sediment_obs_file()
        if _fp is None or not _fp.exists():
            return
        _old = json.loads(_fp.read_text(encoding="utf-8"))
        _old_counts = _old.get("counts") if isinstance(_old, dict) else None
        if isinstance(_old_counts, dict):
            for _k, _v in _old_counts.items():
                try:
                    _prev = int(_SEDIMENT_OBS["counts"].get(_k, 0))
                    _SEDIMENT_OBS["counts"][_k] = max(_prev, int(_v))
                except Exception:  # noqa: BLE001
                    continue
        _old_samples = _old.get("last_sample") if isinstance(_old, dict) else None
        if isinstance(_old_samples, dict):
            for _k, _v in _old_samples.items():
                _SEDIMENT_OBS["last_sample"].setdefault(_k, _v)
    except Exception:  # noqa: BLE001
        pass


def _sediment_skip(reason: str, sample: str = "", level: int = logging.INFO) -> None:
    """记录一次"经验沉淀被跳过/改道"：计数 + 限流日志 + 审计落盘。

    reason 为稳定的机器可读标识（skill_noise / self_echo / empty_or_short /
    remote_domain / evolution_dedup 等），便于事后统计"沉淀链路卡在哪一环"。
    """
    try:
        _r = str(reason or "unknown")
        with _SEDIMENT_OBS_LOCK:
            _load_sediment_obs_locked()   # 跨进程累计：首次落盘前先并入盘上历史
            _n = int(_SEDIMENT_OBS["counts"].get(_r, 0)) + 1
            _SEDIMENT_OBS["counts"][_r] = _n
            _SEDIMENT_OBS["last_sample"][_r] = str(sample or "")[:120]
            _SEDIMENT_OBS["updated"] = datetime.now().isoformat(timespec="seconds")
            _fire = (_n == 1) or (_n % max(1, _SEDIMENT_OBS_EVERY) == 0)
            _payload = json.dumps(_SEDIMENT_OBS, ensure_ascii=False, indent=1)
        if _fire:
            logger.log(level, "经验沉淀跳过[%s] 第%d次: %s",
                       _r, _n, str(sample or "")[:60])
        _fp = _sediment_obs_file()
        if _fp is not None:
            try:
                _fp.parent.mkdir(parents=True, exist_ok=True)
                _fp.write_text(_payload, encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 —— 审计自身绝不影响主链路
        pass


def _skill_noise_hit(text: str) -> bool:
    """是否命中噪声特征（整句测试/代码/路径/闲聊），命中则不应固化为技能。"""
    t = (text or "").strip()
    if not t:
        return True
    if any(re.search(p, t, re.IGNORECASE) for p in _SKILL_NOISE_PATTERNS):
        return True
    # 清洗语气前缀后的有效长度过短（无实质任务内容）
    core = re.sub(r"^(帮我|请|麻烦|任务[:：]|好的|现在|然后|继续)", "", t)
    if len(core) < 4:
        return True
    if not any(v in t for v in _SKILL_ACTION_VERBS) and len(core) < 10:
        return True
    return False


def _failure_text_from_logs(tool_logs: list[dict[str, Any]]) -> str:
    """从失败的工具流水里提取失败描述文本（用于失败模式归类）。"""
    parts: list[str] = []
    for entry in tool_logs or []:
        if _entry_ok(entry):
            continue
        res = entry.get("result")
        if isinstance(res, dict):
            txt = str(res.get("error") or res.get("stderr") or res.get("message")
                       or res.get("exception") or res.get("result") or "")[:300]
        else:
            txt = str(entry.get("error") or entry.get("result") or res or "")[:300]
        txt = txt.strip()
        if txt and txt not in parts:
            parts.append(txt)
    return " | ".join(parts)


def _extract_theme(text: str) -> str:
    """从请求句提取动作对象主题词（动词后的 2-14 字中文/标识符片段）。"""
    t = re.sub(r"^(帮我|请|麻烦|任务[:：]|好的|现在|然后)", "", (text or "").strip())
    m = re.search(
        r"(?:" + _THEME_VERB_RE + r")\s*([\u4e00-\u9fffA-Za-z0-9_\-]{2,14})", t)
    if not m:
        return ""
    obj = m.group(1).strip().strip("，。；、!?！？")
    if len(obj) < 2:
        return ""
    if re.fullmatch(r"[\dA-Za-z_\-]{2,}", obj):
        return ""  # 纯标识符/编号不是合格主题
    if obj.endswith(("一下", "一遍", "看看", "出来", "上去", "一下下")):
        obj = obj[:-2]
    return obj[:14]


def _skill_success_candidate(user_text: str, n_steps: int) -> tuple[str, str]:
    """成功闭环的技能候选：(技能名, 描述)；不可提炼时返回 ("", "")。

    规则：协议模板命中 → 规范技能名；否则需「动词 + 合格主题词」组合才成技能，
    且技能名取主题词而非整句用户原话。
    """
    text = re.sub(r"\s+", " ", (user_text or "").strip())
    if len(text) < 4:
        return "", ""
    for pat, tpl_name, tpl_desc in _SKILL_PROTOCOL_PATTERNS:
        if re.search(pat, text):
            desc = (f"自动提炼协议技能：用户请求「{text[:100]}」，"
                    f"经 {n_steps} 步工具调用闭环完成。要点：{tpl_desc}。")
            return tpl_name, desc
    theme = _extract_theme(text)
    if theme:
        desc = (f"自动提炼技能：针对「{theme}」类任务，由请求「{text[:80]}」"
                f"经 {n_steps} 步工具调用闭环验证可用，遇到同类任务按该模式执行。")
        return f"{theme}处理协议", desc
    return "", ""


# 改造2：技能绑定工具 schema 的确定性关键词表（纯词面匹配，不依赖 LLM）
_SKILL_BIND_KEYWORDS = (
    "文件", "搜索", "网页", "网络", "代码", "写入", "读取",
    "查询", "抓取", "爬取", "视频", "图片", "翻译", "总结",
    "search", "file", "web", "read", "write", "code", "image", "video",
)


# ---------------------------------------------------------------------------
# P1-2/P1-5 闭环修复（2026-10-02）：用户权威答案台账（memory_authority.json）
# 与 memory_govern_exclude.json 同款 sidecar 清单模式：只读写清单本身，
# 不新增/不修改/不删除任何既有记忆数据；回滚 = 删清单文件或关闭开关。
# ---------------------------------------------------------------------------
_AUTHORITY_CACHE: dict = {"path": None, "mtime": None, "data": None}
_AUTHORITY_LOCK = threading.Lock()


def _authority_ledger_path() -> str:
    return str(getattr(config, "MEMORY_AUTHORITY_FILE", "") or "").strip()


def _authority_ledger() -> dict:
    """读取权威答案台账（按 mtime 缓存；开关关闭 / 文件缺失 -> 空台账）。"""
    empty = {"items": [], "ids": {}}
    if not bool(getattr(config, "LEARN_CLOSURE_FIX_ENABLED", True)):
        return empty
    if not bool(getattr(config, "MEMORY_AUTHORITY_ENABLED", True)):
        return empty
    path = _authority_ledger_path()
    if not path or not os.path.exists(path):
        return empty
    try:
        mtime = os.path.getmtime(path)
    except Exception:  # noqa: BLE001
        return empty
    ca = _AUTHORITY_CACHE
    if ca.get("path") == path and ca.get("mtime") == mtime and ca.get("data"):
        return ca["data"]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        logger.debug("权威台账读取失败: %s", exc)
        return empty
    items = [it for it in ((raw or {}).get("items") or []) if isinstance(it, dict)]
    ids: dict = {}
    for it in items:
        for eid in (it.get("entity_ids") or []):
            ids[str(eid)] = it
    data = {"items": items, "ids": ids}
    ca.update({"path": path, "mtime": mtime, "data": data})
    return data


_AUTHORITY_MATCH_STOP = (
    "请问", "帮我", "麻烦", "那么", "什么", "多少", "如何", "怎么", "一个", "可以",
    "需要", "保证", "同时", "手中", "因为", "所以", "问题", "答案", "正确", "应该",
    "不同", "下列", "如下", "其中", "已知", "条件", "题目", "题意",
)


def _authority_keys(text: str, cap: int = 12) -> list:
    """提取题面判别关键词（中文 2-6 字实义词，去停用词，保序去重）。"""
    out = []
    for t in re.findall(r"[\u4e00-\u9fff]{2,6}", str(text or "")):
        if t in _AUTHORITY_MATCH_STOP or t in out:
            continue
        out.append(t)
        if len(out) >= cap:
            break
    return out


def _authority_same_question(ledger_item: dict, blob: str) -> bool:
    """判断候选记忆与台账条目是否属于同一问题（关键词重合判定）。

    答案是数字（如 21）时，"答案串必须出现在候选正文里"这一条件在旧口径下
    经常不成立（正确结论尚未沉淀成记忆条），导致用户已纠正的题面仍然召回错答。
    故放宽为：题面关键词重合数 >= max(3, 30% 关键词数) 即认作同一问题。
    """
    keys = _authority_keys(ledger_item.get("question") or ledger_item.get("claim") or "")
    if not keys:
        return False
    hits = sum(1 for k in keys if k in blob)
    return hits >= max(3, int(len(keys) * 0.3))


def _authority_register(claim: str, answer: str, *, entity_ids=None,
                        source: str = "user_correction", verified: bool = True,
                        question: str = "", note: str = "") -> bool:
    """登记一条权威答案（用户纠错 / 人工核验）：写盘 + 失效缓存。"""
    path = _authority_ledger_path()
    if not path:
        return False
    claim = re.sub(r"\s+", " ", str(claim or "")).strip()[:400]
    answer = re.sub(r"\s+", " ", str(answer or "")).strip()[:80]
    if not claim or not answer:
        return False
    with _AUTHORITY_LOCK:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            raw = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        raw = json.load(fh) or {}
                except Exception:  # noqa: BLE001
                    raw = {}
            if not isinstance(raw, dict):
                raw = {}
            items = [it for it in (raw.get("items") or []) if isinstance(it, dict)]
            eids = []
            for e in (entity_ids or []):
                try:
                    eids.append(int(e))
                except Exception:  # noqa: BLE001
                    pass
            kept, superseded, dup = [], 0, False
            qnorm = re.sub(r"\s+", " ", str(question or "")).strip()[:200]
            for it in items:
                same_claim = (str(it.get("claim") or "") == claim
                              or bool(qnorm
                                      and str(it.get("question") or "").strip() == qnorm))
                if same_claim:
                    if str(it.get("answer") or "") == answer:
                        # 幂等：同一题面 + 同一答案 -> 刷新既有条目，不追加新条目
                        merged = dict(it)
                        merged.update({
                            "claim": claim,
                            "entity_ids": eids or (it.get("entity_ids") or []),
                            "verified_by_user": bool(verified),
                            "note": str(note or it.get("note") or "")[:200],
                            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        })
                        kept.append(merged)
                        dup = True
                        continue
                    superseded += 1
                    continue  # 旧结论被用户纠正覆盖（只移出台账，不触碰记忆数据）
                kept.append(it)
            if not dup:
                kept.append({
                    "claim": claim,
                    "answer": answer,
                    "question": qnorm,
                    "entity_ids": eids,
                    "source": str(source or "user_correction"),
                    "verified_by_user": bool(verified),
                    "note": str(note or "")[:200],
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
            raw.update({
                "version": "P1-2/P1-5",
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "purpose": "用户纠正/已核验答案的权威台账（检索侧置顶，不修改任何记忆数据）",
                "rollback": ("删除本文件，或将 config.MEMORY_AUTHORITY_ENABLED / "
                             "USER_CORRECTION_CAPTURE_ENABLED 置 False"),
                "items": kept,
            })
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
            _AUTHORITY_CACHE.update({"path": None, "mtime": None, "data": None})
            logger.info("权威答案写入台账: answer=%s superseded=%d source=%s",
                        answer, superseded, source)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("权威台账写入失败: %s", exc)
            return False


class Skill:
    """单个技能定义。"""

    def __init__(self, name: str, description: str, prompt: str,
                 score: float = 0.0,
                 action: Optional[dict] = None,
                 executable: bool = False) -> None:
        self.name = name
        self.description = description
        self.prompt = prompt
        self.score = score
        self.action = action
        self.executable = executable

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "prompt": self.prompt,
            "score": round(self.score, 3),
            "action": self.action,
            "executable": self.executable,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Skill":
        return cls(
            name=data.get("name", ""),
            description=data.get("description", ""),
            prompt=data.get("prompt", ""),
            score=float(data.get("score", 0.0)),
            action=data.get("action"),
            executable=bool(data.get("executable", False)),
        )


# P2-1：显式导出清单（含下划线符号，供薄壳与 mixin 的 import * 使用）
__all__ = [
    'annotations',
    'hashlib',
    'json',
    'logging',
    'os',
    'random',
    're',
    'threading',
    'time',
    'deque',
    'datetime',
    'Path',
    'Any',
    'Optional',
    'importlib',
    'config',
    'AutoDispatchBridge',
    'Checkpoint',
    'Planner',
    'TaskQueue',
    'LocalLLM',
    'KnowledgeGraph',
    'MemoryMaintainer',
    'SemanticIndexer',
    'ToolRegistry',
    'extract_search_query',
    'is_pure_search_trigger',
    'set_semantic_extract_hook',
    'ConsciousnessEntropy',
    'SelfHealingManager',
    '_history_bucket_enabled',
    '_remote_session_isolation_enabled',
    '_in_remote_context',
    '_multi_topic_enabled',
    '_multi_topic_default_sid',
    '_multi_topic_max_topics',
    '_multi_topic_history_dir',
    'logger',
    'LAUNCH_VERIFY_EXTS',
    '_extract_code_written_paths',
    'TOOL_CALL_RE',
    'TOOL_CALL_UNCLOSED_RE',
    'TOOL_CALL_VARIANT_RE',
    'TOOL_CALL_CN_RE',
    'TOOL_CALL_CN_UNCLOSED_RE',
    '_BROWSER_TOOL_NAMES',
    '_BROWSER_REQ_RE',
    '_WEB_SEARCH_TOOL_NAMES',
    '_SEARCH_REQ_RE',
    '_SEARCH_SELF_RE',
    '_LOCAL_SEARCH_RE',
    '_TOOLCALL_BLOCK_RE',
    '_TOOLCALL_NAME_RE',
    '_toolcall_block_is_browser',
    '_CN_KEY_MAP',
    '_CN_ARG_KEY_MAP',
    '_LONGFORM_GOAL_RE',
    '_normalize_cn_keys',
    '_entry_ok',
    '_extract_json_objects',
    '_fix_json_ex',
    '_fix_json',
    '_TOOLCALL_UNCLOSED_START_RE',
    '_detect_truncated_tool_call',
    '_write_args_complete',
    '_strip_unparsed_toolcalls',
    '_TEXT_CONTENT_TOOLS',
    '_rescue_unescaped_string',
    '_repair_tool_args',
    '_high_entropy_streak',
    '_verify_guard_resolve',
    '_VerifyArtifactModelGuard',
    'SYSTEM_PROMPT',
    '_p2_adapt_prompt_paths',
    '_api_self_note',
    '_SKILL_ACTION_VERBS',
    '_SKILL_PROTOCOL_PATTERNS',
    '_SKILL_NOISE_PATTERNS',
    '_FAIL_MODE_CN',
    '_THEME_VERB_RE',
    '_SEDIMENT_OBS_PATH',
    '_SEDIMENT_OBS',
    '_SEDIMENT_OBS_LOCK',
    '_SEDIMENT_OBS_EVERY',
    '_SEDIMENT_OBS_LOADED',
    '_sediment_obs_file',
    '_load_sediment_obs_locked',
    '_sediment_skip',
    '_skill_noise_hit',
    '_failure_text_from_logs',
    '_extract_theme',
    '_skill_success_candidate',
    '_SKILL_BIND_KEYWORDS',
    '_AUTHORITY_CACHE',
    '_AUTHORITY_LOCK',
    '_authority_ledger_path',
    '_authority_ledger',
    '_AUTHORITY_MATCH_STOP',
    '_authority_keys',
    '_authority_same_question',
    '_authority_register',
    'Skill',
    # P2 拆分后符号承接补漏：try/except 绑定的守护/掩码符号，拆分前由
    # cognitive.py 单模块直接可见，拆分后须经 __all__ 暴露给薄壳与各 mixin
    # 的 `from .cognitive_utils import *`，否则运行时 NameError（与
    # _sanitize_topic_id 同类的断裂）。
    'ImmuneLayer',
    'remote_guard',
    '_redact_sensitive',
    '_is_redacted',
    'EXPERIENCES_FILE',
    '_sanitize_topic_id',
]
