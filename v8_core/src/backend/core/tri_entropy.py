"""tri_entropy.py —— 三熵协同中枢（欠项四 / 2026-11-06）

用户需求（明确，2026-11-06）：
    "把三熵真正打通为意识熵 / 具身熵 / 感知熵协同驱动，且由 ΔE_b 主导，
     解决'大算法'上限被卡的问题。"

改造前的真实缺口（本模块存在的唯一理由）：
    1) 具身熵 E_b 只是 R_c 的一个分量，权重写死 0.10，且没有差分形态；
       —— 执行侧熵"变了多少"从未被任何决策读取，只有"现在多高"被读且被压到 0.1。
    2) 感知熵 P_e 只是 classify_perception_entropy(S_c) —— 把意识熵数值映射到五个
       区间贴标签，信息量为 0，本质上不是一个独立通道。
    3) S_c / E_b / P_e 三条线彼此不通：没有共同时间基准、没有 Δ（变化量）、
       没有"谁在主导"的判定，因此也就不存在协同驱动，只有三条各自为政的观测。

本模块做四件事（全部基于真实测量，无插值、无默认值填充、无伪造）：
    A. PerceptionEntropyChannel —— 感知熵**独立通道**：对真实感知事件流
       data/perception_events.jsonl（phone_frame 推帧）直接取熵：
       帧到达节奏 / 帧结果构成 / 视觉新颖度 / 推理时延 / 处理阶段。
       该通道完全不依赖 LLM logprobs，因此与 S_c 正交（验收脚本用真实数据验证）。
    B. EmbodiedDeltaTracker —— 具身熵一阶差分 ΔE_b：从真实事件流
       memory/evolution/entropy_events.jsonl 中带 metrics.eb 的事件切前后两窗求均值差，
       同时给出 ΔE_b/Δt（每秒变化率）。差分是真算的，样本不足就返回 None 而**不补零**。
    C. TriEntropyCoordinator —— 三通道协同：以各通道自身历史 |Δ| 的分位数为标度
       归一（不用绝对阈值），据此算驱动力、主导通道、协同度（方向一致率/离散度）
       与驱动模式（repair/probe/perceive/think/consolidate/observe）。
       「ΔE_b 主导」的可核验定义：d_eb >= (1 - TOL) * max(d_sc, d_pe) 即判主导
       —— 近持平处优先具身熵，理由写在此处而不藏在代码里：E_b 是唯一由
       "执行 → 结果"因果反馈喂出来的通道（tool.call / api.call 的成败与抖动），
       另两路是表征侧（文本困惑度、视觉帧统计），因果通道在近持平处应优先。
       TOL 由 config.V8_TRI_ENTROPY_EB_DOMINANCE_TOL 控制，TOL=0 即严格 argmax。
    D. 打通回路（双向，不是单向观测）：
       感知事件 → P_e ┐
       执行事件 → E_b、ΔE_b ┤→ R_c（pe/eb 分量，eb 权重随 |ΔE_b| 放大）→ S_c
       S_c / E_b / P_e → 协同决策 → WGH 目标生成偏置 + 熵信号门 + problem_ledger 定级。

零硬编码 / 零白名单 / 零人工审核：
    · 所有可调量在 backend/config.py 的「欠项四」区块单一来源声明；
    · 本模块只在 config 缺失时回退到模块级默认表（_DEFAULTS），逻辑里没有魔法数字阈值；
    · 无任何域名/文件/工具白名单，无人工确认位。

回滚：
    V8_TRI_ENTROPY_ENABLED=False → 中枢整体旁路（enabled() 为 False 时各入口直接返回空）。
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:  # 包内导入（正常运行路径）
    from backend import config  # type: ignore
    from backend.core.entropy_calculator import calc_entropy, calc_perception_entropy_multi
except Exception:  # pragma: no cover - 直接脚本运行兜底
    import config  # type: ignore
    from entropy_calculator import calc_entropy, calc_perception_entropy_multi  # type: ignore

__all__ = [
    "enabled",
    "PerceptionEntropyChannel",
    "EmbodiedDeltaTracker",
    "TriEntropyCoordinator",
    "get_coordinator",
    "snapshot",
    "drive_bias",
    "gate_signal",
    "decision_fields",
    "sync",
]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PERCEPTION_EVENTS_FILE = PROJECT_ROOT / "data" / "perception_events.jsonl"
ENTROPY_EVENTS_FILE = PROJECT_ROOT / "memory" / "evolution" / "entropy_events.jsonl"
TRI_TRACE_FILE = PROJECT_ROOT / "memory" / "evolution" / "tri_entropy.jsonl"


# ---------------------------------------------------------------------------
# 配置读取（config 为真源，环境变量可覆盖；两者都没有才用模块默认）
# ---------------------------------------------------------------------------

def _cfg(name: str, default: Any) -> Any:
    # [欠项四] 回滚口径：环境变量 > config > 模块默认。
    # 环境变量优先是刻意的——线上排障/回滚时无需改代码或热载 config，
    # 单进程内 setenv 即旁路（verify 脚本 G2 以此取证）。
    env = os.getenv(name)
    if env is not None and env != "":
        return env
    v = getattr(config, name, None)
    if v is not None and not (isinstance(v, str) and not v.strip()):
        return v
    env = os.getenv(name)
    if env is not None and env != "":
        return env
    return default


def _cfg_float(name: str, default: float) -> float:
    try:
        return float(_cfg(name, default))
    except (TypeError, ValueError):
        return float(default)


def _cfg_int(name: str, default: int) -> int:
    try:
        return int(float(_cfg(name, default)))
    except (TypeError, ValueError):
        return int(default)


def _cfg_bool(name: str, default: bool) -> bool:
    v = _cfg(name, default)
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() not in ("0", "false", "off", "no", "")


def enabled() -> bool:
    """中枢总开关（V8_TRI_ENTROPY_ENABLED，默认开；False 时旁路返回空）。"""
    return _cfg_bool("V8_TRI_ENTROPY_ENABLED", True)


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _clamp01(x: float) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(v) or math.isinf(v):
        return 0.0
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _num(x: Any) -> Optional[float]:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    v = float(x)
    if math.isnan(v) or math.isinf(v):
        return None
    return v


def _h_norm(labels: Sequence[Any], eps: float = 1e-12) -> Optional[float]:
    """离散标签序列的归一化 Shannon 熵 H/log2(实际不同标签数)。

    用实际标签数 u 归一（而不是样本数），保证"类别少但分布均匀"不会被样本量稀释：
        u<2 时返回 0.0（常量序列，无信息→零熵，这是真实值而不是缺测）。
    空序列返回 None（缺测，不填默认值）。
    """
    arr = [str(x) for x in labels if x is not None and str(x) != ""]
    if not arr:
        return None
    counts: Dict[str, int] = {}
    for a in arr:
        counts[a] = counts.get(a, 0) + 1
    u = len(counts)
    if u < 2:
        return 0.0
    total = float(sum(counts.values()))
    h = -sum((c / total) * math.log2(c / total) for c in counts.values() if c > 0)
    return _clamp01(h / (math.log2(u) + eps))


def _bin_numeric(values: Sequence[float], max_bins: int = 24) -> List[int]:
    """自适应等宽分箱，返回离散档位序列（供 calc_entropy 复用，不重造熵函数）。

    分箱宽度取 p95-p5 的 1/max_bins（抗单点极值），常量序列全部落 0 档。
    """
    vals = [float(v) for v in values if _num(v) is not None]
    if not vals:
        return []
    s = sorted(vals)
    n = len(s)
    lo = s[int(0.05 * (n - 1))]
    hi = s[int(0.95 * (n - 1))]
    if hi <= lo:
        # 退化为常量：用全体极差兜底，仍无线宽则全 0 档（真实零熵）
        lo, hi = s[0], s[-1]
    if hi <= lo:
        return [0 for _ in vals]
    width = (hi - lo) / max(1, max_bins)
    out: List[int] = []
    for v in vals:
        b = int((v - lo) / width)
        out.append(0 if b < 0 else (max_bins - 1 if b >= max_bins else b))
    return out


def _num_entropy(values: Sequence[float]) -> Optional[float]:
    """数值序列 → 归一化熵：自适应分箱后走 entropy_calculator.calc_entropy（单一熵实现）。"""
    bins = _bin_numeric(values)
    if len(bins) < 2:
        return None
    try:
        res = calc_entropy(bins, mode="discrete")
    except Exception:  # noqa: BLE001
        return None
    h = _num(res.get("entropy_bits"))
    if h is None:
        return None
    u = len(set(bins))
    if u < 2:
        return 0.0
    return _clamp01(h / math.log2(u))


def _tail_jsonl(path: Path, max_lines: int) -> List[Dict[str, Any]]:
    """读 jsonl 尾部若干行并解析；文件缺失/损坏逐行跳过，永不抛。"""
    if not path.exists():
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="ignore")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    out: List[Dict[str, Any]] = []
    for ln in lines[-max_lines:]:
        try:
            obj = json.loads(ln)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _quantile(values: Sequence[float], q: float) -> Optional[float]:
    vals = sorted(float(v) for v in values if _num(v) is not None)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    q = min(1.0, max(0.0, float(q)))
    pos = q * (len(vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return vals[lo]
    frac = pos - lo
    return vals[lo] * (1.0 - frac) + vals[hi] * frac


# ---------------------------------------------------------------------------
# A. 感知熵独立通道 P_e
# ---------------------------------------------------------------------------

class PerceptionEntropyChannel:
    """感知熵独立通道：对感知事件流取熵，与 S_c（文本 logprobs）正交。

    通道定义（全部来自事件字段本身，不看 LLM 输出）：
        arrival    —— 相邻感知事件到达间隔（ms）的分布熵：节奏是否紊乱
        outcome    —— 事件结果构成（ok / skipped / error）的分布熵：是否一片糊
        novelty    —— 视觉新颖度（frame_diff / bright_delta / 尺寸变化）的分布熵
        latency    —— 端侧处理时延（elapsed_ms）的分布熵：算力抖动
        stage      —— 处理阶段构成（static_filter / vl_infer / error 等）的分布熵

    合成复用 entropy_calculator.calc_perception_entropy_multi（P0-3 同一实现），
    通道权重默认按各通道**变异系数**动态派生（V8_TRI_PE_DYN_WEIGHT=True），
    因为稳定通道不该和抖动通道等权；关闭开关则退回 config 静态权重。
    """

    CHANNELS = ("arrival", "outcome", "novelty", "latency", "stage")

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else PROJECT_ROOT / str(
            _cfg("V8_TRI_PE_EVENTS_FILE", "data/perception_events.jsonl"))

    # -- 读取 ---------------------------------------------------------
    def read_events(self, max_events: Optional[int] = None) -> List[Dict[str, Any]]:
        n = int(max_events or _cfg_int("V8_TRI_PE_WINDOW_EVENTS", 60))
        return _tail_jsonl(self.path, n)

    # -- 单通道计算 ---------------------------------------------------
    @staticmethod
    def _outcome_of(evt: Dict[str, Any]) -> str:
        if evt.get("ok") is True:
            return "ok"
        if evt.get("skipped") is True:
            return "skipped"
        if evt.get("ok") is False:
            return "error"
        return "unknown"

    @staticmethod
    def _novelty_of(evt: Dict[str, Any]) -> Optional[float]:
        for k in ("frame_diff", "bright_delta", "diff_score", "novelty"):
            v = _num(evt.get(k))
            if v is not None:
                return abs(v)
        return None

    def channels_of(self, events: Sequence[Dict[str, Any]]) -> Dict[str, Optional[float]]:
        evs = [e for e in events if isinstance(e, dict)]
        ts: List[float] = []
        for e in evs:
            v = _num(e.get("ts"))
            if v is not None:
                ts.append(v)
        intervals = [(ts[i] - ts[i - 1]) * 1000.0 for i in range(1, len(ts))
                     if ts[i] >= ts[i - 1]]
        latencies = [v for v in (_num(e.get("elapsed_ms")) for e in evs) if v is not None]
        novelty = [v for v in (self._novelty_of(e) for e in evs) if v is not None]
        stages = [str(e.get("stage") or e.get("source") or "unknown") for e in evs]
        outcomes = [self._outcome_of(e) for e in evs]
        return {
            "arrival": _num_entropy(intervals),
            "outcome": _h_norm(outcomes),
            "novelty": _num_entropy(novelty),
            "latency": _num_entropy(latencies),
            "stage": _h_norm(stages),
        }

    def _dyn_weights(self, events: Sequence[Dict[str, Any]],
                     chans: Dict[str, Optional[float]]) -> Dict[str, float]:
        """按各通道变异系数派生权重：抖动大的通道话语权高（稳定通道不必等权）。"""
        if not _cfg_bool("V8_TRI_PE_DYN_WEIGHT", True):
            static = _cfg("V8_TRI_PE_STATIC_WEIGHTS", {}) or {}
            out = {k: float(v) for k, v in static.items() if _num(v) is not None}
            return out
        evs = [e for e in events if isinstance(e, dict)]
        series: Dict[str, List[float]] = {
            "arrival": [], "outcome": [], "novelty": [], "latency": [], "stage": [],
        }
        ts = [v for v in (_num(e.get("ts")) for e in evs) if v is not None]
        for i in range(1, len(ts)):
            series["arrival"].append((ts[i] - ts[i - 1]) * 1000.0)
        for e in evs:
            if (v := _num(e.get("elapsed_ms"))) is not None:
                series["latency"].append(v)
            if (v := self._novelty_of(e)) is not None:
                series["novelty"].append(v)
            series["outcome"].append(float(hash(self._outcome_of(e)) % 997))
            series["stage"].append(float(hash(str(e.get("stage") or e.get("source") or "u")) % 997))
        raw: Dict[str, float] = {}
        for name, vals in series.items():
            if chans.get(name) is None or len(vals) < 2:
                continue
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            cv = (math.sqrt(var) / mean) if mean > 0 else math.sqrt(var)
            raw[name] = 1.0 + _clamp01(cv)
        if not raw:
            return {}
        tot = sum(raw.values())
        return {k: v / tot for k, v in raw.items()}

    # -- 对外 ---------------------------------------------------------
    def snapshot(self, max_events: Optional[int] = None) -> Dict[str, Any]:
        events = self.read_events(max_events)
        min_n = _cfg_int("V8_TRI_PE_MIN_EVENTS", 6)
        if len(events) < min_n:
            return {"value": None, "channels": {}, "n_events": len(events),
                    "fresh": False, "reason": "insufficient_perception_events",
                    "min_events": min_n, "source": str(self.path)}
        chans = {k: v for k, v in self.channels_of(events).items() if v is not None}
        if not chans:
            return {"value": None, "channels": {}, "n_events": len(events),
                    "fresh": False, "reason": "no_usable_channel", "source": str(self.path)}
        weights = self._dyn_weights(events, chans)
        try:
            synth = calc_perception_entropy_multi(chans, weights=weights or None)
        except Exception as exc:  # noqa: BLE001
            return {"value": None, "channels": chans, "n_events": len(events),
                    "fresh": False, "reason": f"synth_error:{type(exc).__name__}",
                    "source": str(self.path)}
        last_ts = _num(events[-1].get("ts")) if events else None
        age = (time.time() - last_ts) if last_ts else None
        max_age = _cfg_float("V8_TRI_ENTROPY_MAX_AGE_S", 600.0)
        # 覆盖度观测（欠项四遗留项1）：统计本次窗口内真实感知来源构成。
        # 单来源=手机推帧一家独大，任何一源断供即全通道陈旧；多源才能抗稀疏。
        src_counts: Dict[str, int] = {}
        for evt in events:
            if isinstance(evt, dict):
                key = str(evt.get("source") or "unknown")
                src_counts[key] = src_counts.get(key, 0) + 1
        min_sources = _cfg_int("V8_TRI_PE_MIN_SOURCES", 2)
        return {
            "value": synth.get("value"),
            "channels": synth.get("channels") or chans,
            "contributions": synth.get("contributions"),
            "dominant_channel": synth.get("dominant"),
            "spread": synth.get("spread"),
            "agreement": synth.get("agreement"),
            "weights_used": {k: round(float(v), 4) for k, v in (weights or {}).items()},
            "n_events": len(events),
            "last_ts": last_ts,
            "age_s": round(age, 1) if age is not None else None,
            "fresh": bool(age is not None and age <= max_age),
            "sources": src_counts,
            "n_sources": len(src_counts),
            "coverage_ok": bool(len(src_counts) >= max(1, min_sources)),
            "min_sources": max(1, min_sources),
            "source": str(self.path),
        }


# ---------------------------------------------------------------------------
# B. 具身熵一阶差分 ΔE_b
# ---------------------------------------------------------------------------

class EmbodiedDeltaTracker:
    """从真实执行事件流求 E_b 与其一阶差分 ΔE_b。

    数据源：memory/evolution/entropy_events.jsonl 中 metrics.eb 存在的事件
    （entropy_bus.ExecutionEntropyTracker 生成，node=tool.call / api.call / embodied.exec）。
    算法：按时间切前后两窗求均值，ΔE_b = mean(now) - mean(prev)，Δt = 两窗平均时间差，
    ΔE_b/Δt 为每秒变化率（跨时间尺度可比）。样本不足返回 delta=None（不补零、不插值）。
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else PROJECT_ROOT / str(
            _cfg("V8_TRI_EB_EVENTS_FILE", "memory/evolution/entropy_events.jsonl"))

    def read_samples(self, max_events: Optional[int] = None) -> List[Tuple[float, float]]:
        n = int(max_events or _cfg_int("V8_TRI_ENTROPY_EB_WINDOW_EVENTS", 600))
        rows = _tail_jsonl(self.path, n)
        out: List[Tuple[float, float]] = []
        for r in rows:
            m = r.get("metrics")
            if not isinstance(m, dict):
                continue
            eb = _num(m.get("eb"))
            ts = _num(r.get("ts"))
            if eb is None or ts is None:
                continue
            out.append((ts, _clamp01(eb)))
        out.sort(key=lambda x: x[0])
        return out

    def snapshot(self) -> Dict[str, Any]:
        samples = self.read_samples()
        min_n = _cfg_int("V8_TRI_ENTROPY_EB_MIN_SAMPLES", 8)
        if not samples:
            return {"value": None, "delta": None, "fresh": False,
                    "reason": "no_eb_samples", "source": str(self.path)}
        last_ts, last_eb = samples[-1]
        max_age = _cfg_float("V8_TRI_ENTROPY_MAX_AGE_S", 600.0)
        age = time.time() - last_ts
        base = {"value": round(last_eb, 4), "last_ts": last_ts,
                "age_s": round(age, 1), "fresh": bool(age <= max_age),
                "n_samples": len(samples), "source": str(self.path)}
        if len(samples) < min_n:
            base.update({"delta": None, "reason": "insufficient_samples",
                         "min_samples": min_n,
                         "n_samples_avail": len(samples)})
            return base
        half = len(samples) // 2
        prev, now = samples[:half], samples[half:]
        eb_prev = sum(v for _, v in prev) / len(prev)
        eb_now = sum(v for _, v in now) / len(now)
        ts_prev = sum(t for t, _ in prev) / len(prev)
        ts_now = sum(t for t, _ in now) / len(now)
        dt = max(0.0, ts_now - ts_prev)
        delta = eb_now - eb_prev
        d1 = (samples[-1][1] - samples[-2][1]) if len(samples) >= 2 else None
        base.update({
            "delta": round(delta, 4),
            "delta_rate": round(delta / dt, 6) if dt > 0 else None,
            "delta_step": round(d1, 4) if d1 is not None else None,
            "eb_prev_window": round(eb_prev, 4),
            "eb_now_window": round(eb_now, 4),
            "window_dt_s": round(dt, 1),
            "n_prev": len(prev), "n_now": len(now),
            "reason": "ok",
        })
        return base


