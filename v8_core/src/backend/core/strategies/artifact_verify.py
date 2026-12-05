# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：产物客观核验策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/artifact_verify.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging
import re
import os
import json

from datetime import datetime
from typing import Any, Optional

from ... import config

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None
from ..cognitive import _entry_ok, _extract_code_written_paths, LAUNCH_VERIFY_EXTS
__all__ = ["self_verify_artifacts"]

logger = logging.getLogger("ire_agi.cognitive")

def _norm_artifact_key(path: Any) -> str:
    """产物路径归一化 key（相对路径按 file_write 基准 PROJECT_ROOT 展开）。

    D4 修复用：把"未通过的 verify_artifact 调用"与"同轮成功写入/成功核验的路径"
    对齐比较，避免把已被后续写入补齐的临时未通过重复计为失败。
    """
    try:
        s = str(path or "").strip().strip('"').strip("'").replace("\\", "/")
        if not s:
            return ""
        if not (len(s) >= 2 and s[1] == ":"):
            _base = str(getattr(config, "PROJECT_ROOT", ".") or ".")
            s = os.path.join(_base, s)
        return os.path.normpath(s).replace("\\", "/").lower()
    except Exception:  # noqa: BLE001
        return str(path or "").replace("\\", "/").lower()


def self_verify_artifacts(host, logs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """从工具日志提取真实产物，用 verify_artifact 做零 LLM 依赖的客观核验。

    返回 (核验记录列表, 未通过数)。核验对象：
    - image_generation / gif_generation -> 图片存在、可解码、非空白/纯色；
    - image_edit      -> 同上，并要求与原图存在差异（确认确实发生了修改）；
    - file_write      -> 文件存在且非空；其中脚本(.py/.ps1/.bat/.cmd/.sh/.js)与
                         网页(.html/.htm)类产物必须再真实运行/打开一次
                         （type=launch），核验的是"能打开"而非仅"存在"；
    - code_exec       -> 源码中以写模式写出的脚本/网页路径同样纳入"能否打开"核验
                         （自动化脚本常经此通道落盘，只查存在会漏检打不开的脚本）。
    """
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        tool = entry.get("tool", "")
        result = entry.get("result") or {}
        args = entry.get("arguments") or {}
        pairs: list[tuple[str, str]] = []
        if tool in ("image_generation", "gif_generation", "image_edit", "file_write"):
            _p = (
                result.get("path") or result.get("file_path")
                or args.get("path") or args.get("output_path") or ""
            )
            if _p:
                pairs.append((tool, _p))
        elif tool == "code_exec" and _entry_ok(entry):
            _written = _extract_code_written_paths(str(args.get("code") or ""))
            for _p in _written:
                # P0 修复（2026-10-18）：code_exec 写出的所有路径都纳入存在性核验，
                # 不再只核验脚本/网页扩展名——.txt/.jsonl 等普通产物同样禁止"口头产出"。
                pairs.append(("file_write", _p))
            # P0 修复（2026-10-18）：code_exec 成功但既无写盘路径、又无 stdout/stderr
            # 输出 → 判定为"空执行/伪代码"，不得视为成功产出（plan 题"回复三步成功
            # 但磁盘无 step_c/final.txt"即此形态：伪代码语法错/空执行逃过核验）。
            if not _written:
                _res = result if isinstance(result, dict) else {}
                _stdout = str(_res.get("stdout") or "").strip()
                _stderr = str(_res.get("stderr") or "").strip()
                if not _stdout and not _stderr:
                    records.append({
                        "tool": "code_exec",
                        "path": "(code_exec 空执行)",
                        "ok": False,
                        "verdict": ("code_exec 执行成功但未写出任何文件且无任何输出"
                                    "（空执行/伪代码），无产物可核验，不得声明为成功产出"),
                        "arguments": args,
                    })
        for cur_tool, path in pairs:
            if not path or path in seen:
                continue
            seen.add(path)
            try:
                if cur_tool in ("image_generation", "image_edit"):
                    vargs: dict[str, Any] = {"type": "image", "path": path,
                                             "require_nonblank": True}
                    if cur_tool == "image_edit":
                        src = args.get("source_path") or result.get("source_path") or ""
                        if src and os.path.exists(src):
                            vargs["compare_against"] = src
                    v = host.tools.call("verify_artifact", vargs)
                    vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
                    ok = bool(vres.get("ok"))
                    detail = str(vres.get("reason", ""))
                    verdict = "通过" if ok else "未通过-空白/纯色/不可解码/无效修改"
                elif os.path.isdir(path):
                    # 2026-09-22 缺陷①修复（闭环失真）：目录必须按目录语义核验。
                    # 旧实现把目录塞进 file 语义（Windows 下 getsize(目录)≈0），
                    # 核验结果在"偶然通过/偶然失败"间漂移，让"空目录"也可能记成
                    # 已核验产物；这里显式走 type=dir（非空 + 条目数 + 抽样）。
                    vargs = {"type": "dir", "path": str(path)}
                    v = host.tools.call("verify_artifact", vargs)
                    vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
                    ok = bool(vres.get("ok"))
                    detail = str(vres.get("reason", ""))
                    _cnt = (vres.get("checks") or {}).get("count")
                    verdict = (f"通过-目录存在且非空（{_cnt} 项）" if ok
                               else "未通过-空目录（未产生真实产物）")
                else:  # 文件类产物
                    _ext = os.path.splitext(str(path))[1].lower()
                    if (bool(getattr(config, "VERIFY_LAUNCH_ENABLED", True))
                            and _ext in LAUNCH_VERIFY_EXTS):
                        # 脚本/网页：必须真实打开或运行一次，"存在且非空"证明不了"能打开"
                        vargs = {"type": "launch", "path": str(path), "timeout": 10}
                        v = host.tools.call("verify_artifact", vargs)
                        vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
                        ok = bool(vres.get("ok"))
                        detail = str(vres.get("reason", ""))
                        verdict = ("通过-已实测可正常打开/运行" if ok
                                   else "未通过-实测无法正常打开或运行")
                    else:
                        vargs = {"type": "file", "path": path}
                        # 2026-09-16 缺陷3：长文产物必须校验"字数达标 + 无占位内容"，
                        # 只查"存在+非空"会把 577 字节的大纲占位文件误判为通过。
                        _lf_goal = int(getattr(host, "_longform_goal_chars", 0) or 0)
                        _lf_paths = {str(p) for p in (getattr(host, "_longform_paths", None) or ())}
                        _is_lf = _lf_goal > 0 and str(path) in _lf_paths
                        if _is_lf:
                            vargs["min_chars"] = _lf_goal
                            vargs["forbid_placeholder"] = True
                        # C 修复（2026-10-10）：报告/总结类产物调用侧强制内容下限——
                        # 不依赖调用方自觉传 min_chars，report 类路径统一强制
                        # VERIFY_REPORT_MIN_CHARS（默认 200），杜绝"存在+非空"假成功
                        # （38B 单行自检报表 test_functionality.txt 即因此漏网）。
                        elif re.search(
                                r"(report|报告|总结|summary|验收|自检|test_functionality|检测结果|纪要|清单|明细)",
                                str(path), re.IGNORECASE):
                            vargs["min_chars"] = max(
                                int(vargs.get("min_chars") or 0),
                                int(getattr(config, "VERIFY_REPORT_MIN_CHARS", 200)))
                        v = host.tools.call("verify_artifact", vargs)
                        vres = v.get("result", {}) if isinstance(v.get("result"), dict) else v
                        ok = bool(vres.get("ok"))
                        detail = str(vres.get("reason", ""))
                        if ok:
                            verdict = "通过"
                        else:
                            # D3 修复（2026-09-23）：判定文案与真实失败原因一致。
                            # 旧实现把所有失败都写成"未通过-文件缺失或为空"，而实际
                            # output/p4_desk_report_4.md（49B，正文 {{vision_understand_result}}）
                            # 是"内容为未渲染占位符"，文案与实情不符 → 交付审计被误导。
                            _ck = vres.get("checks") or {}
                            if _ck.get("content_truth_ok") is False:
                                verdict = ("未通过-内容为未渲染占位符/指令残句"
                                           f"（{_ck.get('content_truth_reason')}）")
                            elif _ck.get("placeholder_ok") is False:
                                verdict = f"未通过-内容含占位/省略片段（{_ck.get('placeholder')}）"
                            elif _ck.get("min_chars_ok") is False:
                                verdict = "未通过-长文字数不足"
                            elif _ck.get("gate_blocked") or str(vres.get("gate") or ""):
                                verdict = "未通过-交付路径闸门拦截（临时/沙盒路径不算交付物）"
                            elif _is_lf:
                                verdict = "未通过-长文字数不足或含占位内容"
                            elif _ck.get("exists") is False:
                                verdict = "未通过-文件缺失"
                            elif int(_ck.get("size_bytes") or 0) == 0:
                                verdict = "未通过-文件为空"
                            else:
                                verdict = "未通过-文件缺失或为空"
                records.append({"tool": cur_tool, "path": path, "ok": ok,
                                "verdict": verdict, "detail": detail, "arguments": args})
            except Exception as exc:  # noqa: BLE001
                records.append({"tool": cur_tool, "path": path, "ok": False,
                                "verdict": f"核验调用失败: {exc}", "arguments": args})
    # ------------------------------------------------------------------
    # D4 修复（2026-09-23）：闭环失真收敛——"未通过的 verify_artifact 调用"必须计入失败。
    # 背景（22:46 GUI 真实链路复现）：模型对相对路径产物核验，verify 已返回 ok=false，
    # 但闭环只统计"成功写入类工具的产物核验记录"；当产物根本没落盘时这类记录为空，
    # fail_count=0 → verify_ok=True → 任务被判"完成"，而磁盘上无文件。
    # 规则：本轮所有"未通过/报错"的 verify_artifact 调用都登记为失败项（去重、可读原因），
    # 仅当同一路径随后被真实写入成功或核验通过时视为已补齐。
    # 开关 config.VERIFY_FAILED_CALL_ACCOUNTING 默认 True。
    # ------------------------------------------------------------------
    try:
        if bool(getattr(config, "VERIFY_FAILED_CALL_ACCOUNTING", True)):
            _ok_keys = {_norm_artifact_key(r.get("path")) for r in records if r.get("ok")}
            _written_keys: set[str] = set()
            for _e in logs:
                if not isinstance(_e, dict):
                    continue
                if _e.get("tool") not in ("file_write", "image_generation", "gif_generation",
                                          "image_edit", "code_exec"):
                    continue
                if not _entry_ok(_e):
                    continue
                _r = _e.get("result") if isinstance(_e.get("result"), dict) else {}
                _a = _e.get("arguments") if isinstance(_e.get("arguments"), dict) else {}
                for _p in (_r.get("path"), _r.get("file_path"), _a.get("path"),
                           _a.get("output_path")):
                    if _p:
                        _written_keys.add(_norm_artifact_key(_p))
            _seen_fail: set[str] = set()
            for _e in logs:
                if not isinstance(_e, dict) or _e.get("tool") != "verify_artifact":
                    continue
                _r = _e.get("result") if isinstance(_e.get("result"), dict) else {}
                if _entry_ok(_e) and _r.get("ok") is not False:
                    continue
                _a = _e.get("arguments") if isinstance(_e.get("arguments"), dict) else {}
                _p = _r.get("path") or _a.get("path") or ""
                _key = _norm_artifact_key(_p)
                if _key and (_key in _ok_keys or _key in _written_keys):
                    continue  # 同轮后续已成功写入/成功核验同一路径 → 视为已补齐
                if _key and _key in _seen_fail:
                    continue
                if _key:
                    _seen_fail.add(_key)
                _reason = str(_r.get("reason") or _r.get("error") or "核验调用未通过")
                records.append({
                    "tool": "verify_artifact",
                    "path": str(_p) or "(未指明路径)",
                    "ok": False,
                    "verdict": ("未通过-核验调用未通过（产物未真实落盘或未达交付标准）"
                                + (f"：{_reason[:160]}" if _reason else "")),
                    "detail": _reason,
                    "arguments": _a,
                })
    except Exception as _exc:  # noqa: BLE001 —— 记账失败不得影响核验主链
        logger.warning("verify_artifact 失败调用记账异常（已忽略）: %s", _exc)

    fail_count = sum(0 if r.get("ok") else 1 for r in records)
    # 2026-09-22 缺陷①修复：核验结果旁路留痕 —— 供闭环审计与静态自检取证；
    # 全部未通过时显式 WARNING（疑似空转闭环，禁止据此判定"任务完成"）。
    try:
        _log_dir = getattr(config, "LOGS_DIR", None)
        if _log_dir is None:
            _base = getattr(config, "BASE_DIR", None) or getattr(config, "ROOT_DIR", None)
            _log_dir = os.path.join(str(_base), "logs") if _base else None
        if _log_dir and records:
            os.makedirs(str(_log_dir), exist_ok=True)
            _rec = {"ts": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
                    "records": len(records), "fail_count": fail_count,
                    "items": [{"tool": r.get("tool"), "path": r.get("path"),
                               "ok": r.get("ok"), "verdict": r.get("verdict")}
                              for r in records]}
            with open(os.path.join(str(_log_dir), "artifact_verify_trace.jsonl"),
                      "a", encoding="utf-8") as _f:
                _f.write(json.dumps(_rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    if records and fail_count == len(records):
        logger.warning("产物实证核验全部未通过（疑似空转闭环，禁止记完成）: %d 项", fail_count)
    # 2026-09-22 批次B1：记忆检索通用兜底通道（旁路挂载，默认关闭）。
    # 复用既有产物核验出口作为触发点：此处已握有 host（认知核心）与本轮工具日志，
    # 是"降级/超窗/连续失败"最真实的现场。FALLBACK_RETRIEVAL_ENABLED=False 时
    # probe() 首行即返回，零 import 副作用；异常全吞，绝不影响核验主链。
    try:
        from ...evolution import fallback_retrieval_sidecar as _frs
        _frs.probe(host, logs)
    except Exception:  # noqa: BLE001
        pass
    return records, fail_count
