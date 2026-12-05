"""P1-3 未达成自动续跑（替代人工催"继续"）——运行时旁路，cognitive.py 字节不变。

问题（取证）：任务未闭环（终答含无核验证据的交付声明 / 闭环绑定出现新失败）时，
cognitive 直接停在等待态等人再输入"继续"，无人值守即卡死（gui_diag.log 中
"等待用户输入"反复出现），人工介入次数偏高。

本模块按实施方案 P1-3 实现：
  1. 订阅 logs/delivery_audit.jsonl：每轮 chat/_chat_pipeline 返回后，只读本次调用
     **新追加**的记录；出现 result=blocked（reply_audit）或 new_failures>0
     （completion_bind_done）即判定"未闭环"；
  2. 按 data/runtime_policy.json -> auto_resume.max_attempts（默认 2）自动续跑：
     以"[自动续跑 k/N]"指令再次驱动同一管线，禁止重复已完成步骤；
  3. 预算耗尽后不再空转，改为生成**结构化未闭环报告**（含失败档案引用
     logs/exec_failures.jsonl、未核验路径清单）落盘 logs/auto_resume_reports/；
  4. 全部动作写 logs/auto_resume.jsonl 留痕，日内总次数受 auto_resume_max_daily 约束。

回滚：data/runtime_policy.json -> auto_resume.enabled=false（或 max_attempts=0），
      config.AUTO_RESUME_ENABLED=False 亦可一键停用。异常一律静默回退原行为。
"""

from __future__ import annotations

import functools
import json
import logging
import os
import threading
import time
from typing import Any

from .. import config
from .. import policy_loader
__all__ = ["is_enabled", "write_report", "install_cognitive_hooks", "status"]

logger = logging.getLogger("ire_agi.runtime.auto_resume")

_LOCK = threading.RLock()
_TLS = threading.local()
_ORIG: dict[str, Any] = {}
_INSTALL_INFO: dict[str, Any] = {}

_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "max_attempts": 2,
    "max_attempts_per_day": 20,
    "audit_log": "logs/delivery_audit.jsonl",
    "trace_log": "logs/auto_resume.jsonl",
    "report_dir": "logs/auto_resume_reports",
    "state_file": "logs/auto_resume_state.json",
}


def _cfg() -> dict[str, Any]:
    raw = policy_loader.policy("runtime_policy.json")
    out = dict(_DEFAULTS)
    section = raw.get("auto_resume") if isinstance(raw, dict) else None
    if isinstance(section, dict):
        for key, val in section.items():
            if not str(key).startswith("_"):
                out[key] = val
    return out


def is_enabled() -> bool:
    if not bool(getattr(config, "AUTO_RESUME_ENABLED", True)):
        return False
    cfg = _cfg()
    if not bool(cfg.get("enabled", True)):
        return False
    try:
        return int(cfg.get("max_attempts") or 0) > 0
    except (TypeError, ValueError):
        return False


def _root(rel: str) -> str:
    return os.path.join(policy_loader.project_root(), str(rel).replace("/", os.sep))


def _trace(record: dict[str, Any]) -> None:
    cfg = _cfg()
    record = dict(record)
    record.setdefault("ts", time.strftime("%Y-%m-%dT%H:%M:%S"))
    path = _root(str(cfg.get("trace_log") or "logs/auto_resume.jsonl"))
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:  # pragma: no cover
        logger.debug("续跑留痕失败：%s", exc)


# ---------------------------------------------------------------------------
# 未闭环侦测：只看本次调用新增的 delivery_audit 记录
# ---------------------------------------------------------------------------
def _audit_path() -> str:
    return _root(str(_cfg().get("audit_log") or "logs/delivery_audit.jsonl"))


def _audit_offset() -> int:
    try:
        return os.path.getsize(_audit_path())
    except OSError:
        return 0


def _new_records(offset: int) -> list[dict]:
    path = _audit_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(max(0, offset))
            lines = fh.read().splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _unclosed(records: list[dict]) -> tuple[bool, dict[str, Any]]:
    """判定本批记录是否构成"未闭环"，并给出结构化摘要。"""
    blocked: list[dict] = []
    failures = 0
    fail_details: list[dict] = []      # 隐患③修复：新增失败明细随摘要回传，供 unclosed 报告落笔
    for rec in records:
        event = str(rec.get("event") or "")
        if event == "reply_audit" and str(rec.get("result")) == "blocked":
            blocked.append(rec)
        elif event == "completion_bind_done":
            try:
                failures += int(rec.get("new_failures") or 0)
            except (TypeError, ValueError):
                pass
            for item in (rec.get("details") or []):
                if not isinstance(item, dict) or item.get("ok"):
                    continue
                if item.get("counted") is False or item.get("skipped"):
                    continue          # 未计入闭环失败的留痕项（如纯裸文件名）不进失败明细
                fail_details.append({
                    "path": str(item.get("path") or ""),
                    "claimed_by": str(item.get("claimed_by") or ""),
                    "basis": str(item.get("basis") or ""),
                    "run_id": rec.get("run_id"),
                })
    unverified: list[str] = []
    for rec in blocked:
        for path in (rec.get("unverified_paths") or []):
            if path not in unverified:
                unverified.append(str(path))
    ok = bool(blocked) or failures > 0
    return ok, {"blocked_events": len(blocked), "new_failures": failures,
                "unverified_paths": unverified[:20],
                "fail_details": fail_details[:20],
                "run_ids": sorted({rec.get("run_id") for rec in blocked
                                   if rec.get("run_id") is not None}, key=str)}


