"""P0-② 工具/代码执行失败可归因（错误指纹 + 同因去重计数 + 代码正文落盘）。

背景（方案 P0-2 取证）：
app.log 里 code_exec 出现"190 次即时失败"，但每条只有一句 error：
- 无法区分"190 次同一个错误"还是"190 个不同错误"（盲区）；
- 没有失败时的代码正文 / traceback，无法定位是哪段代码崩的；
- 归因数据不落盘、不可检索，事后只能靠人肉翻日志。

落地方式（纯新增 + 运行时挂载，不改 A 类文件）：
- 包装 ToolRegistry.register：给每个工具的 run 注入"异常捕获"钩子，把 traceback
  文本塞进 thread-local 槽位（不依赖工具返回体是否含 stderr）；
- 包装 ToolRegistry.call：调用结束后落盘一条结构化失败记录；
- 记录字段：seq / ts / run_id / tool / status / error_type / error_msg /
  signature（错误指纹）/ repeat_index（同指纹第几次）/ traceback / code_body
  （截断）/ args_keys / dropped_args / cwd_meta / result_keys / duration_ms；
- 日志 logs/exec_failures.jsonl 追加写，单文件超限自动滚动 .1；
- 查询：`python -m backend.exec_forensics --tail 20 --tool code_exec`（见 __main__）。

开关：config.EXEC_FORENSICS_ENABLED=False 或策略文件 exec_forensics.enabled=false
时完全不装钩子（回退旧行为）。
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from typing import Any

from . import config
from . import policy_loader
__all__ = ["is_enabled", "log_path", "new_run_id", "wrap_tool_instance", "begin", "finish", "read_records", "summarize", "session_summary"]

logger = logging.getLogger("ire_agi.runtime.forensics")

_LOCK = threading.RLock()
_SLOT = threading.local()          # 线程内异常槽：{"tb": {tool: traceback_text}}
_RUN: dict[str, Any] = {"run_id": 0, "seq": 0}
_SIG_COUNTS: dict[str, int] = {}
_WRAPPED_TOOLS: set = set()

_DEFAULT: dict[str, Any] = {
    "enabled": True,
    "log_file": "logs/exec_failures.jsonl",
    "max_tb_chars": 4000,
    "max_code_chars": 2000,
    "max_file_mb": 32,
}

_CODE_ARG_KEYS = ("code", "command", "script", "cmd", "source", "shell", "expression")
_VOLATILE = re.compile(
    r"(0x[0-9a-fA-F]+|\b\d{2,}\b|[A-Za-z]:[\\/][^\s\"']+|/tmp/[^\s\"']+|"
    r"[0-9a-fA-F]{8,}|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})")


def _policy() -> dict:
    raw = policy_loader.policy("runtime_policy.json")
    section = raw.get("exec_forensics") if isinstance(raw, dict) else None
    merged = dict(_DEFAULT)
    if isinstance(section, dict):
        merged.update({k: v for k, v in section.items()})
    return merged


def is_enabled() -> bool:
    pol = _policy()
    return bool(getattr(config, "EXEC_FORENSICS_ENABLED", True)) and bool(
        pol.get("enabled", True))


def log_path() -> str:
    pol = _policy()
    rel = str(pol.get("log_file") or _DEFAULT["log_file"]).replace("\\", "/")
    return os.path.join(policy_loader.project_root(), rel)


def new_run_id(source: str = "") -> int:
    """标记一个新任务轮次（用于把失败记录归到同一轮）。"""
    with _LOCK:
        _RUN["run_id"] += 1
        _RUN["seq"] = 0
        _RUN["source"] = source
        return int(_RUN["run_id"])


def _next_seq() -> int:
    with _LOCK:
        _RUN["seq"] = int(_RUN["seq"]) + 1
        return int(_RUN["seq"])


def _truncate(text: Any, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[:limit] + f"\n...[截断，原长 {len(s)} 字符]"


def _signature(tool: str, error_type: str, error_msg: str,
               code_body: str = "") -> str:
    """失败签名：tool + 错误类型 + 错误消息 + 代码正文特征。

    2026-10-22 FIX：原签名不含 code_body，不同坏代码若产生相同错误消息
    （如都是 "'(' was never closed"）会共享同一签名，repeat_same_signature
    判定失真——把「不同代码的不同失败」误标成「同一失败反复重试」。
    现在把 code_body 归一化摘要并入签名，只有同一段代码的同一失败才算重复。
    """
    norm = _VOLATILE.sub("#", str(error_msg or ""))[:400]
    norm_code = re.sub(r"\s+", "", str(code_body or ""))[-400:]
    raw = f"{tool}|{error_type}|{norm}|{norm_code}".lower()
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:16]


def _norm_path(path: Any) -> str:
    return str(path or "").replace("/", "\\").rstrip("\\").lower()


def _rotate_if_needed(path: str, max_mb: int) -> None:
    try:
        if max_mb <= 0 or not os.path.exists(path):
            return
        if os.path.getsize(path) <= max_mb * 1024 * 1024:
            return
        rolled = path + ".1"
        if os.path.exists(rolled):
            os.remove(rolled)
        os.replace(path, rolled)
        logger.info("失败归因日志已滚动：%s -> %s", path, rolled)
    except Exception:  # noqa: BLE001
        pass


def _append(record: dict) -> None:
    try:
        pol = _policy()
        path = log_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _rotate_if_needed(path, int(pol.get("max_file_mb") or 32))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("失败归因落盘异常（已忽略）：%s", exc)


# ---------------------------------------------------------------------------
# [V8纠偏补齐 2026-11-01] 动态源推断：component/source 写入层
# 背景：此前 exec_failures 新记录 component/source 恒空，组件熵索引退化为
# 按 tool 名聚合，无法度量"真实组件失败率"。这里在 begin() 时从调用上下文
# （调用栈最近外部帧的模块路径 + 模块/线程名语义）推断动态来源：
#   - component：最近非 forensics/runtime_patch 帧所属模块路径（去 backend. 前缀），
#     如 tools.code_exec / agents.wgh_goal_generator / core.cognitive；
#   - source：调用来源类别 cognitive / subagent / wgh / watchdog / manual，
#     按帧模块名与线程名启发式归类；
#   - 任何异常或缺省回退 "unknown"，向后兼容（旧读取接口不依赖新字段）。
# 落盘带 component/source 后，rsi_self_mirror.refresh_failure_patterns 的
# _component_of 优先取该字段按"真实组件"聚合失败率。
# ---------------------------------------------------------------------------
def _capture_origin() -> dict:
    """从调用栈采集动态来源（component + source + thread_name）。"""
    out = {"component": "unknown", "source": "unknown", "thread_name": ""}
    try:
        out["thread_name"] = threading.current_thread().name or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        frame = sys._getframe()
        frames = []
        while frame is not None and len(frames) < 50:
            frames.append(frame)
            frame = frame.f_back
        mods: list = []
        for fr in frames:
            mod = str(fr.f_globals.get("__name__") or "")
            if mod and not mod.startswith("__"):
                mods.append(mod)
        # 过滤本模块与挂载器帧，取最近外部调用帧
        ext = [m for m in mods
               if "exec_forensics" not in m and "runtime_patch" not in m
               and "ire_agi.core.runtime." not in m]
        if not ext:
            ext = ["unknown"]
        for m in ext:
            if m.startswith("backend."):
                out["component"] = m[len("backend."):]
                break
        else:
            out["component"] = ext[0].replace(".", "_")
        blob = ("|".join(ext) + " " + out["thread_name"]).lower()
        if any(k in blob for k in ("wgh", "goal_generator", "curiosity")):
            out["source"] = "wgh"
        elif any(k in blob for k in ("subagent", "agent_manager", "main_agent")):
            out["source"] = "subagent"
        elif any(k in blob for k in ("cognitive", "agi_core", "conscious", "brain")):
            out["source"] = "cognitive"
        elif any(k in blob for k in ("watchdog", "guard", "health", "monitor")):
            out["source"] = "watchdog"
        elif any(k in blob for k in ("backend.tools", ".tools",
                                     "manual", "shell", "registry", "code_exec")):
            out["source"] = "manual"
    except Exception:  # noqa: BLE001
        pass
    return out


_LAST_COMP_REFRESH = [0.0]


def _maybe_refresh_component_index() -> None:
    """落盘后把组件失败率聚合进组件熵索引（节流 120s，静默失败）。

    rsi_self_mirror.refresh_failure_patterns 以 exec_failures.jsonl 为数据源，
    记录带 component/source 后即可按真实组件聚合（sample_limit=2000）。
    """
    try:
        now = time.time()
        if now - _LAST_COMP_REFRESH[0] < 120.0:
            return
        _LAST_COMP_REFRESH[0] = now
        from .evolution.rsi_self_mirror import refresh_failure_patterns
        refresh_failure_patterns(sample_limit=2000)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 采证：工具实例包装（捕获 traceback，不依赖工具返回体）
# ---------------------------------------------------------------------------
def wrap_tool_instance(tool: Any) -> bool:
    """给工具实例的 run 注入异常捕获钩子（幂等）。"""
    if tool is None or getattr(tool, "_ire_forensics_wrapped", False):
        return False
    run = getattr(tool, "run", None)
    if not callable(run):
        return False
    name = str(getattr(tool, "name", "") or "")

    @functools.wraps(run)
    def wrapped(*args, **kwargs):
        try:
            return run(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            try:
                slot = _SLOT.__dict__.setdefault("tb", {})
                slot[name] = "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__))
            except Exception:  # noqa: BLE001
                pass
            raise

    try:
        tool.run = wrapped
        tool._ire_forensics_wrapped = True  # type: ignore[attr-defined]
        return True
    except Exception:  # noqa: BLE001
        return False


def _pop_traceback(tool: str) -> str:
    try:
        slot = _SLOT.__dict__.get("tb") or {}
        return str(slot.pop(tool, "") or "")
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def _looks_failed(out: Any, exc: BaseException | None) -> tuple[bool, str, str]:
    """返回 (是否失败, error_type, error_msg)。判定规则对齐 registry._verdict_status。"""
    if exc is not None:
        return True, type(exc).__name__, str(exc)
    if not isinstance(out, dict):
        return False, "", ""
    status = str(out.get("status") or "").lower()
    body = out.get("result") if isinstance(out.get("result"), dict) else out
    if isinstance(body, dict):
        if body.get("success") is False or body.get("ok") is False:
            return True, "result_flag", str(body.get("error") or body.get("message") or body.get("reason") or "success=False")
        ec = body.get("exit_code")
        if isinstance(ec, int) and ec != 0:
            return True, "exit_code", str(body.get("stderr") or body.get("error") or f"exit_code={ec}")
        if "success" not in body and "ok" not in body:
            err = body.get("error")
            if isinstance(err, str) and err.strip():
                return True, "error_field", err
    if status in ("error", "exception", "failed"):
        return True, "status", str(out.get("error") or out.get("message") or out.get("reason") or status)
    return False, "", ""


# ---------------------------------------------------------------------------
# [P0-20261101] 截断细分量表（Phase 0 项2：截断指标量化）
#   判定规则与 rsi_self_mirror._pattern_key 对齐（trunc_ 前缀族），保证
#   组件熵索引与 exec_failures 的 truncation 标记口径一致；同时补充
#   done_reason 细分：length（输出长度超限/截断提示）与 unclosed（未闭合字符）。
# ---------------------------------------------------------------------------
_TRUNC_UNCLOSED_PATTERNS = (
    "was never closed", "unexpected eof", "unterminated", "not closed",
    "unclosed", "unbalanced", "incomplete", "trunc", "截断",
)
_TRUNC_LENGTH_PATTERNS = (
    "max_length", "maximum", "too long", "exceed", "limit", "长度", "过长",
    "token limit", "budget",
)


def _classify_truncation(error_type: str, error_msg: str,
                         code_body: str = "") -> dict | None:
    """细分截断标记；非截断失败返回 None。

    返回结构：{"flagged": True, "done_reason": "length"|"unclosed",
               "detail": 命中依据（截断原因描述）}
    """
    text = " ".join([str(error_type or ""), str(error_msg or "")]).lower()
    body = str(code_body or "")
    if any(p in text for p in _TRUNC_UNCLOSED_PATTERNS) or \
       body.count("[") > body.count("]") or body.count("(") > body.count(")"):
        # 未闭合字符类型（语法结构截断）
        reason = "unclosed"
        detail = "syntax_unclosed"
        if any(m in text for m in ("length", "too long", "exceed", "limit", "max")):
            reason = "length"
            detail = "length_exceed_in_unclosed"
        return {"flagged": True, "done_reason": reason, "detail": detail,
                "match": next((p for p in _TRUNC_UNCLOSED_PATTERNS if p in text), "code_body_structure")}
    if any(k in text for k in _TRUNC_LENGTH_PATTERNS) or \
            any(k in body.lower() for k in ("截断", "max_length", "too long")):
        return {"flagged": True, "done_reason": "length", "detail": "length_exceed",
                "match": next((k for k in _TRUNC_LENGTH_PATTERNS
                               if k in text or k in body.lower()), "")}
    return None


def _cwd_meta(out: Any, arguments: Any) -> dict:
    meta: dict[str, Any] = {}
    body = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else out
    for src in (body, arguments):
        if not isinstance(src, dict):
            continue
        for key in ("cwd", "_cwd_meta", "note", "workdir"):
            if key in src and key not in meta:
                meta[key] = src.get(key)
    return meta


def _code_body(arguments: Any) -> str:
    if isinstance(arguments, str):
        return arguments
    if not isinstance(arguments, dict):
        return ""
    for key in _CODE_ARG_KEYS:
        val = arguments.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _dropped_args(arguments: Any) -> list:
    """形同未传 / 被丢弃的参数键（值为 None 或空串）。"""
    if not isinstance(arguments, dict):
        return []
    return sorted(k for k, v in arguments.items() if v is None or v == "")


# ---------------------------------------------------------------------------
# 调用生命周期
# ---------------------------------------------------------------------------
def begin(tool: str, arguments: Any) -> dict:
    _pop_traceback(str(tool or ""))  # 清理历史残渣，避免误挂到本次调用
    # [#4-20261102 遗留#4] component 显式化：优先消费上层显式标注
    # （goal/agent 层在 arguments 中携带 "component"/"source" 字段即为显式上下文传递），
    # 不再仅凭调用栈启发式推断；未显式标注时回退栈推断，旧读取接口零影响。
    origin = _capture_origin()
    if isinstance(arguments, dict):
        for _k in ("component", "source"):
            _v = arguments.get(_k)
            if isinstance(_v, str) and _v.strip():
                origin[_k] = _v.strip()
    return {"t0": time.time(), "tool": str(tool or ""), "arguments": arguments,
            "run_id": int(_RUN.get("run_id") or 0),
            "_origin": origin}


def finish(ctx: dict, out: Any = None, exc: BaseException | None = None) -> dict | None:
    """调用结束：失败则落盘一条结构化归因记录。返回记录（未落盘则 None）。"""
    if not is_enabled():
        return None
    try:
        tool = str(ctx.get("tool") or "?")
        arguments = ctx.get("arguments")
        failed, error_type, error_msg = _looks_failed(out, exc)
        tb_text = _pop_traceback(tool)
        if not failed and not tb_text:
            return None
        if failed and not error_msg:
            error_msg = tb_text.splitlines()[-1] if tb_text else "unknown"
        if tb_text and not failed:
            failed, error_type = True, "traceback"
        pol = _policy()
        sig = _signature(tool, error_type, error_msg, _code_body(arguments))
        with _LOCK:
            repeat = _SIG_COUNTS.get(sig, 0) + 1
            _SIG_COUNTS[sig] = repeat
            run_id = int(_RUN.get("run_id") or 0)
        body = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else out
        origin = ctx.get("_origin") or {}
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "seq": _next_seq(),
            "run_id": run_id,
            "tool": tool,
            # [V8纠偏补齐 2026-11-01] 动态源：component/source（缺省回退 unknown，
            # 向后兼容旧读取接口）。落盘后触发组件熵索引节流刷新。
            "component": origin.get("component") or "unknown",
            "source": origin.get("source") or "unknown",
            "thread_name": origin.get("thread_name") or "",
            "status": "error",
            "error_type": error_type,
            "error_msg": _truncate(error_msg, 800),
            "signature": sig,
            "repeat_index": repeat,
            "repeat_same_signature": repeat > 1,
            "traceback": _truncate(tb_text, int(pol.get("max_tb_chars") or 4000)),
            "code_body": _truncate(_code_body(arguments), int(pol.get("max_code_chars") or 2000)),
            "args_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
            "dropped_args": _dropped_args(arguments),
            "cwd_meta": _cwd_meta(out, arguments),
            "result_keys": sorted(body.keys()) if isinstance(body, dict) else [],
            "stderr_present": bool(isinstance(body, dict) and str(body.get("stderr") or "").strip()),
            # [P0-20261101] 项2：截断细分标记（None=非截断；否则含 done_reason）
            "truncation": _classify_truncation(error_type, error_msg,
                                               _code_body(arguments)),
            "duration_ms": round((time.time() - float(ctx.get("t0") or time.time())) * 1000, 1),
        }
        _append(record)
        _maybe_refresh_component_index()
        if repeat == 3:
            logger.warning("检测到同一错误第 %d 次重复（signature=%s tool=%s）：%s",
                           repeat, sig, tool, record["error_msg"][:160])
        return record
    except Exception as exc2:  # noqa: BLE001
        logger.debug("失败归因组装异常（已忽略）：%s", exc2)
        return None


# ---------------------------------------------------------------------------
# 查询（供人工/报告/CLI 使用）
# ---------------------------------------------------------------------------
def read_records(limit: int = 50, tool: str = "", dedup: bool = False) -> list:
    path = log_path()
    if not os.path.exists(path):
        return []
    out: list = []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if tool and rec.get("tool") != tool:
                    continue
                out.append(rec)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取失败归因日志异常：%s", exc)
        return []
    if dedup:
        seen: dict = {}
        for rec in out:
            seen.setdefault(rec.get("signature"), rec)
        out = list(seen.values())
    return out[-limit:]


def summarize(limit: int = 2000) -> dict:
    """按错误指纹聚合，直接回答"是同一个错误重复，还是多个不同错误"。

    [P0-20261101] 项2：增加总体截断统计（truncation_all / trunc_rate）。
    """
    records = read_records(limit=limit)
    groups: dict = {}
    trunc_total = 0
    for rec in records:
        sig = rec.get("signature") or "?"
        g = groups.setdefault(sig, {
            "signature": sig, "count": 0, "tool": rec.get("tool"),
            "error_type": rec.get("error_type"),
            "error_msg": rec.get("error_msg"), "first_ts": rec.get("ts"),
            "last_ts": rec.get("ts"), "sample_code": rec.get("code_body", "")[:200],
            "truncations": 0,
        })
        g["count"] += 1
        g["last_ts"] = rec.get("ts")
        if isinstance(rec.get("truncation"), dict) and rec["truncation"].get("flagged"):
            g["truncations"] += 1
            trunc_total += 1
    ranked = sorted(groups.values(), key=lambda x: -x["count"])
    return {"total_failures": len(records), "distinct_signatures": len(groups),
            "trunc_total": trunc_total,
            "trunc_rate": round(trunc_total / len(records), 4) if records else 0.0,
            "top": ranked[:20]}


def session_summary(limit: int = 2000) -> dict:
    """[P0-20261101] 项2：失败率按生成会话（run_id）聚合。

    每个 run_id 视为一次生成/执行会话，输出该会话失败数、截断数、截断占比
    （trunc_rate），以及主要 component/source，供"截断占比是否下降"做窗口对比。
    """
    records = read_records(limit=limit)
    sess: dict = {}
    for rec in records:
        rid = rec.get("run_id") or 0
        s = sess.setdefault(rid, {
            "run_id": rid, "failures": 0, "truncations": 0,
            "tools": set(), "sources": set(), "components": set(),
            "first_ts": rec.get("ts"), "last_ts": rec.get("ts"),
        })
        s["failures"] += 1
        if isinstance(rec.get("truncation"), dict) and rec["truncation"].get("flagged"):
            s["truncations"] += 1
        if rec.get("tool"):
            s["tools"].add(str(rec["tool"]))
        if rec.get("source"):
            s["sources"].add(str(rec["source"]))
        if rec.get("component"):
            s["components"].add(str(rec["component"]))
        s["last_ts"] = rec.get("ts")
    out = []
    for rid, s in sorted(sess.items(), key=lambda kv: kv[1]["first_ts"] or ""):
        n = s["failures"] or 1
        out.append({
            "run_id": rid,
            "failures": s["failures"],
            "truncations": s["truncations"],
            "trunc_rate": round(s["truncations"] / n, 4),
            "tools": sorted(s["tools"]),
            "sources": sorted(s["sources"]),
            "components": sorted(s["components"]),
            "first_ts": s["first_ts"],
            "last_ts": s["last_ts"],
        })
    total_f = sum(x["failures"] for x in out)
    total_t = sum(x["truncations"] for x in out)
    return {"sessions": len(out), "total_failures": total_f,
            "trunc_total": total_t,
            "trunc_rate": round(total_t / total_f, 4) if total_f else 0.0,
            "per_session": out[-30:]}


def _cli() -> None:
    parser = argparse.ArgumentParser(description="IRE-AGI V8 工具失败归因查询")
    parser.add_argument("--tail", type=int, default=0, help="输出最近 N 条失败记录")
    parser.add_argument("--tool", default="", help="只看某工具")
    parser.add_argument("--dedup", action="store_true", help="同错误指纹只留一条样例")
    parser.add_argument("--summary", action="store_true", help="输出按错误指纹聚合的汇总")
    args = parser.parse_args()
    if args.summary or not args.tail:
        print(json.dumps(summarize(), ensure_ascii=False, indent=2))
    if args.tail:
        for rec in read_records(limit=args.tail, tool=args.tool, dedup=args.dedup):
            print(json.dumps(rec, ensure_ascii=False))


if __name__ == "__main__":  # pragma: no cover
    _cli()
