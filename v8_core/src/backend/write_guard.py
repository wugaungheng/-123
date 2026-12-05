"""D2 写入护栏（2026-09-23，P3 缺陷修复批次）——非 A 类旁路模块。

背景（端到端验收暴露的高优先缺陷 D2）：
    P1-3 自动续跑兜底 + 闭环收口链路在「未核验交付路径」分支下，把**提示词片段**
    当成 path / content 直接喂进 file_write 写入链路，结果把 P0-② 的取证档案
    logs/exec_failures.jsonl 整体覆盖成一段自然语言（实测 541 字节），
    取证档案被摧毁 → P0-② 再也无法回答「190 次失败是否同一错误」。

本模块在 ToolRegistry.call 的**最外层**加三道写入护栏（A 类文件零改动）：

    ① 路径实体校验：写入路径必须来自上下文中的真实文件实体（文件名形态）。
       命中占位符（file_path / 待修改文件路径 / 目标路径…）、含中文标点或
       超长/带空格的句子式名字、含调度指令词 → 判定「把提示词当 path」，拦截。
    ② 内容实体校验：内容若是提示词指令片段（自动续跑 / 不要停在等待态 /
       请基于已完成进度… 指纹）且处于片段量级（无标题、字数很小）→ 判定
       「把提示词当 content」，拦截；文档量级（含 Markdown 标题或字符数较大）
       的正文不拦，避免误伤正常报告。
    ③ 档案防覆盖：logs/*.jsonl、logs/**/*.log、data/*.json(l)、
       memory/**/*.jsonl、backend/security/immune_config.json 等档案类目标
       一律禁写（含 append）；logs/ 下**已存在**的文件禁止整体覆盖写。
       保护 P0-②/P0-③/P1 各取证与审计档案。

拦截方式：**不抛异常**，直接返回与 registry.call 同构的 error 条目
（status="error"、result.error 给出明确原因与修复建议、write_guard_blocked=True），
保证上游（cognitive 收口 / LLM 工具循环 / 自动续跑兜底）沿既有「工具失败」
路径优雅降级——既不产生假闭环，也不会把主链路打崩。

回滚（无需改源码）：
    config.WRITE_GUARD_ENABLED = False        （总开关）
    或 data/write_guard.json -> "enabled": false（热生效）
"""

from __future__ import annotations

import fnmatch
import functools
import json
import logging
import os
import re
import time
from typing import Any

from . import config
__all__ = ["is_enabled", "is_protected_archive_target", "check", "blocked_entry", "install_registry_hook", "status"]

logger = logging.getLogger("ire_agi.write_guard")

