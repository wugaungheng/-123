# -*- coding: utf-8 -*-
"""P2-1 长文分段路由兜底（运行时旁路模块，A 类文件零改动）。

【取证】长文卡断的主因不是上下文超窗，而是单次生成的输出预算被压到 2048 token
后以 finish=length 收尾（app.log 中 51 次），模型只能吐大纲/半篇。工程里已有硬性
分段管线 longform_writer（分段生成 + 逐段增量落盘 + 占位重生成 + 客观核验），
但 A 类入口 `CognitiveCore._longform_request -> parse_longform_request` 只在
"写作动词 + 显式字数(>=1000) 或 长文/万字/篇幅" 时命中；
**不写字数的长输出请求**（"写一份详细的产品方案""深入分析并输出完整报告"）
全部落回单次生成 → 卡断。

【本模块】在原判据未命中（返回 None）时追加一层"输出将超阈值"预判：
    写作动词 + 文章类名词 + （长文强化词 或 显式字数 >= 阈值）
    → 估算目标字数，>= LONGFORM_ROUTER_TRIGGER_CHARS 即回传与
      parse_longform_request 同构的 req（goal_chars/topic/output_path/raw），
      交由 A 类既有分支送进 longform_writer 硬性分段链路。

【零回归】
  ① 原判据命中时本模块不介入（包装只在 None 时兜底）；
  ② config.LONGFORM_ROUTER_ENABLED=False → detect 恒返回 None（一键回退）；
  ③ 每个决策写入 logs/longform_router.jsonl，便于 KPI 复算与追因。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["is_enabled", "trigger_chars", "default_goal_chars", "default_out_dir", "audit_path", "detect", "install_cognitive_hooks", "status"]

logger = logging.getLogger("ire_agi.longform.router")

# 复用同目录非 A 类模块的解析能力，避免口径漂移（缺失时降级为"仅强化词触发"）
try:  # pragma: no cover - 仅在 writer 缺失/改名时降级
    from .longform_writer import (  # type: ignore
        _ANY_PATH_RE, _LONG_NOUN_RE, _NON_TEXT_EXT, _PATH_RE, _topic_from,
        _slugify, parse_goal_chars, resolve_output_path,
    )
    _WRITER_API_OK = True
    _WRITER_API_ERR = ""
except Exception as exc:  # noqa: BLE001
    _WRITER_API_OK = False
    _WRITER_API_ERR = repr(exc)
    _ANY_PATH_RE = _LONG_NOUN_RE = _PATH_RE = None  # type: ignore
    _NON_TEXT_EXT = (".py", ".js", ".exe", ".png", ".jpg", ".zip", ".xlsx", ".docx", ".pptx", ".pdf")

    def resolve_output_path(raw_path, text, default_dir):  # type: ignore
        """降级实现：与旧行为一致（相对路径一律拼 default_dir）。"""
        raw = str(raw_path or "").strip()
        if raw:
            out = raw.replace("/", os.sep)
            if not os.path.isabs(out):
                out = os.path.join(default_dir, out)
            return {"path": os.path.normpath(out), "source": "default_relative"}
        return {"path": os.path.join(default_dir, f"{_slugify(_topic_from(text))}_"
                                             f"{time.strftime('%Y%m%d_%H%M%S')}.md"),
                "source": "default_dir"}

    def parse_goal_chars(text: str) -> int:  # type: ignore
        """降级实现：仅识别 "N 字" 显式字数。"""
        m = re.search(r"(\d{3,6})\s*(?:字|字符|words?)", text or "", re.I)
        return int(m.group(1)) if m else 0

    def _topic_from(text: str) -> str:  # type: ignore
        return (text or "").strip()[:60] or "长文"

    def _slugify(text: str, max_len: int = 24) -> str:  # type: ignore
        s = re.sub(r"[\\/:*?\"<>|\s]+", "_", (text or "").strip()).strip("_")
        return (s[:max_len] or "longform")


# 写作动词：产出"文章/文档"的动作（刻意放宽"总结/汇报/复盘"等办公长输出场景）
_WRITE_VERB_RE = re.compile(
    r"写|撰写|起草|生成|输出|整理出|做一份|给一份|拟一份|拟写|扩写|续写|"
    r"总结|汇总|归纳|汇报|复盘|分析|梳理|规划|设计|制定")
# 文章类名词：限定"长文产物"，避免把"写个函数/改段代码"裹进长链路
_ARTICLE_NOUN_RE = re.compile(
    r"文章|长文|长篇|文稿|稿件|正文|文档|报告|方案|计划|策划|白皮书|说明书|"
    r"手册|指南|教程|总结|汇报|纪要|复盘|分析|调研|综述|论文|讲义|教案|"
    r"发言稿|演讲稿|章程|制度|规范|流程|大纲|提纲|日报|周报|月报|年报|"
    r"plan|report|doc(?:ument)?|article|summary", re.I)
# 长文强化词：不写字数但语义上明确要求"长/全/细"的信号
_STRENGTH_RE = re.compile(
    r"详细|详尽|完整|全面|深入|系统|展开|逐章|分章|逐节|逐条|尽量|尽可能|"
    r"不少于|至少|丰富|具体|细致|一字不落|不要省略|不要精简|别省略|"
    r"从头到尾|全方位|深度|长文|长篇|万字|篇幅")
# 只要大纲/提纲 → 不是正文长文任务
_OUTLINE_ONLY_RE = re.compile(r"大纲|提纲|框架|目录|思路|要点|结构就行")
# 代码/工程任务且无文章名词 → 交回原链路
_CODE_TASK_RE = re.compile(
    r"代码|脚本|函数|类|模块|报错|bug|BUG|接口|api|API|sql|SQL|正则|"
    r"\.py\b|\.js\b|\.ts\b|\.java\b|\.go\b|\.c\b|\.cpp\b")
# 文件写入载体为非文本 → 交回原链路
_DATA_EXT = (".json", ".csv", ".tsv", ".db", ".bin", ".svg", ".xml", ".yaml", ".yml")


# ---------------------------------------------------------------------------
# 配置读取（全部带兜底，config 缺失项不影响功能）
# ---------------------------------------------------------------------------
def is_enabled() -> bool:
    return bool(getattr(config, "LONGFORM_ROUTER_ENABLED", True))


def trigger_chars() -> int:
    return max(200, int(getattr(config, "LONGFORM_ROUTER_TRIGGER_CHARS", 2000) or 2000))


def default_goal_chars() -> int:
    v = getattr(config, "LONGFORM_ROUTER_DEFAULT_GOAL_CHARS", 0) or 0
    if int(v) > 0:
        return int(v)
    return int(getattr(config, "LONGFORM_DEFAULT_GOAL_CHARS", 5000) or 5000)


def default_out_dir() -> str:
    p = str(getattr(config, "LONGFORM_ROUTER_OUTPUT_DIR", "") or "").strip()
    if p:
        return p
    # FIX2（2026-09-25）：长文产物默认落「交付目录 output/」，不再落工程 temp/。
    # 根因：旧默认 <PROJECT_ROOT>/temp 既非会话沙箱，又被产物闸门(verify_artifact)
    # 判为临时目录 → LTX06-08 正文落工程 temp（越界落盘）且不计交付。
    # 优先级：会话活动任务目录（沙箱）> config.LONGFORM_ROUTER_OUTPUT_DIR > output/
    try:
        import importlib as _il
        _td = _il.import_module("backend.tools.file_tools").get_active_task_dir()
        if _td is not None:
            return str(_td)
    except Exception:  # noqa: BLE001 —— 任务目录不可用时静默回退，绝不阻断路由
        pass
    _knob = str(getattr(config, "LONGFORM_ROUTER_OUTPUT_DIR", "") or "").strip()
    if _knob:
        return _knob if os.path.isabs(_knob) else str(Path(getattr(config, "PROJECT_ROOT", ".")) / _knob)
    return str(Path(getattr(config, "PROJECT_ROOT", ".")) / "output")


def audit_path() -> str:
    p = str(getattr(config, "LONGFORM_ROUTER_AUDIT_LOG", "") or "").strip() or "logs/longform_router.jsonl"
    if not os.path.isabs(p):
        p = str(Path(getattr(config, "PROJECT_ROOT", ".")) / p)
    return p


def _log(record: dict) -> None:
    """决策留痕（失败绝不上抛；JSONL 供 P2-5 KPI 复算）。"""
    if not bool(getattr(config, "LONGFORM_ROUTER_AUDIT_ENABLED", True)):
        return
    try:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "module": "longform_router"}
        row.update(record)
        p = audit_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _skip(reason: str, text: str, audit: bool = True) -> None:
    if audit:
        _log({"decision": "skip", "reason": reason, "chars": len(text or ""),
              "raw": (text or "")[:200]})
    return None


# ---------------------------------------------------------------------------
# 核心：预判 + 同构 req 生成
# ---------------------------------------------------------------------------
def _pick_output_path(text: str) -> str:
    """输出路径：用户显式给出优先；否则落 LONGFORM_ROUTER_OUTPUT_DIR/默认 temp。

    D3-O1 修复（2026-09-23）：委托 longform_writer.resolve_output_path ——
    相对字面路径（如 "output/longform_4.md"）以 PROJECT_ROOT 为基准，
    不再统一拼到 temp 下（旧行为会落成 temp\\output\\longform_4.md）。
    """
    default_dir = default_out_dir()
    raw = ""
    if _PATH_RE is not None:
        try:
            m = _PATH_RE.search(text or "")
            raw = (m.group(0) if m else "")
        except Exception:  # noqa: BLE001
            raw = ""
    try:
        return str(resolve_output_path(raw, text or "", default_dir).get("path") or "")
    except Exception:  # noqa: BLE001 —— 解析异常回退旧行为，绝不阻断路由
        if raw:
            out = raw.replace("/", os.sep)
            if not os.path.isabs(out):
                out = os.path.join(default_dir, out)
            return os.path.normpath(out)
        return os.path.join(default_dir,
                            f"{_slugify(_topic_from(text))}_{time.strftime('%Y%m%d_%H%M%S')}.md")


def detect(text: str, *, audit: bool = True) -> Optional[dict[str, Any]]:
    """输出将超阈值 → 回传长文 req；否则 None（不介入）。"""
    if not is_enabled():
        return None
    s = (text or "").strip()
    # 超长 prompt 本身是"读入"而非"写作诉求"，避免误判
    if not s or len(s) > 4000:
        return None
    if not _WRITE_VERB_RE.search(s):
        return _skip("no_write_verb", s, audit)
    if _OUTLINE_ONLY_RE.search(s):
        return _skip("outline_only", s, audit)

    goal_explicit = 0
    try:
        goal_explicit = int(parse_goal_chars(s) or 0)
    except Exception:  # noqa: BLE001
        goal_explicit = 0
    strength = bool(_STRENGTH_RE.search(s))
    article = bool(_ARTICLE_NOUN_RE.search(s)) or bool(_LONG_NOUN_RE.search(s) if _LONG_NOUN_RE else False)
    if _CODE_TASK_RE.search(s) and not article:
        return _skip("code_task", s, audit)
    if not article:
        return _skip("no_article_noun", s, audit)

    threshold = trigger_chars()
    est = 0
    reason = ""
    if goal_explicit >= threshold:
        est, reason = goal_explicit, "explicit_goal"
    elif strength:
        est = max(goal_explicit, default_goal_chars())
        reason = "strength_word+explicit" if goal_explicit else "strength_word"
    if est < threshold:
        return _skip(f"below_threshold:{est}", s, audit)

    # 用户显式要求写到代码/数据/二进制载体 → 不是长文写作
    if _ANY_PATH_RE is not None:
        try:
            for ap in _ANY_PATH_RE.findall(s):
                ext = os.path.splitext(ap)[1].lower()
                if ext in _NON_TEXT_EXT or ext in _DATA_EXT:
                    return _skip("binary_or_data_target", s, audit)
        except Exception:  # noqa: BLE001
            pass

    out = _pick_output_path(s)
    req = {
        "goal_chars": int(est),
        "topic": _topic_from(s),
        "output_path": out,
        "raw": s,
        "routed_by": "longform_router",       # 供 writer/审计区分来源
        "router_reason": reason,
    }
    _log({"decision": "route", "reason": reason, "goal_chars": int(est),
          "threshold": threshold, "output_path": out, "chars": len(s),
          "raw": s[:200]})
    return req


# ---------------------------------------------------------------------------
# 挂载：包装 CognitiveCore 的长文判据（只在原判据返回 None 时兜底）
# ---------------------------------------------------------------------------
_PATCHED: list[str] = []


def install_cognitive_hooks(module: Any) -> dict:
    """零改 A 类源码的挂载：包装长文判据入口，只在原判据返回 None 时兜底。

    ① 若模块暴露 `parse_longform_request` 符号 → 直接包装；
    ② 否则包装 `CognitiveCore._longform_request(self, text)`：先调用原实现，
       返回空再按 text 走本模块 detect（text 从位置参数/关键字参数稳健提取）。
    任何结构不符 → 返回 installed=False（不抛错，主链路不受影响）。
    """
    info: dict[str, Any] = {"installed": False, "reason": "", "patched": []}
    if not is_enabled():
        info["reason"] = "config.LONGFORM_ROUTER_ENABLED=False（一键回退）"
        return info
    if getattr(module, "_ire_longform_router_patched", False):
        return {"installed": True, "already": True, "patched": list(_PATCHED)}

    def _extract_text(args: tuple, kwargs: dict) -> str:
        """稳健提取待判定的用户文本（兼容 fn(text) / method(self, text) 两种签名）。"""
        for a in args:
            if isinstance(a, str) and a.strip():
                return a
        for k in ("text", "user_text", "message", "prompt", "user_message"):
            v = kwargs.get(k)
            if isinstance(v, str) and v.strip():
                return v
        return ""

    def _wrap(func):
        if getattr(func, "_ire_longform_router_wrapped", False):
            return func

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            try:
                req = func(*args, **kwargs)
            except Exception:  # noqa: BLE001 —— 原判据异常交回主链路处理
                raise
            if req:
                return req  # 原判据已命中 → 行为完全不变
            try:
                txt = _extract_text(args, kwargs)
                if not txt:
                    return None
                return detect(txt)  # 仅在原判据未命中时兜底
            except Exception as exc:  # noqa: BLE001 —— 兜底逻辑异常绝不阻断主链路
                logger.debug("长文路由兜底失败（已忽略）: %s", exc)
                return None

        wrapper._ire_longform_router_wrapped = True  # type: ignore[attr-defined]
        return wrapper

    # ① 模块级符号（当前 cognitive.py 无此符号，保留以兼容后续重构）
    target = getattr(module, "parse_longform_request", None)
    if callable(target):
        try:
            module.parse_longform_request = _wrap(target)
            info["patched"].append("module.parse_longform_request")
            _PATCHED.append("module.parse_longform_request")
        except Exception as exc:  # noqa: BLE001
            info["reason"] = f"parse_longform_request 包装失败: {exc!r}"
    # ② 类方法（当前实际生效路径）
    core = getattr(module, "CognitiveCore", None)
    if core is not None:
        meth = getattr(core, "_longform_request", None)
        if callable(meth):
            try:
                setattr(core, "_longform_request", _wrap(meth))
                info["patched"].append("CognitiveCore._longform_request")
                _PATCHED.append("CognitiveCore._longform_request")
            except Exception as exc:  # noqa: BLE001
                info["reason"] = (info["reason"] + "; " if info["reason"] else "") + repr(exc)

    info["installed"] = bool(info["patched"])
    if not info["installed"] and not info["reason"]:
        info["reason"] = "未在 cognitive 模块找到 parse_longform_request / CognitiveCore._longform_request"
    module._ire_longform_router_patched = True  # type: ignore[attr-defined]
    logger.info("P2-1 长文路由挂载：%s", info)
    return info


def status() -> dict:
    return {
        "enabled": is_enabled(),
        "trigger_chars": trigger_chars(),
        "default_goal_chars": default_goal_chars(),
        "out_dir": default_out_dir(),
        "audit_log": audit_path(),
        "writer_api_ok": _WRITER_API_OK,
        "writer_api_err": _WRITER_API_ERR,
    }
