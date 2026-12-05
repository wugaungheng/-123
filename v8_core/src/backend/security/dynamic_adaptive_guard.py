# -*- coding: utf-8 -*-
"""动态自御系统（V8 整合升级 阶段9）。

DynamicAdaptiveGuard：完整性守卫的增强层，不改动 IntegrityGuard 既有行为，
在 A/B 类受保护文件之上提供四步动态自御链路：
  detect   感知问题（基线签名 vs 当前文件真实哈希对比 + py_compile 语法检查）
  analyze  分析原因（变更类型 / 是否已登记 admin_allow / 语法是否可编译）
  suggest  提出修复方案（rollback 还原基线 / rebaseline 吸收为基线 / ignore）
  confirm  等待确认后应用（真实执行还原或吸收，并写 immune/integrity_guard.log）

约束：只新增不删除；不改变 IntegrityGuard 行为；基线快照目录只做快照副本，
rebaseline 仅把当前版本同步为基线，不修改任何受保护源码本身。
"""
from __future__ import annotations

import hashlib

import logging
import shutil


from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["DynamicAdaptiveGuard"]

logger = logging.getLogger(__name__)

_BASELINE_REL = "immune/integrity_baseline"
_LOG_REL = "immune/integrity_guard.log"


def _file_sig(path: Path):
    """与 IntegrityGuard 一致的签名：(size, mtime_ns, sha1hex16)。"""
    try:
        if not path.is_file():
            return None
        st = path.stat()
        h = hashlib.sha1()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return (st.st_size, st.st_mtime_ns, h.hexdigest()[:16])
    except Exception:  # noqa: BLE001
        return None


def _read_guard_log(root: Path, tail: int = 200) -> List[str]:
    try:
        p = root / _LOG_REL
        if not p.is_file():
            return []
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.readlines()[-tail:]
    except Exception:  # noqa: BLE001
        return []


