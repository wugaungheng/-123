# -*- coding: utf-8 -*-
"""entropy_calculator.py — 意识熵纯函数计算模块（V8 优化第 4 项）。

设计目标（对齐《V8优化完善方案_20261012.md》第 4 项）：
- 与 entropy_bus.py 解耦：本模块只负责"算"，不负责事件路由 / 线程 / 落盘。
- 纯函数设计：无副作用、无 IO、无全局状态；同一输入必得同一输出。
- 语义对齐现有实现（不改变任何对外数值口径）：
    1. 意识熵 S_c   —— 对齐 backend/core/entropy.py 3.0 感知版
       S_c3 = w_D·D_c + w_O·O_c + w_C·C_c + w_R·R_c（默认权重 0.26/0.37/0.12/0.25，可注入覆盖）
    2. 感知熵分级   —— 对齐 backend/core/entropy_lang.py SC_BANDS 五区间
       （极低收敛区 / 低熵稳定区 / 适中平衡区 / 偏高活跃区 / 极高临界区）
    3. 具身熵 E_b   —— 对齐 entropy_bus.ExecutionEntropyTracker 分量加权
       （seq / jitter / retry / degrade / resource，权重 0.30/0.25/0.20/0.15/0.10）
    4. 香农熵 / 归一化熵 / 滑动窗口熵 —— 对齐 backend/tools/embodied_entropy.py 信号熵语义
    5. 派生熵       —— 对接 entropy_bus 的熵派生机制（节点分布熵 + 执行熵 E_b 融合）

供 entropy_bus / embodied_entropy / GUI（经 bus 间接）共用。
"""

from __future__ import annotations

import math
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence
__all__ = ["calc_entropy", "calc_embodied_entropy", "calc_char_stats", "calc_derived_entropy", "calc_consciousness_entropy", "classify_perception_entropy", "calc_perception_entropy_multi"]

# ---------------------------------------------------------------------------
# 常量（对齐既有实现；纯函数调用方可按需覆盖权重）
# ---------------------------------------------------------------------------

# S_c 四分量默认权重（对齐 entropy.py SC_V3_WEIGHTS 默认 {"D":0.26,"O":0.37,"C":0.12,"R":0.25}）
SC_DEFAULT_WEIGHTS: Dict[str, float] = {"D_c": 0.26, "O_c": 0.37, "C_c": 0.12, "R_c": 0.25}

# 具身熵 E_b 分量权重（对齐 entropy_bus.ExecutionEntropyTracker._WEIGHTS）
EB_DEFAULT_WEIGHTS: Dict[str, float] = {
    "seq": 0.30, "jitter": 0.25, "retry": 0.20, "degrade": 0.15, "resource": 0.10,
}

# 感知熵分级区间（对齐 entropy_lang.SC_BANDS，[上一边界, 当前边界)）
PERCEPTION_BANDS: tuple[tuple[float, float, str], ...] = (
    (0.00, 0.25, "极低收敛区"),
    (0.25, 0.50, "低熵稳定区"),
    (0.50, 0.70, "适中平衡区"),
    (0.70, 0.90, "偏高活跃区"),
    (0.90, 1.01, "极高临界区"),
)

# 离散档位熵计算上限（对齐 embodied_entropy._MAX_DISCRETE_BINS）
_MAX_DISCRETE_BINS = 64


# ---------------------------------------------------------------------------
# 基础工具（内部纯函数）
# ---------------------------------------------------------------------------

def _clamp01(x: float, default: float = 0.0) -> float:
    """把任意输入夹到 [0,1]；非有限数值返回 default。"""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return min(1.0, max(0.0, v))


def _safe_log2(p: float) -> float:
    """log2，p<=0 视为 0（0·log0 约定为 0）。"""
    return 0.0 if p <= 0.0 else math.log2(p)


def _shannon_from_counts(counts: Counter, total: Optional[int] = None) -> float:
    """由计数表求 Shannon 熵（bits）。"""
    if not counts:
        return 0.0
    total = total if total is not None else sum(counts.values())
    if total <= 0:
        return 0.0
    return -sum((c / total) * _safe_log2(c / total) for c in counts.values())


# ---------------------------------------------------------------------------
# 1. 香农熵 / 归一化熵 / 滑动窗口熵（对齐 embodied_entropy 信号熵语义）
# ---------------------------------------------------------------------------