# ---------------------------------------------------------------------------
# 外置策略默认值（data/write_guard.json 覆盖；改文件即热生效）
# ---------------------------------------------------------------------------
_DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    # 受本护栏管辖的写类工具（与 risk_guard._FILE_WRITE_TOOLS 对齐 + 代码自改工具）
    "write_tools": ["file_write", "file_edit", "write_file", "config_write",
                    "code_self_edit"],
    # 从工具参数里取「写入目标路径」的键名（按顺序取第一个非空）
    "path_keys": ["path", "file_path", "target", "dest", "output_path"],
    # 从工具参数里取「写入内容」的键名
    "content_keys": ["content", "text"],
    # 占位符标记（出现在文件名里即判定非真实实体）
    "placeholder_markers": [
        "待修改文件路径", "待写入文件路径", "待写入路径", "待生成文件路径",
        "目标文件路径", "目标路径", "相关文件路径", "截图文件路径",
        "文件路径", "输出路径", "保存路径", "文件名称", "文件名",
        "待定", "示例路径", "xxxx", "your_file", "your-file",
        "<path>", "{path}", "$path", "%path%",
    ],
    # 纯占位名（文件名主干精确等于其一 → 判定占位）
    "placeholder_names": [
        "file_path", "filepath", "path", "filename", "file_name", "file",
        "output_path", "target", "out", "文件", "文件名", "路径", "目标文件",
    ],
    # 内容里的「调度指令指纹」（提示词片段特征）
    "directive_fingerprints": [
        "[自动续跑", "自动续跑兜底", "不要停在等待态", "请基于已完成进度",
        "继续推进剩余部分", "未核验交付路径", "闭环绑定新增失败",
        "人工下一步建议", "risk_guard 拒绝未归类工具", "预算耗尽",
    ],
    # 指令式措辞（片段量级内容二次判定）
    "instruction_regex": (
        r"(请基于|自动续跑|不要停在|继续推进|未核验|等待人工|人工下一步|"
        r"本轮任务|剩余部分|交付审计|核验证据)"),
    # 判定阈值：内容长度 >= document_scale_chars 视为文档量级（不拦）
    "document_scale_chars": 1500,
    # 指纹命中且内容长度 <= fragment_scale_chars 且指纹靠前 → 判为提示词片段
    "fragment_scale_chars": 1000,
    # 护栏 ④（P3 复验补强）：任务片段 / 极短指令残句
    # 内容 <= task_fragment_max_chars 且是「当前任务文本」的子串（去空白归一化）→ 判为提示词片段
    "task_fragment_max_chars": 120,
    "task_fragment_min_chars": 4,
    # 任务文本提供者（module:attr）：模块**已导入**时读取其 history 最后一条 user 消息
    "task_text_providers": ["backend.api.server:core"],
    # 任务文本不可得时的兜底：内容 <= short_instruction_max_chars 且命中指令尾词 → 判为指令残句
    "short_instruction_max_chars": 60,
    "short_instruction_regex": (
        r"(写完|为止|分章节|不要停|停在等待|等待态|请继续|继续推进|剩余部分|"
        r"未核验|交付审计|核验证据|自动续跑|兜底提示|预算耗尽|接续写)"),
    # 单个文件名主干长度上限（超过判定为句子/自然语言）
    "max_basename_chars": 100,
    # 档案类目标 glob（相对工程根，正斜杠、大小写不敏感）：一律禁写（含 append）
    "archive_globs": [
        "logs/*.jsonl",
        "logs/**/*.jsonl",
        "logs/*.log",
        "logs/**/*.log",
        "data/*.json",
        "data/*.jsonl",
        "memory/*.jsonl",
        "memory/**/*.jsonl",
        "backend/security/immune_config.json",
        # [PURGE-20261106] 原保护项（已废弃的免疫允许文件）删除：
        # 该机制整体拆除，文件不再存在，保留保护项只会造成残留引用。
    ],
    # 档案文件名保留名单（文件名主干精确命中即禁写，防「前缀被解析丢失」的兜底场景）
    "archive_basenames": [
        "exec_failures.jsonl", "delivery_audit.jsonl", "auto_resume.jsonl",
        "autopilot_audit.jsonl", "retry_guard.jsonl", "write_guard.jsonl",
        "self_edit_policy.jsonl", "kpi_snapshot.jsonl",
    ],
    # 护栏 ⑤（D3 修复，2026-09-23）：未渲染占位符 / 指令残句落盘拦截。
    # 判定口径与 verify_artifact 完全同源（backend/tools/text_metrics.content_truth_reason），
    # 保证「写入侧拦得住」与「核验侧判得准」一致，不会一边拦一边放。
    "placeholder_guard_enabled": True,
    # 超过该字符数的内容跳过占位符巡检（大文档正文里出现 {{ }} 示例极常见，避免误伤；
    # 也控制单次写入的判定开销）
    "placeholder_guard_max_chars": 20000,
    # logs/ 下已存在文件的整体覆盖写禁令（防覆盖保护）
    "archive_overwrite_prefixes": ["logs/", "memory/evolution/"],
    # ------------------------------------------------------------------
    # INTERCEPT_FP_FIX_20261002：活动日志「追加写」例外
    # 误拦取证：logs/*.log 命中 archive_globs，旧逻辑对**追加**模式也一律拦，
    #   而运行日志的本质就是追加（模型侧补记日志/自检留痕被拦 → 重试空转）。
    # 现口径：追加模式下，logs/ 前缀内、且不属归档子目录、且文件名不在
    #   archive_basenames 保留名单的「活动日志」→ 放行；
    #   logs/security/archive/**（轮转归档）与取证档案（exec_failures.jsonl 等）
    #   的追加仍拦（防篡改留痕）；data/*.json、memory/*.jsonl 追加仍拦（状态库）。
    # 覆盖写（非追加）行为完全不变：仍按 archive_globs / overwrite_prefixes 拦。
    # 回滚：active_log_append_excepted=false（热生效）。
    # ------------------------------------------------------------------
    "active_log_append_excepted": True,
    "active_log_prefixes": ["logs/"],
    "archive_subdirs": ["logs/security/archive/"],
    # 审计日志（相对工程根）
    "audit_log": "logs/write_guard.jsonl",
}

_CN_SENTENCE_PUNCT = "，。、；：？！“”‘’（）【】《》〈〉…—～·「」『』；；"
_DIRECTIVE_IN_BASENAME_RE = re.compile(
    r"(不要|请基于|未核验|自动续跑|继续推进|下一步|等待态|剩余部分|交付|审计|核验)")


