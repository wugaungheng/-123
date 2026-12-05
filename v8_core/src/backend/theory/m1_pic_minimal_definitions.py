# -*- coding: utf-8 -*-
"""架构A 第9~14轮 · C5′/V4-A2′ 侧「最小可用数学定义」候选模块（N-9 / N-10）

⚠ 性质声明（不得改写）
  * 本模块是**候选定义**，用于让硬点 C5_V4A2_M1_PiC 具备可判性（三态判定），
    **未获任何裁定**（口径来源：架构A执行第九轮 §6 登记的两处缺口：
    「M₁(y) 数学定义未落地」「Π_𝒞 二次量保块性未证」）。
  * 纯计算模块：不 import backend.core.entropy / backend.evolution.engine，
    不打开任何写句柄，不读取也不写入 coupling.jsonl / sc_live.jsonl /
    law_scores.json / evolution_state.json。
  * 所有输出均为「数值残差 + 判据」，供 formula_selector 的 HG-0..HG-9 闸门消费。

N-9  M₁(y) 取模方线性化算子（最小可用定义）
  设背景场 Ψ₀ ∈ ℋ、常数耦合 κ ∈ ℝ，二次泛函
      Q[Ψ] := ∫ κ |Ψ(y)|² dμ(y)。
  定义  M₁(y)[δΨ] := 2κ Re( Ψ₀*(y) · δΨ(y) )，
  即 Q 在 Ψ₀ 处沿 δΨ 的方向导数所对应的**实线性算子**，满足
      Q[Ψ₀+δΨ] − Q[Ψ₀] = ∫ M₁(y)[δΨ] dμ(y) + κ‖δΨ‖²_μ 。
  性质：M₁ 对 δΨ 实线性；量纲与 κ|Ψ|² 同（V5-A2′ 口径下无量纲 ⇒ dim=(0,0,0)）；
        对 y 的标度指数 power = 0（κ 与测度均不显含 y）。
  可判残差（恒等类）：ρ_lin := |ΔQ − ∫M₁ − κ‖δΨ‖²| / |ΔQ|（数值上式，浮点级）。
  反例（破坏线性化）：M₁^w(y)[δΨ] := 2κ|Ψ₀(y)||δΨ(y)|（取模而非取模方）⇒ ρ_lin 明显非零。

N-10  Π_𝒞 块级定义与「保块性」判据（最小可用定义 + 保块性证明）
  设 ℋ = ℋ_𝒞 ⊕ ℋ_𝒞⊥，P := P_𝒞 为 𝒞 块正交投影，Q := 1 − P。
  (a) 块对角实现（条件期望）
        E_𝒞(ρ) := P ρ P + Q ρ Q   （= Σ_b P_b ρ P_b 的块对角装配）
  (b) 左投影实现（朴素候选）
        Π^L_𝒞(ρ) := P ρ
  保块性判据（交换子相对范数）
        r_blk(Π, ρ) := ‖[Π(ρ), P]‖_F / ‖Π(ρ)‖_F  （输入侧同构写法用 ρ 本身）
  保块性证明（最小版本，对 (a) 成立、对 (b) 不成立）
    (i)  E_𝒞 是到块对角代数 𝒟 := Pℬ(ℋ)P ⊕ Qℬ(ℋ)Q 的条件期望：
         幂等 E²=E；保迹 tr(E(ρ))=tr(ρ)；正性 ρ⪰0 ⇒ E(ρ)⪰0；
         𝒟-bimodule 性 E(AρB) = A·E(ρ)·B, ∀A,B ∈ 𝒟。
    (ii) E_𝒞(ρ) 对任意 ρ 均块对角（输出侧恒保块）⇒ [E_𝒞(ρ), P] = 0 ⇒ r_blk = 0。
    (iii) 左投影 Π^L_𝒞(ρ) = Pρ 只在 ρ 本身块对角（[ρ,P]=0）时才与 P 交换；
         对含 off-block 分量的 ρ，[Pρ, P] = PρQ ≠ 0 ⇒ r_blk > 0。
  结论（可判性来源）：C5′ 的二次量保块性主张 Π_𝒞(κ|Ψ₀|²) 保块
    ⇔ 输入侧交换子 [P, κ|Ψ₀|²] = 0（当且仅当）；
    输出侧（条件期望实现）恒真。两分支均由可算残差给出，故命题可判。
"""

