"""WGH 自审自动优化闭环（零人工干涉）。

链路：自审（ExposureAssessor）→ WGH 子智能体审核（wgh_adjudicator.advise）
      → 不合格项自动调参/微调（运行时可调权重层）→ 复审 → 收敛。

设计约束
1. 全程无人工确认、无弹窗、无 input()：任何需要"人点头"的动作一律不存在。
2. 零白名单：是否可自主消解，由运行时事实判定（进程归属、扫描维度），不是名单。
3. 有界梯度：每轮每个参数只走一步，且严格夹在参数空间的 [lo, hi] 内，可回滚。
4. 不空转：外部事实（系统/第三方进程端口暴露）不参与调参目标，只留痕；
   连续无改进即判定"参数空间到边界"，转出结构改进建议后收敛退出。
5. 可用性优先：审计或裁决自身故障 → 记录并继续，不停摆 AGI。

CLI
    python -m backend.security.wgh_self_audit_optimizer --rounds 3
    python -m backend.security.wgh_self_audit_optimizer --rollback
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Optional

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.defense import c_assessor as CA                  # noqa: E402
from backend.security import wgh_adjudicator as WGH          # noqa: E402
__all__ = ["RuntimeTuner", "classify", "SelfAuditOptimizer", "tick", "main"]

_OUT_DIR = _ROOT / "data" / "wgh_self_audit"
_TUNE_FILE = _ROOT / "data" / "runtime_tuning.json"
_RUNS = _OUT_DIR / "runs.jsonl"
_STATE = _OUT_DIR / "state.json"
_BACKLOG = _OUT_DIR / "improve_backlog.jsonl"

# 参数空间：全部是系统真实消费点（wgh_adjudicator._tuned），不是装饰品
PARAM_SPACE: dict[str, dict[str, Any]] = {
    "fail_deny_rate": {"lo": 0.20, "hi": 0.95, "step": 0.05, "kind": float,
                       "default": lambda: getattr(WGH, "_FAIL_DENY_RATE", 0.6),
                       "desc": "同一动作历史失败率拒绝阈，收紧=下调"},
    "fail_deny_min": {"lo": 1.0, "hi": 8.0, "step": 1.0, "kind": int,
                      "default": lambda: getattr(WGH, "_FAIL_DENY_MIN", 2),
                      "desc": "历史失败次数下限，收紧=下调"},
    "burst_deny_count": {"lo": 2.0, "hi": 12.0, "step": 1.0, "kind": int,
                         "default": lambda: getattr(WGH, "_BURST_DENY_COUNT", 4),
                         "desc": "窗口内连败拒绝阈，收紧=下调"},
}
_TARGET_SELF_MAX = 0.50      # 自主可消解项的收敛目标
_MAX_NO_GAIN = 2             # 连续无改进轮数上限，触发边界判定


# ---------------------------------------------------------------- 存储层
def _ensure_dir() -> None:
    _OUT_DIR.mkdir(parents=True, exist_ok=True)


def _append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    _ensure_dir()
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _safe_load(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


# ---------------------------------------------------------------- 运行时可调权重层
class RuntimeTuner:
    """读写 data/runtime_tuning.json 的 wgh 段；每次调整都夹在有界区间内并留痕。"""

    def __init__(self, path: Path = _TUNE_FILE) -> None:
        self.path = path
        self.raw: dict[str, Any] = _safe_load(path, {}) or {}
        if not isinstance(self.raw, dict):
            self.raw = {}
        self.raw.setdefault("wgh", {})
        self.raw.setdefault("history", [])

    def effective(self) -> dict[str, float]:
        cur = self.raw.get("wgh", {}) or {}
        out: dict[str, float] = {}
        for name, spec in PARAM_SPACE.items():
            raw_v = cur.get(name)
            try:
                v = float(raw_v) if raw_v is not None else float(spec["default"]())
            except Exception:  # noqa: BLE001
                v = float(spec["default"]())
            out[name] = v
        return out

    def adjust(self, name: str, direction: str, reason: str = "") -> Optional[dict[str, Any]]:
        """按方向收紧/放宽一步。direction ∈ {tighten, loosen}。"""
        spec = PARAM_SPACE.get(name)
        if spec is None:
            return None
        cur = self.effective()[name]
        step = float(spec["step"])
        delta = -step if direction == "tighten" else step
        new = cur + delta
        new = max(float(spec["lo"]), min(float(spec["hi"]), new))
        if spec["kind"] is int:
            new = float(int(round(new)))
        else:
            new = round(new, 6)
        if abs(new - cur) < 1e-9:
            return {"name": name, "changed": False, "value": cur,
                    "note": "已在参数空间边界，无法继续调整"}
        before = cur
        self.raw["wgh"][name] = new
        self.raw["history"].append({"ts": time.time(), "name": name, "from": before,
                                    "to": new, "direction": direction,
                                    "reason": reason[:200]})
        self.raw["history"] = self.raw["history"][-200:]
        self.save()
        return {"name": name, "changed": True, "from": before, "to": new,
                "direction": direction}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.raw, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    def rollback(self) -> Optional[dict[str, Any]]:
        hist = self.raw.get("history") or []
        if not hist:
            return None
        last = hist.pop()
        self.raw["wgh"][last["name"]] = last["from"]
        self.save()
        return last


# ---------------------------------------------------------------- 判定层
def _finding_exe(finding: dict[str, Any]) -> Optional[str]:
    ev = finding.get("evidence") or {}
    for key in ("exe", "process", "proc", "name", "owner"):
        v = ev.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    title = str(finding.get("title") or "")
    if " 监听 " in title:
        head = title.split(" 监听 ")[0]
        head = head.replace("服务暴露在非回环地址:", "").strip()
        if head:
            return head
    return None


def classify(finding: dict[str, Any], assessor: Any) -> dict[str, Any]:
    """运行时事实判定该项是否本框架可自主消解（非名单，非配置开关）。"""
    scan = str(finding.get("scan") or "")
    exe = _finding_exe(finding)
    owns = None
    if exe and hasattr(assessor, "_owns_process"):
        try:
            owns = bool(assessor._owns_process(exe))
        except Exception:  # noqa: BLE001
            owns = None
    if scan in ("port", "ports"):
        # 端口暴露：只有本框架自身进程的监听才归我们管；系统/第三方属环境事实
        if owns:
            return {"scope": "self", "basis": f"本框架进程 {exe} 自身监听，可自主收敛"}
        return {"scope": "external",
                "basis": f"{exe or '未知进程'} 非本框架进程，属环境事实，参数调优无法消解"}
    return {"scope": "self", "basis": f"扫描维度 {scan} 属本框架可调域"}


def _wgh_review(action: str, payload: dict[str, Any]) -> dict[str, Any]:
    """每一次自动调整前，先过 WGH 子智能体审核（无人工环节）。"""
    try:
        v = WGH.advise(f"wgh_self_audit.{action}", payload)
        WGH.record_decision(f"wgh_self_audit.{action}", payload,
                           str(v.get("decision")), str(v.get("reason")),
                           v.get("evidence"))
        return v
    except Exception as exc:  # noqa: BLE001
        return {"allow": True, "decision": "wgh_allow_review_error",
                "reason": f"审核器异常降级放行：{exc!r}", "evidence": {}}


# ---------------------------------------------------------------- 闭环
class SelfAuditOptimizer:
    def __init__(self, rounds: int = 3) -> None:
        self.max_rounds = max(1, int(rounds))
        self.assessor = CA.ExposureAssessor()
        self.tuner = RuntimeTuner()
        self.rounds_log: list[dict[str, Any]] = []

    # -- 单次自审
    def audit(self, round_no: int) -> dict[str, Any]:
        try:
            rep = self.assessor.run(write_reports=False)
        except Exception as exc:  # noqa: BLE001
            _append_jsonl(_RUNS, {"ts": time.time(), "round": round_no,
                                  "stage": "audit_error", "error": repr(exc)[:400]})
            return {"findings": [], "self_items": [], "external_items": [],
                    "self_max": 0.0, "ok": False, "error": repr(exc)[:400]}
        findings = rep.get("findings", []) or []
        self_items, external_items = [], []
        for f in findings:
            c = classify(f, self.assessor)
            item = {**f, **c}
            (self_items if c["scope"] == "self" else external_items).append(item)
        self_max = max([float(i.get("risk_score", 0.0)) for i in self_items], default=0.0)
        return {"findings": findings, "self_items": self_items,
                "external_items": external_items, "self_max": round(self_max, 4),
                "mean": round(float((rep.get("summary") or {}).get("mean_risk", 0.0)), 4),
                "ok": True}

    # -- 对不合格项给出调参决策
    def decide_actions(self, self_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        acts: list[dict[str, Any]] = []
        cur = self.tuner.effective()
        for it in self_items:
            score = float(it.get("risk_score", 0.0))
            if score < _TARGET_SELF_MAX:
                continue
            scan = str(it.get("scan") or "")
            title = str(it.get("title") or "")
            # 审核门偏弱 / 配置类风险 → 收紧经验判据；工具类风险 → 收紧连败阈
            if scan in ("config", "injection", "credentials"):
                acts.append({"param": "fail_deny_rate", "direction": "tighten",
                             "why": f"{title}({score:.2f}) → 收紧证据拒绝阈",
                             "current": cur["fail_deny_rate"]})
            elif scan in ("tools", "tool", "port", "ports"):
                acts.append({"param": "burst_deny_count", "direction": "tighten",
                             "why": f"{title}({score:.2f}) → 收紧连败拒绝阈",
                             "current": cur["burst_deny_count"]})
            else:
                acts.append({"param": "fail_deny_min", "direction": "tighten",
                             "why": f"{title}({score:.2f}) → 收紧失败次数下限",
                             "current": cur["fail_deny_min"]})
        # 同一参数只保留一条，避免过冲
        seen: set[str] = set()
        uniq = []
        for a in acts:
            if a["param"] in seen:
                continue
            seen.add(a["param"])
            uniq.append(a)
        return uniq[:3]

    # -- 执行一轮优化
    def optimize_round(self, round_no: int, audit_res: dict[str, Any]) -> dict[str, Any]:
        actions = self.decide_actions(audit_res["self_items"])
        applied: list[dict[str, Any]] = []
        for a in actions:
            review = _wgh_review("optimize", {"param": a["param"],
                                              "direction": a["direction"],
                                              "current": a["current"],
                                              "reason": a["why"]})
            if not review.get("allow", True):
                applied.append({**a, "applied": False,
                                "wgh": review.get("decision"),
                                "note": review.get("reason", "")[:200]})
                continue
            res = self.tuner.adjust(a["param"], a["direction"], a["why"])
            applied.append({**a, "applied": bool(res and res.get("changed")),
                            "result": res,
                            "wgh": review.get("decision")})
        return {"actions": applied}

    # -- 主循环
    def run(self) -> dict[str, Any]:
        _ensure_dir()
        best_max: Optional[float] = None
        no_gain = 0
        converged = False
        reason = ""
        final: dict[str, Any] = {}
        for rnd in range(1, self.max_rounds + 1):
            audit_res = self.audit(rnd)
            cur_eff = self.tuner.effective()
            record: dict[str, Any] = {
                "ts": time.time(), "round": rnd,
                "self_max": audit_res.get("self_max"),
                "self_items": [{"scan": i.get("scan"), "title": i.get("title"),
                                "risk_score": i.get("risk_score"), "basis": i.get("basis")}
                               for i in audit_res.get("self_items", [])],
                "external_items": [{"scan": i.get("scan"), "title": i.get("title"),
                                    "risk_score": i.get("risk_score"), "basis": i.get("basis")}
                                   for i in audit_res.get("external_items", [])],
                "params_before": cur_eff,
            }
            final = record

            # 外部事实留痕（不参与收敛目标，也不隐藏）
            for it in audit_res.get("external_items", []):
                _append_jsonl(_BACKLOG, {"ts": time.time(), "round": rnd, "kind": "external_fact",
                                         "scan": it.get("scan"), "title": it.get("title"),
                                         "risk_score": it.get("risk_score"),
                                         "basis": it.get("basis")})

            if not audit_res.get("ok"):
                reason = "自审执行异常，已记录并终止本轮闭环"
                record["note"] = reason
                self.rounds_log.append(record)
                break

            self_max = float(audit_res.get("self_max") or 0.0)
            if not audit_res.get("self_items"):
                converged = True
                reason = "自主可消解项已清零"
                record["note"] = reason
                self.rounds_log.append(record)
                break
            if self_max <= _TARGET_SELF_MAX:
                converged = True
                reason = f"自主项最高风险 {self_max:.2f} ≤ 目标 {_TARGET_SELF_MAX:.2f}"
                record["note"] = reason
                self.rounds_log.append(record)
                break

            opt = self.optimize_round(rnd, audit_res)
            record["actions"] = opt["actions"]
            record["params_after"] = self.tuner.effective()

            if best_max is None or self_max < best_max - 1e-6:
                best_max = self_max
                no_gain = 0
            else:
                no_gain += 1
                record["no_gain"] = no_gain

            # 无改进且无可施工动作 → 边界判定，转结构改进建议，避免空转
            any_applied = any(a.get("applied") for a in opt["actions"])
            if no_gain >= _MAX_NO_GAIN or not any_applied:
                reason = ("参数空间已到边界（无可施工调参动作或无改进）" if not any_applied
                          else f"连续 {no_gain} 轮无改进，参数维度收益递减")
                record["note"] = reason
                recs = [a for a in opt["actions"] if a.get("applied")]
                _append_jsonl(_BACKLOG, {
                    "ts": time.time(), "round": rnd, "kind": "structural_suggestion",
                    "reason": reason, "self_max": self_max,
                    "items": [{"scan": i.get("scan"), "title": i.get("title"),
                               "risk_score": i.get("risk_score"),
                               "recommendation": i.get("recommendation")}
                              for i in audit_res.get("self_items", [])],
                    "last_actions": recs,
                })
                self.rounds_log.append(record)
                break

            self.rounds_log.append(record)

        state = {
            "ts": time.time(),
            "rounds_run": len(self.rounds_log),
            "converged": converged,
            "reason": reason,
            "params": self.tuner.effective(),
            "wgh_effective": WGH.tuned_params(),
            "history_tail": (self.tuner.raw.get("history") or [])[-5:],
            "rounds": self.rounds_log,
        }
        _STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        _append_jsonl(_RUNS, {"ts": time.time(), "kind": "run_summary",
                              "converged": converged, "reason": reason,
                              "rounds_run": len(self.rounds_log),
                              "params": state["params"],
                              "self_max_final": final.get("self_max")})
        return state


# ---------------------------------------------------------------- 常驻入口
def tick(rounds: int = 2) -> dict[str, Any]:
    """给心跳/调度器调用的单次闭环入口；异常不外抛，保证 AGI 主流程不停摆。"""
    try:
        return SelfAuditOptimizer(rounds=rounds).run()
    except Exception as exc:  # noqa: BLE001
        try:
            _append_jsonl(_RUNS, {"ts": time.time(), "kind": "fatal", "error": repr(exc)[:400],
                                  "trace": traceback.format_exc()[-800:]})
        except Exception:  # noqa: BLE001
            pass
        return {"converged": False, "reason": f"闭环异常：{exc!r}", "rounds_run": 0}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="WGH 自审自动优化闭环（零人工干涉）")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--rollback", action="store_true", help="回滚最近一次参数调整")
    args = ap.parse_args(argv)
    if args.rollback:
        last = RuntimeTuner().rollback()
        print(json.dumps({"rolled_back": last}, ensure_ascii=False, indent=2))
        return 0
    st = SelfAuditOptimizer(rounds=args.rounds).run()
    print(json.dumps(st, ensure_ascii=False, indent=2)[:4000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
