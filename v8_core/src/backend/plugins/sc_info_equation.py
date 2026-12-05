"""信息方程插件（方案B 内置样例；默认关闭，支持 CLI/手动先验启用）。

职责（全部只读）：
  1. 在 `epoch_end` 上读一次"信息方程真实运行态"并做一致性体检：
     · field_info（场演化 + 算力预算）是否存在且数值有限；
     · 律演化梯度谱系是否诚实（grad_source 只允许 true_sc_grad / none，
       且 true_sc_grad 必须伴随 sc_state=="REAL"）；
     · S_c 读数是否统一走 trust_guard 派生（state ∈ REAL/STALE/NO_DATA）。
  2. 体检结果 append 到自己的旁路日志 memory/evolution/plugin_sc_equation.jsonl，
     **不改写任何存量文件、不修改 engine 状态**。
  3. 提供 `offline_probe()`：不依赖 torch/模型，可被 CLI 手动先验调用，
     直接对 sc_trace.jsonl 历史留痕做离线复算（供"手动先验"与自检使用）。
"""
from __future__ import annotations

import json
import os
import time

from .registry import PluginBase, _cfg
__all__ = ["offline_probe", "SCInfoEquationPlugin", "latest_report", "get_plugin"]

_TRUTHFUL_GRAD_SOURCES = ("true_sc_grad", "none")


def _finite(v) -> bool:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return False
    return f == f and abs(f) != float("inf")


def offline_probe(records) -> dict:
    """对 sc_trace 记录做离线静态体检（纯函数，无副作用、无模型依赖）。

    返回 {"n": 条数, "issues": [...], "stats": {...}}；issues 为空即通过。
    """
    issues = []
    n = 0
    grad_srcs = {}
    sc_states = {}
    budget_skips = 0
    field_missing = 0
    for i, rec in enumerate(records or []):
        if not isinstance(rec, dict):
            continue
        n += 1
        le = rec.get("law_evolution") or {}
        src = le.get("grad_source")
        if src is not None:
            grad_srcs[str(src)] = grad_srcs.get(str(src), 0) + 1
            if str(src) not in _TRUTHFUL_GRAD_SOURCES:
                issues.append(
                    f"#{i} 非法 grad_source={src!r}（禁止 loss 梯度冒充意识熵梯度）")
            if str(src) == "true_sc_grad" and str(le.get("sc_state")) != "REAL":
                issues.append(f"#{i} true_sc_grad 但 sc_state={le.get('sc_state')!r}")
        st = rec.get("live_sc_state")
        if st is not None:
            sc_states[str(st)] = sc_states.get(str(st), 0) + 1
            if str(st) not in ("REAL", "STALE", "NO_DATA"):
                issues.append(f"#{i} 非法 live_sc_state={st!r}（须 trust_guard 三态）")
        fi = rec.get("field_info")
        if fi in (None, {}, []):
            field_missing += 1
        else:
            if isinstance(fi, dict):
                for key in ("sc_grad_norm", "write_back", "complex_mode"):
                    if key in fi and isinstance(fi[key], (int, float)) \
                            and not _finite(fi[key]):
                        issues.append(f"#{i} field_info.{key} 非有限值")
        fb = rec.get("field_budget") or {}
        if isinstance(fb, dict) and fb.get("skipped"):
            budget_skips += 1
    stats = {"grad_sources": grad_srcs, "live_sc_states": sc_states,
             "budget_skip_epochs": budget_skips,
             "field_info_missing": field_missing}
    return {"n": n, "ok": not issues, "issues": issues[:50], "stats": stats}


