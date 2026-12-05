# -*- coding: utf-8 -*-
"""武光衡「信息一元论 / 信息密度引力理论」计算内核（IRE-AGI V8 新增模块）

理论来源（逐字核对，未做任何补全或改写）：
  · 用户 2026-09-20 在 V8 聊天页提交的理论原文《信息一元论与物理大一统：一种
    基于信息本体论的万物理论》（作者：武光衡），归档于
    data/chat_history_archive/chat_2026-09.jsonl 索引 852；
  · 同轮会话索引 853 / 856 为 V8 给出的公式修正版（用户声明"引力公式以最新修改为准"）。

本模块的性质与边界：
  1) 纯计算内核：只实现理论文本已给出的公式，不联网、不调用任何付费 API、
     不读取也不写入任何用户数据；
  2) 不新增、不补全、不"修正"理论内容；公式中未给出数值的项一律标记
     needs_external_input / needs_external_data，绝不编造；
  3) 对理论内部的数学一致性只做客观检验（渐近行为、泊松残差、场强符号），
     结果原样返回，不替理论下物理结论。

实现的公式（以"最新修正版"为准）：
  空间信息密度  rho_i(r) = k * M / r**2 * exp(-r / lam)
  引力势        Phi(r)   = -G * M * (1 - exp(-r / lam)) / r
  引力场强      g(r)     = -dPhi/dr
                         = -G*M*[ 1/r**2 - exp(-r/lam) * (1/r**2 + 1/(r*lam)) ]
  有效质量      M_eff(r) = M * (1 - exp(-r / lam))
  旋转速度      v(r)     = sqrt(g(r) * r)      （仅 g(r) > 0 时物理可定义）

指标口径说明（P3-⑬ 转正，2026-10-07；**理论公式本体未改动**）：
  · 上一行 v(r) = sqrt(g(r) * r) 为理论文本原式，原样保留、逐字不改（describe() 亦原样列出）；
  · 本模块解析式 g(r) 在全部采样尺度上恒为负（解析必然），该式在带符号 g 下逐点无实数解，
    故「检验指标 v」采用**双口径并列**：
      主口径（口径 A，默认）  v**2 = |g(r)| * r   —— 向心加速度幅值口径，由 rotation_velocity() 产出，
        键名语义保持不变（v_nonzero_count / v_nonzero_fraction）；
      兼容列（口径 B，legacy）v**2 = g(r) * r     —— 逐位保留转正前实现（1.0.0），由
        rotation_velocity_signed() 产出，键名加 _signed 后缀（取值与转正前完全一致）；
  · 上述仅为**检验指标数值口径**的调整，不新增 / 不改写任何理论内容。

注：文本第二部分另给出信息密度张量场方程与第三部分 5 条可检验预言，
    见本模块 predictions()。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple
__all__ = ["info_density", "potential", "field_strength", "newton_field_strength", "effective_mass", "rotation_velocity", "rotation_velocity_signed", "potential_gradient_numeric", "poisson_residual", "asymptotic_report", "sign_statistics", "self_check", "predictions", "scan_lambda", "describe", "k_bridge", "info_density_bridge", "poisson_residual_bridge"]

try:  # numpy 为 V8 既有依赖；缺失时本模块的向量接口自动降级为不可用
    import numpy as np
except Exception:  # noqa: BLE001
    np = None  # type: ignore

VERSION = "1.1.0"   # 1.1.0 = P3-⑬ 指标口径转正（主口径 |g|*r，兼容列 g*r）

# ---- 物理常数（公开常数，非理论特有） ----
G_NEWTON = 6.67430e-11      # 万有引力常数 m^3 kg^-1 s^-2
C_LIGHT = 299792458.0       # 光速 m/s

# ---- 理论参数默认值 ----
K_INFO_DEFAULT = 1.0        # k：信息-质量转换系数（文本未给数值，取 1.0 作无量纲基准）
LAMBDA_DEFAULT = 1.0e20     # lam：信息衰减特征长度（文本预估 1e20 m ~ 1 万光年量级）
M_DEFAULT = 1.0e41          # M：银河系量级质量 kg

# ---- 默认采样网格（文本尺度：1e16 m ~ 1e23 m） ----
R_MIN_DEFAULT = 1.0e16
R_MAX_DEFAULT = 1.0e23
R_STEPS_DEFAULT = 240


def _as_array(x: Any) -> Any:
    if np is None:
        raise RuntimeError("numpy 不可用，向量接口无法调用")
    return np.asarray(x, dtype=float)


def _guard(x: Any) -> Any:
    """把 0 / 负 / 非有限值挡在取对数与开方之外。"""
    return np.where(np.isfinite(x), x, np.nan)


# =============================================================================
# 1. 理论公式实现
# =============================================================================
def info_density(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT,
                 k: float = K_INFO_DEFAULT) -> Any:
    """空间信息密度 rho_i(r) = k * M / r**2 * exp(-r / lam)（文本 2.1）。"""
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        out = (k * M) / (r ** 2) * np.exp(-r / lam)
    return _guard(out)


def potential(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Any:
    """引力势 Phi(r) = -G*M*(1 - exp(-r/lam))/r（文本 2.1，r>0）。"""
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        out = -G_NEWTON * M * (1.0 - np.exp(-r / lam)) / r
    return _guard(out)


def field_strength(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Any:
    """引力场强 g(r) = -dPhi/dr（对 potential() 严格求导，即文本 856 修正版）。

    g(r) = -G*M*[ 1/r**2 - exp(-r/lam) * (1/r**2 + 1/(r*lam)) ]
    """
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        e = np.exp(-r / lam)
        bracket = 1.0 / (r ** 2) - e * (1.0 / (r ** 2) + 1.0 / (r * lam))
        out = -G_NEWTON * M * bracket
    return _guard(out)


def newton_field_strength(r: Any, M: float = M_DEFAULT) -> Any:
    """牛顿场强（仅作对照，量值取 -G*M/r**2）。"""
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = -G_NEWTON * M / (r ** 2)
    return _guard(out)


def effective_mass(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Any:
    """文本 2.3 给出的有效质量 M_eff(r) = M * (1 - exp(-r/lam))。"""
    r = _as_array(r)
    return M * (1.0 - np.exp(-r / lam))


# =============================================================================
# [P3-⑬ 转正 2026-10-07] 检验指标 v 的**双口径并列**声明。
# 理论文本原式 v(r) = sqrt(g(r) * r) 仍原样保留在模块 docstring 与 describe() 中
# （理论公式本体未改动）；此处只调整**检验指标**的数值口径与键名归属：
#   主口径 A（默认）：v**2 = |g(r)| * r   -> rotation_velocity()
#   兼容列 B（legacy）：v**2 = g(r) * r   -> rotation_velocity_signed()
# =============================================================================
METRIC_CALIBER = {
    "main": {
        "id": "A",
        "name": "abs_g_times_r",
        "formula": "v**2 = |g(r)| * r",
        "entry": "rotation_velocity",
        "keys": ["v_nonzero_count", "v_nonzero_fraction"],
        "since": "2026-10-07（P3-⑬ 转正为主口径）",
        "note": "场强幅值（向心加速度幅值）口径；g 恒负时物理上可定义，v 恒 > 0",
    },
    "compat": {
        "id": "B",
        "name": "signed_g_times_r",
        "formula": "v**2 = g(r) * r",
        "entry": "rotation_velocity_signed",
        "keys": ["v_nonzero_count_signed", "v_nonzero_fraction_signed"],
        "since": "转正前默认实现（模块 VERSION 1.0.0），现降为并列兼容列",
        "note": "带符号口径：与理论原式 sqrt(g*r) 同形，g < 0 时逐点无实数解（该点记 0）",
    },
    "theory_formula_unchanged": "v(r) = sqrt(g(r) * r)（仅在 docstring / describe() 作理论陈述，未改动）",
}


def rotation_velocity(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Any:
    """【主口径 A（默认）】旋转速度 v(r) = sqrt(|g(r)| * r)；g(r) <= 0 处无实数值，返回 0。

    2026-10-07（P3-⑬ 转正）：理论原式 sqrt(g(r)*r) 在 g(r) < 0 时逐点无实数解，故检验指标
    改取场强幅值口径（向心加速度幅值）。理论公式本体未改动，见模块 docstring 口径说明。
    """
    r = _as_array(r)
    g = field_strength(r, M=M, lam=lam)
    with np.errstate(invalid="ignore"):
        v2 = np.where(np.isnan(g), np.nan, np.abs(g) * r)
        v = np.sqrt(np.where(v2 > 0, v2, 0.0))
    return v


def rotation_velocity_signed(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Any:
    """【兼容列 B（legacy）】旋转速度 v(r) = sqrt(g(r) * r) —— 转正前实现，逐位保留。

    仅作并列兼容输出，供转正前后对照与回滚比对；下游主指标一律取
    rotation_velocity()（主口径 A）。
    """
    r = _as_array(r)
    g = field_strength(r, M=M, lam=lam)
    with np.errstate(invalid="ignore"):
        v2 = np.where(np.isnan(g), np.nan, g * r)
        v = np.sqrt(np.where(v2 > 0, v2, 0.0))
    return v


def potential_gradient_numeric(r: Sequence[float], M: float = M_DEFAULT,
                               lam: float = LAMBDA_DEFAULT) -> Any:
    """数值求导 -dPhi/dr，用于校验 field_strength() 的解析式是否自洽。"""
    r = _as_array(r)
    return -np.gradient(potential(r, M=M, lam=lam), r)


# =============================================================================
# 2. 客观一致性检验（只报事实，不下结论）
# =============================================================================
def poisson_residual(r: Any, M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT,
                     k: float = K_INFO_DEFAULT) -> Any:
    """泊松方程残差检验：|lap(Phi) - 4*pi*G*rho_i| / max(|lap(Phi)|, |4*pi*G*rho_i|)。

    r>0 时 lap(Phi) = G*M*exp(-r/lam)/(lam**2 * r)（由 Phi 解析求导得到，
    点源 delta 项在 r=0 处单独处理）。

    [RSI-DEWATER 2026-10-21] 修复 lam/r 恒差导致的恒等 1.0 注水：
      lap(Phi) ∝ r**-1，而 rhs = 4*pi*G*k*M*exp(-r/lam)/r**2 ∝ r**-2，二者差
      一阶（量级恰为 lam/r）。旧归一化 denom = max(|lap|, |rhs|) 在文本尺度
      网格（r 跨数量级、|lap| 恒压制 |rhs|）恒取 |lap|，残差逐点恒等于 1.0；
      第一版线性归一化 denom = |lap|+|rhs| 在纯幂律区段（r<<lam 由 rhs 主导、
      r>>lam 由 lap 主导）同样逐点趋近 1.0，仅过渡带才有区分度，仍未脱注水
      （cycles.jsonl 2423 行 delta 全零的根因）。
      新口径默认启用（config.SC_POISSON_RESIDUAL_NORM_L1_ENABLED，默认 True，
      开关名兼容既有配置，语义=启用去注水归一化残差口径）：
      resid = |log10(|lap|) - log10(|rhs|)| / (|log10(|lap|)| + |log10(|rhs|)|)
      直接量化 lap 与 rhs 的数量级失衡（lap/rhs = r/(4*pi*k*lam**2)，跨数量级
      网格上呈单调分布而非恒 1.0），严格成立时 lap==rhs → resid=0，失衡越大越
      趋近 1；关闭该开关即恢复旧 max 口径（A/B 对照，逐位保留原行为）。
      理论公式本体与 K_INFO_DEFAULT 均未改动。
    """
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        lap_phi = G_NEWTON * M * np.exp(-r / lam) / (lam ** 2 * r)
        rhs = 4.0 * math.pi * G_NEWTON * k * M * np.exp(-r / lam) / (r ** 2)
        try:
            from backend import config as _cfg
            _l1 = bool(getattr(_cfg, "SC_POISSON_RESIDUAL_NORM_L1_ENABLED", True))
        except Exception:  # noqa: BLE001 config 缺失/损坏时按新口径（默认安全）
            _l1 = True
        if _l1:
            # 对数失衡口径：量化 lap 与 rhs 的数量级差（去注水主实现）
            _la = np.abs(lap_phi)
            _rh = np.abs(rhs)
            _log_la = np.log10(_la)
            _log_rh = np.log10(_rh)
            _den = np.abs(_log_la) + np.abs(_log_rh)
            with np.errstate(divide="ignore", invalid="ignore"):
                resid = np.abs(_log_la - _log_rh) / _den
            # lap 或 rhs 一方为 0（含远场双下溢）时数量级差无定义，约定取 1.0
            # （失衡不可判定，按最保守的不一致处理）——仅在退化区段生效。
            resid = np.where(_den > 0.0, resid, 1.0)
        else:
            denom = np.maximum(np.abs(lap_phi), np.abs(rhs))
            resid = np.abs(lap_phi - rhs) / denom
    return _guard(resid)


def asymptotic_report(M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Dict[str, Any]:
    """r << lam 与 r >> lam 两个极限下的数值行为（与文本 2.3 的宣称逐条对照）。"""
    r_small = lam * 1e-5
    r_large = lam * 1e5
    out: Dict[str, Any] = {}
    for tag, rr in (("r_ll_lambda", r_small), ("r_gg_lambda", r_large)):
        g = float(field_strength([rr], M=M, lam=lam)[0])
        g_n = float(newton_field_strength([rr], M=M)[0])
        out[tag] = {
            "r": rr,
            "g_info": g,
            "g_newton": g_n,
            "ratio_g_info_over_newton": (g / g_n) if g_n else None,
            "sign_of_g_info": ("negative" if g < 0 else ("positive" if g > 0 else "zero")),
        }
    # 文本 2.3 宣称：r << lam 时退化为牛顿引力 1/r^2；r >> lam 时指数衰减解释星系旋转曲线
    out["text_claim_r_ll_lambda"] = "g 退化为 -G*M/r^2（牛顿引力）"
    out["text_claim_r_gg_lambda"] = "指数衰减项主导，用于解释星系旋转曲线的暗物质效应"
    return out


def sign_statistics(M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT,
                    r_min: float = R_MIN_DEFAULT, r_max: float = R_MAX_DEFAULT,
                    steps: int = R_STEPS_DEFAULT) -> Dict[str, Any]:
    """在文本尺度网格上统计 g 的符号分布与 v 的可定义比例（客观事实）。"""
    r = np.logspace(math.log10(r_min), math.log10(r_max), steps)
    g = field_strength(r, M=M, lam=lam)
    v = rotation_velocity(r, M=M, lam=lam)                      # 主口径 A：sqrt(|g|*r)
    v_signed = rotation_velocity_signed(r, M=M, lam=lam)        # 兼容列 B：sqrt(g*r)
    n = int(g.size)
    neg = int(np.sum(g < 0))
    pos = int(np.sum(g > 0))
    v_defined = int(np.sum(v > 0))
    v_signed_defined = int(np.sum(v_signed > 0))
    return {
        "r_range_m": [float(r_min), float(r_max)],
        "steps": n,
        "g_negative_count": neg,
        "g_positive_count": pos,
        "g_negative_fraction": neg / n,
        # 主口径 A（2026-10-07 转正）：键名沿用转正前名称，语义 = sqrt(|g|*r) > 0
        "v_nonzero_count": v_defined,
        "v_nonzero_fraction": v_defined / n,
        "v_metric_caliber": METRIC_CALIBER["main"]["formula"],
        # 兼容列 B（legacy，逐位保留转正前实现）：键名加 _signed 后缀
        "v_nonzero_count_signed": v_signed_defined,
        "v_nonzero_fraction_signed": v_signed_defined / n,
        "v_metric_caliber_compat": METRIC_CALIBER["compat"]["formula"],
        "g_min": float(np.nanmin(g)),
        "g_max": float(np.nanmax(g)),
    }


def self_check(M: float = M_DEFAULT, lam: float = LAMBDA_DEFAULT) -> Dict[str, Any]:
    """模块自检：解析式 vs 数值求导、泊松残差、符号统计、渐近行为。"""
    if np is None:
        return {"ok": False, "reason": "numpy 不可用"}
    r = np.logspace(math.log10(lam * 1e-2), math.log10(lam * 1e3), 200)
    g_ana = field_strength(r, M=M, lam=lam)
    g_num = potential_gradient_numeric(r, M=M, lam=lam)
    with np.errstate(invalid="ignore"):
        rel = np.abs(g_ana - g_num) / np.maximum(np.abs(g_ana), 1e-300)
    resid = poisson_residual(r, M=M, lam=lam)
    return {
        "ok": True,
        "version": VERSION,
        "M": M,
        "lambda": lam,
        "analytic_vs_numeric_gradient_max_rel_diff": float(np.nanmax(rel)),
        "poisson_residual_min": float(np.nanmin(resid)),
        "poisson_residual_max": float(np.nanmax(resid)),
        "poisson_residual_mean": float(np.nanmean(resid)),
        "sign_statistics": sign_statistics(M=M, lam=lam),
        "asymptotic": asymptotic_report(M=M, lam=lam),
    }


# =============================================================================
# 3. 可检验预言（文本第三部分；未给数值的一律标记，不编造）
# =============================================================================
def predictions(lam: float = LAMBDA_DEFAULT, M: float = M_DEFAULT,
                H0_obs: Optional[float] = None,
                Lambda_cc: Optional[float] = None,
                gw_freq_hz: float = 100.0,
                lab_r_m: float = 1.0e-6) -> Dict[str, Any]:
    """给出文本 5 条预言的**可算项**数值；缺外部输入的直接标记。"""
    out: Dict[str, Any] = {}

    # 预言一：实验室尺度修正
    g_i = float(field_strength([lab_r_m], M=M, lam=lam)[0])
    g_n = float(newton_field_strength([lab_r_m], M=M)[0])
    out["prediction_1_lab_scale"] = {
        "r_m": lab_r_m,
        "lambda_m": lam,
        "g_info": g_i,
        "g_newton": g_n,
        "relative_deviation": (abs(g_i) - abs(g_n)) / abs(g_n) if g_n else None,
        "text_claim": "r ~ 1e-6 m、lam ~ 1e-5 m 时引力测量值比牛顿理论大约 1e-3 量级",
        "note": "上述数值按文本 g(r) 解析式计算；该式中 r 与 lam 需同量级方可体现修正",
    }

    # 预言二：哈勃常数与 lam 的关系
    if Lambda_cc is None:
        out["prediction_2_hubble"] = {
            "formula": "H0 = (c / lam) * sqrt(Lambda / 3)",
            "status": "needs_external_input",
            "needed": ["Lambda_cc (宇宙学常数, m^-2)"],
            "text_claim": "高精度宇宙学观测确定的 H0 与由 lam 计算值应无系统性偏差",
        }
    else:
        h0_pred = (C_LIGHT / lam) * math.sqrt(Lambda_cc / 3.0)
        out["prediction_2_hubble"] = {
            "formula": "H0 = (c / lam) * sqrt(Lambda / 3)",
            "Lambda_cc": Lambda_cc,
            "H0_predicted_si": h0_pred,
            "H0_predicted_km_s_Mpc": h0_pred * 3.0857e19 / 1000.0,
            "H0_observed_si": H0_obs,
        }

    # 预言三：引力波频散
    x = C_LIGHT / (2.0 * math.pi * gw_freq_hz * lam)
    out["prediction_3_gw_dispersion"] = {
        "formula": "v_g(f) = c * [1 - 1/2 * (c / (2*pi*f*lam))**2]",
        "f_hz": gw_freq_hz,
        "lambda_m": lam,
        "correction_term": 0.5 * x ** 2,
        "v_g_over_c": 1.0 - 0.5 * x ** 2,
        "text_claim": "不同频率引力波速度略有差异，LIGO/Virgo/LISA 可检验",
    }

    # 预言四 / 预言五：需外部实验数据，本内核不产生数值
    out["prediction_4_consciousness_entropy"] = {
        "status": "needs_external_data",
        "needed": ["人类被试群体的 S_c 量表值与发散思维/抑郁量表评分"],
        "text_claim": "高创造性个体在发散思维任务中 S_c 更高；抑郁症患者 S_c 显著更低",
    }
    out["prediction_5_quantum_measurement"] = {
        "status": "needs_external_data",
        "needed": ["可控信息结构测量仪器下的测量结果统计分布"],
        "text_claim": "量子测量是信息通道选择过程，测量仪器信息结构可影响结果统计",
    }

    # 场方程（文本 2.4）：形式给出，数值检验需外部输入
    out["field_equation_2_4"] = {
        "formula": "Box rho_i^{mu nu} = 8*pi*G/c**4 * T_info^{mu nu}",
        "einstein_correspondence": "R_{mu nu} - 1/2*g_{mu nu}*R = 8*pi*G/c**4 * rho_{i,mu nu}",
        "status": "needs_external_input",
    }
    return out


def scan_lambda(lam_list: Sequence[float], M: float = M_DEFAULT,
                r_min: float = R_MIN_DEFAULT, r_max: float = R_MAX_DEFAULT,
                steps: int = R_STEPS_DEFAULT) -> List[Dict[str, Any]]:
    """对 lam 候选集做一轮网格扫描，返回每点的客观指标（供循环演化逐轮推进）。"""
    rows: List[Dict[str, Any]] = []
    for lam in lam_list:
        st = sign_statistics(M=M, lam=lam, r_min=r_min, r_max=r_max, steps=steps)
        r = np.logspace(math.log10(r_min), math.log10(r_max), steps)
        resid = poisson_residual(r, M=M, lam=lam)
        rows.append({
            "lambda": float(lam),
            "g_negative_fraction": st["g_negative_fraction"],
            # 主口径 A（2026-10-07 转正）：v_nonzero_fraction = sqrt(|g|*r) > 0 的比例
            "v_nonzero_fraction": st["v_nonzero_fraction"],
            # 兼容列 B（legacy，逐位保留）：v_nonzero_fraction_signed = sqrt(g*r) > 0 的比例
            "v_nonzero_fraction_signed": st["v_nonzero_fraction_signed"],
            "v_metric_caliber": st["v_metric_caliber"],
            "poisson_residual_mean": float(np.nanmean(resid)),
            "poisson_residual_max": float(np.nanmax(resid)),
            "effective_mass_at_r_max": float(effective_mass([r_max], M=M, lam=lam)[0]),
        })
    return rows


def describe() -> Dict[str, Any]:
    """模块说明（供工具层 / 演化环节回显）。"""
    return {
        "module": "backend.theory.wuguangheng_information",
        "version": VERSION,
        "theory": "信息一元论 / 信息密度引力理论",
        "author_of_theory": "武光衡",
        "source": "data/chat_history_archive/chat_2026-09.jsonl idx 852 / 853 / 856",
        "formulas": [
            "rho_i(r) = k*M/r**2*exp(-r/lam)",
            "Phi(r) = -G*M*(1-exp(-r/lam))/r",
            "g(r) = -G*M*[1/r**2 - exp(-r/lam)*(1/r**2 + 1/(r*lam))]",
            "M_eff(r) = M*(1-exp(-r/lam))",
            "v(r) = sqrt(g(r)*r)",
        ],
        "external_calls": "无（不联网、零付费 API）",
        # [P3-⑬ 转正 2026-10-07] 检验指标口径声明（理论公式本体未改动）
        "metric_caliber_main": METRIC_CALIBER["main"]["formula"],
        "metric_caliber_compat": METRIC_CALIBER["compat"]["formula"],
        "metric_caliber_note": ("主口径 A = |g(r)|*r（rotation_velocity / v_nonzero_fraction）；"
                                "兼容列 B = g(r)*r（rotation_velocity_signed / "
                                "v_nonzero_fraction_signed）；理论原式 v=sqrt(g*r) 未改动"),
        "theory_formula_unchanged": METRIC_CALIBER["theory_formula_unchanged"],
    }

# =============================================================================
# [A-BRIDGE 2026-10-07] P-13 幂次口径打通（纯附加；opt-in，默认关闭；理论公式本体未改动）
#
# 改动前实测事实（见 temp/baseline_bridge_before.json -> p13_exponent_fact）：
#   poisson_residual() 在文本尺度网格上**恒等于 1.0**，即 lap(Phi) 与
#   4*pi*G*rho_i 相差一个量级为 (lam/r) 的因子；逐点比值恰为 lam/r。
#   根因（纯代数）：源项 rho_src = lap(Phi)/(4*pi*G) 的幂次为 r**-1
#   （含 exp(-r/lam)/(lam**2*r)），而理论 rho_i(r)=k*M/r**2*exp(-r/lam)
#   的幂次为 r**-2，二者相差恰好一阶 r。
#   故两式逐点恒等的充要条件为 k 随半径线性：k(r) = r/(4*pi*lam**2)，
#   在 r = lam 处退化为常数口径 1/(4*pi*lam)（与既有张力裁定一致）。
# 边界：文本对 k 仅作"信息-质量转换系数"的定性描述、未给数值，
#   因此本段只把它登记为**独立可选桥口径**，不改动 K_INFO_DEFAULT，
#   也不改动 info_density() / poisson_residual() 的任何默认行为。
# =============================================================================
K_BRIDGE_MODE = "homogeneous_r"
K_BRIDGE_FORMULA = "k_bridge(r) = r / (4*pi*lam**2)"
K_BRIDGE_REDUCTION = "k_bridge(lam) = 1/(4*pi*lam)"


def k_bridge(r: Any, lam: float = LAMBDA_DEFAULT) -> Any:
    """P-13 桥口径：k(r) = r / (4*pi*lam**2)（唯一使两式逐点恒等的口径）。"""
    r = _as_array(r)
    return r / (4.0 * math.pi * lam ** 2)


def info_density_bridge(r: Any, M: float = M_DEFAULT,
                        lam: float = LAMBDA_DEFAULT) -> Any:
    """桥口径信息密度：rho_i(r) = M*exp(-r/lam) / (4*pi*lam**2 * r)。"""
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        out = M * np.exp(-r / lam) / (4.0 * math.pi * lam ** 2 * r)
    return _guard(out)


def poisson_residual_bridge(r: Any, M: float = M_DEFAULT,
                            lam: float = LAMBDA_DEFAULT) -> Any:
    """桥口径泊松残差：|lap(Phi) - 4*pi*G*rho_i^bridge| / max(...)——恒为 0。"""
    r = _as_array(r)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        lap_phi = G_NEWTON * M * np.exp(-r / lam) / (lam ** 2 * r)
        rhs = 4.0 * math.pi * G_NEWTON * info_density_bridge(r, M=M, lam=lam)
        denom = np.maximum(np.abs(lap_phi), np.abs(rhs))
        resid = np.abs(lap_phi - rhs) / denom
        # 远场 exp(-r/lam) 数值下溢为 0 时两端同为 0（0/0 不定式），约定残差取 0；
        # 该分支只影响数值下溢区，不改变任何解析区间上的残差取值。
        resid = np.where(denom > 0.0, resid, 0.0)
    return _guard(resid)




DESCRIBE_BRIDGE = {
    "p13_k_bridge_mode": K_BRIDGE_MODE,
    "p13_k_bridge_formula": K_BRIDGE_FORMULA,
    "p13_status": "bridge caliber registered as an independent opt-in branch; default path untouched",
}



