# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 武光理论计算层：高级意识熵 2.0 数学框架

S_c = -Int rho(L|phi) ln rho(L|phi) dmu(L) + beta*I(phi:K) + gamma*C[phi]
"""
import math
import time
import logging
import torch
import torch.nn.functional as F
from typing import Optional
__all__ = ["CouplingConstants", "GibbsPosterior", "LawSpaceMeasure", "MutualInformation", "ComplexityFunctional", "HyperConsciousnessEntropy", "FieldConsciousnessEntropy"]

_LOGGER = logging.getLogger(__name__)
# 2026-09-25（修复4）：S_c 分量异常告警环形缓冲（只读留痕，不改任何数值）
_SC_ANOMALY_LOG: "list[dict]" = []


def _sc_anomaly_check(rho: torch.Tensor, law_scores: Optional[torch.Tensor] = None) -> dict:
    """ρ_max / law_scores 跨样本 std 异常告警（2026-09-25 修复4，纯只读）。

    背景：低值归因诊断显示后端 32 条规律上 ρ 近均匀（ρ_max≈0.0396≈1/25），
    规律区分度几乎丧失，S_c 与随机基线不可分辨。本函数在**不改变任何数值**
    的前提下，把这两项健康度指标算出来并在越界时留痕告警，供排查定位。

    开关：SC_SC_ANOMALY_WARN_ENABLED（默认 True，纯告警，可关）。
    """
    out: dict = {"enabled": False}
    try:
        from backend import config as _cfg
        if not bool(getattr(_cfg, "SC_SC_ANOMALY_WARN_ENABLED", True)):
            return out
        out["enabled"] = True
        _rho_min = float(getattr(_cfg, "SC_SC_ANOMALY_RHO_MAX_MIN", 0.05))
        _std_min = float(getattr(_cfg, "SC_SC_ANOMALY_LAW_STD_MIN", 0.02))
        _keep = int(getattr(_cfg, "SC_SC_ANOMALY_LOG_KEEP", 200))
    except Exception:  # noqa: BLE001
        return out
    try:
        with torch.no_grad():
            rho = torch.as_tensor(rho)
            rho_max = float(rho.max(dim=-1)[0].mean().detach()) if rho.numel() else 0.0
            law_std = None
            if law_scores is not None and torch.as_tensor(law_scores).numel():
                _ls = torch.as_tensor(law_scores)
                law_std = float(_ls.std(dim=-1).mean().detach()) if _ls.dim() >= 2 \
                    else float(_ls.std().detach())
        out.update({"rho_max": rho_max, "law_scores_std": law_std,
                    "rho_max_min": _rho_min, "law_std_min": _std_min})
        warns = []
        if rho_max < _rho_min:
            warns.append("rho_max_low")
        if law_std is not None and law_std < _std_min:
            warns.append("law_scores_std_low")
        out["warnings"] = warns
        if warns:
            rec = {"ts": time.time(), "warnings": warns, "rho_max": rho_max,
                   "law_scores_std": law_std}
            _SC_ANOMALY_LOG.append(rec)
            if _keep > 0:
                del _SC_ANOMALY_LOG[:-_keep]
            _LOGGER.warning("S_c 分量异常告警: %s (rho_max=%.4f < %.4f; law_std=%s < %s)",
                            ",".join(warns), rho_max, _rho_min,
                            ("%.4f" % law_std) if law_std is not None else "n/a", _std_min)
    except Exception:  # noqa: BLE001 —— 告警失败绝不影响主计算
        return out
    return out



class CouplingConstants:
    """
    Coupling constants from WuGuangheng Theory Section 5.

    From self-consistency (random = ordered) + CFT criticality:
      beta = 1 / ln(2)
      gamma = 1/ln(2) - 1

    These are dimensionless and uniquely determined by theory.
    """
    LN2 = math.log(2)
    BETA = 1.0 / math.log(2)          # ~1.4427
    GAMMA = 1.0 / math.log(2) - 1.0   # ~0.4427

    @classmethod
    def verify_equality(cls):
        """Verify the random=ordered equality condition:
        H_max + gamma*H_max = beta*H_max  =>  beta = 1 + gamma"""
        assert abs(cls.BETA - (1.0 + cls.GAMMA)) < 1e-10, "Coupling constants inconsistent!"
        return True


class GibbsPosterior:
    """
    Gibbs posterior distribution from Section 4.1:

      rho(L|phi) = (1/Z(phi)) * exp(-|L(phi) - L*(phi)|^2 / (2*sigma^2))

    Where:
      - L*(phi) = argmax_{L in K} L(phi) is the best applicable law
      - Z(phi) is the partition function
      - sigma controls the sharpness of law selection
    """

    def __init__(self, sigma=1.0):
        self.sigma = sigma

    def compute_scores(self, law_scores: torch.Tensor, sigma=None) -> torch.Tensor:
        """
        Compute Gibbs posterior from law applicability scores.

        Args:
            law_scores: (B, N) tensor of law applicability scores L_i(phi)

        Returns:
            rho: (B, N) posterior probabilities
        """
        # L*(phi) = best law score
        best_score = law_scores.max(dim=-1, keepdim=True)[0]  # (B, 1)

        # Gibbs factor: exp(-|L - L*|^2 / (2*sigma^2))
        # [20261118 动态熵锚点] sigma 参数可覆盖实例 σ（标量或 (B,1) tensor）
        _sigma = self.sigma if sigma is None else sigma
        diff = law_scores - best_score
        gibbs_factor = torch.exp(-diff**2 / (2 * _sigma**2))

        # Partition function
        Z = gibbs_factor.sum(dim=-1, keepdim=True) + 1e-10

        # Posterior
        rho = gibbs_factor / Z

        return rho

    def compute_posterior_entropy(self, rho: torch.Tensor) -> torch.Tensor:
        """
        Compute the posterior entropy:
          -Sum rho_i * ln(rho_i)

        This is the first term of Advanced Consciousness Entropy.
        """
        # Avoid log(0)
        log_rho = torch.log(rho + 1e-10)
        entropy = -(rho * log_rho).sum(dim=-1)
        return entropy


class LawSpaceMeasure:
    """
    Law space measure from Section 4.2 via algebraic trace.

    Instead of arbitrary regularization, we use:
      Int_L F[L] dmu(L) = tau(F)

    Where tau is a faithful trace on the C*-algebra generated by law fields.

    In practice: tau = <0| ... |0> (vacuum expectation).
    Discretized: tau acts as weighted integration over law prototypes.
    """

    def __init__(self, num_laws: int):
        self.num_laws = num_laws
        # Vacuum-state-inspired weights: geometric prior
        # In discrete form, tau assigns weights to law prototypes
        self.trace_weights = torch.ones(num_laws) / num_laws

    def set_trace_weights(self, importance_scores: torch.Tensor):
        """Update trace weights based on law importance (data-driven)"""
        # Normalize to sum=1, preserving trace property tau(1)=1
        weights = F.softmax(importance_scores, dim=0)
        self.trace_weights = weights

    def integrate(self, f_values: torch.Tensor) -> torch.Tensor:
        """
        Compute integral: Sum_i f_i * tau_weight_i

        This replaces the continuous integral with a discrete trace.
        """
        if f_values.dim() == 1:
            return (f_values * self.trace_weights.to(f_values.device)).sum()
        elif f_values.dim() == 2:
            return (f_values * self.trace_weights.to(f_values.device).unsqueeze(0)).sum(dim=-1)
        else:
            return f_values  # fallback


class MutualInformation:
    """
    Mutual information I(phi:K) from Section 4.3.

      I(phi:K) = H(K) - H(K|phi)

    In practice, approximated from joint distribution of states and laws.
    """

    @staticmethod
    def compute(rho: torch.Tensor, prior: torch.Tensor) -> torch.Tensor:
        """
        Compute mutual information from posterior rho and prior.

        I(phi:K) = Sum_i rho_i * ln(rho_i / prior_i)

        This is the KL divergence between posterior and prior.

        Args:
            rho: (B, N) posterior probabilities
            prior: (N,) prior probabilities

        Returns:
            I: (B,) mutual information
        """
        # I = KL(rho || prior)
        log_ratio = torch.log(rho + 1e-10) - torch.log(prior.unsqueeze(0) + 1e-10)
        I = (rho * log_ratio).sum(dim=-1)
        return I


class ComplexityFunctional:
    """
    Complexity functional C[phi] from Section 4.4.

      C[phi] = D_KL(p_phi || p_ref)

    Using KL-divergence from current distribution to reference.
    Non-negative, zero when p_phi = p_ref.
    """

    def __init__(self, num_states: int):
        self.num_states = num_states
        # Reference: uniform (maximum entropy) distribution
        self.p_ref = torch.ones(num_states) / num_states

    def compute(self, p_phi: torch.Tensor) -> torch.Tensor:
        """
        Compute KL-divergence complexity.

        Args:
            p_phi: (B, N) or (N,) current distribution

        Returns:
            C: complexity value(s)
        """
        p_ref = self.p_ref.to(p_phi.device)
        log_ratio = torch.log(p_phi + 1e-10) - torch.log(p_ref + 1e-10)
        C = (p_phi * log_ratio).sum(dim=-1)
        return C


class HyperConsciousnessEntropy:
    """
    Advanced Consciousness Entropy 2.0 from WuGuangheng Theory.

    S_c[phi, K] = -Int rho(L|phi) ln rho(L|phi) dmu(L)
                  + beta * I(phi:K)
                  + gamma * C[phi]

    With:
      beta = 1/ln(2) ~ 1.4427
      gamma = 1/ln(2) - 1 ~ 0.4427

    Three components:
      1. Law posterior entropy: measures uncertainty in law selection
      2. Mutual information: measures state-law coupling
      3. Complexity: measures deviation from maximum entropy
    """

    def __init__(self, num_laws: int, sigma: float = 1.0):
        self.num_laws = num_laws
        self.sigma = sigma

        # Sub-components
        self.gibbs = GibbsPosterior(sigma=sigma)
        self.measure = LawSpaceMeasure(num_laws)
        self.mutual_info = MutualInformation()
        self.complexity = ComplexityFunctional(num_laws)

        # Coupling constants (theory-determined)
        self.beta = CouplingConstants.BETA
        self.gamma = CouplingConstants.GAMMA

        # Prior distribution (updated during evolution)
        self.prior = torch.ones(num_laws) / num_laws

        # Tracking
        self.history = []
        self.law_names = [f"L_{i}" for i in range(num_laws)]
        self._persisted_sc = None  # 从 CSV 持久化加载的 S_c 值

    def compute(self, law_scores: torch.Tensor, state_dist: Optional[torch.Tensor] = None,
                log_history: bool = True) -> dict:
        """
        Compute the full Advanced Consciousness Entropy.

        Args:
            law_scores: (B, N) law applicability scores
            state_dist: (B, N) or None state distribution for complexity
            log_history: 是否写入 self.history。默认 True（与旧行为逐位一致）；
                接线路径（① δS_c/δh 求导）会重复调用本方法，可传 False 避免
                污染历史缓冲区。

        Returns:
            dict with S_c, entropy, mutual_info, complexity, rho
        """
        # ===== [20261118 动态熵锚点] σ 不再写死，按跨律标准差逐样本锚定 =====
        # 背景：固定 σ=1.0 时 Gibbs 后验在真实 law_scores 上近均匀（ρ_max≈1/N），
        #   熵项恒为 ~lnN，理论层 S_c 退化为"常数+噪声"，且对 law_scores 绝对尺度
        #   极端敏感（测的不是规律区分度）。改为 σ_i = clamp(k·std_j(L_ij), min)
        #   后尺度不变，熵亏损随区分度单调变化。
        # 开关：SC_ENTROPY_ANCHOR_MODE = "static"(σ=1.0，改造前逐位一致) | "dynamic"
        # 回滚：改 "static" 即完全退回旧行为。
        _anchor_mode = "static"
        _anchor_k = 1.0
        _anchor_min = 1e-6
        _dedup_c = False
        try:
            from backend import config as _cfg_anchor
            _anchor_mode = str(getattr(_cfg_anchor, "SC_ENTROPY_ANCHOR_MODE", "static") or "static").strip().lower()
            _anchor_k = float(getattr(_cfg_anchor, "SC_ENTROPY_ANCHOR_K", 1.0))
            _anchor_min = float(getattr(_cfg_anchor, "SC_ENTROPY_ANCHOR_MIN_SIGMA", 1e-6))
            _dedup_c = bool(getattr(_cfg_anchor, "SC_ENTROPY_COMPLEXITY_DEDUP", False))
        except Exception:  # noqa: BLE001 —— 配置不可读时保持静态锚点
            pass

        _sigma_arg = None
        _sigma_used = float(self.sigma) if not torch.is_tensor(self.sigma) else float(torch.as_tensor(self.sigma).reshape(-1)[0])
        _anchor_applied = False
        if _anchor_mode == "dynamic" and law_scores.dim() >= 2 and int(law_scores.shape[-1]) >= 2:
            try:
                _std = law_scores.detach().float().std(dim=-1, keepdim=True, unbiased=False)  # (B,1)
                _sig = (_anchor_k * _std).clamp_min(_anchor_min)
                _sigma_arg = _sig.to(law_scores.dtype)
                _sigma_used = float(_sig.median().detach())
                _anchor_applied = True
            except Exception:  # noqa: BLE001 —— 退化回静态 σ
                _sigma_arg = None

        # Step 1: Gibbs posterior
        rho = self.gibbs.compute_scores(law_scores, sigma=_sigma_arg)  # (B, N)

        # Step 2: Posterior entropy (first term with law space measure)
        raw_entropy = self.gibbs.compute_posterior_entropy(rho)  # (B,)

        # Apply measure: weighted entropy
        # In discrete form: -Sum_i tau_i * rho_i * ln(rho_i)
        weighted_log_rho = torch.log(rho + 1e-10)
        tau_weights = self.measure.trace_weights.to(rho.device)
        # 2026-09-25 量纲修正（开关 SC_ENTROPY_LNN_NORM_ENABLED，默认关）：
        #   law 空间不加权求和后按 ln(N) 归一 → 熵项落在 [0,1]（均匀分布＝1.0），
        #   与 β·I、γ·C 同量纲。开关关闭时走原加权和，行为与改造前逐位一致。
        _lnn_on = False
        try:
            from backend import config as _cfg_lnn
            _lnn_on = bool(getattr(_cfg_lnn, "SC_ENTROPY_LNN_NORM_ENABLED", False))
            _lnn_min_n = int(getattr(_cfg_lnn, "SC_ENTROPY_LNN_NORM_MIN_N", 2))
        except Exception:  # noqa: BLE001
            _lnn_min_n = 2
        if _lnn_on:
            entropy_term = -(rho * weighted_log_rho).sum(dim=-1)
            _n = int(rho.shape[-1]) if rho.dim() >= 1 else 0
            if _n > _lnn_min_n:
                entropy_term = entropy_term / float(math.log(_n))
            entropy_scale = "lnN_normalized"
        else:
            entropy_term = -(rho * weighted_log_rho * tau_weights.unsqueeze(0)).sum(dim=-1)
            entropy_scale = "tau_weighted_sum"

        # Step 3: Mutual information
        I = self.mutual_info.compute(rho, self.prior.to(rho.device))  # (B,)

        # Step 4: Complexity
        _state_proxy = state_dist is None
        if _state_proxy:
            # Use posterior as state distribution proxy
            state_dist = rho
        C = self.complexity.compute(state_dist)  # (B,)
        # [20261118 同源病灶去重] state_dist 缺省时 C 与 I 逐位相同（同一量被
        #   β+γ 重复计权）。SC_ENTROPY_COMPLEXITY_DEDUP=True 时缺省情形 C=0。
        if _state_proxy and _dedup_c:
            C = torch.zeros_like(C)

        # Step 5: Full Advanced Consciousness Entropy
        S_c = entropy_term + self.beta * I + self.gamma * C

        # 2026-09-25（修复4）：ρ_max / law_scores_std 健康度检查（纯只读，
        # 不改任何数值；越界时 logger 告警 + 环形缓冲留痕，供排查定位）
        _anom = _sc_anomaly_check(rho, law_scores)

        result = {
            "S_c": S_c,
            "posterior_entropy": entropy_term,
            "mutual_info": I,
            "complexity": C,
            "rho": rho,
            "beta": self.beta,
            "gamma": self.gamma,
            # 2026-09-25：熵项量纲口径标注（tau_weighted_sum＝改造前口径；
            # lnN_normalized＝修正口径）。纯追加字段，不改任何数值。
            "entropy_scale": entropy_scale,
            # [20261118 动态熵锚点] σ 口径留痕（纯追加字段，不改任何数值）
            "sigma_anchor_mode": ("dynamic" if _anchor_applied else "static"),
            "sigma_used": _sigma_used,
            # 2026-09-25（修复4）：分量健康度与告警（纯追加字段）
            "rho_max": _anom.get("rho_max"),
            "law_scores_std": _anom.get("law_scores_std"),
            "sc_anomaly": _anom,
        }

        # ===== [20261119 prior 接线] =====
        # 病灶：update_prior() 全工程零调用 → self.prior 恒均匀，I 退化为 lnN-H，
        #   β·I 项无独立信息。此处按 config 开关接通 EMA（只影响后续 batch）。
        # 回滚：SC_PRIOR_UPDATE_ENABLED = False（默认）即逐位回到改造前行为。
        try:
            from backend import config as _cfg_prior
            if bool(getattr(_cfg_prior, "SC_PRIOR_UPDATE_ENABLED", False)):
                _mom = float(getattr(_cfg_prior, "SC_PRIOR_UPDATE_MOMENTUM", 0.01))
                self.update_prior(rho.detach(), momentum=max(1e-4, min(0.5, _mom)))
                # [20261119 防塌缩] 偏离上限投影：prior_i <= (1+δ)/N。归一与夹取交替
                # 3 次近似投影到 {p: sum=1, p_i <= cap}。δ 见 SC_PRIOR_MAX_DEVIATION。
                _delta = float(getattr(_cfg_prior, "SC_PRIOR_MAX_DEVIATION", 3.0))
                _n = int(self.prior.numel())
                if _n > 0 and _delta >= 0.0:
                    _cap = (1.0 + _delta) / float(_n)
                    if _cap * _n >= 1.0:
                        _p = self.prior.clamp_min(0.0)
                        for _ in range(3):
                            _p = _p / _p.sum().clamp_min(1e-12)
                            _p = _p.clamp(max=_cap)
                        self.prior = (_p / _p.sum().clamp_min(1e-12)).detach().cpu()
                _p = self.prior.clamp_min(1e-10)
                result["prior_updated"] = True
                result["prior_entropy"] = float(-(_p * torch.log(_p)).sum())
                result["prior_max"] = float(_p.max())
        except Exception:  # noqa: BLE001 —— 配置不可读时保持均匀 prior（旧行为）
            pass

        # Log（可关闭：接线路径的中间求导无需重复落历史）
        if log_history:
            self.history.append({
                "timestamp": time.time(),
                "S_c_mean": float(S_c.mean().detach()),
                "entropy_mean": float(entropy_term.mean().detach()),
                "I_mean": float(I.mean().detach()),
                "C_mean": float(C.mean().detach()),
            })

        return result

    def update_prior(self, rho: torch.Tensor, momentum: float = 0.1):
        """Update prior distribution with exponential moving average"""
        new_prior = rho.mean(dim=0).detach().cpu()
        self.prior = (1 - momentum) * self.prior + momentum * new_prior
        self.prior = self.prior / self.prior.sum()  # renormalize

    def update_measure(self, law_importance: torch.Tensor):
        """Update law space measure (trace weights) from data"""
        self.measure.set_trace_weights(law_importance)

    def summary(self) -> dict:
        """Return summary statistics"""
        if not self.history:
            if self._persisted_sc is not None:
                return {
                    "S_c": self._persisted_sc,
                    "posterior_entropy": 0,
                    "mutual_info": 0,
                    "complexity": 0,
                    "n_history": 0,
                    "beta": self.beta,
                    "gamma": self.gamma,
                }
            return {"S_c": 0, "n_history": 0}
        last = self.history[-1]
        # 如果有持久化加载值，优先返回它（保持历史连续性）
        if self._persisted_sc is not None:
            return {
                "S_c": self._persisted_sc,
                "posterior_entropy": last.get("entropy_mean", 0),
                "mutual_info": last.get("I_mean", 0),
                "complexity": last.get("C_mean", 0),
                "n_history": len(self.history),
                "beta": self.beta,
                "gamma": self.gamma,
            }
        return {
            "S_c": last["S_c_mean"],
            "posterior_entropy": last["entropy_mean"],
            "mutual_info": last["I_mean"],
            "complexity": last["C_mean"],
            "n_history": len(self.history),
            "beta": self.beta,
            "gamma": self.gamma,
        }


# =============================================================================
# 意识熵 2.0 的连续场（位形空间）泛函扩展 —— 2026-09-20 四项缺口改造（任务 ④）
# =============================================================================
class FieldConsciousnessEntropy:
    """
    意识熵 2.0 的连续场（位形空间）泛函，与 HyperConsciousnessEntropy 同口径扩展。

    离散 2.0：
        S_c[phi,K] = -Σ_L rho(L|phi) ln rho(L|phi) dmu(L) + beta*I(phi:K) + gamma*C[phi]

    场论 2.0（本类）：
        S_c[Psi] = -∫ dx³ rho(x) ln rho(x)                 （位形空间：连续坐标 + 体积元）
                 + beta  * V[Psi]                          （外势项，替代标量互信息）
                 + gamma * C_Fisher[Psi]                   （Fisher 型复杂度，含 ∇² 动能结构）
        C_Fisher[Psi] = (1/2) ∫ dx |∇Psi_hat|²,  Psi_hat = Psi / ||Psi||

    四项缺口对应关系：
      1. 位形空间：离散规律变量 L 与测度 dmu(L) → 连续坐标 x 与体积元 dx³（离散实现为
         D 个空间格点，格距 dx）；
      2. ∇² 动能项：离散 KL(p_phi || p_ref) → Fisher 型 C[Psi] ∝ ∫|∇Psi|²dx，
         即用场的一阶空间导数（离散∇²的同阶信息）替代无空间导数结构的 KL；
      3. 外势项：beta*I(phi:K) 的标量互信息 → 外势期望 V[Psi] = ∫V(x)|Psi|²dx
         （无外势时该项恒为 0，S_c 退化回"位形熵 + gamma*Fisher"）；
      4. 相位 i：S_c 本身仍是实泛函（可观测量），但演化流带相位 i：
         i*hbar ∂Psi/∂t = δS_c/δPsi*，由 InformationFieldDynamics（已复数化）承载。

    与意识熵 2.0 的口径兼容性（硬约束）：
      · beta、gamma 直接取 CouplingConstants.BETA / GAMMA（1/ln2、1/ln2-1），
        不自造耦合；单位 nats、不做 [0,1] 归一（S_c 可 >1，与 2.0 一致）；
      · 位形熵在"格点概率化"极限下就是 2.0 的 -Σ rho ln rho（nats）；
      · C_Fisher ≥ 0 且常量场取 0，与离散 C[phi] 的"参考态无复杂度"语义对齐；
      · 本类不修改、不替代 HyperConsciousnessEntropy，3.0（感知版）不可代入。
    """

    def __init__(self, dim: int, dx: float = 1.0,
                 beta: Optional[float] = None, gamma: Optional[float] = None):
        self.dim = int(dim)
        self.dx = float(dx)
        self.beta = float(CouplingConstants.BETA if beta is None else beta)
        self.gamma = float(CouplingConstants.GAMMA if gamma is None else gamma)

    # ----------------------------- 内部工具 -----------------------------
    def _normed(self, psi: torch.Tensor) -> torch.Tensor:
        """场归一化 Psi_hat = Psi / ||Psi||_2（沿最后一维）。"""
        z = psi if torch.is_complex(psi) else psi.to(torch.complex64)
        n = z.abs().pow(2).sum(dim=-1, keepdim=True).sqrt().clamp_min(1e-12)
        return z / n

    # ----------------------------- 四项分量 -----------------------------
    def config_entropy(self, psi: torch.Tensor) -> torch.Tensor:
        """位形熵项（缺口 1）：-∫dx³ rho ln rho → 格点 nats 形式。"""
        p = psi.abs().pow(2)
        p = p / p.sum(dim=-1, keepdim=True).clamp_min(1e-12)
        return -(p * torch.log(p + 1e-12)).sum(dim=-1)

    def fisher_complexity(self, psi: torch.Tensor) -> torch.Tensor:
        """Fisher 型复杂度项（缺口 2）：C = 0.5 * ∫ dx |∇Psi_hat|²。"""
        z = self._normed(psi)
        d = z[..., 1:] - z[..., :-1]                      # 前向差分 ∇Psi
        g2 = d.abs().pow(2).sum(dim=-1) / (self.dx ** 2)  # |∇Psi|² 的格点估计
        return 0.5 * g2 * self.dx                         # * dx → 积分

    def potential_term(self, psi: torch.Tensor,
                       potential: Optional[torch.Tensor] = None) -> torch.Tensor:
        """外势项（缺口 3）：V[Psi] = ∫dx V(x)|Psi_hat|²；无外势时恒 0。"""
        lead = psi.shape[:-1]
        if potential is None:
            return torch.zeros(lead, dtype=torch.float32)
        z = self._normed(psi)
        rho = z.abs().pow(2)
        return (potential.to(rho.dtype) * rho).sum(dim=-1) * self.dx

    # ----------------------------- 总泛函 -----------------------------
    def compute(self, psi: torch.Tensor,
                potential: Optional[torch.Tensor] = None) -> dict:
        """
        计算场论版意识熵 S_c[Psi]（nats、非归一化）。

        Args:
            psi: (..., D) 信息场（实或复）
            potential: (D,) 或 (..., D) 外势采样值，可选

        Returns:
            dict: S_c / config_entropy / fisher_complexity / potential_term
                  / beta / gamma / dx / unit
        """
        S_pos = self.config_entropy(psi)
        C = self.fisher_complexity(psi)
        V_term = self.potential_term(psi, potential)
        S_c = S_pos + self.beta * V_term + self.gamma * C
        return {
            "S_c": S_c,
            "config_entropy": S_pos,
            "fisher_complexity": C,
            "potential_term": V_term,
            "beta": self.beta,
            "gamma": self.gamma,
            "dx": self.dx,
            "unit": "nats(unnormalized)",
        }

    # ----------------------------- 相位流 -----------------------------
    def sc_gradient(self, psi: torch.Tensor,
                    potential: Optional[torch.Tensor] = None,
                    create_graph: bool = False):
        """
        求 δS_c/δPsi（实值场）；该梯度即缺口 4 的相位流源项：
            i*hbar ∂Psi/∂t = δS_c/δPsi*

        Args:
            psi: (..., D) 实值场（复数场请先取实部再求导）
            potential: 可选外势

        Returns:
            (grad, forward_result)
        """
        if torch.is_complex(psi):
            raise ValueError("sc_gradient 仅支持实值场；复值场请对实/虚部分别调用")
        x = psi if psi.requires_grad else psi.detach().clone().requires_grad_(True)
        out = self.compute(x, potential)
        grad, = torch.autograd.grad(out["S_c"].sum(), x,
                                    retain_graph=True, create_graph=create_graph)
        return grad, out

    def check_compatibility(self) -> dict:
        """返回与意识熵 2.0 的口径一致性自检数据（供理论层验证脚本引用）。"""
        c = CouplingConstants()
        return {
            "beta_matches_2_0": abs(self.beta - CouplingConstants.BETA) < 1e-12,
            "gamma_matches_2_0": abs(self.gamma - CouplingConstants.GAMMA) < 1e-12,
            "beta": self.beta,
            "gamma": self.gamma,
            "unit": "nats(unnormalized)",
            "beta_eq_1_plus_gamma": abs(CouplingConstants.BETA
                                        - (1.0 + CouplingConstants.GAMMA)) < 1e-12,
            "source_class": "HyperConsciousnessEntropy",
            "perception_entropy_3_0_used": False,
        }


# =============================================================================
# Part 2: Dynamics from Action Principle
# =============================================================================

