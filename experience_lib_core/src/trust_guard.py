# -*- coding: utf-8 -*-
"""P1.5 数据可信性加固 —— 统一可信性守卫（Trust Guard）。

职责（全部为"写入侧"防线，不影响既有读取链路）：

1. **范围校验**：``validate_sc()`` 判定 S_c 真实量纲 —— 归一化值（0~1）才标记
   ``normalized``；>1 的香农熵按 bits 量纲返回 ``bits``（写入侧改记 ``H_bits``）；
   负值 / NaN / Inf 判为 ``invalid``（不冒充有效测量）。
2. **夹取留痕**：``clamp01_traced()`` 把"静默夹断"改为"夹取 + 异常事件"，
   越界原始值、字段名、来源一并落盘告警，避免 _clamp01 静默掩盖越界。
3. **异常检测**：``detect_series_anomalies()`` 提供离群（稳健 MAD z 分数）、
   突增（相邻跳变）、伪造值（越界 / 常量僵死 / 占位值主导）三类检测。
4. **原文脱敏**：``redact_text()`` 对超过阈值的自由文本落盘前替换为
   ``[REDACTED sha256:xxxx len:N]``（保留可关联性，去除原文）；短枚举/短标签
   （如"成功""部分成功"）保持原样以不破坏下游消费语义。

安全约束：本模块任何函数都不得抛异常到调用方；所有告警均走节流 + 静默降级。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
__all__ = ["guard_enabled", "report_anomaly", "validate_sc", "derive_sc_state", "derive_sc_state_from_record", "clamp01_traced", "sc_gate_scale", "sc_gate_threshold", "sc_gate_scale_tag", "detect_series_anomalies", "is_redacted", "redact_text", "redact_sensitive"]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
_LOCK = threading.RLock()
_THROTTLE: Dict[str, float] = {}

_REDACT_PREFIX = "[REDACTED "


def _cfg(name: str, default: Any) -> Any:
    """读取 backend.config 配置项（兼容包导入 / 直跑两种方式）。"""
    try:
        from backend import config as _c  # type: ignore
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        try:
            from .. import config as _c2  # type: ignore
            return getattr(_c2, name, default)
        except Exception:  # noqa: BLE001
            return default


def guard_enabled() -> bool:
    try:
        return bool(_cfg("TRUST_GUARD_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _events_path() -> Path:
    try:
        return _PROJECT_ROOT / str(
            _cfg("ANOMALY_EVENTS_LOG", "memory/evolution/anomaly_events.jsonl"))
    except Exception:  # noqa: BLE001
        return _PROJECT_ROOT / "memory" / "evolution" / "anomaly_events.jsonl"


# ---------------------------------------------------------------------------
# 异常事件：节流 + 落盘 + 熵事件总线广播
# ---------------------------------------------------------------------------
def _throttle_ok(key: str) -> bool:
    interval = float(_cfg("TRUST_GUARD_THROTTLE_S", 60.0) or 0.0)
    if interval <= 0:
        return True
    now = time.time()
    with _LOCK:
        last = _THROTTLE.get(key, 0.0)
        if now - last < interval:
            return False
        _THROTTLE[key] = now
    return True


def report_anomaly(kind: str, detail: str = "", severity: str = "medium",
                   *, source: str = "unknown", meta: Optional[Dict[str, Any]] = None,
                   node: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """记录一条可信性异常：落盘 jsonl（节流）+ 熵事件总线广播。失败静默。"""
    if not guard_enabled():
        return None
    try:
        key = "%s|%s|%s" % (kind, source, str(detail)[:48])
        record = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "kind": str(kind)[:48],
            "severity": str(severity)[:16],
            "source": str(source)[:64],
            "detail": str(detail)[:240],
            "meta": {str(k)[:32]: v for k, v in list((meta or {}).items())[:12]},
        }
        throttled = not _throttle_ok(key)
        if not throttled:
            path = _events_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        try:  # 熵事件总线广播（总线自身吞异常）
            from backend.core.entropy_bus import emit_event, NODE_ANOMALY, KIND_ALERT
            emit_event(NODE_ANOMALY, KIND_ALERT,
                       metrics={"severity_set": 1},
                       summary={"kind": record["kind"],
                                "severity": record["severity"],
                                "source": record["source"],
                                "detail": record["detail"]})
        except Exception:  # noqa: BLE001
            pass
        return record
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# 1. S_c 范围校验 / 2. 夹取留痕
# ---------------------------------------------------------------------------
def _limits():
    try:
        lo = float(_cfg("SC_VALID_MIN", 0.0))
        hi = float(_cfg("SC_VALID_MAX", 1.0))
    except Exception:  # noqa: BLE001
        lo, hi = 0.0, 1.0
    if hi <= lo:
        lo, hi = 0.0, 1.0
    return lo, hi


def validate_sc(value: Any, *, source: str = "unknown", field: str = "S_c") -> Dict[str, Any]:
    """校验意识熵取值量纲，返回标注结果（不改写调用方的业务判断）。

    返回：``{"ok", "value", "raw", "kind", "note"}``
    - kind="normalized"：0<=v<=1，value=v，可直接落盘为 S_c
    - kind="bits"      ：v>1，判定为 bits 量纲香农熵，value=None，bits=v
    - kind="invalid"   ：负数 / NaN / Inf，value=None
    - kind="missing"   ：None / 非数值
    """
    lo, hi = _limits()
    out: Dict[str, Any] = {"ok": False, "value": None, "raw": None,
                           "kind": "missing", "note": ""}
    try:
        if value is None or isinstance(value, bool):
            return out
        raw = float(value)
    except Exception:  # noqa: BLE001
        out["kind"] = "missing"
        out["note"] = "非数值输入"
        return out
    out["raw"] = raw
    try:
        if math.isnan(raw) or math.isinf(raw):
            out["kind"] = "invalid"
            out["note"] = "NaN/Inf"
            report_anomaly("sc_invalid_value", f"{field}=NaN/Inf", "high",
                           source=source, meta={"field": field})
            return out
        if raw < lo:
            out["kind"] = "invalid"
            out["note"] = "低于下界"
            report_anomaly("sc_out_of_range", f"{field}={raw} < {lo}", "high",
                           source=source, meta={"field": field, "raw": raw})
            return out
        if raw > hi:
            out["kind"] = "bits"
            out["note"] = "超出归一化上界，按 bits 量纲处理"
            out["bits"] = raw
            report_anomaly("sc_dimension_mismatch",
                           f"{field}={raw} > {hi}，判为 bits 量纲（改记 H_bits）",
                           "low", source=source,
                           meta={"field": field, "raw": raw, "upper": hi})
            return out
        out["ok"] = True
        out["value"] = raw
        out["kind"] = "normalized"
        return out
    except Exception:  # noqa: BLE001
        return out


# ---------------------------------------------------------------------------
# 3. S_c 三态语义（P0-3，2026-09-21）—— REAL / STALE / NO_DATA 单一派生入口
# ---------------------------------------------------------------------------
SC_STATE_REAL = "REAL"
SC_STATE_STALE = "STALE"
SC_STATE_NO_DATA = "NO_DATA"


def derive_sc_state(value: Any = None, *, ts: Any = None, now: Any = None,
                    source: str = "unknown", field: str = "S_c",
                    max_age_s: Any = None,
                    allow_missing_ts: bool = True) -> Dict[str, Any]:
    """派生 S_c 的**唯一三态**（GUI 写入 / metrics 探针 / 阶段阈值必须同源调用）。

    语义（不加新阈值，只把"有无数据 + 是否过期 + 量纲是否合法"三件事一次说清）：
      * ``REAL``    —— 有值、量纲合法（validate_sc.ok）、且新鲜度在 max_age_s 内；
      * ``STALE``   —— 有值但已过期（ts 早于 now-max_age_s），或量纲越界被拦
                        （bits/invalid），或严格模式下缺少 ts；
      * ``NO_DATA`` —— 无值（None / 非数值），即"本轮没有真实测量"，
                        **禁止**用 0.0 顶替后冒充 REAL。

    返回：``{"state","value","raw","kind","age_s","fresh","reason","source","field"}``
    - state="REAL" 时 value 为该归一化取值，可直接落盘为 S_c；
    - state!="REAL" 时 value=None，raw 保留原始输入以便追溯（绝不冒充有效测量）。
    本函数绝不抛异常到调用方。
    """
    out: Dict[str, Any] = {"state": SC_STATE_NO_DATA, "value": None, "raw": None,
                           "kind": "missing", "age_s": None, "fresh": False,
                           "reason": "no_value", "source": str(source),
                           "field": str(field)}
    try:
        if value is None or isinstance(value, bool):
            return out
        try:
            out["raw"] = float(value)
        except Exception:  # noqa: BLE001
            out["reason"] = "non_numeric"
            return out

        chk = validate_sc(out["raw"], source=source, field=field)
        out["kind"] = str(chk.get("kind", "missing"))
        if not bool(chk.get("ok")):
            out["state"] = (SC_STATE_STALE if out["kind"] in ("bits", "invalid")
                            else SC_STATE_NO_DATA)
            out["reason"] = "dimension:%s" % out["kind"]
            return out

        # 新鲜度判定（默认取 SC_LIVE_MAX_AGE_S，与 sc_live 读取链路同一阈值）
        if max_age_s is None:
            try:
                max_age_s = float(_cfg("SC_LIVE_MAX_AGE_S", 600.0))
            except Exception:  # noqa: BLE001
                max_age_s = 600.0
        try:
            max_age_f = float(max_age_s)
        except Exception:  # noqa: BLE001
            max_age_f = 600.0
        if ts is None or str(ts).strip() == "":
            if not allow_missing_ts:
                out["state"] = SC_STATE_STALE
                out["reason"] = "missing_ts"
                return out
            out["state"] = SC_STATE_REAL
            out["value"] = float(chk.get("value"))
            out["fresh"] = True
            out["reason"] = "ok(no_ts)"
            return out
        try:
            _ts = float(ts)
        except Exception:  # noqa: BLE001
            out["state"] = SC_STATE_STALE
            out["reason"] = "ts_unparsable"
            return out
        _now = float(now) if now is not None else time.time()
        if _ts <= 0.0:
            out["state"] = SC_STATE_REAL
            out["value"] = float(chk.get("value"))
            out["fresh"] = True
            out["reason"] = "ok(ts_absent)"
            return out
        age = max(0.0, _now - _ts)
        out["age_s"] = round(age, 1)
        if age > max_age_f:
            out["state"] = SC_STATE_STALE
            out["reason"] = "stale(age=%.1fs>%.1fs)" % (age, max_age_f)
            return out
        out["state"] = SC_STATE_REAL
        out["value"] = float(chk.get("value"))
        out["fresh"] = True
        out["reason"] = "ok"
        return out
    except Exception:  # noqa: BLE001
        return out


# [AGI-REVIEW-P1-06 2026-09-26] 携带行（保活样本）时效口径 ---------------------
def _carry_fresh_enforce() -> bool:
    """携带行是否按"原始实测时刻"判新鲜（默认 True；False 则逐位回退旧行为）。"""
    try:
        return bool(_cfg("SC_LIVE_CARRY_FRESH_ENFORCE", True))
    except Exception:  # noqa: BLE001
        return True


def _carry_origin_of(rec: Any) -> Any:
    """返回 (是否携带行, 原始实测时刻, 距今年龄秒或 None)；异常安全。"""
    try:
        if not isinstance(rec, dict):
            return False, 0.0, None
        carried = bool(rec.get("carried"))
        origin = 0.0
        for k in ("carried_origin_ts", "origin_ts"):
            try:
                v = float(rec.get(k, 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                v = 0.0
            if v > 0.0:
                origin = v
                break
        if not carried and origin <= 0.0:
            return False, 0.0, None
        age = max(0.0, time.time() - origin) if origin > 0.0 else None
        return True, origin, age
    except Exception:  # noqa: BLE001
        return False, 0.0, None


def derive_sc_state_from_record(rec: Any, *, source: str = "unknown",
                                field: str = "S_c",
                                max_age_s: Any = None,
                                allow_missing_ts: bool = True) -> Dict[str, Any]:
    """从 sc_live / metrics 记录（dict）派生三态：读 sc/_sc/sc_value 与 ts/time。

    供读取侧（自迭代信号采集、编排器阈值、面板探针）与写入侧共用同一派生，
    避免"各处各判一次新鲜度"造成口径分裂。非 dict 输入按无数据处理。
    """
    if not isinstance(rec, dict):
        return derive_sc_state(None, source=source, field=field)
    val = None
    for k in ("sc", "S_c", "sc_value", "value"):
        if k in rec and rec.get(k) is not None:
            val = rec.get(k)
            break
    ts = None
    for k in ("ts", "timestamp", "time", "updated_at"):
        if rec.get(k) is not None:
            ts = rec.get(k)
            break
    # [AGI-REVIEW-P1-06 2026-09-26] 携带行新鲜度以原始实测时刻为准：
    # sc_live 保活链路会周期性把"最近一条真实样本原值"重发为新行（新 ts +
    # carried_origin_ts 保留原时刻）。若按行内 ts 判新鲜，陈旧信号会被永久伪装成
    # 新鲜（取证：尾部 sc 恒 0.3089 且 carried=True）。此处改判 origin 时刻，并叠加
    # 更严的携带行时效上限 SC_LIVE_CARRY_MAX_AGE_S。开关关闭 → 逐位回退。
    _carried, _origin_ts, _carry_age = _carry_origin_of(rec)
    _eff_ts, _eff_max_age = ts, max_age_s
    if _carried and _origin_ts > 0.0 and _carry_fresh_enforce():
        _eff_ts = _origin_ts
        try:
            _lim = float(_cfg("SC_LIVE_CARRY_MAX_AGE_S", 900.0))
        except Exception:  # noqa: BLE001
            _lim = 900.0
        _eff_max_age = _lim if max_age_s is None else min(float(max_age_s), _lim)
    out = derive_sc_state(val, ts=_eff_ts, source=source, field=field,
                          max_age_s=_eff_max_age,
                          allow_missing_ts=allow_missing_ts)
    out["carried"] = bool(_carried)
    out["carry_origin_ts"] = (round(_origin_ts, 3) if _origin_ts > 0.0 else None)
    out["carry_origin_age_s"] = (round(_carry_age, 1) if _carry_age is not None else None)
    return out


def _severity_from_deviation(dev: Any) -> str:
    """连续异常严重度（P0）：由偏离幅度派生，而非固定档位。

    s = 1 - exp(-1.2 * |dev|)，刻度 0.42/0.78 与 risk_guard 同源：
      轻微越界(1e-3)→low / 明显越界(0.5)→medium / 严重越界(3)→high
    """
    try:
        d = abs(float(dev))
    except Exception:  # noqa: BLE001
        return "medium"
    if not math.isfinite(d):
        return "high"
    s = 1.0 - math.exp(-1.2 * d)
    if s >= 0.78:
        return "high"
    if s >= 0.42:
        return "medium"
    return "low"


def clamp01_traced(x: Any, *, source: str = "unknown", field: str = "value") -> float:
    """把 0~1 夹取从"静默"改为"夹取 + 异常留痕"（返回夹取后的值）。"""
    try:
        v = float(x)
    except Exception:  # noqa: BLE001
        try:
            report_anomaly("clamp_non_numeric", f"{field} 非数值输入",
                           "medium", source=source, meta={"field": field})
        except Exception:  # noqa: BLE001
            pass
        return 0.0
    if math.isnan(v) or math.isinf(v):
        report_anomaly("clamp_non_finite", f"{field}=NaN/Inf 夹取为 0.0",
                       "high", source=source, meta={"field": field, "raw": str(x)[:24]})
        return 0.0
    if v < 0.0:
        report_anomaly("clamp_triggered", f"{field}={v} 低于 0，夹取为 0.0",
                       _severity_from_deviation(-v), source=source,
                       meta={"field": field, "raw": v})
        return 0.0
    if v > 1.0:
        report_anomaly("clamp_triggered", f"{field}={v} 超过 1，夹取为 1.0",
                       _severity_from_deviation(v - 1.0), source=source,
                       meta={"field": field, "raw": v})
        return 1.0
    return v


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 2.5 S_c 判别门口径换算（批次2 / 2026-09-22）
# ---------------------------------------------------------------------------
# 背景：P0-3 已把"阶段阈值表"按 config.SC_STAGE_SCALE 做了口径切换，但散落在
# 编排器阶段判据、好奇目标、任务多样化、元学习建议里的 S_c 判别门
# （>1.5 / >2.0 / >2.5 / >3.0）仍沿用 2.0 理论熵 nats 量级；而 run_cycle 实际
# 收到的是 3.0 归一化感知熵（0~1）——量纲错配使这些门永不成立（接线"通而不动"）。
# 本模块按 P0-3 阶段表的**同一对锚点**做线性换算，保证口径同源、可逆、只读。
#   锚点 1：nats 1.0  ≡ normalized 0.25（= SC_STATE_ZEN）
#   锚点 2：nats 2.5  ≡ normalized 0.50（= SC_STATE_STABLE）
_SC_GATE_ANCHORS = ((1.0, 0.25), (2.5, 0.5))

# [20261119] 表驱动锚点（见 config.SC_GATE_ANCHOR_TABLE 内实测依据）。
# 返回 None 表示不启用 → 调用方回退旧 _SC_GATE_ANCHORS 线性折算。
def _gate_anchor_table():
    """读取 config 锚点表；返回已排序的 [(nats, normalized), ...] 或 None。"""
    try:
        if not bool(_cfg("SC_GATE_ANCHOR_TABLE_ENABLED", True)):
            return None
        _raw = _cfg("SC_GATE_ANCHOR_TABLE", None)
        if not isinstance(_raw, dict) or len(_raw) < 2:
            return None
        pts = sorted((float(k), float(v)) for k, v in _raw.items())
        return pts if len(pts) >= 2 else None
    except Exception:  # noqa: BLE001
        return None


def _piecewise_map(x: float, pts) -> float:
    """分段线性映射并夹取到 [0,1]；区间外按端点外延后夹取。"""
    if not pts:
        return float(x)
    if x <= pts[0][0]:
        y = pts[0][1]
    elif x >= pts[-1][0]:
        y = pts[-1][1]
    else:
        y = pts[-1][1]
        for i in range(len(pts) - 1):
            n0, v0 = pts[i]
            n1, v1 = pts[i + 1]
            if n0 <= x <= n1:
                y = v0 if n1 == n0 else v0 + (x - n0) * (v1 - v0) / (n1 - n0)
                break
    return max(0.0, min(1.0, float(y)))


def sc_gate_scale() -> str:
    """当前判别门口径（与 config.SC_STAGE_SCALE 同源）：normalized | nats。"""
    try:
        s = str(_cfg("SC_STAGE_SCALE", "normalized") or "normalized").strip().lower()
    except Exception:  # noqa: BLE001
        s = "normalized"
    return s if s in ("normalized", "nats") else "normalized"


def sc_gate_threshold(nats_threshold: Any) -> float:
    """把 nats 口径判别门阈值换算为当前生效口径阈值（只读、幂等、无副作用）。

    - SC_GATE_RELABEL_ENABLED=False 或 SC_STAGE_SCALE="nats" → 原值返回（旧行为）；
    - normalized 口径 → 按 _SC_GATE_ANCHORS 线性映射并夹取到 [0, 1]。
    """
    try:
        thr = float(nats_threshold)
    except (TypeError, ValueError):
        return 0.0
    try:
        if not bool(_cfg("SC_GATE_RELABEL_ENABLED", True)):
            return thr
    except Exception:  # noqa: BLE001
        return thr
    if sc_gate_scale() != "normalized":
        return thr
    # [20261119 表驱动标定] 优先按 config.SC_GATE_ANCHOR_TABLE 分段线性映射。
    # 理由：实测理论熵 nats 与感知熵 normalized 相关系数仅 -0.1575，无稳定线性
    # 映射，旧 _SC_GATE_ANCHORS 的 6:1 折算为无依据假设；现改为查表（分位对齐）。
    # 表缺失/未启用时自动回退下方旧锚点折算，行为与改造前一致。
    try:
        _tbl = _gate_anchor_table()
    except Exception:  # noqa: BLE001
        _tbl = None
    if _tbl:
        return _piecewise_map(thr, _tbl)
    try:
        from backend import config as _cfg_c
        _z = float(getattr(_cfg_c, "SC_STATE_ZEN", _SC_GATE_ANCHORS[0][1]))
        _s = float(getattr(_cfg_c, "SC_STATE_STABLE", _SC_GATE_ANCHORS[1][1]))
        (n0, v0), (n1, v1) = (_SC_GATE_ANCHORS[0][0], _z), (_SC_GATE_ANCHORS[1][0], _s)
    except Exception:  # noqa: BLE001
        (n0, v0), (n1, v1) = _SC_GATE_ANCHORS
    if n1 == n0:
        return thr
    slope = (v1 - v0) / (n1 - n0)
    return max(0.0, min(1.0, v0 + (thr - n0) * slope))


def sc_stage_target(nats_value: Any) -> float:
    """阶段目标 / 策略门控的统一口径换算（2026-11-18 方案甲）。

    传入的 S_c 实测为理论层 nats 量级（生产 trace 1.4~1.8，可 >1），因此
    "P0-3 阶段表"里写的 0.5/1.5/3.0 等数字本身就是 nats 口径，不应再按
    normalized 折算——否则目标与实测不同口径，回归项恒为正、门恒成立。

    - config.SC_STAGE_TARGET_RAW_NATS=True（默认）→ 原值返回，与 S_c 同口径；
    - False → 退回 sc_gate_threshold() 折算（旧行为，仍受 SC_STAGE_SCALE 控制）。
    只读、幂等、无副作用。
    """
    try:
        raw = bool(_cfg("SC_STAGE_TARGET_RAW_NATS", True))
    except Exception:  # noqa: BLE001
        raw = True
    if raw:
        try:
            return float(nats_value)
        except (TypeError, ValueError):
            return 0.0
    return sc_gate_threshold(nats_value)


def sc_gate_scale_tag() -> Dict[str, Any]:
    """口径标注（供日志留痕，避免下游把 nats 口径值当 normalized 用）。"""
    thr = {"1.0": None, "1.5": None, "2.0": None, "2.5": None, "3.0": None}
    for k in list(thr.keys()):
        thr[k] = round(sc_gate_threshold(float(k)), 6)
    return {"scale": sc_gate_scale(),
            "relabel_enabled": bool(_cfg("SC_GATE_RELABEL_ENABLED", True)),
            "nats_to_active": thr}


# ---------------------------------------------------------------------------
# 3. 离群 / 突增 / 伪造值检测
# ---------------------------------------------------------------------------
def _median(xs: Sequence[float]) -> float:
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return 0.0
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def detect_series_anomalies(values: Iterable[Any], *, source: str = "unknown",
                            field: str = "S_c") -> List[Dict[str, Any]]:
    """对一串时序取值做离群 / 突增 / 伪造值检测，返回异常列表（不抛异常）。"""
    found: List[Dict[str, Any]] = []
    try:
        vals: List[float] = []
        for v in values or []:
            try:
                f = float(v)
            except Exception:  # noqa: BLE001
                continue
            if math.isnan(f) or math.isinf(f):
                continue
            vals.append(f)
        min_n = int(_cfg("TRUST_GUARD_MIN_SAMPLES", 8) or 8)
        if len(vals) < max(3, min_n):
            return found

        lo, hi = _limits()
        z_th = float(_cfg("TRUST_GUARD_Z_THRESH", 4.0) or 4.0)
        jump_ratio = float(_cfg("TRUST_GUARD_JUMP_RATIO", 3.0) or 3.0)

        # 伪造值①：越界（不得冒充归一化测量）
        out_of_range = [v for v in vals if v < lo or v > hi]
        if out_of_range:
            rec = report_anomaly(
                "sc_fabricated_out_of_range",
                f"{field} 序列含 {len(out_of_range)}/{len(vals)} 个越界值（越界示例 {out_of_range[-1]}）",
                "high", source=source,
                meta={"n": len(out_of_range), "total": len(vals), "sample": out_of_range[-1]})
            if rec:
                found.append(rec)

        # 伪造值②：常量僵死（长期零波动，疑似自喂回灌 / 占位）
        recent = vals[-20:]
        uniq = len(set(round(v, 6) for v in recent))
        if len(recent) >= min_n and uniq <= max(1, len(recent) // 10):
            rec = report_anomaly(
                "sc_fabricated_constant",
                f"{field} 最近 {len(recent)} 点仅 {uniq} 个不同取值（疑似僵死/占位）",
                "medium", source=source,
                meta={"window": len(recent), "unique": uniq, "value": recent[-1]})
            if rec:
                found.append(rec)

        # 伪造值③：占位值主导（0.1 等硬编码兜底值占比过高）
        placeholders = {0.1, 0.0}
        hit = sum(1 for v in recent if round(v, 6) in placeholders)
        if len(recent) >= min_n and hit >= max(3, int(len(recent) * 0.6)):
            rec = report_anomaly(
                "sc_placeholder_dominance",
                f"{field} 最近 {len(recent)} 点中 {hit} 点为占位值(0.0/0.1)",
                "medium", source=source,
                meta={"window": len(recent), "hits": hit})
            if rec:
                found.append(rec)

        # 稳健尺度（MAD）；退化为 std；再退化为 0 表示无量纲
        med = _median(vals)
        mad = _median([abs(v - med) for v in vals])
        scale = 1.4826 * mad
        if scale <= 1e-12:
            m = sum(vals) / len(vals)
            var = sum((v - m) ** 2 for v in vals) / len(vals)
            scale = math.sqrt(var)

        # 离群：稳健 z 分数（只看最近 20 点，避免历史噪声反复告警）
        if scale > 1e-12:
            for v in recent:
                z = abs(v - med) / scale
                if z > z_th:
                    rec = report_anomaly(
                        "sc_outlier",
                        f"{field}={v} 离群（稳健 z={z:.2f} > {z_th}，基线中位数={med:.4f}）",
                        "medium", source=source,
                        meta={"value": v, "z": round(z, 3), "median": round(med, 6)})
                    if rec:
                        found.append(rec)
                    break

            # 突增：相邻跳变超过 scale 的 jump_ratio 倍
            for i in range(max(1, len(vals) - 20), len(vals)):
                d = abs(vals[i] - vals[i - 1])
                if d > jump_ratio * scale and d > 1e-9:
                    rec = report_anomaly(
                        "sc_sudden_jump",
                        f"{field} 相邻跳变 {vals[i-1]:.4f}→{vals[i]:.4f}（Δ={d:.4f} > "
                        f"{jump_ratio}×scale）",
                        "medium", source=source,
                        meta={"from": vals[i - 1], "to": vals[i], "delta": round(d, 6)})
                    if rec:
                        found.append(rec)
                    break
        return found
    except Exception:  # noqa: BLE001
        return found


# ---------------------------------------------------------------------------
# 4. 原文落盘脱敏
# ---------------------------------------------------------------------------
def is_redacted(text: Any) -> bool:
    return isinstance(text, str) and text.startswith(_REDACT_PREFIX)


def redact_text(text: Any, *, min_chars: Optional[int] = None,
                source: str = "unknown") -> Any:
    """长自由文本落盘前脱敏为 ``[REDACTED sha256:.. len:N]``；短文本/枚举保持原样。"""
    try:
        if not isinstance(text, str) or not text:
            return text
        if not guard_enabled():
            return text
        if not bool(_cfg("REDACT_RAW_TEXT_ENABLED", True)):
            return text
        if is_redacted(text):
            return text
        th = int(_cfg("REDACT_MIN_CHARS", 40) or 40)
        if min_chars is not None:
            th = int(min_chars)
        if len(text) <= th:
            return text
        digest = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]
        return "%ssha256:%s len:%d]" % (_REDACT_PREFIX, digest, len(text))
    except Exception:  # noqa: BLE001
        try:
            return str(text)
        except Exception:  # noqa: BLE001
            return ""


# ---------------------------------------------------------------------------
# 敏感信息掩码（2026-09-10 补齐对话历史 / 失败经验的脱敏漏点）
#
# 与 redact_text 的分工：
#   * redact_text      —— 长自由文本整体替换为哈希，用于"演化/指标"类落盘，
#                         目的是不留原文；但会**破坏可读性**。
#   * redact_sensitive —— 只抹掉凭据与个人身份信息（API Key / Token / 私钥 /
#                         手机号 / 邮箱 / 身份证），保留对话本身可读可续接。
# 对话历史（data/chat_history.jsonl，会被重新读回作为上下文）与失败经验
# （memory/failure_experience.jsonl，会被读回注入规划 prompt）绝不能用哈希版，
# 否则等于把上下文和教训一起清空，所以统一改用本函数掩码后落盘。
# ---------------------------------------------------------------------------
_MASK = "***"

_SENSITIVE_RULES: tuple[tuple[re.Pattern[str], Any], ...] = (
    # PEM 私钥块
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
                r"-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
     "[REDACTED_PRIVATE_KEY]"),
    # 常见厂商 Key 前缀
    (re.compile(r"\b(?:sk|rk|pk)-(?:ant-)?[A-Za-z0-9_\-]{12,}\b"), "«REDACTED_KEY»"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "«REDACTED_KEY»"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"), "«REDACTED_KEY»"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "«REDACTED_KEY»"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"), "«REDACTED_KEY»"),
    # Bearer / Authorization 头
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/=]{12,}"), r"\1 " + _MASK),
    # key=value 形式的凭据
    (re.compile(r"(?i)\b(api[_\-\s]?key|apikey|access[_\-\s]?(?:key|token)|"
                r"refresh[_\-\s]?token|secret|app[_\-\s]?secret|client[_\-\s]?secret|"
                r"password|passwd|pwd|token)\b\s*[:=：]\s*[\"']?"
                r"([^\s\"',;，。]{6,})[\"']?"), r"\1=" + _MASK),
)

# PII：手机号 / 身份证 / 邮箱
_PII_RULES: tuple[tuple[re.Pattern[str], Any], ...] = (
    (re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)"), r"\1****\2"),
    (re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)"), r"\1********\2"),
    (re.compile(r"\b([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*"
                r"@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b"), r"\1***@\2"),
)


def redact_sensitive(text: Any, *, source: str = "unknown") -> Any:
    """对自由文本做**敏感信息掩码**：只抹掉凭据与 PII，保留文本其余内容。

    幂等（重复调用结果不变）、绝不抛异常（异常时原样返回），供对话历史 /
    失败经验等"需要读回继续使用"的链路落盘前调用。
    """
    try:
        if not isinstance(text, str) or not text:
            return text
        if not guard_enabled():
            return text
        if not bool(_cfg("REDACT_SENSITIVE_ENABLED", True)):
            return text
        out = text
        for pattern, repl in _SENSITIVE_RULES + _PII_RULES:
            try:
                out = pattern.sub(repl, out)
            except Exception:  # noqa: BLE001
                continue
        return out
    except Exception:  # noqa: BLE001
        try:
            return str(text)
        except Exception:  # noqa: BLE001
            return ""