from __future__ import annotations


from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
__all__ = ["quad_formal", "m1_action", "m1_action_wrong", "linearization_residual", "projector", "sample_rho", "cond_expectation", "left_projection", "fro_norm", "block_defect", "verify_conditional_expectation", "block_preservation_report", "c5_candidate_rows", "digest"]

DEFINITION_VERSION = "N-9/N-10 · candidate-only (未裁定)"

CANDIDATE_NOTE = ("本模块定义为本批次自建候选（N-9/N-10），"
                  "未获裁定；仅用于使 C5_V4A2_M1_PiC 得三态判定，"
                  "不得表述为「已定义 / 已证毕」。")


# ─────────────────────────────────────────────────────────────────────────────
# N-9：M₁(y) 取模方线性化
# ─────────────────────────────────────────────────────────────────────────────
def quad_formal(kappa: float, psi: np.ndarray, mu: np.ndarray) -> float:
    """Q[Ψ] = ∫ κ|Ψ|² dμ（离散测度）。"""
    return float(kappa * np.sum(np.abs(psi) ** 2 * mu))


def m1_action(kappa: float, psi0: np.ndarray, dpsi: np.ndarray, mu: np.ndarray) -> float:
    """∫ M₁(y)[δΨ] dμ，M₁(y)[δΨ] = 2κ Re(Ψ₀*·δΨ)。"""
    return float(np.sum(2.0 * kappa * np.real(np.conj(psi0) * dpsi) * mu))


def m1_action_wrong(kappa: float, psi0: np.ndarray, dpsi: np.ndarray, mu: np.ndarray) -> float:
    """反例算子 M₁^w：取模而非取模方（2κ|Ψ₀||δΨ|）。"""
    return float(np.sum(2.0 * kappa * np.abs(psi0) * np.abs(dpsi) * mu))


def linearization_residual(kappa: float, psi0: np.ndarray, dpsi: np.ndarray,
                           mu: np.ndarray, wrong: bool = False) -> Dict[str, float]:
    """恒等类残差：|ΔQ − ∫M₁ − κ‖δΨ‖²| / |ΔQ|。"""
    q0 = quad_formal(kappa, psi0, mu)
    q1 = quad_formal(kappa, psi0 + dpsi, mu)
    dq = q1 - q0
    lin = (m1_action_wrong if wrong else m1_action)(kappa, psi0, dpsi, mu)
    rem = float(kappa * np.sum(np.abs(dpsi) ** 2 * mu))
    defect = abs(dq - lin - rem)
    return {"Q_psi0": q0, "Q_psi0_plus": q1, "delta_Q": dq,
            "integral_M1": lin, "quadratic_remainder": rem,
            "abs_defect": defect, "residual_rel": defect / abs(dq) if dq else 0.0,
            "operator": "M₁^wrong（反例：取模）" if wrong else "M₁（取模方线性化）"}


# ─────────────────────────────────────────────────────────────────────────────
# N-10：Π_𝒞 块级实现与保块性
# ─────────────────────────────────────────────────────────────────────────────


def projector(dims: Sequence[int], which: int = 0) -> np.ndarray:
    n = int(sum(dims))
    P = np.zeros((n, n))
    start = int(sum(dims[:which]))
    d = int(dims[which])
    P[start:start + d, start:start + d] = np.eye(d)   # 块内单位阵（勿写成 1.0：会填满整块）
    return P


def sample_rho(dims: Sequence[int], block_diagonal: bool = False, seed: int = 20261007) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(sum(dims))
    A = rng.normal(size=(n, n))
    rho = A + A.T                                    # 实对称
    rho = rho + n * np.eye(n)                        # 正定
    if block_diagonal:
        P = projector(dims, 0)
        Q = np.eye(n) - P
        rho = P @ rho @ P + Q @ rho @ Q
    return rho


def cond_expectation(rho: np.ndarray, dims: Sequence[int]) -> np.ndarray:
    """E_𝒞(ρ) = Σ_b P_b ρ P_b（块对角装配）。"""
    n = rho.shape[0]
    out = np.zeros_like(rho)
    start = 0
    for d in dims:
        idx = slice(start, start + int(d))
        out[idx, idx] = rho[idx, idx]
        start += int(d)
    return out


