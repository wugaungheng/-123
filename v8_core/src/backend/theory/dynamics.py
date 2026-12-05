# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 演化动力学：信息场 / 规律库演化 / 波函数坍缩"""
import torch
import torch.nn as nn
import torch.nn.functional as F
from typing import Any, Dict, Optional
__all__ = ["InformationFieldDynamics", "LawLibraryEvolution", "WaveFunctionCollapse", "lambda_to_effective_mass", "effective_mass_to_lambda", "lambda_to_characteristic_frequency", "lambda_to_field_mass_param"]

class InformationFieldDynamics:
    """
    信息场动力学（Section 6.1；2026-09-20 复数化改造，任务 ②）

      i*hbar * dPsi/dt = -hbar^2/(2m) * nabla^2 Psi + V Psi
                          + alpha * delta_S_c / delta_Psi*

    弱场极限（alpha→0、V→0）恢复线性薛定谔方程；意识熵项为非线性自修正。

    改造要点：
      1. 演化态改为复数（实部 / 虚部同时演化），可接收实值或复值输入；
      2. 补上 i*hbar 因子：由 i*hbar·dΨ/dt = ĤΨ 得 dΨ/dt = -(i/ħ)·[ĤΨ]，
         即真正的复相位流（旧版缺 i、为纯实梯度流）；
      3. 去掉末尾 F.normalize（L2 投影非幺正、会抹掉相位）；模长由酉演化
         自身控制，另设 quantum_norm 开关在需要概率归一化时做整体除常数的
         幺正归一（只乘标量、不改变相位相对关系）；
      4. 形状泛化：支持 (..., D) 任意前导维度（如 (B, S, D)）。

    兼容性：complex_mode=False 时退回旧实数梯度流（仅去掉末尾 L2 归一），
    供需要与旧行为逐位对照的场景使用。
    """

    def __init__(self, dim: int, dt: float = 0.01, alpha: float = 0.1,
                 hbar: float = 1.0, mass: float = 1.0,
                 complex_mode: bool = True, quantum_norm: bool = False,
                 boundary_mode: str = "circular"):
        self.dim = dim
        self.dt = dt
        self.alpha = alpha       # Consciousness entropy coupling
        self.hbar = float(hbar)  # 约化普朗克常数（自然单位默认 1）
        self.mass = float(mass)
        self.complex_mode = bool(complex_mode)
        self.quantum_norm = bool(quantum_norm)
        # 边界条件（收尾①，2026-09-20）：默认周期（circular），
        # 可选 "zeros"（旧 Dirichlet 零填充）/"replicate" / "reflect"。
        self.boundary_mode = str(boundary_mode).lower()

        # Potential field
        self.V = nn.Linear(dim, dim, bias=False)

        # Kinetic term (Laplacian approximation)
        # 核 [-0.5, 1.0, -0.5] 沿最后一维离散格点作用：对 e^{ikx} 有
        # L·e^{ikx} = (1-cos k)·e^{ikx} ≈ (k²/2)·e^{ikx} = -0.5·∇²e^{ikx}
        # 故 L ≈ -0.5·∇²，动能算符 -(ħ²/2m)∇² = (ħ²/m)·L（见 kinetic_energy）。
        # 边界处理（收尾①，2026-09-20）：旧实现 Conv1d(padding=1) 用 0 填充，
        # 等价 Dirichlet 边界，边界点 ∇² 偏差实测约 0.27。改为核本身不填充、
        # 由 _pad() 按 boundary_mode 显式填充（默认周期边界，与 Box 内周期场一致）。
        self.laplacian = nn.Conv1d(1, 1, kernel_size=3, padding=0, bias=False)
        nn.init.constant_(self.laplacian.weight, 0.0)
        with torch.no_grad():
            self.laplacian.weight[0, 0, 0] = -0.5
            self.laplacian.weight[0, 0, 1] = 1.0
            self.laplacian.weight[0, 0, 2] = -0.5

    # ------------------- 内部算子（复/实分别作用） -------------------
    def _pad(self, seq: torch.Tensor) -> torch.Tensor:
        """按 boundary_mode 对 (N, 1, D) 做 1 格填充，保证卷积后长度仍为 D。

        circular（默认）：周期边界，与 Box 内周期场一致；
        zeros：旧行为（Dirichlet 零填充，边界 ∇² 偏差约 0.27，仅作对照）；
        replicate / reflect：镜像类边界。
        """
        mode = self.boundary_mode
        if mode == "circular":
            try:
                return F.pad(seq, (1, 1), mode="circular")
            except Exception:  # noqa: BLE001 —— 老版本 torch 不支持 circular
                return torch.cat([seq[..., -1:], seq, seq[..., :1]], dim=-1)
        if mode in ("replicate", "reflect"):
            try:
                return F.pad(seq, (1, 1), mode=mode)
            except Exception:  # noqa: BLE001 —— 回退零填充
                return F.pad(seq, (1, 1), mode="constant", value=0.0)
        return F.pad(seq, (1, 1), mode="constant", value=0.0)

    def _lap(self, z: torch.Tensor) -> torch.Tensor:
        """离散拉普拉斯算子 L（≈ -0.5·∇²），支持实/复张量 (N, D)。

        边界由 _pad() 按 boundary_mode 显式处理（收尾①，2026-09-20）：
        旧实现依赖 Conv1d(padding=1) 的零填充（等价 Dirichlet），边界点 ∇²
        实测偏差约 0.27；现改为显式填充，输出长度恒为 D。
        """
        if torch.is_complex(z):
            seq_r = self._pad(z.real.unsqueeze(1))
            seq_i = self._pad(z.imag.unsqueeze(1))
            return (self.laplacian(seq_r).squeeze(1)
                    + 1j * self.laplacian(seq_i).squeeze(1))
        return self.laplacian(self._pad(z.unsqueeze(1))).squeeze(1)

    def _pot(self, z: torch.Tensor) -> torch.Tensor:
        """外势算子 V（线性映射），支持实/复张量 (N, D)。"""
        if torch.is_complex(z):
            return self.V(z.real) + 1j * self.V(z.imag)
        return self.V(z)

    def kinetic_energy(self, z: torch.Tensor) -> torch.Tensor:
        """动能算符：-(ħ²/2m)∇²Ψ = (ħ²/m)·LΨ（因 L≈-0.5∇²）。"""
        coef = (self.hbar ** 2) / max(self.mass, 1e-12)
        return coef * self._lap(z)

    def readout(self, psi: torch.Tensor) -> torch.Tensor:
        """可观测读出：复态取实部（线性读出，供实值下游网络消费）。"""
        if torch.is_complex(psi):
            return psi.real
        return psi

    def probability(self, psi: torch.Tensor) -> torch.Tensor:
        """概率密度 |Ψ|²。"""
        return psi.abs() ** 2

    # ------------------------------------------------------------------
    # 批次2（2026-09-22）P1-2②：场能量守恒断言（只检验，不介入演化数值）
    # ------------------------------------------------------------------
    def energy_report(self, psi: torch.Tensor,
                      external_source: Optional[torch.Tensor] = None
                      ) -> Dict[str, Any]:
        """能量账（只读）：E = Re⟨Ψ|Ĥ|Ψ⟩，Ĥ = 动能 + 势能(+ 外势源项)。

        返回 dict：e_total / e_kinetic / e_potential / l2_norm / n；
        external_source 可用时附带 e_external，形状不可用时如实标注
        e_external_skip（不抛错）。任何异常都退化为 {"error": ...}，
        绝不影响主链路。
        """
        try:
            z = psi if torch.is_complex(psi) else psi.to(torch.complex64)
            x = z.reshape(-1, self.dim).detach()
            hz = self.kinetic_energy(x) + self._pot(x)
            e = torch.real(torch.conj(x) * hz).sum(dim=-1)
            rep = {
                "e_total": float(e.mean()),
                "e_kinetic": float(torch.real(
                    torch.conj(x) * self.kinetic_energy(x)).sum(dim=-1).mean()),
                "e_potential": float(torch.real(
                    torch.conj(x) * self._pot(x)).sum(dim=-1).mean()),
                "l2_norm": float(x.abs().pow(2).sum(dim=-1).mean()),
                "n": int(x.shape[0]),
            }
            if external_source is not None:
                try:
                    _ex = external_source.detach().to(x.dtype).reshape(-1, self.dim)
                    rep["e_external"] = float(
                        torch.real(torch.conj(x) * _ex).sum(dim=-1).mean())
                except Exception as exc_ext:  # noqa: BLE001 —— 形状不符如实标注
                    rep["e_external_skip"] = str(exc_ext)[:80]
            return rep
        except Exception as exc:  # noqa: BLE001 —— 只读度量失败不得影响主链路
            return {"error": str(exc)[:120]}

    def check_energy_conservation(self, psi_before: torch.Tensor,
                                  psi_after: torch.Tensor, *,
                                  tol: Optional[float] = None) -> Dict[str, Any]:
        """自由演化（无源项/无外势）下的能量守恒校验（只读、不抛异常）。

        口径说明：complex_mode 下 Ĥ 为厄米算子，连续极限下 dE/dt=0；本实现用
        显式欧拉 + 离散拉普拉斯，存在 O(dt) 截断误差与边界项影响，故以相对
        漂移 |ΔE|/max(|E0|,eps) 与容差比对判定，只输出 ok 留痕，**不修改任何状态**。
        """
        try:
            if tol is None:
                tol = 5e-3
                try:
                    from backend import config as _cfg_e
                    tol = float(getattr(_cfg_e, "FIELD_DYNAMICS_ENERGY_TOL", tol))
                except Exception:  # noqa: BLE001
                    pass
            e0 = self.energy_report(psi_before)
            e1 = self.energy_report(psi_after)
            if "error" in e0 or "error" in e1:
                return {"checked": False, "reason": "energy_report_error",
                        "e_before": e0, "e_after": e1}
            a, b = float(e0["e_total"]), float(e1["e_total"])
            denom = max(abs(a), 1e-12)
            drift = abs(b - a) / denom
            return {
                "checked": True,
                "boundary_mode": str(self.boundary_mode),
                "complex_mode": bool(self.complex_mode),
                "e_before": round(a, 8),
                "e_after": round(b, 8),
                "abs_drift": round(abs(b - a), 8),
                "rel_drift": round(drift, 8),
                "tol": float(tol),
                "ok": bool(drift <= float(tol)),
            }
        except Exception as exc:  # noqa: BLE001
            return {"checked": False, "reason": "exception",
                    "error": str(exc)[:120]}

    def assert_energy_conservation(self, psi_before: torch.Tensor,
                                   psi_after: torch.Tensor, *,
                                   tol: Optional[float] = None) -> Dict[str, Any]:
        """严格版守恒断言：ok=False 时 raise AssertionError（仅供演练/自检调用）。

        主链路（apply_field_dynamics）一律使用 check_energy_conservation，
        避免以断言中断演化循环。
        """
        rep = self.check_energy_conservation(psi_before, psi_after, tol=tol)
        if not rep.get("checked", False) or not rep.get("ok", False):
            raise AssertionError("field energy not conserved: %s" % (rep,))
        return rep

    def evolve(self, psi: torch.Tensor, sc_gradient: Optional[torch.Tensor] = None,
               dt: Optional[float] = None,
               external_source: Optional[torch.Tensor] = None) -> torch.Tensor:
        """
        演化信息场一步。

        复数模式（默认）：
          dΨ/dt = -(i/ħ) · [ -(ħ²/2m)∇²Ψ + VΨ + α·δS_c/δΨ* + V_ext ]
          Ψ(t+dt) = Ψ + dt · dΨ/dt          （不再做 L2 归一）

        实数模式（complex_mode=False，旧行为，仅去掉末尾归一）：
          Ψ(t+dt) = Ψ + dt · [ -LΨ + VΨ + α·δS_c/δΨ + V_ext ]

        Args:
            psi: (..., D) 当前场状态（实或复）
            sc_gradient: (..., D) 意识熵对场的梯度 δS_c/δΨ*
            dt: 可选，覆盖默认时间步
            external_source: (..., D) 或可广播到该形状的**外部输入外势项** V_ext
                （第二批接线 2026-09-21：外部文本样本经熵测量后折算的场外势）。
                为 None 时不进入方程，行为与改造前逐位一致。

        Returns:
            psi_new: (..., D) 演化后的场（复数模式返回 complex 张量；
                     实值下游请先经 readout() 取实部）
        """
        step = self.dt if dt is None else float(dt)
        lead = tuple(psi.shape[:-1])
        x = psi.reshape(-1, self.dim)
        g = None
        if sc_gradient is not None:
            g = sc_gradient.reshape(-1, self.dim)
        # 外部外势（可选）：允许 (D,) 或与 x 同形，统一展开成 (N, D)
        ext = None
        if external_source is not None:
            try:
                ext = torch.broadcast_to(
                    external_source.reshape(-1, self.dim)[0:1]
                    if external_source.reshape(-1, self.dim).shape[0] == 1
                    else external_source.reshape(-1, self.dim),
                    x.shape).to(x.real.dtype)
            except Exception:  # noqa: BLE001 —— 外势不可用时不得影响主演化
                ext = None

        if not self.complex_mode:
            # ---- 旧实数梯度流（已移除末尾 F.normalize） ----
            kinetic = self._lap(x)  # (N, D)，边界按 boundary_mode 处理
            potential = self.V(x)  # (N, D)
            d = -kinetic + potential
            if g is not None:
                d = d + self.alpha * g.to(d.dtype)
            if ext is not None:
                d = d + ext
            out = x + step * d
            return out.reshape(*lead, self.dim)

        # ---- 复数演化（iħ 显式入方程） ----
        z = x if torch.is_complex(x) else x.to(torch.complex64)
        source = torch.zeros_like(z)
        if g is not None:
            source = (self.alpha * g.to(z.real.dtype)).to(torch.complex64)
        if ext is not None:
            # 外部外势以纯实相位注入（外部输入只提供"源"、不引入额外相位约定）
            source = source + ext.to(torch.complex64)
        h_psi = self.kinetic_energy(z) + self._pot(z) + source  # ĤΨ + α·δS_c/δΨ* + V_ext
        dz_dt = -(1j / self.hbar) * h_psi                       # 复相位流
        z_new = z + step * dz_dt

        if self.quantum_norm:
            # 幺正归一：整体除以常数范数，不改变相位相对关系
            n = z_new.abs().pow(2).sum(dim=-1, keepdim=True).sqrt().clamp_min(1e-12)
            z_new = z_new / n

        return z_new.reshape(*lead, self.dim)