def _directive(attempt: int, total: int, info: dict[str, Any]) -> str:
    """生成自动续跑指令文本（隐患③修复 · RESIDUAL_FIX_20260930）。

    ⚠ 本函数返回的是**调度指令**，只用于下发给模型；它不是待写入磁盘的内容。
    修复前文案把 `logs/exec_failures.jsonl` 等档案路径以自然语言混在正文里，
    模型把指令文本当成"要写入的目标"，转而用写入工具追加写受保护档案，
    被 write_guard 拦下后反复重试 → 独立罢工空转。现改为：
      ① 抬头显式声明"本段是指令说明、不是写入内容"；
      ② 路径清单结构化（编号 + 角色标注），并区分"只读查阅"与"禁止写入"。
    """
    paths = [str(p) for p in (info.get("unverified_paths") or [])]
    listed = "\n".join(f"    {i}. {p}" for i, p in enumerate(paths[:20], 1)) or \
        "    （无，见只读查阅：logs/delivery_audit.jsonl 的 blocked 记录）"
    return (
        f"[自动续跑 {attempt}/{total}] 上一轮判定未闭环。\n"
        "【本段是系统给你的指令说明，不是要写入文件的内容；"
        "请勿把以下任何文字或路径用写入工具落盘】\n"
        f"- 未核验交付路径（{len(paths)} 条，需逐一确认是否真实存在/重新生成）：\n"
        f"{listed}\n"
        f"- 闭环绑定新增失败：{int(info.get('new_failures', 0) or 0)} 条。\n"
        "- 只读查阅（这些档案由内部模块自身维护，禁止用 file_write/file_edit 写入）：\n"
        "    · 失败档案（错误指纹/traceback）：logs/exec_failures.jsonl\n"
        "    · 闭环审计留痕：logs/delivery_audit.jsonl\n"
        "请基于已完成进度继续推进剩余部分：禁止重复已完成的步骤，禁止再次声称未真实验证的产物；"
        "若确实无法完成，请输出结构化未闭环说明（失败原因 + 缺失产物路径 + "
        "从上述失败档案中只读查到的 error_signature），不要停在等待态。"
    )


# ---------------------------------------------------------------------------
# 结构化未闭环报告（预算耗尽后替代人工判读）
# ---------------------------------------------------------------------------
def write_report(info: dict[str, Any], attempts: int, reason: str) -> str:
    cfg = _cfg()
    out_dir = _root(str(cfg.get("report_dir") or "logs/auto_resume_reports"))
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError:
        return ""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(out_dir, f"unclosed_{stamp}.md")
    forensics = _root("logs/exec_failures.jsonl")
    lines = [
        "# 未闭环报告（P1-3 自动续跑）",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 终止原因：{reason}",
        f"- 已自动续跑次数：{attempts}",
        f"- 未核验交付路径（{len(info.get('unverified_paths') or [])}）：",
    ]
    for p in (info.get("unverified_paths") or []):
        lines.append(f"  - {p}")
    if not info.get("unverified_paths"):
        lines.append("  - （无，见 delivery_audit.jsonl 的 blocked 记录）")
    details = info.get("fail_details") or []
    # 隐患③修复：new_failures 明细（路径/声称工具/核验依据/run_id）同步写入 unclosed 报告，
    # 避免报告只有计数、无法定位，人工判读需回查 delivery_audit.jsonl。
    if details:
        lines.append(f"- 新增失败明细（{len(details)} 条，来源：logs/delivery_audit.jsonl 的 completion_bind_done）：")
        for d in details:
            lines.append(
                f"  - {d.get('path')}｜声称工具={d.get('claimed_by') or '未知'}"
                f"｜核验依据={d.get('basis') or '（无）'}｜run_id={d.get('run_id')}"
            )
    else:
        lines.append("- 新增失败明细：（无）")
    lines += [
        f"- 闭环绑定新增失败条数：{info.get('new_failures', 0)}",
        f"- 相关 run_id：{info.get('run_ids') or '（未标注）'}",
        f"- 失败档案（错误指纹/traceback）：{forensics}",
        f"- 闭环审计留痕：{_audit_path()}",
        "",
        "## 人工下一步建议",
        "1. 打开失败档案，按 error_signature 聚类确认是否同一根因；",
        "2. 对未核验路径逐一确认是否存在（缺失则改由真实工具重新生成）；",
        "3. 修复后重新提交任务，本报告对应的指纹将不再被 retry_guard 拦截（策略已变更）。",
    ]
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except OSError:
        return ""
    return path