def calc_entropy(
    events: Sequence[Any],
    mode: str = "auto",
    window: Optional[int] = None,
    epsilon: float = 1e-9,
) -> Dict[str, Any]:
    """计算序列 Shannon 熵 / 归一化熵 / 滑动窗口熵（纯函数）。

    参数：
        events: 符号序列（如 ["a","b","a","b"]）或数值序列
                （离散档位非负整数 0..63 或 [0,1] 概率分布）。
        mode:   "discrete"（按符号/档位计数）、"probability"（按概率分布）、
                "auto"（自动判定：全部为非负整数 → discrete；否则概率）。
        window: 滑动窗口大小（None 表示不计算滑窗均值）。
        epsilon: 概率归一化加性平滑（对齐 embodied_entropy 语义）。

    返回：
        {"entropy_bits", "normalized_entropy", "window_avg_bits", "mode_used",
         "n_samples", "unique", "window"}
    """
    if events is None:
        events = []
    arr = list(events)

    # 概率模式：归一化后求熵
    if mode == "probability":
        total = sum(float(x) for x in arr if isinstance(x, (int, float)) and not (
            isinstance(x, float) and (math.isnan(x) or math.isinf(x))))
        probs = [(float(x) / (total + epsilon)) for x in arr
                 if isinstance(x, (int, float)) and not (
                     isinstance(x, float) and (math.isnan(x) or math.isinf(x)))]
        entropy_bits = -sum(p * _safe_log2(p) for p in probs)
        n = len(probs)
        norm_denom = math.log2(max(2.0, float(n))) if n > 0 else 0.0
        normalized = min(1.0, entropy_bits / norm_denom) if norm_denom > 0 else 0.0
        mode_used = "probability"
    else:
        # 自动判定（对齐 embodied_entropy._infer_mode）
        if mode == "auto":
            if arr and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0
                           for v in arr):
                mode_used = "discrete"
            elif arr and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                             and 0 <= v <= 1 for v in arr):
                mode_used = "probability"
            else:
                mode_used = "discrete"
        else:
            mode_used = "discrete"

        if mode_used == "probability":
            return calc_entropy(arr, mode="probability", window=window,
                                epsilon=epsilon)

        # 离散/符号模式：计数求熵
        counts = Counter(arr)
        entropy_bits = _shannon_from_counts(counts)
        n = len(arr)
        n_unique = len(counts)
        norm_denom = math.log2(max(2.0, float(n_unique))) if n_unique > 0 else 0.0
        normalized = min(1.0, entropy_bits / norm_denom) if norm_denom > 0 else 0.0

    # 滑动窗口均值（窗口内各自求 Shannon 熵后取均值，对齐 v2.1 语义）
    window_avg_bits = None
    win = None
    if window is not None and window >= 1 and len(arr) >= window:
        win = int(window)
        wvals: List[float] = []
        for i in range(0, len(arr) - win + 1):
            wvals.append(_shannon_from_counts(Counter(arr[i:i + win])))
        window_avg_bits = round(float(sum(wvals) / len(wvals)), 6)

    return {
        "entropy_bits": round(entropy_bits, 6),
        "normalized_entropy": round(normalized, 6),
        "window_avg_bits": window_avg_bits,
        "mode_used": mode_used,
        "n_samples": len(arr),
        "unique": len(set(arr)) if mode_used == "discrete" else None,
        "window": win,
    }


# ---------------------------------------------------------------------------
# 2. 具身熵 E_b（对齐 entropy_bus.ExecutionEntropyTracker.snapshot 公式）
# ---------------------------------------------------------------------------

