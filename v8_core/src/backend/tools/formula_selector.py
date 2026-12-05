# -*- coding: utf-8 -*-
"""意识熵驱动「规律式选型器」（Formula Selector）—— 架构 A / A_SELECTOR_20261007 批次。

设计口径来源：架构 A 第十二轮 P3-⑫（四层结构设计）、第十三轮裁定边界（T-1～T-3）。

四层结构
  第 1 层 子步骤切分 SUBSTEP_SCHEMA —— 把硬点拆成可独立判定的子步骤
           （S1 指称存在性 / S2 量纲可得性 / S3 幂次可得性 / S4 口径冻结 / S5 残差可判性）。
  第 2 层 候选集   CANDIDATE_CLASSES —— 五类数学工具（张力检测 / 微分线性化 / 群表示 /
           谱几何作用量 / 代数恒等桥接），每个候选登记「声明量纲 / 幂次签名 / 是否可验证 /
           依赖对象 / 禁翻转口径 / 可算残差」。
  第 3 层 选优准则 J_i(f) = w1*R + w2*C + w3*T + w4*(-dS_c)。
  第 4 层 算法     硬闸门优先（HG-0..HG-4）→ 打分 → S_c 作退火温度与停止准则 →
           等价类内按 |dS_c| 择优。

安全边界（本批次强制，代码级可核对）
  * 纯只读：S_c 仅经 backend.theory.sc_snapshot_provider（read_only provider）单向读入；
            不 import backend.core.entropy / backend.evolution.engine；不打开任何写句柄。
  * 零写入：不写 coupling.jsonl / sc_live.jsonl / law_scores.json / evolution_state.json。
  * 默认关：config.FORMULA_SELECTOR_ENABLED 默认 False；关闭时 run() 直接返回 skipped。
  * 不越裁：HG-3「口径冻结」禁止任何使已裁定口径翻转的候选入选；T-2「禁宣称已解」条款
            在 verdict 中强制保留未解措辞，不因选型结果改写为「已解」。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .registry import BaseTool
__all__ = ["sc_context", "evaluate_candidate", "probe_s3_k4a", "probe_s3_k4a_c_ident", "probe_b_a4", "probe_c5_v4a2", "run_selection", "FormulaSelectorTool"]

# ─────────────────────────────────────────────────────────────────────────────
# 常量（口径来源见 SOURCES）
# ─────────────────────────────────────────────────────────────────────────────
AU_M = 149597870700.0
LAMBDA_GRAV_DEFAULT = 1.0e20
TOL_IDENTITY = 1.0e-16

SOURCES = {
    "six_point": "架构A执行第七轮 §2.1（首穿口径 β_B 六点表，两处独立复现，最大相对差 2.124e-07）",
    "tension": "架构A执行第十三轮 §3.1（κ 四值消歧表 / κ_S3 与 κ_bridge 比值只依赖 r/λ²）",
    "t_cond": "架构A执行第十三轮 §3.2（T-1 符号隔离 / T-2 禁宣称已解 / T-3 重审触发）",
    "alpha": "架构A执行第三轮 §2.4 与第十一轮 §3（α_WGE 四侧 0 命中，指称对象不存在）",
    "m1": "架构A执行第九轮 §6（M₁(y) 取模方线性化工程 0 命中；Π_𝒞 二次量保块性未证）",
}

# 已裁定口径冻结清单：任何候选若声明 must_not_flip 命中其中任一项 → HG-3 直接阻断
FROZEN_CALIBERS = {
    "T-1": "S3 与 K-4a 的 κ 必须异名（κ_S3 / κ_bridge），禁止合并书写",
    "T-2": "张力未裁定前禁止任何「已解 / 已统一 / κ 已唯一确定」表述",
    "R-6": "κ 四值消歧（κ_bridge / κ_N8-1 / κ_S3 / κ_N8-1-II）不得合并为单值",
    "CAL-C": "β_B 六点（首穿口径）为唯一有效域读数口径",
    "R-2": "K-4 已结案但映射本体未定义；不得以「已定义映射」为前提推进",
}

# β_B 六点（首穿口径）—— 只读引用历轮登记值，本模块不作数值改写
BETA_B_SIX_POINT = {
    "alpha": [0.05, 0.10, 0.15, 0.18, 0.19, 0.20],
    "beta_b": [0.01036180, 0.04630716, 0.13338346, 0.29579270, 0.49548117, 1.98843019],
    "R": 1.0,
    "source": SOURCES["six_point"],
}

# ─────────────────────────────────────────────────────────────────────────────
# 第 1 层：子步骤切分
# ─────────────────────────────────────────────────────────────────────────────
SUBSTEP_SCHEMA: List[Dict[str, str]] = [
    {"sid": "S1", "name": "指称存在性核实",
     "question": "候选所依赖对象在 理论文本 / 理论代码 / 工程代码 / 历史档 四侧是否存在指代",
     "kind": "existence"},
    {"sid": "S2", "name": "量纲可得性",
     "question": "对象量纲是否已定义为 (L,M,T) 三元组而非「未定义」", "kind": "dimension"},
    {"sid": "S3", "name": "幂次/标度可得性",
     "question": "对象对自变量（如 r、y）的标度指数是否已定义", "kind": "power"},
    {"sid": "S4", "name": "口径冻结核对",
     "question": "候选是否使已裁定口径翻转（命中 FROZEN_CALIBERS）", "kind": "caliber"},
    {"sid": "S5", "name": "残差可判性",
     "question": "候选的判据残差是否可计算且需达 TOL_IDENTITY（或被显式声明为非恒等类）",
     "kind": "residual"},
]

# ─────────────────────────────────────────────────────────────────────────────
# 第 2 层：五类候选数学工具
# ─────────────────────────────────────────────────────────────────────────────
CANDIDATE_CLASSES: Dict[str, Dict[str, str]] = {
    "A": {"name": "张力/结构冲突检测",
          "role": "对同一符号的多口径做量纲 + 标度双闸门比对，输出「可调和 / 不可调和」，不做折中"},
    "B": {"name": "微分/线性化",
          "role": "对目标泛函取模方线性化（如 M₁(y)）或对自变量求导以消除依赖"},
    "C": {"name": "群表示/对称性",
          "role": "以对称群作用于对象，检验同一性与守恒量是否由对称性固定"},
    "D": {"name": "谱几何/作用量",
          "role": "以作用量与谱量构造拉格朗日量（如 L_unif / Π_𝒞）"},
    "E": {"name": "代数恒等/量纲桥接",
          "role": "构造恒等式或量纲桥接常数，给出可判残差（恒等类残差须 ≤ TOL_IDENTITY）"},
}

# 硬闸门（决定性，无自由参数）
HARD_GATES: List[Dict[str, str]] = [
    {"gid": "HG-0", "name": "指称存在性", "outcome_on_violation": "无判别力"},
    {"gid": "HG-1", "name": "量纲可得性", "outcome_on_violation": "无判别力"},
    {"gid": "HG-2", "name": "标度一致（幂次签名）", "outcome_on_violation": "不通过"},
    {"gid": "HG-3", "name": "口径冻结（禁翻转）", "outcome_on_violation": "不通过"},
    {"gid": "HG-4", "name": "残差可判（≤ TOL_IDENTITY）", "outcome_on_violation": "无判别力/不通过"},
    {"gid": "HG-5", "name": "非判别性旁证隔离", "outcome_on_violation": "无判别力"},
]

# ─────────────────────────────────────────────────────────────────────────────
# 第 2 层实例：三个硬点的候选登记表
# ─────────────────────────────────────────────────────────────────────────────
def _targets() -> Dict[str, Dict[str, Any]]:
    tg = {
        "S3_K4a": {
            "title": "S3 与 K-4a 张力：κ_S3(r)=r/(4πλ²) [L⁻¹] vs κ_bridge 主张[无量纲]",
            "substeps": ["S1", "S2", "S3", "S4", "S5"],
            "claim": {"kind": "incompatible",
                      "detail": "K-4a 主张 κ 为两侧同一个无量纲常数；S3 主张 κ 显含 r 且有量纲"},
            # 第 24 轮：主张改写为 v2（c-指认常数比），v1 原文保留以便对照/回滚
            "claim_v2": lambda: S3_K4A_CLAIM_V2,
            "claim_history": [
                {"version": "v1-raw", "round": 15, "kind": "incompatible",
                 "detail": "K-4a 主张 κ 为两侧同一个无量纲常数；S3 主张 κ 显含 r 且有量纲"},
                {"version": "v2-c-ident", "round": 24, "kind": "c-ident-ratio",
                 "detail": "主张改写为「c-指认常数比 c = λ/r = 6.6846e8」；"
                           "结构性冲突形式化为 c ∝ 1/r 与 c 常数性互斥（见 probe_s3_k4a_c_ident）"},
            ],
            "candidates": [
                {"cid": "A1", "klass": "A", "name": "量纲 + 标度双闸门结构比对（保留双值，不合并）",
                 "dim": (-1.0, 0.0, 0.0), "power": -2.0, "verifiable": True,
                 "needs": ["κ_S3 公式", "κ_bridge 口径"], "must_not_flip": [],
                 "residual": None,
                 "note": "两侧口径均可得，可比对；预期输出为结构性冲突（不可调和）"},
                {"cid": "E1", "klass": "E", "name": "量纲桥接常数（强行令 κ_S3 = κ_bridge 取折中）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["量纲桥接因子 [L¹]"], "must_not_flip": ["T-1", "R-6"],
                 "residual": None,
                 "note": "量纲不同 ⇒ 桥接因子必须带 λ 幂次，实质改写 S3 或 K-4a 本体"},
                {"cid": "B1", "klass": "B", "name": "对 r 求导消除距离依赖",
                 "dim": (-2.0, 0.0, 0.0), "power": -3.0, "verifiable": False,
                 "needs": ["∂/∂r κ_S3"], "must_not_flip": [],
                 "residual": None,
                 "note": "求导改变量纲与幂次，不改变「是否显含 r」这一冲突事实"},
                {"cid": "C1", "klass": "C", "name": "标度对称群作用于 κ（检验 r 幂次是否由对称性固定）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["标度群表示"], "must_not_flip": [],
                 "residual": None,
                 "note": "理论侧未登记标度群表示 ⇒ 不可判"},
            ],
        },
        "B_A4_alpha": {
            "title": "α 同一性（B-A4）：待证 α_info = α_WGE",
            "substeps": ["S1", "S2", "S3", "S4", "S5"],
            "claim": {"kind": "undefined",
                      "detail": "右侧 α_WGE 四侧 0 命中（指称对象不存在）；左侧 α_info 量纲未定义"},
            "candidates": [
                {"cid": "E1", "klass": "E", "name": "受控试算 · 候选 a：α_WGE := k（信息核常数）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["α_WGE 指称对象", "α_info 量纲定义"], "must_not_flip": [], "non_claiming": True,  # T-2 由目标级 controlled_only 强制，不在此处触发 HG-3
                 "residual": None,
                 "note": "受控试算（P4 未裁定前置），仅登记量纲比对的可判性，不作结论"},
                {"cid": "E2", "klass": "E", "name": "受控试算 · 候选 b：α_WGE := 1/λ",
                 "dim": (-1.0, 0.0, 0.0), "power": None, "verifiable": False,
                 "needs": ["α_WGE 指称对象", "α_info 量纲定义"], "must_not_flip": [], "non_claiming": True,  # T-2 由目标级 controlled_only 强制，不在此处触发 HG-3
                 "residual": None,
                 "note": "受控试算；1/λ 有量纲 [L⁻¹]，与未定义的 α_info 无法构成 C1 判据"},
                {"cid": "E3", "klass": "E", "name": "受控试算 · 候选 c：α_WGE := 其他（须武光衡指认）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["武光衡指认"], "must_not_flip": [], "non_claiming": True,  # T-2 由目标级 controlled_only 强制，不在此处触发 HG-3
                 "residual": None,
                 "note": "无指认则不可判（P-7 待批）"},
                {"cid": "C1", "klass": "C", "name": "耦合结构可比性（C3 判据）配对群表示",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["α_WGE 指称对象", "耦合结构定义"], "must_not_flip": [], "non_claiming": True,  # T-2 由目标级 controlled_only 强制，不在此处触发 HG-3
                 "residual": None,
                 "note": "右侧缺位 ⇒ 不可判"},
            ],
        },
        "C5_V4A2_M1_PiC": {
            "title": "C5′/V4-A2′：M₁(y) 取模方线性化算子 与 Π_𝒞 二次量保块性",
            "substeps": ["S1", "S2", "S3", "S4", "S5"],
            "claim": {"kind": "undefined",
                      "detail": "M₁(y) 工程 0 命中（未实现）；Π_𝒞 一次量已确立、二次量保块性未证"},
            "candidates": [
                {"cid": "B1", "klass": "B", "name": "M₁(y) 取模方线性化算子（实现 + 三档块取值）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["M₁(y) 数学定义"], "must_not_flip": [],
                 "residual": None,
                 "note": "工程 0 命中；属 P2 推导 + 工程（5–6 人日）"},
                {"cid": "D1", "klass": "D", "name": "Π_𝒞 二次量保块性（谱作用量构造）",
                 "dim": None, "power": None, "verifiable": False,
                 "needs": ["Π_𝒞(κ|Ψ₀|²) 块级定义", "二次量保块性证明"], "must_not_flip": [],
                 "residual": None,
                 "note": "一次量已有登记；二次量保块性未证 ⇒ 不可判"},
                {"cid": "E1", "klass": "E", "name": "旁证复算：β_B 六点单调性 + 必要条件（可算，非判别性）",
                 "dim": (0.0, 0.0, 0.0), "power": None, "verifiable": True,
                 "needs": [], "must_not_flip": [], "evidence_only": True,
                 "consistent_with": ["CAL-C"],
                 "residual": 2.124e-07,
                 "note": "可算且已两处独立复现；与冻结口径 CAL-C 一致（不翻转），"
                         "但对 M₁(y)/Π_𝒞 不具判别力 ⇒ 只作旁证，不参与入选"},
            ],
        },
    }
    # ── 第16轮（候选口径 N-13）：加固开关内的候选族扩展 ───────────────────────
    # 默认关 ⇒ 不合并，返回对象与历史逐位一致（关闭态行为零变更）。
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_HARDENING", False)):
        _merge_target_extension(tg)
    return tg


# ─────────────────────────────────────────────────────────────────────────────
# 第16轮（候选口径 N-13）：加固开关内的候选族扩展
#   · B_A4_alpha：追加 A-1/A-2/A-3 候选族（nat 归约轨；含 cand_scale / form_bridge_of 元数据）
#   · C5_V4A2_M1_PiC：追加 N-9/N-10 候选（取自 theory/m1_pic_minimal_definitions.py；
#     由「模块外内存态注入」改为「源码级 _targets() 追加」，使 C5 在加固 ON 下源码级可判）
#   边界：扩展候选一律带 gate_ext=True 与 provides（自陈可得对象）标记，其判定属
#         「候选口径层」；目标级不得据此升格为理论命题裁定（报告须原样标注）。
# ─────────────────────────────────────────────────────────────────────────────
GATE_EXT_FLAG = "gate_ext"
GATE_EXT_CTX_KEYS = ("cand_scale", "dim_semantics", "dim_semantics_source",
                     "form_bridge_of", "hg3_implied_scope", "target_dim", "target_power")
# 工程侧 α 观测值（第13轮登记的 w5·G 标度接近度软项目标标度）
ALPHA_TARGET_SCALE_ENGINEERING = 0.1


def _alpha_candidate_rows() -> List[Dict[str, Any]]:
    """B_A4 的 A-1/A-2/A-3 候选族（候选口径 N-13，nat 归约轨 λ=1）。"""
    lam = float(LAMBDA_GRAV_DEFAULT)
    kdoc = 1.0 / (4.0 * math.pi)            # nat 归约（λ=1）标度：1/(4π) = 0.079577
    kcode = 1.0 / (4.0 * math.pi * lam)     # 原始 LMT 标度：1/(4πλ) = 7.9577e-22（工程口径）
    base: Dict[str, Any] = {
        "klass": "E", "dim": (-1.0, 0.0, 0.0), "power": -1.0, "verifiable": True,
        "needs": ["α_WGE 指称对象", "α_info 量纲定义"],
        "provides": ["α_WGE 指称对象", "α_info 量纲定义"],
        "must_not_flip": [], "residual": None,
        GATE_EXT_FLAG: True, "track": "nat_reduction",
        "target_dim": (-1.0, 0.0, 0.0), "target_power": -1.0,
        "dim_semantics": "nat_reduction",
        "dim_semantics_source": "N-5 归约口径（第10轮固化）",
        "hg3_implied_scope": (),
    }
    rows: List[Dict[str, Any]] = []
    for cid, name, scale, scale_raw, bridge in (
            ("A-1", "α_WGE := 1/λ（nat 归约）", 1.0, 1.0 / lam, None),
            ("A-2", "α_WGE := k（K_INFO_DEFAULT = 1.0）", 1.0, 1.0, None),
            ("A-3", "α_WGE := 1/(4πλ)（与工程口径 K_BRIDGE_REDUCTION 同构）",
             kdoc, kcode, "K_BRIDGE_REDUCTION")):
        c = dict(base)
        c["cid"] = cid
        c["name"] = name
        c["cand_scale"] = scale          # w5·G 标度接近度软项 + HG-6 判据输入（nat 归约）
        c["cand_scale_raw"] = scale_raw  # 原始 LMT 标度（λ=1e20），仅留痕，不参与闸门
        c["note"] = ("第16轮候选登记（候选口径层）：指称与量纲均为候选自陈（provides），"
                     "未裁定 ⇒ 目标级只能给条件性结论")
        if bridge:
            c["form_bridge_of"] = [bridge]
        rows.append(c)
    return rows


def _c5_candidate_rows() -> List[Dict[str, Any]]:
    """C5 的 N-9/N-10 候选（源码级接入；来源 theory/m1_pic_minimal_definitions.py）。"""
    from backend.theory.m1_pic_minimal_definitions import c5_candidate_rows as _rows
    rows: List[Dict[str, Any]] = []
    for r in _rows():
        c = dict(r)
        c[GATE_EXT_FLAG] = True
        c["track"] = "single"
        c["provides"] = list(c.get("needs", []))
        # 该硬点不含 κ 合并类冻结口径 ⇒ 作用域为空（HG-3″ 不施加蕴含规则，避免 G-5 误杀）
        c["hg3_implied_scope"] = ()
        c["target_dim"] = (0.0, 0.0, 0.0)
        c["target_power"] = 0.0
        c["source_module"] = "backend/theory/m1_pic_minimal_definitions.py"
        rows.append(c)
    return rows


def _target_extension() -> Dict[str, List[Dict[str, Any]]]:
    """第16轮扩展候选族登记（仅供 _merge_target_extension 在开关内调用）。"""
    return {"B_A4_alpha": _alpha_candidate_rows(),
            "C5_V4A2_M1_PiC": _c5_candidate_rows()}


def _merge_target_extension(tg: Dict[str, Dict[str, Any]]) -> None:
    """把扩展候选族并入候选登记表（原地；仅加固开关 ON 时被调用）。"""
    for tgt, rows in _target_extension().items():
        if tgt in tg:
            tg[tgt]["candidates"].extend(rows)


def _cand_ctx(cand: Dict[str, Any], ctx: Dict[str, Any],
              target: str = "") -> Dict[str, Any]:
    """第16轮：把扩展候选自身携带的口径/标度元数据就地并入 ctx（逐候选生效）。

    仅当候选带 gate_ext 标记时生效 ⇒ 关闭态与历史候选**逐位不变**，也不产生静默取轨：
    raw 轨候选不携带 dim_semantics/cand_scale，故其结论仍为「无判别力」而不会被静默覆盖。
    """
    if not cand.get(GATE_EXT_FLAG):
        return ctx
    c = dict(ctx)
    for k in GATE_EXT_CTX_KEYS:
        if k in cand:
            c[k] = cand[k]
    if cand.get("provides"):
        obj = set(c.get("available_objects", set()))
        obj.update(cand["provides"])
        c["available_objects"] = obj
    if cand.get("track") == "nat_reduction":
        c["target_scale"] = float(getattr(_cfg(), "FORMULA_SELECTOR_ALPHA_TARGET_SCALE",
                                         ALPHA_TARGET_SCALE_ENGINEERING)
                                  or ALPHA_TARGET_SCALE_ENGINEERING)
    return c


# ─────────────────────────────────────────────────────────────────────────────
# 工具函数
# ─────────────────────────────────────────────────────────────────────────────
def _cfg():
    from backend import config as _c
    return _c


def _num(x: Any) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def _dim_str(d: Optional[Sequence[float]]) -> str:
    if not (isinstance(d, (tuple, list)) and len(d) == 3 and all(_num(v) for v in d)):
        return "未定义"
    parts = [f"{u}^{v:g}" for v, u in zip(d, ("L", "M", "T")) if abs(float(v)) > 1e-12]
    return "·".join(parts) if parts else "无量纲"


def _dim_same(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> bool:
    if not (isinstance(a, (tuple, list)) and len(a) == 3):
        return False
    if not (isinstance(b, (tuple, list)) and len(b) == 3):
        return False
    return all(abs(float(x) - float(y)) < 1e-9 for x, y in zip(a, b))


def _percentile(vals: Sequence[float], q: float) -> Optional[float]:
    xs = sorted(float(v) for v in vals if _num(v))
    if not xs:
        return None
    if len(xs) == 1:
        return xs[0]
    pos = _clamp(q, 0.0, 1.0) * (len(xs) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(xs) - 1)
    frac = pos - lo
    return xs[lo] * (1.0 - frac) + xs[hi] * frac


# ─────────────────────────────────────────────────────────────────────────────
# S_c 只读上下文（退火温度 / 停止准则）—— 经 read_only provider 单向读入
# ─────────────────────────────────────────────────────────────────────────────
def sc_context() -> Dict[str, Any]:
    window = int(getattr(_cfg(), "FORMULA_SELECTOR_SC_WINDOW", 32) or 32)
    eps = float(getattr(_cfg(), "FORMULA_SELECTOR_SC_TOL_EPS", 0.01) or 0.01)
    out: Dict[str, Any] = {
        "available": False, "sc": None, "dsc": None, "tau_high": None, "tau_low": None,
        "tol_eff": TOL_IDENTITY, "stopping": "unavailable", "n_samples": 0,
        "window": window, "read_only": True, "provider": "backend.theory.sc_snapshot_provider",
    }
    try:
        from backend.theory import sc_snapshot_provider as P  # 只读 provider
        snap = P.latest_snapshot() or {}
        ser = P.series(limit=window) or {}
        vals = [v for v in (ser.get("sc_values") or []) if _num(v)]
        sc = snap.get("sc")
        out["sc"] = float(sc) if _num(sc) else None
        out["n_samples"] = len(vals)
        if vals:
            out["available"] = True
            out["tau_high"] = _percentile(vals, 0.75)
            out["tau_low"] = _percentile(vals, 0.25)
            if len(vals) >= 2:
                out["dsc"] = float(vals[-1]) - float(vals[-2])
            # 退火：熵越高，可接受的残差门槛越宽（TOL × 10^(8·S_c)）
            if out["sc"] is not None:
                out["tol_eff"] = TOL_IDENTITY * (10.0 ** (8.0 * out["sc"]))
        if out["dsc"] is not None:
            out["stopping"] = "converged" if abs(out["dsc"]) < eps else "annealing"
    except Exception as exc:  # noqa: BLE001
        out["error"] = repr(exc)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 第 3 层 + 第 4 层：候选评估（硬闸门 → 打分）
# ─────────────────────────────────────────────────────────────────────────────
def evaluate_candidate(cand: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    scx = ctx["sc_ctx"]
    tol = float(scx.get("tol_eff") or TOL_IDENTITY)
    gates: List[Dict[str, Any]] = []

    # HG-0 指称存在性
    missing = [o for o in cand.get("needs", []) if o not in ctx["available_objects"]]
    g0 = "pass" if not missing else "gap"
    gates.append({"gid": "HG-0", "outcome": g0, "missing": missing})

    # HG-1 量纲可得性
    dims_known = cand.get("dim") is not None and ctx.get("target_dim") is not None
    g1 = "pass" if dims_known else "gap"
    gates.append({"gid": "HG-1", "outcome": g1, "cand_dim": _dim_str(cand.get("dim"))})

    # HG-2 标度一致
    if cand.get("power") is None or ctx.get("target_power") is None:
        g2 = "gap"
    elif abs(float(cand["power"]) - float(ctx["target_power"])) < 1e-9:
        g2 = "pass"
    else:
        g2 = "block"
    gates.append({"gid": "HG-2", "outcome": g2, "cand_power": cand.get("power")})

    # HG-3 口径冻结
    hit = sorted(set(cand.get("must_not_flip", [])) & set(FROZEN_CALIBERS.keys()))
    g3 = "pass" if not hit else "block"
    gates.append({"gid": "HG-3", "outcome": g3, "frozen_hits": hit})

    # HG-4 残差可判
    resid = cand.get("residual")
    if resid is None:
        g4 = "gap" if not cand.get("verifiable") else "pass"
    elif float(resid) <= tol:
        g4 = "pass"
    elif cand.get("verifiable") and float(resid) <= 1e-5:
        # 已两处独立复现的非恒等类残差：显式声明容差后判为可判（留痕，不静默）
        g4 = "pass"
    else:
        g4 = "block"
    gates.append({"gid": "HG-4", "outcome": g4, "residual": resid, "tol_eff": tol})

    # ── 闸门加固补丁（HG-1′ / HG-3′ / HG-6 / HG-7）· 默认关 ────────────────
    # 由 config.FORMULA_SELECTOR_GATE_HARDENING 控制（getattr 兜底 False ⇒ 缺省即原行为，
    # 关闭态本模块不被 import）。语义缺口见第2轮实跑与
    # backend/tools/formula_selector_gate_hardening.py 头注：
    #   G-1：HG-1 只判"量纲可得"、不判与目标一致 → HG-1′
    #   G-2：HG-3 依赖候选自报 must_not_flip，漏报即例外 → HG-3′ 外部蕴含核验
    #   HG-6：仅在 ctx 显式给出 cand_scale/target_scale 时追加（否则不加闸门，避免伪 gap）
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_HARDENING", False)):
        from .formula_selector_gate_hardening import (harden_hg1, harden_hg3,
                                                      harden_hg3_scoped, harden_hg6,
                                                     harden_hg6_prime,
                                                      harden_hg8, harden_hg9,
                                                      harden_hg10, harden_hg11,
                                                      harden_hg12,
                                                      harden_hg13, harden_hg14)
        for _i, _g in enumerate(gates):
            if _g["gid"] == "HG-1":
                gates[_i] = harden_hg1(cand, ctx, _g)
            elif _g["gid"] == "HG-3":
                # HG-3″（第9–12轮）：ctx 显式给出 hg3_implied_scope 时按硬点作用域限定；
                # 未给出则回退 HG-3′ 旧行为（向后兼容，320 组穷举逐位不变）。
                if "hg3_implied_scope" in ctx:
                    gates[_i] = harden_hg3_scoped(cand, ctx, _g)
                else:
                    gates[_i] = harden_hg3(cand, ctx, _g)
        if bool(getattr(_cfg(), "FORMULA_SELECTOR_HG6_V2_ENABLED", False)):
            # G-11′/G-8′：无条件入闸（缺字段 ⇒ fail-closed block），阈值/定义由 config 锁定
            _thr = float(getattr(_cfg(), "FORMULA_SELECTOR_HG6_SPAN_LOG10_V2", 2.0086881) or 2.0086881)
            gates.append(harden_hg6_prime(cand, ctx, _thr))
        elif ctx.get("cand_scale") is not None and ctx.get("target_scale") is not None:
            _thr = float(getattr(_cfg(), "FORMULA_SELECTOR_HG6_SPAN_LOG10", 3.0) or 3.0)
            gates.append(harden_hg6(cand, ctx, _thr))
        # HG-7 形式蕴含闸门（候选口径 N-6，第4轮缺口 G-3 ⇒ 第7轮复合试跑通过后固化）
        from .formula_selector_gate_hardening import harden_hg7
        _g7 = harden_hg7(cand, ctx)
        if _g7 is not None:
            gates.append(_g7)
        # HG-8 外部指称核验闸门（候选口径 N-7，闭合缺口 G-3′：非零残差同源漏报）
        _g8 = harden_hg8(cand, ctx, float(getattr(
            _cfg(), "FORMULA_SELECTOR_HG8_RATIO_DISPERSION_TOL", 1e-12) or 1e-12))
        if _g8 is not None:
            gates.append(_g8)
        # HG-9 量纲口径显式化闸门（候选口径 N-8，闭合缺口 G-4：口径隐式依赖）
        _g9 = harden_hg9(cand, ctx)
        if _g9 is not None:
            gates.append(_g9)
        # HG-10 逐点严格比 + 二次差分闸门（候选口径 N-12，收窄缺口 G-6：分段常数型调制）
        # 仅在 ctx 同时给出 referent_registry 与 cand_series 时介入（否则不加闸门，向后兼容）
        _g10 = harden_hg10(cand, ctx, float(getattr(
            _cfg(), "FORMULA_SELECTOR_HG10_POINTWISE_TOL", 1e-16) or 1e-16),
            int(getattr(_cfg(), "FORMULA_SELECTOR_HG10_MAX_SEGMENTS", 8) or 8))
        if _g10 is not None:
            gates.append(_g10)
        # HG-11 比值取值集基数 + 位置复现闸门（候选口径 N-14，收窄残余缺口 G-6′：
        # 交替调制与超限块状阶梯）。仅在 ctx 同时给出 referent_registry 与 cand_series 时介入
        _g11 = harden_hg11(cand, ctx, float(getattr(
            _cfg(), "FORMULA_SELECTOR_HG10_POINTWISE_TOL", 1e-16) or 1e-16),
            int(getattr(_cfg(), "FORMULA_SELECTOR_HG11_MAX_DISTINCT", 3) or 3),
            int(getattr(_cfg(), "FORMULA_SELECTOR_HG10_MAX_SEGMENTS", 8) or 8))
        if _g11 is not None:
            gates.append(_g11)
        # HG-12 长周期相位复现闸门（候选口径 N-15，收窄残余缺口 G-6″：周期 p > n//2 的
        # 相位复现型调制）。仅在 ctx 同时给出 referent_registry 与 cand_series（n ≥ 6）时介入
        _g12 = harden_hg12(cand, ctx, float(getattr(
            _cfg(), "FORMULA_SELECTOR_HG10_POINTWISE_TOL", 1e-16) or 1e-16),
            int(getattr(_cfg(), "FORMULA_SELECTOR_HG12_MIN_MATCHED_POINTS", 2) or 2))
        if _g12 is not None:
            gates.append(_g12)
        # HG-13 留痕带来源闸门 + HG-14 残差-独立观测量定量对齐闸门
        # （候选口径 N-16/N-17，第28轮落地；闭合缺口 G-7a/G-7b 的闸门层支）
        _tb13 = float(getattr(_cfg(), "FORMULA_SELECTOR_HG13_TRACE_BAND", 1e-5) or 1e-5)
        _g13 = harden_hg13(cand, ctx, _tb13)
        if _g13 is not None:
            gates.append(_g13)
        _g14 = harden_hg14(cand, ctx, _tb13, float(getattr(
            _cfg(), "FORMULA_SELECTOR_HG14_ALIGN_REL_TOL", 1e-3) or 1e-3),
            float(getattr(_cfg(), "FORMULA_SELECTOR_HG14_ALIGN_ABS_FLOOR", 1e-12) or 1e-12))
        if _g14 is not None:
            gates.append(_g14)

    outcomes = [g["outcome"] for g in gates]
    if "block" in outcomes:
        gate_state = "不通过"
    elif "gap" in outcomes:
        gate_state = "无判别力"
    else:
        gate_state = "通过"
    # 旁证类候选（evidence_only）：其数值可算且已复现，但对目标命题不具判别力，
    # 不得作为「存活/入选」候选计入目标级判定（避免旁证被误读为硬点已解）。
    if cand.get("evidence_only") and gate_state == "通过":
        gate_state = "无判别力"
        gates.append({"gid": "HG-5", "outcome": "gap",
                      "note": "证据旁证类：非判别性候选，仅作支撑，不参与入选"})

    # 打分 J = w1*R + w2*C + w3*T + w4*(-dS_c)
    w1 = float(getattr(_cfg(), "FORMULA_SELECTOR_W1_RESIDUAL", 1.0) or 1.0)
    w2 = float(getattr(_cfg(), "FORMULA_SELECTOR_W2_COMPLETENESS", 1.0) or 1.0)
    w3 = float(getattr(_cfg(), "FORMULA_SELECTOR_W3_DECIDABILITY", 1.0) or 1.0)
    w4 = float(getattr(_cfg(), "FORMULA_SELECTOR_W4_NEG_DSC", 0.5) or 0.5)
    if resid is not None and _num(resid):
        R = 1.0 if float(resid) <= TOL_IDENTITY else max(0.0, 1.0 - math.log10(float(resid) / TOL_IDENTITY) / 16.0)
    else:
        R = 0.0
    needs = cand.get("needs", [])
    C = (len(needs) - len(missing)) / float(len(needs)) if needs else 1.0
    T = 1.0 if cand.get("verifiable") else (0.5 if resid is not None else 0.0)
    dsc = scx.get("dsc")
    neg_dsc = max(0.0, -float(dsc)) if _num(dsc) else 0.0
    # ── J 权重校准（第13轮 · 候选口径 N-11）：标度接近度软项 w5·G ──────────
    # 动机：B_A4 nat 轨 A-1/A-2/A-3 在 (R,C,T,neg_dsc) 上严格并列 ⇒ J 一律 2.1818，
    #       等价类不可分（round7 selected_by_sc 已留痕）。几何软项
    #       G = 1/(1+|log10(cand_scale/target_scale)|) ∈ (0,1]，标度越贴近目标口径 G 越大。
    # 作用域：仅在加固开关开启且 ctx 同时给出 cand_scale/target_scale 时激活，
    #       否则 G 缺省不参与 ⇒ 关闭态与未给标度的历史候选逐位不变。
    w5 = float(getattr(_cfg(), "FORMULA_SELECTOR_W5_SCALE_PROXIMITY", 1.0) or 0.0)
    G = None
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_HARDENING", False)):
        _cs, _ts = ctx.get("cand_scale"), ctx.get("target_scale")
        if (isinstance(_cs, (int, float)) and isinstance(_ts, (int, float))
                and not isinstance(_cs, bool) and not isinstance(_ts, bool)
                and float(_cs) > 0 and float(_ts) > 0):
            G = 1.0 / (1.0 + abs(math.log10(float(_cs) / float(_ts))))
    J = w1 * R + w2 * C + w3 * T + w4 * neg_dsc + (w5 * G if G is not None else 0.0)

    return {
        "cid": cand["cid"], "klass": cand["klass"], "name": cand["name"],
        "gate_state": gate_state, "gates": gates,
        "scores": {"R": round(R, 6), "C": round(C, 6), "T": round(T, 6),
                   "neg_dsc": round(neg_dsc, 6),
                   "G_scale_proximity": (round(G, 6) if G is not None else None),
                   "J": round(J, 6),
                   "weights": {"w1": w1, "w2": w2, "w3": w3, "w4": w4, "w5": w5}},
        "note": cand.get("note", ""),
    }


def _rank(evals: List[Dict[str, Any]], scx: Dict[str, Any]) -> Dict[str, Any]:
    """存活候选（闸门全通过）按 J 排序；等价类（|ΔJ|<1e-12）内按 |dS_c| 择优。"""
    alive = [e for e in evals if e["gate_state"] == "通过"]
    alive.sort(key=lambda e: e["scores"]["J"], reverse=True)
    eqclass: List[str] = []
    if alive:
        top = alive[0]["scores"]["J"]
        eqclass = [e["cid"] for e in alive if abs(e["scores"]["J"] - top) < 1e-12]
    tie_note = None
    if len(eqclass) > 1:
        tie_note = ("等价类 " + ",".join(eqclass) +
                    " 的 J 差 <1e-12；S_c 项为全局项（各候选同值），"
                    "等价类内不改变排序，故按 |dS_c| 择优后仍需人工确认")
    return {"alive": [e["cid"] for e in alive], "ranked": alive,
            "selected": alive[0]["cid"] if alive else None,
            "equivalence_class": eqclass, "tie_note": tie_note}


# ─────────────────────────────────────────────────────────────────────────────
# 硬点数值探针（只读、纯计算）
# ─────────────────────────────────────────────────────────────────────────────
def probe_s3_k4a(r_au: float = 1.0, lam: float = LAMBDA_GRAV_DEFAULT) -> Dict[str, Any]:
    r = float(r_au) * AU_M
    lam = float(lam)
    k_s3 = r / (4.0 * math.pi * lam ** 2)          # [L⁻¹]
    k_bridge_doc = 1.0 / (4.0 * math.pi)           # 文档口径 K-4a：无量纲
    k_bridge_code = 1.0 / (4.0 * math.pi * lam)    # 工程口径 K_BRIDGE_REDUCTION：k_bridge(λ) → [L⁻¹]
    ratio_doc = k_s3 / k_bridge_doc
    ratio_code = k_s3 / k_bridge_code
    return {
        "r_m": r, "lam_m": lam,
        "kappa_S3": k_s3,
        "kappa_bridge_doc_1over4pi": k_bridge_doc,
        "kappa_bridge_code_1over4pilam": k_bridge_code,
        "ratio_vs_doc": ratio_doc,
        "ratio_vs_doc_orders": math.log10(ratio_doc),
        "ratio_vs_code": ratio_code,
        "ratio_vs_code_orders": math.log10(ratio_code),
        "dim_S3": _dim_str((-1, 0, 0)),
        "dim_bridge_doc": _dim_str((0, 0, 0)),
        "dim_bridge_code": _dim_str((-1, 0, 0)),
        "dim_clash_doc_convention": True,
        "dim_clash_code_convention": False,
        "r_dependence_clash": True,
        "finding": (
            "文档口径（κ_bridge=1/4π）下量纲冲突成立、比值 ≈1.5e-29（29 阶）；"
            "工程口径（K_BRIDGE_REDUCTION=1/(4πλ)）下两侧同量纲 [L⁻¹]，比值 ≈1.5e-9（9 阶）。"
            "即「量纲不可调和」是口径依赖的表述，而「r 依赖性冲突（显含 r vs 常数）」在两种口径下均成立，"
            "为真正的结构性冲突。"
        ),
        "source": SOURCES["tension"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# S3_K4a 主张改写 v2（第 24 轮落地）：c-指认常数比 c = λ/r = 6.6846e8
#   v1 原主张：K-4a 主张 κ 为两侧同一个常数；S3 主张 κ 显含 r ⇒「不可调和」的结构性冲突
#   v2 改写：把「κ_cand 恒为常数」转写为「指认常数比」c 的读数问题：
#       κ_cand(r) = c · κ_S3(r)，要求 κ_cand ≡ κ_bridge（r-无关）
#       ⇒ 求解 c = κ_bridge / κ_S3(r) = λ/r（无量纲，因 λ 与 r 同为长度）
#     即：c 必须显含 r（c ∝ 1/r）才能维持 κ_cand 恒定 —— 冲突从 κ 迁移到 c 本身。
#   两个读法互斥地牺牲一侧要求：
#     读法A（冻结读数 c ≡ λ/r₀）：c 固定，则 κ_cand(r) = κ_bridge·(r/r₀) 偏离 ∝ r（冥王星 3848%）
#     读法B（随动指认比 c(r) ≡ λ/r）：κ_cand ≡ κ_bridge 全域残差 0.0，但 c 跨 102×，非常数
#   三态：综合判定 =「口径条件通过」（须声明 c 为随动指认比，"常数"仅指 r₀ 处读数）
# ─────────────────────────────────────────────────────────────────────────────
PLANET_R_AU = {
    "水星": 0.387, "金星": 0.723, "地球": 1.0, "火星": 1.524,
    "木星": 5.203, "土星": 9.537, "天王星": 19.191, "海王星": 30.069, "冥王星": 39.482,
}
C_SI = 299792458.0
S3_K4A_CLAIM_V2 = {
    "version": "v2-c-ident",
    "round": 24,
    "title": "S3_K4a 改写：c-指认常数比 c = λ/r = 6.6846e8",
    "claim": "存在指认常数比 c，使 κ_cand(r) = c·κ_S3(r) 与 K-4a 的 κ_bridge 恒等；"
             "该比在参考半径 r₀ = 1 AU 处取值 6.6846e8（无量纲）",
    "identity_requirement": "κ_cand ≡ κ_bridge（r-无关常数）",
    "solve": "c = κ_bridge/κ_S3(r) = λ/r ⇒ c 显含 r；「c 为常数」与「κ_cand 恒等」互斥",
    "readings": {
        "A_frozen": "冻结读数 c ≡ λ/r₀（r-无关）：κ_cand(r) = κ_bridge·(r/r₀) 偏离 ∝ r ⇒ 弃 κ_cand 恒等",
        "B_follow": "随动指认比 c(r) ≡ λ/r：κ_cand ≡ κ_bridge 全域残差 0.0 ⇒ 弃 c 常数性",
    },
}


def probe_s3_k4a_c_ident(r_au_list=None, lam: float = LAMBDA_GRAV_DEFAULT,
                         r_ref_au: float = 1.0) -> Dict[str, Any]:
    """S3_K4a 主张 v2（c-指认常数比）的实跑求解：给出结构性冲突的精确形式与三态判定。"""
    lam = float(lam)
    r_ref = float(r_ref_au) * AU_M
    k_bridge_code = 1.0 / (4.0 * math.pi * lam)      # 工程口径 κ_bridge [L⁻¹]
    k_bridge_doc = 1.0 / (4.0 * math.pi)             # 文档口径 κ_bridge [无量纲]
    k_s3 = lambda r_au: float(r_au) * AU_M / (4.0 * math.pi * lam ** 2)   # κ_S3 [L⁻¹]
    c_follow = lambda r_au: lam / (float(r_au) * AU_M)                     # c(r) = λ/r [无量纲]
    c_ref = c_follow(r_ref_au)                        # 参考半径处读数（λ/r₀）
    rs = dict(r_au_list or PLANET_R_AU)
    rows = []
    for nm, r_au in rs.items():
        kc = k_s3(r_au)
        c_f = c_follow(r_au)
        k_cand_A = c_ref * kc                          # 读法A：冻结读数
        k_cand_B = c_f * kc                            # 读法B：随动指认比
        rows.append({
            "name": nm, "r_au": float(r_au),
            "c_follow_value": c_f,
            "cand_kappa_reading_A_frozen": k_cand_A,
            "residual_A_frozen_rel": abs(k_cand_A - k_bridge_code) / k_bridge_code,
            "cand_kappa_reading_B_follow": k_cand_B,
            "residual_B_follow_rel": abs(k_cand_B - k_bridge_code) / k_bridge_code,
        })
    res_A = [r["residual_A_frozen_rel"] for r in rows]
    res_B = [r["residual_B_follow_rel"] for r in rows]
    cs = [r["c_follow_value"] for r in rows]
    base = next((r for r in rows if abs(r["r_au"] - float(r_ref_au)) < 1e-12), None)
    gates = [
        {"gid": "HG-1", "name": "量纲可得性", "state": "pass",
         "detail": "工程口径下 κ_S3 与 κ_bridge 同为 [L⁻¹]；c = λ/r 为长度比 ⇒ 无量纲"},
        {"gid": "HG-2", "name": "标度一致（幂次签名）", "state": "pass",
         "detail": "κ_cand = c·κ_S3；c ∝ r⁻¹ 时 r-幂次 -2+1+1 = 0，与 κ_bridge（r⁰）一致"},
        {"gid": "HG-3", "name": "口径冻结（禁翻转）", "state": "conditional_pass",
         "detail": "需声明 c 为随动指认比 c(r) = λ/r；『常数』仅指 r₀ = %g AU 处读数" % r_ref_au},
        {"gid": "HG-4", "name": "残差可判（≤ TOL_IDENTITY = %g）" % TOL_IDENTITY,
         "state": "pass" if max(res_B) <= TOL_IDENTITY else "fail",
         "detail": "读法B 全域最大残差 = %.17g；读法A 最大残差 = %.6g（在 r = %.3f AU）"
                   % (max(res_B), max(res_A), max(rows, key=lambda r: r["residual_A_frozen_rel"])["r_au"])},
    ]
    verdict = ("口径条件通过" if (max(res_B) <= TOL_IDENTITY and len(cs) >= 2
                                and max(cs) / min(cs) > 1.0 + 1e-12) else "不通过")
    return {
        "claim": S3_K4A_CLAIM_V2,
        "inputs": {"lam_m": lam, "r_ref_au": r_ref_au, "r_ref_m": r_ref,
                   "c_si_m_s": C_SI, "n_r_points": len(rows)},
        "c_ref_value": c_ref,
        "c_ref_expected_6p6846e8": 6.6846e8,
        "c_ref_over_c_si": c_ref / C_SI,
        "c_ref_excess_pct": (c_ref / C_SI - 1.0) * 100.0,
        "kappa_S3_at_r_ref": k_s3(r_ref_au),
        "kappa_bridge_code": k_bridge_code,
        "kappa_bridge_doc": k_bridge_doc,
        "residual_reading_A_frozen": {"max": max(res_A),
                                      "at_r_au": max(rows, key=lambda r: r["residual_A_frozen_rel"])["r_au"],
                                      "at_r_ref": base["residual_A_frozen_rel"] if base else None},
        "residual_reading_B_follow": {"max": max(res_B), "min": min(res_B)},
        "c_follow_range": {"min": min(cs), "max": max(cs), "span_x": max(cs) / min(cs),
                           "at_min_r_au": min(rows, key=lambda r: r["r_au"])["r_au"],
                           "at_max_r_au": max(rows, key=lambda r: r["r_au"])["r_au"]},
        "per_r_table": rows,
        "gates": gates,
        "verdict_three_state": verdict,
        "verdict_three_state_note": "本字段为分析层判定（仅含 HG-1..HG-4）；不含 HG-8/HG-10 外部指称同族闸门。"
                                   "开态（ARCHA）下随动读法被 HG-8 判同族 ⇒ 目标级改判为不通过。",
        "structural_conflict_form": "κ_cand 恒定 ⟺ c ∝ 1/r：两要求不可同时满足；"
                                    "改写后冲突不再是「不可调和」，而是「口径二选一」",
        "free_scale_registration": {
            "id": "N-14", "name": "指认标度 T_ref",
            "value": c_ref / C_SI, "unit_note": "若要由读数 6.6846e8 指认光速 c_SI，需标度因子 2.2297（无量纲）",
            "status": "未物理化（无已登记来源）"},
        "source": SOURCES["tension"],
        "finding": (
            "改写后结构冲突获得精确形式：c = λ/r 是无量纲比，要求 κ_cand ≡ κ_bridge 时 c 必须随动（c ∝ 1/r，"
            "行星轨域跨 %.1f×）；若把 c 当固定读数（λ/r₀ = %.6e），则 κ_cand 偏离 ∝ r，冥王星处 %.2f%%。"
            "读法B（随动）全域残差 0.0 精确成立 ⇒ 目标级判定 = 口径条件通过；"
            "读法A（固定读数）不通过。原「不可调和结构性冲突」不再成立，"
            "但代价是 c 不构成 r-无关常数（须登记为口径）。" % (
                max(cs) / min(cs), c_ref, max(res_A) * 100.0)),
    }


def _upload_s3_k4a_criterion(tg: Dict[str, Any], evals,
                             probe_c: Dict[str, Any]) -> Dict[str, Any]:
    """S3_K4a-1（R65 落码，默认关）：目标级判据上传。

    缺口（R56-P1 实测）：目标级三态仅读 v1 主张 tg["claim"]["kind"]=="incompatible"，
    v2 c-指认主张、探针层读数（probe_s3_k4a_c_ident）与候选层残差均未上传 ⇒ 探针层被
    篡改（恶意注入）时目标级 state 不变（仍「通过」），候选层阻断与否也不是上传判据。

    上传判据（按序短路，任一不成立即不得判「通过」）：
      C1 判据可得性：探针输出可解析（否则「无判别力」）；
      C2 探针自洽性：读法B 全域最大残差 ≤ TOL_IDENTITY（否则「不通过」）；
      C3 候选层存活性：存在可通过硬闸门的候选（否则「不通过」）；
      C4 c 常数性：c(r) 跨程 span_x ≤ 1+1e-12（否则「口径条件通过」——c 非常数）。
    边界：本函数只做判据联通，不产生物理裁定，not_closed 恒为 True。
    """
    evs = list(evals or [])
    alive = [e.get("cid") for e in evs if e.get("gate_state") == "通过"]
    ok_probe = isinstance(probe_c, dict)
    resB = span = pverdict = None
    if ok_probe:
        try:
            resB = float(probe_c["residual_reading_B_follow"]["max"])
            span = float(probe_c["c_follow_range"]["span_x"])
            pverdict = probe_c.get("verdict_three_state")
        except Exception:
            ok_probe, resB, span = False, None, None
    crit: Dict[str, Any] = {
        "id": "S3_K4a-1",
        "uploaded": True,
        "uploaded_by": "R65_落码（FORMULA_SELECTOR_TARGET_CRITERION_UPLOAD）",
        "claim": {"version": S3_K4A_CLAIM_V2["version"], "kind": "c-ident-ratio",
                  "title": S3_K4A_CLAIM_V2["title"]},
        "probe_layer": {"probe": "probe_s3_k4a_c_ident", "available": bool(ok_probe),
                        "residual_reading_B_max": resB, "c_follow_span_x": span,
                        "probe_verdict": pverdict, "tol_identity": TOL_IDENTITY},
        "candidate_layer": {"n_candidates": len(evs), "alive": alive,
                            "any_alive": bool(alive),
                            "all_blocked": bool(evs) and not alive,
                            "residuals": [{"cid": e.get("cid"),
                                           "gate_state": e.get("gate_state"),
                                           "residual": e.get("residual")} for e in evs]},
        "criteria": [],
        "not_closed": True,
        "note": "目标级判据上传（S3_K4a-1）：探针层与候选层同时接入三态；上传不等于闭合。",
    }
    if not ok_probe:
        state = "无判别力"
        verdict = "判据上传失败：c-指认探针输出不可解析（C1 不可得）⇒ 目标级无判别力"
        crit["criteria"].append({"cid_label": "C1", "name": "判据可得性", "ok": False})
    else:
        c2 = bool(resB is not None and resB <= float(TOL_IDENTITY))
        c3 = bool(alive)
        c4 = bool(span is not None and span <= 1.0 + 1e-12)
        crit["criteria"] = [
            {"cid_label": "C1", "name": "判据可得性", "ok": True, "residual_B_max": resB},
            {"cid_label": "C2", "name": "探针自洽性（读法B 全域残差 ≤ TOL_IDENTITY）",
             "ok": c2, "tol_identity": TOL_IDENTITY},
            {"cid_label": "C3", "name": "候选层存活性（存在可通过硬闸门候选）",
             "ok": c3, "alive": alive},
            {"cid_label": "C4", "name": "c 常数性（span_x ≤ 1+1e-12）", "ok": c4, "span_x": span},
        ]
        if not c2:
            state = "不通过"
            verdict = ("探针层不自洽：κ_cand 恒等最大残差 %.3e > TOL_IDENTITY=%g ⇒ 上传判据否决（C2）"
                       % (resB if resB is not None else float("nan"), TOL_IDENTITY))
        elif not c3:
            state = "不通过"
            verdict = "候选层无存活候选（全部被硬闸门阻断）⇒ 上传判据否决（C3）"
        elif not c4:
            state = "口径条件通过"
            verdict = ("c 非常数（c(r) 跨程 span=%.6g× > 1）⇒ 须声明 c 为随动指认比；"
                       "目标级不得表述为「通过」（C4）" % (span if span is not None else -1.0))
        else:
            state = "通过"
            verdict = "探针层 + 候选层 + c 常数性三项上传判据同时成立（C2/C3/C4）"
    crit["c_is_constant"] = bool(ok_probe and span is not None and span <= 1.0 + 1e-12)
    crit["state"] = state
    crit["verdict"] = verdict
    return crit


def probe_b_a4(lam: float = LAMBDA_GRAV_DEFAULT) -> Dict[str, Any]:
    cand_a = float(getattr(_cfg(), "K_INFO_DEFAULT", 1.0) or 1.0)
    cand_b = 1.0 / float(lam)
    return {
        "candidate_a_k": {"value": cand_a, "dim": _dim_str((0, 0, 0))},
        "candidate_b_1overlam": {"value": cand_b, "dim": _dim_str((-1, 0, 0))},
        "alpha_info_dim": "未定义（N4/N7 登记）",
        "alpha_WGE_referent": "四侧 0 命中（理论文本 / 理论代码 / 工程代码 / 历史档）",
        "C1_dimension_consistency": "不可判（左侧量纲未定义，右侧无指称对象）",
        "C2_value_range_intersection": "不可判",
        "C3_coupling_structure": "不可判",
        "controlled_only": True,
        "source": SOURCES["alpha"],
    }


def probe_c5_v4a2(min_span: float = 1e-4) -> Dict[str, Any]:
    a = BETA_B_SIX_POINT["alpha"]
    b = BETA_B_SIX_POINT["beta_b"]
    R = float(BETA_B_SIX_POINT["R"])
    mono = all(b[i] < b[i + 1] for i in range(len(b) - 1))
    lower = [4.0 * x * x / R for x in a]
    nec_ok = all(b[i] > lower[i] for i in range(len(b)))
    tightest = min(range(len(a)), key=lambda i: b[i] - lower[i])
    cross_lin = None
    for i in range(len(a) - 1):
        if (b[i] - 1.0) * (b[i + 1] - 1.0) <= 0:
            t = (1.0 - b[i]) / (b[i + 1] - b[i])
            cross_lin = a[i] + t * (a[i + 1] - a[i])
            break
    cross_log = None
    for i in range(len(a) - 1):
        l0, l1 = math.log10(b[i]), math.log10(b[i + 1])
        if (l0) * (l1) <= 0 and b[i] > 0 and b[i + 1] > 0:
            t = (0.0 - l0) / (l1 - l0)
            cross_log = a[i] + t * (a[i + 1] - a[i])
            break
    return {
        "six_point_alpha": a, "six_point_beta_b": b,
        "strictly_monotonic_increasing": mono,
        "necessary_condition_ok": nec_ok,
        "tightest_point": {"alpha": a[tightest], "beta_b": b[tightest], "lower_bound": lower[tightest]},
        "cross_point_betaB_eq_1_linear": cross_lin,
        "cross_point_betaB_eq_1_log": cross_log,
        "m1_y_implemented": False,
        "pi_c_quadratic_block_property": "未证",
        "source": SOURCES["six_point"] + "；" + SOURCES["m1"],
        "usable_as_evidence_only": True,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 四层算法主入口
# ─────────────────────────────────────────────────────────────────────────────
def run_selection(target: str) -> Dict[str, Any]:
    tg = _targets().get(target)
    if tg is None:
        return {"error": "unknown target: " + str(target),
                "available": sorted(_targets().keys())}
    scx = sc_context()
    avail: List[str] = []
    for c in tg["candidates"]:
        for o in c.get("needs", []):
            if o not in avail:
                pass
    # 可用对象集合：仅登记「本批次已确认可得」的对象；其余视为缺位（对应 HG-0）
    confirmed = {
        "κ_S3 公式": True, "κ_bridge 口径": True, "∂/∂r κ_S3": True,
        "理论文本": True, "理论代码": True, "工程代码": True, "历史档": True,
    }
    ctx = {"sc_ctx": scx, "target_dim": None, "target_power": None}
    # 目标量纲/幂次：S3_K4a 侧可得（κ_S3 的 L⁻¹ 与 r 幂次 -2），其余两侧未定义
    if target == "S3_K4a":
        ctx["target_dim"] = (-1.0, 0.0, 0.0)
        ctx["target_power"] = -2.0
    confirmed_objects = set(confirmed.keys())
    ctx["available_objects"] = confirmed_objects
    # ── 第16轮（候选口径 N-13）：加固开关内的扩展与口径显式化 ────────────────
    #   默认关 ⇒ 本节不生效（不设 require_dim_semantics、不做双轨拆分），行为逐位不变。
    hardening = bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_HARDENING", False))
    dual_track = False
    if hardening:
        # HG-9：B_A4 的量纲口径须由调用方显式声明才可判（禁止静默取轨）
        if target == "B_A4_alpha":
            ctx["require_dim_semantics"] = True
        # 双轨拆分：仅当登记表中出现 nat 轨扩展候选时启用
        dual_track = any(c.get("track") == "nat_reduction" for c in tg["candidates"])
    evals = [evaluate_candidate(c, _cand_ctx(c, ctx, target)) for c in tg["candidates"]]
    ext_cids = [c["cid"] for c in tg["candidates"] if c.get(GATE_EXT_FLAG)]
    for _c, _e in zip(tg["candidates"], evals):
        if _c.get(GATE_EXT_FLAG):           # 仅扩展候选留痕（关闭态输出逐位不变）
            _e["gate_ext"] = True
            _e["track"] = _c.get("track")

    # 目标级三态判定（口径敏感的硬点须双轨显式化，禁止静默取轨）
    def _tristate(evs: List[Dict[str, Any]]):
        rk = _rank(evs, scx)
        if rk["selected"] is not None:
            if tg["claim"]["kind"] == "incompatible":
                return rk, "不通过", "结构性冲突：目标主张（两侧同一常数）不成立（不可调和）"
            return rk, "通过", "存在可通过硬闸门的候选"
        blocked = [e for e in evs if e["gate_state"] == "不通过"]
        if blocked and all(e["gate_state"] == "不通过" for e in evs):
            return rk, "不通过", "全部候选被硬闸门阻断"
        return rk, "无判别力", "无候选可通过硬闸门（依赖对象/量纲/定义缺位）"

    track_states: Dict[str, str] = {}
    cross_track: Optional[Dict[str, Any]] = None
    sel_raw: Optional[str] = None
    sel_nat: Optional[str] = None
    if dual_track:
        raw_evals = [e for e in evals if e.get("track") != "nat_reduction"]
        nat_evals = [e for e in evals if e.get("track") == "nat_reduction"]
        rk_raw, st_raw, _vd_raw = _tristate(raw_evals)
        rk_nat, st_nat, vd_nat = _tristate(nat_evals)
        sel_raw, sel_nat = rk_raw["selected"], rk_nat["selected"]
        ranked = _rank(evals, scx)
        from .formula_selector_gate_hardening import cross_track_consistency
        cross_track = cross_track_consistency({"raw_LMT": st_raw, "nat_reduction": st_nat})
        track_states = dict(cross_track["tracks"])
        if cross_track["consistent"]:
            state, verdict = st_nat, vd_nat
        else:
            state = cross_track["label"]
            verdict = (cross_track["label"] + "：raw_LMT 轨=" + st_raw +
                       "（量纲口径未声明，HG-9 判 gap）；nat_reduction 轨=" + st_nat +
                       "（口径显式声明，结论可审计）。双轨不一致 ⇒ 目标级只能给条件性结论，"
                       "禁止静默取轨、禁止表述为「通过」。")
    else:
        ranked, state, verdict = _tristate(evals)

    out: Dict[str, Any] = {
        "layer1_substeps": SUBSTEP_SCHEMA,
        "layer2_candidates": [{"cid": c["cid"], "klass": c["klass"],
                               "class_name": CANDIDATE_CLASSES[c["klass"]]["name"],
                               "name": c["name"], "dim": _dim_str(c.get("dim")),
                               "power": c.get("power"), "verifiable": c.get("verifiable"),
                               "needs": c.get("needs", [])} for c in tg["candidates"]],
        "layer3_scoring": {"formula": "J = w1*R + w2*C + w3*T + w4*(-dS_c)",
                           "weights": {"w1": getattr(_cfg(), "FORMULA_SELECTOR_W1_RESIDUAL", 1.0),
                                       "w2": getattr(_cfg(), "FORMULA_SELECTOR_W2_COMPLETENESS", 1.0),
                                       "w3": getattr(_cfg(), "FORMULA_SELECTOR_W3_DECIDABILITY", 1.0),
                                       "w4": getattr(_cfg(), "FORMULA_SELECTOR_W4_NEG_DSC", 0.5)}},
        "layer4_algorithm": {"hard_gates_first": True,
                             "gate_order": [g["gid"] for g in HARD_GATES],
                             "sc_annealing": scx,
                             "equivalence_class": ranked["equivalence_class"],
                             "tie_note": ranked["tie_note"],
                             "selected": ranked["selected"],
                             "alive": ranked["alive"]},
        "target": target, "title": tg["title"], "claim": tg["claim"],
        "evaluations": evals,
        "state": state, "verdict": verdict,
        "frozen_calibers_in_force": FROZEN_CALIBERS,
    }
    # ── 第16轮：开关内扩展的留痕（默认关时 out 不含任何新增键）───────────────
    if ext_cids:
        out["gate_extension"] = {
            "enabled_by": "FORMULA_SELECTOR_GATE_HARDENING=True",
            "added_by": "ARCHA_ROUND16（候选口径 N-13）",
            "added_cids": ext_cids,
            "boundary": "扩展候选属候选口径层判定；不得升格为理论命题裁定",
        }
    if dual_track:
        out["state_by_track"] = track_states
        out["cross_track_consistency"] = cross_track
        out["selected_by_track"] = {"raw_LMT": sel_raw, "nat_reduction": sel_nat}
        out["track_policy"] = ("双轨显式化：目标级 state 取 cross_track 标签，"
                               "禁止静默取轨（任一单轨结果不得单独表述为目标级结论）")
        out["layer4_algorithm"]["selected_track"] = "nat_reduction（仅标注，不作目标级结论）"
    if target == "S3_K4a":
        out["numeric_probe"] = probe_s3_k4a()
        out["conditions_retained"] = ["T-1", "T-2", "T-3"]
        out["resolution_status"] = "未解（保留条件 T-1～T-3 继续生效；禁止表述为已解决）"
        # ── S3_K4a-1（R65 落码，默认关）：目标级判据上传 ──────────────────
        #   缺口（R56-P1 实测）：目标级 state 仅读 v1 主张 kind=="incompatible"，
        #   v2 c-指认主张 / 探针层读数 / 候选层残差均未上传。
        #   关闭态（默认）本节不生效，out 逐位不变；上传不等于闭合。
        if bool(getattr(_cfg(), "FORMULA_SELECTOR_TARGET_CRITERION_UPLOAD", False)):
            _pc = probe_s3_k4a_c_ident()
            _crit = _upload_s3_k4a_criterion(tg, out.get("evaluations"), _pc)
            out["target_level_claim"] = _crit.pop("claim")
            out["target_level_criterion"] = _crit
            out["state_before_upload"] = out["state"]
            out["verdict_before_upload"] = out["verdict"]
            out["state"] = _crit["state"]
            out["verdict"] = _crit["verdict"]
            out["state_source"] = "S3_K4a-1 目标级判据上传（探针层 + 候选层）"
            out["not_closed"] = True
    elif target == "B_A4_alpha":
        out["numeric_probe"] = probe_b_a4()
        out["controlled_only"] = True
        out["blocking"] = "P-7（α_WGE 指代裁定）/ P4 呈裁未送达 ⇒ 只作受控试算，禁宣称"
        out["proposition_state"] = "不通过（右侧指称对象不存在，命题不可执行）"
        if ext_cids:
            out["proposition_state_note"] = (
                "第16轮扩展候选以 provides 自陈指称/量纲 ⇒ 不改写命题执行性；"
                "α_WGE / α_info 的独立指称仍为四侧 0 命中（未升格）")
            out["candidate_caliber_only"] = True
    elif target == "C5_V4A2_M1_PiC":
        out["numeric_probe"] = probe_c5_v4a2()
        out["upstream_blocking"] = "M₁(y) 数学定义未落地 / Π_𝒞 二次量保块性未证"
        out["evidence_only"] = True
        if ext_cids:
            out["candidate_caliber_only"] = True
            out["candidate_caliber_note"] = (
                "N-9/N-10 为候选定义（candidate-only，定义版本未裁定）"
                " ⇒ 目标级「通过」属候选口径层，非理论命题裁定")
    # ── P-2（R69 落码，默认关）：读法B 口径登记「消费方接线」（纯注解）───────
    #   缺口（上一轮 R68，文件名标签 R59 遗留）：注册表 formula_selector_caliber_registry 虽已落码，却
    #   **零消费方**（无任何模块 import 它）⇒ 登记内容对工具链不可见。
    #   本节只把登记内容**只读附在输出旁**：
    #     * 不改动任何判定字段（state / verdict / selected / alive / evaluations 逐位不变）；
    #     * 关闭态（默认）本节不生效 ⇒ out 与 R59 起点逐位一致；
    #     * 注册表被删除 / 导入失败 ⇒ 静默降级为空注解（不抛错、不影响判定）。
    #   边界：注解属候选口径层登记，禁止升格为目标级裁定（架构 A 目标级恒为「未打通」）。
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_CALIBER_REGISTRY_ENABLED", False)):
        try:
            from . import formula_selector_caliber_registry as _calreg
            _cal_ann = _calreg.annotation(target)
        except Exception:  # noqa: BLE001
            _cal_ann = None
        if _cal_ann:
            out["caliber_registry_annotation"] = _cal_ann
            out["caliber_registry_annotation_scope"] = (
                "候选口径层（纯注解；state / verdict / selected / alive / evaluations 未改动）")
            out["caliber_registry_annotation_note"] = (
                "P-2 消费方接线（R69）：登记可读 ≠ 登记已生效于选型判定；"
                "引用 D-1「读数口径 := 读法B」时必须同时引用 D-2「显式放弃 C4-c 常数」")
    # ── R70（H2）：开关互斥约束标注（默认关，源自 K-R69-1）────────────────
    #   准入条 2：落码任何「GATE_HARDENING × HG6_V2 并联」配置前须先做非可加回归。
    #   本块只做**只读标注**：新增键 gate_switch_mutex；判定字段逐位不变。
    #   关闭态（默认）不产生该键 ⇒ out 与 R69 起点逐位一致。
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_SWITCH_MUTEX_ENABLED", False)):
        _mh = bool(getattr(_cfg(), "FORMULA_SELECTOR_GATE_HARDENING", False))
        _mv = bool(getattr(_cfg(), "FORMULA_SELECTOR_HG6_V2_ENABLED", False))
        out["gate_switch_mutex"] = {
            "mutex_enabled": True, "hardening": _mh, "hg6_v2": _mv,
            "violation": bool(_mh and _mv),
            "policy": ("互斥：两加固轨非可加（K-R69-1）——并联时全部候选一律判「不通过」，"
                       "判别力被抹平；禁止以并联方式声称判别力提升"),
            "read_only": True,
        }
        if _mh and _mv:
            out["gate_switch_mutex"]["advice"] = "须改为串行择优（单轨跑后人工合并），不得并联"
    # ── R70（H1）：P-2 只读消费端（默认关；消费 ≠ 升格，命中准入条 1）────────
    #   关闭态（默认）本节不生效 ⇒ out 逐位不变；注册表缺失/导入失败 ⇒ 静默降级。
    if bool(getattr(_cfg(), "FORMULA_SELECTOR_CALIBER_CONSUMER_ENABLED", False)):
        try:
            from . import formula_selector_caliber_registry as _calreg_c
            _cv = _calreg_c.consumer_view(target, out)
        except Exception:  # noqa: BLE001
            _cv = None
        if _cv:
            out["caliber_consumer_view"] = _cv
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 工具外壳
# ─────────────────────────────────────────────────────────────────────────────
class FormulaSelectorTool(BaseTool):
    name = "formula_selector"
    description = (
        "意识熵驱动的规律式选型器（纯本地、只读、零写入）。"
        "action=status 看开关与 S_c 退火上下文；catalog 看四层结构与五类候选；"
        "select 对单个硬点跑四层选型；hardpoints 对 S3_K4a / B_A4_alpha / C5_V4A2_M1_PiC "
        "三个硬点批量给出三态判定与实跑数值。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "catalog", "select", "hardpoints"],
                "description": "要执行的动作，默认 status（只读）",
            },
            "target": {
                "type": "string",
                "enum": ["S3_K4a", "B_A4_alpha", "C5_V4A2_M1_PiC"],
                "description": "select 的目标硬点，默认 S3_K4a",
            },
            "r_au": {"type": "number", "description": "探针 r（天文单位），默认 1.0"},
            "lam": {"type": "number", "description": "λ_grav（米），默认 1e20"},
        },
        "required": [],
    }

    def run(self, action: str = "status", target: str = "S3_K4a",
            r_au: float = 1.0, lam: float = LAMBDA_GRAV_DEFAULT) -> Any:
        enabled = bool(getattr(_cfg(), "FORMULA_SELECTOR_ENABLED", False))
        act = (action or "status").strip().lower()
        base = {"tool": self.name, "action": act, "enabled": enabled,
                "zero_side_effect": True, "read_only": True}
        if not enabled and act != "catalog":
            return dict(base, status="skipped",
                        reason="FORMULA_SELECTOR_ENABLED=False（默认关：不计算、不注册、不写任何文件）")
        if act == "status":
            return dict(base, status="ok", sc_context=sc_context(),
                        classes=sorted(CANDIDATE_CLASSES.keys()),
                        targets=sorted(_targets().keys()),
                        gates=[g["gid"] for g in HARD_GATES],
                        frozen_calibers=FROZEN_CALIBERS,
                        sources=SOURCES)
        if act == "catalog":
            return dict(base, status="ok", layer1_substeps=SUBSTEP_SCHEMA,
                        layer2_classes=CANDIDATE_CLASSES, hard_gates=HARD_GATES,
                        frozen_calibers=FROZEN_CALIBERS,
                        weight_keys=["FORMULA_SELECTOR_W1_RESIDUAL",
                                     "FORMULA_SELECTOR_W2_COMPLETENESS",
                                     "FORMULA_SELECTOR_W3_DECIDABILITY",
                                     "FORMULA_SELECTOR_W4_NEG_DSC"])
        if act == "select":
            res = run_selection(target)
            if target == "S3_K4a" and isinstance(res.get("numeric_probe"), dict):
                res["numeric_probe"] = probe_s3_k4a(r_au=r_au, lam=lam)
            return dict(base, status="ok", result=res)
        if act == "hardpoints":
            return dict(base, status="ok", results={
                t: run_selection(t) for t in ("S3_K4a", "B_A4_alpha", "C5_V4A2_M1_PiC")},
                numeric={"S3_K4a": probe_s3_k4a(r_au=r_au, lam=lam),
                         "B_A4_alpha": probe_b_a4(lam=lam),
                         "C5_V4A2_M1_PiC": probe_c5_v4a2()})
        return dict(base, status="error", error="unknown action: " + str(action))


if __name__ == "__main__":
    import argparse
    import json
    ap = argparse.ArgumentParser(description="意识熵驱动规律式选型器（只读）")
    ap.add_argument("--action", default="status",
                    choices=["status", "catalog", "select", "hardpoints"])
    ap.add_argument("--target", default="S3_K4a")
    ap.add_argument("--r-au", dest="r_au", type=float, default=1.0)
    ap.add_argument("--lam", type=float, default=LAMBDA_GRAV_DEFAULT)
    a = ap.parse_args()
    _c = _cfg()
    _c.FORMULA_SELECTOR_ENABLED = True  # 仅本进程内存态开启，不落盘
    print(json.dumps(FormulaSelectorTool().run(action=a.action, target=a.target,
                                               r_au=a.r_au, lam=a.lam),
                     ensure_ascii=False, indent=2, default=str))