def left_projection(rho: np.ndarray, dims: Sequence[int]) -> np.ndarray:
    """Π^L_𝒞(ρ) = P_𝒞 ρ。"""
    return projector(dims, 0) @ rho


def fro_norm(a: np.ndarray) -> float:
    return float(np.sqrt(np.sum(a * a)))


def block_defect(op_rho: np.ndarray, dims: Sequence[int]) -> Dict[str, float]:
    """保块性残差 r_blk = ‖[Π(ρ), P_𝒞]‖_F / ‖Π(ρ)‖_F。"""
    P = projector(dims, 0)
    comm = op_rho @ P - P @ op_rho
    num = fro_norm(comm)
    den = fro_norm(op_rho)
    return {"commutator_fro": num, "op_fro": den,
            "r_blk": (num / den) if den else 0.0,
            "off_block_fro": fro_norm((np.eye(op_rho.shape[0]) - P) @ op_rho @ P)}


def verify_conditional_expectation(rho: np.ndarray, dims: Sequence[int]) -> Dict[str, Any]:
    """条件期望四条性质（最小）的数值验证残差。"""
    n = rho.shape[0]
    E1 = cond_expectation(rho, dims)
    E2 = cond_expectation(E1, dims)
    idem = fro_norm(E2 - E1)
    tr_def = abs(float(np.trace(E1)) - float(np.trace(rho)))
    min_eig = float(np.min(np.linalg.eigvalsh((E1 + E1.T) / 2.0)))
    # 𝒟-bimodule 性：E(AρB) = A E(ρ) B，A,B ∈ 𝒟（取块对角 A、B 检验）
    P = projector(dims, 0)
    Q = np.eye(n) - P
    A = 0.7 * P + 1.3 * Q
    B = 1.1 * P + 0.4 * Q
    bimod = fro_norm(cond_expectation(A @ rho @ B, dims) - A @ E1 @ B)
    return {"idempotent_residual": idem, "trace_residual": tr_def,
            "min_eigenvalue_of_E_rho": min_eig, "bimodule_residual": bimod,
            "all_pass_1e-12": bool(idem <= 1e-12 and tr_def <= 1e-12
                                   and min_eig > 0.0 and bimod <= 1e-12)}