class LawLibraryEvolution:
    """
    Law library evolution from Section 6.2:

      dL_alpha/dt = lambda * delta_S_c / delta_L_alpha
                    - mu * L_alpha
                    + Sum_beta J_alpha_beta * L_beta

    Where:
      - lambda is learning rate
      - mu is forgetting rate
      - J_alpha_beta is inter-law coupling (Hebbian)
    """

    def __init__(self, num_laws: int, law_dim: int,
                 learning_rate: float = 0.01,
                 forgetting_rate: float = 0.001,
                 shared_prototypes: Optional[torch.Tensor] = None,
                 shared_coupling: Optional[torch.Tensor] = None,
                 normalize_prototypes: Optional[bool] = None,
                 norm_max: Optional[float] = None):
        self.num_laws = num_laws
        self.law_dim = law_dim
        self.learning_rate = learning_rate
        self.forgetting_rate = forgetting_rate

        # 收尾②（2026-09-20）：末尾 L2 归一开关化。
        # None → 读 config 的 LAW_LIBRARY_NORMALIZE / LAW_LIBRARY_NORM_MAX；
        # config 不可用时回退旧行为 True，确保既有调用者行为逐位不变。
        if normalize_prototypes is None or norm_max is None:
            _cfg_norm, _cfg_nmax = True, 0.0
            try:
                from backend import config as _cfg_law
                _cfg_norm = bool(getattr(_cfg_law, "LAW_LIBRARY_NORMALIZE", True))
                _cfg_nmax = float(getattr(_cfg_law, "LAW_LIBRARY_NORM_MAX", 0.0))
            except Exception:  # noqa: BLE001 —— 配置不可用时用旧行为
                pass
            if normalize_prototypes is None:
                normalize_prototypes = _cfg_norm
            if norm_max is None:
                norm_max = _cfg_nmax
        self.normalize_prototypes = bool(normalize_prototypes)
        self.norm_max = float(norm_max)
        # 最近一次 evolve 的范数留痕（可追溯，非编造）
        self.last_norm_info = None
        # 批次2（2026-09-22）P1-2①：范数漂移监控状态（只留痕、不介入数值）。
        # _norm_baseline 于首次 evolve 建立基线；norm_drift_log 只保留最近 200 条。
        self._norm_baseline = None
        self.norm_drift_log = []

        # 造新闭环（2026-09-11）：参数共享。传入 shared_prototypes 时不再自建
        # 副本，而是引用 RegularityExtractionLayerV2 的同一 Parameter——消除
        # "双份 law_prototypes 导致 evolve() 静默写副本、对模型零影响"的失效路径。
        # 兼容性：shared_* 全为关键字参数，旧调用（前 4 个位置参数）行为不变。
        self._shared = shared_prototypes is not None
        if shared_prototypes is not None:
            assert tuple(shared_prototypes.shape) == (num_laws, law_dim), (
                "shared_prototypes shape %s != (%d, %d)"
                % (tuple(shared_prototypes.shape), num_laws, law_dim))
            self.law_prototypes = shared_prototypes
        else:
            # Law prototypes（旧路径：自建副本，随机初始化语义与既有完全一致）
            self.law_prototypes = nn.Parameter(
                torch.randn(num_laws, law_dim) * 0.02
            )

        # Inter-law coupling matrix (Hebbian)
        if shared_coupling is not None:
            self.coupling = shared_coupling
        else:
            self.coupling = nn.Parameter(
                torch.eye(num_laws) * 0.1
            )

    def assert_shared_identity(self, model_prototypes: torch.Tensor) -> bool:
        """校验共享身份是否仍成立（防止后续被重新赋值造成再次分叉）。

        仅做身份自检、不修改任何状态；未启用共享时恒为 False。
        """
        return bool(self._shared) and self.law_prototypes is model_prototypes

    def reset_norm_baseline(self) -> Dict[str, Any]:
        """重设范数漂移基线（批次2 / P1-2①，只读现有范数，不改参数）。"""
        try:
            _n = float(self.law_prototypes.data.norm(dim=-1).mean())
        except Exception as exc:  # noqa: BLE001
            return {"reset": False, "error": str(exc)[:120]}
        _prev = self._norm_baseline
        self._norm_baseline = _n
        return {"reset": True, "baseline_prev": _prev,
                "baseline_now": round(_n, 6)}

    def norm_drift_snapshot(self) -> Dict[str, Any]:
        """范数漂移快照（批次2 / P1-2①，只读，供日志与离线复算）。"""
        _info = dict(self.last_norm_info or {})
        return {"last": _info,
                "baseline": self._norm_baseline,
                "alerts": sum(1 for r in self.norm_drift_log if r.get("alert")),
                "samples": len(self.norm_drift_log)}

    def evolve(self, sc_wrt_laws: torch.Tensor) -> torch.Tensor:
        """
        Evolve the law library by one step.

        Args:
            sc_wrt_laws: (N, D) gradient of S_c with respect to each law

        Returns:
            delta_laws: (N, D) change in law prototypes
        """
        with torch.no_grad():
            # Gradient-driven learning
            learning = self.learning_rate * sc_wrt_laws

            # Forgetting
            forgetting = self.forgetting_rate * self.law_prototypes.data

            # Inter-law coupling: J * L
            coupling_effect = torch.matmul(
                self.coupling, self.law_prototypes.data
            )

            # Total update
            delta = learning - forgetting + coupling_effect * 0.01

            # Apply update
            self.law_prototypes.data += delta

            # 收尾②（2026-09-20）：末尾 L2 归一开关化。
            # 旧行为（normalize=True）把 law_prototypes 投影到单位球，范数钉在
            # sqrt(D)，抹掉 δS_c/δL 的真实尺度；默认改 False，与场演化去 L2
            # 归一的口径一致。norm_max > 0 时改用范数上限软约束（仅超限等比缩放）。
            if self.normalize_prototypes:
                self.law_prototypes.data = F.normalize(
                    self.law_prototypes.data, dim=-1
                )
            elif self.norm_max > 0.0:
                _n = self.law_prototypes.data.norm(
                    dim=-1, keepdim=True).clamp_min(1e-12)
                _scale = (self.norm_max / _n).clamp_max(1.0)
                self.law_prototypes.data = self.law_prototypes.data * _scale

            _norms = self.law_prototypes.data.norm(dim=-1)
            self.last_norm_info = {
                "normalize": bool(self.normalize_prototypes),
                "norm_max": float(self.norm_max),
                "norm_mean": float(_norms.mean()),
                "norm_min": float(_norms.min()),
                "norm_max_obs": float(_norms.max()),
                "target_sqrt_d": float(self.law_dim ** 0.5),
            }
            # 批次2（2026-09-22）P1-2①：范数漂移监控（只留痕、不介入数值）。
            # 首次 evolve 建立基线；此后每步算相对漂移，超阈值只告警留痕。
            # normalize=True 时范数被钉在 sqrt(D)，漂移恒为 0，属预期。
            try:
                from backend import config as _cfg_dr
                _dr_on = bool(getattr(_cfg_dr, "LAW_LIBRARY_NORM_DRIFT_ENABLED", True))
                _dr_warn = float(getattr(_cfg_dr, "LAW_LIBRARY_NORM_DRIFT_WARN", 0.35))
            except Exception:  # noqa: BLE001
                _dr_on, _dr_warn = True, 0.35
            _nm = float(_norms.mean())
            if self._norm_baseline is None:
                self._norm_baseline = _nm
            _denom = max(abs(float(self._norm_baseline)), 1e-12)
            _drift = abs(_nm - float(self._norm_baseline)) / _denom
            self.last_norm_info.update({
                "norm_baseline": round(float(self._norm_baseline), 6),
                "norm_drift": round(float(_drift), 6),
                "norm_drift_warn": float(_dr_warn),
                "norm_drift_alert": bool(_dr_on and _drift > _dr_warn),
            })
            if _dr_on:
                self.norm_drift_log.append({
                    "norm_mean": round(_nm, 6),
                    "baseline": round(float(self._norm_baseline), 6),
                    "drift": round(float(_drift), 6),
                    "alert": bool(_drift > _dr_warn),
                })
                self.norm_drift_log = self.norm_drift_log[-200:]

        return delta


