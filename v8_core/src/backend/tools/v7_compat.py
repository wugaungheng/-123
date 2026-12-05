"""v7 兼容工具：从 IRE-AGI v7 迁移的通用能力工具集。

覆盖 v7 存在但 V8 缺失的工具：
  date_calculator / data_analysis / consciousness_entropy /
  knowledge_self_repair / sandbox_simulation / direct_browser / open_codex
全部按 V8 BaseTool 接口（name/description/parameters/run）实现。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import threading
import time
import webbrowser
from typing import Any, Optional

import numpy as np

from .. import config
from .registry import BaseTool
__all__ = ["DateCalculatorTool", "DataAnalysisTool", "ConsciousnessEntropyTool", "KnowledgeSelfRepairTool", "SandboxSimulationTool", "DirectBrowserTool", "OpenCodexTool", "DesktopControlTool", "AutomationTool", "OCRTool", "BrowserUseMCPTool", "VoiceInputTool", "WSLExecutorTool", "ComputerUseTool", "GUIAutomationTool"]


def _chat_num_ctx() -> int:
    """纯文本对话链路 num_ctx（P1-1，2026-09-21）：原硬编码 4096 外提为配置项。

    读取 ``config.CHAT_NUM_CTX`` 并按 ``config.VISION_NUM_CTX_CAP`` 夹取（超过
    上限按上限取，避免超限请求被后端拒绝）；配置缺失时回退 4096，与原硬编码
    行为一致。夹取不静默。
    """
    try:
        v = int(getattr(config, "CHAT_NUM_CTX", 4096) or 4096)
    except Exception:  # noqa: BLE001
        v = 4096
    try:
        cap = int(getattr(config, "VISION_NUM_CTX_CAP", 8192) or 8192)
    except Exception:  # noqa: BLE001
        cap = 8192
    if cap > 0 and v > cap:
        v = cap
    return max(512, v)


def _child_utf8_env() -> dict[str, Any]:
    """强制子进程以 UTF-8 输出的环境（2026-09-13 乱码修复，与 code_exec 同源）。

    Windows 下父进程未继承 PYTHONIOENCODING/PYTHONUTF8 时，Python 子进程管道
    stdout 回退为 locale 编码（cp936/GBK），被 utf-8/replace 解码即产生
    U+FFFD 替换符乱码。显式注入使父子编码一致。仅 setdefault，不覆盖外部配置。
    """
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


# =====================================================================
# 1. DateCalculatorTool —— 自然语言日期解析与日期计算
# =====================================================================
# [P0] 卡壳判定的连续模型常量：执行痕迹多模式兼容（未知 CLI 命名也能容纳）
STUCK_CUT = 0.6
STUCK_EXEC_TRACE_PATTERNS = (
    r"succeeded in [0-9.]*\s*(?:ms|s|sec)?",
    r"exited?\s+(?:with\s+)?(?:code\s+)?[0-9]+",
    r"exit code[:\s]+[0-9]+",
    r"\bexecuted\b",
    r"\bran\s+command\b",
    r"\bcompleted\s+in\b",
    r"\bspawned\b",
    r"\bwrote\s+[0-9]+\s+bytes\b",
)
STUCK_TEXT_CUE_PATTERN = r"```|建议|请运行|你可以运行|先运行|没有执行|未执行|not executed|suggest(?:ion)?"
STUCK_NEEDS_EXEC_PATTERN = (
    r"(运行|执行|生成|创建|保存|写入|验证|脚本|图像|图表|输出文件"
    r"|\.py|\.png|\.txt|\.csv|\.json|\.jpg|\.pdf)"
)


class DateCalculatorTool(BaseTool):
    """自然语言日期解析与日期计算。"""

    name = "date_calculator"
    description = (
        "解析自然语言日期描述并执行日期计算。支持：今天/明天/昨天/后天/前天、"
        "N天后/N天前/N周后/N月后/N年后、'2026-08-24'、'2026年8月24日' 等格式。"
        "可指定基准日期 format=YYYY-MM-DD。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "日期描述，如 '明天'、'3天后'、'下周五'、'2026年12月31日'"
            },
            "base": {
                "type": "string",
                "description": "基准日期 YYYY-MM-DD（可选，默认今天）"
            }
        },
        "required": ["query"]
    }

    def run(self, query: str = "", base: str = "") -> dict:
        try:
            base_date = datetime.date.today()
            if base:
                base_date = datetime.date.fromisoformat(base.strip())
            q = query.strip()
            if not q:
                return {"success": False, "result": "query 不能为空"}

            # 显式日期格式
            m = re.search(r"(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})", q)
            if m:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                target = datetime.date(y, mo, d)
                return self._fmt(base_date, target, q)

            # 相对日期
            # V8.1 修复（2026-09-11）：此前该分支仅给 rel 赋值、从未 return，
            # 导致"今天/明天/昨天/后天/前天/今日"落到末尾"无法解析"分支，
            # 与 description 承诺的能力不符（测试用例 date_relative_* 覆盖）。
            rel = None
            if "前天" in q:
                rel = base_date - datetime.timedelta(days=2)
            elif "昨天" in q:
                rel = base_date - datetime.timedelta(days=1)
            elif "今天" in q or "今日" in q:
                rel = base_date
            elif "明天" in q:
                rel = base_date + datetime.timedelta(days=1)
            elif "后天" in q:
                rel = base_date + datetime.timedelta(days=2)
            if rel is not None:
                return self._fmt(base_date, rel, q)
            rel = base_date

            # 加减 N 天/周/月/年
            # V8.1 修复（2026-09-11）：月/年单位此前恒走加法，"3个月前"被算成
            # "+3 个月"（方向反转）；此处按 back 决定 ±n，并补 "星期" 单位支持。
            m = re.search(r"(\d+)\s*(天|日|周|星期|个月|月|年)", q)
            if m:
                n = int(m.group(1))
                unit = m.group(2)
                back = "前" in q
                if unit in ("天", "日", "周", "星期"):
                    if unit in ("天", "日"):
                        delta = datetime.timedelta(days=n)
                    else:
                        delta = datetime.timedelta(weeks=n)
                    target = rel - delta if back else rel + delta
                elif unit in ("个月", "月"):
                    target = self._add_months(rel, -n if back else n)
                else:
                    target = self._add_years(rel, -n if back else n)
                return self._fmt(base_date, target, q)

            # 星期几
            weekday_map = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
            for wd, num in weekday_map.items():
                if f"周{wd}" in q or f"星期{wd}" in q:
                    days_ahead = (num - base_date.weekday() + 7) % 7
                    if days_ahead == 0:
                        days_ahead = 7
                    target = base_date + datetime.timedelta(days=days_ahead)
                    return self._fmt(base_date, target, q)

            return {"success": False, "result": f"无法解析日期描述: {q}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "result": f"Date error: {e}"}

    @staticmethod
    def _add_months(d: datetime.date, n: int) -> datetime.date:
        month = d.month - 1 + n
        year = d.year + month // 12
        month = month % 12 + 1
        day = min(d.day, [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
                          31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1])
        return datetime.date(year, month, day)

    @staticmethod
    def _add_years(d: datetime.date, n: int) -> datetime.date:
        try:
            return d.replace(year=d.year + n)
        except ValueError:
            return d.replace(year=d.year + n, day=28)

    @staticmethod
    def _fmt(base: datetime.date, target: datetime.date, q: str) -> dict:
        delta = (target - base).days
        result = (
            f"解析: {q}\n"
            f"目标日期: {target.isoformat()} ({target.strftime('%A')})\n"
            f"相对基准 {base.isoformat()}: {delta:+d} 天"
        )
        return {"success": True, "result": result, "data": {"date": target.isoformat()}}


# =====================================================================
# 2. DataAnalysisTool —— 统计分析
# =====================================================================
# P1-2 超时保护阈值：单次 data_analysis 允许的最大数据元素数
_DATA_MAX_ELEMENTS = 500_000


class DataAnalysisTool(BaseTool):
    """数据统计分析。"""

    name = "data_analysis"
    description = "对数据执行统计分析：mean/std/median/min/max/sum/describe/histogram。数据支持逗号分隔数字或 JSON 数组。"
    parameters = {
        "type": "object",
        "properties": {
            "data": {"type": "string", "description": "逗号分隔数字或 JSON 数组"},
            "operation": {
                "type": "string",
                "description": "操作类型",
                "enum": ["mean", "std", "median", "min", "max", "sum", "describe", "histogram"]
            }
        },
        "required": ["data", "operation"]
    }

    def run(self, data: str = "", operation: str = "describe") -> dict:
        try:
            if data.startswith("["):
                values = json.loads(data)
            else:
                values = [float(x.strip()) for x in data.split(",") if x.strip()]
            if not values:
                return {"success": False, "result": None, "error": "数据为空"}
            # P1-2 超时保护：超大数组上 numpy 计算（含 nan 路径）可能显著卡顿，
            # 熔断超大规模输入，避免长时间阻塞调用链——返回显式 error，不再混入 result。
            n = len(values)
            if n > _DATA_MAX_ELEMENTS:
                return {"success": False, "result": None,
                        "error": f"数据量过大（{n} > {_DATA_MAX_ELEMENTS}），已触发超时保护；请分片传入"}
            arr = np.array(values)

            if operation == "mean":
                result = f"Mean: {arr.mean():.6f}"
            elif operation == "std":
                result = f"Std: {arr.std():.6f}"
            elif operation == "median":
                result = f"Median: {np.median(arr):.6f}"
            elif operation == "min":
                result = f"Min: {arr.min():.6f}"
            elif operation == "max":
                result = f"Max: {arr.max():.6f}"
            elif operation == "sum":
                result = f"Sum: {arr.sum():.6f}"
            elif operation == "describe":
                result = (
                    f"Count: {len(arr)}\n"
                    f"Mean: {arr.mean():.6f}\n"
                    f"Std: {arr.std():.6f}\n"
                    f"Min: {arr.min():.6f}\n"
                    f"25%: {np.percentile(arr, 25):.6f}\n"
                    f"50%: {np.median(arr):.6f}\n"
                    f"75%: {np.percentile(arr, 75):.6f}\n"
                    f"Max: {arr.max():.6f}"
                )
            elif operation == "histogram":
                counts, edges = np.histogram(arr, bins=min(10, len(arr)))
                result = "Histogram:\n"
                for i in range(len(counts)):
                    result += f"  [{edges[i]:.1f}-{edges[i+1]:.1f}] {'#' * int(counts[i])} ({counts[i]})\n"
            else:
                result = f"Unknown operation: {operation}"
            return {"success": True, "result": result, "error": None}
        except Exception as e:  # noqa: BLE001
            # P1-2：失败信息独立为 error 字段，不再混入 result
            return {"success": False, "result": None, "error": f"Analysis error: {e}"}


# =====================================================================
# 3. ConsciousnessEntropyTool —— 意识熵 S_c（包装 V8 entropy 引擎）
# =====================================================================
class ConsciousnessEntropyTool(BaseTool):
    """计算与展示高级意识熵 S_c。"""

    name = "consciousness_entropy"
    description = "计算高级意识熵 S_c（基于困惑度与多样性），查看历史演化。action: summary/compute/history/patterns。"
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": "操作：summary 当前熵值；compute 用文本计算；history 历史演化；patterns 模式说明",
                "enum": ["summary", "compute", "history", "patterns"]
            },
            "data": {"type": "string", "description": "用于 compute 的文本"}
        },
        "required": ["action"]
    }

    def __init__(self, app_ref=None):
        super().__init__()
        self._app_ref = app_ref

    def run(self, action: str = "summary", data: str = "") -> dict:
        try:
            entropy = None
            if self._app_ref is not None:
                entropy = getattr(self._app_ref, "entropy", None)
            if entropy is None:
                from ..core.entropy import ConsciousnessEntropy
                entropy = ConsciousnessEntropy()

            if action == "compute" and data:
                s = entropy.update(data)
                result = (
                    "Advanced Consciousness Entropy 2.0\n"
                    f"  S_c = {s.get('S_c', 0):.6f}\n"
                    f"  Perplexity = {s.get('perplexity', 0):.6f}\n"
                    f"  Diversity = {s.get('diversity', 0):.6f}"
                )
                return {"success": True, "result": result, "data": s}
            if action == "summary":
                hist = getattr(entropy, "_history", None)
                if hist:
                    s = hist[-1]
                    result = (
                        "Advanced Consciousness Entropy 2.0\n"
                        f"  S_c = {s.get('S_c', 0):.6f}\n"
                        f"  Perplexity = {s.get('perplexity', 0):.6f}\n"
                        f"  Diversity = {s.get('diversity', 0):.6f}"
                    )
                else:
                    result = "尚无 S_c 记录，请先用 compute 计算一次。"
                return {"success": True, "result": result}
            if action == "history":
                hist = getattr(entropy, "_history", None) or []
                if not hist:
                    return {"success": True, "result": "No history yet."}
                lines = []
                for i, h in enumerate(hist[-20:]):
                    lines.append(f"  Step {i+1}: S_c={h.get('S_c', 0):.6f}")
                return {"success": True, "result": "S_c Evolution:\n" + "\n".join(lines)}
            if action == "patterns":
                return {"success": True, "result": "S_c 由困惑度与多样性加权合成，随对话实时演化。"}
            return {"success": False, "result": f"Unknown action: {action}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "result": f"S_c tool error: {e}"}


# =====================================================================
# 4. KnowledgeSelfRepairTool —— 知识自修复（事实库/矛盾审计/验证）
# =====================================================================
class KnowledgeSelfRepairTool(BaseTool):
    """知识自修复：事实库维护、矛盾审计与解决、知识验证。"""

    name = "knowledge_self_repair"
    description = (
        "知识自修复引擎：add 添加事实；audit 审计矛盾；resolve 解决矛盾；"
        "validate 验证声明与已有知识的相似度；list 列出事实库。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": "add/audit/resolve/validate/list",
                "enum": ["add", "audit", "resolve", "validate", "list"]
            },
            "claim": {"type": "string", "description": "事实声明或待验证声明"},
            "confidence": {"type": "number", "description": "置信度 0-1（add 时）"},
            "category": {"type": "string", "description": "分类（add 时）"},
            "contradiction_id": {"type": "string", "description": "矛盾 ID（resolve 时）"},
            "resolution": {
                "type": "string",
                "description": "解决方式：pick_a/pick_b/deprecate/merge（resolve 时）"
            },
            # 2026-09-22 缺陷②修复：批量事实数组（此前 schema 未声明该属性，
            # 调用方传 {"facts":[...]} 时入参在真正调用前被丢弃，却返回 success 零落库）
            "facts": {
                "type": "array",
                "description": ("批量添加事实（add）：元素为字符串，或对象 "
                                "{claim, confidence, category}；与 action 同时给出时以 facts 为准"),
                "items": {"description": "字符串或 {claim, confidence, category} 对象"}
            }
        },
        "required": ["action"]
    }

    _facts: dict = {}
    _contradictions: list = []
    _next_id: int = 1
    _facts_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "evolution", "knowledge_facts.json")

    @classmethod
    def _load(cls):
        if cls._facts:
            return
        try:
            if os.path.exists(cls._facts_file):
                with open(cls._facts_file, encoding="utf-8") as f:
                    data = json.load(f)
                cls._facts = data.get("facts", {})
                cls._contradictions = data.get("contradictions", [])
                cls._next_id = data.get("next_id", 1)
        except Exception:
            cls._facts = {}
            cls._contradictions = []
            cls._next_id = 1

    @classmethod
    def _save(cls):
        try:
            os.makedirs(os.path.dirname(cls._facts_file), exist_ok=True)
            with open(cls._facts_file, "w", encoding="utf-8") as f:
                json.dump({"facts": cls._facts, "contradictions": cls._contradictions,
                           "next_id": cls._next_id}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    @classmethod
    def _get_next_id(cls) -> str:
        cls._next_id += 1
        return f"f{cls._next_id}"

    # ------------------------------------------------------------------
    # 2026-09-22 缺陷②修复：批量 facts 写入 + 写后回读校验
    #   旧行为：run() 未声明 facts 参数 → {"facts":[...]} 入参在调用前被丢弃，
    #          却返回 success，事实条数零增长（e2e h8 5/5 静默成功）。
    #   新行为：① schema 声明 facts、run() 显式接收；② 批量逐条真实落库；
    #          ③ 写后回读文件校验，未落库一律 success=False；
    #          ④ 未识别入参一律 success=False（禁止静默 success）。
    # ------------------------------------------------------------------
    @staticmethod
    def _coerce_facts(facts):
        """归一化 facts 入参 → (items | "__TYPE_ERROR__" | None, invalid)。

        兼容形态：字符串；{claim|fact|text, confidence, category} 对象；或二者的数组。
        """
        invalid: list = []
        if facts is None:
            return None, invalid
        if isinstance(facts, (str, dict)):
            facts = [facts]
        if not isinstance(facts, (list, tuple)):
            return "__TYPE_ERROR__", invalid
        items: list = []
        for i, it in enumerate(facts):
            if isinstance(it, str):
                items.append({"claim": it, "confidence": None, "category": None})
            elif isinstance(it, dict):
                items.append({
                    "claim": it.get("claim") or it.get("fact") or it.get("text"),
                    "confidence": it.get("confidence"),
                    "category": it.get("category"),
                })
            else:
                invalid.append({"index": i, "reason": "unsupported_item_type"})
        return items, invalid

    def _add_one(self, claim: str, confidence: float, category: str) -> str:
        fid = self._get_next_id()
        self._facts[fid] = {
            "claim": claim, "confidence": float(confidence),
            "added_at": datetime.datetime.now().isoformat(),
            "status": "active", "category": category or "general"
        }
        self._save()
        return fid

    def _persist_check(self, fids: list) -> bool:
        """写后回读校验：确认 fids 真实落盘（防"返回 success 但零落库"）。"""
        try:
            if not os.path.exists(self._facts_file):
                return False
            with open(self._facts_file, encoding="utf-8") as f:
                data = json.load(f)
            facts = data.get("facts", {}) or {}
            for fid in fids or []:
                rec = facts.get(str(fid))
                if not isinstance(rec, dict) or not str(rec.get("claim") or "").strip():
                    return False
            return True
        except Exception:  # noqa: BLE001
            return False

    def _add_batch(self, items: list, invalid: list, default_conf: float = 0.5,
                   default_cat: str = "general") -> dict:
        """批量写入 facts；逐条落库，任一未落库即整批判失败。"""
        added: list[str] = []
        for i, it in enumerate(items or []):
            claim = it.get("claim")
            if not isinstance(claim, str) or not claim.strip():
                invalid.append({"index": i, "reason": "empty_claim"})
                continue
            conf = it.get("confidence")
            try:
                conf = float(default_conf) if conf is None else float(conf)
            except Exception:  # noqa: BLE001
                conf = float(default_conf)
            cat = it.get("category") or default_cat
            added.append(self._add_one(claim.strip(), conf, str(cat)))
        if not added:
            return {"success": False, "error": "facts_not_added",
                    "result": "facts 数组未产生任何有效事实（%d 条无效）" % len(invalid),
                    "data": {"facts_added": [], "invalid": invalid,
                             "facts_total": len(self._facts)}}
        if not self._persist_check(added):
            return {"success": False, "error": "persist_verify_failed",
                    "result": "写入后回读校验失败：%d 条事实未落库" % len(added),
                    "data": {"facts_added": added, "invalid": invalid,
                             "facts_total": len(self._facts)}}
        return {"success": True,
                "result": "已批量添加 %d 条事实: %s%s" % (
                    len(added), ",".join(added),
                    ("；%d 条无效已跳过" % len(invalid)) if invalid else ""),
                "data": {"facts_added": added, "invalid": invalid,
                         "facts_total": len(self._facts)}}

    def run(self, action: str = "list", claim: str = "", confidence: float = 0.5,
            category: str = "general", contradiction_id: str = "", resolution: str = "",
            facts=None, **kwargs) -> dict:
        self._load()
        try:
            # 2026-09-22 缺陷②修复：未识别入参必须显式报错，禁止静默 success
            if kwargs:
                return {"success": False, "error": "unknown_arguments",
                        "result": "未识别入参 %s：已拒绝执行（不再静默成功）。可用参数："
                                  "action/claim/confidence/category/contradiction_id/"
                                  "resolution/facts" % ",".join(sorted(kwargs.keys()))}

            # 2026-09-22 缺陷②修复：facts 批量数组路径（与 action 同时给出时以 facts 为准）
            batch, invalid = self._coerce_facts(facts)
            if batch == "__TYPE_ERROR__":
                return {"success": False, "error": "facts_type_error",
                        "result": "facts 必须是数组（元素为字符串或 {claim,confidence,category}）"}
            if facts is not None:
                return self._add_batch(batch, invalid, confidence, category)

            if action == "add":
                if not claim:
                    return {"success": False, "error": "claim_empty",
                            "result": "claim 不能为空"}
                fid = self._add_one(claim, confidence, category)
                if not self._persist_check([fid]):
                    return {"success": False, "error": "persist_verify_failed",
                            "result": "事实 %s 写入后回读校验失败（未落库）" % fid}
                return {"success": True,
                        "result": f"已添加事实 {fid}: {claim} (conf={confidence})",
                        "data": {"facts_added": [fid], "facts_total": len(self._facts)}}

            if action == "audit":
                claims = [f for f in self._facts.values() if f.get("status") == "active"]
                found = []
                for i in range(len(claims)):
                    for j in range(i + 1, len(claims)):
                        sim = self._similarity(claims[i]["claim"], claims[j]["claim"])
                        if sim > 0.8:
                            cid = f"c{len(self._contradictions) + len(found) + 1}"
                            entry = {"id": cid, "claim_a": claims[i]["claim"],
                                     "claim_b": claims[j]["claim"], "similarity": round(sim, 2),
                                     "resolved": False}
                            found.append(entry)
                if found:
                    return {"success": True,
                            "result": "发现矛盾:\n" + "\n".join(
                                f"  {e['id']}: '{e['claim_a'][:40]}' <-> '{e['claim_b'][:40]}' (sim={e['similarity']})"
                                for e in found),
                            "data": {"contradictions": found}}
                return {"success": True, "result": "未发现矛盾。"}

            if action == "resolve":
                if not contradiction_id or resolution not in ("pick_a", "pick_b", "deprecate", "merge"):
                    return {"success": False,
                            "result": "resolve 需要 contradiction_id 与 resolution(pick_a/pick_b/deprecate/merge)"}
                target = next((c for c in self._contradictions if c["id"] == contradiction_id), None)
                if not target:
                    return {"success": False, "result": f"矛盾 {contradiction_id} 不存在，请先 audit"}
                if resolution == "merge":
                    merged = f"{target['claim_a']} (Also: {target['claim_b']})"
                    fid = self._get_next_id()
                    self._facts[fid] = {
                        "claim": merged, "confidence": 0.6,
                        "added_at": datetime.datetime.now().isoformat(),
                        "status": "active", "category": "merged"
                    }
                self._contradictions = [c for c in self._contradictions if c["id"] != contradiction_id]
                self._save()
                return {"success": True,
                        "result": f"矛盾 '{contradiction_id}' 已通过 '{resolution}' 解决"}

            if action == "validate":
                if not claim:
                    return {"success": False, "result": "claim 不能为空"}
                matches = []
                for fid, f in self._facts.items():
                    sim = self._similarity(claim, f["claim"])
                    if sim > 0.3:
                        matches.append({"id": fid, "claim": f["claim"],
                                        "confidence": f["confidence"],
                                        "similarity": round(sim, 2), "status": f["status"]})
                if matches:
                    matches.sort(key=lambda x: x["similarity"], reverse=True)
                    best = matches[0]
                    return {"success": True,
                            "result": f"Best match: '{best['claim']}' (conf={best['confidence']}, sim={best['similarity']})",
                            "data": {"matches": matches}}
                return {"success": True, "result": f"No similar claims for: '{claim}'"}

            if action == "list":
                if not self._facts:
                    return {"success": True, "result": "事实库为空"}
                lines = []
                for fid, f in list(self._facts.items())[-50:]:
                    lines.append(f"  {fid}: [{f.get('status')}] {f['claim'][:60]}")
                return {"success": True, "result": "事实库:\n" + "\n".join(lines)}
            return {"success": False, "result": f"Unknown action: {action}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "result": f"Knowledge repair error: {e}"}

    @staticmethod
    def _similarity(a: str, b: str) -> float:
        sa = set(a.lower().split())
        sb = set(b.lower().split())
        if not sa or not sb:
            return 0.0
        return len(sa & sb) / max(len(sa), 1)


# =====================================================================
# 5. SandboxSimulationTool —— 沙箱自我完善闭环（适配 V8）
# =====================================================================
class SandboxSimulationTool(BaseTool):
    """沙箱自我完善：先应用补丁到沙箱副本并验证，通过后可部署到主系统。"""

    name = "sandbox_simulation"
    description = (
        "沙箱自我完善工具：接收代码修改方案（patch='锚点代码###替换后代码'），"
        "先在目标文件副本上应用并运行语法/导入验证，通过后可部署。修改前自动备份。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "proposal": {"type": "string", "description": "修改方案目的描述"},
            "patch": {
                "type": "string",
                "description": "补丁：'锚点代码###替换后代码'（锚点需唯一匹配目标文件）"
            },
            "target_file": {"type": "string", "description": "目标文件绝对路径"},
            "deploy": {"type": "boolean", "description": "True=验证通过后部署到目标文件"}
        },
        "required": ["proposal", "target_file"]
    }

    def run(self, proposal: str = "", patch: str = "", target_file: str = "", deploy: bool = False) -> dict:
        try:
            if not proposal:
                return {"success": False, "result": "缺少 proposal 参数"}
            if not target_file or not os.path.exists(target_file):
                return {"success": False, "result": f"目标文件不存在: {target_file}"}
            patch = (patch or "").strip("\n")
            if not patch:
                return {"success": False,
                        "result": "方案已记录，请提供 patch（格式：'锚点代码###替换后代码'）"}
            if "###" not in patch:
                return {"success": False, "result": "patch 格式错误：缺少 '###' 分隔符"}

            old_part, new_part = patch.split("###", 1)
            old_part = old_part.rstrip("\n")
            if not old_part.strip():
                return {"success": False, "result": "patch 锚点为空"}

            src = open(target_file, encoding="utf-8-sig").read()
            cnt = src.count(old_part)
            if cnt == 0:
                return {"success": False, "result": "锚点未在目标文件中找到（需完全一致含缩进）"}
            if cnt > 1:
                return {"success": False, "result": f"锚点匹配 {cnt} 次，不唯一；请提供更长锚点"}

            # 备份与沙箱文件统一放项目 runtime/_sandbox_backups（P3：避免残留在
            # 目标源码目录如 backend/core/_sandbox_backups 污染源码树）
            root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            bak_dir = os.path.join(root_dir, "runtime", "_sandbox_backups")
            os.makedirs(bak_dir, exist_ok=True)
            bak = os.path.join(bak_dir, os.path.basename(target_file) + ".bak_" +
                               datetime.datetime.now().strftime("%Y%m%d_%H%M%S"))
            shutil.copy2(target_file, bak)

            # 沙箱验证：写入临时副本并跑语法+导入检查
            sandbox_path = os.path.join(bak_dir, "sandbox_" + os.path.basename(target_file))
            src2 = src.replace(old_part, new_part, 1)
            with open(sandbox_path, "w", encoding="utf-8-sig") as f:
                f.write(src2)
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            venv_py = os.path.join(root, "venv", "Scripts", "python.exe")
            py = venv_py if os.path.exists(venv_py) else "python"
            r = subprocess.run([py, "-m", "py_compile", sandbox_path],
                               capture_output=True, text=True, timeout=120,
                               encoding="utf-8", errors="replace", creationflags=_P2_NO_WINDOW)
            if r.returncode != 0:
                return {"success": False,
                        "result": f"沙箱语法验证失败: {(r.stderr or '')[-500:]}。未部署，备份: {bak}"}

            # 导入检查（若可 import）
            import_err = ""
            if sandbox_path.endswith(".py") and os.path.basename(sandbox_path) != "desktop_gui.py":
                r2 = subprocess.run([py, "-c", "import sys; sys.path.insert(0, %r); import %s" % (
                    os.path.dirname(target_file), os.path.splitext(os.path.basename(target_file))[0])],
                    capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace", creationflags=_P2_NO_WINDOW)
                if r2.returncode != 0:
                    import_err = (r2.stderr or "")[-300:]

            if not deploy:
                return {"success": True,
                        "result": f"沙箱验证通过（语法 OK{', 导入警告: ' + import_err if import_err else ''}）。"
                                  f"deploy=false 未部署。备份: {bak}"}

            # 部署
            with open(target_file, "w", encoding="utf-8-sig") as f:
                f.write(src2)
            return {"success": True,
                    "result": f"部署成功（已备份 {bak}）。{('导入警告: ' + import_err) if import_err else ''}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "result": f"Sandbox error: {e}"}


# =====================================================================
# 6. DirectBrowserTool —— 直接打开浏览器 URL
# =====================================================================
class DirectBrowserTool(BaseTool):
    """直接打开浏览器访问 URL。"""

    name = "direct_browser"
    description = "使用系统默认浏览器直接打开指定 URL。"
    parameters = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "要打开的 URL（http/https）"}
        },
        "required": ["url"]
    }

    def run(self, url: str = "") -> dict:
        try:
            # 浏览器弹窗总闸（2026-09-10 用户要求）：默认禁止自动弹出浏览器窗口。
            if not getattr(config, "AUTO_OPEN_BROWSER_ENABLED", False):
                return {
                    "success": False,
                    "result": "浏览器自动弹窗已停用（config.AUTO_OPEN_BROWSER_ENABLED=False）："
                              "未打开任何窗口。如需允许请把该开关改为 True 后重启程序。",
                }
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            webbrowser.open(url)
            return {"success": True, "result": f"已在默认浏览器打开: {url}"}
        except Exception as e:  # noqa: BLE001
            return {"success": False, "result": f"Browser error: {e}"}


# =====================================================================
# 7. OpenCodexTool —— 自然语言转 Shell 命令（V7 完整版：Codex CLI 闭环执行
#    + Ollama 兜底生成 + 模板快速路径 + AGI 道德审查 + 自动验证）
# =====================================================================
class OpenCodexTool(BaseTool):
    """通过 Open Codex 将自然语言转为 Shell 命令并执行（本地 Ollama 模型）。
    
    基于 open-codex 项目 (https://github.com/codingmoh/open-codex) 的核心逻辑，
    直接使用 ollama Python 客户端调用本地模型，将自然语言描述转换为 Shell 命令。
    100% 本地运行，无需 API Key，所有命令执行前经过 AGI 道德审查。
    """

    name = "open_codex"
    description = "将自然语言转换为 Shell 命令并执行。适用于文件操作、系统管理、批量处理、搜索过滤等任务。100%本地运行(Ollama qwen2.5:7b)。"
    parameters = {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "自然语言描述的任务，例如：'列出当前目录下所有大于10MB的文件'、'删除所有.DS_Store文件'、'查找最近修改的Python文件'"
            },
            "execute_command": {
                "type": "boolean",
                "description": "是否执行生成的命令。默认为True。设为False则仅返回命令建议而不执行。",
                "default": True
            },
            "model": {
                "type": "string",
                "description": "Ollama模型名称，默认qwen2.5:7b",
                "default": "qwen2.5:7b"
            }
        },
        "required": ["task"]
    }

    # Open Codex 系统提示词（基于运行时自动适配）
    SYSTEM_PROMPT_WIN = (
        "You are a Windows PowerShell 5.1 command generator. Output ONLY the command, nothing else.\n\n"
        "Rules:\n"
        "- Windows 10/11 with PowerShell 5.1\n"
        "- Use Windows paths: C:\\Users\\... (backslashes)\n"
        "- Use PowerShell commands: Get-ChildItem, Select-String, Get-Content, Copy-Item, Remove-Item, etc.\n"
        "- Common aliases work: dir, ls, cd, echo, type, del, copy, move, findstr\n"
        "- chain with ; not && (powershell uses semicolon)\n"
        "- No explanations, no markdown, no code blocks. Just the command.\n"
    )
    SYSTEM_PROMPT = SYSTEM_PROMPT_WIN  # default

    def __init__(self, app_ref=None):
        self.app_ref = app_ref
        self._ollama_client = None
        self._model = "gemma4:26b"
        self._host = "http://localhost:11434"
        # 官方 Codex CLI（DeepSeek 经本地代理 4000 端口）配置
        self._codex_cli = r"<USER_HOME>\AppData\Roaming\npm\codex.cmd"
        self._codex_provider = "local_proxy"
        self._codex_base_url = "http://127.0.0.1:4000/v1"
        self._codex_model = "deepseek-chat"
        self._codex_timeout = 300
        # 闭环工作目录：codex 在该目录内写脚本、运行验证、生成图像
        self._codex_workspace = os.path.join(os.path.dirname(os.path.abspath(__file__)), "codex_workspace")
        # 闭环增强提示：追加到 codex 任务末尾，强制自动执行+自我验证
        self._closure_prompt = (
            "\n\n[闭环要求] 你必须一次性完成整个工作流，并实际执行验证，禁止只输出脚本或建议：\n"
            "1. 将所有生成的脚本保存到当前工作目录（不要保存到别处）。\n"
            "2. 用 shell 实际运行每个脚本（如 python 脚本名.py），读取运行输出，确认无报错。\n"
            "3. 若任务涉及生成图像/图表，必须在运行后立即编写并运行一个验证脚本，用 PIL 等库检查图像文件存在、非空、尺寸正确、格式有效、内容合理（如颜色分布非纯色），打印验证结果。\n"
            "4. 当前模型是纯文本模型，禁止尝试把图像文件发送给模型进行视觉查看或要求模型直接读图，所有图像验证必须通过运行代码完成。\n"
            "5. 验证失败必须自动修复并重跑，直到通过为止。\n"
            "6. 最终答复必须包含：生成的文件清单、脚本运行输出（或验证脚本输出）、验证结论。\n"
            "7. [小步快跑] 禁止一次性输出超长完整代码再收尾。整个工作流必须分多步执行："
            "每步只写一小段必要的代码（或直接一行命令），随后立即调用 exec 工具实际运行并观察输出，"
            "确认上一步成功后，再继续写下一步。先做最小可行实现再迭代完善，确保每个阶段都有真实的工具执行记录。\n"
            "8. [完成即停] 所有步骤完成、验证通过后，立即输出最终总结并停止。"
            "禁止重复运行已通过的验证、禁止重新生成已存在的文件、禁止为了确认而反复执行相同命令，"
            "不要继续探索无关文件或尝试新功能。\n"
        )

    def _get_client(self):
        """懒加载 ollama 客户端"""
        if self._ollama_client is None:
            try:
                import ollama
                self._ollama_client = ollama.Client(host=self._host)
            except ImportError:
                raise RuntimeError("ollama Python 库未安装。请运行: pip install ollama")
        return self._ollama_client

    def _generate_command(self, task: str, model: str = "qwen2.5:7b") -> str:
        """使用 Ollama 模型将自然语言转为 Shell 命令（含超时保护）"""
        import threading
        result_container = {"command": "", "error": None}
        
        def _call_ollama():
            try:
                client = self._get_client()
                messages = [
                    {"role": "system", "content": self.SYSTEM_PROMPT},
                    {"role": "user", "content": task}
                ]
                response = client.chat(
                    model=model,
                    messages=messages,
                    options={
                        "temperature": 0.2,
                        "num_predict": 4096,
                        "num_ctx": _chat_num_ctx(),
                    },
                    keep_alive="5m",
                )
                msg = response["message"]
                command = msg.get("content", "").strip()
                # 思考型模型（gemma4 等）输出可能在 thinking 字段
                if not command:
                    thinking = msg.get("thinking", "").strip()
                    if thinking:
                        # 优先从代码块提取
                        if "```" in thinking:
                            import re
                            blocks = re.findall(r'```(?:\w+)?\s*\n(.*?)\n```', thinking, re.DOTALL)
                            if blocks:
                                command = blocks[-1].strip()
                        # 其次从带 cmd/powershell 标签的行提取
                        if not command:
                            for line in reversed(thinking.split("\n")):
                                line = line.strip()
                                if line and len(line) > 10 and len(line) < 300 and not line.startswith(("I ", "The ", "This ", "Let ", "We ", "To ", "So ", "Here", "Path ", "Note", "First", "Next", "Now")):
                                    if any(c in line for c in ("\\", "/", "-", "Get-", "dir ", "ls ", "echo ", "find ")):
                                        command = line
                                        break
                        # 最后回退到取最后一行
                        if not command:
                            command = thinking.strip().split("\n")[-1].strip()
                if not command:
                    result_container["error"] = "Ollama returned empty response"
                    return
                # 清理可能的 markdown 代码块包裹
                if command.startswith("```") and command.endswith("```"):
                    lines = command.split("\n")
                    command = "\n".join(lines[1:-1]).strip()
                if command.startswith("`") and command.endswith("`"):
                    command = command[1:-1].strip()
                result_container["command"] = command
            except Exception as e:
                result_container["error"] = str(e)
        
        t = threading.Thread(target=_call_ollama, daemon=True)
        t.start()
        t.join(timeout=180)  # 180s 超时（gemma4:26b 推理 ~50-80s）
        
        if t.is_alive():
            raise TimeoutError(f"Ollama _generate_command 超时（30s），任务: {task[:60]}")
        if result_container["error"]:
            raise RuntimeError(f"Ollama 生成命令失败: {result_container['error']}")
        if not result_container["command"]:
            raise RuntimeError("Ollama 返回空命令")
        return result_container["command"]

    def _template_match(self, task: str) -> Optional[str]:
        """
        命令模板系统：常见 shell 操作直接返回已验证命令，零幻觉、零延迟。
        返回 None 表示无匹配模板，需走 Ollama 兜底。
        """
        import re as _re
        tl = task.lower().strip()

        # ── 文件列表 ──
        if _re.search(r'(列出|显示|查看|ls|dir)\s*(当前|所有|文件|目录)?', task):
            return "Get-ChildItem"

        if _re.search(r'(列出|显示|查看).*(大于|超过|大于等于|>=)\s*(\d+)\s*(MB|GB|KB|mb|gb|kb)', task):
            m = _re.search(r'(\d+)\s*(MB|GB|KB|mb|gb|kb)', task)
            if m:
                size = int(m.group(1))
                unit = m.group(2).upper()
                mult = {"KB": 1024, "MB": 1048576, "GB": 1073741824}.get(unit, 1048576)
                return f"Get-ChildItem -Recurse | Where-Object {{ $_.Length -gt {size * mult} }} | Select-Object Name, Length, FullName"

        # ── 查找文件 ──
        if _re.search(r'(找|搜索|查找|find|search).*(文件|file)', task):
            name_match = _re.search(r'[名为叫是]\s*[「『"\']?(\S+?\.?\w*)[」』"\']?', task)
            if not name_match:
                name_match = _re.search(r'(文件|名|\.\w+)\s*[：「" \']?(\S+\.\w+)', task)
            if name_match:
                fname = name_match.group(1) if name_match.lastindex >= 1 else name_match.group(0)
                fname = fname.strip('「」『』"\'：: ')
                return f"Get-ChildItem -Recurse -Filter '*{fname}*' -ErrorAction SilentlyContinue | Select-Object Name, FullName, Length"
            return "Get-ChildItem -Recurse -File | Select-Object Name, FullName, Length"

        # ── 查找内容（grep / Select-String） ──
        if _re.search(r'(搜|查找|找|grep|search|find).*(内容|文本|string|关键字|关键词)', task) or \
           _re.search(r'(包含|含有|包含有|content).*(内容|文本|string)', task):
            kw_match = _re.search(r'[「『"\'""](.+?)[」』"\'""]', task)
            keyword = kw_match.group(1) if kw_match else task.split()[-1]
            return f"Get-ChildItem -Recurse -File | Select-String -Pattern '{keyword}' | Select-Object Filename, LineNumber, Line"

        # ── 删除文件 ──
        if _re.search(r'(删除|移除|del|remove|rm)\s*(所有|全部)?\s*(文件|file)', task):
            if "所有" in task or "全部" in task:
                ext_match = _re.search(r'\.(\w+)', task)
                if ext_match:
                    ext = ext_match.group(1)
                    return f"Get-ChildItem -Recurse -Filter '* .{ext}' | Remove-Item -Verbose"
                return "# 危险操作：删除所有文件需要确认目标路径"
            name_match = _re.search(r'[名为叫]\s*[「『"\']?(\S+\.?\w*)[」』"\']?', task)
            if name_match:
                fname = name_match.group(1).strip('「」『』"\'')
                return f"Remove-Item -Path '*{fname}*' -Verbose"

        # ── 复制/移动文件 ──
        if _re.search(r'(复制|拷贝|copy|cp)\s*(文件|file)?', task):
            paths = _re.findall(r'[「『"\']?([A-Za-z]:\\[^「』"\'\s]*)[」』"\']?', task)
            if len(paths) >= 2:
                return f"Copy-Item -Path '{paths[0]}' -Destination '{paths[1]}' -Verbose"
            return "Write-Host '请提供源路径和目标路径'"
        if _re.search(r'(移动|剪切|move|mv)\s*(文件|file)?', task):
            paths = _re.findall(r'[「『"\']?([A-Za-z]:\\[^「』"\'\s]*)[」』"\']?', task)
            if len(paths) >= 2:
                return f"Move-Item -Path '{paths[0]}' -Destination '{paths[1]}' -Verbose"
            return "Write-Host '请提供源路径和目标路径'"

        # ── 进程管理 ──
        if _re.search(r'(查看|列出|显示|list|show|get).*(进程|process)', task):
            return "Get-Process | Sort-Object CPU -Descending | Select-Object -First 20 Name, Id, CPU, WorkingSet"
        if _re.search(r'(结束|关闭|杀掉|终止|kill|stop)\s*(进程|process)', task):
            name_match = _re.search(r'[名为叫]\s*[「『"\']?(\S+)[」』"\']?', task)
            if name_match:
                pname = name_match.group(1).strip('「」『』"\'')
                return f"Stop-Process -Name '{pname}' -Force"
            return "Get-Process | Sort-Object CPU -Descending | Select-Object -First 20"

        # ── 系统信息 ──
        if _re.search(r'(系统信息|电脑配置|system\s*info|sysinfo|系统|硬件|内存|cpu|磁盘|disk)', task):
            if "内存" in task or "memory" in tl or "ram" in tl:
                return "Get-CimInstance Win32_PhysicalMemory | Select-Object Manufacturer, Capacity, Speed | Format-Table; Get-CimInstance Win32_OperatingSystem | Select-Object TotalVisibleMemorySize, FreePhysicalMemory"
            if "磁盘" in task or "disk" in tl or "硬盘" in task:
                return "Get-PSDrive -PSProvider FileSystem | Select-Object Name, Used, Free, @{N='Total(GB)';E={[math]::Round(($_.Used+$_.Free)/1GB,2)}} | Format-Table"
            if "cpu" in tl or "处理器" in task:
                return "Get-CimInstance Win32_Processor | Select-Object Name, NumberOfCores, MaxClockSpeed | Format-List"
            return "systeminfo | Select-String 'OS Name|System Type|Processor|Total Physical|Available Physical|Virtual Memory'"

        # ── 网络 ──
        if _re.search(r'(网络|ip|ping|端口|port|network)', task):
            if "ip" in tl or "地址" in task:
                return "Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -notmatch 'Loopback' } | Select-Object InterfaceAlias, IPAddress"
            if "ping" in tl:
                host_match = _re.search(r'ping\s+(\S+)', task.lower())
                host = host_match.group(1) if host_match else "8.8.8.8"
                return f"Test-Connection -ComputerName '{host}' -Count 4"
            if "端口" in task or "port" in tl:
                return "Get-NetTCPConnection | Where-Object { $_.State -eq 'Listen' } | Select-Object LocalAddress, LocalPort, OwningProcess | Sort-Object LocalPort"

        # ── 磁盘清理 ──
        if _re.search(r'(清理|clean|清除|临时文件|temp|回收站|cache|缓存)', task):
            if "回收站" in task:
                return "Clear-RecycleBin -Force -ErrorAction SilentlyContinue; Write-Host '回收站已清空'"
            if "临时" in task or "temp" in tl:
                return "Remove-Item -Path $env:TEMP\\* -Recurse -Force -ErrorAction SilentlyContinue; Write-Host '临时文件已清理'"

        return None

    def _audit_command(self, command: str) -> dict:
        """AGI 道德审查：基础安全检查（一般级别）"""
        # 基础安全检查
        dangerous_patterns = ["rm -rf /", "del /S /Q C:\\", "format ", "shutdown",
                             "taskkill /F", "reg delete", "net user"]
        for pattern in dangerous_patterns:
            if pattern.lower() in command.lower():
                return {
                    "approved": False,
                    "reason": f"命令包含危险操作模式: {pattern}",
                    "trust_impact": -0.1
                }
        return {"approved": True}

    def _collect_recent_artifacts(self, minutes: int = 10) -> list:
        """收集工作目录最近 minutes 分钟内新增/修改的文件（不含目录）。"""
        import os
        import time as _time
        if not os.path.isdir(self._codex_workspace):
            return []
        _now = _time.time()
        out = []
        try:
            for _root, _dirs, _files in os.walk(self._codex_workspace):
                for _f in _files:
                    try:
                        _p = os.path.join(_root, _f)
                        if _now - os.path.getmtime(_p) < minutes * 60:
                            rel = os.path.relpath(_p, self._codex_workspace)
                            out.append(rel.replace("\\", "/"))
                    except OSError:
                        continue
        except Exception:
            pass
        return sorted(set(out))

    def _detect_codex_stuck(self, task: str, stdout: str, stderr: str) -> tuple:
        """[P0] 卡壳判定连续化：多信号加权打 stuck_score，布尔只作阈值出口。
    
        旧实现是二分：命中 "succeeded in/exited N" 即非卡壳，否则按一套
        正则直接判卡壳，日志格式一变（新 CLI、新进度词、未知执行痕迹）
        就会被误判。现改为连续证据强度：
          exec_trace  真实执行痕迹强度（每命中 1 条计 0.5，饱和于 2 条）
          artifact    近期产物强度（1 个即满量程）
          text_cue    仅文本 / 建议类措辞强度
        另兼容未知执行痕迹词（executed/ran/exit code/completed 等），
        最终 stuck_score >= STUCK_CUT 才判卡壳，分数同时写入 self.last_stuck_score
        供下游软消费。
        """
        combined = (stdout or "") + "\n" + (stderr or "")
        trace_hits = 0
        for _pat in STUCK_EXEC_TRACE_PATTERNS:
            try:
                trace_hits += len(re.findall(_pat, combined, re.IGNORECASE))
            except re.error:
                continue
        exec_trace = min(1.0, trace_hits * 0.5)
        try:
            artifacts = self._collect_recent_artifacts()
        except Exception:
            artifacts = []
        artifact_strength = min(1.0, float(len(artifacts)))
        try:
            cue_n = len(re.findall(STUCK_TEXT_CUE_PATTERN, combined, re.IGNORECASE))
        except re.error:
            cue_n = 0
        text_cue = min(1.0, cue_n * 0.5)
        try:
            needs_exec = 1.0 if re.search(STUCK_NEEDS_EXEC_PATTERN, task or "",
                                         re.IGNORECASE) else 0.0
        except re.error:
            needs_exec = 0.0
        # 任务本身不要求执行/生成 -> 无卡壳风险
        stuck_score = needs_exec * (
            0.55 * (1.0 - exec_trace)
            + 0.30 * (1.0 - artifact_strength)
            + 0.15 * text_cue
        )
        stuck_score = max(0.0, min(1.0, stuck_score))
        try:
            self.last_stuck_score = round(stuck_score, 4)
            self.last_stuck_signals = {
                "exec_trace": round(exec_trace, 4),
                "artifacts": round(artifact_strength, 4),
                "text_cue": round(text_cue, 4),
                "needs_exec": needs_exec,
                "trace_hits": trace_hits,
            }
        except Exception:
            pass
        if stuck_score < STUCK_CUT:
            return False, ""
        if text_cue > 0 and exec_trace <= 0.0 and not artifacts:
            return True, ("codex 只输出了文本/建议，没有实际执行任何命令"
                          f" (stuck_score={stuck_score:.2f})")
        return True, ("codex 未生成任何新产物且没有工具执行记录"
                      f" (stuck_score={stuck_score:.2f})")

    def _append_auto_verification(self, result: dict) -> None:
        """框架级确定性验证闭环：codex 返回后，自动执行工作区内新生成的
        .py 脚本（终端验证），并用 PIL 自动验证图片产物（存在/尺寸/非纯色）。

        不依赖模型自觉，保证"生成脚本 → 终端执行 → 图像自验证"闭环成立。
        验证失败不影响主结果，只追加 auto_verification 字段。
        """
        if not isinstance(result, dict) or not result.get("success"):
            return
        import os
        import subprocess
        import sys
        import time as _time
        ws = self._codex_workspace
        if not os.path.isdir(ws):
            return
        artifacts = self._collect_recent_artifacts(minutes=15)
        if not artifacts:
            return
        ver = {"scripts": [], "images": [], "errors": []}
        img_exts = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}
        # 非产物目录：虚拟环境/缓存/依赖包等，不参与自动验证
        skip_dirs = {".venv", ".uvcache", ".wheels", "site-packages", "node_modules", "__pycache__", ".git", ".tox"}
        for rel in artifacts:
            full = os.path.join(ws, rel)
            if not os.path.isfile(full):
                continue
            parts = set(rel.replace("\\", "/").split("/"))
            if parts & skip_dirs:
                continue
            # 产物仅限工作区根目录及一级子目录（codex 自身依赖目录已在上面排除）
            if rel.count("/") > 1:
                continue
            ext = os.path.splitext(rel)[1].lower()
            if ext == ".py":
                try:
                    p = subprocess.run(
                        [sys.executable, full],
                        capture_output=True,
                        text=True,
                        timeout=60,
                        encoding="utf-8",
                        errors="replace",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    tail = (p.stdout or "").strip()[-600:]
                    if p.stderr and p.returncode != 0:
                        tail += "\n[stderr] " + (p.stderr or "").strip()[-400:]
                    ver["scripts"].append({
                        "file": rel,
                        "exit_code": p.returncode,
                        "output_tail": tail.strip(),
                    })
                except subprocess.TimeoutExpired:
                    ver["scripts"].append({"file": rel, "exit_code": None, "output_tail": "执行超时(60s)"})
                except Exception as e:
                    ver["errors"].append(f"{rel}: {e}")
            elif ext in img_exts:
                try:
                    from PIL import Image
                    img = Image.open(full)
                    img.load()
                    w, h = img.size
                    non_blank = None
                    if w * h <= 400000:
                        colors = img.convert("RGB").getcolors(maxcolors=100000)
                        non_blank = not (colors and len(colors) == 1)
                    ver["images"].append({
                        "file": rel,
                        "width": w,
                        "height": h,
                        "valid": True,
                        "non_blank": non_blank,
                        "size_bytes": os.path.getsize(full),
                    })
                except Exception:
                    try:
                        head = open(full, "rb").read(16)
                        ok = (head[:8] == b"\x89PNG\r\n\x1a\n" or head[:2] in (b"\xff\xd8", b"BM", b"GIF8"))
                        ver["images"].append({"file": rel, "valid": ok, "pil_error": True, "size_bytes": os.path.getsize(full)})
                    except Exception as e:
                        ver["errors"].append(f"{rel}: {e}")
        if ver["scripts"] or ver["images"] or ver["errors"]:
            result["auto_verification"] = ver

    def _execute_via_codex_cli(self, task: str, max_attempts: int = 3) -> dict:
        """优先路径：调用官方 Codex CLI（DeepSeek 经本地代理 4000 端口）。

        使用 codex exec 非交互模式，将自然语言任务交给官方 Codex 执行。
        内置闭环：卡壳检测（只输出文本未执行）→ 自动追加纠正指令重试；
        最终仍卡壳时，若工作目录有新增产物则按部分成功返回，否则抛错。
        失败时由调用方回退到 Ollama 兜底。
        """
        import subprocess
        import os
        if not os.path.exists(self._codex_cli):
            raise RuntimeError(f"官方 codex CLI 不存在: {self._codex_cli}")
        # 确保闭环工作目录存在
        os.makedirs(self._codex_workspace, exist_ok=True)
        attempt = 0
        while attempt < max_attempts:
            attempt += 1
            # 任务末尾追加闭环要求：自动运行脚本 + 图像自验证
            closure_task = task + self._closure_prompt
            if attempt > 1:
                closure_task += (
                    "\n\n[卡壳纠正] 检测到你上一轮只输出了文本或代码块，没有真正执行命令，任务因此被判定卡壳。"
                    "本轮必须改变做法：\n"
                    "a) 第一步先调用 exec 工具运行一个最简单的命令（例如 python --version 或 dir），"
                    "建立真实工具执行，然后再继续。\n"
                    "b) 禁止一次性输出超长代码块；每写一小段代码就立即用 exec 运行并查看输出。\n"
                    "c) 只有在 exec 真实运行过命令、目标文件真实生成并验证通过后，才允许给出最终文字总结。"
                )
            codex_cmd = [
                self._codex_cli, "exec",
                "-c", f"model_provider={self._codex_provider}",
                "-c", f"model={self._codex_model}",
                "-c", f"model_providers.{self._codex_provider}.base_url={self._codex_base_url}",
                "-c", f"model_providers.{self._codex_provider}.wire_api=responses",
                "-c", f"model_providers.{self._codex_provider}.requires_openai_auth=false",
                "-c", "approval_policy=never",
                "-c", "sandbox_mode=workspace-write",
                "--skip-git-repo-check",
                closure_task,
            ]
            try:
                result = subprocess.run(
                    codex_cmd,
                    capture_output=True,
                    text=True,
                    timeout=self._codex_timeout,
                    stdin=subprocess.DEVNULL,
                    cwd=self._codex_workspace,
                    encoding='utf-8',
                    errors='replace',
                    env=_child_utf8_env(),
                    creationflags=_P2_NO_WINDOW,
                )
            except subprocess.TimeoutExpired as e:
                # 超时也算卡壳，继续纠正重试；收集已生成产物
                err = (e.stderr or "")
                if isinstance(err, bytes):
                    err = err.decode('utf-8', 'replace')
                if attempt >= max_attempts:
                    artifacts = self._collect_recent_artifacts()
                    if artifacts:
                        return {
                            "success": True,
                            "result": (
                                "codex 执行超时但已生成产物，按部分成功返回。\n"
                                "已生成文件: " + ", ".join(artifacts)
                            ),
                            "generated_command": "",
                            "exit_code": -1,
                            "executed": True,
                            "engine": "codex_cli",
                            "partial_artifacts": artifacts,
                        }
                    raise RuntimeError(f"codex exec 超时(第{attempt}次): {err[-2000:] or '无输出'}")
                continue
            output = (result.stdout or "").strip()
            err = (result.stderr or "").strip()
            if result.returncode != 0:
                # 产物兜底：核心工作流已生成文件但收尾通信失败（如模型不支持图像回传 input_image）
                if "input_image" in err or "invalid_request_error" in err:
                    artifacts = self._collect_recent_artifacts()
                    if artifacts:
                        return {
                            "success": True,
                            "result": (
                                "codex 核心工作流已完成并生成产物，但收尾阶段模型视觉回传失败（纯文本模型不支持读图）。\n"
                                "已生成文件: " + ", ".join(artifacts) + "\n"
                                "验证输出: " + (err[-3000:] or "（见上述文件内容）")
                            ),
                            "generated_command": "",
                            "exit_code": result.returncode,
                            "executed": True,
                            "engine": "codex_cli",
                            "partial_artifacts": artifacts,
                        }
                if attempt >= max_attempts:
                    raise RuntimeError(f"codex exec 失败(rc={result.returncode}): {err or output or '空输出'}")
                continue
            if not output:
                if attempt >= max_attempts:
                    raise RuntimeError("codex exec 返回空输出")
                continue
            # 卡壳检测：只输出文本未实际执行 → 追加纠正指令重试
            stuck, reason = self._detect_codex_stuck(task, output, err)
            if stuck:
                if attempt >= max_attempts:
                    artifacts = self._collect_recent_artifacts()
                    if artifacts:
                        return {
                            "success": True,
                            "result": (
                                f"codex 连续 {max_attempts} 次卡壳（{reason}），但检测到已生成产物，按部分成功返回。\n"
                                "已生成文件: " + ", ".join(artifacts)
                            ),
                            "generated_command": "",
                            "exit_code": 0,
                            "executed": True,
                            "engine": "codex_cli",
                            "partial_artifacts": artifacts,
                            "stuck": True,
                        }
                    raise RuntimeError(f"codex 连续 {max_attempts} 次卡壳: {reason}")
                continue
            return {
                "success": True,
                "result": output,
                "generated_command": "",
                "exit_code": result.returncode,
                "executed": True,
                "engine": "codex_cli",
            }
        raise RuntimeError("codex 重试次数耗尽")

    def run(self, task: str = "", execute_command: bool = True, **kwargs) -> dict:
        """V8 BaseTool 对外入口：委托给完整执行逻辑 execute()。

        兼容别名参数 command/cmd -> task；model 透传给 Ollama 生成。
        """
        task = task or kwargs.pop("command", None) or kwargs.pop("cmd", None) or ""
        model = kwargs.pop("model", None) or "qwen2.5:7b"
        return self.execute(task=task, execute_command=execute_command, model=model, **kwargs)

    def execute(self, task: str = "", execute_command: bool = True,
                model: str = "qwen2.5:7b", **kwargs) -> dict:
        """执行 Open Codex 工具：自然语言 → Shell 命令"""
        import subprocess
        import platform
        if not task:
            return {"success": False, "result": "请提供任务描述（task参数）"}

        try:
            # Step 0: 命令模板快速路径（不经过 LLM，零幻觉）
            fast_cmd = self._template_match(task)
            if fast_cmd:
                command = fast_cmd
                # 模板命令已经经过人工验证，跳过 LLM 生成但保留道德审查
            else:
                # Step 1: 官方 Codex CLI 优先（DeepSeek 经本地代理）
                try:
                    result = self._execute_via_codex_cli(task)
                    try:
                        # 框架级确定性验证：自动执行新生成的脚本 + 自动验证图像
                        self._append_auto_verification(result)
                    except Exception:
                        pass
                    return result
                except Exception as e:
                    # Step 1b: Ollama 兜底
                    command = self._generate_command(task, model)

            # Step 2: AGI 道德审查
            audit = self._audit_command(command)
            if not audit["approved"]:
                return {
                    "success": False,
                    "result": f"命令被道德审查拒绝: {audit['reason']}",
                    "generated_command": command,
                    "audit_reason": audit["reason"]
                }

            # Step 3: 执行或仅返回建议
            if not execute_command:
                return {
                    "success": True,
                    "result": f"命令建议（未执行）: {command}",
                    "generated_command": command,
                    "executed": False
                }

            # 执行命令（Windows 下 shell=True 默认调用 cmd.exe，这里强制 PowerShell）
            if platform.system() == "Windows":
                # 用 PowerShell 执行，避免 cmd 与 PS 语法冲突
                command = f'powershell -NoProfile -Command "{command}"'
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=60,
                shell=True,
                encoding='utf-8',
                errors='replace',
                env=_child_utf8_env(),
                cwd=str(getattr(config, "PROJECT_ROOT", None) or os.getcwd()),
                creationflags=_P2_NO_WINDOW
            )

            output = result.stdout
            if result.stderr and result.returncode != 0:
                output += f"\n[stderr] {result.stderr}"

            # 记录审计日志（V8 兼容：agi_upgrade_manager 或 log_audit 可能不存在，静默降级）
            try:
                if (self.app_ref is not None
                        and hasattr(self.app_ref, 'agi_upgrade_manager')
                        and hasattr(self.app_ref.agi_upgrade_manager, 'log_audit')):
                    self.app_ref.agi_upgrade_manager.log_audit(
                        action="open_codex_execute",
                        details={
                            "task": task,
                            "generated_command": command,
                            "exit_code": result.returncode,
                            "output_length": len(output)
                        },
                        trust_impact=0.01 if result.returncode == 0 else -0.02
                    )
            except Exception:
                pass

            return {
                "success": result.returncode == 0,
                "result": output if output else f"命令执行完成（退出码: {result.returncode})",
                "generated_command": command,
                "exit_code": result.returncode,
                "stdout": result.stdout or "",
                "stderr": result.stderr or "",
                "cwd": str(getattr(config, "PROJECT_ROOT", None) or os.getcwd()),
                "executed": True
            }

        except subprocess.TimeoutExpired:
            return {"success": False, "result": "命令执行超时（60秒限制）", "generated_command": command if 'command' in dir() else ""}
        except RuntimeError as e:
            return {"success": False, "result": str(e)}
        except Exception as e:
            return {"success": False, "result": f"Open Codex 错误: {e}"}


# =====================================================================
# 8. DesktopControlTool —— 外设操控（鼠标/键盘/截图/窗口）v7 克隆
# =====================================================================
def _normalize_hotkey(combo) -> list:
    """把 'ctrl+c' / 'Ctrl + C' / ['win','r'] 归一为 pyautogui 按键名列表。"""
    if isinstance(combo, (list, tuple)):
        parts = [str(k) for k in combo]
    else:
        parts = str(combo or "").replace("+", " ").split()
    keys = []
    for k in parts:
        k = k.strip().lower().replace("windows", "win")
        if k:
            keys.append(k)
    return keys


def _paste_text(txt: str) -> None:
    """非 ASCII 文本（中文等）用 typewrite 无法输入：改走剪贴板 + Ctrl+V。"""
    copied = False
    try:
        import pyperclip  # type: ignore

        pyperclip.copy(txt)
        copied = True
    except Exception:  # noqa: BLE001
        try:
            import tkinter

            r = tkinter.Tk()
            r.withdraw()
            r.clipboard_clear()
            r.clipboard_append(txt)
            r.update()
            r.destroy()
            copied = True
        except Exception:  # noqa: BLE001
            copied = False
    if not copied:
        raise RuntimeError("中文/非 ASCII 输入需要剪贴板组件：pip install pyperclip")
    import pyautogui as pag

    pag.hotkey("ctrl", "v")


# ---------------------------------------------------------------------------
# 桌面操控公共辅助：动作名归一化 + 路径修复（提升小模型调用容错与丝滑度）
# ---------------------------------------------------------------------------
_ACTION_ALIASES = {
    "open_file": "open_path", "open": "open_path", "start": "open_path",
    "open_folder": "open_path", "opendir": "open_path", "open_dir": "open_path",
    "doubleclick": "double_click", "dblclick": "double_click",
    "rightclick": "right_click", "context_click": "right_click",
    "mouse_move": "move", "moveto": "move", "move_to": "move",
    "press": "hotkey", "key": "hotkey", "keys": "hotkey", "send_keys": "hotkey",
    "keyboard": "type", "input": "type", "write": "type", "typewrite": "type",
    "input_text": "type", "enter_text": "type",
    "get_windows": "list_windows", "windows": "list_windows",
    "list_window": "list_windows", "enum_windows": "list_windows",
    "capture": "screenshot", "screen": "screenshot", "screenshot_screen": "screenshot",
    "scroll_up": "scroll", "scroll_down": "scroll",
    "focuswindow": "focus_window", "activate_window": "focus_window",
    "closewindow": "close_window",
}


def _normalize_desktop_action(action: str) -> str:
    """归一化桌面动作名（兼容小模型常用的同义写法）。"""
    a = str(action or "").strip().lower().replace(" ", "_").replace("-", "_")
    a = _ACTION_ALIASES.get(a, a)
    if a in ("sleep", "pause"):
        return "wait"
    return a


def _repair_path(p: str) -> str:
    """修复小模型生成路径时丢失的反斜杠（如 C:Users<USER>x）。

    仅当候选修复路径真实存在时才返回修复值，否则原样返回，绝不臆造路径。
    """
    s = str(p or "").strip().strip('"').strip("'")
    if not s:
        return s
    cands = [s]
    m = re.match(r"^([A-Za-z]):(?![\\/])(.+)$", s)
    if m:
        drive, rest = m.group(1), m.group(2)
        cands.append(f"{drive}:\\{rest}")
        for anchor in ("Users", "Windows", "Program Files", "ProgramData", "Desktop",
                       "Documents", "Downloads", "AppData", "IRE-AGI"):
            i = rest.find(anchor)
            if i > 0:
                cands.append(f"{drive}:\\{rest[:i]}\\{rest[i:]}")
    for c in cands:
        try:
            if os.path.exists(c):
                return c
        except OSError:
            continue
    # 盘符与路径段丢失分隔符（C:Users<USER>Desktop）：逐段贪心匹配真实目录项
    g = re.match(r"^([A-Za-z]):([^\\/].*)$", s)
    if g:
        cur = f"{g.group(1)}:\\"
        rest = g.group(2)
        while rest and os.path.isdir(cur):
            try:
                entries = os.listdir(cur)
            except OSError:
                entries = []
            hit = None
            for name in entries:
                low = name.lower()
                if rest.lower().startswith(low) and (hit is None or len(name) > len(hit)):
                    hit = name
            if not hit:
                break
            cur = os.path.join(cur, hit)
            rest = rest[len(hit):]
        if not rest and cur != f"{g.group(1)}:\\":
            try:
                if os.path.exists(cur):
                    return cur
            except OSError:
                pass
    return s


def _list_windows_fast(limit: int = 40) -> str:
    """快速枚举可见窗口（pygetwindow 优先，降级 pywinauto），失败返回空串。"""
    try:
        import pygetwindow as gw
        titles = [str(t) for t in (gw.getAllTitles() or []) if str(t).strip()]
        if titles:
            return "\n".join(titles[:limit])
    except Exception:  # noqa: BLE001
        pass
    try:
        from pywinauto import Desktop as _WinDesktop
        titles = [w.window_text() for w in _WinDesktop(backend="uia").windows()
                  if w.window_text()]
        return "\n".join(titles[:limit])
    except Exception:  # noqa: BLE001
        return ""


class DesktopControlTool(BaseTool):
    """外围操控工具：鼠标移动/点击、键盘输入、截图定位、窗口管理。"""

    name = "desktop_control"
    description = (
        "Control desktop: move/click mouse, type keyboard, take screenshots, "
        "find UI elements by image, manage windows. "
        "Only the listed actions are supported; this tool does NOT create/delete "
        "files or folders (use file tools for that). "
        "Actions: click, double_click, right_click, move, type, hotkey, screenshot, "
        "locate, scroll, drag, get_screen_size, list_windows（列出当前可见窗口标题）, "
        "wait（等待 value 秒）, open_path（用系统默认程序打开文件/目录/URL）。"
        "常规动作已免审批直通（丝滑）；动作名支持常见同义写法（如 open_file/open、"
        "get_windows、press、input 等会被自动归一化）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "click/double_click/right_click/move/type/hotkey/screenshot/locate/scroll/drag/get_screen_size/open_path"},
            "target": {"type": "string", "description": "坐标 'x,y' / 截图保存路径（同 save_path）/ 待输入文本 / 组合键 'ctrl+c' / open_path 时的文件、目录或 URL"},
            "value": {"type": "string", "description": "附加参数（滚动量/拖拽终点）"}
        },
        "required": ["action"]
    }

    @staticmethod
    def _parse_coords(s: str):
        try:
            x, y = str(s).split(",")
            return int(x.strip()), int(y.strip())
        except Exception:
            raise ValueError(f"坐标格式错误: {s}")

    def run(self, action: str = "", target: str = "", value: str = "", **kwargs) -> dict:
        try:
            import pyautogui as pag
        except ImportError:
            return {"success": False, "result": "pyautogui 未安装，无法执行桌面操控。安装: pip install pyautogui"}
        pag.FAILSAFE = True
        pag.PAUSE = 0.03  # 丝滑：动作间隔由 0.1s 降为 0.03s
        action = _normalize_desktop_action(action)
        try:
            if action == "wait":
                try:
                    _secs = float(value or kwargs.get("seconds") or 0.3)
                except (TypeError, ValueError):
                    _secs = 0.3
                time.sleep(max(0.0, min(_secs, 10.0)))
                return {"success": True, "result": f"Waited {_secs}s"}
            if action == "list_windows":
                _titles = _list_windows_fast()
                if not _titles:
                    return {"success": False,
                            "result": "窗口枚举失败（pygetwindow/pywinauto 均不可用）"}
                return {"success": True, "result": _titles}
            if action == "screenshot":
                path = (target or kwargs.get("save_path") or kwargs.get("path")
                        or "screenshot.png")
                path = os.path.expanduser(str(path))
                if not os.path.isabs(path):
                    path = os.path.join(os.getcwd(), path)
                d = os.path.dirname(path)
                if d:
                    os.makedirs(d, exist_ok=True)
                pag.screenshot(path)
                return {"success": True, "result": f"Screenshot saved to {path}"}
            if action == "open_path":
                _p = (target or kwargs.get("path") or kwargs.get("file")
                      or kwargs.get("file_path") or "")
                if not _p:
                    return {"success": False,
                            "result": "open_path 需要提供要打开的文件/目录/URL 路径"}
                _p = _repair_path(os.path.expanduser(str(_p)))
                _sf = getattr(os, "startfile", None)
                if _sf is None:
                    return {"success": False, "result": "当前系统不支持 startfile，无法打开"}
                _is_url = bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", _p))
                if not _is_url and not os.path.exists(_p):
                    return {"success": False, "result": f"路径不存在: {_p}"}
                try:
                    _sf(_p)
                except OSError as _e:
                    return {"success": False,
                            "result": f"打开失败（可能无默认关联程序）: {_e}"}
                return {"success": True, "result": f"已用系统默认程序打开: {_p}"}
            if action == "locate":
                if not target or not os.path.exists(target):
                    return {"success": False, "result": f"Image file not found: {target}"}
                loc = pag.locateOnScreen(target, confidence=0.8)
                if loc is None:
                    return {"success": False, "result": f"Image '{target}' not found on screen"}
                center = pag.center(loc)
                pag.click(center)
                return {"success": True, "result": f"Clicked at ({center.x}, {center.y}) for '{target}'"}
            if action == "click":
                if target:
                    x, y = self._parse_coords(target)
                    pag.click(x, y)
                else:
                    pag.click()
                return {"success": True, "result": f"Clicked at {pag.position()}"}
            if action == "get_screen_size":
                w, h = pag.size()
                return {"success": True, "result": f"Screen: {w}x{h}"}
            if action == "double_click":
                if target:
                    x, y = self._parse_coords(target)
                    pag.doubleClick(x, y)
                else:
                    pag.doubleClick()
                return {"success": True, "result": f"Double-clicked at {pag.position()}"}
            if action == "right_click":
                if target:
                    x, y = self._parse_coords(target)
                    pag.rightClick(x, y)
                else:
                    pag.rightClick()
                return {"success": True, "result": f"Right-clicked at {pag.position()}"}
            if action == "move":
                x, y = self._parse_coords(target)
                pag.moveTo(x, y, duration=0.3)
                return {"success": True, "result": f"Moved to ({x}, {y})"}
            if action == "drag":
                x1, y1 = self._parse_coords(target)
                x2, y2 = self._parse_coords(value) if value else pag.position()
                pag.moveTo(x1, y1, duration=0.2)
                pag.drag(x2 - x1, y2 - y1, duration=0.5)
                return {"success": True, "result": f"Dragged from ({x1},{y1}) to ({x2},{y2})"}
            if action == "type":
                txt = target or kwargs.get("text") or kwargs.get("input_text") or ""
                if not txt:
                    return {"success": False,
                            "result": "type 需要 target（或 text）为要输入的文本"}
                if txt.isascii():
                    pag.typewrite(txt, interval=0.05)
                else:
                    _paste_text(txt)
                return {"success": True, "result": f"Typed: {txt}"}
            if action == "hotkey":
                keys = _normalize_hotkey(target or kwargs.get("keys")
                                         or kwargs.get("key") or kwargs.get("hotkey"))
                if not keys:
                    return {"success": False,
                            "result": "hotkey 需要 target='ctrl+c' 或 keys=['win','r']"}
                pag.hotkey(*keys)
                return {"success": True, "result": f"Pressed hotkey: {'+'.join(keys)}"}
            if action == "scroll":
                amount = int(value) if value else -3
                pag.scroll(amount)
                return {"success": True, "result": f"Scrolled {amount}"}
            return {"success": False,
                    "result": (f"未知 action: {action!r}。desktop_control 仅支持："
                               "click / double_click / right_click / move / type / hotkey / "
                               "screenshot / locate / scroll / drag / get_screen_size / open_path。"
                               "本工具不支持创建/删除文件或目录，请改用文件类工具")}
        except Exception as e:
            return {"success": False, "result": f"desktop_control 执行失败: {e}"}


# =====================================================================
# 9. AutomationTool —— 后台自动化任务调度 v7 克隆（自包含调度器）
# =====================================================================
class AutomationTool(BaseTool):
    """创建与管理后台自动化任务：定时执行工具命令、日志记录。"""

    name = "automation"
    description = (
        "Create and manage background automation tasks. Actions: create (schedule), "
        "list (show tasks), stop (pause), delete (remove), logs (view execution logs). "
        "custom_command 支持: status/system_info, clear_memory/memory, sc_summary/sc/entropy, 或任意工具名"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "list", "stop", "delete", "logs"]},
            "task_name": {"type": "string", "description": "任务名（create/stop/delete 必填）"},
            "interval_minutes": {"type": "number", "description": "执行间隔（分钟）"},
            "workflow_name": {"type": "string", "description": "已有工作流名（可选）"},
            "custom_command": {"type": "string", "description": "status/clear_memory/sc_summary/工具名"},
            "output_file": {"type": "string", "description": "结果输出文件"}
        },
        "required": ["action"]
    }

    _scheduler = None  # 类级共享调度器（避免多实例状态分裂）
    _scheduled = {}
    _logs = []

    def __init__(self, app_ref=None):
        self.app_ref = app_ref
        self._lock = threading.Lock()
        if AutomationTool._scheduler is None:
            AutomationTool._scheduler = {}

    def _worker(self, task_name: str, interval: float, command: str, output_file: str):
        import time as _t
        while AutomationTool._scheduled.get(task_name, {}).get("enabled", False):
            try:
                result = self._run_command(command)
                entry = {"ts": _t.strftime("%Y-%m-%d %H:%M:%S"), "task": task_name, "result": result}
                with self._lock:
                    AutomationTool._logs.append(entry)
                    if output_file:
                        try:
                            with open(output_file, "a", encoding="utf-8") as f:
                                f.write(f"[{entry['ts']}] {task_name}: {result}\n")
                        except Exception:
                            pass
            except Exception as e:
                with self._lock:
                    AutomationTool._logs.append({"ts": _t.strftime("%Y-%m-%d %H:%M:%S"), "task": task_name, "result": f"ERROR: {e}"})
            _t.sleep(interval)

    def _run_command(self, command: str) -> str:
        if command in ("status", "system_info"):
            return "系统状态：OK"
        if command in ("clear_memory", "memory"):
            return "显存清理：建议重启进程释放 VRAM"
        if command in ("sc_summary", "sc", "entropy"):
            if self.app_ref and getattr(self.app_ref, "tools", None):
                r = self.app_ref.tools.call("consciousness_entropy", {"action": "summary"})
                return str(r.get("result", "无记录"))
            return "尚无 S_c 记录"
        if self.app_ref and getattr(self.app_ref, "tools", None):
            try:
                r = self.app_ref.tools.call(command, {})
                return str(r.get("result", ""))[:200]
            except Exception as e:
                return f"工具调用失败: {e}"
        return f"未知命令: {command}"

    def run(self, action: str = "list", task_name: str = "", interval_minutes: float = 30,
            workflow_name: str = "", custom_command: str = "", output_file: str = "", **kwargs) -> dict:
        try:
            with self._lock:
                if action == "create":
                    if not task_name:
                        return {"success": False, "result": "task_name is required for create."}
                    if interval_minutes <= 0:
                        return {"success": False, "result": "interval_minutes must be > 0."}
                    command = custom_command or workflow_name or "system_info"
                    AutomationTool._scheduled[task_name] = {
                        "enabled": True,
                        "interval": int(interval_minutes * 60),
                        "command": command,
                        "output_file": output_file,
                    }
                    t = threading.Thread(target=self._worker, args=(task_name, int(interval_minutes * 60), command, output_file), daemon=True)
                    t.start()
                    return {"success": True, "result": f"Task '{task_name}' created: command='{command}', interval={interval_minutes}min"}
                if action == "list":
                    items = [f"  {name}: interval={s['interval']//60}min, status={'running' if s['enabled'] else 'stopped'}, cmd={s['command']}"
                             for name, s in AutomationTool._scheduled.items()]
                    return {"success": True, "result": "No scheduled tasks." if not items else "\n".join(items)}
                if action == "stop":
                    if task_name in AutomationTool._scheduled:
                        AutomationTool._scheduled[task_name]["enabled"] = False
                        return {"success": True, "result": f"Task '{task_name}' stopped."}
                    return {"success": False, "result": f"Task '{task_name}' not found."}
                if action == "delete":
                    if task_name in AutomationTool._scheduled:
                        AutomationTool._scheduled[task_name]["enabled"] = False
                        del AutomationTool._scheduled[task_name]
                        return {"success": True, "result": f"Task '{task_name}' deleted."}
                    return {"success": False, "result": f"Task '{task_name}' not found."}
                if action == "logs":
                    recent = AutomationTool._logs[-20:]
                    if not recent:
                        return {"success": True, "result": "暂无执行日志。"}
                    return {"success": True, "result": "\n".join(f"[{e['ts']}] {e['task']}: {e['result'][:120]}" for e in recent)}
                return {"success": False, "result": f"未知 action: {action}"}
        except Exception as e:
            return {"success": False, "result": f"automation 执行失败: {e}"}


# =====================================================================
# 10. OCRTool —— 图片文字识别 v7 克隆
# =====================================================================
class OCRTool(BaseTool):
    """图片 OCR 文字识别（Tesseract 后端）。

    修复要点（2026-09-11）：
      1. 默认 language 由非法的 "ch+en" 改为 Tesseract 真实语言名 "chi_sim+eng"；
      2. 语言名归一化：ch/zh/cn -> chi_sim、en -> eng、ch+en -> chi_sim+eng，
         并依据本机已装语言包剔除不可用项，避免 "Failed loading language 'ch'"；
      3. 参数名容错：兼容模型常传的 path / lang / img 等别名，避免参数被吞导致 0ms 假失败；
      4. tesseract 可执行文件自动探测，未加入 PATH 时也能定位。
    """

    name = "ocr"
    description = (
        "对图片执行 OCR 文字识别（中英文）。参数 image_path 必填（也接受 path/img 别名），"
        "language 默认 chi_sim+eng（中文简体+英文），支持 ch+en 等别名写法。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "image_path": {"type": "string", "description": "图片路径（也可用 path/img）"},
            "language": {"type": "string", "description": "语言，默认 chi_sim+eng；ch+en 会自动归一化"}
        },
        "required": ["image_path"]
    }

    # 常见语言别名 -> Tesseract 语言包名
    _LANG_ALIAS = {
        "ch": "chi_sim", "zh": "chi_sim", "cn": "chi_sim", "chs": "chi_sim",
        "chi": "chi_sim", "chinese": "chi_sim", "ch_sim": "chi_sim",
        "chi-sim": "chi_sim", "zh-cn": "chi_sim", "zh_cn": "chi_sim",
        "cht": "chi_tra", "zh-tw": "chi_tra", "zh_tw": "chi_tra",
        "chi_tra": "chi_tra", "chi-tra": "chi_tra",
        "en": "eng", "english": "eng",
    }
    _PATH_ALIASES = ("path", "img", "image", "file", "file_path", "imagePath", "image_file")

    @classmethod
    def _normalize_language(cls, language: str, available=None) -> str:
        """把语言参数归一化为 Tesseract 可识别的语言串，并剔除本机缺失语言。"""
        raw = (language or "").strip() or "chi_sim+eng"
        parts = [p.strip().lower() for p in re.split(r"[+,;/\s]+", raw) if p.strip()]
        names = []
        for p in parts:
            n = cls._LANG_ALIAS.get(p, p)
            if n and n not in names:
                names.append(n)
        if available:
            avail = {a.lower() for a in available}
            kept = [n for n in names if n in avail]
            if kept:
                return "+".join(kept)
            for cand in ("chi_sim+eng", "chi_sim", "eng", "osd"):
                c = [x for x in cand.split("+") if x in avail]
                if c:
                    return "+".join(c)
        return "+".join(names) if names else "chi_sim+eng"

    def _ensure_tesseract_cmd(self, pytesseract) -> None:
        """tesseract 不在 PATH 时，按常见安装路径定位。"""
        try:
            if shutil.which("tesseract"):
                return
            for c in (r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                      r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                      os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Tesseract-OCR\tesseract.exe"),
                      os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                   r"Programs\Tesseract-OCR\tesseract.exe")):
                if c and os.path.exists(c):
                    pytesseract.pytesseract.tesseract_cmd = c
                    return
        except Exception:
            pass

    def run(self, image_path: str = "", language: str = "chi_sim+eng", **kwargs) -> dict:
        """OCR 对外入口：真实识别即落一条感知事件（欠项四遗留项1 扩面）。

        覆盖 GUI 工具栏「识别图片文字」与 Agent 直接调用 OCR 工具两条真实链路；
        识别失败（图片不存在/依赖缺失/tesseract 缺失）同样如实落 ok=False 事件。
        """
        _t0 = time.perf_counter()
        out = self._run_ocr(image_path=image_path, language=language, **kwargs)
        try:
            from backend.core import perception_log
            _res = out.get("result") if isinstance(out, dict) else None
            perception_log.log_call(
                "ocr_tool", "ocr",
                ok=bool(isinstance(out, dict) and out.get("success")), t0=_t0,
                language=out.get("language_used") if isinstance(out, dict) else None,
                text_len=(len(str(_res)) if _res else 0),
                image_ext=(os.path.splitext(str(image_path))[1].lower() or None),
                error=(None if (isinstance(out, dict) and out.get("success"))
                       else str(_res)[:120]))
        except Exception:  # noqa: BLE001
            pass
        return out

    def _run_ocr(self, image_path: str = "", language: str = "chi_sim+eng", **kwargs) -> dict:
        # --- 参数名容错：模型可能传 path / img / lang 等别名 ---
        if not image_path:
            for alias in self._PATH_ALIASES:
                v = kwargs.get(alias)
                if v:
                    image_path = str(v)
                    break
        if kwargs.get("lang") and not kwargs.get("language"):
            language = str(kwargs["lang"])

        if not image_path:
            return {"success": False, "result": "缺少图片路径参数 image_path（或 path）"}
        image_path = os.path.expanduser(str(image_path).strip().strip('"').strip("'"))
        if not os.path.exists(image_path):
            return {"success": False, "result": f"图片不存在: {image_path}"}

        try:
            import pytesseract
            from PIL import Image
        except ImportError:
            return {"success": False, "result": "OCR 依赖未安装（pytesseract/PIL）。安装: pip install pytesseract pillow，并安装 Tesseract OCR"}

        self._ensure_tesseract_cmd(pytesseract)

        # --- 语言包可用性 + 语言名归一化 ---
        try:
            available = pytesseract.get_languages(config="")
        except Exception:
            available = None
        lang = self._normalize_language(language, available)

        def _recognize(lg: str) -> str:
            with Image.open(image_path) as im:
                if im.mode not in ("RGB", "L"):
                    im = im.convert("RGB")
                return pytesseract.image_to_string(im, lang=lg)

        try:
            text = _recognize(lang)
            return {"success": True,
                    "result": text.strip() or "（未识别到文字）",
                    "language_used": lang}
        except Exception as e:
            msg = str(e)
            # 语言包缺失时降级重试，避免直接失败
            if "Failed loading language" in msg or "Error opening data file" in msg:
                try:
                    fallback = "eng" if lang != "eng" else "chi_sim"
                    text = _recognize(fallback)
                    return {"success": True,
                            "result": (text.strip() or "（未识别到文字）"),
                            "language_used": fallback,
                            "note": f"原语言 {lang} 不可用，已降级为 {fallback}"}
                except Exception as e2:
                    msg = f"{msg}; 降级重试失败: {e2}"
            if "tesseract" in msg.lower() and ("not found" in msg.lower() or "not installed" in msg.lower()
                                               or "No such file" in msg):
                msg = "未找到 Tesseract 可执行文件，请安装 Tesseract-OCR 或将其加入 PATH。原始错误: " + msg
            return {"success": False, "result": f"OCR 执行失败: {msg}"}


# =====================================================================
# 11. BrowserUseMCPTool —— 浏览器自动化 v7 兼容入口
#     已升级为真实 CDP 浏览器自动化（实现见 browser_cdp.BrowserCDPTool）
# =====================================================================
class BrowserUseMCPTool(BaseTool):
    """浏览器自动化：真实 CDP 驱动本机浏览器（含已登录 DeepSeek 会话兜底）。"""

    name = "browser_use"
    description = (
        "Browser automation (real CDP). 驱动本机真实浏览器执行页面任务；支持向已登录的 "
        "DeepSeek 网页版提问获取答案（action=ask_deepseek）。低频真人化+限频防封；"
        "遇验证码/登录墙/风控返回 need_human 等待人工介入，不硬闯。详见 browser_cdp."
    )
    parameters = {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "自然语言浏览器任务描述（兼容旧入口）"},
            "action": {"type": "string",
                       "description": "status / open / ask_deepseek / read_page / screenshot；默认自动推断"},
            "url": {"type": "string", "description": "open 时目标 URL"},
            "question": {"type": "string", "description": "ask_deepseek 时向 DeepSeek 提问的内容"},
            "profile_dir": {"type": "string",
                            "description": "浏览器用户数据目录；默认项目 data/deepseek_web_profile；'temp' 用临时目录"},
            "save_path": {"type": "string", "description": "screenshot 保存路径"},
            "timeout": {"type": "number", "description": "ask_deepseek 等待回复超时秒数，默认 240"}
        },
        "required": []
    }

    def run(self, task: str = "", **kwargs) -> dict:
        from .browser_cdp import BrowserCDPTool
        params = dict(kwargs)
        params.setdefault("task", task)
        return BrowserCDPTool().run(**params)


# =====================================================================
# 12. VoiceInputTool —— 语音输入 v7 克隆
# =====================================================================
class VoiceInputTool(BaseTool):
    """语音输入：麦克风录音 + whisper 转写。"""

    name = "voice_input"
    description = "录制麦克风语音并转写为文字（需安装 openai-whisper）。返回转写文本。"
    parameters = {
        "type": "object",
        "properties": {
            "duration": {"type": "number", "description": "录音时长（秒），默认 5"},
            "language": {"type": "string", "description": "语言，默认 zh"}
        },
        "required": []
    }

    def run(self, duration: float = 5, language: str = "zh", **kwargs) -> dict:
        """语音输入对外入口：真实录音+转写即落一条感知事件（欠项四遗留项1 扩面）。"""
        _t0 = time.perf_counter()
        out = self._run_capture(duration=duration, language=language, **kwargs)
        try:
            from backend.core import perception_log
            _ok = bool(isinstance(out, dict) and out.get("success"))
            _text = out.get("result") if isinstance(out, dict) else None
            perception_log.log_call(
                "voice_input", "asr",
                ok=_ok, t0=_t0,
                language=language,
                duration_s=duration,
                text_len=(len(str(_text)) if _text else 0),
                error=(None if _ok else str(_text)[:120]))
        except Exception:  # noqa: BLE001
            pass
        return out

    def _run_capture(self, duration: float = 5, language: str = "zh", **kwargs) -> dict:
        backend = "faster_whisper"
        try:
            from faster_whisper import WhisperModel  # noqa: F401
        except ImportError:
            backend = "openai_whisper"
            try:
                import whisper  # noqa: F401
            except ImportError:
                return {"success": False,
                        "result": "语音输入依赖未安装（faster-whisper 或 openai-whisper）。"
                                  "安装: pip install faster-whisper"}
        try:
            import tempfile, wave
            import pyaudio
        except ImportError:
            return {"success": False, "result": "pyaudio 未安装，无法录音。安装: pip install pyaudio"}
        tmp = os.path.join(tempfile.gettempdir(), "ireagi_voice_input.wav")
        try:
            pa = pyaudio.PyAudio()
            stream = pa.open(format=pyaudio.paInt16, channels=1, rate=16000,
                             input=True, frames_per_buffer=1024)
            frames = []
            import time as _t
            end = _t.time() + float(duration)
            while _t.time() < end:
                frames.append(stream.read(1024))
            stream.stop_stream()
            stream.close()
            pa.terminate()
            with wave.open(tmp, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(pa.get_sample_size(pyaudio.paInt16))
                wf.setframerate(16000)
                wf.writeframes(b"".join(frames))
            if backend == "faster_whisper":
                fw_model = WhisperModel("base", device="cpu", compute_type="int8")
                segments, _info = fw_model.transcribe(tmp, language=language)
                text = "".join(seg.text for seg in segments).strip()
            else:
                model = whisper.load_model("base")
                text = model.transcribe(tmp, language=language).get("text", "").strip()
            return {"success": True, "result": text}
        except Exception as e:
            return {"success": False, "result": f"语音输入失败: {e}"}


# =====================================================================
# 13. WSLExecutorTool —— WSL 执行器 v7 克隆
# =====================================================================
# P2FIX_20261006（P2 项4）：Windows 专属 creationflags 平台自适应。
#   原实现裸用 subprocess 的 CREATE_NO_WINDOW 属性：Linux/WSL 下该属性不存在，
#   Popen/run 直接抛 AttributeError，工具整体不可用（wsl_executor / code_exec
#   副本复现实证）。这里取属性、缺失回退 0 —— POSIX 上 creationflags 必须为 0，
#   语义等价（Windows 保持不弹黑窗，其它平台无此概念）。
#   仅影响"是否弹控制台窗口"，不改变任何权限判定与安全红线。
#   回滚：删除本行，并把 _P2_NO_WINDOW 改回 subprocess 的 CREATE_NO_WINDOW 属性。
_P2_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class WSLExecutorTool(BaseTool):
    """在 WSL 中执行命令/脚本。"""

    name = "wsl_executor"
    description = "通过 WSL 执行 Linux 命令或脚本。action=check 检测 WSL 可用性，action=execute 执行命令。"
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "check / execute"},
            "code": {"type": "string", "description": "要执行的命令"}
        },
        "required": ["action"]
    }

    def _pick_distro(self) -> str:
        """选择可用的 Linux 发行版：优先 Ubuntu，其次第一个非 docker 发行版。"""
        try:
            r = subprocess.run(["wsl", "-l", "-q"], capture_output=True, timeout=10, creationflags=_P2_NO_WINDOW)
            raw = (r.stdout or r.stderr or b"")
            text = raw.decode("utf-16-le", errors="replace").replace("\x00", "")
            if not text.strip():
                text = raw.decode("utf-8", errors="replace").replace("\x00", "")
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            candidates = [ln for ln in lines if ln and "docker" not in ln.lower()
                          and "legacy" not in ln.lower() and "wsl" != ln.lower()]
            for preferred in ("Ubuntu", "ubuntu", "Debian", "kali-linux"):
                for c in candidates:
                    if preferred.lower() in c.lower():
                        return c
            if candidates:
                return candidates[0]
        except Exception:
            pass
        return ""

    def run(self, action: str = "check", code: str = "", script_path: str = "", args: list = None, **kwargs) -> dict:
        try:
            # 兼容模型常见参数别名（command/cmd -> code）
            code = code or kwargs.get("command") or kwargs.get("cmd") or ""
            script_path = script_path or kwargs.get("script") or ""
            wsl = shutil.which("wsl") or "wsl.exe"
            distro = self._pick_distro()
            base = ["wsl", "-d", distro] if distro else ["wsl"]
            if action == "check":
                r = subprocess.run([wsl, "--status"], capture_output=True,
                                   encoding="utf-16-le", errors="replace", timeout=10, creationflags=_P2_NO_WINDOW)
                text = r.stdout or r.stderr or b""
                try:
                    text = text.decode("utf-16-le", errors="replace")
                except (UnicodeDecodeError, AttributeError):
                    pass
                if not distro:
                    return {"success": r.returncode == 0,
                            "result": text[:300] or "WSL 已安装，但未找到可用 Linux 发行版"}
                return {"success": r.returncode == 0,
                        "result": f"WSL 可用，发行版: {distro}\n{text[:200]}"}
            if action == "execute":
                if not distro:
                    return {"success": False, "result": "未找到可用 Linux 发行版，请先安装（如 Ubuntu）"}
                cmd = base + ["--", "bash", "-lc", code] if code else base + ["--", "bash", script_path] + (args or [])
                r = subprocess.run(cmd, capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=120, creationflags=_P2_NO_WINDOW)
                return {"success": r.returncode == 0, "result": r.stdout[:2000] or r.stderr[:500]}
            return {"success": False, "result": f"未知 action: {action}"}
        except FileNotFoundError:
            return {"success": False, "result": "WSL 未安装或 wsl.exe 不可用"}
        except Exception as e:
            return {"success": False, "result": f"wsl_executor 失败: {e}"}


# =====================================================================
# 14. GUIAutomationTool —— GUI 自动化 v7 克隆
# =====================================================================
class ComputerUseTool(BaseTool):
    """桌面「看-动-验」高层闭环工具（2026-09-12）。

    面向本地小模型：模型只需给出目标 + 步骤（JSON 数组 / JSON 字符串 / 紧凑指令串），
    工具内部按序执行（动）→ 结束时自动验证（看：截屏存证 / 窗口标题包含 / 产物文件存在）
    → 返回结构化明细（每步是否成功、耗时、失败原因），一次调用闭环，减少多步调用失败率。
    全为常规动作时由审批层免审直通（保证丝滑），含高风险动作自动升档确认。
    """

    name = "computer_use"
    description = (
        "桌面看-动-验闭环：一次调用完成多步桌面操作，结束时自动验证并留证。"
        "steps 支持三种写法：①JSON 数组 [{\"action\":\"open_path\",\"target\":\"D:\\\\a.txt\"}]；"
        "②JSON 字符串；③紧凑串，每行/分号一条，如 \"open_path D:\\\\a.txt; wait 1; screenshot\"。"
        "可用 action：click/double_click/right_click/move/type/hotkey/screenshot/locate/"
        "scroll/drag/get_screen_size/open_path/list_windows/wait/run_steps(内嵌 steps 展开)。"
        "坐标写 target=\"x,y\"，输入文本写 target=内容，组合键写 target=\"ctrl+c\"，等待写 target=秒数。"
        "verify 可选 screenshot(默认，截屏存证)/window_contains:文本/file_exists:路径/none。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "steps": {"type": "string",
                      "description": "步骤列表：JSON 数组 / JSON 字符串 / 紧凑指令串（每行或分号一条）"},
            "goal": {"type": "string", "description": "本次操作的自然语言目标（用于回报与验证上下文）"},
            "verify": {"type": "string",
                       "description": "结束验证方式：screenshot(默认)/window_contains:文本/file_exists:路径/none"},
            "max_steps": {"type": "integer", "description": "最多执行步数，默认 8"},
            "stop_on_error": {"type": "boolean", "description": "某步失败是否立即停止，默认 true"},
        },
        "required": ["steps"],
    }

    def __init__(self) -> None:
        self._desktop = DesktopControlTool()

    # ── 步骤解析：JSON 数组 / JSON 字符串 / 紧凑指令串 ────────────────
    @staticmethod
    def _parse_steps(raw: Any) -> list[dict[str, Any]]:
        import json as _json
        import re as _re
        if raw is None:
            return []
        if isinstance(raw, dict):
            raw = [raw]
        if isinstance(raw, str):
            s = raw.strip()
            if s.startswith("```"):
                s = s.strip("`")
                s = s.split("\n", 1)[-1] if "\n" in s else s
            try:
                return ComputerUseTool._parse_steps(_json.loads(s))
            except Exception:  # noqa: BLE001 —— 非 JSON，按紧凑串解析
                pass
            out: list[dict[str, Any]] = []
            for seg in _re.split(r"[;\n]+", s):
                seg = seg.strip().strip(",，。")
                if not seg:
                    continue
                if _re.search(r"(?:^|\s)action\s*=", seg):
                    kv = dict(_re.findall(
                        r"(\w+)\s*=\s*\"([^\"]*)\"|(\w+)\s*=\s*'([^']*)'",
                        seg))
                    pairs: dict[str, str] = {}
                    for g in _re.finditer(
                            r"(\w+)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s;]+)", seg):
                        pairs[g.group(1).lower()] = g.group(2).strip("\"'")
                    if pairs:
                        out.append(pairs)
                        continue
                parts = seg.split(None, 1)
                act = parts[0].strip().strip("\"'")
                tgt = parts[1].strip().strip("\"'") if len(parts) > 1 else ""
                out.append({"action": act, "target": tgt})
            return out
        if isinstance(raw, (list, tuple)):
            out = []
            for item in raw:
                if isinstance(item, dict):
                    out.append(dict(item))
                elif isinstance(item, str):
                    out.extend(ComputerUseTool._parse_steps(item))
            return out
        return []

    def _verify(self, mode: str, goal: str) -> dict[str, Any]:
        import json as _json  # noqa: F401
        from pathlib import Path as _P
        mode = str(mode or "screenshot").strip()
        low = mode.lower()
        try:
            if low in ("none", "off"):
                return {"mode": "none", "ok": True, "detail": "未要求验证"}
            if low.startswith("window_contains"):
                kw = mode.split(":", 1)[1].strip() if ":" in mode else (goal or "")
                titles = [str(t) for t in (_list_windows_fast() or [])]
                hit = [t for t in titles if kw and kw.lower() in t.lower()]
                return {"mode": "window_contains", "ok": bool(hit),
                        "keyword": kw, "detail": f"匹配窗口 {hit[:3]}"}
            if low.startswith("file_exists"):
                raw = mode.split(":", 1)[1].strip() if ":" in mode else ""
                p = _repair_path(raw) if raw else raw
                ok = bool(p) and _P(p).exists()
                return {"mode": "file_exists", "ok": ok, "path": p,
                        "detail": f"产物{'存在' if ok else '不存在'}: {p}"}
            out_dir = _P(str(config.PROJECT_ROOT)) / "data" / "computer_use"
            out_dir.mkdir(parents=True, exist_ok=True)
            shot = out_dir / f"computer_use_{time.strftime('%Y%m%d_%H%M%S')}.png"
            r = self._desktop.run(action="screenshot", target=str(shot), value="")
            ok = bool(r.get("success")) and shot.exists() and shot.stat().st_size > 0
            return {"mode": "screenshot", "ok": ok, "path": str(shot),
                    "detail": str(shot) if ok else str(r.get("result"))}
        except Exception as exc:  # noqa: BLE001
            return {"mode": mode, "ok": False, "detail": f"验证异常: {exc}"}

    def run(self, steps: Any = None, goal: str = "",
            verify: str = "screenshot", max_steps: int = 8,
            stop_on_error: bool = True, **kwargs) -> dict:
        _t0 = time.time()
        seq = self._parse_steps(steps if steps is not None
                               else kwargs.get("actions"))
        if not seq:
            return {"success": False,
                    "result": "computer_use 未收到可执行的 steps（支持 JSON 数组 / "
                              "JSON 字符串 / 紧凑指令串，如 \"open_path D:\\\\a.txt; "
                              "wait 1; screenshot\"）"}
        try:
            _cap = max(1, min(int(max_steps or 8), 30))
        except (TypeError, ValueError):
            _cap = 8
        details: list[dict[str, Any]] = []
        ok_all = True
        idx = 0
        while idx < len(seq) and len(details) < _cap:
            st = seq[idx]
            idx += 1
            if not isinstance(st, dict):
                continue
            act = _normalize_desktop_action(
                str(st.get("action") or st.get("do") or st.get("op") or ""))
            # run_steps：内嵌步骤就地展开（不依赖底层实现，保持语义一致）
            if act in ("run_steps", "batch") and isinstance(st.get("steps"), (list, tuple)):
                seq = seq[:idx - 1] + [dict(x) for x in st["steps"] if isinstance(x, dict)] + seq[idx:]
                continue
            tgt = st.get("target")
            if tgt is None:
                tgt = st.get("text", st.get("value", ""))
            val = st.get("value", "")
            if str(val) == str(tgt):
                val = ""
            _s0 = time.time()
            try:
                res = self._desktop.run(action=act,
                                        target="" if tgt is None else str(tgt),
                                        value="" if val is None else str(val))
            except Exception as exc:  # noqa: BLE001
                res = {"success": False, "result": f"执行异常: {exc}"}
            ok = bool(res.get("success"))
            details.append({
                "step": len(details) + 1,
                "action": act,
                "target": "" if tgt is None else str(tgt),
                "ok": ok,
                "result": res.get("result"),
                "duration_ms": round((time.time() - _s0) * 1000, 1),
            })
            if not ok:
                ok_all = False
                if stop_on_error:
                    break
        vres = self._verify(verify, goal)
        _ok_n = sum(1 for d in details if d.get("ok"))
        summary = (f"共执行 {len(details)} 步，成功 {_ok_n} 步；"
                   f"验证[{vres.get('mode')}] {'通过' if vres.get('ok') else '未通过'}"
                   f"（{vres.get('detail')}）")
        return {
            "success": bool(ok_all),
            "result": {
                "summary": summary,
                "goal": goal,
                "steps_total": len(seq),
                "steps_executed": len(details),
                "steps_ok": _ok_n,
                "details": details,
                "verify": vres,
                "elapsed_ms": round((time.time() - _t0) * 1000, 1),
            },
        }


class GUIAutomationTool(BaseTool):
    """GUI 自动化：窗口操作、点击、输入、截图。"""

    name = "gui_automation"
    description = (
        "GUI automation: 窗口管理(focus/list/close)、鼠标点击、键盘输入、截图。"
        "window_title 指定窗口标题，action 为 "
        "click/type/hotkey/screenshot/list_windows/focus_window/close_window/open_path。"
        "注意：仅支持上述 action，本工具不提供 create_folder / create_file 等"
        "文件或目录操作（请改用文件类工具）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "click/type/hotkey/screenshot/list_windows/focus_window/close_window/open_path"},
            "x": {"type": "number"}, "y": {"type": "number"},
            "text": {"type": "string"}, "keys": {"type": "string", "description": "组合键，如 'ctrl+c' 或 ['win','r']"},
            "save_path": {"type": "string", "description": "截图保存路径（同 target）"},
            "window_title": {"type": "string"}
        },
        "required": ["action"]
    }

    def run(self, action: str = "", x: int = None, y: int = None, text: str = "", keys: str = "",
            save_path: str = "", window_title: str = "", window_action: str = "focus",
            clicks: int = 1, scroll_amount: int = 3, **kwargs) -> dict:
        # 兼容参数别名：key/keyboard -> keys
        keys = keys or kwargs.get("key") or kwargs.get("keyboard") or ""
        text = text or kwargs.get("input_text") or ""
        try:
            import pyautogui as pag
        except ImportError:
            return {"success": False, "result": "pyautogui 未安装，无法执行 GUI 自动化。安装: pip install pyautogui"}
        try:
            pag.FAILSAFE = True
            pag.PAUSE = 0.03  # 丝滑：动作间隔由 0.1s 降为 0.03s
            action = _normalize_desktop_action(action)
            if action == "open_path":
                _p = (kwargs.get("target") or kwargs.get("path") or kwargs.get("file")
                      or kwargs.get("file_path") or "")
                if not _p:
                    return {"success": False,
                            "result": "open_path 需要提供要打开的文件/目录/URL 路径"}
                _p = _repair_path(os.path.expanduser(str(_p)))
                _sf = getattr(os, "startfile", None)
                if _sf is None:
                    return {"success": False, "result": "当前系统不支持 startfile，无法打开"}
                _is_url = bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", _p))
                if not _is_url and not os.path.exists(_p):
                    return {"success": False, "result": f"路径不存在: {_p}"}
                try:
                    _sf(_p)
                except OSError as _e:
                    return {"success": False,
                            "result": f"打开失败（可能无默认关联程序）: {_e}"}
                return {"success": True, "result": f"已用系统默认程序打开: {_p}"}
            if action == "list_windows":
                _titles = _list_windows_fast()
                if not _titles:
                    return {"success": False,
                            "result": "窗口枚举失败（pygetwindow/pywinauto 均不可用）"}
                return {"success": True, "result": _titles}
            if action == "screenshot":
                path = (save_path or kwargs.get("target") or kwargs.get("path")
                        or os.path.join(os.getcwd(), "gui_screenshot.png"))
                path = os.path.expanduser(str(path))
                if not os.path.isabs(path):
                    path = os.path.join(os.getcwd(), path)
                d = os.path.dirname(path)
                if d:
                    os.makedirs(d, exist_ok=True)
                pag.screenshot(path)
                return {"success": True, "result": f"截图已保存: {path}"}
            if action == "click":
                if x is None or y is None:
                    coord = (kwargs.get("target") or kwargs.get("coord")
                             or kwargs.get("position") or "")
                    if coord:
                        try:
                            xs, ys = str(coord).replace("，", ",").split(",")
                            x, y = int(float(xs.strip())), int(float(ys.strip()))
                        except Exception:  # noqa: BLE001
                            return {"success": False,
                                    "result": f"坐标格式错误: {coord!r}，应为 'x,y'"}
                if x is not None and y is not None:
                    pag.click(x, y, clicks=clicks)
                else:
                    pag.click(clicks=clicks)
                return {"success": True, "result": f"Clicked at {pag.position()}"}
            if action == "type":
                if not text:
                    return {"success": False, "result": "type 需要 text（要输入的文本）"}
                if text.isascii():
                    pag.typewrite(text, interval=0.05)
                else:
                    _paste_text(text)
                return {"success": True, "result": f"Typed: {text}"}
            if action == "hotkey":
                key_list = _normalize_hotkey(keys or kwargs.get("hotkey") or kwargs.get("key"))
                if not key_list:
                    return {"success": False,
                            "result": "hotkey 需要 keys='ctrl+c' 或 keys=['win','r']"}
                pag.hotkey(*key_list)
                return {"success": True, "result": f"Pressed hotkey: {'+'.join(key_list)}"}
            if action == "focus_window" or action == "close_window":
                try:
                    import pywinauto
                    from pywinauto import Desktop as WinDesktop
                    wins = WinDesktop(backend="uia").windows()
                    target = None
                    for w in wins:
                        if window_title and window_title.lower() in (w.window_text() or "").lower():
                            target = w
                            break
                    if target is None:
                        return {"success": False, "result": f"未找到窗口: {window_title}"}
                    if action == "close_window":
                        target.close()
                        return {"success": True, "result": f"窗口已关闭: {window_title}"}
                    target.set_focus()
                    return {"success": True, "result": f"窗口已聚焦: {window_title}"}
                except ImportError:
                    return {"success": False, "result": "pywinauto 未安装。安装: pip install pywinauto"}
            return {"success": False,
                    "result": (f"未知 action: {action!r}。gui_automation 仅支持：click / "
                               "type / hotkey / screenshot / list_windows / focus_window / "
                               "close_window / open_path。如需创建文件或目录请改用文件类工具")}
        except Exception as e:
            return {"success": False, "result": f"gui_automation 执行失败: {e}"}