def _policy() -> dict[str, Any]:
    """读取外置策略（缺文件/坏 JSON 一律回退默认值；开关关闭即全放行）。"""
    pol = dict(_DEFAULT_POLICY)
    p = str(getattr(config, "WRITE_GUARD_POLICY_FILE", "data/write_guard.json")
            or "data/write_guard.json")
    path = p if os.path.isabs(p) else os.path.join(str(config.PROJECT_ROOT), p)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            pol.update({k: v for k, v in data.items() if not str(k).startswith("_")})
    except Exception:  # noqa: BLE001 —— 策略不可读不影响主链路（用默认值）
        pass
    if not bool(getattr(config, "WRITE_GUARD_ENABLED", True)):
        pol["enabled"] = False
    return pol


def is_enabled() -> bool:
    return bool(_policy().get("enabled"))


def _abs_target(raw: Any) -> str:
    """写入目标绝对化（相对路径以工程根为基准；剥引号、展开环境变量）。"""
    s = str(raw or "").strip().strip('"').strip("'")
    if not s:
        return ""
    try:
        s = os.path.expandvars(os.path.expanduser(s))
    except Exception:  # noqa: BLE001
        pass
    if not os.path.isabs(s):
        s = os.path.join(str(getattr(config, "PROJECT_ROOT", ".")), s)
    try:
        return os.path.abspath(s)
    except Exception:  # noqa: BLE001
        return s


def _rel_to_root(abs_path: str) -> str:
    """绝对路径 → 工程内相对路径（正斜杠小写无关）；工程外返回空串。"""
    try:
        root = os.path.abspath(str(getattr(config, "PROJECT_ROOT", ".")))
        rel = os.path.relpath(abs_path, root)
    except Exception:  # noqa: BLE001
        return ""
    if rel.startswith(".."):
        return ""
    return rel.replace("\\", "/")


# ---------------------------------------------------------------------------
# 护栏 ①：路径实体校验
# ---------------------------------------------------------------------------
def _path_entity_reason(raw_path: Any, pol: dict[str, Any]) -> str:
    s = str(raw_path or "").strip()
    if not s:
        return "path_empty"
    if any(ch in s for ch in ("\n", "\r", "\t")):
        return "path_contains_control_char"
    if re.search(r"\s{2,}", s):
        return "path_contains_whitespace_run"
    base = os.path.basename(s.replace("\\", "/").rstrip("/"))
    if not base:
        return "path_is_directory_only"
    stem = os.path.splitext(base)[0]
    low = base.lower()
    for marker in pol.get("placeholder_markers") or []:
        m = str(marker or "").strip()
        if m and m.lower() in low:
            return f"path_placeholder_marker:{m}"
    names = {str(x).lower() for x in (pol.get("placeholder_names") or [])}
    if low in names or stem.lower() in names:
        return f"path_placeholder_name:{base}"
    if any(ch in base for ch in _CN_SENTENCE_PUNCT):
        return "path_contains_natural_language_punct"
    if len(base) > int(pol.get("max_basename_chars") or 100):
        return "path_basename_too_long"
    if _DIRECTIVE_IN_BASENAME_RE.search(stem):
        return "path_contains_directive_text"
    if " " in base and (os.path.splitext(base)[1] == "" or len(base) > 40):
        return "path_basename_looks_like_sentence"
    return ""


# ---------------------------------------------------------------------------
# 护栏 ②：内容片段校验
# ---------------------------------------------------------------------------
def _content_reason(content: Any, pol: dict[str, Any]) -> str:
    if content is None:
        return ""
    text = str(content)
    n = len(text)
    if n == 0 or "\x00" in text:
        return ""
    doc_scale = int(pol.get("document_scale_chars") or 1500)
    frag_scale = int(pol.get("fragment_scale_chars") or 1000)
    head = text[:400]
    has_heading = bool(re.search(r"(?m)^\s{0,3}#{1,6}\s+\S", head))
    for fp_ in pol.get("directive_fingerprints") or []:
        fp = str(fp_ or "")
        if not fp or fp not in text:
            continue
        if n >= doc_scale:                       # 文档量级：正常报告，不拦
            return ""
        if has_heading and n >= 600:             # 带标题的中等篇幅文档，不拦
            return ""
        idx = text.find(fp)
        if n <= frag_scale and idx < 400:
            return f"content_is_prompt_fragment:{fp}"
    rx = str(pol.get("instruction_regex") or "")
    if rx and n <= 200:
        try:
            if re.search(rx, text):
                return "content_is_instruction_snippet"
        except re.error:
            pass
    return ""


# ---------------------------------------------------------------------------
# 护栏 ④：任务片段 / 极短指令残句校验
# ---------------------------------------------------------------------------
def _norm_ws(s: Any) -> str:
    try:
        return re.sub(r"\s+", "", str(s or ""))
    except Exception:  # noqa: BLE001
        return ""