def calc_embodied_entropy(state: Dict[str, Any]) -> Dict[str, Any]:
    """由执行状态计算具身熵 E_b（纯函数，无副作用）。

    参数 state（与 ExecutionEntropyTracker 内部数据同构）：
        tools:     工具调用符号列表（用于序列熵）
        latencies: 时延列表（用于抖动 CV，需 >=3 个样本）
        calls:     总调用次数
        retries:   重试次数
        degrades:  降级次数
        resources: {name: 0~1} 资源占用
        weights:   可选，覆盖 EB_DEFAULT_WEIGHTS

    返回（对外结构与原 snapshot 完全一致，保证 GUI 兼容）：
        {"eb", "components", "n_calls", "n_latency", "available", "resources"}
    """
    tools = list(state.get("tools") or [])
    lats = [float(x) for x in (state.get("latencies") or [])
            if isinstance(x, (int, float)) and not (
                isinstance(x, float) and (math.isnan(x) or math.isinf(x)))]
    try:
        calls = max(0, int(state.get("calls") or 0))
        retries = max(0, int(state.get("retries") or 0))
        degrades = max(0, int(state.get("degrades") or 0))
    except (TypeError, ValueError):
        calls, retries, degrades = 0, 0, 0
    res = {str(k): _clamp01(v) for k, v in (state.get("resources") or {}).items()}
    weights = dict(EB_DEFAULT_WEIGHTS)
    if isinstance(state.get("weights"), dict):
        weights.update({str(k): float(v) for k, v in state["weights"].items()
                        if isinstance(v, (int, float))})

    comp: Dict[str, float] = {}
    # 1) 工具序列熵（归一化：单工具=0，工具分布越均匀越高）
    if tools:
        counts = Counter(tools)
        total = float(sum(counts.values()))
        h = _shannon_from_counts(counts, int(total))
        denom = math.log2(max(2.0, float(len(counts))))
        comp["seq"] = round(min(1.0, h / denom) if denom > 0 else 0.0, 4)
    # 2) 时延抖动（CV 归一化）
    if len(lats) >= 3:
        mean = sum(lats) / len(lats)
        if mean > 0:
            var = sum((x - mean) ** 2 for x in lats) / len(lats)
            cv = math.sqrt(var) / mean
            comp["jitter"] = round(min(1.0, cv / 2.0), 4)
    # 3) 重试率 / 4) 降级率
    if calls > 0:
        comp["retry"] = round(min(1.0, retries / float(calls)), 4)
        comp["degrade"] = round(min(1.0, degrades / float(calls)), 4)
    # 5) 资源占用均值
    if res:
        comp["resource"] = round(sum(res.values()) / len(res), 4)

    if not comp:
        return {"eb": 0.0, "components": {}, "n_calls": calls,
                "n_latency": len(lats), "available": False, "resources": res}
    wsum = sum(weights[k] for k in comp)
    eb = sum(weights[k] * v for k, v in comp.items()) / wsum if wsum else 0.0
    return {"eb": round(eb, 4), "components": comp, "n_calls": calls,
            "n_latency": len(lats), "available": True, "resources": res}


