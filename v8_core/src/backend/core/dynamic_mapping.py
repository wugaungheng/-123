"""连续动态映射（Dynamic Mapping）—— 取代一切"离散档位表/阈值阶梯"。

设计原则（与 V8 的 AGI 动态定位一致，任何静态写法都不进这个框架）：
1. 代码里不写档位阈值、不写参数名清单、不写档位取值表；
2. 区间 lo/hi 从运行时事实推导：显式 env > 活值包络 > 保底；
3. 曲线形状由参数自身合法域形态自动判定：整数域→整数插值，跨度过大→对数，其余线性；
4. 任意新增量自动纳入映射，无需改本文件；
5. 每次映射都回传可追溯元数据（lo/hi/shape/source），供审计归因。

使用者只需给"某个量的当前活值"与"归一化位次 x∈[0,1]"，即可得到该量的连续取值。
"""

from __future__ import annotations

import math
import os
from typing import Any, Optional
__all__ = ["envelope", "shape_of", "interp", "curve", "map_value", "map_all", "solve_power_anchor", "describe", "bias_curve", "stage_of", "risk_edges", "tier_of_score", "rank_cuts", "env_float", "weighted_cuts", "edge_of", "fallback_split", "tier_label"]

_EPS = 1e-12
_ENV_PREFIX = "V8_DYN_"


def _env_float(name: str, default: Optional[float] = None) -> Optional[float]:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _norm01(x: Any) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return 0.0
    if v != v:  # NaN
        return 0.0
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def envelope(name: str, live: Any, *, low_mult: Optional[float] = None,
             high_mult: Optional[float] = None) -> tuple[float, float, str]:
    """推导某参数的合法区间，返回 (lo, hi, source)。

    优先级：显式 env（<PREFIX><NAME>_LO/HI）> 活值包络（live×倍率）> 保底 ±1。
    倍率默认 0.5 / 2.0，可用 V8_DYN_LOW_MULT / V8_DYN_HIGH_MULT 全局调整。
    """
    try:
        live_v = float(live)
    except (TypeError, ValueError):
        live_v = 1.0
    key = str(name).upper().replace("-", "_")
    lo = _env_float(f"{_ENV_PREFIX}{key}_LO")
    hi = _env_float(f"{_ENV_PREFIX}{key}_HI")
    lm = low_mult if low_mult is not None else _env_float("V8_DYN_LOW_MULT", 0.5)
    hm = high_mult if high_mult is not None else _env_float("V8_DYN_HIGH_MULT", 2.0)
    src = "env"
    if lo is None:
        lo = live_v * float(lm if lm is not None else 0.5)
        src = "live_envelope"
    if hi is None:
        hi = live_v * float(hm if hm is not None else 2.0)
        src = "live_envelope"
    if hi < lo:
        lo, hi = hi, lo
    if lo == hi:
        # 活值为 0 时包络退化，给一个以 0 为中心的对称区间，避免除零
        lo, hi = min(0.0, live_v - 1.0), max(0.0, live_v + 1.0)
        src = "degenerate_guard"
    return float(lo), float(hi), src


def shape_of(lo: float, hi: float, kind: Any = None, *, log_ratio: float = 50.0) -> str:
    """由参数自身域形态推断曲线形状（不按参数名写死）。"""
    if kind is int:
        return "int"
    if lo <= 0.0 or hi <= 0.0:
        return "linear"
    try:
        ratio = float(hi) / max(float(lo), _EPS)
    except ZeroDivisionError:
        return "linear"
    return "log" if ratio >= float(log_ratio) else "linear"


def interp(x: Any, lo: float, hi: float, shape: str) -> float:
    """在 [lo, hi] 上按 x∈[0,1] 连续取值；端点严格命中，中间无跳变。"""
    t = _norm01(x)
    lo = float(lo)
    hi = float(hi)
    if shape == "int":
        return float(int(round(lo + (hi - lo) * t)))
    if shape == "log" and lo > 0.0 and hi > 0.0:
        a, b = math.log(lo), math.log(hi)
        return math.exp(a + (b - a) * t)
    return lo + (hi - lo) * t