def _current_task_text() -> str:
    """尽力取「当前任务文本」（最近一条用户消息）。

    只探测**已导入**的模块（不触发新导入，避免环状依赖）：默认读
    backend.api.server.core.history 中最后一条 role=user 的 content。
    取不到时返回空串，护栏退化为「极短指令残句」启发式判定。
    """
    import sys
    for spec in _policy().get("task_text_providers") or []:
        try:
            mod_name, _, attr = str(spec).partition(":")
            mod = sys.modules.get(mod_name)
            if mod is None or not attr:
                continue
            hist = getattr(getattr(mod, attr, None), "history", None)
            if not hist:
                continue
            for msg in reversed(list(hist)):
                if not isinstance(msg, dict):
                    continue
                if str(msg.get("role", "")) != "user":
                    continue
                c = msg.get("content")
                if isinstance(c, str) and c.strip():
                    return c
                if isinstance(c, list):
                    for part in c:
                        if isinstance(part, dict) and part.get("type") == "text":
                            t = str(part.get("text") or "")
                            if t.strip():
                                return t
        except Exception:  # noqa: BLE001
            continue
    return ""


def _content_task_fragment_reason(content: Any, pol: dict[str, Any]) -> str:
    """内容若是「当前任务文本的片段」或极短指令残句 → 拦截。

    取证场景（D2 同源路径，P3 复验暴露）：直通写文件链路会从任务句子里正则抽
    「内容」，当任务写成「…写入 output/x.md。分章节写完为止。」时抽出的 content
    就是任务尾巴「分章节写完为止」——写出 7 个字的指令残句，却被核验判为"已写入"。
    """
    if content is None:
        return ""
    text = str(content)
    if not text.strip() or len(text) > 4000:
        return ""
    text = text.strip()
    lo = len(_norm_ws(text))
    tmax = int(pol.get("task_fragment_max_chars") or 120)
    tmin = int(pol.get("task_fragment_min_chars") or 4)
    task = _current_task_text()
    if task and tmin <= lo <= tmax and _norm_ws(text) in _norm_ws(task):
        rx = str(pol.get("instruction_regex") or "")
        try:
            hit = bool(rx and re.search(rx, text))
        except re.error:
            hit = False
        if not hit:
            # P4-b：任务文本可得时同样套用「指令尾词」判定，避免两分支行为不一致
            # （L3 生产路径：任务文本存在 → 只走 instruction_regex，若未命中即放行，
            #  导致「分章节写完为止」这类指令残句仍被写出）
            srx1 = str(pol.get("short_instruction_regex") or "")
            try:
                hit = bool(srx1 and "\n" not in text and re.search(srx1, text))
            except re.error:
                hit = False
        if hit or lo >= 30:
            return f"content_is_task_fragment:{text[:40]}"
        return ""
    smax = int(pol.get("short_instruction_max_chars") or 60)
    if 0 < lo <= smax and "\n" not in text:
        srx = str(pol.get("short_instruction_regex") or "")
        try:
            m = re.search(srx, text) if srx else None
        except re.error:
            m = None
        if m:
            return f"content_short_instruction_snippet:{m.group(0)}"
    return ""


# ---------------------------------------------------------------------------
# 护栏 ⑤（D3 修复）：未渲染占位符 / 指令残句落盘拦截
#
# 取证场景（D3）：output/p4_desk_report_4.md 仅 49 字节，内容是
# 「桌面内容概括：{{vision_understand_result}}」——模型把未渲染的模板槽位
# 直接写入磁盘，且"静默成功"（写入工具返回成功），核验又只查存在+非空，
# 于是"占位符当交付物"被记成已完成。
#
# 本护栏：命中即拦，给出可读原因（要求先渲染/取到真实内容再写），不抛异常。
# 边界（防误伤）：代码/模板类载体（.py/.js/.vue/.html/.json …）中 {{ }} 属合法
# 语法，一律不判；仅当占位符构成"文件实质内容"（去掉槽位后有效正文过少、或槽位
# 堆积）才拦。判定函数与 verify_artifact 复用同一实现（text_metrics）。
# ---------------------------------------------------------------------------
_FALLBACK_UNRENDERED_RE = re.compile(r"\{\{\s*[A-Za-z_][\w.\- ]{0,60}?\s*\}\}")
_FALLBACK_EXCEPTED_EXTS = (
    ".py", ".js", ".ts", ".jsx", ".tsx", ".vue", ".html", ".htm", ".json",
    ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".ps1", ".bat",
    ".cmd", ".sql", ".xml", ".svg", ".java", ".go", ".rs", ".c", ".cpp", ".cs",
    ".php", ".rb", ".j2", ".jinja", ".j2", ".tmpl", ".tpl", ".css", ".scss",
)
_TRUTH_JUDGE_CACHE: dict[str, Any] = {}


