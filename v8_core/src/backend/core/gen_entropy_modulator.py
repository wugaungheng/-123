# -*- coding: utf-8 -*-
"""GenEntropyModulator —— 意识熵(S_c)驱动多模态生成调控层（本地闭环）。

对齐 ``backend/core/sc_token_entropy.py`` 的 ``ScSamplingModulator`` 风格：
- 输入：实时会话级 S_c（复用 ``read_session_sc()``），支持显式 sc_value / sc_state
  注入（自测/对照演示用），与生成链语义解耦；
- 输出：连续映射的生成参数包 —— 风格档 style_slot、配色板 palette（含马卡龙
  海洋 HEX）、帧率 fps / duration_ms、图形复杂度 complexity、动画节奏 rhythm /
  运动幅度 motion、画面密度 density；
- fail-safe：任何异常 / 无 S_c 信号均旁路返回默认参数（applied=False），
  绝不中断生成主链。

S_c 方向约定（与文本采样调制保持一致：高熵收敛、低熵探索）：
  - 低 S_c（<0.3）→ 简约留白 style_slot=minimal、低帧率、低密度、慢节奏；
  - 中 S_c（0.3~0.7）-> 平涂可爱 flatcute、马卡龙海洋、中速；
  - 高 S_c（>=0.7）-> 几何动感 geometric、高帧率、高复杂度、高密度、快节奏。
"""

from __future__ import annotations

import math
import time
from typing import Any, Dict, Optional
__all__ = ["read_gen_sc", "GenEntropyModulator", "build_generation_params", "log_generation_modulation"]

try:  # noqa: C901
    from backend import config as _config_mod
except Exception:  # noqa: BLE001
    _config_mod = None

logger = None
try:
    import logging
    logger = logging.getLogger("ire_agi.gen_entropy")
except Exception:  # noqa: BLE001
    pass


def _cfg(name: str, default: Any) -> Any:
    try:
        if _config_mod is not None:
            return getattr(_config_mod, name, default)
    except Exception:  # noqa: BLE001
        pass
    return default


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _state_of(sc: Optional[float]) -> str:
    """会话级三态分类（与 TokenEntropyOperator.classify 阈值一致）。"""
    if sc is None or not math.isfinite(float(sc)):
        return "normal"
    hi = float(_cfg("SC_TOKEN_EMBED_HIGH_THRESHOLD", 0.7) or 0.7)
    lo = float(_cfg("SC_TOKEN_EMBED_LOW_THRESHOLD", 0.3) or 0.3)
    from backend.core.dynamic_mapping import stage_of as _stage_of
    # [DYN 2026-11-07] 三态由统一阶段推导派生，边界可 V8_GEN_STAGE_* 覆盖；
    # 语义仍是"低熵/常规/高熵"，但切点只有一处来源。
    return str(_stage_of(float(sc), stages={"low_entropy": lo,
                                            "normal": math.nextafter(hi, 0.0),
                                            "high_entropy": 1.0},
                         env_prefix="V8_GEN_STAGE_")["stage"])


# ---------------------------------------------------------------------------
# 配色板（含马卡龙海洋调色板，参照样例帧 + 搜索参照图 HEX）
# ---------------------------------------------------------------------------
PALETTES: Dict[str, Dict[str, Any]] = {
    "macaron_ocean": {
        "name": "马卡龙海洋",
        "colors": [
            "#E0FBFC", "#98C1D9", "#3D5A80", "#2EC4B6",
            "#0B132B", "#FFF6E6", "#FFC6C6", "#FFD6E0",
        ],
        "stroke": "#0B132B",
    },
    "macaron_warm": {
        "name": "马卡龙暖阳",
        "colors": [
            "#FFF1E6", "#FAD2E1", "#FFC6C6", "#FFD6E0",
            "#FFB57D", "#E29578", "#6D6875", "#EAE2B7",
        ],
        "stroke": "#6D6875",
    },
    "forest": {
        "name": "自然森林",
        "colors": [
            "#CDEAC0", "#B7E4C7", "#95D5B2", "#74C69D",
            "#52B788", "#40916C", "#2D6A4F", "#D8F3DC",
        ],
        "stroke": "#2D6A4F",
    },
    "sunset": {
        "name": "落日暖调",
        "colors": [
            "#FFE3EC", "#FFB4A2", "#FFD6A5", "#FFF4B3",
            "#F4845F", "#BC4B51", "#6A4C93", "#FFC4D6",
        ],
        "stroke": "#6A4C93",
    },
    "minimal": {
        "name": "简约留白",
        "colors": [
            "#FFFFFF", "#F1F3F5", "#DEE2E6", "#ADB5BD",
            "#495057", "#212529", "#E9ECEF", "#CED4DA",
        ],
        "stroke": "#212529",
    },
}
DEFAULT_PALETTE = "macaron_ocean"