def curve(x: Any, *, shape: str = "linear") -> float:
    """归一化曲线：linear / pow<k> / sqrt / log1p。shape 可运行时指定。"""
    t = _norm01(x)
    s = str(shape or "linear").strip().lower()
    if s.startswith("pow"):
        try:
            k = float(s[3:] or 1.0)
        except ValueError:
            k = 1.0
        return t ** k if k > 0 else t
    if s in ("sqrt", "root"):
        return math.sqrt(t)
    if s in ("log1p", "log"):
        if t <= 0.0:
            return 0.0
        return math.log1p(t * 9.0) / math.log(10.0)
    return t


def map_value(name: str, x: Any, live: Any, *, kind: Any = None,
              lo: Optional[float] = None, hi: Optional[float] = None,
              curve_shape: Optional[str] = None) -> dict:
    """单参数连续映射，返回取值与可追溯元数据。"""
    if kind is None:
        kind = int if isinstance(live, int) and not isinstance(live, bool) else type(live)
    if lo is None or hi is None:
        env_lo, env_hi, src = envelope(name, live)
        lo = env_lo if lo is None else lo
        hi = env_hi if hi is None else hi
    else:
        src = "explicit"
    shp = shape_of(lo, hi, kind)
    t = curve(x, shape=curve_shape or "linear") if curve_shape else _norm01(x)
    val = interp(t, lo, hi, shp)
    if kind is int:
        val = float(int(round(val)))
    return {"name": name, "value": val, "lo": lo, "hi": hi,
            "shape": shp, "source": src, "x": _norm01(x), "kind": getattr(kind, "__name__", str(kind))}


def map_all(baseline: dict, x: Any, *, skip: tuple = (),
            only: Optional[tuple] = None) -> dict[str, dict]:
    """对 baseline 中所有数值量统一连续映射。

    baseline 是"真实消费点当前活值"的镜像；本函数不含任何参数名清单：
    新增的数值项自动纳入，非数值项自动跳过。
    """
    out: dict[str, dict] = {}
    for name, live in (baseline or {}).items():
        if name in skip:
            continue
        if only is not None and name not in only:
            continue
        if isinstance(live, bool) or not isinstance(live, (int, float)):
            continue
        out[name] = map_value(name, x, live)
    return out


def solve_power_anchor(low_anchor_value: float, high_anchor_value: float,
                       low_x: float = 0.5) -> Optional[float]:
    """用两个运行时锚点反解幂曲线指数，使曲线在 low_x 处命中 low_anchor。

    典型用途：把"熵>0.5 给 1.5 / 熵>0.25 给 1.2"这类档位表，
    改写成一条经过 (0.5, 1.2) 与 (1.0, 1.5) 的连续曲线，行为与旧实现对齐但不跳变。
    """
    try:
        span_high = float(high_anchor_value)
        span_low = float(low_anchor_value)
    except (TypeError, ValueError):
        return None
    if span_high <= 0.0 or span_low <= 0.0 or low_x <= 0.0 or low_x >= 1.0:
        return None
    ratio = span_low / span_high
    if ratio <= 0.0 or ratio >= 1.0:
        return None
    try:
        return math.log(ratio) / math.log(low_x)
    except (ValueError, ZeroDivisionError):
        return None


def describe() -> dict:
    return {"module": __file__,
            "env_prefix": _ENV_PREFIX,
            "low_mult": _env_float(f"{_ENV_PREFIX}LOW_MULT", 0.5),
            "high_mult": _env_float(f"{_ENV_PREFIX}HIGH_MULT", 2.0),
            "shapes": ["linear", "log", "int", "pow<k>", "sqrt", "log1p"]}