def _truth_judge() -> tuple[Any, tuple[str, ...]]:
    """取内容真实性判定器（延迟导入 text_metrics；失败退化为本地最小实现）。

    延迟导入的原因：write_guard 可能在 backend 早期导入链上被加载，而
    backend.tools.__init__ 会拉入 registry；放到调用期导入可彻底避开环状依赖。
    """
    if _TRUTH_JUDGE_CACHE.get("fn") is not None:
        return _TRUTH_JUDGE_CACHE["fn"], _TRUTH_JUDGE_CACHE["excepted"]  # type: ignore[return-value]
    try:
        from .tools import text_metrics as _tm  # noqa: PLC0415 —— 有意延迟导入
        judge = _tm.content_truth_reason
        excepted = tuple(_tm.PLACEHOLDER_EXCEPTED_EXTS)
    except Exception as exc:  # noqa: BLE001 —— 退化实现：仅拦「只剩占位符」的极小文件
        logger.warning("write_guard 占位符判定器降级（text_metrics 不可用）: %s", exc)

        def judge(text: str, path: str = "") -> str:
            toks = _FALLBACK_UNRENDERED_RE.findall(str(text or ""))
            if not toks:
                return ""
            body = _FALLBACK_UNRENDERED_RE.sub(" ", str(text or ""))
            body = re.sub(r"[\s:：,，.。、;；!！?？\-—_=+*#>|~^`'\"“”‘’()（）\[\]【】《》「」]+", "", body)
            return (f"placeholder_only:{toks[0]}（有效正文仅 {len(body)} 字）"
                    if len(body) < 30 else "")
        excepted = _FALLBACK_EXCEPTED_EXTS
    _TRUTH_JUDGE_CACHE["fn"] = judge
    _TRUTH_JUDGE_CACHE["excepted"] = excepted
    return judge, excepted


def _content_placeholder_reason(content: Any, raw_path: Any, pol: dict[str, Any]) -> str:
    """写入内容含未渲染占位符 / 指令残句 → 返回原因，否则空串。"""
    if not bool(pol.get("placeholder_guard_enabled", True)):
        return ""
    if content is None:
        return ""
    text = str(content)
    if not text.strip():
        return ""
    if len(text) > int(pol.get("placeholder_guard_max_chars") or 20000):
        return ""
    ext = os.path.splitext(str(raw_path or "").replace("\\", "/"))[1].lower()
    judge, excepted = _truth_judge()
    try:
        if ext in excepted:
            # 代码/模板载体不做占位符判定；但"指令残句当内容"在任何载体都是伪交付
            from .tools.text_metrics import instruction_stub_reason  # noqa: PLC0415
            return instruction_stub_reason(text)
        return str(judge(text, str(raw_path or "")) or "")
    except Exception as exc:  # noqa: BLE001 —— 判定异常一律放行（不阻断主链路）
        logger.debug("write_guard 占位符判定异常（放行）: %s", exc)
        return ""


# ---------------------------------------------------------------------------
# 护栏 ③：档案类目标禁写 + 防覆盖
# ---------------------------------------------------------------------------
# 隐患③修复（2026-09-30 · RESIDUAL_FIX_20260930）：内部通道允许清单。
# 受保护档案（archive_basenames / archive_globs 命中）只允许「系统模块自身以追加模式维护」，
# 满足以下任一条件即视为内部通道：
#   ① arguments 携带通道标记（_channel / channel / _writer / writer / source_module / _source_module）
#   ② arguments 携带信任标记（_internal / internal / _trusted / trusted = True）
#   ③ 写入工具名以 pol.internal_append_tool_prefixes 中的前缀开头
# 非内部通道的追加写仍被拦截（防模型伪造取证留痕），但返回纠错指引文案，避免"同一路径反复重试"空转。
_INTERNAL_CHANNEL_KEYS = ("_channel", "channel", "_writer", "writer",
                          "source_module", "_source_module")
_INTERNAL_FLAG_KEYS = ("_internal", "internal", "_trusted", "trusted")
_INTERNAL_APPEND_CHANNELS = (
    "exec_forensics", "auto_resume", "completion_auditor", "completion_audit",
    "write_guard", "delivery_audit", "runtime_patch", "output_budget",
    "retry_guard", "guard_selfcheck", "policy_loader",
    # INTERCEPT_FP_FIX_20261002：补齐内部安全/自省模块通道名，避免内部模块
    # 以追加方式维护自身留痕时被"非内部通道"误判。
    "exfil_guard", "security_audit", "integrity_guard", "approval_gate",
    "skill_manager", "skills_library", "self_healing", "observability",
)
_INTERNAL_APPEND_TOOL_PREFIXES = (
    "exec_forensics", "auto_resume", "completion_audit", "write_guard",
    "delivery_audit", "runtime_patch", "output_budget", "retry_guard",
)


