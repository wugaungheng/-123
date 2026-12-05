"""P0-③ 闭环判定绑定核验证据（消除假闭环）。

背景（方案 P0-3 取证定位）：
- backend/core/cognitive.py:4763 `workflow_done = all("失败" not in s ...) and verify_ok`
  —— verify_ok 只覆盖 _self_verify_artifacts 允许清单内的工具，闭环判定与客观核验
  证据解耦；核验通道失效时，只要步骤文本里没有"失败"字样就判定闭环完成；
- 终答文本里的"已生成 / 已交付 / 产物路径"没有任何证据绑定，
  出现"没生成却报完成"的假闭环时无从拦截。

落地方式（运行时挂载，不改 A 类源码）：
① 采证：包装 ToolRegistry.call —— verify_artifact 的 ok 结果、写类工具在结构化
   字段（path / file_path / output_path / saved_to / artifact ...）里声明的产出路径，
   登记进本轮"证据台账"（run_id 隔离 + 线程锁）；
② 绑定 done：包装 CognitiveCore._self_verify_loop —— 对"声称产出但无 ok=True 证据"
   的路径，先由审计器**自行客观核验**（os.path 检查 + verify_artifact，零 LLM、只读），
   核验通过则补正证据，核验不通过才追加 ok=false 记录 → verify_fail_count>0
   → cognitive 原有逻辑自动把 workflow_done 置 False（不新增第二套完成判定）；
③ 绑定终答：包装 chat / _chat_pipeline / _run_task_workflow —— 对返回体 reply 文本
   做交付声明审计：无证据的路径逐条列出并降级"[任务闭环完成]"抬头；
④ 全程写 logs/delivery_audit.jsonl 留痕。

开关：config.COMPLETION_AUDIT_ENABLED=False 或策略文件 completion_audit.enabled=false。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import threading
import time
from typing import Any

from . import config
from . import policy_loader
from .tools.call_wrapper import classify_error as _classify_tool_error

# ── [V8-VARIANT e29912572_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912572_probe_60
    import time as _v8_time_e29912572_probe_60
    _V8_T0_e29912572_probe_60 = _v8_time_e29912572_probe_60.monotonic()
    _V8_BUDGET_e29912572_probe_60 = 60.0

    def _v8_report_e29912572_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912572_probe_60.monotonic() - _V8_T0_e29912572_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912572_probe_60) and _used > _V8_BUDGET_e29912572_probe_60
        print("[V8-VARIANT e29912572_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912572_probe_60, _over), flush=True)

    _v8_atexit_e29912572_probe_60.register(_v8_report_e29912572_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["is_enabled", "note_user_targets", "note_self_test_coverage", "self_test_coverage_block", "begin_run", "current_run", "enter", "leave", "observe", "audit_before_close", "audit_reply_text", "install_cognitive_hooks", "status"]

logger = logging.getLogger("ire_agi.runtime.completion")

_LOCK = threading.RLock()
_RUN: dict[str, Any] = {"run_id": 0, "depth": 0, "source": "", "started": 0.0,
                        "targets": [], "errors": []}
_VERIFIED: dict[str, dict] = {}   # 归一化路径 -> {ok, ts, tool, run_id, basis}
_CLAIMED: dict[str, dict] = {}    # 归一化路径 -> {tool, ts, run_id}
_RAW_PATHS: dict[str, str] = {}   # 归一化路径 -> 原始大小写路径（供实际磁盘访问）
_BARE_KEYS: set[str] = set()      # 隐患③修复：仅裸文件名（无目录信息）的声称路径 key
_INSTALLED = False
_INSTALL_INFO: dict[str, Any] = {}

_DEFAULT: dict[str, Any] = {
    "enabled": True,
    "bind_done": True,
    "audit_reply": True,
    "rewrite_reply": True,
    "self_verify_claims": True,
    "log_file": "logs/delivery_audit.jsonl",
    "max_paths": 40,
    "max_listed": 10,
}

# 会"产出文件"的工具（其结构化字段中声明的路径视为交付声明，需核验证据）
_WRITE_TOOLS = {
    "file_write", "file_copy", "move_file", "code_exec", "shell", "wsl_executor",
    "image_generation", "image_edit", "gif_generation", "download", "longform_write",
    "docx_write", "pdf_render", "compress", "decompress", "apply_patch",
    "self_edit", "embedded_plugin", "subagent", "mcp_call", "data_analysis",
}

# 结果体中用于声明"我产出了这个文件"的结构化字段（避免把 stdout 里出现的路径误当声明）
_CLAIM_FIELDS = ("path", "file_path", "filepath", "saved_to", "save_path",
                 "output_path", "output_file", "artifact", "artifact_path",
                 "output", "target", "dst", "dest")

_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,6}(?![A-Za-z0-9])")
_PATH_IN_TEXT = re.compile(
    r"([A-Za-z]:[\\/](?:[^\s\"'<>|,;:*?\n]+[\\/])*[^\s\"'<>|,;:*?\n]*\.[A-Za-z0-9]{1,6})")

_CLAIM_PHRASES = ("已生成", "已保存", "已写入", "已交付", "已落盘", "已产出",
                  "生成成功", "写入成功", "文件已", "产物已", "已完成并保存")

_HEADER_DONE = "[任务闭环完成]"
_HEADER_DONE_FAIL = "[任务闭环执行完毕（含失败步骤）]"


def _policy() -> dict:
    raw = policy_loader.policy("runtime_policy.json")
    section = raw.get("completion_audit") if isinstance(raw, dict) else None
    merged = dict(_DEFAULT)
    if isinstance(section, dict):
        merged.update({k: v for k, v in section.items()})
    return merged


def is_enabled() -> bool:
    pol = _policy()
    return bool(getattr(config, "COMPLETION_AUDIT_ENABLED", True)) and bool(
        pol.get("enabled", True))


# ---------------------------------------------------------------------------
# P2FIX_20261006（P2 项3）：用户目标路径核验 + 工具报错闸门
#   背景（副本 1987 实测复现的"假闭环"两形态）：
#     ① 路径混拼型：用户要求写到 /home/v8/.../output/p1_probe_real.txt，回复仍称
#        [任务闭环完成]，审计判 evidenced=1/unverified=0 —— 因为原实现只审"回复里
#        出现的路径"，而被改写后的混拼路径本身有存在性证据，等于自拼路径自证；
#     ② 工具报错型：wsl_executor 连续 status=error、code_exec 亦 error，回复仍贴出
#        "ls 输出"并称成功 —— 原实现没有任何"执行失败"闸门。
#   本块只做只读判定与文本提示：不伪造通过、不放宽红线、不改写证据台账。
#   开关沿用 completion_audit 策略（enabled / audit_reply / rewrite_reply）。
#   回滚：删除本块并还原 audit_reply_text / begin_run / observe / 包装器四处小改。
# ---------------------------------------------------------------------------
_USER_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/](?:[^\s\"\'<>|,;:*?\n]+[\\/])*[^\s\"\'<>|,;:*?\n]*\.[A-Za-z0-9]{1,6}"
    r"|/(?:home|mnt|tmp|root|workspace|opt|var|data|user)/[^\s\"\'<>|,;:*?\n]*\.[A-Za-z0-9]{1,6}")
_PATH_IN_TEXT_POSIX = re.compile(
    r"(/(?:home|mnt|tmp|root|workspace|opt|var|data|user)/[^\s\"\'<>|,;:*?\n]*)")


def note_user_targets(text: str) -> None:
    """P2FIX_20261006（P2 项3）：登记本轮用户指令中的"目标路径"台账（失败静默）。"""
    try:
        if not isinstance(text, str) or not text.strip():
            return
        found = []
        for _m in _USER_PATH_RE.finditer(text):
            _cand = _m.group(0).strip().strip('"').strip("'")
            if _cand and _cand not in found:
                found.append(_cand)
        if not found:
            return
        with _LOCK:
            _tg = _RUN.setdefault("targets", [])
            for _cand in found:
                if _cand not in _tg:
                    _tg.append(_cand)
            if len(_tg) > 20:
                del _tg[:-20]
        _audit_log({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "user_targets",
                    "run_id": current_run(), "targets": found[:20]})
    except Exception as exc:  # noqa: BLE001
        logger.debug("用户目标路径登记异常（已忽略）：%s", exc)


def _target_exists(path: str) -> tuple[bool, str]:
    """P2FIX_20261006（P2 项3-①）：只读检查"用户目标路径"下是否真有产物。"""
    try:
        p = os.path.expanduser(str(path))
        if os.path.isdir(p):
            return True, "用户目标路径存在（目录）"
        if os.path.isfile(p):
            size = os.path.getsize(p)
            return (size > 0), f"用户目标路径存在（size={size}）"
        return False, "用户目标路径在磁盘上不存在"
    except Exception as exc:  # noqa: BLE001
        return False, f"用户目标路径检查异常：{exc}"


def _check_user_targets(verified: dict, max_listed: int) -> list:
    """P2FIX_20261006（P2 项3-①）：按用户目标路径核验（判据以用户目标为准）。"""
    out = []
    try:
        for _tpath in list(_RUN.get("targets") or [])[:max_listed]:
            _key = _norm(_tpath)
            if _key and verified.get(_key, {}).get("ok"):
                continue
            _ok, _why = _target_exists(_tpath)
            if not _ok:
                out.append((str(_tpath), _why))
    except Exception as exc:  # noqa: BLE001
        logger.debug("用户目标路径核验异常（已忽略）：%s", exc)
    return out


def _user_target_block(missing: list, max_listed: int) -> str:
    lines = [f"- {p}（{why}）" for p, why in missing[:max_listed]]
    return ("\n\n[闭环审计·用户目标路径] 用户指定要产出/写入的目标路径经客观检查无产物，"
            "本轮不得结案（判据以用户目标路径为准，不接受自拼路径自证）：\n"
            + "\n".join(lines)
            + "\n请按用户给定路径重新写入并核验；确实无法写入时，请如实说明原因。")


def _out_error_brief(out: Any) -> str:
    """P2FIX_20261006（P2 项3-②）：判断工具返回体是否表示执行失败。"""
    if not isinstance(out, dict):
        return ""
    err = out.get("error") or ""
    err = err.strip()
    if err:
        return err[:200]
    success = out.get("success")
    if success is False:
        result = out.get("result") or out.get("message") or "success=false"
        return result[:200]
    status = out.get("status") or ""
    status = status.strip().lower()
    if status in ("error", "failed", "fail"):
        result = out.get("result") or out.get("message") or f"status={status}"
        return result[:200]
    ec = out.get("exit_code")
    if (isinstance(ec, int) and ec != 0 and success is not False
            and ("stdout" in out or "stderr" in out or "exit_code" in out)):
        stderr = out.get("stderr") or ""
        return f"exit_code={ec}；stderr={stderr[:150]}"
    return ""


def _note_tool_error(tool: str, out: Any, arguments: Any = None) -> None:
    """P2FIX_20261006（P2 项3-②）：采集本轮工具执行报错（失败静默）。"""
    try:
        brief = _out_error_brief(out)
        if not brief:
            return
        with _LOCK:
            errs = _RUN.setdefault("errors", [])
            errs.append({"tool": str(tool or "?"), "brief": brief})
            if len(errs) > 50:
                del errs[:-50]
    except Exception:  # noqa: BLE001
        pass


def _tool_error_block(errs: list) -> str:
    lines = [f"- {e.get('tool')}：{e.get('brief')}" for e in errs[:5]]
    return ("\n\n[闭环审计·执行失败] 本轮存在工具执行报错，失败步骤不得表述为成功、"
            "也不得以'任务闭环完成'结案：\n" + "\n".join(lines)
            + "\n请如实说明失败原因后重试，或改用其它可用路径；禁止编造成功结果。")


# ---------------------------------------------------------------------
# D 修复（2026-10-10）：全功能自检覆盖率勾稽
# 自检清单应测项 vs 实际执行项（从本轮工具日志提取），覆盖率不足时
# audit 输出降级块，且 cognitive 侧 done=True 判定联动不通过。
# ---------------------------------------------------------------------
_SELF_TEST_TRIGGER_RE = re.compile(
    r"(检测所有功能|测试所有功能|功能自检|自检|检测功能|检查所有功能|全功能检测)")
_SELF_TEST_ITEMS: list[tuple[str, str]] = [
    ("文件读写", r"file_write|file_read"),
    ("代码执行", r"code_exec"),
    ("技能库读取", r"skill|技能"),
    ("日志读取", r"日志|read_log|log_reader|logs[/\\]"),
    ("搜索子系统", r"search_files|search_multi|search_news|search_deep|web_search|local_search"),
    ("记忆", r"memory|记忆|local_memory"),
    ("具身熵感应", r"entropy|embodied|具身|熵"),
    ("工具调用链", r"tools?\.call|subagent|task_workflow|workflow_done"),
]
_SELF_TEST_ITEM_RE = {name: re.compile(rx, re.IGNORECASE) for name, rx in _SELF_TEST_ITEMS}


def note_self_test_coverage(task_text: str, tool_logs: list) -> None:
    """自检任务记账：从本轮工具日志提取实际覆盖的自检项（供覆盖率勾稽）。"""
    try:
        if not is_enabled():
            return
        if not _SELF_TEST_TRIGGER_RE.search(str(task_text or "")):
            return
        covered = set()
        for entry in tool_logs or []:
            if not isinstance(entry, dict):
                continue
            blob = " ".join([
                str(entry.get("tool") or ""),
                str(entry.get("arguments") or ""),
                str(entry.get("result") or ""),
            ])
            for name, rx in _SELF_TEST_ITEM_RE.items():
                if rx.search(blob):
                    covered.add(name)
        with _LOCK:
            _RUN["self_test_task"] = True
            _RUN["self_test_covered"] = sorted(covered)
    except Exception:  # noqa: BLE001
        pass


def self_test_coverage_block() -> str:
    """自检覆盖率勾稽：应测项 vs 实际执行项；缺项时返回降级块（不得宣告完整闭环）。"""
    try:
        with _LOCK:
            if not _RUN.get("self_test_task"):
                return ""
            covered = set(_RUN.get("self_test_covered") or [])
        missing = [name for name, _ in _SELF_TEST_ITEMS if name not in covered]
        lines = [f"- {name}：{'已覆盖' if name in covered else '未覆盖'}"
                 for name, _ in _SELF_TEST_ITEMS]
        head = ("\n\n[闭环审计·功能自检覆盖率] 本轮为全功能自检任务，清单应测 "
                + str(len(_SELF_TEST_ITEMS)) + " 项、实际执行 " + str(len(covered))
                + " 项：\n" + "\n".join(lines))
        if missing:
            head += ("\n未覆盖项：" + "、".join(missing)
                     + "；覆盖率不足，不得以[任务闭环完成]结案，必须补测缺项后再宣告完成。")
        return head
    except Exception:  # noqa: BLE001
        return ""


def _norm(path: Any) -> str:
    """路径归一 → 工程内真实位置（2026-09-30 · RESIDUAL_FIX_20260930 隐患③修复）。

    原实现只做小写 + 反斜杠替换，导致同一物理文件的不同写法（绝对路径 / 工程内相对路径 /
    裸文件名 / 大小写差异）被判成互不相同的 key：某条别名已拿到 ok=True 证据时，另一条
    别名仍按"无证据"处理，交给 os.path.exists(raw) 用原始相对路径去碰运气，命中不了就
    误计 new_failures（delivery_audit.jsonl 实证：latest_image.png 等裸名 + 相对路径形态）。
    现改为：相对路径以工程根为基准补全 → os.path.realpath 归一（解析 .. / 软链 / 大小写）
    → 再统一为小写反斜杠 key，使同一物理文件的全部别名收敛为同一 key。
    """
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    raw = raw.replace("\\", "/")
    try:
        cand = raw if os.path.isabs(raw) else os.path.join(policy_loader.project_root(), raw)
        cand = os.path.realpath(cand)
    except Exception:  # noqa: BLE001
        cand = raw
    return cand.replace("/", "\\").rstrip("\\").lower()


def _is_bare_name(path: Any) -> bool:
    """是否"纯裸文件名"（无目录分隔符、无盘符）——按隐患③口径不计入闭环失败。"""
    raw = str(path or "").strip().strip('"').strip("'").replace("\\", "/")
    if not raw or raw.endswith("/"):
        return False
    return "/" not in raw and not re.match(r"^[A-Za-z]:", raw)


def _alias_ok(key: str) -> bool:
    """同一 realpath 的任一别名拿到 ok=True 证据即视为 ok。

    _norm 已把"绝对 / 相对 / 裸名 / 大小写 / 软链"等别名收敛到同一 key，故通常即
    _VERIFIED[key].ok；此处额外按原始路径重归一比对一次，兼容 key 由旧口径写入的历史场景。
    """
    if not key:
        return False
    hit = _VERIFIED.get(key)
    if isinstance(hit, dict) and hit.get("ok"):
        return True
    for k, v in list(_VERIFIED.items()):
        if not isinstance(v, dict) or not v.get("ok"):
            continue
        raw = _RAW_PATHS.get(k) or ""
        if raw and _norm(raw) == key:
            return True
    return False


def _audit_log(record: dict) -> None:
    try:
        pol = _policy()
        rel = str(pol.get("log_file") or _DEFAULT["log_file"]).replace("\\", "/")
        path = os.path.join(policy_loader.project_root(), rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 轮次管理
# ---------------------------------------------------------------------------
def begin_run(source: str = "") -> int:
    with _LOCK:
        _RUN["run_id"] = int(_RUN["run_id"]) + 1
        _RUN["source"] = source
        _RUN["started"] = time.time()
        _VERIFIED.clear()
        _CLAIMED.clear()
        _RAW_PATHS.clear()
        _BARE_KEYS.clear()
        # P2FIX_20261006（P2 项3）：逐轮清空用户目标路径 / 工具报错台账
        _RUN["targets"] = []
        _RUN["errors"] = []
        # P3FIX_20261018（口径对齐）：逐轮清空统一审计对象明细（claimed/verified/counted/basis/error_type）
        _RUN["audit_details"] = []
        try:  # 与失败归因日志共用同一 run_id，便于交叉定位
            from . import exec_forensics
            exec_forensics.new_run_id(source)
        except Exception:  # noqa: BLE001
            pass
        return int(_RUN["run_id"])


def current_run() -> int:
    return int(_RUN.get("run_id") or 0)


def enter() -> int:
    with _LOCK:
        _RUN["depth"] = int(_RUN.get("depth") or 0) + 1
        return int(_RUN["depth"])


def leave() -> int:
    with _LOCK:
        _RUN["depth"] = max(0, int(_RUN.get("depth") or 0) - 1)
        return int(_RUN["depth"])


# ---------------------------------------------------------------------------
# ① 采证
# ---------------------------------------------------------------------------
def _collect_claim_paths(value: Any, depth: int = 0) -> list:
    """从结果体/参数的结构化字段里收集"声明产出"的路径。"""
    found: list = []
    if depth > 3:
        return found
    if isinstance(value, dict):
        for key, val in value.items():
            lk = str(key).lower()
            if lk in _CLAIM_FIELDS and isinstance(val, str) and val.strip():
                if _EXT_RE.search(val) or "\\" in val or "/" in val:
                    found.append(val.strip())
            elif lk in _CLAIM_FIELDS and isinstance(val, (list, tuple)):
                for item in val:
                    if isinstance(item, str) and item.strip():
                        found.append(item.strip())
            elif isinstance(val, (dict, list)) and lk not in ("messages", "schema"):
                found.extend(_collect_claim_paths(val, depth + 1))
    elif isinstance(value, list):
        for item in value:
            found.extend(_collect_claim_paths(item, depth + 1))
    return found


def observe(tool: str, arguments: Any, out: Any) -> None:
    """包装 ToolRegistry.call 的采证口（失败静默）。"""
    if not is_enabled():
        return
    try:
        name = str(tool or "")
        # P2FIX_20261006（P2 项3-②）：记录本轮工具报错，供终答审计禁止假闭环结案
        _note_tool_error(name, out, arguments)
        run_id = current_run()
        body = out.get("result") if isinstance(out, dict) and isinstance(out.get("result"), dict) else out
        if name == "verify_artifact":
            path = ""
            if isinstance(arguments, dict):
                path = str(arguments.get("path") or arguments.get("file") or "")
            if not path and isinstance(body, dict):
                path = str(body.get("path") or "")
            ok = bool(isinstance(body, dict) and body.get("ok"))
            candidates = _collect_claim_paths(body) or ([path] if path else [])
            with _LOCK:
                for cand in candidates:
                    key = _norm(cand)
                    if not key:
                        continue
                    _RAW_PATHS.setdefault(key, cand)
                    prev = _VERIFIED.get(key)
                    if prev is None or (ok and not prev.get("ok")):
                        _VERIFIED[key] = {"ok": ok, "ts": time.time(), "tool": name,
                                          "run_id": run_id, "basis": "verify_artifact"}
            return
        if name in _WRITE_TOOLS:
            paths = _collect_claim_paths(body) + _collect_claim_paths(arguments)
            with _LOCK:
                for cand in paths:
                    key = _norm(cand)
                    if key:
                        _RAW_PATHS.setdefault(key, cand)
                        if _is_bare_name(cand):
                            _BARE_KEYS.add(key)
                        _CLAIMED.setdefault(key, {"tool": name, "ts": time.time(),
                                                  "run_id": run_id})
    except Exception as exc:  # noqa: BLE001
        logger.debug("闭环采证异常（已忽略）：%s", exc)




def _verified_ok(key: str) -> bool:
    with _LOCK:
        rec = _VERIFIED.get(key)
    return bool(rec and rec.get("ok"))


# ---------------------------------------------------------------------------
# ② 闭环判定绑定核验证据
# ---------------------------------------------------------------------------
def _self_verify_path(engine: Any, path: str) -> tuple[bool, str]:
    """审计器自行客观核验（零 LLM、只读）：os.path 检查 + verify_artifact。"""
    try:
        if os.path.isdir(path):
            nonempty = bool(os.listdir(path))
            return nonempty, "os.path.isdir 客观检查" + ("" if nonempty else "（目录为空）")
        if not os.path.exists(path):
            return False, "os.path.exists=False（路径不存在）"
        tools = getattr(engine, "tools", None)
        if tools is None or not hasattr(tools, "call"):
            size = os.path.getsize(path)
            return size > 0, f"os.path 客观检查（size={size}）"
        for kwargs in ({"type": "file", "path": path, "allow_sandbox": True},
                       {"type": "file", "path": path}):
            try:
                res = tools.call("verify_artifact", kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.debug("审计自核验调用异常：%s", exc)
                continue
            body = res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else res
            if isinstance(body, dict) and "ok" in body:
                reason = str(body.get("reason") or body.get("error") or "").strip()
                return bool(body.get("ok")), f"verify_artifact：{reason or body.get('ok')}"
        size = os.path.getsize(path)
        return size > 0, f"os.path 客观检查（size={size}）"
    except Exception as exc:  # noqa: BLE001
        return False, f"核验异常：{exc}"


def audit_before_close(engine: Any, records: Any) -> tuple[list, int, list]:
    """在 _self_verify_loop 之后追加：声称产出但缺证据的条目。

    返回 (附加记录, 新增失败数, 明细)。
    """
    if not is_enabled() or not bool(_policy().get("bind_done", True)):
        return [], 0, []
    extra: list = []
    details: list = []
    fails = 0
    try:
        max_paths = int(_policy().get("max_paths") or 40)
        verifier = getattr(engine, "_self_verify_artifacts", None)
        covered = set()
        with _LOCK:
            claimed = dict(_CLAIMED)
            verified = dict(_VERIFIED)
        try:
            if callable(verifier):
                base_records = verifier(records)
                for rec in base_records or []:
                    if isinstance(rec, dict) and rec.get("path"):
                        covered.add(_norm(rec.get("path")))
        except Exception:  # noqa: BLE001
            pass
        for key, info in list(claimed.items())[:max_paths]:
            # 隐患③修复：同一 realpath 的任一别名已有 ok 证据即视为 ok（不再逐别名重复核验）
            if _alias_ok(key):
                continue
            if key in covered:
                continue
            # key 已归一，实际磁盘访问要用原始大小写路径
            path = _raw_path_for(key) or str(info.get("raw") or "") or key
            ok, basis = _self_verify_path(engine, path)
            if not ok and (_is_bare_name(path) or key in _BARE_KEYS):
                # 隐患③修复：纯裸文件名（如 latest_image.png）不含任何位置信息，无法客观核验，
                # 只留痕、不计入闭环失败，避免把"换个说法提及同一产物"误判成新增失败。
                details.append({"path": path, "key": key, "claimed_by": info.get("tool"),
                                "claimed": True, "verified": False, "ok": False,
                                "skipped": True, "counted": False,
                                "basis": f"纯裸文件名不计入闭环失败（无目录信息）：{basis}",
                                "error_type": ""})
                continue
            details.append({"path": path, "key": key, "claimed_by": info.get("tool"),
                            "claimed": True, "verified": ok, "ok": ok,
                            "counted": _should_count(key, path), "basis": basis,
                            "error_type": "" if ok else _classify_tool_error(
                                str(info.get("tool") or "?"), detail=basis)})
            with _LOCK:
                _VERIFIED[key] = {"ok": ok, "ts": time.time(), "tool": "completion_auditor",
                                  "run_id": current_run(), "basis": basis}
            if ok:
                extra.append({"tool": "completion_auditor", "path": path, "ok": True,
                              "verdict": f"闭环审计补核验通过（{info.get('tool')} 声称产出）：{basis}"})
            else:
                fails += 1
                extra.append({"tool": "completion_auditor", "path": path, "ok": False,
                              "verdict": (f"闭环证据缺失：{info.get('tool')} 声称产出该路径，"
                                          f"但本轮无 ok=True 核验证据，且审计自核验未通过（{basis}）；"
                                          "闭环判定不得与核验证据解耦")})
        if details:
            with _LOCK:
                _RUN["audit_details"] = list(details)
            _audit_log({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "completion_bind_done",
                        "run_id": current_run(), "audited": len(details),
                        "counted": sum(1 for d in details if d.get("counted")),
                        "verified_counted": sum(1 for d in details
                                                if d.get("counted") and d.get("verified")),
                        "failed_counted": sum(1 for d in details
                                              if d.get("counted") and not d.get("verified")),
                        "new_failures": fails, "details": details})
    except Exception as exc:  # noqa: BLE001
        logger.debug("闭环证据绑定异常（已忽略）：%s", exc)
    return extra, fails, details


def _raw_path_for(key: str) -> str:
    return _RAW_PATHS.get(key, "")


# ---------------------------------------------------------------------------
# P3FIX_20261018（口径对齐）：统一审计对象字段
#   claimed/verified/counted/basis/error_type 五字段口径：
#     claimed  —— 工具是否声明产出了该路径（_CLAIMED 有记录）
#     verified —— 是否有 ok=True 核验证据（verify_artifact 或审计自核验）
#     counted  —— 是否计入"用户目标产物"统计：用户指令明确写出的路径必计入；
#                  其余路径中，测试辅助/中间产物（sandbox/eval/test/tmp 等目录）不计入
#     basis    —— 核验依据（verify_artifact / os.path 客观检查 / 跳过原因）
#     error_type —— 失败时按 call_wrapper.classify_error 归入 8 类错误枚举；成功为 ""
#   不改任何工具功能，仅统一 completion_bind_done 与 reply_audit 两个事件的统计口径。
# ---------------------------------------------------------------------------
_AUX_MARKERS = (
    "\\sandbox\\", "\\eval\\", "\\eval_bench\\", "\\bench\\", "\\tests\\",
    "\\test\\", "\\tmp\\", "\\temp\\", "\\backup\\", "\\__pycache__\\",
    "\\fixtures\\", "\\mock\\", "\\aux\\", "\\staging\\",
)


def _is_auxiliary_path(path: Any) -> bool:
    """路径是否属于测试辅助/中间产物（按目录特征判定，不做主观猜测）。"""
    low = str(path or "").replace("/", "\\").lower()
    return any(marker in low for marker in _AUX_MARKERS)


def _user_target_keys() -> set:
    with _LOCK:
        return {_norm(t) for t in (_RUN.get("targets") or [])}


def _should_count(key: str, raw: Any) -> bool:
    """counted 判定：用户指令明确写出的目标路径必计入；测试辅助/中间产物不计入。"""
    if key in _user_target_keys():
        return True
    return not _is_auxiliary_path(raw or key)


# ---------------------------------------------------------------------------
# ③ 终答文本交付声明审计
# ---------------------------------------------------------------------------
def audit_reply_text(text: str) -> tuple[str, dict]:
    if not is_enabled() or not bool(_policy().get("audit_reply", True)):
        return text, {"enabled": False}
    if not isinstance(text, str) or not text.strip():
        return text, {"paths": 0}
    pol = _policy()
    max_listed = int(pol.get("max_listed") or 10)
    # P3FIX_20261018（口径对齐）：早退条件并入"统一审计明细"——
    # 回复文本无路径（paths=0）时，只要本轮有工具声称/核验记录（audit_details 非空），
    # 仍须输出 verified_artifacts/failed_artifacts 汇总，避免与 completion_bind_done 对不上账。
    audit_details = list(_RUN.get("audit_details") or [])
    claims = [p for p in _CLAIM_PHRASES if p in text]
    paths: list = []
    for match in _PATH_IN_TEXT.finditer(text):
        cand = match.group(1)
        if cand not in paths:
            paths.append(cand)
    # P2FIX_20261006（P2 项3）：非 Windows 平台补收 POSIX 绝对路径。
    # 原 _PATH_IN_TEXT 只认"盘符"路径，Linux/WSL 侧终答里的 /home/... 完全漏审。
    if os.name != "nt" and claims:
        for match in _PATH_IN_TEXT_POSIX.finditer(text):
            cand = match.group(1)
            if cand not in paths:
                paths.append(cand)
    if not paths and not (_RUN.get("errors") or _RUN.get("targets") or audit_details):
        return text, {"paths": 0}
    with _LOCK:
        claimed = dict(_CLAIMED)
        verified = dict(_VERIFIED)
    unverified = []
    ok_paths = []
    for cand in paths:
        key = _norm(cand)
        if verified.get(key, {}).get("ok"):
            ok_paths.append(cand)
        elif key in claimed or key in verified:
            unverified.append((cand, "仅有产出声明、无 ok=True 核验证据"))
        else:
            unverified.append((cand, "本轮无任何产出/核验记录"))
    target_missing = _check_user_targets(verified, max_listed)
    errs = list(_RUN.get("errors") or [])
    # P3FIX_20261018（口径对齐）：统一审计对象汇总，供 reply_audit 与 completion_bind_done 对账
    tool_errors_by_type: dict[str, int] = {}
    for e in errs:
        et = _classify_tool_error(str(e.get("tool") or "?"), detail=str(e.get("brief") or ""))
        tool_errors_by_type[et] = tool_errors_by_type.get(et, 0) + 1
    verified_artifacts: list = []
    _seen_v = set()
    for key, rec in list(verified.items()):
        if not rec.get("ok"):
            continue
        raw = _raw_path_for(key) or key
        if raw in _seen_v:
            continue
        _seen_v.add(raw)
        verified_artifacts.append({"path": raw, "counted": _should_count(key, raw),
                                   "basis": str(rec.get("basis") or "verify_artifact")})
    failed_artifacts: list = []
    _seen_f = set()
    for d in audit_details:
        if d.get("verified") or not d.get("claimed"):
            continue
        p = str(d.get("path") or "")
        if p in _seen_f:
            continue
        _seen_f.add(p)
        failed_artifacts.append({"path": p, "counted": bool(d.get("counted")),
                                 "skipped": bool(d.get("skipped")),
                                 "basis": str(d.get("basis") or ""),
                                 "error_type": str(d.get("error_type") or "UNKNOWN")})
    for cand, why in unverified:
        if cand not in _seen_f:
            _seen_f.add(cand)
            failed_artifacts.append({"path": cand, "counted": _should_count(_norm(cand), cand),
                                     "skipped": False, "basis": why,
                                     "error_type": _classify_tool_error("?",
                                         detail=why)})
    # P3FIX_20261018（口径对齐）：用户目标路径缺失同样视为失败产物，一一对应进 failed_artifacts
    for tpath, twhy in target_missing:
        if tpath not in _seen_f:
            _seen_f.add(tpath)
            failed_artifacts.append({"path": tpath, "counted": True, "skipped": False,
                                     "basis": twhy, "error_type": "NOT_FOUND"})
    def _block_reason() -> str:
        parts = []
        if tool_errors_by_type:
            parts.append("工具报错:" + " ".join(
                f"{k}x{v}" for k, v in sorted(tool_errors_by_type.items())))
        if target_missing:
            parts.append(f"用户目标路径缺失:{len(target_missing)}条")
        if unverified:
            parts.append(f"未核验路径:{len(unverified)}条")
        _fc = sum(1 for a in failed_artifacts if a.get("counted"))
        if _fc:
            parts.append(f"失败产物:{_fc}个")
        return "; ".join(parts)
    findings = {"paths": len(paths), "evidenced": len(ok_paths),
                "unverified": len(unverified), "claim_phrases": claims,
                "user_targets": len(list(_RUN.get("targets") or [])),
                "user_targets_missing": len(target_missing),
                "tool_errors": len(errs),
                "tool_errors_by_type": tool_errors_by_type,
                "verified_artifacts": verified_artifacts,
                "failed_artifacts": failed_artifacts,
                "blocked_reason": "",
                "run_id": current_run()}
    if (not unverified and not target_missing and not errs
            and not any(a.get("counted") for a in failed_artifacts)):
        _audit_log({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "reply_audit",
                    "run_id": current_run(), "result": "pass", **findings})
        return text, findings
    listed = unverified[:max_listed]
    lines = [f"- {p}（{why}）" for p, why in listed]
    more = "" if len(unverified) <= max_listed else f"\n- ...另有 {len(unverified) - max_listed} 条同类路径"
    block = ("\n\n[闭环审计] 以下路径在本次运行中没有客观核验通过记录"
             "（verify_artifact ok=True 或审计自核验通过），不得视为已交付/已生成：\n"
             + "\n".join(lines) + more
             + "\n如需交付，请重新生成并调用 verify_artifact 核验；"
               "核验失败时请如实说明，不要以'已完成'结案。")
    out_text = text + (block if unverified else "")
    # P2FIX_20261006（P2 项3-①）：用户目标路径无产物 -> 独立提示段
    if target_missing:
        out_text += _user_target_block(target_missing, max_listed)
    # P2FIX_20261006（P2 项3-②）：本轮有工具报错 -> 独立提示段
    if errs:
        out_text += _tool_error_block(errs)
    # 失败/缺失一律降级"任务闭环完成"表头（用户指令硬要求：工具报错不得输出该表头）
    _downgrade = (bool(errs) or bool(target_missing)
                  or (bool(unverified) and bool(claims))
                  or any(a.get("counted") for a in failed_artifacts))
    if bool(pol.get("rewrite_reply", True)) and _downgrade and _HEADER_DONE in out_text:
        out_text = out_text.replace(_HEADER_DONE, _HEADER_DONE_FAIL, 1)
        findings["header_downgraded"] = True
    findings["blocked_reason"] = _block_reason()
    _audit_log({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "reply_audit",
                "run_id": current_run(), "result": "blocked",
                "blocked_reason": findings["blocked_reason"],
                "unverified_paths": [p for p, _ in unverified],
                "user_targets_missing": [p for p, _ in target_missing],
                "tool_error_tools": [e.get("tool") for e in errs], **findings})
    logger.info("闭环审计：终答拦截（无证据路径 %d / 用户目标缺失 %d / 工具报错 %d）",
                len(unverified), len(target_missing), len(errs))
    return out_text, findings


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------

def install_cognitive_hooks(cognitive_module: Any) -> dict:
    """在 backend.core.cognitive 导入完成后挂载（由 runtime_patch 触发）。"""
    global _INSTALLED, _INSTALL_INFO
    if _INSTALLED:
        return dict(_INSTALL_INFO)
    if not is_enabled():
        return {"installed": False, "reason": "completion_audit 未启用"}
    core = getattr(cognitive_module, "CognitiveCore", None)
    if core is None:
        return {"installed": False, "reason": "CognitiveCore 缺失"}

    patched: list = []

    # ① 绑定 done：包 _self_verify_loop
    orig_verify_loop = getattr(core, "_self_verify_loop", None)
    if callable(orig_verify_loop) and not getattr(orig_verify_loop, "_ire_completion_wrapper", False):
        @functools.wraps(orig_verify_loop)
        def self_verify_loop(self, *args, **kwargs):
            out = orig_verify_loop(self, *args, **kwargs)
            try:
                if not (isinstance(out, tuple) and len(out) == 3):
                    return out
                records, ok, fixes = out
                extra, fails, details = audit_before_close(self, records)
                if extra:
                    try:
                        self._completion_audit_details = details
                    except Exception:  # noqa: BLE001
                        pass
                    return list(records or []) + extra, bool(ok) and fails == 0, fixes
            except Exception as exc:  # noqa: BLE001
                logger.debug("闭环证据绑定异常（已忽略，保持原判定）：%s", exc)
            return out

        self_verify_loop._ire_completion_wrapper = True  # type: ignore[attr-defined]
        core._self_verify_loop = self_verify_loop
        patched.append("_self_verify_loop")

    # ② 绑定终答：包 chat / _chat_pipeline / _run_task_workflow
    for name in ("chat", "_chat_pipeline", "_run_task_workflow"):
        orig = getattr(core, name, None)
        if not callable(orig) or getattr(orig, "_ire_completion_wrapper", False):
            continue

        def make(orig_fn, label):
            @functools.wraps(orig_fn)
            def wrapper(self, *args, **kwargs):
                depth = enter()
                if depth == 1:
                    begin_run(label)
                    # P2FIX_20261006（P2 项3）：登记本轮"用户目标路径"台账
                    # （终答审计据此核验，判据以用户目标为准，禁止自拼路径自证）
                    try:
                        _u = args[0] if args else ""
                        if isinstance(_u, str):
                            note_user_targets(_u)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    result = orig_fn(self, *args, **kwargs)
                finally:
                    left = leave()
                try:
                    if left == 0 and isinstance(result, dict) and isinstance(result.get("reply"), str):
                        new_text, findings = audit_reply_text(result["reply"])
                        result["reply"] = new_text
                        result["completion_audit"] = findings
                except Exception as exc:  # noqa: BLE001
                    logger.debug("终答审计异常（已忽略）：%s", exc)
                return result

            wrapper._ire_completion_wrapper = True  # type: ignore[attr-defined]
            return wrapper

        try:
            setattr(core, name, make(orig, name))
            patched.append(name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("包装 CognitiveCore.%s 失败：%s", name, exc)

    _INSTALLED = True
    _INSTALL_INFO = {"installed": bool(patched), "patched": patched,
                     "log_file": os.path.join(policy_loader.project_root(),
                                              str(_DEFAULT["log_file"]).replace("/", os.sep))}
    logger.info("闭环证据绑定已挂载：%s", _INSTALL_INFO)
    return dict(_INSTALL_INFO)


def status() -> dict:
    return {"installed": _INSTALLED, "info": dict(_INSTALL_INFO),
            "run_id": current_run(), "policy": _policy()}