def bias_curve(x: Any, high: float = 1.5, mid: float = 1.2, floor: float = 1.0) -> float:
    """熵 → 探索权重连续曲线（取代 sc>0.5→high / sc>0.25→mid 的阶梯）。

    以 (0.5, mid) 与 (1.0, high) 两个运行时锚点反解幂指数：旧档位值 mid 现在是
    曲线在 0.5 处的取值，端点仍命中 high，中间连续无跳变，新增熵源自动适配。
    """
    t = _norm01(x)
    try:
        f = float(floor); h = float(high); m = float(mid)
    except (TypeError, ValueError):
        return 1.0
    h = max(h, f); m = min(max(m, f), h)
    span = h - f
    if span <= 0.0:
        return round(f, 4)
    k = solve_power_anchor(m - f, span, 0.5) or 1.0
    return round(f + span * (t ** k), 4)


_STAGE_DEFAULTS = {"ZEN": 0.25, "STABLE": 0.5, "AGITATED": 0.75, "CRITICAL": 1.0}


def stage_of(x: Any, stages: Optional[dict] = None,
             env_prefix: str = "V8_STAGE_") -> dict:
    """连续量 → 阶段标签（保留可读标签，但边界是运行时事实而非散落硬编码）。

    各模块不再自己写 0.75/0.5/0.25；统一走本函数，边界可用
    V8_STAGE_<NAME>_UPPER 覆盖，新增阶段只需登记一条边界即可全仓生效。
    返回 {stage, x, upper, anchors}，下游既能按标签比较，也能拿到连续强度。
    """
    t = _norm01(x)
    table = dict(stages or _STAGE_DEFAULTS)
    merged = {}
    for name, up in table.items():
        v = _env_float(f"{env_prefix}{str(name).upper()}_UPPER", up)
        merged[name] = float(v if v is not None else up)
    ordered = sorted(merged.items(), key=lambda kv: kv[1])
    for name, up in ordered:
        if t <= up:
            return {"stage": name, "x": t, "upper": up, "anchors": merged}
    return {"stage": ordered[-1][0], "x": t, "upper": ordered[-1][1], "anchors": merged}

# ---------------------------------------------------------------------------
# [DYN 2026-11-07] 风险/完成度刻度统一：0.42 / 0.78 这类切点全仓只在这里出现一次
# 各模块只提供自己的"名字词表"（low/high、成功/失败、warning/caution…），
# 数值切点由本表派生，可用 V8_RISK_EDGE_<NAME> 覆盖；新增等级只加一行。
# ---------------------------------------------------------------------------
RISK_EDGES: tuple = ((0.0, "low"), (0.42, "medium"), (0.78, "high"), (0.95, "critical"))


def risk_edges() -> list:
    """当前生效刻度（名称, 该等级下界），按下界升序。"""
    out = []
    for up, name in RISK_EDGES:
        v = _env_float(f"V8_RISK_EDGE_{str(name).upper()}", up)
        out.append((str(name), float(v if v is not None else up)))
    return sorted(out, key=lambda kv: kv[1])


def tier_of_score(x: Any, edges: Optional[list] = None) -> dict:
    """连续分 → 等级（含连续强度，便于下游按强度而非标签决策）。"""
    t = _norm01(x)
    table = edges if edges is not None else risk_edges()
    ordered = sorted(((float(u), str(n)) for n, u in table), key=lambda kv: kv[0])
    edge_map = {n: u for u, n in ordered}
    pick, floor = ordered[0][1], ordered[0][0]
    for down, name in ordered:
        if t >= down:
            pick, floor = name, down
    return {"tier": pick, "x": t, "floor": floor, "edges": edge_map}


FALLBACK_SPLIT: tuple = (0.4, 0.7)


