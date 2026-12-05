"""P1-4 重试策略指纹约束 + critical 模式收窄 —— 运行时旁路，A 类文件字节不变。

两个问题（取证）：
  ① 同一思路反复提交：失败后原样重试同一段代码/命令，logs/exec_failures.jsonl 中
     最高单一 error_signature 重复 78 次（187 次失败 / 44 指纹），空转烧预算；
  ② `_CRITICAL_CODE_PATTERNS` 是**短子串**匹配（如 "del/f/s/q"、"rd/s"），
     正常代码里出现这些字符组合即被误判 critical（11:35:03 credential_read 误拦样例）。

本模块按实施方案 P1-4：
  - **策略指纹**：对每次受约束工具的调用计算指纹（代码 AST 结构哈希 / 命令规范化 +
    工具名 + 关键参数），同一指纹在**已失败**的前提下再次提交即拒绝，并在错误信息里
    附带 logs/exec_failures.jsonl 中该指纹的历史档案与"必须改变策略"的要求；
  - **误伤收窄**：data/critical_patterns_ext.json 用带单词边界的正则 + 参数组合替换
    短子串匹配，命中集合完全以外置文件为准，未命中即不再判 critical。

注入方式：包装 ToolRegistry.call（指纹护栏）+ 包装 approval_gate._code_is_critical
（收窄；并对别名做 sys.modules 重绑）。回滚：data/retry_guard.json -> enabled=false、
data/critical_patterns_ext.json -> enabled=false，或 config 开关关闭。
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import logging
import os
import re
import threading
import time
from typing import Any

from .. import config
from .. import policy_loader
__all__ = ["is_enabled", "strategy_fingerprint", "check_strategy", "note_result", "install_registry_hook", "install_critical_narrowing", "install", "summary", "status"]

logger = logging.getLogger("ire_agi.runtime.retry_guard")

_LOCK = threading.RLock()
_ORIG: dict[str, Any] = {}
_INSTALL_INFO: dict[str, Any] = {}
_LEDGER: dict[str, dict[str, Any]] = {}
_MAX_LEDGER = 500

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "guarded_tools": ["code_exec", "shell_executor", "file_write",
                      "desktop_control", "computer_use", "gui_automation"],
    "payload_keys": ["code", "command", "cmd", "script", "content", "task"],
    "max_identical_failures": 1,
    "state_file": "logs/retry_guard_state.json",
    "trace_log": "logs/retry_guard.jsonl",
    "forensics_log": "logs/exec_failures.jsonl",
}


# ---------------------------------------------------------------------------
# 配置 / 工具
# ---------------------------------------------------------------------------
def _cfg() -> dict[str, Any]:
    raw = policy_loader.policy("retry_guard.json")
    out = dict(_DEFAULTS)
    if isinstance(raw, dict):
        for key, val in raw.items():
            if not str(key).startswith("_"):
                out[key] = val
    return out


def is_enabled() -> bool:
    if not bool(getattr(config, "RETRY_GUARD_ENABLED", True)):
        return False
    return bool(_cfg().get("enabled", True))


def _root(rel: str) -> str:
    return os.path.join(policy_loader.project_root(), str(rel).replace("/", os.sep))


def _trace(record: dict[str, Any]) -> None:
    record = dict(record)
    record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
    path = _root(str(_cfg().get("trace_log") or "logs/retry_guard.jsonl"))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:  # pragma: no cover
        logger.debug("重试护栏留痕失败：%s", exc)


def _norm_payload(text: str) -> str:
    """代码优先按 AST 结构规范化（忽略注释/空白/字面量位置差异），失败退回空白折叠。"""
    raw = str(text or "")
    if not raw.strip():
        return ""
    try:
        tree = ast.parse(raw)
        return "AST:" + ast.dump(tree, annotate_fields=True, include_attributes=False)
    except Exception:  # noqa: BLE001
        return "RAW:" + re.sub(r"\s+", " ", raw).strip()


def strategy_fingerprint(tool: str, arguments: Any, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """计算"策略指纹"：工具名 + 关键参数（代码 AST / 命令规范化）。"""
    cfg = cfg or _cfg()
    args = arguments if isinstance(arguments, dict) else {}
    keys = [str(k) for k in (cfg.get("payload_keys") or [])]
    chunks: list[str] = []
    for key in keys:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            chunks.append(f"{key}={_norm_payload(val)}")
    extra: list[str] = []
    for key in sorted(args.keys()):
        if key in keys or key in ("timeout", "timeout_sec", "max_lines", "offset"):
            continue
        val = args.get(key)
        if isinstance(val, (str, int, float, bool)):
            extra.append(f"{key}={val}")
    signature = str(tool or "") + "|" + "|".join(chunks + extra)
    digest = hashlib.sha1(signature.encode("utf-8", "replace")).hexdigest()[:16]
    return {"fingerprint": digest, "tool": str(tool or ""),
            "payload_keys": [c.split("=", 1)[0] for c in chunks], "changed_hint": bool(chunks)}


# ---------------------------------------------------------------------------
# 台账
# ---------------------------------------------------------------------------
def _state_path() -> str:
    return _root(str(_cfg().get("state_file") or "logs/retry_guard_state.json"))


def _load_state() -> None:
    if _LEDGER:
        return
    try:
        with open(_state_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("ledger"), dict):
            _LEDGER.update(data["ledger"])
    except Exception:  # noqa: BLE001
        return


def _save_state() -> None:
    path = _state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if len(_LEDGER) > _MAX_LEDGER:
            keep = sorted(_LEDGER.items(),
                          key=lambda kv: str(kv[1].get("last_ts") or ""), reverse=True)[:_MAX_LEDGER]
            _LEDGER.clear()
            _LEDGER.update(dict(keep))
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"updated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                       "ledger": _LEDGER}, fh, ensure_ascii=False)
    except OSError:
        pass


def _entry(fp: str) -> dict[str, Any]:
    with _LOCK:
        _load_state()
        ent = _LEDGER.get(fp)
        if not isinstance(ent, dict):
            ent = {"fails": 0, "rejects": 0, "last_status": "", "last_ts": "",
                   "last_error": "", "tool": ""}
            _LEDGER[fp] = ent
        return ent


def _archive_hint(fp: str, tool: str) -> str:
    """给出该指纹在失败档案中的历史条目（最多 2 条摘要）。"""
    path = _root(str(_cfg().get("forensics_log") or "logs/exec_failures.jsonl"))
    hits: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if fp not in line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                hits.append(f"{rec.get('ts')} {rec.get('error_signature') or rec.get('error')}")
    except OSError:
        pass
    head = f"失败档案: {path}（可用 python -m backend.exec_forensics --summary 汇总）"
    if hits:
        return head + "\n  历史条目: " + " ; ".join(hits[-2:])
    return head


def _reject_message(fp: str, tool: str, ent: dict[str, Any]) -> str:
    return (
        "[重试去重] 同一思路重复提交被拒绝\n"
        f"- 工具: {tool}\n- 策略指纹: {fp}（与上次失败尝试完全一致）\n"
        f"- 该指纹历史失败 {ent.get('fails')} 次，最近一次 {ent.get('last_ts')}："
        f"{str(ent.get('last_error') or '')[:200]}\n- {_archive_hint(fp, tool)}\n"
        "- 要求: 必须改变策略后再试（修改代码/命令或参数、换用其它工具、"
        "先读取真实文件/日志确认事实）；禁止原样重试，重复提交不会被受理。"
    )


def check_strategy(tool: str, arguments: Any) -> dict[str, Any]:
    """提交前检查：返回 {blocked, fingerprint, entry, message, hint}。"""
    cfg = _cfg()
    if not is_enabled():
        return {"blocked": False, "reason": "retry_guard 未启用"}
    if str(tool or "").lower() not in {str(x).lower() for x in (cfg.get("guarded_tools") or [])}:
        return {"blocked": False, "reason": "工具不在受约束清单"}
    fp_info = strategy_fingerprint(tool, arguments, cfg)
    fp = fp_info["fingerprint"]
    if not fp_info.get("changed_hint"):
        return {"blocked": False, "reason": "无代码/命令等可指纹化载荷", **fp_info}
    ent = _entry(fp)
    limit = int(cfg.get("max_identical_failures") or 1)
    blocked = (str(ent.get("last_status")) == "fail" and int(ent.get("fails") or 0) >= limit)
    if blocked:
        with _LOCK:
            ent["rejects"] = int(ent.get("rejects") or 0) + 1
            ent["last_reject_ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            _save_state()
        _trace({"event": "blocked", "tool": tool, "fingerprint": fp,
                "fails": ent.get("fails"), "last_error": ent.get("last_error")})
        return {"blocked": True, "fingerprint": fp, "entry": dict(ent),
                "message": _reject_message(fp, tool, ent), **fp_info}
    return {"blocked": False, "fingerprint": fp, "entry": dict(ent), **fp_info}


def note_result(tool: str, arguments: Any, exc: BaseException | None,
                fp: str | None = None) -> None:
    """回写结果：失败记账，成功清账（成功后允许再提交同指纹）。"""
    if not is_enabled():
        return
    if not fp:
        fp = strategy_fingerprint(tool, arguments)["fingerprint"]
    ent = _entry(fp)
    with _LOCK:
        ent["tool"] = str(tool or "")
        ent["last_ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        if exc is None:
            ent["last_status"] = "ok"
            ent["last_error"] = ""
        else:
            ent["last_status"] = "fail"
            ent["fails"] = int(ent.get("fails") or 0) + 1
            ent["last_error"] = f"{type(exc).__name__}: {exc}"
        _save_state()


class _ToolResultFailure(Exception):
    """工具未抛异常但返回错误体时，用于给重试护栏记账的失败标记。"""


def _guarded_set() -> set:
    try:
        cfg = _cfg()
        return {str(x).lower() for x in (cfg.get("guarded_tools") or [])}
    except Exception:  # noqa: BLE001
        return set()


def _is_guarded(tool: str) -> bool:
    return str(tool or "").lower() in _guarded_set()


def _result_error(out: Any) -> str:
    """识别"返回体即失败"：{"error"/"err": ...} 或 {"ok"/"success": False}。"""
    if isinstance(out, dict):
        for key in ("error", "err", "error_message"):
            val = out.get(key)
            if val:
                return str(val)[:300]
        _st = str(out.get("status") or "").lower()
        if _st in ("error", "failed", "fail"):
            return str(out.get("error_msg") or out.get("stderr") or "status=error")[:300]
        for _k in ("exit_code", "returncode", "exit_status"):
            _v = out.get(_k)
            if isinstance(_v, int) and _v != 0:
                return ("%s=%d %s" % (_k, _v, str(out.get("stderr") or out.get("stdout") or "")))[:300]
        for key in ("ok", "success"):
            if out.get(key) is False:
                return str(out.get("message") or out.get("msg")
                           or f"{key}=False")[:300]
    return ""


# ---------------------------------------------------------------------------
# 注入：包装 ToolRegistry.call
# ---------------------------------------------------------------------------
def install_registry_hook(registry_module: Any) -> dict:
    reg_cls = getattr(registry_module, "ToolRegistry", None)
    if reg_cls is None:
        return {"installed": False, "reason": "ToolRegistry 缺失"}
    if getattr(reg_cls, "_ire_retry_guard_patched", False):
        return {"installed": True, "already": True}
    if not is_enabled():
        return {"installed": False, "reason": "retry_guard 未启用"}
    orig_call = reg_cls.call
    _ORIG["call"] = orig_call

    @functools.wraps(orig_call)
    def call(self, *args, **kwargs):
        name = args[0] if args else kwargs.get("name")
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        verdict: dict[str, Any] = {}
        try:
            verdict = check_strategy(str(name), arguments)
        except Exception as exc:  # noqa: BLE001
            logger.debug("重试护栏检查异常，放行原调用：%s", exc)
            verdict = {}
        if verdict.get("blocked"):
            raise _tool_error(str(verdict.get("message")))
        fp = verdict.get("fingerprint")
        try:
            out = orig_call(self, *args, **kwargs)
        except BaseException as exc:
            try:
                note_result(str(name), arguments, exc, fp)
            except Exception:  # noqa: BLE001
                pass
            raise
        # P0 修复（2026-09-25）：工具"吞异常返回错误体"（如 {"error": ...}）此前
        # 一律记 ok，使同一指纹的失败提交永远不被拦截 → 同签名无限重试
        # （code_exec signature=de23c9d352011f7e、repeat_index 5→6 即源于此）。
        # 现对受约束清单内的工具识别错误返回体并记账为失败，使"必须改变策略"
        # 真正生效；仅记账、不改变本次返回值，成功路径与其它工具行为不变。
        _err_text = _result_error(out) if _is_guarded(str(name)) else ""
        try:
            if _err_text:
                note_result(str(name), arguments, _ToolResultFailure(_err_text), fp)
            else:
                note_result(str(name), arguments, None, fp)
        except Exception:  # noqa: BLE001
            pass
        return out

    reg_cls.call = call
    reg_cls._ire_retry_guard_patched = True  # type: ignore[attr-defined]
    info = {"installed": True, "patched": ["ToolRegistry.call(strategy_fingerprint)"],
            "guarded_tools": list(_cfg().get("guarded_tools") or []),
            "state_file": _state_path()}
    _INSTALL_INFO.update(info)
    logger.info("P1-4 重试策略指纹约束已挂载：%s", info)
    return dict(info)


def _tool_error(message: str) -> BaseException:
    try:
        from ..tools.registry import ToolError
        return ToolError(message)
    except Exception:  # noqa: BLE001
        return RuntimeError(message)


class _ToolBlock(Exception):
    """内部标记：区分"被护栏拒绝"与其它异常，避免二次记账。"""


# ---------------------------------------------------------------------------
# 注入：critical 模式收窄（approval_gate._code_is_critical）
# ---------------------------------------------------------------------------
def install_critical_narrowing() -> dict:
    pol = policy_loader.policy("critical_patterns_ext.json")
    if not isinstance(pol, dict) or not bool(pol.get("enabled", True)):
        return {"installed": False, "reason": "critical_patterns_ext.json 未启用/缺失"}
    patterns = [str(p) for p in (pol.get("patterns") or []) if isinstance(p, str) and p.strip()]
    if not patterns:
        return {"installed": False, "reason": "外置正则清单为空（保持原判定，避免放宽）"}
    try:
        from ..security import approval_gate as ag
    except Exception as exc:  # noqa: BLE001
        return {"installed": False, "reason": f"approval_gate 导入失败：{exc}"}
    orig = _ORIG.get("_code_is_critical") or getattr(ag, "_code_is_critical", None)
    if not callable(orig):
        return {"installed": False, "reason": "_code_is_critical 缺失"}
    if getattr(orig, "_ire_critical_narrowed", False):
        return {"installed": True, "already": True}
    _ORIG["_code_is_critical"] = orig
    excepted_tools = {str(x).lower() for x in (pol.get("excepted_tools") or [])}

    strip_comments = bool(pol.get("strip_comments", True))

    @functools.wraps(orig)
    def code_is_critical(code_str: str) -> bool:
        text = str(code_str or "")
        if strip_comments:
            text = "\n".join(line for line in text.splitlines()
                             if not line.strip().startswith(("#", "//", "*")))
        compact = re.sub(r"\s+", " ", text).strip()
        if not compact:
            return False
        for pat in patterns:
            try:
                if re.search(pat, compact, flags=re.IGNORECASE):
                    return True
            except re.error:  # 坏正则跳过，不影响其它模式
                continue
        return False

    code_is_critical._ire_critical_narrowed = True  # type: ignore[attr-defined]
    ag._code_is_critical = code_is_critical
    rebound = policy_loader._rebind_aliases(orig, code_is_critical, "_code_is_critical")
    info = {"installed": True, "pattern_count": len(patterns),
            "rebound_modules": rebound, "excepted_tools": sorted(excepted_tools)}
    if excepted_tools:
        info["excepted_note"] = "excepted_tools 仅记录（未接管 _is_critical_action，避免放大放行面）"
    _INSTALL_INFO["critical"] = info
    logger.info("P1-4 critical 模式收窄已挂载：%s", info)
    return info


def install(registry_module: Any = None) -> dict:
    out: dict[str, Any] = {"critical": install_critical_narrowing()}
    if registry_module is not None:
        out["registry"] = install_registry_hook(registry_module)
    return out


def summary() -> dict:
    _load_state()
    with _LOCK:
        items = sorted(_LEDGER.items(),
                       key=lambda kv: int((kv[1] or {}).get("fails") or 0), reverse=True)
    top = [{"fingerprint": fp, "tool": (ent or {}).get("tool"),
            "fails": (ent or {}).get("fails"), "rejects": (ent or {}).get("rejects"),
            "last_error": str((ent or {}).get("last_error") or "")[:120]} for fp, ent in items[:10]]
    return {"enabled": is_enabled(), "info": dict(_INSTALL_INFO),
            "fingerprints": len(_LEDGER), "top": top, "state_file": _state_path()}


def status() -> dict:
    return {"enabled": is_enabled(), "info": dict(_INSTALL_INFO),
            "state_file": _state_path(),
            "guarded_tools": list(_cfg().get("guarded_tools") or [])}


if __name__ == "__main__":  # pragma: no cover —— 诊断入口
    import sys as _sys
    if "--summary" in _sys.argv:
        print(json.dumps(summary(), ensure_ascii=False, indent=1))
