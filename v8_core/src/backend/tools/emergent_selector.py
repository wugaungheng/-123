# -*- coding: utf-8 -*-
"""架构A · 意识熵驱动的「涌现式探索器」（EMERGENT SELECTOR）—— 第29轮 additive 新模块。

路线切换（第29轮）：由「纯闸门证伪式筛选」改为「生成—变异—选择」循环。
  · formula_selector（既有，未改动）= 筛选器：给定候选登记表 → 硬闸门 → J 打分 → 择优。
  · 本模块（新增）              = 生成器：在规律集上自主生成/重组候选，用 S_c 作退火温度
                                  调控接受度，再把闸门链当适应度约束（硬闸门优先）。

本模块**不改写** formula_selector.py / formula_selector_gate_hardening.py 的任何行为：
  · 只读 import 既有模块的函数（sc_context / evaluate_candidate），不 monkey-patch；
  · 本模块自身不写盘、不联网、不改 config；
  · 不由 config 注册为工具（不接入 registry），仅作算法库 + CLI，缺省零副作用。

核心数学对象（S3_K4a 的 c-指认闭合问题）
  κ_S3(r)       = r/(4πλ²)             [L⁻¹]
  κ_bridge(r)   = 1/(4πλ)              [L⁻¹]（工程口径 K_BRIDGE_REDUCTION）
  c_target(r)   = κ_bridge/κ_S3(r) = λ/r           （读法B：随动，κ 严格恒等）
  γ-家族（涌现生成的新桥接口径，1 参数连续插值）：
      c_γ(r)        = (λ/r)·(r/r₀)^γ
      κ_cand,γ(r)   = c_γ(r)·κ_S3(r) = κ_bridge·(r/r₀)^γ
      ε_κ(γ)        = max_r |(r/r₀)^γ − 1|        （κ 恒等性相对残差上界）
      span_c(γ)     = (r_max/r_min)^{1−γ}          （c 的跨幅）
  γ=0 复原读法B（κ 严格恒等，但 c 跨幅 = r_max/r_min）；
  γ=1 复原读法A（c 严格常数，但 κ 偏离 (r/r₀)−1）。
  取 r₀ = r_min 时二者满足**不闭合恒等式**：(1+ε_κ)·span_c ≡ r_max/r_min（与 γ 无关）。

修正项家族（mod，用于对照"加常数项能否同时满足"）：
      c(r) = λ/r + A·(r/r₀)^b  ⇒  κ_cand/κ_bridge = 1 + A·(r/r₀)^b·r/λ
      故 ε_κ = max_r |A·(r/r₀)^b·r/λ|，span_c = (λ/r_min + A·(r_min/r₀)^b)/(λ/r_max + A·(r_max/r₀)^b)
"""

from __future__ import annotations

import math
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple
__all__ = ["sc_temperature", "genome_gamma", "c_of", "evaluate_genome", "gate_check", "emergent_search", "emergent_candidates", "n14_probe", "span_lower_bound", "u_shape"]

EMERGENT_VERSION = "0.1.0-r29"

AU_M = 1.495978707e11
LAMBDA_GRAV_DEFAULT = 1.0e20
TOL_IDENTITY = 1.0e-16
C_SI = 299792458.0

PLANET_R_AU: Dict[str, float] = {
    "水星": 0.387, "金星": 0.723, "地球": 1.0, "火星": 1.524,
    "木星": 5.203, "土星": 9.537, "天王星": 19.191, "海王星": 30.069, "冥王星": 39.482,
}