# 风格档（low -> minimal / normal -> flatcute / high -> geometric）
STYLE_SLOTS = {
    "low": "minimal 简约留白",
    "normal": "flatcute 平涂可爱",
    "high": "geometric 几何动感",
}

_OCEAN_HINTS = ("海洋", "海", "浪", "鹈鹕", "pelican", "栈道", "海边", "沙滩", "海鸥", "海风", "sea", "ocean", "beach")


def read_gen_sc(sc_value: Optional[float] = None,
                sc_state: Optional[str] = None) -> tuple:
    """解析 S_c 信号：优先显式注入，否则复用 read_session_sc() 读 live 实例。

    返回 (sc_value, state, source)；无信号/异常时 sc_value 为 None。
    """
    if sc_value is not None and isinstance(sc_value, (int, float)):
        sc = float(_clamp(sc_value, 0.0, 1.0))
        return sc, (sc_state or _state_of(sc)), "explicit"
    try:
        from backend.core.sc_token_entropy import read_session_sc
        v, state, source = read_session_sc()
        if v is None:
            return None, None, str(source or "no_sc_signal")
        sc = float(_clamp(v, 0.0, 1.0))
        return sc, (state or _state_of(sc)), str(source)
    except Exception as exc:  # noqa: BLE001
        return None, None, "error:" + type(exc).__name__


def _pick_palette(prompt: str, sc: float, style_slot: str) -> str:
    """按语义 + S_c 选择配色板；海洋语义优先马卡龙海洋。"""
    p = (prompt or "").lower()
    if any(k in p for k in _OCEAN_HINTS):
        return "macaron_ocean"
    # [DYN 2026-11-07] 候选池从 PALETTES 自动派生：新增调色板无需改代码即进入候选；
    # 位次越高候选越靠池尾（视觉更热烈），阈值可 V8_PALETTE_MIN_UPPER 覆盖。
    from backend.core.dynamic_mapping import _norm01
    t = _norm01(sc)
    if t < float(_cfg("V8_PALETTE_MIN_UPPER", 0.3) or 0.3):
        return "minimal"
    return _pick_by_hash(prompt, _palette_pool(t))


def _pick_by_hash(seed: str, candidates) -> str:
    h = 0
    for ch in str(seed):
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return candidates[h % len(candidates)]