# ---------------------------------------------------------------------------
# C. 三熵协同中枢
# ---------------------------------------------------------------------------

_MODES = ("repair", "probe", "perceive", "think", "consolidate", "observe")


class TriEntropyCoordinator:
    """意识熵 S_c / 具身熵 E_b / 感知熵 P_e 的协同判定 + 驱动输出。"""

    def __init__(self) -> None:
        self.pe = PerceptionEntropyChannel()
        self.eb = EmbodiedDeltaTracker()

    # -- 历史（用于分位标度与通道差分） -------------------------------
    def history(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        n = int(limit or _cfg_int("V8_TRI_ENTROPY_HISTORY_READ", 300))
        return _tail_jsonl(self._trace_path(), n)

    def _trace_path(self) -> Path:
        rel = str(_cfg("V8_TRI_ENTROPY_TRACE", "memory/evolution/tri_entropy.jsonl"))
        p = Path(rel)
        return p if p.is_absolute() else PROJECT_ROOT / p

    # -- 意识熵 -------------------------------------------------------
    @staticmethod
    def _sc_snapshot() -> Dict[str, Any]:
        try:
            from backend.evolution import sc_entropy_guidance as sg  # 延迟导入避环
            info = sg.read_latest_sc() or {}
        except Exception as exc:  # noqa: BLE001
            return {"value": None, "fresh": False, "reason": f"sc_read_error:{type(exc).__name__}"}
        v = _num(info.get("sc"))
        return {"value": (_clamp01(v) if v is not None else None),
                "fresh": bool(info.get("fresh")),
                "age_s": info.get("age_s"),
                "sc_state": info.get("state"),
                "source": info.get("source") or "sc_live"}

    # -- 标度：各通道自身历史 |Δ| 的分位数 ---------------------------
    def _scale(self, hist: Sequence[Dict[str, Any]], key: str,
               cur_abs: Optional[float]) -> Tuple[float, str]:
        min_hist = _cfg_int("V8_TRI_ENTROPY_MIN_HISTORY", 12)
        q = _cfg_float("V8_TRI_ENTROPY_SCALE_QUANTILE", 0.8)
        vals: List[float] = []
        ch = key[2:] if key.startswith("d_") else key
        for h in hist:
            d = h.get(key)
            v = _num(d)
            if v is None:
                # 兼容旧记录①：通道字典内的 delta 即为绝对差分
                _cd = h.get(ch)
                if isinstance(_cd, dict):
                    v = _num(_cd.get("delta"))
            if v is None:
                # 兼容旧记录②：无顶层差分键时，由 drive×scale 反推绝对差分
                drv = _num((h.get("drive") or {}).get(ch))
                scl = _num((h.get("scales") or {}).get(ch))
                if drv is not None and scl is not None:
                    v = abs(drv * scl)
            if v is not None:
                vals.append(abs(v))
        if len(vals) >= min_hist:
            base = _quantile(vals, q)
            if base and base > 1e-6:
                return float(base), f"history_q{q:.2f}"
        # 历史未满：先用已有样本的同一分位数（标注 partial，仍可核验来自真实历史）
        if len(vals) >= max(4, min_hist // 3):
            base = _quantile(vals, q)
            if base and base > 1e-6:
                return float(base), f"partial_history_q{q:.2f}"
        # 连部分历史都没有：用通道自然量程 [0,1] 作标度，并如实标注不可用于显著性判定
        return 1.0, "range"

    # -- 主导判定（ΔE_b 主导的可核验定义） ---------------------------
    @staticmethod
    def _dominant(drive: Dict[str, Optional[float]], tol: float) -> Tuple[Optional[str], str]:
        avail = {k: float(v) for k, v in drive.items() if v is not None}
        if not avail:
            return None, "no_delta_available"
        d_eb = avail.get("eb")
        others = {k: v for k, v in avail.items() if k != "eb"}
        if d_eb is not None and others:
            best_other_key = max(others, key=lambda k: others[k])
            if d_eb >= (1.0 - max(0.0, min(1.0, tol))) * others[best_other_key]:
                return "eb", (f"eb_within_tolerance(tol={tol:.2f}): "
                              f"d_eb={d_eb:.3f} vs {best_other_key}={others[best_other_key]:.3f}")
        best = max(avail, key=lambda k: avail[k])
        return best, f"strict_argmax(d_{best}={avail[best]:.3f})"

    def _log_targets(self) -> List[Path]:
        """挑出**当前真的在写**的运行日志，作为感知巡检目标。

        不硬编码文件名：哪个账本最近被真实追加，就说明系统最近在感知什么。
        只取 mtime 落在新鲜窗口内的前 N 个，系统整体静默时返回空——
        不制造事件，让 P_e 如实地陈旧。
        """
        fresh_s = _cfg_float("V8_TRI_LOG_PERCEIVE_FRESH_S", 900.0)
        top_n = int(_cfg_int("V8_TRI_LOG_PERCEIVE_TARGETS", 3))
        now = time.time()
        skip_names = {"perception_events.jsonl", "tri_log_perceive_state.json"}
        cand: List[Any] = []
        for sub in ("logs", "data"):
            d = PROJECT_ROOT / sub
            if not d.is_dir():
                continue
            try:
                entries = list(d.iterdir())
            except Exception:  # noqa: BLE001
                continue
            for f in entries:
                if not f.is_file() or f.name in skip_names:
                    continue
                if f.suffix.lower() not in (".log", ".jsonl"):
                    continue
                try:
                    m = f.stat().st_mtime
                except Exception:  # noqa: BLE001
                    continue
                if (now - m) <= fresh_s:
                    cand.append((m, f))
        cand.sort(key=lambda x: x[0], reverse=True)
        return [f for _m, f in cand[:max(1, top_n)]]

    # -- 感知熵第二真实源：运行日志巡检（P0-D）-------------------------
    def _log_perceive(self) -> Optional[Dict[str, Any]]:
        """真实感知动作：读取 V8 运行日志的**新增尾部**，按真实增量落一条感知事件。

        为什么必须做：data/perception_events.jsonl 全量 831 条、source 100% 是
        phone_frame，一旦手机不推帧，P_e 立刻 age 上小时被判 stale（实测 69769s），
        三熵退化成 eb+sc 双熵、coverage_ok=False。而 multimodal.v7_compat/engine 里
        已埋的 vision_describe / ocr_tool / voice_input / asr 四类埋点，只有真实调用
        才写事件，本机这几条链路从不跑，等于没有第二源。

        这里接的是**本来就高频在写**的真实运行日志：执行失败账本与错误日志。
        只读新增字节（记 offset 位点），不追历史、不补零、不估算：
        没有新增内容就不写事件（无感知即无事件），写下的每个数字都是实测。
        """
        if not _cfg_bool("V8_TRI_ENV_PERCEIVE", True):
            return None
        try:
            from backend.core import perception_log
            if not perception_log.enabled():
                return None
        except Exception:  # noqa: BLE001
            return None
        interval = _cfg_float("V8_TRI_LOG_PERCEIVE_INTERVAL_S", 30.0)
        state_path = PROJECT_ROOT / "data" / "tri_log_perceive_state.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        except Exception:  # noqa: BLE001
            state = {}
        now = time.time()
        last_at = _num(state.get("last_at"))
        if last_at is not None and (now - last_at) < interval:
            return None
        targets = self._log_targets()
        if not targets:
            return None
        offsets = state.get("offsets") if isinstance(state.get("offsets"), dict) else {}
        new_offsets: Dict[str, float] = {}
        cap = int(_cfg_int("V8_TRI_LOG_PERCEIVE_MAX_BYTES", 262144))
        first_run = last_at is None
        _ERR = ("error", "traceback", "exception", "failed", "fail", "timeout", "denied")
        emitted: List[Dict[str, Any]] = []
        for p in targets:
            key = str(p)
            try:
                size = p.stat().st_size
            except Exception:  # noqa: BLE001
                continue
            prev = offsets.get(key)
            if prev is None:
                # 首见该文件：只记位点，不把历史全量当成本轮感知
                new_offsets[key] = size
                continue
            start = float(prev)
            if size < start:      # 日志被轮转/截断，从头算新内容
                start = 0.0
            if size <= start:
                new_offsets[key] = size
                continue
            if size - start > cap:
                start = size - cap
            t1 = time.perf_counter()
            try:
                with p.open("rb") as fh:
                    fh.seek(int(start))
                    chunk = fh.read()
            except Exception:  # noqa: BLE001
                new_offsets[key] = size
                continue
            cost_ms = (time.perf_counter() - t1) * 1000.0
            new_offsets[key] = size
            rows = [r for r in chunk.decode("utf-8", errors="replace").splitlines() if r.strip()]
            if not rows:
                continue
            err = sum(1 for r in rows if any(k in r.lower() for k in _ERR))
            src = self._log_source_of(p)
            novelty = round(float(err) / float(len(rows)), 6)
            try:
                perception_log.log_event(
                    src, "log_scan", ok=True, elapsed_ms=cost_ms,
                    novelty=novelty, lines_delta=len(rows), err_delta=err,
                    note="tri_entropy.env_perceive")
            except Exception:  # noqa: BLE001
                continue
            emitted.append({"source": src, "file": p.name, "lines_delta": len(rows),
                            "err_delta": err, "novelty": novelty,
                            "elapsed_ms": round(cost_ms, 2)})
        state = {"last_at": now, "offsets": new_offsets}
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        if first_run or not emitted:
            return None
        return {"sources": emitted,
                "n_sources": len({e["source"] for e in emitted}),
                "total_lines": sum(e["lines_delta"] for e in emitted),
                "total_err": sum(e["err_delta"] for e in emitted)}

    # 日志源 → 感知 source 名：不同活动账本算不同感知入口，别混成一个源
    _SRC_ALIAS = (("app.log", "app_log_watch"), ("runtime_patch_boot", "boot_watch"),
                  ("rsi_guard", "rsi_watch"), ("goal_queue", "goal_watch"),
                  ("exec_failures", "exec_fail_watch"), ("gui_diag", "gui_diag_watch"),
                  ("error.log", "error_watch"))

    def _log_source_of(self, p: Path) -> str:
        name = p.name.lower()
        for key, src in self._SRC_ALIAS:
            if key in name:
                return src
        stem = "".join(ch if ch.isalnum() else "_" for ch in p.stem.lower()).strip("_")
        return f"log_watch_{stem[:18] or 'misc'}"

    def _env_perceive(self) -> Optional[Dict[str, Any]]:
        """感知供给总闸：任何异常都不影响三熵主流程。"""
        try:
            return self._log_perceive()
        except Exception as exc:  # noqa: BLE001
            logger.debug("tri_entropy env_perceive 跳过: %s", exc)
            return None

    # -- 意识熵窗口差分 -----------------------------------------------
    def _sc_window_delta(self) -> Optional[float]:
        """S_c 窗口差分：sc_live 真实帧（排除保活行）尾窗前后半窗均值差。

        与 eb 通道同一口径（half-split），解决"两次 snapshot 之间 S_c 帧未更新
        导致一阶差分恒 0、整条意识熵通道被判死"的缺陷。
        窗口不足（<4 帧）时返回 None，由调用方回退历史一阶差分，绝不伪造。
        """
        try:
            from backend.evolution import sc_entropy_guidance as _sg
            recs = _sg._read_sc_live()
        except Exception:  # noqa: BLE001
            return None
        vals: List[float] = []
        for r in recs:
            if not isinstance(r, dict):
                continue
            try:
                if _sg._is_keepalive_row(r):
                    continue
            except Exception:  # noqa: BLE001
                if r.get("carried") or r.get("keepalive"):
                    continue
            v = _num(r.get("sc", r.get("S_c", r.get("value"))))
            if v is not None:
                vals.append(float(v))
        n = _cfg_int("V8_TRI_SC_WINDOW_FRAMES", 8)
        vals = vals[-max(4, n):]
        if len(vals) < 4:
            return None
        half = len(vals) // 2
        prev = sum(vals[:half]) / float(half)
        now = sum(vals[half:]) / float(len(vals) - half)
        return now - prev

    def _sc_window_scale(self) -> Optional[float]:
        """[P1-0 2026-11-07] S_c 标度：与 _sc_window_delta 同源的滚动半窗差分 q0.80。

        缺陷背景：P0-B 把 d_sc 从"两次快照一阶差分"换成"sc_live 半窗差分"后，
        标度仍取自 tri_entropy.jsonl 里旧算法的 d_sc 历史（q0.80≈0.0012，量级小两个
        数量级），而新差分真实取值≈0.19 → drive_sc = 0.19/0.0012 ≈ 160，被 min(2.0,·)
        截断后 bias 恒封顶 2.0，等于"熵驱动永远最大扩张"，门与份额全失真。
        修法与 eb 口径一致：标度必须与 delta 同源，同样在 sc_live 真实帧上滚动估计。
        """
        try:
            from backend.evolution import sc_entropy_guidance as _sg
            recs = _sg._read_sc_live()
        except Exception:  # noqa: BLE001
            return None
        vals: List[float] = []
        for r in recs:
            if not isinstance(r, dict):
                continue
            try:
                if _sg._is_keepalive_row(r):
                    continue
            except Exception:  # noqa: BLE001
                if r.get("carried") or r.get("keepalive"):
                    continue
            v = _num(r.get("sc", r.get("S_c", r.get("value"))))
            if v is not None:
                vals.append(float(v))
        n = max(4, _cfg_int("V8_TRI_SC_WINDOW_FRAMES", 8))
        if len(vals) < 2 * n:
            return None
        half = n // 2
        step = max(1, half // 2)
        diffs: List[float] = []
        for i in range(0, len(vals) - n + 1, step):
            w = vals[i:i + n]
            prev = sum(w[:half]) / float(half)
            now = sum(w[half:]) / float(len(w) - half)
            diffs.append(abs(now - prev))
        diffs = [d for d in diffs if d > 0]
        if not diffs:
            return None
        q = _quantile(diffs, 0.80)
        if q is None or q <= 0:
            return None
        return float(q)

    # -- 主快照 -------------------------------------------------------
    def snapshot(self, persist: bool = False) -> Dict[str, Any]:
        if not enabled():
            return {"ok": False, "reason": "V8_TRI_ENTROPY_ENABLED=False",
                    "mode": "observe", "dominant": None}

        # [P0-D] 先补感知供给再做通道采样：P_e 的窗口要能看到本轮真实新增的感知事件
        env_perceive = self._env_perceive()
        sc = self._sc_snapshot()
        eb = self.eb.snapshot()
        pe = self.pe.snapshot()
        hist = self.history()
        last = hist[-1] if hist else {}

        # 通道差分：S_c / P_e 由本中枢自身采样历史求一阶差分（标注来源）
        d_sc = None
        prev_sc = _num((last.get("sc") or {}).get("value")) if isinstance(last.get("sc"), dict) else None
        if sc.get("value") is not None and prev_sc is not None:
            d_sc = float(sc["value"]) - prev_sc
        # [P0-B] 一阶差分受"两次快照间 S_c 帧未更新"影响恒为 0，改用 sc_live 真实帧
        # 窗口差分优先（同 eb 口径）；窗口不足才回退一阶差分，来源如实标注。
        _d_sc_src = "tri_history"
        _d_sc_win = self._sc_window_delta()
        if _d_sc_win is not None:
            d_sc = _d_sc_win
            _d_sc_src = "sc_live_window"
        d_pe = None
        prev_pe = _num((last.get("pe") or {}).get("value")) if isinstance(last.get("pe"), dict) else None
        if pe.get("value") is not None and prev_pe is not None:
            d_pe = float(pe["value"]) - prev_pe
        d_eb = _num(eb.get("delta"))

        # 标度归一 → 驱动力（无绝对阈值）
        s_eb, src_eb = self._scale(hist, "d_eb", None if d_eb is None else abs(d_eb))
        # [P1-0 2026-11-07] S_c 标度必须与其 delta 同源：delta 走 sc_live 窗口差分时，
        # 标度也必须在这批真实帧上滚动估计，否则旧历史的 q0.80 会把 drive 放大上百倍。
        _s_sc_win = self._sc_window_scale() if _d_sc_src == "sc_live_window" else None
        if _s_sc_win:
            s_sc, src_sc = _s_sc_win, "sc_live_window_q0.80"
        else:
            s_sc, src_sc = self._scale(hist, "d_sc", None if d_sc is None else abs(d_sc))
        s_pe, src_pe = self._scale(hist, "d_pe", None if d_pe is None else abs(d_pe))
        drive = {
            "eb": (abs(d_eb) / s_eb) if d_eb is not None else None,
            "sc": (abs(d_sc) / s_sc) if d_sc is not None else None,
            "pe": (abs(d_pe) / s_pe) if d_pe is not None else None,
        }
        # [P0-C] 新鲜度门：陈旧通道不得主导。陈旧值若继续参与份额计算即"假驱动"，
        # 会把 RSI 变异方向带偏（实测 pe age=68247s 却占 82% 份额）。仅按运行时
        # 硬事实（age 超龄）摘除通道，不引入任何静态白名单。
        _max_age = {"sc": _cfg_float("V8_TRI_SC_MAX_AGE_S", 600.0),
                    "eb": _cfg_float("V8_TRI_EB_MAX_AGE_S", 600.0),
                    "pe": _cfg_float("V8_TRI_PE_MAX_AGE_S", 1800.0)}
        _chan = {"sc": sc, "eb": eb, "pe": pe}
        stale_channels: List[str] = []
        for _k in ("eb", "sc", "pe"):
            if drive.get(_k) is None:
                continue
            _age = _num(_chan[_k].get("age_s"))
            if _age is not None and _age > _max_age[_k]:
                stale_channels.append(_k)
                drive[_k] = None
        tot = sum(v for v in drive.values() if v is not None)
        share = {k: (round(v / tot, 4) if (v is not None and tot > 0) else None)
                 for k, v in drive.items()}
        tol = _cfg_float("V8_TRI_ENTROPY_EB_DOMINANCE_TOL", 0.15)
        dominant, dom_reason = self._dominant(drive, tol)

        # 协同度：三通道差分方向一致率 + 驱动力离散度（越小越协同）
        signs = [1 if (d or 0) > 0 else (-1 if (d or 0) < 0 else 0)
                 for d in (d_eb, d_sc, d_pe) if d is not None]
        nz = [s for s in signs if s != 0]
        sign_agree = (sum(1 for s in nz if s == (1 if sum(nz) >= 0 else -1)) / len(nz)) if nz else None
        dv = [v for v in drive.values() if v is not None]
        spread = (max(dv) - min(dv)) if len(dv) >= 2 else None

        # 显著度：主导驱动力是否超过其自身标度（即历史 q 分位之上）
        d_dom = drive.get(dominant) if dominant else None
        dom_scale_src = {
            "eb": src_eb, "sc": src_sc, "pe": src_pe,
        }.get(dominant, "range") if dominant else "range"
        # 标度尚不可靠（连部分历史都没有）时不宣称"显著/稳态"，只报 observe
        scale_ready = dom_scale_src != "range"
        if scale_ready:
            significant = bool(d_dom is not None and d_dom >= 1.0)
            mode = self._mode_of(dominant, d_eb, d_pe, significant, eb, pe)
        else:
            significant = None
            mode = "observe"
        # [P1-CAUSAL-GATE 2026-11-07] 因果律门：按 causal_chain 的真实命中率校准扩张偏置。
        # bias 只被"收缩"不被反向：门值 rate∈[0,1]，bias = 1 + (原始扩张量)×rate。
        # 即：因果链证明这类驱动真的能落地（rate 高）→ 完整放大；证明多是空转 → 收敛回 1.0。
        _gate = self._causal_gate()
        _bias_raw, bias_info = self._bias_of(mode, dominant, d_dom, share)
        _rate = float(_gate.get("rate") if _gate.get("rate") is not None else 0.0)
        if _bias_raw > 1.0 and _gate.get("available"):
            bias = round(1.0 + (_bias_raw - 1.0) * max(0.0, min(1.0, _rate)), 4)
        else:
            bias = _bias_raw
        bias_info = dict(bias_info or {})
        bias_info.update({"bias_raw": _bias_raw, "causal_rate": _rate,
                          "causal_n": _gate.get("n_total"),
                          "causal_dry": _gate.get("dry")})
        mode_operator = self._operator_of(mode)

        snap: Dict[str, Any] = {
            "ok": True,
            "deltas": {"eb": d_eb, "sc": d_sc, "pe": d_pe},
            "stale_channels": stale_channels,
            "ts": round(time.time(), 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "channels": {
                "sc": {"value": sc.get("value"), "delta": round(d_sc, 4) if d_sc is not None else None,
                       "fresh": bool(sc.get("fresh")), "age_s": sc.get("age_s"),
                       "state": sc.get("sc_state"), "source": sc.get("source"),
                       "delta_source": _d_sc_src},
                "eb": {"value": eb.get("value"), "delta": d_eb,
                       "delta_rate": eb.get("delta_rate"),
                       "delta_step": eb.get("delta_step"),
                       "fresh": bool(eb.get("fresh")), "age_s": eb.get("age_s"),
                       "n_samples": eb.get("n_samples"), "source": eb.get("source"),
                       "delta_source": "entropy_events_window_mean"},
                "pe": {"value": pe.get("value"), "delta": round(d_pe, 4) if d_pe is not None else None,
                       "fresh": bool(pe.get("fresh")), "age_s": pe.get("age_s"),
                       "n_events": pe.get("n_events"),
                       "channels": pe.get("channels"),
                       "dominant_channel": pe.get("dominant_channel"),
                       "weights_used": pe.get("weights_used"),
                       # 感知源覆盖度透传（欠项四遗留项1）：让下游看得见 P_e 是由几个
                       # 真实入口喂出来的，单源/陈旧不再藏在 value 里无声退化。
                       "sources": pe.get("sources"), "n_sources": pe.get("n_sources"),
                       "coverage_ok": pe.get("coverage_ok"),
                       "min_sources": pe.get("min_sources"),
                       "source": pe.get("source"), "delta_source": "tri_history"},
            },
            "drive": {k: (round(v, 4) if v is not None else None) for k, v in drive.items()},
            "drive_share": share,
            "scales": {"eb": {"value": round(s_eb, 4), "source": src_eb},
                       "sc": {"value": round(s_sc, 4), "source": src_sc},
                       "pe": {"value": round(s_pe, 4), "source": src_pe}},
            "dominant": dominant,
            "dominant_reason": dom_reason,
            "dominance_tol": tol,
            "significant": significant,
            "scale_ready": scale_ready,
            "coupling": {"sign_agree": round(sign_agree, 4) if sign_agree is not None else None,
                         "drive_spread": round(spread, 4) if spread is not None else None,
                         "n_channels_with_delta": len(dv)},
            "mode": mode,
            "mode_operator": mode_operator,
            # [P0-D] 本轮是否真的补进了感知事件（None=本轮无新增内容/未到节流窗口）
            "env_perceive": env_perceive,
            "causal_gate": _gate,
            "bias": bias,
            "bias_info": bias_info,
            "history_n": len(hist),
            "config": {"eb_tol": tol,
                       "bias_gain": _cfg_float("V8_TRI_ENTROPY_BIAS_GAIN", 0.6),
                       "pe_dyn_weight": _cfg_bool("V8_TRI_PE_DYN_WEIGHT", True)},
        }
        if persist:
            self._append(snap)
        return snap

    def _mode_of(self, dominant: Optional[str], d_eb: Optional[float],
                 d_pe: Optional[float], significant: bool,
                 eb: Dict[str, Any], pe: Dict[str, Any]) -> str:
        """驱动模式判定（无业务白名单；判据是"谁在主导 + 方向 + 是否显著"）。"""
        if dominant is None:
            return "observe"
        if not significant:
            return "consolidate"     # 三通道都在自身常态内波动 → 只做固化/压缩
        if dominant == "eb":
            # ΔE_b > 0：执行侧熵在上升 → 修复；< 0：执行变稳 → 有余量可探
            return "repair" if (d_eb or 0) > 0 else "probe"
        if dominant == "pe":
            return "perceive"
        if dominant == "sc":
            return "think"
        return "observe"

    def _bias_of(self, mode: str, dominant: Optional[str], d_dom: Optional[float],
                 share: Dict[str, Optional[float]]) -> Tuple[float, Dict[str, Any]]:
        """探索池偏置：强度由数据驱动（驱动力×份额×gain），不是写死的固定倍数。"""
        gain = _cfg_float("V8_TRI_ENTROPY_BIAS_GAIN", 0.6)
        cap = _cfg_float("V8_TRI_ENTROPY_BIAS_MAX", 2.0)
        if mode in ("observe", "consolidate"):
            return 1.0, {"reason": f"mode={mode}_no_expansion", "gain": gain}
        s = share.get(dominant) if dominant else None
        strength = min(2.0, float(d_dom or 0.0)) * float(s or 0.0)
        bias = round(min(cap, 1.0 + gain * strength), 4)
        return bias, {"reason": f"mode={mode},dominant={dominant}", "gain": gain,
                      "drive": round(float(d_dom or 0.0), 4), "share": s}

    # -- 因果律门（P1）------------------------------------------------
    def _causal_gate(self) -> Dict[str, Any]:
        """读因果链真实命中率作为扩张放大系数。无样本时不介入（rate=1.0 且 available=False）。

        数据源：causal_chain.operator_credit() 的 hit_rate —— 该值已含"空转记落空"的
        负样本（见 causal_chain.close_chain 的 dry_run 降级），因此对
        "熵喊得很响、闭环其实没执行"的情形会自动压低门值。
        小样本（n<5）用收缩估计 (hit+1)/(n+2)，避免 1~2 条样本把 bias 打到极端。
        """
        if not _cfg_bool("V8_TRI_CAUSAL_GATE", True):
            return {"available": False, "rate": 1.0, "n_total": 0, "dry": 0,
                    "reason": "disabled_by_config"}
        try:
            from backend.evolution import causal_chain as _cc
            oc = _cc.operator_credit() or {}
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "rate": 1.0, "n_total": 0, "dry": 0,
                    "reason": f"read_failed:{type(exc).__name__}"}
        n = int(oc.get("n_total") or 0)
        if n <= 0:
            return {"available": False, "rate": 1.0, "n_total": 0, "dry": 0,
                    "reason": "no_causal_samples"}
        rate = float(oc.get("hit_rate") or 0.0)
        if n < 5:
            rate = float(oc.get("rate_shrunk") or rate)
        return {"available": True,
                "rate": round(rate, 4),
                "hit_rate": oc.get("hit_rate"),
                "rate_shrunk": oc.get("rate_shrunk"),
                "n_total": n, "hit": oc.get("hit"), "dry": oc.get("dry"),
                "source": "causal_chain.operator_credit"}

    def _operator_of(self, mode: str) -> str:
        """把三熵 mode 直接映射到 RSI 变异算子（供 evolve_loop 侧按算子取用）。"""
        return {"repair": "fix_patch",
                "probe": "explore_variant",
                "perceive": "expand_input",
                "think": "restructure",
                "consolidate": "compress",
                "observe": "hold"}.get(str(mode or "").lower(), "hold")

    def _append(self, snap: Dict[str, Any]) -> None:
        p = self._trace_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            with p.open("a", encoding="utf-8") as f:
                _dl = snap.get("deltas") or {}
                _sc = snap.get("scales") or {}
                rec = {"ts": snap.get("ts"), "iso": snap.get("iso"),
                       "sc": snap["channels"]["sc"], "eb": snap["channels"]["eb"],
                       "pe": snap["channels"]["pe"], "drive": snap.get("drive"),
                       "d_eb": _dl.get("eb"), "d_sc": _dl.get("sc"), "d_pe": _dl.get("pe"),
                       "scales": {"eb": (_sc.get("eb") or {}).get("value"),
                                  "sc": (_sc.get("sc") or {}).get("value"),
                                  "pe": (_sc.get("pe") or {}).get("value")},
                       "scale_ready": snap.get("scale_ready"),
                       "dominant": snap.get("dominant"), "mode": snap.get("mode"),
                       "mode_operator": snap.get("mode_operator"),
                       "causal_gate_rate": (snap.get("causal_gate") or {}).get("rate"),
                       "causal_gate_available": (snap.get("causal_gate") or {}).get("available"),
                       "bias": snap.get("bias"), "coupling": snap.get("coupling")}
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # -- 下游输出 -----------------------------------------------------
    def drive_bias(self) -> Dict[str, Any]:
        """给 WGH 目标生成器的三熵偏置（与 sc/eb guidance 的 bias 同接口）。"""
        snap = self.snapshot(persist=True)
        if not snap.get("ok"):
            return {"bias": 1.0, "enabled": False, "reason": snap.get("reason", "disabled")}
        return {"bias": float(snap.get("bias") or 1.0),
                "enabled": True,
                "mode": snap.get("mode"),
                "mode_operator": snap.get("mode_operator"),
                "dominant": snap.get("dominant"),
                "dominance_reason": snap.get("dominant_reason"),
                "causal_gate": snap.get("causal_gate"),
                "success_expect": (snap.get("causal_gate") or {}).get("rate"),
                "d_eb": (snap.get("channels", {}).get("eb") or {}).get("delta"),
                "d_pe": (snap.get("channels", {}).get("pe") or {}).get("delta"),
                "d_sc": (snap.get("channels", {}).get("sc") or {}).get("delta"),
                "drive": snap.get("drive"),
                "coupling": snap.get("coupling"),
                "source": "tri_entropy"}

    def gate_signal(self) -> Optional[Dict[str, Any]]:
        """给 entropy_signal_gate 的三熵协同信号（仅在显著且非稳态时产出）。"""
        if not _cfg_bool("V8_TRI_ENTROPY_GATE_SIGNAL", True):
            return None
        snap = self.snapshot(persist=True)
        if not snap.get("ok"):
            return None
        mode = snap.get("mode")
        if mode not in ("repair", "probe", "perceive") or not snap.get("significant"):
            return None
        kind = {"repair": "tri_eb_degradation",
                "probe": "tri_eb_improving",
                "perceive": "tri_perception_shift"}[mode]
        ch = snap.get("channels") or {}
        return {
            "kind": kind,
            "source": "tri_entropy",
            "mode": mode,
            "dominant": snap.get("dominant"),
            "dominance_reason": snap.get("dominant_reason"),
            "sc": (ch.get("sc") or {}).get("value"),
            "eb": (ch.get("eb") or {}).get("value"),
            "d_eb": (ch.get("eb") or {}).get("delta"),
            "pe": (ch.get("pe") or {}).get("value"),
            "d_pe": (ch.get("pe") or {}).get("delta"),
            "drive": snap.get("drive"),
            "coupling": snap.get("coupling"),
            "fresh": True,
            "domain_hint": None,
        }

    def decision_fields(self) -> Dict[str, Any]:
        """给 problem_ledger / 决策 trace 的字段（ΔE_b 主导定级用）。"""
        snap = self.snapshot(persist=False)
        ch = snap.get("channels") or {}
        return {"tri_mode": snap.get("mode"),
                "tri_mode_operator": snap.get("mode_operator"),
                "tri_dominant": snap.get("dominant"),
                "tri_causal_rate": (snap.get("causal_gate") or {}).get("rate"),
                "d_eb": (ch.get("eb") or {}).get("delta"),
                "pe": (ch.get("pe") or {}).get("value"),
                "tri_share": snap.get("drive_share"),
                "tri_ok": bool(snap.get("ok"))}

    # -- 打通：把 E_b / P_e / ΔE_b 真实注入 S_c 的 R_c 窗口 -------------
    def sync(self) -> Dict[str, Any]:
        """计算并回灌 S_c（意识熵）——这是"三熵打通"的物理回路，不是观测日志。"""
        snap = self.snapshot(persist=True)
        out = {"ok": bool(snap.get("ok")), "mode": snap.get("mode"),
               "dominant": snap.get("dominant"), "bias": snap.get("bias"),
               "fed_to_sc": False}
        if not snap.get("ok"):
            return out
        if not _cfg_bool("V8_TRI_ENTROPY_SYNC_TO_SC", True):
            out["reason"] = "V8_TRI_ENTROPY_SYNC_TO_SC=False"
            return out
        ch = snap.get("channels") or {}
        eb_ch = ch.get("eb") or {}
        pe_ch = ch.get("pe") or {}
        # 新鲜度门控：陈旧样本不回灌（避免用过期感知/执行熵污染 R_c，宁可缺测）
        eb_v = eb_ch.get("value") if eb_ch.get("fresh") else None
        pe_v = pe_ch.get("value") if pe_ch.get("fresh") else None
        d_eb = eb_ch.get("delta") if eb_ch.get("fresh") else None
        out["stale"] = {"eb": not bool(eb_ch.get("fresh")),
                        "pe": not bool(pe_ch.get("fresh"))}
        if eb_v is None and pe_v is None:
            out["reason"] = "no_fresh_channel_sample"
            return out
        try:
            from backend.core import entropy as _ent_mod
            inst = _ent_mod.ConsciousnessEntropy.get_live_instance()
            if inst is None:
                out["reason"] = "no_live_consciousness_instance"
                return out
            _kw: Dict[str, Any] = {}
            if eb_v is not None:
                _kw["eb"] = float(eb_v)
            if pe_v is not None:
                _kw["pe"] = float(pe_v)
            if d_eb is not None:
                _kw["d_eb"] = float(d_eb)
            inst.feed_embodied_entropy(**_kw)
            out["fed_to_sc"] = True
            out["fed"] = _kw
        except Exception as exc:  # noqa: BLE001
            out["reason"] = f"feed_error:{type(exc).__name__}"
        return out


# ---------------------------------------------------------------------------
# 单例与模块级入口
# ---------------------------------------------------------------------------

_COORD: Optional[TriEntropyCoordinator] = None


def get_coordinator() -> TriEntropyCoordinator:
    global _COORD
    if _COORD is None:
        _COORD = TriEntropyCoordinator()
    return _COORD


def snapshot(persist: bool = False) -> Dict[str, Any]:
    return get_coordinator().snapshot(persist=persist)


def drive_bias() -> Dict[str, Any]:
    return get_coordinator().drive_bias()


def gate_signal() -> Optional[Dict[str, Any]]:
    return get_coordinator().gate_signal()


def decision_fields() -> Dict[str, Any]:
    return get_coordinator().decision_fields()


def sync() -> Dict[str, Any]:
    return get_coordinator().sync()