# ─────────────────────────────────────────────────────────────────────────────
# 规律集（Genome 供体）：只读常量表，登记既有规律/读数作为重组素材
# ─────────────────────────────────────────────────────────────────────────────
LAW_SET: Dict[str, Dict[str, Any]] = {
    "L1_kappa_S3": {
        "expr": "kappa_S3(r) = r/(4*pi*lam^2)", "r_power": 1.0, "lam_power": -2.0,
        "dim": (-1.0, 0.0, 0.0), "src": "S3 主张（既有登记）"},
    "L2_kappa_bridge_code": {
        "expr": "kappa_bridge_code = 1/(4*pi*lam)", "r_power": 0.0, "lam_power": -1.0,
        "dim": (-1.0, 0.0, 0.0), "src": "K_BRIDGE_REDUCTION（工程口径）"},
    "L3_kappa_bridge_doc": {
        "expr": "kappa_bridge_doc = 1/(4*pi)", "r_power": 0.0, "lam_power": 0.0,
        "dim": (0.0, 0.0, 0.0), "src": "K-4a 文档口径"},
    "L4_c_ident": {
        "expr": "c(r) = lam/r", "r_power": -1.0, "lam_power": 1.0,
        "dim": (0.0, 0.0, 0.0), "src": "S3_K4A_CLAIM_V2"},
    "L5_reading_A": {
        "expr": "c = lam/r0 (frozen reading)", "r_power": 0.0, "lam_power": 1.0,
        "dim": (0.0, 0.0, 0.0), "src": "读法A（第24轮）"},
    "L6_reading_B": {
        "expr": "c(r) = lam/r (follow)", "r_power": -1.0, "lam_power": 1.0,
        "dim": (0.0, 0.0, 0.0), "src": "读法B（第24轮）"},
}

# 闸门适用目标（κ_bridge 侧口径）
TARGET_DIM = (-1.0, 0.0, 0.0)
TARGET_POWER = -1.0
AVAILABLE_OBJECTS = frozenset({"κ_S3 公式", "κ_bridge 口径", "∂/∂r κ_S3",
                               "理论文本", "理论代码", "工程代码", "历史档"})


