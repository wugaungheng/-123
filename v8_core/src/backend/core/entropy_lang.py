# -*- coding: utf-8 -*-
"""entropy_lang.py — 意识熵黑盒只读翻译层（P2 改造二）。

职责：把意识熵 S_c / 四分量 D_c O_c C_c R_c / state / regime 的数值与代号
翻译为自然语言中文解说文案，供 GUI / Web 等展示位一次性调用。

约束（与《IRE-AGI_V8 思维模式显示与黑盒可视化整合方案》第 3 章一致）：
- 纯函数：无副作用、无 IO、不依赖运行环境，便于单测。
- entropy.py 公式本体零改动：本模块只读其属性（value/state/regime/get_history）
  以及 desktop_gui 读取链中的 components 字典，绝不写入任何熵状态。
- 文案仅作"解释"：数值/代号原样保留并排展示，本模块不改写数据。

阈值说明：S_c 区间文案阈值独立于 entropy.get_state 的 ZEN/STABLE/AGITATED/
CRITICAL 判定（0.25/0.50/0.75）；两套阈值各自独立，互不修改。
"""

from __future__ import annotations

from typing import Any, Dict
__all__ = ["sc_band", "translate_sc", "translate_components", "translate_state", "translate_regime", "build_entropy_summary"]

# ---------------------------------------------------------------------------
# 常量表（文案与阈值，独立可配；改动不影响 entropy.py）
# ---------------------------------------------------------------------------

# S_c 区间阈值（0~1 归一化），区间为 [上一边界, 当前边界)
SC_BANDS: tuple[tuple[float, float, str], ...] = (
    (0.00, 0.25, "极低收敛区"),
    (0.25, 0.50, "低熵稳定区"),
    (0.50, 0.70, "适中平衡区"),
    (0.70, 0.90, "偏高活跃区"),
    (0.90, 1.01, "极高临界区"),
)

SC_BAND_TEXT: dict[str, str] = {
    "极低收敛区": "认知熵极低，系统处于高度收敛/静止态，对外界刺激响应弱，可能“思维固化”。",
    "低熵稳定区": "认知熵偏低，系统稳定但探索性不足，倾向于沿用既有规律。",
    "适中平衡区": "认知熵适中，处于健康的“规律利用 + 适度探索”平衡区。",
    "偏高活跃区": "认知熵偏高，系统活跃、信息负载大，接近失稳边界。",
    "极高临界区": "认知熵极高，系统濒临混沌/过载，需关注 CRITICAL 级干预。",
}

STATE_TEXT: dict[str, str] = {
    "ZEN": "禅定态：认知熵极低，系统安静收敛，几乎无扰动。",
    "STABLE": "稳定态：认知熵适中，系统健康运作，规律与探索平衡。",
    "AGITATED": "扰动态：认知熵偏高，系统活跃但接近失稳，需观察。",
    "CRITICAL": "临界态：认知熵过高/过载，建议触发干预或降载。",
}

REGIME_TEXT: dict[str, str] = {
    "operational": "运行态：当前以任务执行为主，倾向稳定输出。",
    "exploratory": "探索态：当前以探索/学习为主，倾向发散尝试。",
}

COMPONENT_TEXT: dict[str, str] = {
    "D_c": "认知多样性：当前思维广度为 {v:.3f}（0~1），越高代表接触/激活的概念越多元，越低代表话题越单一。",
    "O_c": "有序性：当前规律利用与连贯程度为 {v:.3f}，越高代表越遵循既有模式、对话越连贯。",
    "C_c": "结构化复杂度：当前信息组织复杂度为 {v:.3f}，越高代表表达结构越细密/密集。",
    "R_c": "本体运行态：综合资源与延迟健康度为 {v:.3f}，越低代表运行资源越紧张/故障风险越高。",
}

COMPONENT_LABELS: dict[str, str] = {
    "D_c": "认知多样性",
    "O_c": "有序性",
    "C_c": "结构化复杂度",
    "R_c": "本体运行态",
}

# ---------------------------------------------------------------------------
# S_c 区间翻译
# ---------------------------------------------------------------------------


def sc_band(value: float) -> str:
    """返回 S_c 所在区间名（极低收敛区 / 低熵稳定区 / 适中平衡区 / 偏高活跃区 / 极高临界区）。

    非有限数值（NaN/Inf）或越界值按边界规则归入最近区间，不抛异常。
    """
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = 0.0
    if v != v:  # NaN
        v = 0.0
    v = max(0.0, min(1.0, v))
    for lo, hi, name in SC_BANDS:
        if v < hi:
            return name
    return SC_BANDS[-1][2]


def translate_sc(value: float) -> str:
    """S_c 综合值 → 自然语言中文解说。"""
    band = sc_band(value)
    return SC_BAND_TEXT.get(band, "认知熵数值超出已知区间，请结合原值判断。")


# ---------------------------------------------------------------------------
# 四分量翻译
# ---------------------------------------------------------------------------


def translate_components(components: dict[str, Any] | None) -> dict[str, str]:
    """四分量数值字典 → 解释文本字典。

    仅翻译存在的分量键；缺失分量不编造文案（调用方可按需展示"暂无数据"）。
    """
    out: dict[str, str] = {}
    if not components or not isinstance(components, dict):
        return out
    for key in ("D_c", "O_c", "C_c", "R_c"):
        if key not in components:
            continue
        try:
            v = float(components[key])
        except (TypeError, ValueError):
            continue
        tmpl = COMPONENT_TEXT.get(key)
        if tmpl:
            out[key] = tmpl.format(v=v)
    return out


# ---------------------------------------------------------------------------
# state / regime 翻译
# ---------------------------------------------------------------------------


def translate_state(state: str | None) -> str:
    """state 四态 → 中文解说。未知代号原样返回并附加提示，不编造语义。"""
    if not state:
        return "状态未知：暂无可用认知状态。"
    return STATE_TEXT.get(
        str(state).strip().upper(),
        f"未知状态 {state}：请参考 S_c 数值与区间解说。",
    )


def translate_regime(regime: str | None) -> str:
    """regime 正交标注 → 中文解说。未知代号原样返回，不编造语义。"""
    if not regime:
        return "模式未知：暂无运行模式标注。"
    key = str(regime).strip().lower()
    return REGIME_TEXT.get(key, f"未知模式 {regime}：不影响 S_c 数值与 state 判定。")


# ---------------------------------------------------------------------------
# 组装完整解说
# ---------------------------------------------------------------------------


def build_entropy_summary(
    value: float | None,
    state: str | None = None,
    regime: str | None = None,
    components: dict[str, Any] | None = None,
) -> str:
    """组装一段完整的中文"意识熵解说"，供 GUI/Web 一次性展示。

    段落结构：
      1. S_c 数值 + 区间解说
      2. state 解说
      3. regime 解说
      4. 四分量逐项解说（存在才输出）
    文案旁保留原数值/代号，翻译层不改写任何数据。
    """
    lines: list[str] = []
    try:
        v = float(value) if value is not None else None
    except (TypeError, ValueError):
        v = None
    if v is None:
        lines.append("意识熵 S_c：暂无有效数值。")
    else:
        lines.append(f"意识熵 S_c = {v:.4f} —— {translate_sc(v)}")
    if state:
        lines.append(translate_state(state))
    if regime:
        lines.append(translate_regime(regime))
    comp_text = translate_components(components)
    for key in ("D_c", "O_c", "C_c", "R_c"):
        if key in comp_text:
            lines.append(comp_text[key])
    return "\n".join(lines)