def _internal_channel(tool_name: str, args: Any, pol: dict[str, Any]) -> str:
    """识别本次追加写的来源是否为内部通道；非内部通道返回空串。"""
    safe = args if isinstance(args, dict) else {}
    chan = ""
    for k in _INTERNAL_CHANNEL_KEYS:
        v = safe.get(k)
        if isinstance(v, str) and v.strip():
            chan = v.strip().lower()
            break
    if not chan:
        for k in _INTERNAL_FLAG_KEYS:
            if safe.get(k) is True:
                chan = "internal"
                break
    if not chan:
        name = str(tool_name or "").lower()
        prefixes = pol.get("internal_append_tool_prefixes") or _INTERNAL_APPEND_TOOL_PREFIXES
        for pre in prefixes:
            if name.startswith(str(pre).lower()):
                chan = str(pre).lower()
                break
    if not chan:
        return ""
    allow = {str(x).lower() for x in
             (pol.get("internal_append_channels") or _INTERNAL_APPEND_CHANNELS)}
    return chan if chan in allow else ""


def _active_log_append_excepted(low: str, pol: dict[str, Any]) -> bool:
    """活动日志追加写例外判定（INTERCEPT_FP_FIX_20261002）。

    命中条件（全部满足）：
      ① active_log_append_excepted=true（热开关）
      ② 目标位于 active_log_prefixes（默认 logs/）之下
      ③ 目标不位于 archive_subdirs（默认 logs/security/archive/，轮转归档区）之下
    调用方已先行排除 archive_basenames 保留名单，故取证/审计档案不受本例外影响。
    """
    try:
        if not bool(pol.get("active_log_append_excepted", True)):
            return False
        prefixes = [str(x).lower() for x in
                    (pol.get("active_log_prefixes") or ["logs/"])]
        if not any(low.startswith(p) for p in prefixes):
            return False
        subs = [str(x).lower() for x in
                (pol.get("archive_subdirs") or ["logs/security/archive/"])]
        if any(s in low for s in subs):
            return False
        return True
    except Exception:  # noqa: BLE001 —— 判定异常按"不例外"处理（保守）
        return False


def is_protected_archive_target(target: Any, append_mode: bool = False,
                                tool_name: str = "", args: Any = None) -> bool:
    """目标是否属「受保护档案」（供 approval_gate 等复用，口径与 _archive_reason 一致）。

    INTERCEPT_FP_FIX_20261002：approval_gate 旧实现只做"非追加分支"口径，
    导致活动日志（logs/*.log）的追加写被一并判为受保护档案 → file_write 升级 high
    → 需人工批准，形成"日志写入被拦"。现统一由本函数裁决，保证写入侧与批准门同源。
    异常一律返回 True（保守维持既有护栏）。
    """
    try:
        pol = _policy()
        raw = _abs_target(target)
        rel = _rel_to_root(raw)
        if not rel:
            return True
        return bool(_archive_reason(raw, rel, bool(append_mode), pol,
                                    tool_name=tool_name, args=args))
    except Exception:  # noqa: BLE001
        return True


def _archive_reason(abs_target: str, rel: str, append_mode: bool,
                    pol: dict[str, Any], tool_name: str = "",
                    args: Any = None) -> str:
    if not rel:
        return ""       # 工程外目标不判档案（仍受 risk_guard 红线约束）
    low = rel.lower()
    base = os.path.basename(low)
    reserved = {str(x).lower() for x in (pol.get("archive_basenames") or [])}
    # 只保护「工程根裸名 / logs / data / memory」内的同名目标；
    # 用户显式写到 output/ 等其它目录的同名新报告不拦（避免误伤）
    tail_dir = low[: -len(base)].rstrip("/")
    reserved_dir_hit = tail_dir in ("", "logs", "data", "memory") or tail_dir.startswith(
        ("logs/", "data/", "memory/"))

    # ① append 例外前置（隐患③修复核心）：追加永不覆盖已有内容。
    #    原实现把 append 例外放在 basename/globs 判定之后，导致内部模块以追加模式
    #    维护自身档案时先被 archive_basename_reserved 拦下，与模块自身 _append
    #    形成"拦截→模型重试→再拦截"的死循环。
    if append_mode:
        if _internal_channel(tool_name, args, pol):
            return ""
        # 非内部通道的追加：受保护档案仍拦（防伪造取证留痕），其余照旧放行
        if base in reserved and reserved_dir_hit:
            return f"archive_append_not_allowed:{base}"
        # INTERCEPT_FP_FIX_20261002：活动日志追加例外（logs/ 下非归档子目录的常规日志）
        if _active_log_append_excepted(low, pol):
            return ""
        for g in pol.get("archive_globs") or []:
            try:
                if fnmatch.fnmatch(low, str(g).lower()):
                    return f"archive_append_not_allowed:{g}"
            except Exception:  # noqa: BLE001
                continue
        return ""

    # ② 非追加：原判定顺序保持不变
    if base in reserved and reserved_dir_hit:
        return f"archive_basename_reserved:{base}"
    for g in pol.get("archive_globs") or []:
        try:
            if fnmatch.fnmatch(low, str(g).lower()):
                return f"archive_write_denied:{g}"
        except Exception:  # noqa: BLE001
            continue
    for pre in pol.get("archive_overwrite_prefixes") or []:
        if low.startswith(str(pre).lower()) and os.path.exists(abs_target):
            return f"archive_overwrite_denied:{pre}"
    return ""


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------
def _audit(record: dict[str, Any], pol: dict[str, Any]) -> None:
    p = str(pol.get("audit_log") or "logs/write_guard.jsonl")
    path = p if os.path.isabs(p) else os.path.join(str(getattr(config, "PROJECT_ROOT", ".")), p)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "module": "write_guard"}
        row.update(record)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False)[:4000] + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 判定入口（供 registry 包装与独立自检调用）