# ─────────────────────────────────────────────────────────────────────────────
# S_c 退火温度（只读）
# ─────────────────────────────────────────────────────────────────────────────
def sc_temperature() -> Dict[str, Any]:
    """读入 S_c 只读快照，给出退火温度、容差与变异步长。

    温度口径（与既有机制一致，不新造）：
      tol_eff   = TOL_IDENTITY · 10^(8·S_c)        （既有退火容差）
      T_anneal  = S_c                              （Metropolis 温度）
      mut_step  = 与 S_c 正相关的变异步长（熵高 ⇒ 探索幅度大）
    """
    from backend.tools import formula_selector as FS
    scx = FS.sc_context()
    sc = scx.get("sc")
    tol = float(scx.get("tol_eff") or TOL_IDENTITY)
    t = float(sc) if isinstance(sc, (int, float)) else 1.0
    return {
        "sc_context": scx,
        "sc": sc,
        "tol_eff": tol,
        "T_anneal": t,
        "mut_step_gamma": 0.05 + 0.15 * t,
        "mut_step_log10A": 0.5 + 2.0 * t,
        "read_only": True,
        "provider": "backend.theory.sc_snapshot_provider",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Genome 构造 / 评估
# ─────────────────────────────────────────────────────────────────────────────
def genome_gamma(gamma: float, r_ref_au: float = None) -> Dict[str, Any]:
    return {"family": "gamma", "gamma": float(gamma),
            "r_ref_au": float(min(PLANET_R_AU.values()) if r_ref_au is None else r_ref_au)}






def _kappas(r_m: float, lam: float) -> Tuple[float, float]:
    return r_m / (4.0 * math.pi * lam ** 2), 1.0 / (4.0 * math.pi * lam)


def c_of(genome: Dict[str, Any], r_m: float, lam: float) -> float:
    """指认比 c(r)（无量纲）—— 两族统一的读数接口。"""
    r0 = float(genome["r_ref_au"]) * AU_M
    fam = genome.get("family")
    if fam == "gamma":
        return (lam / r_m) * (r_m / r0) ** float(genome["gamma"])
    if fam == "log":
        return (lam / r_m) * (1.0 + float(genome["b_log"]) * math.log(r_m / r0))
    return lam / r_m + float(genome["A"]) * (r_m / r0) ** int(genome["b"])


def evaluate_genome(genome: Dict[str, Any], lam: float = LAMBDA_GRAV_DEFAULT,
                    r_points: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    """实跑评估：逐 r 给出 c、κ_cand、残差；汇总跨幅 / 残差上界 / 极限行为。"""
    rs = dict(r_points or PLANET_R_AU)
    rows: List[Dict[str, Any]] = []
    for nm, r_au in rs.items():
        r_m = float(r_au) * AU_M
        k_s3, k_br = _kappas(r_m, lam)
        c = c_of(genome, r_m, lam)
        k_cand = c * k_s3
        rows.append({
            "name": nm, "r_au": float(r_au), "r_m": r_m,
            "c": c, "kappa_S3": k_s3, "kappa_bridge": k_br, "kappa_cand": k_cand,
            "residual_rel": abs(k_cand - k_br) / k_br,
        })
    cs = [x["c"] for x in rows]
    res = [x["residual_rel"] for x in rows]
    rmin = min(rows, key=lambda x: x["r_au"])
    rmax = max(rows, key=lambda x: x["r_au"])
    span_c = max(cs) / min(cs)
    eps = max(res)
    out = {
        "genome": dict(genome),
        "lam_m": lam,
        "n_points": len(rows),
        "r_range_au": [rmin["r_au"], rmax["r_au"]],
        "span_c": span_c,
        "span_c_log10": math.log10(span_c),
        "eps_kappa_max": eps,
        "eps_kappa_at_r_au": max(rows, key=lambda x: x["residual_rel"])["r_au"],
        "per_r_table": rows,
        "c_ref_1au": next((x["c"] for x in rows if abs(x["r_au"] - 1.0) < 1e-12), None),
    }
    # 极限行为（解析，供定量预言）
    if genome["family"] == "gamma":
        g = float(genome["gamma"])
        out["limits"] = {
            "r->0": ("c -> +inf（幂律 r^{-1+γ}）" if g < 1.0 else "c -> const（γ=1）"),
            "r->inf": "c -> 0" if g < 1.0 else "c -> const",
            "d_c_d_r_over_c": g - 1.0,
            "analytic": {
                "eps_kappa": "max_r |(r/r0)^gamma - 1|",
                "span_c": "(r_max/r_min)^(1-gamma)",
                "invariant_if_r0_equals_r_min": "(1+eps_kappa)*span_c == r_max/r_min",
            },
        }
        r0 = float(genome["r_ref_au"])
        if abs(r0 - rmin["r_au"]) < 1e-12:
            out["invariant_check"] = {
                "product": (1.0 + eps) * span_c,
                "r_ratio": rmax["r_au"] / rmin["r_au"],
                "abs_diff": abs((1.0 + eps) * span_c - rmax["r_au"] / rmin["r_au"]),
            }
    elif genome.get("family") == "mod":
        out["limits"] = {
            "r->0": "c -> +inf（1/r 主导）" if int(genome["b"]) >= 0 else "c -> +inf（1/r 与 r^b 同时发散）",
            "r->inf": "c -> +inf（A·r^b 主导）" if int(genome["b"]) > 0 else "c 由常数项 A 主导",
            "analytic": {
                "eps_kappa": "max_r |A*(r/r0)^b*r/lam|",
                "span_c": "(lam/r_min + A*(r_min/r0)^b)/(lam/r_max + A*(r_max/r0)^b)",
            },
        }
    elif genome.get("family") == "log":
        bl = float(genome["b_log"])
        out["limits"] = {
            "r->0": "c -> +inf（1/r 主导）",
            "r->inf": "c -> %s" % ("+inf（b_log·ln r 主导）" if bl > 0 else "-inf/c<0（b_log<0）"),
            "analytic": {
                "u_of_r": "kappa_cand/kappa_bridge = c*r/lam = 1 + b_log*ln(r/r0)",
                "eps_kappa": "|b_log|*ln(r_max/r0)（取 r0=r_min 时）",
                "span_c": "max_r[(1/r)(1+b_log*ln(r/r0))] / min_r[...]（数值给出）",
                "note": "RG 单圈跑动形式：1/kappa ∝ 1 - b*ln；此处为等价线性化写法",
            },
        }
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 闸门链适应度（复用既有 evaluate_candidate；不做任何改写）
# ─────────────────────────────────────────────────────────────────────────────
def gate_check(genome: Dict[str, Any], scx: Dict[str, Any],
               lam: float = LAMBDA_GRAV_DEFAULT,
               hardening: bool = True,
               residual_source_object: Optional[str] = None,
               residual_observable: Optional[Dict[str, Any]] = None,
               extras: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把涌现候选送入既有硬闸门链，返回闸门结果与 J 分数（只读调用）。"""
    from backend import config as _cfg
    from backend.tools import formula_selector as FS

    old = getattr(_cfg, "FORMULA_SELECTOR_GATE_HARDENING", False)
    if hardening:
        _cfg.FORMULA_SELECTOR_GATE_HARDENING = True
    try:
        ev = evaluate_genome(genome, lam=lam)
        eps = ev["eps_kappa_max"]
        cand: Dict[str, Any] = {
            "cid": "EMG-%s" % genome["family"],
            "klass": "E",
            "name": "涌现候选：%s" % genome,
            "dim": TARGET_DIM, "power": TARGET_POWER,
            "verifiable": True,
            "needs": ["κ_S3 公式", "κ_bridge 口径"],
            "must_not_flip": [],
            "residual": float(eps),
            "note": "由 emergent_selector 生成（road R29）",
        }
        if residual_source_object:
            cand["residual_source_object"] = residual_source_object
        if residual_observable:
            cand["residual_observable"] = residual_observable
        if extras:
            cand.update(extras)
        ctx = {"sc_ctx": scx, "target_dim": TARGET_DIM, "target_power": TARGET_POWER,
               "available_objects": set(AVAILABLE_OBJECTS)}
        out = FS.evaluate_candidate(cand, ctx)
        return {"genome": genome, "span_c": ev["span_c"], "eps_kappa_max": eps,
                "gate_state": out["gate_state"], "gates": out["gates"],
                "scores": out["scores"]}
    finally:
        _cfg.FORMULA_SELECTOR_GATE_HARDENING = old


# ─────────────────────────────────────────────────────────────────────────────
# 生成—变异—选择循环（S_c 退火驱动）
# ─────────────────────────────────────────────────────────────────────────────
def _fitness(genome: Dict[str, Any], scx: Dict[str, Any], tol: float,
             lam: float = LAMBDA_GRAV_DEFAULT) -> float:
    """适应度（越小越好）：主目标压 span_c；κ 残差超容差按量级罚。"""
    ev = evaluate_genome(genome, lam=lam)
    span = max(ev["span_c"], 1.0)
    eps = max(ev["eps_kappa_max"], 1e-300)
    penalty = max(0.0, math.log10(eps / tol))
    return math.log10(span) + 2.0 * penalty


def emergent_search(n_gen: int = 12, n_pop: int = 32, seed: int = 29,
                    lam: float = LAMBDA_GRAV_DEFAULT,
                    tol: Optional[float] = None) -> Dict[str, Any]:
    """S_c 退火驱动的生成—变异—选择循环（γ-家族上探索"压平 c 且保 κ 恒等"）。

    接受准则：Metropolis，p = exp(-ΔF / T_anneal)。温度 T 与变异步长均由 S_c 快照给定。
    """
    import random
    rng = random.Random(seed)
    temp = sc_temperature()
    scx = temp["sc_context"]
    tol = float(tol if tol is not None else temp["tol_eff"])
    T = max(float(temp["T_anneal"]), 1e-3)
    step_g = float(temp["mut_step_gamma"])

    pop = [genome_gamma(g, r_ref_au=min(PLANET_R_AU.values()))
           for g in (0.0, 0.05, 0.2, 0.5, 0.8, 1.0)]
    while len(pop) < n_pop:
        pop.append(genome_gamma(rng.random(), r_ref_au=min(PLANET_R_AU.values())))
    fit = [_fitness(g, scx, tol, lam) for g in pop]

    history: List[Dict[str, Any]] = []
    accepted = 0
    for gen in range(int(n_gen)):
        best_i = min(range(len(pop)), key=lambda i: fit[i])
        gen_rows: List[Dict[str, Any]] = []
        for i in range(len(pop)):
            child = dict(pop[i])
            child["gamma"] = max(0.0, min(1.0,
                child["gamma"] + rng.gauss(0.0, step_g)))
            fc = _fitness(child, scx, tol, lam)
            d = fc - fit[i]
            p_acc = 1.0 if d <= 0 else math.exp(-d / T)
            accept = (rng.random() < p_acc)
            if accept:
                pop[i], fit[i] = child, fc
                accepted += 1
            ev = evaluate_genome(pop[i], lam=lam)
            gen_rows.append({"gamma": pop[i]["gamma"], "F": round(fit[i], 6),
                             "span_c": round(ev["span_c"], 6),
                             "eps_kappa": round(ev["eps_kappa_max"], 12),
                             "accept": accept, "p_acc": round(p_acc, 6)})
        history.append({"gen": gen,
                        "best": gen_rows[min(range(len(pop)), key=lambda i: fit[i])],
                        "mean_gamma": sum(g["gamma"] for g in pop) / len(pop)})
    best_i = min(range(len(pop)), key=lambda i: fit[i])
    best = evaluate_genome(pop[best_i], lam=lam)
    return {
        "seed": seed, "n_gen": int(n_gen), "n_pop": int(n_pop),
        "T_anneal": T, "mut_step_gamma": step_g, "tol_eff": tol,
        "accepted_moves": accepted,
        "best_genome": pop[best_i],
        "best_span_c": best["span_c"],
        "best_eps_kappa": best["eps_kappa_max"],
        "feasible_within_tol": bool(best["eps_kappa_max"] <= tol),
        "history": history,
        "note": "γ-家族内 Γ 只能把 (1+ε)·span 保持不变 ⇒ 本循环用于展示 S_c 退火下的收敛行为，"
                "不构成任何打通结论",
    }


# ─────────────────────────────────────────────────────────────────────────────
# 新桥接口径 / 新耦合项登记（涌现产出）
# ─────────────────────────────────────────────────────────────────────────────
def emergent_candidates(lam: float = LAMBDA_GRAV_DEFAULT) -> Dict[str, Any]:
    """本轮涌现产出：γ-家族（新桥接口径）+ 幂律耦合项 + N-14 物理化候选。"""
    r0_au = min(PLANET_R_AU.values())
    rmax_au = max(PLANET_R_AU.values())
    ratio = rmax_au / r0_au
    r0_star_m = lam / C_SI                     # λ/c_SI
    return {
        "CAND-E-01_gamma_family": {
            "name": "γ-家族桥接口径（读法A/B 的单参数连续插值）",
            "expr": "c_gamma(r) = (lam/r)*(r/r0)^gamma ；kappa_cand,gamma(r) = kappa_bridge*(r/r0)^gamma",
            "params": {"gamma": "[0,1]", "r0_au": r0_au},
            "new_coupling_term": "delta(r) ≡ kappa_cand/kappa_bridge − 1 = (r/r0)^gamma − 1（幂律耦合项）",
            "predictions": {
                "eps_kappa": "max_r |(r/r0)^gamma − 1|",
                "span_c": "(r_max/r_min)^(1−gamma)",
                "invariant": "(1+eps_kappa)*span_c == r_max/r_min == %.6f（取 r0 = r_min，与 gamma 无关）" % ratio,
            },
            "status": "未证伪（候选层；无独立观测量对齐 ⇒ 不得升格为验证通过）",
        },
        "CAND-E-02_mod_family": {
            "name": "修正项家族（加常数/幂次项能否同时满足）",
            "expr": "c(r) = lam/r + A*(r/r0)^b ⇒ kappa_cand/kappa_bridge = 1 + A*(r/r0)^b*r/lam",
            "params": {"b": "整数", "A": ">0"},
            "note": "用于实证「加修正项无法同时获得 κ 恒等与 c 常数」，作为负结果对照",
            "status": "未证伪（候选层）",
        },
        "CAND-E-03_N14_physicalization": {
            "name": "N-14 指认标度的物理化候选：r0* = λ/c_SI",
            "expr": "r0* = lam/c_SI ；读数 = r0*/AU = %.10f" % (r0_star_m / AU_M),
            "value": r0_star_m / AU_M,
            "expected_2p2297382552": 2.2297382552,
            "reading": ("若要求 c-指认读数等于光速 c_SI（γ=1 读法），则参考半径必须取 "
                        "r0* = λ/c_SI = %.6e m ≈ %.6f AU" % (r0_star_m, r0_star_m / AU_M)),
            "external_check_hint": "小行星带内缘 ≈ 2.06–2.5 AU（外部独立观测量，非本机四侧文件）",
            "status": "未证伪（无独立观测量对齐 ⇒ 只登记为候选，不得写成已物理化）",
        },
    }


def n14_probe(lam: float = LAMBDA_GRAV_DEFAULT) -> Dict[str, Any]:
    """N-14 标度 2.2297382552 的实跑复算与候选指认。"""
    r0_star_m = lam / C_SI
    c_ref = lam / AU_M                       # λ/r0（r0 = 1 AU）读数
    return {
        "target_scale_N14": 2.2297382552,
        "c_ref_reading": c_ref,
        "c_ref_over_c_si": c_ref / C_SI,
        "recomputed": r0_star_m / AU_M,
        "abs_diff": abs(r0_star_m / AU_M - 2.2297382552),
        "rel_diff": abs(r0_star_m / AU_M - 2.2297382552) / 2.2297382552,
        "lam_over_c_si_m": r0_star_m,
        "lam_over_c_si_au": r0_star_m / AU_M,
        "identity": "scale_N14 == (lam/c_SI)/AU",
        "identity_holds": abs((lam / C_SI) / AU_M - 2.2297382552) < 1e-9,
        "note": "该标度不是无量纲物理常数，而是 (长度/光速)/长度 的数值比；其物理化需外部独立标度指认",
    }


# ─────────────────────────────────────────────────────────────────────────────
# 第30轮：形式无关的不可闭合下界（不依赖 c/κ 的具体函数形式）
# ─────────────────────────────────────────────────────────────────────────────
def span_lower_bound(eps: float, rmin_au: Optional[float] = None,
                     rmax_au: Optional[float] = None) -> float:
    """span_c 的**形式无关**下界：span_c ≥ (r_max/r_min)·(1−eps)/(1+eps)。

    证明（只依赖 κ 恒等残差上界，与 c 的函数形式无关）：
      令 u(r) ≡ c(r)·κ_S3(r)/κ_bridge，则 κ 恒等残差上界 eps ⇒ u(r) ∈ [1−eps, 1+eps]。
      又 c(r) = u(r)·κ_bridge/κ_S3(r) ∝ u(r)·r，故
          span_c = (u(r_max)·r_max)/(u(r_min)·r_min)
                 ≥ (r_max/r_min)·(u_min/u_max) ≥ (r_max/r_min)·(1−eps)/(1+eps)。∎
    该界对分段/阶跃 u 取等（紧）；对解析单调 u 只能逼近。
    """
    rn = float(rmin_au if rmin_au is not None else min(PLANET_R_AU.values()))
    rx = float(rmax_au if rmax_au is not None else max(PLANET_R_AU.values()))
    return (rx / rn) * (1.0 - float(eps)) / (1.0 + float(eps))




def u_shape(kind: str, r_au: float, eps: float, rmin_au: Optional[float] = None,
            rmax_au: Optional[float] = None) -> float:
    """形状族 φ(r)∈[−1,1] ⇒ u(r) = 1 + eps·φ(r)（u>0 需 eps<1）。"""
    rn = float(rmin_au if rmin_au is not None else min(PLANET_R_AU.values()))
    rx = float(rmax_au if rmax_au is not None else max(PLANET_R_AU.values()))
    x = (float(r_au) - rn) / (rx - rn)                     # ∈ [0,1]
    if kind == "sharp":        # 紧界构造：端点取极值
        phi = -1.0 if x <= 0.0 else (1.0 if x >= 1.0 else 2.0 * x - 1.0)
    elif kind == "linear":
        phi = 2.0 * x - 1.0
    elif kind == "power2":
        phi = 2.0 * (x ** 2) - 1.0
    elif kind == "sqrt":
        phi = 2.0 * math.sqrt(max(x, 0.0)) - 1.0
    elif kind == "log":
        phi = 2.0 * math.log1p(x * (math.e - 1.0)) - 1.0
    elif kind == "osc":
        phi = math.sin(math.pi * x) * (1.0 if x < 0.5 else -1.0)
    elif kind == "dip":        # 中段下凹（非单调）
        phi = -math.sin(math.pi * x)
    else:
        phi = 2.0 * x - 1.0
    return 1.0 + float(eps) * phi








if __name__ == "__main__":
    import argparse
    import json
    _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _root not in sys.path:
        sys.path.insert(0, _root)
    ap = argparse.ArgumentParser(description="意识熵驱动涌现式探索器（只读）")
    ap.add_argument("--action", default="temp", choices=["temp", "lawset", "gamma", "n14", "search", "cands"])
    ap.add_argument("--gamma", type=float, default=0.5)
    ap.add_argument("--n-gen", dest="n_gen", type=int, default=12)
    ap.add_argument("--n-pop", dest="n_pop", type=int, default=32)
    ap.add_argument("--seed", type=int, default=29)
    a = ap.parse_args()
    if a.action == "temp":
        out = sc_temperature()
    elif a.action == "lawset":
        out = LAW_SET
    elif a.action == "gamma":
        out = evaluate_genome(genome_gamma(a.gamma))
    elif a.action == "n14":
        out = n14_probe()
    elif a.action == "search":
        out = emergent_search(n_gen=a.n_gen, n_pop=a.n_pop, seed=a.seed)
    else:
        out = emergent_candidates()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