class WaveFunctionCollapse:
    """
    Wave function collapse via consciousness entropy gradient (Section 7).

    Measurement pointer change:
      Delta_y = eta * nabla_S_c

    Where eta = L_P^2 / (hbar * 4*pi) ~ 1.6e-70 m^2

    In our discrete simulation, this drives discrete state transitions
    when consciousness entropy gradient exceeds a threshold.
    """

    # Planck length squared / (4*pi), in natural units
    # In simulation: we use a scaled version
    ETA_NATURAL = 1.6e-70  # m^2
    ETA_SIMULATION = 0.01   # scaled for numerical stability

    @staticmethod
    def compute_collapse_probability(sc_gradient: torch.Tensor,
                                      threshold: float = 0.5) -> torch.Tensor:
        """
        Compute collapse probability from consciousness entropy gradient.

        When |nabla S_c| exceeds threshold, collapse becomes likely.

        Returns:
            p_collapse: (B,) collapse probability for each sample
        """
        gradient_magnitude = sc_gradient.norm(dim=-1)  # (B,)
        # Sigmoid: smooth threshold
        p_collapse = torch.sigmoid(
            (gradient_magnitude - threshold) * 5.0
        )
        return p_collapse

    @staticmethod
    def apply_collapse(psi: torch.Tensor, sc_gradient: torch.Tensor,
                       p_collapse: torch.Tensor) -> torch.Tensor:
        """
        Apply wave function collapse to states that exceed threshold.

        Collapsed states snap to the dominant law direction.
        """
        collapsed = psi.clone()
        # For states that collapse, align with S_c gradient
        collapse_mask = (torch.rand_like(p_collapse) < p_collapse).float()
        if collapse_mask.any():
            # Project onto gradient direction
            grad_norm = F.normalize(sc_gradient, dim=-1)
            projection = (psi * grad_norm).sum(dim=-1, keepdim=True) * grad_norm
            collapsed = psi * (1 - collapse_mask.unsqueeze(-1)) + \
                       projection * collapse_mask.unsqueeze(-1)
        return collapsed

    @staticmethod
    def multi_step_collapse(psi: torch.Tensor, sc_gradient: torch.Tensor,
                            p_collapse: torch.Tensor,
                            steps: int = 3,
                            decay: float = 0.5) -> tuple:
        """扩散式多步渐进坍缩（方案 5.3，缺陷修复 2026-09-11）。

        与 apply_collapse 的一次性硬对齐不同：按 steps 次迭代，每次以衰减强度
        decay**(k+1) 把已坍缩样本逐步拉向 S_c 梯度方向，避免单步替换造成表征跳变。
        （首步强度取 decay 而非 1.0，否则第一步即等价于单步硬对齐、后续步零位移。）
        返回 (psi_out, trace)，trace 为每步 {step, alpha, delta} 明细（可追溯，非编造）。
        """
        steps = max(1, int(steps))
        decay = float(decay)
        if not (0.0 < decay <= 1.0):
            decay = 0.5
        cur = psi.clone()
        mask = (torch.rand_like(p_collapse) < p_collapse).float().unsqueeze(-1)
        grad_norm = F.normalize(sc_gradient, dim=-1)
        trace = []
        for k in range(steps):
            projection = (cur * grad_norm).sum(dim=-1, keepdim=True) * grad_norm
            alpha = decay ** (k + 1)
            nxt = cur * (1 - mask * alpha) + projection * mask * alpha
            trace.append({
                "step": k + 1,
                "alpha": round(float(alpha), 6),
                "delta": round(float((nxt - cur).abs().max().detach()), 6),
            })
            cur = nxt
        return cur, trace