def _palette_pool(t: float) -> list:
    """按熵位次从 PALETTES 自动派生候选池（排除已由语义分支处理的板）。"""
    keys = [k for k in PALETTES if k not in ("minimal", "macaron_ocean")]
    if not keys:
        return ["minimal"]
    n = len(keys)
    tt = max(0.0, min(1.0, t))
    center = int(round(tt * (n - 1)))
    width = min(n, max(2, int(round(n * (0.5 + 0.5 * (1.0 - tt))))))
    lo = max(0, center - width // 2)
    pool = keys[lo:lo + width]
    return pool or [keys[center]]


class GenEntropyModulator:
    """会话级 S_c -> 多模态生成参数（风格/配色/帧率/复杂度/节奏/密度）。"""

    @staticmethod
    def modulate(prompt: str = "",
                 sc_value: Optional[float] = None,
                 sc_state: Optional[str] = None,
                 **overrides: Any) -> dict[str, Any]:
        out: dict[str, Any] = {
            "applied": False,
            "state": "normal",
            "source": "",
            "reason": "disabled",
            "sc_value": None,
            "style_slot": STYLE_SLOTS["normal"],
            "palette": DEFAULT_PALETTE,
            "palette_name": PALETTES[DEFAULT_PALETTE]["name"],
            "colors": PALETTES[DEFAULT_PALETTE]["colors"],
            "stroke": PALETTES[DEFAULT_PALETTE]["stroke"],
            "fps": 24,
            "duration_ms": int(round(1000 / 24)),
            "complexity": 1.0,
            "motion": 1.0,
            "rhythm": 1.0,
            "density": 1.0,
            "reason": "",
        }
        try:
            if not bool(_cfg("GEN_ENTROPY_MODULATE_ENABLED", True)):
                out["reason"] = "gen_entropy_modulate_disabled"
                return out
            sc, state, source = read_gen_sc(sc_value, sc_state)
            if sc is None:
                out["reason"] = "no_sc_signal"
                out["source"] = source or ""
                return out
            state = state or _state_of(sc)
            # 连续因子 d ∈ [-1, 1]
            d = (sc - 0.5) * 2.0

            # 风格档：语义锁定 + 阈值三态
            if any(k in (prompt or "").lower() for k in ("海洋", "海", "鹈鹕", "pelican", "海边", "海鸥", "沙滩")):
                style_slot = "flatcute 平涂可爱"
            elif sc <= 0.3:
                style_slot = STYLE_SLOTS["low"]
            elif sc >= 0.7:
                style_slot = STYLE_SLOTS["high"]
            else:
                style_slot = STYLE_SLOTS["normal"]

            fps = int(round(_clamp(24.0 + d * 8.0, 12.0, 36.0)))
            duration_ms = int(round(1000.0 / fps))
            complexity = round(_clamp(1.0 + d * 0.7, 0.3, 1.7), 3)
            motion = round(_clamp(1.0 + d * 1.2, 0.3, 2.2), 3)
            rhythm = round(_clamp(1.0 + d * 0.9, 0.4, 1.9), 3)
            density = round(_clamp(1.0 + d * 0.7, 0.4, 1.7), 3)
            palette = _hex_palette = _pick_palette(prompt, sc, style_slot)

            out.update({
                "applied": True,
                "state": state,
                "source": source or "live",
                "sc_value": round(sc, 4),
                "style_slot": style_slot,
                "palette": palette,
                "palette_name": PALETTES[palette]["name"],
                "colors": PALETTES[palette]["colors"],
                "stroke": PALETTES[palette]["stroke"],
                "fps": fps,
                "duration_ms": duration_ms,
                "complexity": complexity,
                "motion": motion,
                "rhythm": rhythm,
                "density": density,
                "reason": "ok",
            })
            for k, v in (overrides or {}).items():
                if k in out:
                    out[k] = v
            return out
        except Exception as exc:  # noqa: BLE001
            if logger:
                logger.debug("GenEntropyModulator 失败（旁路）: %s", exc)
            out["reason"] = "error:" + type(exc).__name__
            return out


def build_generation_params(prompt: str = "",
                            sc_value: Optional[float] = None,
                            sc_state: Optional[str] = None,
                            **overrides: Any) -> dict[str, Any]:
    """供 gif_gen / image_gen 调用的便捷入口（fail-safe）。"""
    try:
        return GenEntropyModulator.modulate(prompt, sc_value, sc_state, **overrides)
    except Exception as exc:  # noqa: BLE001
        return {
            "applied": False, "state": "normal", "source": "",
            "reason": "error:" + type(exc).__name__,
            "sc_value": None, "style_slot": STYLE_SLOTS["normal"],
            "palette": DEFAULT_PALETTE,
            "palette_name": PALETTES[DEFAULT_PALETTE]["name"],
            "colors": PALETTES[DEFAULT_PALETTE]["colors"],
            "stroke": PALETTES[DEFAULT_PALETTE]["stroke"],
            "fps": 24, "duration_ms": 42, "complexity": 1.0,
            "motion": 1.0, "rhythm": 1.0, "density": 1.0,
        }


def _trace(record: dict[str, Any]) -> None:
    """写 generation 调制记录到 logs/gen_entropy_trace.jsonl（失败静默）。"""
    try:
        p = _cfg("GEN_ENTROPY_TRACE_LOG", "logs/gen_entropy_trace.jsonl")
        from pathlib import Path
        path = Path(str(p))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(_json_encode(record) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _json_encode(obj: Any) -> str:
    try:
        import json
        return json.dumps(obj, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        return str(obj)


def log_generation_modulation(prompt: str, params: dict[str, Any],
                              tool: str = "", **extra: Any) -> None:
    """记录一次生成调制的完整参数（可观测证据）。"""
    try:
        rec = {
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tool": tool or "",
            "prompt": prompt,
            "params": params,
        }
        rec.update({k: v for k, v in extra.items() if k not in rec})
        _trace(rec)
    except Exception:  # noqa: BLE001
        pass


# 兼容导出
modulate_sampling = GenEntropyModulator.modulate