# ---------------------------------------------------------------------------
def check(tool_name: str, arguments: Any) -> tuple[bool, str, str]:
    """返回 (allow, reason, message)。allow=True 时 reason/message 为空串。"""
    pol = _policy()
    if not pol.get("enabled"):
        return True, "", ""
    tool = str(tool_name or "").lower()
    tools = {str(x).lower() for x in (pol.get("write_tools") or [])}
    if tool not in tools:
        return True, "", ""
    args = arguments if isinstance(arguments, dict) else {}

    raw_path = ""
    for k in pol.get("path_keys") or []:
        v = args.get(k)
        if isinstance(v, str) and v.strip():
            raw_path = v
            break
    if not raw_path:
        return True, "", ""

    reason = _path_entity_reason(raw_path, pol)
    if reason:
        return False, reason, (
            f"write_guard 拦截：写入路径不是上下文中的真实文件实体（{reason}）。"
            f"原样收到 path={str(raw_path)[:120]!r}。"
            "请先用 search_files 定位真实路径，再用「工程内相对路径」写入；"
            "禁止把提示词片段 / 自然语言当作 path 传入。"
        )

    abs_target = _abs_target(raw_path)
    rel = _rel_to_root(abs_target)
    append_mode = bool(args.get("append"))
    reason = _archive_reason(abs_target, rel, append_mode, pol,
                             tool_name=tool, args=args)
    if reason.startswith("archive_append_not_allowed"):
        # 隐患③修复：区分「非内部通道的追加」与「覆盖写」，并给出纠错指引（止血空转）
        return False, reason, (
            "write_guard 拦截：受保护档案不接受外部追加写"
            f"（{reason}，目标={rel or raw_path}）。"
            "取证/审计档案（exec_failures.jsonl、delivery_audit.jsonl、auto_resume.jsonl、"
            "write_guard.jsonl 等）只能由对应模块自身追加维护，模型侧不得写。"
            "【纠错指引】① 若只是想把失败说明/未闭环报告留痕：请写到新文件"
            "（如 logs/auto_resume_reports/xxx.md）或 output/ 目录，不要写上述档案；"
            "② 若只是想引用这些档案里的内容：属只读查阅，直接在回复文本中说明即可，"
            "不要调用写入工具；③ 不要对同一目标路径反复重试——本拦截为确定性判定，"
            "重试结果相同，只会形成空转。"
        )
    if reason:
        return False, reason, (
            "write_guard 拦截：目标属档案类文件，禁止以写入工具覆盖/追加"
            f"（{reason}，目标={rel or raw_path}）。"
            "取证/审计档案（exec_failures.jsonl、delivery_audit.jsonl、auto_resume.jsonl 等）"
            "只能由对应模块自身追加维护；如需产出新报告，请写到新文件"
            "（如 logs/auto_resume_reports/xxx.md）或改用 output/ 目录。"
            "【纠错指引】本拦截为确定性判定，对同一路径反复重试结果相同，请改为上述替代路径。"
        )

    content = None
    for k in pol.get("content_keys") or []:
        if k in args:
            content = args.get(k)
            break
    reason = _content_reason(content, pol)
    if reason:
        return False, reason, (
            f"write_guard 拦截：写入内容疑似提示词指令片段（{reason}），"
            f"判定为「把提示词当 content 写入」，目标={rel or raw_path}。"
            "请写入真实任务正文（文档应含标题与结构），不要把调度指令/兜底提示回写成文件内容。"
        )

    reason = _content_task_fragment_reason(content, pol)
    if reason:
        return False, reason, (
            f"write_guard 拦截：写入内容疑似「当前任务文本的片段 / 极短指令残句」（{reason}），"
            f"判定为「把提示词当 content 写入」，目标={rel or raw_path}。"
            "请写入真实任务正文（文档应含标题与结构，篇幅与任务要求匹配）；"
            "禁止把任务描述、调度指令的句子残片回写成文件内容。"
        )

    # 护栏 ⑤（D3）：未渲染占位符 / 指令残句落盘拦截（拒绝"静默写入假交付物"）
    reason = _content_placeholder_reason(content, raw_path, pol)
    if reason:
        return False, reason, (
            f"write_guard 拦截：写入内容含未渲染的占位符/模板槽位或指令残句（{reason}），"
            f"判定为「把未渲染内容当交付物落盘」，目标={rel or raw_path}。"
            "请先把占位符渲染成真实内容再写入（例如先调用对应工具拿到真实结果、"
            "把 {{vision_understand_result}} 之类的槽位替换为实际文本），"
            "禁止把含 {{...}}/${...} 等未替换槽位的文本写入磁盘。"
            "若目标文件本身是代码/模板（.py/.js/.vue/.html/.json 等），"
            "其中的 {{ }} 属合法语法，不会拦截。"
        )
    return True, "", ""