class DynamicAdaptiveGuard:
    """动态自适应守卫：感知 → 分析 → 建议 → 确认应用 四步闭环。"""

    def __init__(
        self,
        project_root: Optional[str] = None,
        baseline_dir: Optional[str] = None,
        verbose: bool = True,
    ) -> None:
        self.root = Path(project_root or _default_root())
        self.baseline_dir = Path(baseline_dir) if baseline_dir else \
            self.root / _BASELINE_REL
        self.verbose = verbose
        self._last: Dict[str, Any] = {}

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[DynamicAdaptiveGuard] {msg}")

    # ------------------------------------------------------------------
    # 1. detect：感知问题
    # ------------------------------------------------------------------
    def detect(self, rel: str) -> Dict[str, Any]:
        """对比基线快照与当前文件（真实签名），并做 py_compile 语法检查。"""
        rel = rel.replace("\\", "/").lstrip("/")
        cur = self.root / rel
        back = self.baseline_dir / rel
        cur_sig = _file_sig(cur)
        base_sig = _file_sig(back)
        issue: Dict[str, Any] = {"rel": rel}
        if cur_sig is None and base_sig is None:
            issue["kind"] = "not_found"
            issue["detail"] = "文件与基线均不存在（无法感知）"
        elif cur_sig is None:
            issue["kind"] = "missing"
            issue["detail"] = "当前文件缺失，基线仍保留副本"
        elif base_sig is None:
            issue["kind"] = "added"
            issue["detail"] = "新增文件，未登记在完整性基线内"
        elif cur_sig == base_sig:
            issue["kind"] = "ok"
            issue["detail"] = "与基线一致，无变化"
        else:
            issue["kind"] = "modified"
            issue["detail"] = (
                f"文件已变化：基线 {base_sig[0]}B/{base_sig[2]} "
                f"→ 当前 {cur_sig[0]}B/{cur_sig[2]}")
        # 语法检查（对 py 文件真实编译探测）
        syntax_ok: Optional[bool] = None
        if rel.endswith(".py") and cur.is_file():
            try:
                compile(cur.read_bytes(), str(cur), "exec")
                syntax_ok = True
            except SyntaxError as exc:
                syntax_ok = False
                issue["syntax_error"] = f"{exc.msg} @ line {exc.lineno}"
        issue["syntax_ok"] = syntax_ok
        return issue

    # ------------------------------------------------------------------
    # 2. analyze：分析原因
    # ------------------------------------------------------------------
    def analyze(self, issue: Dict[str, Any]) -> Dict[str, Any]:
        """分析问题原因：变更类型 / 吸收状态 / 语法状态。"""
        kind = issue.get("kind", "unknown")
        causes: List[str] = []
        if kind == "modified":
            log = _read_guard_log(self.root)
            absorbed = any(
                "admin_allow" in ln and issue.get("rel") in ln
                for ln in log
            )
            if absorbed:
                causes.append("已有 admin_allow 吸收记录（变更已登记为基线）")
                cause = "already_absorbed"
            else:
                causes.append("未发现 admin_allow 吸收记录，疑似外部嵌入或未经登记改动")
                cause = "unabsorbed_change"
        elif kind == "added":
            causes.append("新文件未被完整性基线覆盖（新增文件默认视为外部注入特征）")
            cause = "unregistered_new_file"
        elif kind == "missing":
            causes.append("受保护文件被删除或移动，存在完整性命中丢失风险")
            cause = "protected_file_missing"
        elif kind == "ok":
            causes.append("文件与基线一致，无需处理")
            cause = "no_issue"
        else:
            causes.append("无法定位文件，交完整性看门狗按基线还原")
            cause = "unresolved_path"
        if issue.get("syntax_ok") is False:
            causes.append(f"语法编译失败：{issue.get('syntax_error')}")
            cause = "syntax_break" if cause == "unabsorbed_change" else cause
        return {
            "rel": issue.get("rel"),
            "kind": kind,
            "cause": cause,
            "causes": causes,
            "risk": "high" if kind in ("modified", "missing") else "low",
        }

    # ------------------------------------------------------------------
    # 3. suggest：提出修复方案
    # ------------------------------------------------------------------
    def suggest(self, issue: Dict[str, Any], analysis: Dict[str, Any]) -> Dict[str, Any]:
        """依据分析结果提出可执行修复方案（候选列表）。"""
        rel = issue.get("rel", "")
        kind = issue.get("kind", "")
        suggestions: List[Dict[str, Any]] = []
        if kind in ("modified",):
            if issue.get("syntax_ok") is False:
                suggestions.append({
                    "action": "rollback",
                    "desc": "语法损坏：从基线还原上一版，避免坏代码进入运行链",
                    "safe": True,
                })
            else:
                suggestions.append({
                    "action": "rebaseline",
                    "desc": "语法通过：若为有意改动，吸收当前版本为新基线（admin_allow）",
                    "safe": True,
                })
                suggestions.append({
                    "action": "rollback",
                    "desc": "还原为基线版本（丢弃当前改动）",
                    "safe": True,
                })
        elif kind == "added":
            suggestions.append({
                "action": "rebaseline",
                "desc": "新增文件：登记入基线快照（吸收为受保护状态）",
                "safe": True,
            })
        elif kind == "missing":
            suggestions.append({
                "action": "rollback",
                "desc": "从基线快照还原缺失文件",
                "safe": True,
            })
        elif kind == "ok":
            suggestions.append({
                "action": "ignore",
                "desc": "无问题，无需操作",
                "safe": True,
            })
        else:
            suggestions.append({
                "action": "ignore",
                "desc": "无法自动处置，交动态裁决兜底",
                "safe": True,
            })
        return {
            "rel": rel,
            "analysis": analysis,
            "suggestions": suggestions,
            "default": suggestions[0]["action"] if suggestions else "ignore",
        }

    # ------------------------------------------------------------------
    # 4. confirm / apply：等待确认后应用
    # ------------------------------------------------------------------
    def confirm(self, suggestion: Dict[str, Any], decision: str) -> Dict[str, Any]:
        """等待确认（此处为同步决策点），并按决策真实应用方案。

        :param decision: rollback / rebaseline / ignore
        """
        rel = suggestion.get("rel", "")
        choices = {s["action"] for s in suggestion.get("suggestions", [])}
        if decision not in choices:
            return {"ok": False, "rel": rel, "decision": decision,
                    "error": f"决策 {decision} 不在候选内 {choices}"}
        cur = self.root / rel
        back = self.baseline_dir / rel
        if decision == "rollback":
            if not back.is_file():
                return {"ok": False, "rel": rel, "decision": decision,
                        "error": "基线无副本，无法还原"}
            cur.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(back, cur)
            self._append_log(
                f"dynamic_adaptive_guard rollback: {rel} 已从基线还原")
            return {"ok": True, "rel": rel, "decision": decision,
                    "detail": "已从基线快照还原"}
        if decision == "rebaseline":
            if not cur.is_file():
                return {"ok": False, "rel": rel, "decision": decision,
                        "error": "当前文件不存在，无法吸收为基线"}
            back.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cur, back)
            self._append_log(
                f"dynamic_adaptive_guard rebaseline: {rel} 已吸收为新基线")
            return {"ok": True, "rel": rel, "decision": decision,
                    "detail": "已吸收当前版本为新基线"}
        # ignore
        return {"ok": True, "rel": rel, "decision": "ignore",
                "detail": "按确认保留现状，不做改动"}

    def _append_log(self, msg: str) -> None:
        try:
            p = self.root / _LOG_REL
            p.parent.mkdir(parents=True, exist_ok=True)
            import datetime
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(p, "a", encoding="utf-8") as f:
                f.write(f"{ts} {msg}\n")
        except Exception as exc:  # noqa: BLE001
            logger.warning("DynamicAdaptiveGuard 写日志失败: %s", exc)

    # ------------------------------------------------------------------
    # protect：四步一键链路
    # ------------------------------------------------------------------
    def protect(
        self,
        rel: str,
        decision: Optional[str] = None,
    ) -> Dict[str, Any]:
        """动态保护：detect → analyze → suggest → confirm。

        :param rel:      项目内相对路径（如 backend/memory/unified_memory.py）
        :param decision: 若给定则直接 confirm 应用；缺省时返回建议等待确认
        """
        issue = self.detect(rel)
        analysis = self.analyze(issue)
        suggestion = self.suggest(issue, analysis)
        applied = None
        if decision:
            applied = self.confirm(suggestion, decision)
        self._last = {
            "issue": issue, "analysis": analysis,
            "suggestion": suggestion, "applied": applied,
        }
        return self._last


def _default_root() -> Path:
    """项目根推断：本文件位于 backend/security/ 下，向上两级。"""
    return Path(__file__).resolve().parent.parent.parent