# ---------------------------------------------------------------------------
# 2.5 具身熵字符统计统一口径（CORE_OVERHAUL_20261013）
# 输入/生成/话题累计全部基于真实文本长度（Unicode 码点计数），禁止估算。
# 供 desktop_gui.py 聊天输入框 / 打字机 / 话题累计与 WGH 可视化窗口统一调用，
# 保证聊天区与 WGH 窗口计数完全一致（同一纯函数、同一口径）。
# ---------------------------------------------------------------------------
def calc_char_stats(
    thinking: str = "",
    content: str = "",
    user_text: str = "",
    history: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """计算具身熵字符统计（纯函数，无副作用）。

    参数：
        thinking: 当前轮模型思考文本（未生成时为空串）
        content:  当前轮模型正文文本
        user_text: 当前输入框未发送的用户文本（实时输入统计）
        history:  可选，当前话题的消息历史（list[dict]，含 role/content/thinking），
                  用于话题累计（输入=user 消息 content 长度；生成=assistant 消息
                  thinking+content 长度）。

    返回：
        {"input_chars", "generated_chars", "topic_input_chars",
         "topic_generated_chars", "topic_total_chars"}
    """
    _len = lambda s: len(str(s or ""))  # noqa: E731  Unicode 码点计数
    input_chars = _len(user_text)
    generated_chars = _len(thinking) + _len(content)
    topic_input = 0
    topic_generated = 0
    for m in (history or []):
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        if role == "user":
            topic_input += _len(m.get("content"))
        elif role == "assistant":
            topic_generated += _len(m.get("thinking")) + _len(m.get("content"))
    return {
        "input_chars": input_chars,
        "generated_chars": generated_chars,
        "topic_input_chars": topic_input,
        "topic_generated_chars": topic_generated,
        "topic_total_chars": topic_input + topic_generated,
    }


# ---------------------------------------------------------------------------
# 3. 派生熵（对接 entropy_bus 熵派生机制：节点分布熵 + 执行熵 E_b 融合）
# ---------------------------------------------------------------------------

def calc_derived_entropy(bus_state: Dict[str, Any]) -> Dict[str, Any]:
    """由总线状态计算派生熵（纯函数）。

    bus_state:
        nodes:   {节点名: 计数}（事件节点分布，如 {"llm.request":3, "tool.call":2}）
        kinds:   {事件类型: 计数}（可选）
        eb_snapshot: calc_embodied_entropy 的输出（可选，用于融合 E_b）

    派生机制语义：
        - 节点分布熵（归一化 Shannon 熵）度量总线事件流多样性；
        - 与执行侧熵 E_b 加权融合得到派生熵（默认 0.6·node + 0.4·eb，纯函数可调）。
    """
    nodes = bus_state.get("nodes") or {}
    eb_snap = bus_state.get("eb_snapshot") or {}
    try:
        w_node = _clamp01(float(bus_state.get("weight_node", 0.6)), 0.6)
        w_eb = _clamp01(float(bus_state.get("weight_eb", 0.4)), 0.4)
    except (TypeError, ValueError):
        w_node, w_eb = 0.6, 0.4

    node_entropy = 0.0
    if nodes:
        counts = Counter({str(k): int(v) for k, v in nodes.items() if v})
        node_entropy = _shannon_from_counts(counts)
        n_unique = len(counts)
        denom = math.log2(max(2.0, float(n_unique))) if n_unique > 0 else 0.0
        node_entropy_norm = min(1.0, node_entropy / denom) if denom > 0 else 0.0
    else:
        node_entropy_norm = 0.0

    eb = _clamp01(float(eb_snap.get("eb", 0.0) or 0.0))
    derived = w_node * node_entropy_norm + w_eb * eb
    return {
        "derived_entropy": round(derived, 4),
        "node_entropy_bits": round(node_entropy, 6),
        "node_entropy_norm": round(node_entropy_norm, 6),
        "eb": round(eb, 4),
        "weights": {"node": round(w_node, 4), "eb": round(w_eb, 4)},
    }


# ---------------------------------------------------------------------------
# 4. 意识熵 S_c（对齐 entropy.py 3.0：S_c3 = w_D·D_c + w_O·O_c + w_C·C_c + w_R·R_c）
# ---------------------------------------------------------------------------

def calc_consciousness_entropy(
    components: Dict[str, Any],
    weights: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """由四分量计算意识熵 S_c（纯函数，输出 [0,1]）。

    components: 需含 D_c / O_c / C_c / R_c（缺失分量不计权、剩余权重归一化）。
    weights:    可选覆盖，键名 D_c/O_c/C_c/R_c；默认 SC_DEFAULT_WEIGHTS。
    """
    base = dict(SC_DEFAULT_WEIGHTS)
    if isinstance(weights, dict):
        base.update({str(k): float(v) for k, v in weights.items()
                     if isinstance(v, (int, float))})
    comp_vals = {}
    for k in ("D_c", "O_c", "C_c", "R_c"):
        if k in components:
            comp_vals[k] = _clamp01(components[k])

    acc = 0.0
    wsum = 0.0
    for k, w in base.items():
        if k in comp_vals:
            acc += w * comp_vals[k]
            wsum += w
    sc = (acc / wsum) if wsum > 0 else 0.0
    return {
        "sc": round(_clamp01(sc), 4),
        "components": {k: round(v, 4) for k, v in comp_vals.items()},
        "weights": {k: round(v, 4) for k, v in base.items()},
        "formula": "S_c3 = w_D·D_c + w_O·O_c + w_C·C_c + w_R·R_c",
    }


# ---------------------------------------------------------------------------
# 5. 感知熵分级（对齐 entropy_lang.SC_BANDS 五区间）
# ---------------------------------------------------------------------------

def classify_perception_entropy(value: Any) -> Dict[str, Any]:
    """感知熵分级：连续值 -> 五区间带 + 连续等级（纯函数）。

    [P0] 不再只返回离散 grade：同时产出 grade_f（区间内连续位置）与
    margins（到上下界距离），下游可用连续量做软调制；区间表被扩充 / 替换
    （新增档名）时按表长度自适应，不会因表变化而失配。
    """
    v = _clamp01(value)
    n = len(PERCEPTION_BANDS)
    if n == 0:
        return {"value": round(v, 4), "band": None, "grade": None,
                "grade_f": None, "range": None, "margins": None,
                "mode": "no_band_table"}
    for idx, (lo, hi, name) in enumerate(PERCEPTION_BANDS, start=1):
        if v < hi:
            span = float(hi - lo) if hi > lo else 1.0
            pos = max(0.0, min(1.0, (v - lo) / span))
            return {
                "value": round(v, 4),
                "band": name,
                "grade": idx,
                "grade_f": round(idx - 1 + pos, 4),
                "range": [lo, hi],
                "margins": {"to_lower": round(v - lo, 4), "to_upper": round(hi - v, 4)},
                "mode": "banded",
            }
    lo, hi, name = PERCEPTION_BANDS[-1]
    span = float(hi - lo) if hi > lo else 1.0
    pos = max(0.0, min(1.0, (v - lo) / span))
    return {
        "value": round(v, 4),
        "band": name,
        "grade": n,
        "grade_f": round(n - 1 + pos, 4),
        "range": [lo, hi],
        "margins": {"to_lower": round(v - lo, 4), "to_upper": round(max(0.0, hi - v), 4)},
        "mode": "banded",
    }


# ---------------------------------------------------------------------------
# 6. 感知熵多通道合成：多通道归一 -> 加权合成 -> 分档 + 通道诊断
#    通道上限 / 权重为默认值；未知通道（注入的新通道名）走自适应量纲，
#    越界数值不截断（见 calc_perception_entropy_multi 内的 estimated/overshoot）。
# ---------------------------------------------------------------------------

# 各通道默认量纲上限（用于归一化到 [0,1]）
PERCEPTION_CHANNEL_CEILING: Dict[str, float] = {
    "token_level": 1.0,       # token 级意识熵均值（sc3 已归一）
    "token_dispersion": 1.0,  # token 间 sc3 离散度（标准差，1.0 视为满量程）
    "length_profile": 1.0,    # token 长度分布熵（已归一）
    "theory_norm": 1.0,       # 理论归一熵
}

# 各通道默认权重（缺通道时按剩余权重重新归一）
PERCEPTION_CHANNEL_WEIGHTS: Dict[str, float] = {
    "token_level": 0.40,
    "token_dispersion": 0.25,
    "length_profile": 0.15,
    "theory_norm": 0.20,
}


def _perception_multi_enabled() -> bool:
    import os as _os
    return str(_os.environ.get("V8_PERCEPTION_MULTI", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def calc_perception_entropy_multi(
    channels: Dict[str, Any],
    weights: Optional[Dict[str, float]] = None,
    ceilings: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """多通道感知熵合成（纯函数）。

    参数：
        channels: {通道名: 原始数值}；值为 None / 非数的通道视为缺失，直接剔除。
        weights:  可选通道权重覆盖，默认取 PERCEPTION_CHANNEL_WEIGHTS。
        ceilings: 可选通道量纲上限覆盖，默认取 PERCEPTION_CHANNEL_CEILING。
    返回：
        {value, band, grade, range, mode, channels(归一值), contributions,
         dominant, spread, agreement, used_channels, dropped_channels}
        无任何有效通道时返回 mode="no_data" 且 value=None（不伪造数值）。
    """
    w_all = dict(PERCEPTION_CHANNEL_WEIGHTS)
    if isinstance(weights, dict):
        w_all.update({str(k): float(v) for k, v in weights.items()
                      if isinstance(v, (int, float))})
    c_all = dict(PERCEPTION_CHANNEL_CEILING)
    if isinstance(ceilings, dict):
        c_all.update({str(k): float(v) for k, v in ceilings.items()
                      if isinstance(v, (int, float))})

    src = channels if isinstance(channels, dict) else {}
    norm: Dict[str, float] = {}
    dropped: list = []
    estimated: list = []
    overshoot: Dict[str, float] = {}
    for name, raw in src.items():
        key = str(name)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            dropped.append(key)
            continue
        try:
            _rawf = float(raw)
            _known = key in c_all
            ceil = float(c_all.get(key, 1.0)) or 1.0
            # [P0] 未知通道 / 越界数值不再被 ceiling 截断丢失信息：
            # 按观测幅度自适应量纲，并记录估算上限与越界幅度。
            if not _known:
                ceil = max(1.0, abs(_rawf))
                estimated.append(key)
            elif abs(_rawf) > ceil:
                ceil = abs(_rawf)
                overshoot[key] = round(abs(_rawf) / float(c_all.get(key, 1.0) or 1.0), 4)
            norm[key] = _clamp01(_rawf / ceil)
        except (TypeError, ValueError):
            dropped.append(key)

    if not norm:
        return {"value": None, "band": None, "grade": None, "range": None,
                "mode": "no_data", "channels": {}, "contributions": {},
                "dominant": None, "spread": None, "agreement": None,
                "used_channels": [], "dropped_channels": dropped,
                "estimated_channels": estimated, "overshoot": overshoot}

    if not _perception_multi_enabled():
        # 回滚路径：仅取 token_level（或首个可用通道）做旧式单通道分档
        primary = "token_level" if "token_level" in norm else next(iter(norm))
        band = classify_perception_entropy(norm[primary])
        return {"value": band["value"], "band": band["band"],
                "grade": band["grade"], "range": band["range"], "mode": "single",
                "channels": {primary: round(norm[primary], 4)},
                "contributions": {primary: 1.0}, "dominant": primary,
                "spread": 0.0, "agreement": 1.0,
                "used_channels": [primary], "dropped_channels": dropped}

    used = list(norm.keys())
    w_used = {k: max(0.0, float(w_all.get(k, 1.0 / len(used)))) for k in used}
    w_sum = sum(w_used.values())
    if w_sum <= 0:
        w_used = {k: 1.0 / len(used) for k in used}
        w_sum = 1.0
    w_norm = {k: v / w_sum for k, v in w_used.items()}

    value = sum(norm[k] * w_norm[k] for k in used)
    contributions = {k: round(norm[k] * w_norm[k], 4) for k in used}
    dominant = max(contributions.items(), key=lambda kv: kv[1])[0]
    vals = [norm[k] for k in used]
    mean = sum(vals) / len(vals)
    spread = (sum((x - mean) ** 2 for x in vals) / len(vals)) ** 0.5 if len(vals) > 1 else 0.0
    band = classify_perception_entropy(value)
    return {
        "value": band["value"],
        "band": band["band"],
        "grade": band["grade"],
        "range": band["range"],
        "mode": "multi",
        "channels": {k: round(norm[k], 4) for k in used},
        "contributions": contributions,
        "weights": {k: round(w_norm[k], 4) for k in used},
        "dominant": dominant,
        "spread": round(spread, 4),
        # 一致性：通道彼此越接近越可信；spread 达 0.5 视为完全撕裂
        "agreement": round(max(0.0, 1.0 - spread / 0.5), 4),
        "used_channels": used,
        "estimated_channels": estimated,
        "overshoot": overshoot,
        "dropped_channels": dropped,
    }




# ---------------------------------------------------------------------------
# 模块自检（纯函数，供冒烟 / 测试直接调用）
# ---------------------------------------------------------------------------

def _self_check() -> Dict[str, Any]:
    """确定性自检：手算对照 + E_b 值域验证（V8 第 4 项验证标准）。"""
    # calc_entropy：符号序列 [a,b,a,b] 熵应 = 1.0（2 类等概率）
    e1 = calc_entropy(["a", "b", "a", "b"])
    # 离散档位：单档 [1,1,1,1] 熵 = 0.0
    e2 = calc_entropy([1, 1, 1, 1], mode="discrete")
    # E_b 值域：全确定工具序列（无抖动/重试/降级）→ 分量少 → eb 偏低；构造均匀序列验证 [0,1]
    eb_full = calc_embodied_entropy({
        "tools": ["a", "a", "a", "a"], "latencies": [], "calls": 4,
        "retries": 0, "degrades": 0, "resources": {"cpu": 0.1},
    })
    eb_uniform = calc_embodied_entropy({
        "tools": ["a", "b", "c", "d"], "latencies": [10, 30, 20, 40], "calls": 4,
        "retries": 2, "degrades": 1, "resources": {"cpu": 0.5, "gpu": 0.6},
    })
    # S_c：手工代入 (D,O,C,R)=(0.26,0.37,0.12,0.25) 默认权重 → 期望 0.5（各分量=权重归一后）
    sc = calc_consciousness_entropy({"D_c": 0.5, "O_c": 0.5, "C_c": 0.5, "R_c": 0.5})
    # 感知熵分级
    band = classify_perception_entropy(0.62)
    # 派生熵
    der = calc_derived_entropy({
        "nodes": {"llm.request": 3, "tool.call": 2, "api.call": 1},
        "eb_snapshot": eb_uniform,
    })
    return {
        "calc_entropy_aabb_entropy": e1["entropy_bits"],
        "calc_entropy_ones_entropy": e2["entropy_bits"],
        "eb_full": eb_full,
        "eb_uniform": eb_uniform,
        "sc_mid": sc,
        "perception_band": band,
        "derived": der,
    }


if __name__ == "__main__":  # pragma: no cover
    import json
    print(json.dumps(_self_check(), ensure_ascii=False, indent=2))