def blocked_entry(name: str, arguments: Any, reason: str, message: str) -> dict[str, Any]:
    """构造与 registry.call 同构的 error 条目（上游按既有失败路径降级）。"""
    safe_args = arguments if isinstance(arguments, dict) else {}
    return {
        "tool": name,
        "arguments": safe_args,
        "result": {"error": message, "status": "error",
                   "write_guard": {"blocked": True, "reason": reason}},
        "status": "error",
        "duration_ms": 0.0,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "write_guard_blocked": True,
    }


# ---------------------------------------------------------------------------
# 安装（由 runtime_patch 在 backend.tools.registry 导入完成后调用）
# ---------------------------------------------------------------------------
def install_registry_hook(module: Any) -> dict[str, Any]:
    """包装 ToolRegistry.call（最外层）：命中护栏即拦截，不执行真实工具。"""
    if not is_enabled():
        return {"installed": False, "reason": "WRITE_GUARD_ENABLED=False 或 policy.enabled=false（一键回退）"}
    reg_cls = getattr(module, "ToolRegistry", None)
    if reg_cls is None:
        return {"installed": False, "reason": "ToolRegistry 缺失"}
    if getattr(reg_cls, "_ire_write_guard_patched", False):
        return {"installed": True, "already": True, "policy": _policy_name()}
    orig_call = reg_cls.call

    @functools.wraps(orig_call)
    def call(self, *args, **kwargs):
        name = args[0] if args else kwargs.get("name")
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        try:
            allow, reason, message = check(name, arguments)
        except Exception as exc:  # noqa: BLE001 —— 护栏自身异常不得阻断主链路
            logger.warning("write_guard 判定异常（放行）: %s", exc)
            allow, reason, message = True, "", ""
        if allow:
            return orig_call(self, *args, **kwargs)
        entry = blocked_entry(str(name), arguments, reason, message)
        pol = _policy()
        try:                                   # 与 registry.call 行为对齐（日志/计数）
            self._call_log.append(entry)
            self.execution_count += 1
            if len(self._call_log) > 200:
                self._call_log = self._call_log[-200:]
        except Exception:  # noqa: BLE001
            pass
        _audit({"tool": str(name), "reason": reason, "decision": "block",
                "args_summary": {k: str(v)[:200] for k, v in
                                 (arguments or {}).items() if isinstance(v, str)
                                 and k in ("path", "file_path", "content")}}, pol)
        logger.warning("write_guard 拦截 %s：%s", name, reason)
        return entry

    reg_cls.call = call
    reg_cls._ire_write_guard_patched = True  # type: ignore[attr-defined]
    logger.info("D2 写入护栏已挂载：ToolRegistry.call（策略=%s）", _policy_name())
    return {"installed": True, "patched": ["ToolRegistry.call"], "policy": _policy_name()}


def _policy_name() -> str:
    return str(getattr(config, "WRITE_GUARD_POLICY_FILE", "data/write_guard.json"))


def status() -> dict[str, Any]:
    pol = _policy()
    return {
        "enabled": bool(pol.get("enabled")),
        "config_enabled": bool(getattr(config, "WRITE_GUARD_ENABLED", True)),
        "policy_file": _policy_name(),
        "write_tools": list(pol.get("write_tools") or []),
        "archive_globs": list(pol.get("archive_globs") or []),
        "placeholder_guard_enabled": bool(pol.get("placeholder_guard_enabled", True)),
        "audit_log": str(pol.get("audit_log") or ""),
        "installed": {"registry_call_patched": bool(
            getattr(__import__("backend.tools.registry", fromlist=["ToolRegistry"]).
                    ToolRegistry, "_ire_write_guard_patched", False))
            if _registry_importable() else None},
    }


def _registry_importable() -> bool:
    import sys
    return "backend.tools.registry" in sys.modules
