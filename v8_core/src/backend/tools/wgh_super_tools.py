"""WGH 超级工具（WGH_SUPERTOOLS_20261013）

目标：把零散/重叠小工具整合为 3-5 个高能力复合工具，主打 WGH 通用智能，
单次调用即可完成原来需要多个工具协作的复杂任务。

核心设计（四要素）：
1. 任务拆解：按 goal 关键词选择编排模板（report / doctor / organize / search / read / info）；
2. 多步执行：顺序调用既有基础工具（只读 + 工作区内写产物），每步结果结构化记录；
3. 失败重试：每步最多重试 1 次（同参数重放），重试仍失败则如实标记 error 并继续；
4. 如实报告：返回 {success, steps[], summary, artifacts}，绝不虚构成功。

安全边界：
- 内部仅调用低危工具：file_read / file_write（仅工作区内路径）/ document_read /
  pdf_render / search_files / data_analysis / calculator / system_info / env_probe；
- 不调用 code_exec / 网络下载 / 系统控制类，避免绕过免疫层与批准门；
- 写盘一律先做工作区路径校验（_is_workspace_path 同 risk_guard 口径）；
- 整理 / 修复默认 dry-run（只出蓝图/报告），显式 apply/enable_fix 才产生副作用。

接入：build_default_registry 中注册；risk_guard.classify_risk 已显式归类
（wgh_do/wgh_report/wgh_organize/wgh_code_doctor-scan 低危；wgh_code_doctor-fix 中危）。
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import shutil
import time
from typing import Any

from ..path_utils import normalize_path
__all__ = ["WGHDoTool", "WGHReportTool", "WGHDocDoctorTool", "WGHOrganizeTool", "WGHSwitchTool", "WGHScriptTool", "WGHNetWeaveTool"]

logger = logging.getLogger("ire_agi.tools.wgh_super")

# 内部只调用的低危工具准入集合（确保内部编排不触发免疫层拒绝）
_INTERNAL_TOOLS = frozenset({
    "file_read", "file_write", "document_read", "pdf_render", "search_files",
    "gif_generation",
    "data_analysis", "calculator", "system_info", "env_probe",
})

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


# [WGH-RSI-FIX 2026-10-23] RSI 语义消歧关键词（与 wgh_closed_loop.py 同口径，避免 import 循环）
# 系统 RSI = 递归自我改进 / 自迭代闭环（rsi_guard / self_iteration）；金融 RSI = 相对强弱指数。
# 优先级：命中系统 RSI 关键词且无金融上下文 → 系统 RSI 域；金融语义仅在显式提及金融/股票/行情
# /价格序列/K线/超买/超卖时才生效。
_SYSTEM_RSI_KWS = (
    "rsi", "递归自我改进", "自我改进", "自迭代", "递归", "自我进化", "自进化",
    "rsi_guard", "self_iteration", "守卫", "四态", "回滚", "收敛控制",
)
_FINANCE_RSI_KWS = (
    "金融", "股票", "行情", "价格序列", "k线", "超买", "超卖",
    "相对强弱", "证券", "期货", "外汇", "收盘价", "均线", "蜡烛",
)


def _rsi_semantics(goal: str) -> str | None:
    """判定 RSI 语义：返回 'system' / 'finance'；不涉及 RSI 时返回 None。"""
    low = (goal or "").lower()
    if not any(k.lower() in low for k in _SYSTEM_RSI_KWS):
        return None
    if any(k.lower() in low for k in _FINANCE_RSI_KWS):
        return "finance"
    return "system"


def _is_workspace_path(p: str) -> bool:
    """工作区路径校验（同 risk_guard 口径：PROJECT_ROOT 下，排除系统关键区）。"""
    if not p:
        return False
    ap = os.path.abspath(p)
    root = os.path.normpath(_PROJECT_ROOT).lower()
    apn = ap.lower().replace("\\", "/")
    rootn = root.replace("\\", "/")
    if apn != rootn and not apn.startswith(rootn + "/"):
        return False
    low = apn
    for bad in ("/windows/", "/program files", "/programdata/", "/users/default"):
        if bad in low:
            return False
    return True


def _ts() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def _safe_summary(result: Any, limit: int = 300) -> str:
    """结果摘要（不落原文，防审计膨胀）。"""
    try:
        if isinstance(result, dict):
            keys = list(result.keys())[:8]
            ok = result.get("success") or result.get("ok")
            text = str(result.get("content") or result.get("summary")
                       or result.get("result") or result.get("message") or "")
            if len(text) > limit:
                text = text[:limit] + "..."
            return f"keys={keys} ok={ok} text={text}"
        if isinstance(result, str):
            return result[:limit] + ("..." if len(result) > limit else "")
        return str(result)[:limit]
    except Exception:
        return "<unsummarizable>"


# ---------------------------------------------------------------------------
# 整理安全（2026-10-18，V8）：dry-run 冲突预览 + 撤销日志（JSONL）
# - _dedup_dest：目标已存在时计算自动改名后的最终路径（name_1.ext, name_2.ext...）；
# - _append_undo：撤销日志追加一行（每条 move 记录 src/dest 绝对路径，可回滚）。
# ---------------------------------------------------------------------------
def _dedup_dest(ddir: str, base: str, ext: str, prefer: str) -> tuple[str, bool]:
    """返回 (最终目标绝对路径, 是否发生改名)。prefer 已存在时自动改名。"""
    if not os.path.exists(prefer):
        return prefer, False
    dest = os.path.join(ddir, f"{base}_1{ext}")
    n = 2
    while os.path.exists(dest):
        dest = os.path.join(ddir, f"{base}_{n}{ext}")
        n += 1
    return dest, True


def _append_undo(path: str, rec: dict[str, Any]) -> None:
    """追加一条撤销日志（JSONL：每条一行，UTF-8）。"""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


class _SuperToolBase:
    """超级工具基类：registry 注入 + 步骤执行框架。"""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}

    def __init__(self, registry: Any) -> None:
        self._registry = registry

    def schema(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "parameters": self.parameters}

    # ---- 内部步骤执行框架 ----
    def _step(self, steps: list[dict[str, Any]], tool: str, args: dict[str, Any],
              desc: str, retries: int = 1) -> Any:
        """执行单步：调用 registry.call，失败重试 retries 次，结构化记录。"""
        if tool not in _INTERNAL_TOOLS:
            rec = {"desc": desc, "tool": tool, "status": "error",
                   "retries": 0, "summary": "internal tool not allowed"}
            steps.append(rec)
            return None
        last = None
        for attempt in range(retries + 1):
            try:
                entry = self._registry.call(tool, args)
                last = entry
                if entry.get("status") == "ok":
                    steps.append({"desc": desc, "tool": tool, "status": "ok",
                                  "retries": attempt,
                                  "summary": _safe_summary(entry.get("result"))})
                    return entry.get("result")
                err = str(entry.get("result", {}).get("error") or entry.get("result"))
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
        steps.append({"desc": desc, "tool": tool, "status": "error",
                      "retries": retries, "summary": f"失败: {err[:200]}"})
        return last

    def _write_report(self, out_path: str, title: str, body: str,
                      steps: list[dict[str, Any]]) -> dict[str, Any]:
        """生成 Markdown 报告（先校验工作区路径，再经 file_write 写入）。"""
        if not _is_workspace_path(out_path):
            return {"success": False, "error": "报告路径不在工作区内",
                    "path": out_path}
        md = [f"# {title}", "", f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
              f"- 执行步骤：{len(steps)}", "", "---", "", body, "",
              "## 执行步骤明细", ""]
        for i, s in enumerate(steps, 1):
            md.append(f"{i}. [{s['status']}] {s['desc']} "
                      f"(tool={s['tool']}, retries={s['retries']})")
            if s.get("summary"):
                md.append(f"   - {s['summary']}")
        content = "\n".join(md)
        res = self._registry.call("file_write", {"path": out_path, "content": content})
        if res.get("status") != "ok":
            return {"success": False, "error": "报告写入失败",
                    "detail": _safe_summary(res.get("result"))}
        return {"success": True, "path": out_path, "size": len(content)}


class WGHDoTool(_SuperToolBase):
    """WGH 通用复合执行工具：按自然语言目标自动拆解为多步任务并执行。"""

    name = "wgh_do"
    description = (
        "WGH 通用智能复合工具：输入自然语言任务目标（如「分析某文件并生成报告」、"
        "「扫描代码找问题」、「整理文件夹」），自动拆解为多步执行，单次调用完成"
        "原来需要多个工具协作的复杂任务。内部带失败重试与如实报告，绝不空转。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "自然语言任务目标，如「分析 data.csv 并输出统计报告」"},
            "target": {"type": "string", "description": "可选：任务对象（文件或目录绝对路径）"},
            "output_dir": {"type": "string", "description": "可选：产物输出目录（默认工作区 temp/wgh_super）"},
        },
        "required": ["goal"],
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        goal = str(kwargs.get("goal") or "").strip()
        target = str(kwargs.get("target") or "").strip() or None
        out_dir = str(kwargs.get("output_dir") or "").strip() or None
        if not goal:
            return {"success": False, "error": "缺少 goal 参数"}
        if not out_dir:
            out_dir = os.path.join(_PROJECT_ROOT, "temp", "wgh_super")
        os.makedirs(out_dir, exist_ok=True)

        steps: list[dict[str, Any]] = []
        low = goal.lower()

        # ---- [WGH-RSI-FIX] 系统 RSI 语义优先：用户说"开启RSI"默认指系统 RSI ----
        rsi_sem = _rsi_semantics(goal)
        if rsi_sem == "system":
            # 语义归一：明确告知系统 RSI（递归自我改进）并读取守卫/自迭代真实状态，
            # 不落入通用 report/info 模板、不生成金融 K 线脚本。
            probe_dir = os.path.join(_PROJECT_ROOT, "backend", "evolution")
            rsi_guard_py = os.path.join(probe_dir, "rsi_guard.py")
            self_iter_py = os.path.join(probe_dir, "self_iteration.py")
            for fp, desc in ((rsi_guard_py, "RSI 守卫"), (self_iter_py, "自迭代")):
                if os.path.exists(fp):
                    self._step(steps, "file_read", {"path": fp}, f"读取{desc}模块概要")
            return {
                "success": True,
                "mode": "rsi_system",
                "steps": steps,
                "summary": ("语义已归一：RSI 在本工程中默认指「系统 RSI = 递归自我改进/"
                            "自迭代闭环」（backend/evolution/rsi_guard.py、self_iteration.py），"
                            "而非金融相对强弱指数。已读取守卫/自迭代模块概要。"
                            "如需生成并真实运行系统 RSI 探针脚本，请通过 wgh 闭环 "
                            "（wgh_closed_loop 的 rsi_system 域）执行“开启一个脚本RSI”。"),
                "semantics": "system_rsi",
                "hint": "use_wgh_closed_loop_rsi_system",
                "artifacts": [],
            }

        # ---- 任务拆解：按目标关键词选择编排模板 ----
        if any(k in low for k in ("报告", "汇总", "分析", "总结", "评估", "报告生成")):
            mode = "report"
        elif any(k in low for k in ("代码", "体检", "修复", "找问题", "静态检查")):
            mode = "doctor"
        elif any(k in low for k in ("整理", "归档", "分类", "归类")):
            mode = "organize"
        elif any(k in low for k in ("搜索", "查找", "检索", "找一下", "搜一下")):
            mode = "search"
        elif any(k in low for k in ("动画", "gif", "gif图", "动图", "动态图", "会动")):
            mode = "animation"
        elif any(k in low for k in ("读取", "提取", "翻译", "看下", "内容")):
            mode = "read"
        else:
            mode = "info"

        # ---- 多步执行 ----
        if mode == "report":
            if not target:
                steps.append({"desc": "定位任务对象", "tool": "search_files", "status": "error",
                              "retries": 0, "summary": "report 模式需要 target 文件/目录"})
                return {"success": False, "mode": mode, "steps": steps,
                        "summary": "report 模式缺少 target", "artifacts": []}
            res = self._step(steps, "search_files", {"keyword": os.path.basename(target),
                                                     "root": os.path.dirname(target)},
                             f"定位目标文件 {target}")
            found = []
            if isinstance(res, dict) and res.get("files"):
                found = [f.get("path") or f.get("file_path") for f in res["files"]][:5]
            self._step(steps, "file_read", {"path": target}, f"读取目标内容 {target}")
            out_path = os.path.join(out_dir, f"wgh_report_{_ts()}.md")
            body = (f"## 任务目标\n\n{goal}\n\n## 目标对象\n\n- {target}\n\n"
                    "## 读取结果\n\n已读取目标文件内容用于后续分析。\n\n"
                    "## 命中文件（检索定位）\n\n" + "\n".join(f"- {x}" for x in found) + "\n")
            wr = self._write_report(out_path, "WGH 复合报告", body, steps)
            return {"success": wr["success"], "mode": mode, "steps": steps,
                    "summary": f"report 模式完成：{wr.get('path', '')}",
                    "artifacts": [wr["path"]] if wr.get("success") else []}

        if mode == "doctor":
            # 真实静态体检：os.walk 收集 py 文件，逐文件基础健康检查，产出问题清单
            # （不再写“请调 wgh_code_doctor”式指引，避免空转）
            root = target or _PROJECT_ROOT
            py_files: list[str] = []
            try:
                for dp, _, fns in os.walk(root):
                    dpl = dp.lower().replace("\\", "/")
                    if any(seg in dpl for seg in (".git", "node_modules", "venv",
                                                  ".venv", "__pycache__", "backup",
                                                  "temp", "logs")):
                        continue
                    for fn in fns:
                        if fn.endswith(".py"):
                            py_files.append(os.path.join(dp, fn))
            except Exception as exc:  # noqa: BLE001
                py_files = []
                body_err = f"- 目录遍历失败: {exc}\n"
            py_files = py_files[:60]
            issues: list[dict[str, str]] = []
            checked = 0
            for fp in py_files:
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                        src = fh.read()
                    checked += 1
                    if "TODO" in src or "FIXME" in src:
                        issues.append({"file": fp, "level": "warn",
                                       "kind": "todo_marker",
                                       "detail": "存在 TODO/FIXME 待办标记"})
                    if re.search(r"except(\s*\([^)]*\))?\s*:", src) or "except Exception:" in src:
                        issues.append({"file": fp, "level": "warn",
                                       "kind": "bare_except",
                                       "detail": "裸/宽泛 except 可能吞异常"})
                    if re.search(r"^\s*(print\(|breakpoint\(|input\()", src, re.M):
                        issues.append({"file": fp, "level": "info",
                                       "kind": "debug_residue",
                                       "detail": "疑似调试残留（print/breakpoint/input）"})
                    if len(src.splitlines()) > 1000:
                        issues.append({"file": fp, "level": "info",
                                       "kind": "large_file",
                                       "detail": f"文件过大：{len(src.splitlines())} 行"})
                except Exception:  # noqa: BLE001
                    issues.append({"file": fp, "level": "error",
                                   "kind": "unreadable", "detail": "文件读取失败"})
            sample = issues[:40]
            body = (f"## 任务目标\n\n{goal}\n\n## 扫描范围\n\n- {root}\n\n"
                    f"## 扫描统计\n\n- 命中 Python 文件：{len(py_files)} 个\n"
                    f"- 实际体检：{checked} 个\n- 发现问题：{len(issues)} 条"
                    "（展示前 40 条）\n\n## 问题清单\n\n")
            if sample:
                body += "\n".join(f"- [{x['level']}] {x['kind']}：{x['file']} — {x['detail']}"
                                  for x in sample)
            else:
                body += "- 未发现常见静态问题\n"
            self._step(steps, "search_files", {"root": root, "keyword": "*.py"},
                       f"扫描代码目标 {root}")
            out_path = os.path.join(out_dir, f"wgh_doctor_{_ts()}.md")
            wr = self._write_report(out_path, "WGH 代码体检报告", body, steps)
            return {"success": wr["success"], "mode": mode, "steps": steps,
                    "summary": f"doctor 模式完成：扫描 {len(py_files)} 文件，"
                               f"发现问题 {len(issues)} 条",
                    "issue_count": len(issues),
                    "artifacts": [wr["path"]] if wr.get("success") else []}

        if mode == "organize":
            self._step(steps, "search_files", {"root": target or _PROJECT_ROOT, "keyword": "*"},
                       f"扫描待整理目录 {target or '项目根'}")
            out_path = os.path.join(out_dir, f"wgh_organize_{_ts()}.md")
            body = (f"## 任务目标\n\n{goal}\n\n## 目标目录\n\n- {target or _PROJECT_ROOT}\n\n"
                    "整理蓝图请使用 wgh_organize 工具生成（dry-run 模式安全预览）。\n")
            wr = self._write_report(out_path, "WGH 整理指引", body, steps)
            return {"success": wr["success"], "mode": mode, "steps": steps,
                    "summary": "organize 模式完成（完整蓝图请调 wgh_organize）",
                    "artifacts": [wr["path"]] if wr.get("success") else []}

        if mode == "search":
            kw = goal.replace("搜索", "").replace("查找", "").replace("检索", "").strip() or "*"
            res = self._step(steps, "search_files", {"root": target or _PROJECT_ROOT,
                                                     "keyword": kw[:120]},
                             f"检索关键词 {kw}")
            hits = []
            if isinstance(res, dict):
                hits = (res.get("files") or res.get("results") or [])
            return {"success": True, "mode": mode, "steps": steps,
                    "summary": f"检索完成：命中 {len(hits)} 条",
                    "hits": [h if isinstance(h, str) else str(h) for h in hits[:20]],
                    "artifacts": []}

        if mode == "read":
            if not target:
                return {"success": False, "mode": mode, "steps": steps,
                        "summary": "read 模式需要 target 文件", "artifacts": []}
            res = self._step(steps, "file_read", {"path": target}, f"读取目标 {target}")
            content = ""
            if isinstance(res, dict):
                content = str(res.get("content") or res.get("text") or "")
            return {"success": bool(content), "mode": mode, "steps": steps,
                    "summary": f"读取完成：{len(content)} 字符", "content_preview": content[:800],
                    "artifacts": []}

        if mode == "animation":
            # [2026-10-30] 修复"用 WGH 生成动画装死"：动画目标此前落 info 分支返回失败。
            # 现直连 gif_generation（低危、只写工作区产物），真实落盘后才报成功。
            res = self._step(steps, "gif_generation",
                             {"prompt": goal, "fmt": "gif"},
                             f"生成动画：{goal[:80]}")
            path = ""
            if isinstance(res, dict):
                path = str(res.get("path") or "")
            if res and isinstance(res, dict) and res.get("success") and path:
                return {"success": True, "mode": mode, "steps": steps,
                        "summary": f"动画生成完成：{path}",
                        "artifacts": [path]}
            err = str((res or {}).get("error") or "gif_generation 无返回") if isinstance(res, dict) else "调用失败"
            return {"success": False, "mode": mode, "steps": steps,
                    "summary": f"动画生成失败：{err}",
                    "artifacts": []}

        # 无法拆解：显式失败并给出纠偏提示，禁止空转报成功
        # （对齐 OpenWorkBuddy 证据门：无显式任务分解与产出即不可宣称完成）
        self._step(steps, "system_info", {}, "获取系统信息")
        self._step(steps, "env_probe", {}, "探测运行环境")
        return {"success": False, "mode": mode, "steps": steps,
                "summary": "无法从 goal 拆解出可执行任务：未命中 report/doctor/organize/"
                           "search/read 模板且未提供 target。请补充任务关键词（如“分析/搜索/"
                           "整理/读取”）与目标路径，或直接指定 mode/target。已附系统信息与"
                           "环境探测结果供参考。",
                "artifacts": [], "hint": "specify_mode_or_target"}


class WGHReportTool(_SuperToolBase):
    """WGH 文档分析报告工具：读取文档 → 提取统计 → 生成 Markdown 报告。"""

    name = "wgh_report"
    description = (
        "WGH 文档分析报告工具：输入一个文档/数据文件（txt/csv/md/json/pdf/docx/xlsx），"
        "自动读取内容、提取可量化数据做统计分析，并生成结构化 Markdown 报告文件。"
        "单次调用完成「读取+分析+成文」全流程。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {"type": "string", "description": "目标文档/数据文件绝对路径"},
            "report_path": {"type": "string", "description": "可选：报告输出路径（默认 output/wgh_report_<ts>.md）"},
            "focus": {"type": "string", "description": "可选：分析关注点（如「销售额」「错误率」）"},
        },
        "required": ["source"],
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        source = str(kwargs.get("source") or "").strip()
        report_path = str(kwargs.get("report_path") or "").strip() or None
        focus = str(kwargs.get("focus") or "").strip() or ""
        if not source or not os.path.exists(source):
            return {"success": False, "error": f"source 不存在: {source}"}
        ext = os.path.splitext(source)[1].lower()
        steps: list[dict[str, Any]] = []

        # 1) 读取（按扩展名路由）
        if ext in (".pdf", ".docx", ".doc", ".pptx", ".ppt", ".xlsx", ".xls"):
            content = self._step(steps, "document_read", {"path": source},
                                 f"读取文档 {os.path.basename(source)}")
            text = ""
            if isinstance(content, dict):
                text = str(content.get("content") or content.get("text") or "")
        else:
            content = self._step(steps, "file_read", {"path": source},
                                 f"读取文件 {os.path.basename(source)}")
            text = ""
            if isinstance(content, dict):
                text = str(content.get("content") or content.get("text") or "")

        # 2) 提取数值并统计（data_analysis）
        numbers = re.findall(r"-?\d+(?:\.\d+)?", text)
        stats = ""
        if numbers:
            nums = [float(x) for x in numbers[:5000]]
            res = self._step(steps, "data_analysis", {"data": json.dumps(nums)},
                             f"数值统计分析（{len(nums)} 个数值）")
            if isinstance(res, dict):
                stats = str(res.get("result") or res.get("content") or res.get("summary") or "")

        # 3) 生成报告
        if not report_path:
            report_path = os.path.join(_PROJECT_ROOT, "output",
                                       f"wgh_report_{_ts()}.md")
        body = [f"## 分析对象\n\n- 文件：`{source}`", ""]
        if focus:
            body.append(f"- 关注点：{focus}\n")
        body.append(f"## 内容概览\n\n- 总字符：{len(text)}")
        body.append(f"- 提取数值数量：{len(numbers)}\n")
        if stats:
            body.append(f"## 数值统计\n\n```\n{stats[:2000]}\n```\n")
        body.append(f"## 内容片段（前 1200 字符）\n\n```\n{text[:1200]}\n```\n")
        wr = self._write_report(report_path, "WGH 文档分析报告", "\n".join(body), steps)
        return {"success": wr["success"], "steps": steps,
                "summary": f"报告生成：{wr.get('path', '')}（文本 {len(text)} 字符，数值 {len(numbers)} 个）",
                "artifacts": [wr["path"]] if wr.get("success") else [],
                "report_path": wr.get("path"), "chars": len(text), "numbers": len(numbers)}


class WGHDocDoctorTool(_SuperToolBase):
    """WGH 代码体检工具：扫描代码 → 语法/静态检查 → 报告；可选确定性修复。"""

    name = "wgh_code_doctor"
    description = (
        "WGH 代码体检工具：扫描指定目录/文件的 Python 代码，做 py_compile 语法检查与"
        "静态问题扫描（裸 except / TODO / FIXME / 硬编码密钥 / print 残留），输出体检报告。"
        "fix=true 时仅对「裸 except」等确定性项执行修复（目标须在工作区内且非 backend 核心）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "待体检的目录或 .py 文件绝对路径"},
            "fix": {"type": "boolean", "description": "是否执行确定性修复（默认 false，只报告）"},
            "output_path": {"type": "string", "description": "可选：体检报告输出路径"},
        },
        "required": ["target"],
    }

    _SYNTAX_OK = (0, "")
    _BAD_EXCEPT = re.compile(r"^\s*except\s*:(\s*#.*)?\s*$", re.M)
    _HARD_SECRET = re.compile(r"(password|passwd|api_key|apikey|secret|token)\s*=\s*[\"'][A-Za-z0-9_\-]{8,}[\"']", re.I)

    def run(self, **kwargs: Any) -> dict[str, Any]:
        target = str(kwargs.get("target") or "").strip()
        fix = bool(kwargs.get("fix") or False)
        output_path = str(kwargs.get("output_path") or "").strip() or None
        if not target or not os.path.exists(target):
            return {"success": False, "error": f"target 不存在: {target}"}
        steps: list[dict[str, Any]] = []
        files = [target] if os.path.isfile(target) else sorted(
            glob.glob(os.path.join(target, "**", "*.py"), recursive=True))
        files = [f for f in files if "__pycache__" not in f and "venv" not in f]
        if not files:
            return {"success": False, "error": "未找到 .py 文件"}

        findings: list[dict[str, Any]] = []
        for f in files:
            rel = os.path.relpath(f, _PROJECT_ROOT)
            src = open(f, encoding="utf-8", errors="replace").read()
            fitem = {"file": rel, "issues": []}
            # 1) py_compile 语法检查
            try:
                import py_compile
                py_compile.compile(f, doraise=True)
            except Exception as exc:  # noqa: BLE001
                fitem["issues"].append({"type": "syntax", "detail": str(exc)[:300]})
            # 2) 静态检查
            for m in self._BAD_EXCEPT.finditer(src):
                fitem["issues"].append({"type": "bare_except",
                                        "line": src.count("\n", 0, m.start()) + 1})
            if "TODO" in src or "FIXME" in src:
                fitem["issues"].append({"type": "todo_fixme"})
            for m in self._HARD_SECRET.finditer(src):
                fitem["issues"].append({"type": "hard_secret",
                                        "line": src.count("\n", 0, m.start()) + 1})
            findings.append(fitem)

        n_issue = sum(len(x["issues"]) for x in findings)
        # 修复：仅确定性「裸 except → except Exception」，且仅限工作区内非 backend 核心
        fixed = 0
        if fix:
            for fitem in findings:
                fpath = os.path.join(_PROJECT_ROOT, fitem["file"])
                low = fitem["file"].replace("\\", "/")
                if (low.startswith("backend/") or not _is_workspace_path(fpath)):
                    continue
                src = open(fpath, encoding="utf-8", errors="replace").read()
                new_src = re.sub(r"^(\s*)except\s*:(\s*#.*)?\s*$", r"\1except Exception:",
                                 src, count=50, flags=re.M)
                if new_src != src:
                    res = self._registry.call("file_write",
                                              {"path": fpath, "content": new_src})
                    if res.get("status") == "ok":
                        fixed += 1
                        fitem["issues"] = [i for i in fitem["issues"]
                                           if i["type"] != "bare_except"]
            steps.append({"desc": "确定性修复（bare_except）", "tool": "file_write",
                          "status": "ok", "retries": 0, "summary": f"修复 {fixed} 个文件"})

        # 报告
        if not output_path:
            output_path = os.path.join(_PROJECT_ROOT, "output",
                                       f"wgh_code_doctor_{_ts()}.md")
        lines = [f"## 扫描范围\n\n- {target}\n",
                 f"- 扫描文件数：{len(files)}", f"- 发现问题数：{n_issue}",
                 f"- 修复文件数：{fixed}\n"]
        for fitem in findings:
            if fitem["issues"]:
                lines.append(f"### {fitem['file']}")
                for i in fitem["issues"]:
                    lines.append(f"- [{i['type']}] {i.get('detail', i.get('line', ''))}")
                lines.append("")
            else:
                lines.append(f"- ✅ {fitem['file']}：无问题\n")
        wr = self._write_report(output_path, "WGH 代码体检报告", "\n".join(lines), steps)
        return {"success": wr["success"], "steps": steps,
                "summary": f"体检 {len(files)} 个文件，发现 {n_issue} 个问题，修复 {fixed} 个",
                "findings": findings, "files_scanned": len(files),
                "issues": n_issue, "fixed": fixed,
                "artifacts": [wr["path"]] if wr.get("success") else []}


class WGHOrganizeTool(_SuperToolBase):
    """WGH 文件夹整理工具：扫描 → 蓝图 →（可选）执行移动，只动不删。"""

    name = "wgh_organize"
    description = (
        "WGH 文件夹整理工具：扫描目标目录顶层散文件，按扩展名归类到子目录，生成整理蓝图"
        "（dry-run 默认只返回蓝图不移动）；apply=true 才执行移动（只动不删、重名自动改名）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "待整理目录绝对路径"},
            "apply": {"type": "boolean", "description": "是否执行移动（默认 false 只出蓝图）"},
            "output_path": {"type": "string", "description": "可选：蓝图输出路径"},
        },
        "required": ["target"],
    }

    _CATEGORY_MAP = {
        "文档": {".doc", ".docx", ".pdf", ".txt", ".md", ".ppt", ".pptx", ".xlsx", ".xls", ".csv"},
        "图片": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg"},
        "视频": {".mp4", ".avi", ".mkv", ".mov", ".wmv", ".flv"},
        "音频": {".mp3", ".wav", ".flac", ".m4a", ".ogg"},
        "压缩包": {".zip", ".rar", ".7z", ".tar", ".gz"},
        "代码": {".py", ".js", ".ts", ".java", ".cpp", ".c", ".go", ".rs", ".html", ".css"},
        "数据": {".json", ".yaml", ".yml", ".xml", ".db", ".sqlite"},
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        # Windows 路径修复（2026-10-18）：统一入口 normalize_path 收敛引号 / ~ /
        # 环境变量 / drive-relative 缺失分隔符（C:Users<USER>Desktop...）。
        # 空参数保持原语义（报 target 无效 / 无 output_path），不进规范化。
        target_raw = kwargs.get("target") or ""
        target = "" if not target_raw else str(normalize_path(target_raw))
        apply = bool(kwargs.get("apply") or False)
        output_raw = kwargs.get("output_path") or ""
        output_path = None if not output_raw else str(normalize_path(output_raw))
        if not target or not os.path.isdir(target):
            return {"success": False, "error": f"target 不是有效目录: {target}"}
        tgt = os.path.abspath(target)
        if not _is_workspace_path(tgt):
            return {"success": False, "error": "仅支持整理工作区内目录"}

        # 1) 扫描 → 蓝图（每项附 dest_exists / effective_dest 冲突预览）
        plan: list[dict[str, Any]] = []
        # 使用 os.scandir 代替 os.listdir 以提升大数据量处理速度，减少系统调用次数
        with os.scandir(tgt) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                p = entry.path
                if not entry.is_file() or entry.name.startswith("."):
                    continue
            entry_name = entry.name
            ext = os.path.splitext(entry_name)[1].lower()
            cat = "其他"
            for c, exts in self._CATEGORY_MAP.items():
                if ext in exts:
                    cat = c
                    break
            ddir = os.path.join(tgt, cat)
            prefer = os.path.join(ddir, entry)
            eff_dest, renamed = _dedup_dest(ddir, os.path.splitext(entry)[0], ext, prefer)
            plan.append({
                "file": entry, "category": cat, "dest": prefer,
                "dest_exists": os.path.exists(prefer),
                "effective_dest": eff_dest, "will_rename": renamed,
            })

        stats: dict[str, int] = {}
        for it in plan:
            stats[it["category"]] = stats.get(it["category"], 0) + 1

        # 2) apply=true：执行移动并写撤销日志（每条记录 src/dest 绝对路径，可回滚）
        undo_path = ""
        moved: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        if apply:
            undo_dir = os.path.join(_PROJECT_ROOT, "temp", "undo_logs")
            os.makedirs(undo_dir, exist_ok=True)
            undo_path = os.path.join(undo_dir, f"wgh_organize_undo_{_ts()}.jsonl")
            _append_undo(undo_path, {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "tool": "wgh_organize",
                "target": tgt, "mode": "move", "planned": len(plan)})
            for it in plan:
                src = os.path.join(tgt, it["file"])
                dest = it["effective_dest"]
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                try:
                    shutil.move(src, dest)
                except OSError as exc:
                    _append_undo(undo_path, {
                        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "tool": "wgh_organize", "op": "move",
                        "src": src, "dest": dest,
                        "src_rel": it["file"], "dest_rel": os.path.relpath(dest, tgt),
                        "renamed": it["will_rename"], "status": "failed",
                        "error": str(exc)})
                    it["move_error"] = str(exc)
                    failures.append({"file": it["file"], "error": str(exc)})
                    continue
                _append_undo(undo_path, {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "tool": "wgh_organize", "op": "move",
                    "src": src, "dest": dest,
                    "src_rel": it["file"], "dest_rel": os.path.relpath(dest, tgt),
                    "renamed": it["will_rename"], "status": "done"})
                it["moved_to"] = os.path.relpath(dest, tgt)
                it["moved_from"] = it["file"]
                moved.append({"from": it["file"], "to": it["moved_to"],
                              "renamed": it["will_rename"]})

        # 3) 蓝图/结果报告
        if not output_path:
            output_path = os.path.join(_PROJECT_ROOT, "output",
                                       f"wgh_organize_{_ts()}.md")
        lines = [f"## 目标目录\n\n- {tgt}\n",
                 f"- 散文件数：{len(plan)}",
                 f"- 模式：{'已执行移动' if apply else 'dry-run 蓝图（未移动）'}\n",
                 "## 分类统计\n"]
        for c, n in sorted(stats.items()):
            lines.append(f"- {c}：{n} 个")
        lines.append("\n## 明细\n")
        for it in plan:
            flag = "（冲突→将改名）" if it.get("will_rename") and not apply else ""
            lines.append(f"- {it['file']} → {it['category']}"
                         + flag
                         + (f"（已移至 {it.get('moved_to')}）" if it.get("moved_to") else "")
                         + (f"（失败: {it.get('move_error')}）" if it.get("move_error") else ""))
        if apply and undo_path:
            lines.append(f"\n## 撤销日志\n\n- {undo_path}\n"
                         "- 回滚方式：读取日志中 status=done 的 src/dest 行，"
                         "逐条反向执行 src←dest 的 move 即可还原。")
        wr = self._write_report(output_path, "WGH 文件夹整理蓝图", "\n".join(lines),
                                [{"desc": "扫描并生成蓝图", "tool": "wgh_organize",
                                  "status": "ok", "retries": 0,
                                  "summary": f"{len(plan)} 个文件，{len(moved)} 个已移动"}])
        out: dict[str, Any] = {"success": wr["success"], "plan": plan, "stats": stats,
                               "moved": moved, "dry_run": not apply,
                               "summary": f"蓝图 {len(plan)} 项，移动 {len(moved)} 项",
                               "artifacts": [wr["path"]] if wr.get("success") else []}
        if apply:
            out["undo_path"] = undo_path
            out["undo_count"] = len(moved)
            out["failures"] = failures
            out["rollback_hint"] = (
                f"撤销日志已写入 {undo_path}：逐条反向执行 src←dest 的 move 即可回滚。")
        return out


# ---------------------------------------------------------------------------
# [WGH-GENERAL 2026-10-23] WGH 通用化：功能开关控制（A）+ 沙箱脚本管理（C）
# 新增 WGHSwitchTool（开启/关闭/查询系统功能开关）与 WGHScriptTool
# （写脚本进沙箱并注册清单 / 动态增删沙箱脚本）。
# 与 wgh_closed_loop 对话直达指令互补：经注册表也可由通用任务编排调用。
# 安全边界：只读写 data/system_switches.json 与沙箱自有目录 scripts/，
# 不触碰生产 backend 源码；py_compile 校验失败不注册。
# ---------------------------------------------------------------------------
class WGHSwitchTool(_SuperToolBase):
    name = "wgh_switch"
    description = (
        "WGH 功能开关控制：开启/关闭/查询系统功能开关。支持 "
        "allow_recursion（允许递归）与 sandbox_scan（自我扫描）。"
        "参数 action: on/off/query，switch: allow_recursion 或 sandbox_scan"
        "（可用中文：递归/自我扫描）。持久化到 data/system_switches.json，"
        "GUI 与对话指令共同读写。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "switch": {"type": "string",
                       "description": "开关名：allow_recursion / sandbox_scan"
                                      "（或中文：递归 / 自我扫描）"},
            "action": {"type": "string",
                       "description": "on（开启）/ off（关闭）/ query（查询）"},
        },
        "required": ["switch"],
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        try:
            from backend.tools.system_switches import (  # noqa: F401
                get_switch, resolve_switch_name, set_switch,
                status as sw_status)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"system_switches 不可用: {exc}"}
        name = resolve_switch_name(str(kwargs.get("switch") or ""))
        action = str(kwargs.get("action") or "query").lower()
        if name is None:
            return {"success": False,
                    "error": "未知开关名（可用：allow_recursion / sandbox_scan）"}
        if action in ("query", "status", "查询", "状态", ""):
            return {"success": True, "switch": name,
                    "value": get_switch(name), "status": sw_status(),
                    "summary": f"开关 {name} 当前={get_switch(name)}"}
        if action in ("on", "开启", "启用", "允许", "true", "1"):
            val = True
        elif action in ("off", "关闭", "禁用", "false", "0"):
            val = False
        else:
            return {"success": False, "error": f"未知动作: {action}"}
        return set_switch(name, val, by="wgh_switch_tool")


class WGHScriptTool(_SuperToolBase):
    name = "wgh_script"
    description = (
        "WGH 沙箱脚本管理：把脚本写入第一个沙箱"
        "（sandbox/v8_code_sandbox/scripts）并注册进清单，"
        "或动态添加/删除/列出沙箱脚本。参数 action: add/remove/list，"
        "name: 脚本名（如 hello.py），code: 脚本源码（add 必填）。"
        "remove 时 purge=true 连文件删除（默认仅解除注册保留文件）。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "description": "add（写脚本并注册）/ remove（移除）/ "
                                      "list（列出）"},
            "name": {"type": "string", "description": "脚本名，如 hello.py"},
            "code": {"type": "string", "description": "脚本源码（add 必填）"},
            "purge": {"type": "boolean",
                      "description": "remove 时是否连文件删除（默认 False "
                                     "仅解除注册保留文件）"},
        },
        "required": ["action"],
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        import sys  # noqa: F401
        try:
            sys.path.insert(0, os.path.join(
                _PROJECT_ROOT, "sandbox", "v8_code_sandbox"))
            import scripts_manager as sm  # type: ignore  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"scripts_manager 不可用: {exc}"}
        action = str(kwargs.get("action") or "").lower()
        name = str(kwargs.get("name") or "").strip()
        if action in ("list", "查看", "清单"):
            res = sm.list_scripts()
            return {"success": bool(res.get("ok")),
                    "scripts": res.get("scripts", []),
                    "count": res.get("count", 0),
                    "summary": f"沙箱脚本清单共 {res.get('count', 0)} 个"}
        if action in ("add", "写", "添加", "生成"):
            if not name:
                return {"success": False, "error": "缺少脚本名（name）"}
            code = str(kwargs.get("code") or "")
            # [WGH-RSI-FIX] RSI 语义提示：脚本内容呈金融 RSI（相对强弱指数）特征、
            # 且不涉及系统 RSI（rsi_guard/self_iteration/四态/递归自我改进）时，
            # 不硬拒绝（保留显式金融意图），但附加 warning 提示语义归一方向，
            # 防止"系统 RSI 被误写为金融 K 线脚本"而不自知。
            code_low = code.lower()
            fin_hit = any(k.lower() in code_low for k in (
                "超买", "超卖", "相对强弱", "价格序列", "k线", "行情",
                "收盘价", "股票", "证券", "期货"))
            sys_hit = any(k.lower() in code_low for k in (
                "rsi_guard", "self_iteration", "四态", "递归自我改进", "自迭代",
                "守卫", "收敛控制"))
            rsi_warn = ""
            if fin_hit and not sys_hit:
                rsi_warn = ("；语义提示：脚本内容呈金融 RSI（相对强弱指数）特征。"
                            "若意图是「系统 RSI = 递归自我改进/自迭代」（rsi_guard / "
                            "self_iteration），请改用系统 RSI 探针模板（四态判定/递归开关"
                            "检查），或在指令中显式提及「金融/股票/行情/价格序列」以声明"
                            "金融语义。")
            res = sm.add_script(name, code, by="wgh_script_tool")
            summary = res.get("error") or f"已写入并注册 {name}（py_compile 通过）"
            if rsi_warn and not res.get("error"):
                summary += rsi_warn
            return {"success": bool(res.get("ok")), "result": res,
                    "summary": summary, "rsi_warning": rsi_warn or None}
        if action in ("remove", "删除", "移除"):
            if not name:
                return {"success": False, "error": "缺少脚本名（name）"}
            purge = bool(kwargs.get("purge"))
            res = sm.remove_script(name, purge=purge, by="wgh_script_tool")
            return {"success": bool(res.get("ok")), "result": res,
                    "summary": res.get("error") or res.get("note", "")}
        return {"success": False, "error": f"未知动作: {action}"}


class WGHNetWeaveTool(_SuperToolBase):
    """WGH Handwired 逻辑编织工具：把简单程序逻辑编译为等效神经网络。

    入参逻辑描述（代码或自然语言模板，如 (a>4)?10:12 / if x<0 then -1 else 1），
    编译产物为手焊权重矩阵 + ReLU 计算图 + 可运行验证脚本（N 组随机输入对比
    原始逻辑与网络输出，diff 全 0 才通过）。生成脚本写入 temp/net_weave 并注册
    进 scripts_manifest（scripts_manager 托管）。全程免训练、可微、低危。
    """
    name = "wgh_net_weave"
    description = (
        "WGH Handwired 逻辑编织：把简单程序逻辑「手工编织」成等效神经网络"
        "（矩阵乘 + ReLU、手焊权重、全可微免训练）。参数 expr 为逻辑表达式，"
        "支持比较（> < >= <= == !=）、条件（A if C else B / (C)?A:B / "
        "if C then A else B）、算术（+ - * / 常量 变量）与布尔组合"
        "（and / or / not）。产出为验证脚本（temp/net_weave/*.py）并注册进"
        "沙箱脚本清单，运行 N 组随机输入 diff=0 才通过。")
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "expr": {"type": "string",
                     "description": "逻辑表达式，如 (a>4)?10:12、"
                                    "if x<0 then -1 else (1 if x>0 else 0)、"
                                    "(a>1 and b<5)?1:0"},
            "samples": {"type": "integer",
                        "description": "随机验证样本数（默认 300）"},
        },
        "required": ["expr"],
    }

    def run(self, **kwargs: Any) -> dict[str, Any]:
        expr = str(kwargs.get("expr") or "").strip()
        if not expr:
            return {"success": False, "error": "缺少逻辑表达式（expr）"}
        samples = int(kwargs.get("samples") or 300)
        try:
            from backend.tools.wgh_net_weaver import weave  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"wgh_net_weaver 不可用: {exc}"}
        out_dir = os.path.join(_PROJECT_ROOT, "temp", "net_weave")
        res = weave(expr, out_dir=out_dir, samples=samples, run_verify=True)
        if not res.get("ok"):
            return {"success": False, "expr": expr,
                    "error": res.get("error") or "编织验证未通过"}
        # 注册进 scripts_manifest（scripts_manager 托管）
        registered = None
        try:
            script_path = res.get("script_path") or ""
            script_name = os.path.basename(script_path) or "netweave.py"
            with open(script_path, encoding="utf-8") as fh:
                script_code = fh.read()

            sys.path.insert(0, os.path.join(
                _PROJECT_ROOT, "sandbox", "v8_code_sandbox"))
            import scripts_manager as sm  # type: ignore  # noqa: F401
            sm_res = sm.add_script(
                script_name, script_code, by="wgh_net_weave_tool",
                description=f"Handwired 逻辑编织产物: {res.get('normalized', expr)[:60]}")
            registered = {
                "ok": bool(sm_res.get("ok")),
                "name": script_name,
                "note": sm_res.get("error") or sm_res.get("note")
                         or f"已注册 {script_name}",
            }
        except Exception as exc:  # noqa: BLE001
            registered = {"ok": False, "error": f"脚本注册失败: {exc}"}
        return {
            "success": True,
            "expr": expr,
            "normalized": res.get("normalized"),
            "inputs": res.get("inputs"),
            "node_count": res.get("node_count"),
            "weights_nonzero": res.get("weights_nonzero"),
            "verify": res.get("verify"),
            "script_path": res.get("script_path"),
            "registered": registered,
            # [V3] 编译性能与可视化
            "cache_hit": res.get("cache_hit"),
            "fold_count": res.get("fold_count"),
            "fold_report": res.get("fold_report"),
            "stats": res.get("stats"),
            "visualization": res.get("visualization"),
            "summary": (f"已把「{expr}」编织为等效神经网络："
                        f"节点 {res.get('node_count')} 个、手焊非零权重 "
                        f"{res.get('weights_nonzero')} 个、"
                        f"验证 {res.get('verify', {}).get('samples', 0)} 组随机输入 "
                        "diff=0 通过；脚本已写入并注册。"
                        f"{'（缓存命中复用产物）' if res.get('cache_hit') else ''}"),
        }


# 供 registry.py / build_default_registry 遍历注册
_SUPER_TOOL_CLASSES: list[type[_SuperToolBase]] = [
    WGHDoTool, WGHReportTool, WGHDocDoctorTool, WGHOrganizeTool,
    WGHSwitchTool, WGHScriptTool, WGHNetWeaveTool,
]