class SCInfoEquationPlugin(PluginBase):
    name = "sc_info_equation"
    events = ("epoch_end",)
    priority = 100

    def __init__(self):
        self.calls = 0
        self.log_path = None
        self.last_report = None
        self.mode = str(_cfg("PLUGIN_INFO_EQUATION_MODE", "observe"))

    # ---------- 事件回调 ----------
    def handle(self, event: str, payload: dict, engine=None) -> dict:  # noqa: ANN001
        if event != "epoch_end":
            return {"ok": True, "plugin": self.name, "skipped": "event"}
        self.calls += 1
        payload = payload or {}
        report = {
            "ok": True,
            "plugin": self.name,
            "mode": self.mode,
            "call": self.calls,
            "checks": {},
            "warnings": [],
        }
        # 1) 律演化诚实性
        le = payload.get("last_law_evolve") or {}
        src = le.get("grad_source")
        report["checks"]["grad_source"] = src
        if src is not None and str(src) not in _TRUTHFUL_GRAD_SOURCES:
            report["warnings"].append(f"nontruthful_grad_source:{src}")
        if str(src) == "true_sc_grad" and str(le.get("sc_state")) != "REAL":
            report["warnings"].append(f"grad_state_mismatch:{le.get('sc_state')}")
        # 2) 场演化 + 算力预算留痕
        fi = payload.get("field_wire") or {}
        fb = payload.get("field_budget") or {}
        report["checks"]["field_wired"] = bool(fi)
        report["checks"]["field_complex"] = (fi or {}).get("complex_mode")
        report["checks"]["field_sc_grad_norm"] = (fi or {}).get("sc_grad_norm")
        report["checks"]["budget_skipped"] = bool((fb or {}).get("skipped"))
        report["checks"]["budget_reason"] = (fb or {}).get("reason")
        if (fi or {}).get("sc_grad_norm") is not None \
                and not _finite((fi or {}).get("sc_grad_norm")):
            report["warnings"].append("field_sc_grad_norm_not_finite")
        # 3) S_c 读数必须走 trust_guard 单一派生（不自己算 S_c）
        st = payload.get("live_sc_state") or "NO_DATA"
        report["checks"]["live_sc_state"] = st
        if str(st) not in ("REAL", "STALE", "NO_DATA"):
            report["warnings"].append(f"bad_live_sc_state:{st}")
        if self.mode == "hook" and engine is not None:
            # 手动先验的 hook 模式：仍只读真源，绝不写回
            try:
                rec = engine.read_live_sc()
                report["checks"]["trust_guard_state"] = str(
                    (rec or {}).get("state", "NO_DATA"))
            except Exception as exc:  # noqa: BLE001
                report["warnings"].append(f"read_live_sc_error:{str(exc)[:60]}")
        report["ok"] = not report["warnings"]
        # 4) 旁路日志（自有文件、append-only；失败不影响主链路）
        try:
            if bool(_cfg("SC_TRACE_ENABLED", True)):
                self._append(report, payload)
        except Exception as exc:  # noqa: BLE001
            report["warnings"].append(f"log_error:{str(exc)[:60]}")
        self.last_report = report
        return report

    def _append(self, report: dict, payload: dict | None = None) -> None:
        rel = str(_cfg("PLUGIN_INFO_EQUATION_LOG",
                       "memory/evolution/plugin_sc_equation.jsonl"))
        root = os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))
        path = rel if os.path.isabs(rel) else os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": time.time(), "source": "plugin.sc_info_equation", **report}
        # 批次7（2026-09-24）统一 schema（核查报告差距"字段不匹配"）：
        # 追加与 sc_live.jsonl / sc_trace.jsonl 同名的共享字段，全部**透传真源读数**，
        # 插件绝不自算 S_c；旧消费方按原键读取行为逐位不变（纯追加）。
        try:
            if bool(_cfg("SC_TRACE_UNIFIED_ENABLED", True)):
                p = payload if isinstance(payload, dict) else {}
                live = p.get("live_sc") or {}
                if not isinstance(live, dict):
                    live = {}
                rec.update({
                    "schema_version": str(
                        _cfg("SC_TRACE_SCHEMA_VERSION", "v8.unified.1")),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "sc": p.get("S_c"),
                    "state": str(
                        ((report.get("checks") or {}).get("live_sc_state"))
                        or "NO_DATA"),
                    "regime": live.get("regime"),
                    "components": live.get("components"),
                })
        except Exception:  # noqa: BLE001 —— 字段统一失败不得影响体检主流程
            pass
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        self.log_path = path


def latest_report(max_age_s: float = 3600.0, scan_lines: int = 50) -> dict:
    """只读：取旁路日志最新一条体检结论（供 engine 消费链路 M2 调用）。

    返回 {} 表示无可用结论（消费方据此不做任何判定，禁止 0.0/空态顶替）。
    """
    try:
        from backend.core.sc_unified import read_plugin_report
        return read_plugin_report(max_age_s=max_age_s, scan_lines=scan_lines)
    except Exception:  # noqa: BLE001
        return {}


def get_plugin():
    return SCInfoEquationPlugin()