# =============================================================================
# [A-BRIDGE 2026-10-07] K-4 映射打通：lam -> Psi（纯附加；opt-in，默认关闭）
#
# 改动前事实：sc_snapshot_inbound_only 为单向只读，场侧没有 lam 的键映射，
#   理论 lam 无法进入场演化（场侧 lam 键命中 0，实测 mass_response_ratio 被
#   内部下限钳到 1e12 与 lam 无关）。
# 本段登记唯一一条可逆、量纲自洽的桥映射（不新增理论内容）：
#   SI 口径   lam -> m_eff : 康普顿关系 lam = hbar/(m*c) => m_eff = hbar/(c*lam)
#   特征频率  lam -> omega : omega = c/lam
#   场参数口径（供 InformationFieldDynamics 直接消费）
#             m_field = m_eff/m_eff(lam_ref) = lam_ref/lam（无量纲，O(1)）
#   注意：InformationFieldDynamics.kinetic_energy 内部有 max(mass, 1e-12) 下限钳制，
#   SI 口径的 m_eff（lam=1e20 时为 3.5e-63）会被钳到 1e-12，故场侧消费请用
#   m_field；SI 口径保留用于与 WGE 常数集 G/c/k/lam/M 的换算与审计。
#   三者互为反解，round-trip 相对误差 < 1e-15（见 k4_bridge_report）。
# 使用方式（显式，默认关闭）：
#   f = InformationFieldDynamics(dim=D, mass=lambda_to_field_mass_param(lam), ...)
# =============================================================================
HBAR_CODATA = 1.054571817e-34      # 约化普朗克常数 J*s（CODATA）
C_LIGHT_SI = 299792458.0           # 光速 m/s
LAMBDA_REF_DEFAULT = 1.0e20        # 场参数归一参考长度（与理论默认 lam 同值）
K4_BRIDGE_SOURCE = "compton"