def rank_cuts(values, low_q: Optional[float] = None,
              high_q: Optional[float] = None) -> dict:
    """样本内相对位次切分（弱项上界 / 强项下界），边界由分布本身决定。

    样本不足或分布退化（两切点相等）时 usable=False，调用方回退参考刻度
    （FALLBACK_SPLIT，可 V8_SPLIT_REF_LOW / V8_SPLIT_REF_HIGH 覆盖），
    保证"谁是强项"永远随实际数据走，而不是写死的 0.4/0.7。
    """
    lq = float(_env_float("V8_RANK_LOW_Q", 0.3) if low_q is None else low_q)
    hq = float(_env_float("V8_RANK_HIGH_Q", 0.7) if high_q is None else high_q)
    vals = sorted(float(v) for v in values if v is not None)
    n = len(vals)

    if n < 3:
        return {"low": None, "high": None, "n": n, "usable": False,
                "low_q": lq, "high_q": hq}
    # 弱项取向下取整位次、强项取向上取整位次，避免小样本两切点落在同一元素
    i_lo = min(n - 1, max(0, math.floor(lq * (n - 1))))
    i_hi = min(n - 1, max(0, math.ceil(hq * (n - 1))))
    lo, hi = vals[i_lo], vals[i_hi]
    return {"low": lo, "high": hi, "n": n, "usable": bool(hi > lo),
            "low_q": lq, "high_q": hq}


def env_float(name: str, default: float = 0.0) -> float:
    """公开的可覆盖标量读取：env 未设置时取 default（供"参考值"类参数用）。"""
    v = _env_float(name, default)
    try:
        return float(default if v is None else v)
    except (TypeError, ValueError):
        return float(default)


def weighted_cuts(values, weights=None, low_q: Optional[float] = None,
                  high_q: Optional[float] = None) -> dict:
    """加权位次切分：权重只移动切点位置，对象本身不因权重低被排除在池外。

    与 rank_cuts 的唯一差别是"计数单位从条目变成权重"：淡出的只是影响力，
    不是参与资格——避免把"样本量不足"写成准入白名单。
    """
    lq = float(_env_float("V8_RANK_LOW_Q", 0.3) if low_q is None else low_q)
    hq = float(_env_float("V8_RANK_HIGH_Q", 0.7) if high_q is None else high_q)
    wlist = list(weights) if weights is not None else []
    pairs = []
    for i, v in enumerate(values):
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        w = 1.0
        if i < len(wlist):
            try:
                w = max(0.0, float(wlist[i]))
            except (TypeError, ValueError):
                w = 1.0
        pairs.append((fv, w))
    n = len(pairs)
    if n == 0:
        return {"low": None, "high": None, "n": 0, "usable": False,
                "low_q": lq, "high_q": hq, "total_weight": 0.0}
    total = sum(w for _, w in pairs)
    if total <= 0.0:
        base = rank_cuts([v for v, _ in pairs], lq, hq)
        base["total_weight"] = 0.0
        return base
    pairs.sort(key=lambda p: p[0])

    def _at(q: float) -> float:
        target = q * total
        acc = 0.0
        for v, w in pairs:
            acc += w
            if acc >= target:
                return float(v)
        return float(pairs[-1][0])

    lo_v, hi_v = _at(lq), _at(hq)
    return {"low": lo_v, "high": hi_v, "n": n, "usable": bool(hi_v > lo_v),
            "low_q": lq, "high_q": hq, "total_weight": total}


def edge_of(name: str, default: float = 0.0) -> float:
    """取某等级的下界（如 "high" -> 0.78），供"是否越过某刻度"的判定复用。"""
    return float(dict(risk_edges()).get(str(name), default))


def fallback_split() -> tuple:
    lo = _env_float("V8_SPLIT_REF_LOW", FALLBACK_SPLIT[0])
    hi = _env_float("V8_SPLIT_REF_HIGH", FALLBACK_SPLIT[1])
    return (float(lo if lo is not None else FALLBACK_SPLIT[0]),
            float(hi if hi is not None else FALLBACK_SPLIT[1]))


def tier_label(x: Any, names: Optional[dict] = None, edges: Optional[list] = None) -> str:
    """连续分 → 调用方词表里的标签（names 缺省则直出刻度名）。"""
    tier = str(tier_of_score(x, edges)["tier"])
    if not names:
        return tier
    return str(names.get(tier, tier))