# ---------------------------------------------------------------------------
# 预算记账
# ---------------------------------------------------------------------------
def _budget_ok() -> bool:
    cfg = _cfg()
    limit = int(cfg.get("max_attempts_per_day") or 20)
    path = _root(str(cfg.get("state_file") or "logs/auto_resume_state.json"))
    today = time.strftime("%Y-%m-%d")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
    except Exception:  # noqa: BLE001
        state = {}
    if str(state.get("date")) != today:
        return True
    try:
        return int(state.get("count") or 0) < limit
    except (TypeError, ValueError):
        return True


def _budget_bump() -> None:
    cfg = _cfg()
    path = _root(str(cfg.get("state_file") or "logs/auto_resume_state.json"))
    today = time.strftime("%Y-%m-%d")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            state = {}
    except Exception:  # noqa: BLE001
        state = {}
    if str(state.get("date")) != today:
        state = {"date": today, "count": 0}
    state["count"] = int(state.get("count") or 0) + 1
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 挂载
# ---------------------------------------------------------------------------
def _call_with_directive(orig, self, args: tuple, kwargs: dict, text: str):
    if args and isinstance(args[0], str):
        return orig(self, text, *args[1:], **kwargs)
    for key in ("user_message", "user_text", "text", "query"):
        if isinstance(kwargs.get(key), str):
            new_kw = dict(kwargs)
            new_kw[key] = text
            return orig(self, *args, **new_kw)
    return orig(self, text, *args, **kwargs)


def _install_on(core: Any, name: str, patched: list) -> None:
    orig = getattr(core, name, None)
    if not callable(orig) or getattr(orig, "_ire_auto_resume_wrapper", False):
        return
    _ORIG[name] = orig

    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        if getattr(_TLS, "active", False) or not is_enabled():
            return orig(self, *args, **kwargs)
        cfg = _cfg()
        try:
            max_attempts = max(0, int(cfg.get("max_attempts") or 0))
        except (TypeError, ValueError):
            max_attempts = 0
        offset = _audit_offset()
        out = orig(self, *args, **kwargs)
        attempts = 0
        while True:
            info_records = _new_records(offset)
            offset = _audit_offset()
            unclosed, info = _unclosed(info_records)
            if not unclosed:
                break
            if attempts >= max_attempts or not _budget_ok():
                reason = ("已达续跑预算上限 max_attempts=" + str(max_attempts)
                          if attempts >= max_attempts else "已达日内续跑上限")
                report = write_report(info, attempts, reason)
                _trace({"event": "auto_resume_report", "reason": reason,
                        "attempts": attempts, "report": report, "info": info})
                try:
                    res = dict(out) if isinstance(out, dict) else {"result": out}
                    res["auto_resume"] = {"attempts": attempts, "report": report,
                                          "reason": reason, "unclosed": info}
                    out = res
                except Exception:  # noqa: BLE001
                    pass
                break
            attempts += 1
            _budget_bump()
            _trace({"event": "auto_resume_attempt", "attempt": attempts,
                    "max_attempts": max_attempts, "entry": name, "info": info})
            _TLS.active = True
            try:
                out = _call_with_directive(orig, self, args, kwargs,
                                           _directive(attempts, max_attempts, info))
            except Exception as exc:  # noqa: BLE001
                _trace({"event": "auto_resume_error", "attempt": attempts,
                        "error": f"{type(exc).__name__}: {exc}"})
                logger.debug("自动续跑异常，停止续跑：%s", exc)
                break
            finally:
                _TLS.active = False
        return out

    wrapper._ire_auto_resume_wrapper = True  # type: ignore[attr-defined]
    setattr(core, name, wrapper)
    patched.append(name)


def install_cognitive_hooks(module: Any) -> dict:
    """在 backend.core.cognitive 导入完成后挂载（由 runtime_patch 触发）。"""
    if not is_enabled():
        return {"installed": False, "reason": "auto_resume 未启用（config/policy 开关）"}
    core = getattr(module, "CognitiveCore", None)
    if core is None:
        return {"installed": False, "reason": "CognitiveCore 缺失"}
    patched: list = []
    with _LOCK:
        for name in ("_chat_pipeline", "chat"):
            _install_on(core, name, patched)
        info = {"installed": bool(patched), "patched": patched,
                "max_attempts": _cfg().get("max_attempts"),
                "audit_log": _audit_path()}
        _INSTALL_INFO.update(info)
        logger.info("P1-3 未达成自动续跑已挂载：%s", info)
    return dict(_INSTALL_INFO)


def status() -> dict:
    cfg = _cfg()
    return {"enabled": is_enabled(), "info": dict(_INSTALL_INFO),
            "max_attempts": cfg.get("max_attempts"),
            "audit_log": _audit_path(),
            "report_dir": _root(str(cfg.get("report_dir") or "logs/auto_resume_reports"))}