def block_preservation_report(dims: Sequence[int] = (3, 3), seed: int = 20261007) -> Dict[str, Any]:
    """C5′ 二次量保块性：四种构型（实现 × 输入块结构）的实跑数值。"""
    rho_gen = sample_rho(dims, block_diagonal=False, seed=seed)
    rho_blk = sample_rho(dims, block_diagonal=True, seed=seed)
    out: Dict[str, Any] = {"dims": list(dims), "definition_version": DEFINITION_VERSION,
                           "note": CANDIDATE_NOTE, "cases": {}}
    for tag, rho, impl, impl_name in [
        ("D1_prime", rho_blk, cond_expectation, "E_𝒞 条件期望（块对角装配）· 输入块对角"),
        ("D1_prime_general", rho_gen, cond_expectation, "E_𝒞 条件期望（块对角装配）· 输入一般"),
        ("D2_left_block", rho_blk, left_projection, "Π^L_𝒞 左投影 · 输入块对角"),
        ("D2_left_general", rho_gen, left_projection, "Π^L_𝒞 左投影 · 输入一般"),
    ]:
        op = impl(rho, dims)
        d = block_defect(op, dims)
        in_comm = fro_norm(rho @ projector(dims, 0) - projector(dims, 0) @ rho)
        out["cases"][tag] = {"impl": impl_name, "input_block_diagonal": bool(in_comm <= 1e-12),
                             "input_commutator_fro": in_comm, **d}
    out["ce_properties"] = verify_conditional_expectation(rho_gen, dims)
    out["theorem"] = (
        "保块性判据 r_blk=‖[Π(ρ),P_𝒞]‖_F/‖Π(ρ)‖_F；"
        "E_𝒞（条件期望）输出侧恒块对角 ⇒ r_blk ≡ 0；"
        "Π^L_𝒞 仅当输入侧 [P_𝒞, ρ]=0 时 r_blk=0，否则 r_blk>0")
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 供选型器消费的候选登记。
#   第16轮起：本函数由 backend/tools/formula_selector._c5_candidate_rows() 在
#   FORMULA_SELECTOR_GATE_HARDENING=True 时于源码级 _targets() 内追加调用
#   （原为「模块外内存态注入」）；默认关时不被调用，行为逐位不变。
#   边界：DEFINITION_VERSION 仍为 candidate-only（未裁定），目标级不得升格为理论命题裁定。
# ─────────────────────────────────────────────────────────────────────────────
def c5_candidate_rows(seed: int = 20261007) -> List[Dict[str, Any]]:
    rep = block_preservation_report((3, 3), seed)
    lin_ok = linearization_residual(0.5, np.array([0.9, -1.3, 0.4, 0.2, -0.7, 1.1]),
                                    np.array([0.05, -0.02, 0.03, -0.04, 0.01, 0.06])
                                    / 10.0, np.ones(6) / 6.0, wrong=False)
    lin_wr = linearization_residual(0.5, np.array([0.9, -1.3, 0.4, 0.2, -0.7, 1.1]),
                                    np.array([0.05, -0.02, 0.03, -0.04, 0.01, 0.06])
                                    / 10.0, np.ones(6) / 6.0, wrong=True)
    d1 = rep["cases"]["D1_prime"]
    d2 = rep["cases"]["D2_left_general"]
    return [
        {"cid": "B1p", "klass": "B", "name": "M₁(y) 取模方线性化（N-9 候选定义）",
         "dim": (0.0, 0.0, 0.0), "power": 0.0, "verifiable": True,
         "needs": ["M₁(y) 数学定义"], "must_not_flip": [],
         "residual": lin_ok["residual_rel"],
         "note": "N-9 候选定义；恒等类残差 %.3e（浮点级）" % lin_ok["residual_rel"]},
        {"cid": "B2w", "klass": "B", "name": "M₁^w 反例：取模而非取模方",
         "dim": (0.0, 0.0, 0.0), "power": 0.0, "verifiable": True,
         "needs": ["M₁(y) 数学定义"], "must_not_flip": [],
         "residual": lin_wr["residual_rel"],
         "note": "反例候选（破坏线性化恒等）；残差 %.3e" % lin_wr["residual_rel"]},
        {"cid": "D1p", "klass": "D", "name": "Π_𝒞 块对角实现（条件期望）保块性",
         "dim": (0.0, 0.0, 0.0), "power": 0.0, "verifiable": True,
         "needs": ["Π_𝒞(κ|Ψ₀|²) 块级定义", "二次量保块性证明"], "must_not_flip": [],
         "residual": (0.0 if d1["r_blk"] == 0.0 else d1["r_blk"]),
         "note": "N-10(a)；输出侧恒块对角 ⇒ 残差 %.3e（构造精确 0）" % d1["r_blk"]},
        {"cid": "D2c", "klass": "D", "name": "Π^L_𝒞 左投影反例（非保块）",
         "dim": (0.0, 0.0, 0.0), "power": 0.0, "verifiable": True,
         "needs": ["Π_𝒞(κ|Ψ₀|²) 块级定义"], "must_not_flip": [],
         "residual": d2["r_blk"],
         "note": "N-10(b) 反例；r_blk=%.6f ⇒ 不保块" % d2["r_blk"]},
    ]


def digest(seed: int = 20261007) -> Dict[str, Any]:
    rep = block_preservation_report((3, 3), seed)
    lin_ok = linearization_residual(0.5, np.array([0.9, -1.3, 0.4, 0.2, -0.7, 1.1]),
                                    np.array([0.05, -0.02, 0.03, -0.04, 0.01, 0.06]) / 10.0,
                                    np.ones(6) / 6.0, wrong=False)
    lin_wr = linearization_residual(0.5, np.array([0.9, -1.3, 0.4, 0.2, -0.7, 1.1]),
                                    np.array([0.05, -0.02, 0.03, -0.04, 0.01, 0.06]) / 10.0,
                                    np.ones(6) / 6.0, wrong=True)
    return {"definition_version": DEFINITION_VERSION, "note": CANDIDATE_NOTE,
            "N9_M1": {"residual_rel_ok": lin_ok["residual_rel"],
                      "residual_rel_wrong_counterexample": lin_wr["residual_rel"],
                      "dim_LMT": [0, 0, 0], "power": 0},
            "N10_PiC": rep}


if __name__ == "__main__":
    import json
    print(json.dumps(digest(), ensure_ascii=False, indent=1, default=str))