def lambda_to_effective_mass(lam: float, hbar: float = HBAR_CODATA,
                             c: float = C_LIGHT_SI) -> float:
    """K-4 桥映射（SI 口径）：m_eff = hbar / (c * lam)。"""
    lam = float(lam)
    if lam <= 0.0:
        raise ValueError("lam must be positive")
    return float(hbar) / (float(c) * lam)


def effective_mass_to_lambda(m_eff: float, hbar: float = HBAR_CODATA,
                             c: float = C_LIGHT_SI) -> float:
    """K-4 反向映射：lam = hbar / (m_eff * c)（供 round-trip 自证）。"""
    m_eff = float(m_eff)
    if m_eff <= 0.0:
        raise ValueError("m_eff must be positive")
    return float(hbar) / (m_eff * float(c))


def lambda_to_characteristic_frequency(lam: float, c: float = C_LIGHT_SI) -> float:
    """K-4 桥映射：特征角频率 omega = c / lam。"""
    lam = float(lam)
    if lam <= 0.0:
        raise ValueError("lam must be positive")
    return float(c) / lam


def lambda_to_field_mass_param(lam: float,
                               lam_ref: float = LAMBDA_REF_DEFAULT) -> float:
    """K-4 桥映射（场参数口径）：m_field = lam_ref / lam（无量纲，规避 1e-12 钳制）。"""
    lam = float(lam)
    if lam <= 0.0:
        raise ValueError("lam must be positive")
    return float(lam_ref) / lam



# =============================================================================
# Part 3: Enhanced Regularity Extraction Layer (REL v2)
# =============================================================================

