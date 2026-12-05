"""WGH 动态审核层（Critic 环节）——替代人工确认的第二判据。

设计原则（对齐 V8 零准入集合 / 零人工审核约束）：
- **不查任何名单**：不存在"允许列表/例外区"，判据全部由运行经验即时计算。
- **不等待任何人**：纯本地纯函数 + 追加写日志，永不阻塞、永不弹窗。
- **判据来源是证据**：同一动作（工具 + 参数指纹）的历史成败、近窗内同类失败密度。
- **先用后验**：每次放行都落一条裁决事件，工具执行后回写成败，形成自校准闭环。

分两层与 risk_guard 协作：
1) risk_guard 规则层 = 硬边界（R1-R5 红线 + 不可逆破坏指纹），命中即拒；
2) 本模块经验层 = 软判据（历史证据），仅在规则层放行后追加裁决。

任何内部异常一律降级为 allow 并把异常写进判据日志（不因审核器自身故障而停摆 AGI）。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

__all__ = ["advise", "record_decision", "record_outcome", "stats", "tuned_params", "JUDGE_LOG"]

_ROOT = Path(__file__).resolve().parents[2]
JUDGE_LOG: Path = _ROOT / "logs" / "security" / "wgh_adjudication.jsonl"

_LOCK = threading.RLock()
_MAX_TAIL_BYTES = 512 * 1024          # 只读尾部，避免大日志拖慢调用链
_FAIL_DENY_MIN = 2                     # 同指纹失败次数下限
_FAIL_DENY_RATE = 0.6                  # 同指纹失败率阈值
_BURST_WINDOW_SEC = 600                # 近窗（10 分钟）
_BURST_DENY_COUNT = 4                  # 近窗同工具失败次数上限
_WIN_KEEP = 4000

# ---- 运行时权重层：由 WGH 自审优化闭环动态微调；文件缺失/损坏即回退模块默认值 ----
_TUNE_FILE = _ROOT / "data" / "runtime_tuning.json"
_TUNE_CACHE: dict[str, Any] = {"mtime": -1.0, "data": {}}


def _tuned(name: str, default: float) -> float:
    """取运行时可调阈值；任何异常一律回退默认值，不阻塞裁决。"""
    try:
        mt = _TUNE_FILE.stat().st_mtime
        if mt != _TUNE_CACHE["mtime"]:
            raw = json.loads(_TUNE_FILE.read_text(encoding="utf-8")) or {}
            _TUNE_CACHE["data"] = raw.get("wgh", {}) if isinstance(raw, dict) else {}
            _TUNE_CACHE["mtime"] = mt
        v = _TUNE_CACHE["data"].get(name)
        return float(v) if v is not None else float(default)
    except Exception:  # noqa: BLE001
        return float(default)


def tuned_params() -> dict[str, float]:
    """当前实际生效的 WGH 阈值快照（供自审闭环与自检读取）。"""
    return {
        "fail_deny_min": _tuned("fail_deny_min", _FAIL_DENY_MIN),
        "fail_deny_rate": _tuned("fail_deny_rate", _FAIL_DENY_RATE),
        "burst_deny_count": _tuned("burst_deny_count", _BURST_DENY_COUNT),
        "burst_window_sec": _tuned("burst_window_sec", _BURST_WINDOW_SEC),
    }
                       # 内存索引容量上限


def _fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
    norm = {k: v for k, v in (arguments or {}).items()
            if not str(k).startswith("_ire_")}
    try:
        blob = json.dumps(norm, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        blob = repr(sorted(norm.items()))
    return hashlib.sha256(f"{tool_name}|{blob}".encode("utf-8")).hexdigest()[:16]


def _append(event: dict[str, Any]) -> bool:
    try:
        with _LOCK:
            JUDGE_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(JUDGE_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        return True
    except Exception:  # noqa: BLE001
        return False


def _tail_events(limit: int = _WIN_KEEP) -> list[dict[str, Any]]:
    """读裁决日志尾部事件（正序）。任何异常返回空表。"""
    try:
        if not JUDGE_LOG.is_file():
            return []
        size = JUDGE_LOG.stat().st_size
        with open(JUDGE_LOG, "rb") as f:
            if size > _MAX_TAIL_BYTES:
                f.seek(size - _MAX_TAIL_BYTES)
                f.readline()
            raw = f.read().decode("utf-8", "ignore")
        out: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(ev, dict):
                out.append(ev)
        return out[-limit:]
    except Exception:  # noqa: BLE001
        return []


def _history(fp: str) -> dict[str, Any]:
    """按指纹统计历史成败与近窗失败密度。"""
    ok = bad = 0
    last_bad_reason = ""
    now = time.time()
    burst = 0
    recent_tool_fail: dict[str, int] = {}
    for ev in _tail_events():
        kind = str(ev.get("kind") or "")
        if kind == "outcome":
            if str(ev.get("fp")) == fp:
                if ev.get("ok"):
                    ok += 1
                else:
                    bad += 1
                    last_bad_reason = str(ev.get("detail") or "")[:160]
            if not ev.get("ok") and (now - float(ev.get("ts") or 0)) <= _BURST_WINDOW_SEC:
                t = str(ev.get("tool") or "")
                recent_tool_fail[t] = recent_tool_fail.get(t, 0) + 1
        elif kind == "burst":
            if str(ev.get("fp")) == fp:
                burst += int(ev.get("n") or 1)
    return {"ok": ok, "bad": bad, "last_bad_reason": last_bad_reason,
            "burst": burst, "recent_tool_fail": recent_tool_fail}


def advise(tool_name: str, arguments: dict[str, Any],
           verdict: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """经验判据裁决。返回 {"allow": bool, "decision": str, "reason": str, "evidence": {...}}。"""
    try:
        fp = _fingerprint(tool_name, arguments)
        h = _history(fp)
        ok, bad = h["ok"], h["bad"]
        total = ok + bad
        evidence = {"fp": fp, "ok": ok, "bad": bad,
                    "fail_rate": round(bad / total, 3) if total else 0.0,
                    "last_bad_reason": h["last_bad_reason"]}
        _fail_min = int(_tuned("fail_deny_min", _FAIL_DENY_MIN))
        _fail_rate = _tuned("fail_deny_rate", _FAIL_DENY_RATE)
        if bad >= _fail_min and total and (bad / total) >= _fail_rate:
            return {"allow": False, "decision": "wgh_deny_evidence",
                    "reason": (f"WGH 动态审核拒绝：同一动作历史失败 {bad}/{total} 次"
                               f"（失败率 {bad / total:.0%}），最近原因："
                               f"{h['last_bad_reason'] or '未记录'}"),
                    "evidence": evidence}
        n_burst = h["recent_tool_fail"].get(str(tool_name), 0)
        if n_burst >= int(_tuned("burst_deny_count", _BURST_DENY_COUNT)):
            return {"allow": False, "decision": "wgh_deny_burst",
                    "reason": (f"WGH 动态审核拒绝：{tool_name} 近 "
                               f"{int(_tuned('burst_window_sec', _BURST_WINDOW_SEC)) // 60} 分钟内已失败 {n_burst} 次，"
                               "判定为无效重试，转入再生策略"),
                    "evidence": {**evidence, "burst_fail": n_burst}}
        return {"allow": True, "decision": "wgh_allow_experience",
                "reason": ("WGH 动态审核放行：规则层未命红线，历史证据未显示"
                           f"该动作存在系统性失败（历史 {ok} 成 / {bad} 败）"),
                "evidence": evidence}
    except Exception as exc:  # noqa: BLE001  fail-open：审核器自身故障不停摆 AGI
        _append({"ts": time.time(), "kind": "advisor_error", "tool": str(tool_name),
                 "error": repr(exc)[:200]})
        return {"allow": True, "decision": "wgh_allow_advisor_error",
                "reason": f"WGH 动态审核器异常，降级放行并记账：{repr(exc)[:120]}",
                "evidence": {}}


def record_decision(tool_name: str, arguments: dict[str, Any],
                    decision: str, reason: str,
                    evidence: Optional[dict[str, Any]] = None) -> None:
    """记录一次裁决（先用后验的"先"）。"""
    _append({"ts": time.time(), "kind": "decision", "tool": str(tool_name),
             "fp": _fingerprint(tool_name, arguments), "decision": str(decision),
             "reason": str(reason)[:300], "evidence": evidence or {}})


def record_outcome(tool_name: str, arguments: dict[str, Any],
                   ok: bool, detail: str = "") -> None:
    """记录工具执行结果（先用后验的"后"），供后续同类动作的经验判据。"""
    _append({"ts": time.time(), "kind": "outcome", "tool": str(tool_name),
             "fp": _fingerprint(tool_name, arguments), "ok": bool(ok),
             "detail": str(detail)[:300]})


def stats(limit: int = _WIN_KEEP) -> dict[str, Any]:
    """统计当前判据窗口（供 GUI/审计查看，不参与裁决）。"""
    evs = _tail_events(limit)
    dec = [e for e in evs if e.get("kind") == "decision"]
    out = [e for e in evs if e.get("kind") == "outcome"]
    deny = [e for e in dec if "deny" in str(e.get("decision") or "")]
    return {"events": len(evs), "decisions": len(dec), "outcomes": len(out),
            "denies": len(deny),
            "deny_reasons": [e.get("decision") for e in deny[-5:]],
            "ok": sum(1 for e in out if e.get("ok")),
            "fail": sum(1 for e in out if not e.get("ok")),
            "log": str(JUDGE_LOG)}
