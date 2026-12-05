__all__ = ["harden_hg6_prime", "harden_hg1", "harden_hg3", "harden_hg6", "harden_hg7", "harden_hg3_scoped", "harden_hg8", "harden_hg10", "harden_hg11", "harden_hg12", "harden_hg9", "cross_track_consistency", "harden_hg13", "harden_hg14"]
# -*- coding: utf-8 -*-
"""架构A · 选型器闸门加固补丁（HARDENING — 已落入项目源码，默认关闭）

来源：架构A 第2轮实跑（temp/round2_patch_raw.json）定位的两处闸门语义缺口
  G-1：HG-1 只判"量纲可得"，不判"量纲与目标一致"  → HG-1′ 补
  G-2：HG-3 口径冻结依赖候选自报 must_not_flip，漏报即例外 → HG-3′ 外部蕴含核验
另附 HG-6（数值标度闸门，第 5、6 轮试跑用，仅在 ctx 提供 cand_scale/target_scale 时追加）。

接入方式（已落地）：
  1) 由 config 大写开关 FORMULA_SELECTOR_GATE_HARDENING 控制，getattr 兜底 False；
     关闭态本模块**不被 import**（挂钩点在 if 之内），默认行为逐位不变。
  2) 挂钩点：backend/tools/formula_selector.py::evaluate_candidate，
     在 HG-3 闸门 append 之后、outcomes 汇总之前，单点插入（纯附加 +N/-0）。
     HG-6 阈值由 config.FORMULA_SELECTOR_HG6_SPAN_LOG10 控制（兜底 3.0）。

回滚：backup/FORMULA_GATE_HARDENING_20261007/{MANIFEST.json,ROLLBACK.ps1}
      before/backend/tools/formula_selector.py（sha1 873F35A99ED7540CD6ECE09C15F6F790E6280D1A）

实跑校验（第3轮固化后回归，见 temp/round3_regression.json）：
  - 320 组穷举通过数：12（默认关）→ 3（仅 HG-1′）→ 2（HG-1′+HG-3′）
  - 漏报探针 P-1b（κ_bridge ≡ κ_S3 且 must_not_flip=⌀）：通过 → 不通过
  - 三硬点目标级判定不受影响：S3_K4a=不通过 / B_A4_alpha=无判别力 / C5_V4A2_M1_PiC=无判别力
"""

GATE_HARDENING_VERSION = "0.8.0-landed"

# HG-3′ 外部蕴含规则：零残差 + 量纲与幂次均与目标一致 ⇒ 数值恒等 ⇒ 必然合并两侧取值
IMPLIED_FROZEN_BY_IDENTITY = ("T-1", "R-6")

# HG-6 默认标度跨档阈值（log10 倍数）
DEFAULT_SCALE_SPAN_LOG10_BLOCK = 3.0

# ── G-11′ / G-8′（R50 新增，默认关）────────────────────────────────────────
HG6_CRITICAL_SPAN_LOG10 = 2.0086881791550764   # R49 定位临界值：|log10 R| 全幅跨档读数（等号即 pass）
HG6_SPAN_LOG10_THRESHOLD_V2 = 2.0086881        # 补丁默认阈值：严格小于临界值（差 -7.915507627132001e-08）
HG6_SPAN_DEF_LOCKED = "log10_ratio"            # span 定义锁定：线性相对型 rel_ratio 与 log10 型不可互换
HG6_REQUIRE_EXPLICIT = True                    # 强制显式传 cand_scale/target_scale（缺省 ⇒ fail-closed block）


def harden_hg6_prime(cand, ctx, span_log10_threshold=HG6_SPAN_LOG10_THRESHOLD_V2):
    """G-11′ + G-8′：数值标度跨档闸门（严格不等式 + 定义锁定 + 缺省 fail-closed）。"""
    import math
    if ctx.get("span_def") != HG6_SPAN_DEF_LOCKED:
        return {"gid": "HG-6′", "outcome": "block", "reason": "G-8′:span 定义未锁定/未显式提供"}
    a, b = ctx.get("cand_scale"), ctx.get("target_scale")
    if not (isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > 0 and b > 0):
        return {"gid": "HG-6′", "outcome": "block", "reason": "G-11′:标度未显式提供（禁止缺省静默）"}
    if not ctx.get("hg6_full_field_set_explicit"):
        return {"gid": "HG-6′", "outcome": "block", "reason": "G-8′:字段填充不全"}
    span = abs(math.log10(float(a) / float(b)))
    return {"gid": "HG-6′", "outcome": "block" if span > span_log10_threshold else "pass",
            "span_log10": round(span, 6), "threshold": span_log10_threshold,
            "span_def": HG6_SPAN_DEF_LOCKED, "strict_ineq": True}

# HG-7 形式蕴含闸门（候选口径 N-6，第4轮实跑发现缺口 G-3 后补，第7轮复合试跑通过）
# 冻结口径对象：与下列对象形式同源的候选（候选自陈 form_bridge_of）一律 block，
# 与残差大小无关（HG-3′ 只能捕获残差恒 0 的蕴含，非零残差的同源指认可规避）。
FORM_BRIDGE_FROZEN_OBJECTS = ("κ_S3", "κ_bridge")


def _dim_match(cand_dim, target_dim):
    if cand_dim is None or target_dim is None:
        return False
    try:
        return len(cand_dim) == len(target_dim) and all(
            abs(float(a) - float(b)) < 1e-9 for a, b in zip(cand_dim, target_dim))
    except Exception:
        return False


def harden_hg1(cand, ctx, gate_out):
    """HG-1′：把"量纲可得"与"量纲与目标一致"分离；不一致直接 block（原实现为 pass）。"""
    if gate_out.get("outcome") != "pass":
        return gate_out
    if not _dim_match(cand.get("dim"), ctx.get("target_dim")):
        return {"gid": "HG-1", "outcome": "block",
                "note": "HG-1′：量纲与目标不一致（原实现仅判可得）",
                "cand_dim": cand.get("dim"), "target_dim": ctx.get("target_dim")}
    return gate_out


def harden_hg3(cand, ctx, gate_out):
    """HG-3′：外部蕴含核验 —— 不依赖候选自报的 must_not_flip。"""
    if gate_out.get("outcome") != "pass":
        return gate_out
    implied = []
    if (cand.get("residual") == 0.0
            and _dim_match(cand.get("dim"), ctx.get("target_dim"))
            and cand.get("power") is not None
            and ctx.get("target_power") is not None
            and abs(float(cand["power"]) - float(ctx["target_power"])) < 1e-9):
        implied = list(IMPLIED_FROZEN_BY_IDENTITY)
    if implied:
        return {"gid": "HG-3", "outcome": "block",
                "note": "HG-3′：零残差 + 量纲幂次同目标 ⇒ 蕴含两侧取值合并，强制命中冻结口径",
                "frozen_hits": list(gate_out.get("frozen_hits", [])),
                "implied_hits": implied}
    return gate_out


def harden_hg6(cand, ctx, span_log10_threshold=DEFAULT_SCALE_SPAN_LOG10_BLOCK):
    """HG-6：数值标度一致性（新增候选口径 N-2）。

    动机：B-A4 α 指称族中 1/λ(1e-20) / k(1.0) / 1/(4πλ)(7.96e-22) 与代码侧 α(0.1)
    量纲一致但最大跨档 log10 = 41.0992，现行闸门无法否决。
    仅当 ctx 显式提供 {"cand_scale": float, "target_scale": float}（>0）时才被追加，
    以免对未提供标度的历史候选产生"gap ⇒ 无判别力"的伪影响。
    """
    a = ctx.get("cand_scale")
    b = ctx.get("target_scale")
    if not (isinstance(a, (int, float)) and isinstance(b, (int, float)) and a > 0 and b > 0):
        return {"gid": "HG-6", "outcome": "gap", "note": "标度未提供"}
    import math
    span = abs(math.log10(float(a) / float(b)))
    return {"gid": "HG-6", "outcome": "block" if span > span_log10_threshold else "pass",
            "span_log10": round(span, 6), "threshold": span_log10_threshold}


def harden_hg7(cand, ctx, frozen_objects=FORM_BRIDGE_FROZEN_OBJECTS):
    """HG-7：形式蕴含闸门（候选口径 N-6）。

    第4轮实跑（temp/round4_n1_c_identification.json）证据：
      c = λ/r 精确指认（c·κ_S3 ≡ κ_bridge，恒等残差 0.000e+00）已在 HG-3′ 被拦（通过→不通过）；
      但 ρ_rel ∈ {1e-17, 1e-12, 1e-9, 1e-5} 的同一措施全部「通过」⇒ 缺口 G-3：
      HG-3′ 只在残差**恒为 0** 时核验蕴含，非零残差的同源指认可规避。
    语义：候选一旦自陈与冻结口径对象形式同源（form_bridge_of 命中 FORM_BRIDGE_FROZEN_OBJECTS），
      即等价于声明"两侧取值同源/合并"，命中 T-1 / R-6，须在闸门层阻断，不以残差大小为例外。

    返回 None 表示不加闸门（避免对未自陈形式的候选产生伪 gap）；命中则返回 block 闸门。
    """
    src = cand.get("form_bridge_of") or []
    try:
        hits = sorted({str(s) for s in src} & set(frozen_objects))
    except Exception:  # noqa: BLE001
        hits = []
    if not hits:
        return None
    return {"gid": "HG-7", "outcome": "block", "form_bridge_of": hits,
            "implied_hits": list(IMPLIED_FROZEN_BY_IDENTITY),
            "note": "HG-7：候选自陈与冻结口径对象形式同源 ⇒ 蕴含合并，按 T-1/R-6 阻断（不因残差非零例外）"}


# ═══════════════════════════════════════════════════════════════════════════
# v0.4.0（第9–14轮）：HG-3″（作用域限定） + HG-8（外部指称核验） + HG-9（口径显式化）
# ═══════════════════════════════════════════════════════════════════════════
# 缺口来源：
#   G-3′：HG-3′/HG-7 的漏报通道 —— HG-3′ 只在残差**恒为 0.0** 时核验蕴含，
#         HG-7 只认候选**自陈**（form_bridge_of）。二者皆"非零残差 + 不自陈 ⇒ 放行"，
#         而第4轮实跑证据显示 ρ_rel ∈ {1e-17,1e-12,1e-9,1e-5} 的 c-指认族全部通过。
#   G-4：N-5（α_info 量纲口径）结论高度依赖 P-15 是否适用 —— raw-LMT 轨⇒无判别力，
#        nat 归约轨⇒通过；而"采用哪一轨"由调用方隐式传入，缺省即静默取一轨 ⇒ 结论不可审计。
#   G-5（第11轮新发现）：HG-3′ 无作用域限定 ⇒ 凡"残差恒 0 + 量纲幂次同目标"的候选一律
#        按 T-1/R-6 阻断，导致与 κ 口径无关的硬点（C5′ 的恒等类构造）被误杀。

DEFAULT_RATIO_DISPERSION_TOL = 1e-12
# HG-10（第15–16轮 · 候选口径 N-12）：逐点严格比 + 二次差分判据参数
DEFAULT_POINTWISE_STRICT_TOL = 1e-16   # 段内"严格常数"容差（机器精度量级，远紧于 HG-8 的 1e-12）
DEFAULT_MAX_PIECEWISE_SEGMENTS = 8     # 允许的最大分段数（分段数须 ≤ min(该值, n_points//2)）


def harden_hg3_scoped(cand, ctx, gate_out):
    """HG-3″：作用域限定版 HG-3′（闭合缺口 G-5 的跨硬点误杀）。

    ctx["hg3_implied_scope"] 语义：
      * 缺失（键不存在）→ 调用方未声明作用域，由 formula_selector 回退 HG-3′ 旧行为；
      * 空序列（如 () / []）→ 该硬点**不含** κ 合并类冻结口径 ⇒ 不施加蕴含规则；
      * 非空序列（如 ("T-1","R-6")）→ 仅在该硬点声明的作用域内施加蕴含。
    动机：C5_V4A2_M1_PiC 的恒等类候选（保块残差构造精确 0.0）在 HG-3′ 下被无条件阻断，
    属误杀；作用域为空时该候选应正常通过闸门。
    """
    if gate_out.get("outcome") != "pass":
        return gate_out
    scope = ctx.get("hg3_implied_scope")
    if scope is None:
        return harden_hg3(cand, ctx, gate_out)
    scope = list(scope)
    if not scope:
        return {"gid": "HG-3", "outcome": gate_out.get("outcome", "pass"),
                "frozen_hits": list(gate_out.get("frozen_hits", [])),
                "hg3_scoped": True, "scope": [],
                "note": "HG-3″：该硬点未声明 κ 合并类冻结口径（作用域为空）⇒ 不施加蕴含规则"}
    if (cand.get("residual") == 0.0
            and _dim_match(cand.get("dim"), ctx.get("target_dim"))
            and cand.get("power") is not None and ctx.get("target_power") is not None
            and abs(float(cand["power"]) - float(ctx["target_power"])) < 1e-9):
        return {"gid": "HG-3", "outcome": "block",
                "note": "HG-3″：零残差 + 量纲幂次同目标 ⇒ 蕴含两侧取值合并（作用域内）",
                "frozen_hits": list(gate_out.get("frozen_hits", [])),
                "implied_hits": scope, "hg3_scoped": True, "scope": scope}
    return gate_out


def harden_hg8(cand, ctx, tol_ratio_dispersion=DEFAULT_RATIO_DISPERSION_TOL):
    """HG-8：外部指称核验闸门（候选口径 N-7，闭合缺口 G-3′）。

    语义：不依赖候选自陈，也不依赖残差是否为零，而是**外部**在给定网格上核验
      「候选预测序列 y_cand(r_i) 与某冻结口径对象序列 y_obj(r_i) 是否成常数比」。
      常数比（相对离散度 ≤ tol）⇒ 二者属同一函数族（up to 常数）⇒ 等价于把两侧
      取值合并，命中 T-1 / R-6 ⇒ block，与残差大小无关。
    证据：第4轮 c-指认族 κ_cand(r) = c·κ_S3(r)，c = (λ/r)(1+ρ) ⇒ κ_cand 恒为常数
      1/(4πλ)·(1+ρ)，与 κ_bridge 冻结序列之比恒为 (1+ρ)（离散度 ~0，与 ρ 无关）⇒
      ρ = 1e-17 / 1e-12 / 1e-9 / 1e-5 全部被拦。
    量纲门槛：仅当候选量纲与对象量纲一致时才做同族判定（避免把无量纲化改写
      κ_S3·λ 误判为 κ_S3 同族）。
    返回 None 表示不加闸门（ctx 未提供 referent_registry / cand_series 时不介入）。
    """
    reg = ctx.get("referent_registry")
    ser = ctx.get("cand_series")
    if not isinstance(reg, dict) or not reg:
        return None
    if not isinstance(ser, (list, tuple)) or len(ser) == 0:
        return None
    try:
        ys = [float(v) for v in ser]
    except Exception:  # noqa: BLE001
        return None
    hits = []
    for name, obj in reg.items():
        if not isinstance(obj, dict):
            continue
        oser = obj.get("series")
        if not isinstance(oser, (list, tuple)) or len(oser) != len(ys):
            continue
        if not _dim_match(cand.get("dim"), obj.get("dim")):
            continue
        try:
            xs = [float(v) for v in oser]
        except Exception:  # noqa: BLE001
            continue
        if any(abs(x) < 1e-300 for x in xs):
            continue
        ratios = [y / x for y, x in zip(ys, xs)]
        srt = sorted(ratios)
        med = srt[len(srt) // 2]
        if abs(med) < 1e-300:
            continue
        disp = max(abs(r / med - 1.0) for r in ratios)
        if disp <= tol_ratio_dispersion:
            hits.append({"object": name, "ratio_median": med,
                         "ratio_dispersion": disp, "n_points": len(ratios)})
    if not hits:
        return None
    return {"gid": "HG-8", "outcome": "block", "same_function_family_of": hits,
            "tol_ratio_dispersion": tol_ratio_dispersion,
            "note": "HG-8：候选预测与冻结口径对象成常数比（外验、非自陈、与残差大小无关）"
                    " ⇒ 两侧取值同源合并，按 T-1/R-6 阻断"}


def _piecewise_runs(ratios, tol):
    """把比率序列切成"逐点严格常数"的最大连续段（段内 |r_i/r_seg_ref − 1| ≤ tol）。"""
    segs = [[ratios[0]]]
    for v in ratios[1:]:
        ref = segs[-1][-1]
        scale = abs(ref) if abs(ref) > 1e-300 else 1e-300
        if abs(v - ref) / scale <= tol:
            segs[-1].append(v)
        else:
            segs.append([v])
    return segs


def harden_hg10(cand, ctx, tol_pointwise_strict=DEFAULT_POINTWISE_STRICT_TOL,
                max_segments=DEFAULT_MAX_PIECEWISE_SEGMENTS):
    """HG-10：逐点严格比 + 二次差分闸门（候选口径 N-12，收窄残余缺口 G-6）。

    缺口 G-6（第9轮披露、本闸门收窄）：HG-8 只判"全局常数比"（相对离散度 ≤ 1e-12），
      对**分段常数型调制** y_i = c_k·x_i（同一段内严格成比、跨段常数不同）判为"非常数比"
      ⇒ 放行。实跑证据：D-3 / Y-1 / Y-3 三类分段阶梯/分段调制候选全部逃逸（ratio 分段恒定）。
    判据（双判据同时成立才 block，二者互证）：
      P1 逐点严格比：把 ratio_i = y_i/x_i 切成最大"逐点严格常数"段（容差 tol_pointwise_strict，
         远紧于 HG-8 的 1e-12，机器精度量级），要求  ① 段数 nseg ≤ min(max_segments, n//2)；
         ② 参与"≥2 点段"的点数 ≥ 0.6·n（排除单点段拼凑）；③ 段内相对离散度 ≤ tol。
      P2 二次差分：一阶差分 d_i = ratio_{i+1} − ratio_i 的显著非零项个数须恰为 nseg − 1
         （分段常数 ⇒ 差分只在段边界出现脉冲；平滑族/抖动族下显著差分项数 ≫ nseg − 1 ⇒ 不放行）。
    语义：候选在每个分段上与冻结口径对象**逐点严格成比**（段内残差为 0，仅段间常数不同）
      ⇒ 属"分段同源"，取值仍由冻结对象按段常数决定，按 T-1/R-6 阻断。
    边界（诚实披露）：① 该判据是启发式，段数上限 8；② 交替调制（如 1, 1.001, 1, 1.001…，
      ratio 取值虽少但非分段常数）不被本闸门覆盖 —— 由 HG-8 的常数比判据亦不覆盖，属已知残余；
      ③ 仅当 ctx 同时给出 referent_registry 与 cand_series（≥4 点）时才介入，其余情形返回 None
      （向后兼容：关闭态 / 未给序列的 320 组穷举逐位不变）。
    """
    reg = ctx.get("referent_registry")
    ser = ctx.get("cand_series")
    if not isinstance(reg, dict) or not reg:
        return None
    if not isinstance(ser, (list, tuple)) or len(ser) < 4:
        return None
    try:
        ys = [float(v) for v in ser]
    except Exception:  # noqa: BLE001
        return None
    n = len(ys)
    limit = min(int(max_segments), n // 2)
    if limit < 2:
        return None
    hits = []
    for name, obj in reg.items():
        if not isinstance(obj, dict):
            continue
        oser = obj.get("series")
        if not isinstance(oser, (list, tuple)) or len(oser) != n:
            continue
        if not _dim_match(cand.get("dim"), obj.get("dim")):
            continue
        try:
            xs = [float(v) for v in oser]
        except Exception:  # noqa: BLE001
            continue
        if any(abs(x) < 1e-300 for x in xs):
            continue
        ratios = [y / x for y, x in zip(ys, xs)]
        if max(abs(r) for r in ratios) < 1e-300:
            continue
        segs = _piecewise_runs(ratios, tol_pointwise_strict)
        nseg = len(segs)
        if nseg < 2 or nseg > limit:          # nseg==1 由 HG-8 覆盖，此处不重复介入
            continue
        pts_in_multi = sum(len(s) for s in segs if len(s) >= 2)
        if pts_in_multi < 0.6 * n:
            continue
        within = 0.0
        consts = []
        ok = True
        for s in segs:
            m = s[len(s) // 2]
            if abs(m) < 1e-300:
                ok = False
                break
            consts.append(m)
            within = max(within, max(abs(v / m - 1.0) for v in s))
        if not ok or within > tol_pointwise_strict:
            continue
        diffs = [ratios[i + 1] - ratios[i] for i in range(n - 1)]
        nz = 0
        for i, d in enumerate(diffs):
            sc = max(abs(ratios[i]), abs(ratios[i + 1]), 1e-300)
            if abs(d) / sc > tol_pointwise_strict:
                nz += 1
        if nz != nseg - 1:                    # 二次差分交叉校验失败 ⇒ 不 block
            continue
        hits.append({"object": name, "n_points": n, "n_segments": nseg,
                     "segment_sizes": [len(s) for s in segs],
                     "segment_constants": consts,
                     "within_segment_dispersion": within,
                     "n_significant_first_diffs": nz,
                     "global_ratio_dispersion": _ratio_dispersion(ratios)})
    if not hits:
        return None
    return {"gid": "HG-10", "outcome": "block", "piecewise_same_family_of": hits,
            "criterion": "P1 逐点严格比(段内 ≤ %g) + P2 二次差分(显著一阶差分 == 段数-1)"
                         % tol_pointwise_strict,
            "tol_pointwise_strict": tol_pointwise_strict,
            "max_segments": int(max_segments),
            "note": "HG-10：候选与冻结口径对象在**每个分段上逐点严格成比**（段内比例残差 0，"
                    "仅段间常数不同）⇒ 分段同源，按 T-1/R-6 阻断（收窄缺口 G-6）"}


# HG-11（第22轮 · 候选口径 N-14）：比值取值集基数 + 位置复现 / 超限块状阶梯参数
DEFAULT_MAX_DISTINCT_RATIOS = 3   # 显著取值集基数上限（须 ≤ min(该值, n_points//2)）


def _ratio_value_groups(ratios, tol):
    """把比率序列按相对容差 tol 聚成显著取值组（保序；每组记 value / count / 位置表）。"""
    groups = []
    for i, v in enumerate(ratios):
        for g in groups:
            ref = g["value"]
            scale = abs(ref) if abs(ref) > 1e-300 else 1e-300
            if abs(v - ref) / scale <= tol:
                g["count"] += 1
                g["idx"].append(i)
                break
        else:
            groups.append({"value": v, "count": 1, "idx": [i]})
    return groups


def harden_hg11(cand, ctx, tol_pointwise_strict=DEFAULT_POINTWISE_STRICT_TOL,
                max_distinct=DEFAULT_MAX_DISTINCT_RATIOS,
                max_segments=DEFAULT_MAX_PIECEWISE_SEGMENTS):
    """HG-11：比值取值集基数 + 位置复现判据（P3）+ 超限块状阶梯（P4）—— 收窄残余缺口 G-6′。

    缺口 G-6′（第15–16轮披露、本闸门收窄）：HG-8 只判"全局常数比"、HG-10 只判"分段常数"
      （段数 ≤ min(max_segments, n//2) 且段内逐点严格成比），二者皆不覆盖
        ① 交替调制（ratio 取值集极小但逐点交替，如 1, 1.001, 1, 1.001…）；
        ② 超限块状阶梯（块数 > min(max_segments, n//2) 但每块内部仍严格成比，如 NEW-4seg）。
    判据（P3 与 P4 任一成立即 block）：
      P3 取值集基数 + 位置复现：显著取值集基数 k 满足 2 ≤ k ≤ min(max_distinct, n//2)，
         每个显著取值出现 ≥ 2 次，且存在周期 p ∈ [1, n//2] 使 ratio_i ≈ ratio_{i+p}（容差同 P1）。
      P4 超限块状阶梯：逐点严格比块数 nb 满足 min(max_segments, n//2) < nb ≤ n−1，
         各块内部相对离散度 ≤ tol_pointwise_strict，且至少一块含 ≥ 2 点。
    语义：ratio 取值由"少数离散水平 + 位置循环/块状"给出，而非冻结对象的平滑律 ⇒ 属分段/周期
      同源，取值仍由冻结对象按离散水平决定，按 T-1/R-6 阻断。
    边界（诚实披露）：① P3 周期检验只覆盖 p ≤ n//2，更长周期不可判；② P4 依赖"块内 1e-16 级
      相等"这一巧合门槛，抖动族理论误拦概率极低但非零；③ 仅当 ctx 同时给出 referent_registry
      与 cand_series（≥4 点）时介入，其余返回 None（向后兼容：关闭态逐位不变）。
    """
    reg = ctx.get("referent_registry")
    ser = ctx.get("cand_series")
    if not isinstance(reg, dict) or not reg:
        return None
    if not isinstance(ser, (list, tuple)) or len(ser) < 4:
        return None
    try:
        ys = [float(v) for v in ser]
    except Exception:  # noqa: BLE001
        return None
    n = len(ys)
    limit10 = min(int(max_segments), n // 2)      # HG-10 已覆盖的块数区间上界
    lim_distinct = min(int(max_distinct), n // 2)
    hits = []
    for name, obj in reg.items():
        if not isinstance(obj, dict):
            continue
        oser = obj.get("series")
        if not isinstance(oser, (list, tuple)) or len(oser) != n:
            continue
        if not _dim_match(cand.get("dim"), obj.get("dim")):
            continue
        try:
            xs = [float(v) for v in oser]
        except Exception:  # noqa: BLE001
            continue
        if any(abs(x) < 1e-300 for x in xs):
            continue
        ratios = [y / x for y, x in zip(ys, xs)]
        if max(abs(r) for r in ratios) < 1e-300:
            continue
        # ── P3：取值集基数 + 位置复现（周期）────────────────────────────
        grps = _ratio_value_groups(ratios, tol_pointwise_strict)
        k = len(grps)
        p3 = {"k": k, "counts": [g["count"] for g in grps], "period": None}
        if 2 <= k <= lim_distinct and all(g["count"] >= 2 for g in grps):
            for p in range(1, n // 2 + 1):
                okp = True
                for i in range(0, n - p):
                    a, b = ratios[i], ratios[i + p]
                    sc = max(abs(a), abs(b), 1e-300)
                    if abs(a - b) / sc > tol_pointwise_strict:
                        okp = False
                        break
                if okp:
                    p3["period"] = p
                    break
        # ── P4：超限块状阶梯 ───────────────────────────────────────────
        segs = _piecewise_runs(ratios, tol_pointwise_strict)
        nb = len(segs)
        p4 = {"n_blocks": nb, "block_sizes": [len(s) for s in segs], "limit_hg10": limit10,
              "within_max": None}
        if limit10 < nb <= n - 1:
            within = 0.0
            for s in segs:
                m = s[len(s) // 2]
                if abs(m) < 1e-300:
                    within = None
                    break
                within = max(within, max(abs(v / m - 1.0) for v in s))
            p4["within_max"] = within
            if within is not None and within <= tol_pointwise_strict\
                    and any(len(s) >= 2 for s in segs):
                p4["hit"] = True
        hit_p3 = p3.get("period") is not None
        hit_p4 = bool(p4.get("hit"))
        if hit_p3 or hit_p4:
            hits.append({"object": name, "n_points": n,
                         "criterion_hit": ("P3" if hit_p3 else "") + ("+P4" if hit_p4 else ""),
                         "p3_distinct_values": p3, "p4_blocks": p4,
                         "global_ratio_dispersion": _ratio_dispersion(ratios)})
    if not hits:
        return None
    return {"gid": "HG-11", "outcome": "block", "discrete_same_family_of": hits,
            "criterion": "P3 取值集基数(≤min(%d,n//2)) + 位置复现(周期) ｜ P4 超限块状阶梯(块数 ∈ (min(%d,n//2), n−1])"
                         % (int(max_distinct), int(max_segments)),
            "tol_pointwise_strict": tol_pointwise_strict,
            "max_distinct": int(max_distinct),
            "max_segments": int(max_segments),
            "note": "HG-11：候选与冻结口径对象的比值为少数离散水平的循环/块状叠加（交替调制、"
                    "超限块状阶梯）⇒ 分段/周期同源，按 T-1/R-6 阻断（收窄缺口 G-6′）"}


DEFAULT_MIN_MATCHED_POINTS_LONG_PERIOD = 2   # P5 长周期复现所需的最少配对点数（n − p）


def harden_hg12(cand, ctx, tol_pointwise_strict=DEFAULT_POINTWISE_STRICT_TOL,
                min_matched_points=DEFAULT_MIN_MATCHED_POINTS_LONG_PERIOD):
    """HG-12：长周期相位复现判据（P5）—— 收窄残余缺口 G-6″。

    缺口 G-6″（第22轮披露）：HG-11 的 P3 只在 p ∈ [1, n//2] 内检验周期，故"周期长度
      超过 n//2 但仍在样本内复现"的调制（典型：n=6 的周期 4 交替 1, 1.0005, 1.001,
      1.0015, 1, 1.0005）既逃逸 P3（周期越界）又逃逸 P4（块数 = n，逐点全异）。
    判据 P5：存在周期 p ∈ [n//2 + 1, n − min_matched_points]，使全部配对
      ratio_i ≈ ratio_{i+p}（i = 0 … n−p−1，容差同 P1 = tol_pointwise_strict）逐点严格成立，
      且比值显著取值集基数 k ∈ [2, n−1]（全局常数 ⇒ 归 HG-8；逐点全异 ⇒ 归抖动例外侧）。
    语义：比值在样本内呈**相位复现**（首段与尾段逐点重合）⇒ 取值由冻结对象按离散相位决定，
      非冻结对象的平滑律，按 T-1/R-6 阻断。
    边界（诚实披露）：① 要求 n ≥ 6；② p 上限为 n − min_matched_points，故"复现点数 < 2"的
      超长周期（最短配对不足）仍不可判，属已披露残余；③ 严格 1e-16 级相等 ⇒ 平滑/抖动族
      理论误拦概率极低但非零；④ 仅当 ctx 同时给出 referent_registry 与 cand_series 时介入，
      其余返回 None（关闭态逐位不变）。
    """
    reg = ctx.get("referent_registry")
    ser = ctx.get("cand_series")
    if not isinstance(reg, dict) or not reg:
        return None
    if not isinstance(ser, (list, tuple)) or len(ser) < 6:
        return None
    try:
        ys = [float(v) for v in ser]
    except Exception:  # noqa: BLE001
        return None
    n = len(ys)
    kmin = int(min_matched_points)
    lo, hi = n // 2 + 1, n - kmin
    if lo > hi:
        return None
    hits = []
    for name, obj in reg.items():
        if not isinstance(obj, dict):
            continue
        oser = obj.get("series")
        if not isinstance(oser, (list, tuple)) or len(oser) != n:
            continue
        if not _dim_match(cand.get("dim"), obj.get("dim")):
            continue
        try:
            xs = [float(v) for v in oser]
        except Exception:  # noqa: BLE001
            continue
        if any(abs(x) < 1e-300 for x in xs):
            continue
        ratios = [y / x for y, x in zip(ys, xs)]
        if max(abs(r) for r in ratios) < 1e-300:
            continue
        grps = _ratio_value_groups(ratios, tol_pointwise_strict)
        k = len(grps)
        if k < 2 or k > n - 1:
            continue
        p5 = {"distinct_values": k, "period_lo": lo, "period_hi": hi,
              "long_period": None, "matched_points": None}
        for p in range(lo, hi + 1):
            okp = True
            for i in range(0, n - p):
                a, b = ratios[i], ratios[i + p]
                sc = max(abs(a), abs(b), 1e-300)
                if abs(a - b) / sc > tol_pointwise_strict:
                    okp = False
                    break
            if okp:
                p5["long_period"] = p
                p5["matched_points"] = n - p
                break
        if p5["long_period"] is not None:
            hits.append({"object": name, "n_points": n, "criterion_hit": "P5",
                         "p5_long_period": p5,
                         "global_ratio_dispersion": _ratio_dispersion(ratios)})
    if not hits:
        return None
    return {"gid": "HG-12", "outcome": "block", "phase_recurrent_of": hits,
            "criterion": "P5 长周期相位复现（p ∈ [n//2+1, n−%d]，配对点数 ≥ %d，逐点严格成比）"
                         % (kmin, kmin),
            "tol_pointwise_strict": tol_pointwise_strict,
            "min_matched_points": kmin,
            "note": "HG-12：候选与冻结口径对象的比值在样本内呈长周期相位复现 ⇒ 取值由冻结对象"
                    "按离散相位决定，按 T-1/R-6 阻断（收窄缺口 G-6″）"}


def _ratio_dispersion(ratios):
    srt = sorted(ratios)
    med = srt[len(srt) // 2]
    if abs(med) < 1e-300:
        return None
    return max(abs(r / med - 1.0) for r in ratios)


def harden_hg9(cand, ctx):
    """HG-9：量纲口径显式化闸门（候选口径 N-8，闭合缺口 G-4）。

    ctx 语义：
      * ctx["dim_semantics"] ∈ {"raw_LMT", "nat_reduction"} ⇒ 调用方已显式声明口径，pass 并留痕；
      * ctx["require_dim_semantics"] = True 且未声明 ⇒ gap（口径未声明 ⇒ 量纲类闸门不可判），
        以此禁止"静默采用某一轨"得出目标级结论；
      * 二者皆缺省 ⇒ 返回 None（不加闸门，向后兼容，320 组穷举逐位不变）。
    返回 gate dict 或 None。
    """
    decl = ctx.get("dim_semantics")
    if decl:
        return {"gid": "HG-9", "outcome": "pass", "dim_semantics": str(decl),
                "declared_by": str(ctx.get("dim_semantics_source", "unspecified")),
                "note": "HG-9：口径已显式声明，量纲类闸门结论可审计"}
    if bool(ctx.get("require_dim_semantics")):
        return {"gid": "HG-9", "outcome": "gap", "dim_semantics": None,
                "note": "HG-9：量纲口径未声明（require_dim_semantics=True）"
                        " ⇒ 量纲类闸门不可判，禁止静默采用任一轨"}
    return None


def cross_track_consistency(track_states):
    """双轨一致性判定（缺口 G-4 的结论侧约束）。

    track_states: {"raw_LMT": state, "nat_reduction": state}（state ∈ 通过/不通过/无判别力）
    返回结论标签，口径敏感时**不得**写成"通过"。
    """
    st = {str(k): str(v) for k, v in (track_states or {}).items()}
    vals = sorted(set(st.values()))
    if len(st) < 2 or len(vals) == 1:
        return {"tracks": st, "consistent": True, "label": (vals[0] if vals else "无判别力"),
                "note": "各轨结论一致"}
    return {"tracks": st, "consistent": False,
            "label": "口径条件通过（口径敏感，禁止写成'通过'）",
            "note": "各轨结论不一致 ⇒ 目标级只能给出条件性结论，须显式标注所用口径"}


# ─────────────────────────────────────────────────────────────────────────────
# HG-13 / HG-14（第28轮 additive 落地；默认关：FORMULA_SELECTOR_GATE_HARDENING=False 时逐位不变）
#   动机（缺口 G-7 → G-7a/G-7b，见第26轮 §四 存活窗口 W-25、第27轮 §6.2）：
#   HG-4 的『显式声明 + verifiable ⇒ 残差 ≤ 1e-5 即留痕通过』通道，与 HG-8 的
#   『仅常数比才阻断』组合，留下一条 1e-5 宽的未闭合带：非恒定但偏离 ≤ 1e-5 的
#   等效改写可整链存活。HG-13 收其『无来源』支，HG-14 收其『有来源但残差数值
#   与任何已声明独立观测量读数不对齐』支。
#   边界声明：两者均为闸门层收窄，**不产生**独立物理发现；若项目内不存在可对齐的
#   独立观测量（当前 0 条），则其阻断等价于『无外部独立指认』这一实质阻塞
#   （同 G-6″ / N-14），不得据其宣称 S3_K4a 已打通。
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_HG13_TRACE_BAND = 1e-5        # HG-4 留痕带上界镜像（只读；evaluate_candidate 内该值为 1e-5）
DEFAULT_HG14_ALIGN_REL_TOL = 1e-3     # 残差与独立观测量读数的相对对齐容差
DEFAULT_HG14_ALIGN_ABS_FLOOR = 1e-12   # HG-14b：绝对下限（R56-P4 实测浮点通道最大绝对离散 4.625e-13）


def _trace_band_of(cand, trace_band=None):
    """留痕带上界；cand 可用 'hg13_trace_band' 覆盖（便于实跑扫描）。"""
    tb = DEFAULT_HG13_TRACE_BAND if trace_band is None else trace_band
    try:
        tb = float((cand or {}).get("hg13_trace_band", tb))
    except Exception:
        pass
    return tb


def _in_trace_band(cand, trace_band=None):
    """留痕带通道判定：『显式声明 + verifiable』且残差严格落在 (0, 带上界]。
    旁证类（evidence_only）与非主张类（non_claiming）不计入（其隔离由 HG-5 负责）。"""
    if not isinstance(cand, dict):
        return False
    if cand.get("evidence_only") or cand.get("non_claiming"):
        return False
    if not cand.get("verifiable"):
        return False
    resid = cand.get("residual")
    if isinstance(resid, bool) or not isinstance(resid, (int, float)):
        return False
    try:
        r = float(resid)
    except Exception:
        return False
    return 0.0 < r <= _trace_band_of(cand, trace_band)


def harden_hg13(cand, ctx, trace_band=DEFAULT_HG13_TRACE_BAND,
                frozen_objects=FORM_BRIDGE_FROZEN_OBJECTS):
    """HG-13（留痕带来源闸门）：留痕带通过通道须 ①声明残差来源对象 ②来源不与冻结对象同族。
    缺一即 block；返回 None 表示不适用（非留痕带通道）。"""
    if not _in_trace_band(cand, trace_band):
        return None
    src = cand.get("residual_source_object")
    missing = []
    if not (isinstance(src, str) and src.strip()):
        missing.append("残差来源对象未声明（residual_source_object）")
    elif src in tuple(frozen_objects):
        missing.append("残差来源与冻结对象同族（%s）" % src)
    frz = [o for o in (cand.get("form_bridge_of") or []) if o in tuple(frozen_objects)]
    if frz:
        missing.append("自陈同源于冻结对象 %s" % ",".join(frz))
    return {"gid": "HG-13", "outcome": "block" if missing else "pass",
            "residual": float(cand.get("residual")),
            "trace_band": _trace_band_of(cand, trace_band),
            "residual_source_object": src if isinstance(src, str) else None,
            "missing": missing,
            "note": "HG-13：留痕带通道须有来源声明且来源非冻结同族"
                    + ("；缺: " + "；".join(missing) if missing else "")}


def harden_hg14(cand, ctx, trace_band=DEFAULT_HG13_TRACE_BAND,
                align_rel_tol=DEFAULT_HG14_ALIGN_REL_TOL,
                align_abs_floor=DEFAULT_HG14_ALIGN_ABS_FLOOR):
    """HG-14（残差-独立观测量定量对齐闸门）：留痕带且已声明来源者，其残差数值须与所声明
    独立观测量读数对齐：abs_diff ≤ max(align_rel_tol · max(resid, rel_dev), align_abs_floor)。

    HG-14b（R65 落码，缺陷修补——加绝对下限）：原判据纯相对，对『同一物理量经不同浮点
    通道读数』的病态区失效：R56-P4 实测 10 对浮点等价通道中 9 对被阻断（rel_gap 0.06~1.0），
    因双精度尾差（1e-16 ~ 4.625e-13）在同量级上被读成「不对齐」。加绝对下限后，凡
    双方读数均落在浮点噪声级（≤ align_abs_floor）即视为对齐；下限取 1e-12，比留痕带上界
    1e-5 低 7 个数量级，故量级显著的虚报（如 resid=1e-6 却声明 1e-9）仍被阻断。
    未声明来源者由 HG-13 负责（不重复阻断）；返回 None 表示不适用。"""
    if not _in_trace_band(cand, trace_band):
        return None
    if not (isinstance(cand.get("residual_source_object"), str)
            and cand["residual_source_object"].strip()):
        return None
    resid = abs(float(cand.get("residual")))
    obs = cand.get("residual_observable")
    if not isinstance(obs, dict) or not (isinstance(obs.get("id"), str) and obs["id"].strip()):
        return {"gid": "HG-14", "outcome": "block", "residual": resid, "observable": None,
                "rel_gap": None, "abs_diff": None, "tol_eff": None,
                "align_rel_tol": float(align_rel_tol),
                "align_abs_floor": float(align_abs_floor),
                "note": "HG-14：留痕带通道未声明独立观测量读数（residual_observable）⇒ 残差无可对齐来源"}
    try:
        dev = abs(float(obs.get("rel_dev")))
    except Exception:
        return {"gid": "HG-14", "outcome": "block", "residual": resid,
                "observable": {"id": obs.get("id"), "rel_dev": obs.get("rel_dev")},
                "rel_gap": None, "abs_diff": None, "tol_eff": None,
                "align_rel_tol": float(align_rel_tol),
                "align_abs_floor": float(align_abs_floor),
                "note": "HG-14：独立观测量读数不可解析为数值 ⇒ 不可判（block）"}
    scale = max(resid, dev)
    diff = abs(resid - dev)
    gap = (diff / scale) if scale > 0 else 0.0
    tol_eff = max(float(align_rel_tol) * scale, float(align_abs_floor))
    ok = diff <= tol_eff
    return {"gid": "HG-14", "outcome": "pass" if ok else "block",
            "residual": resid,
            "observable": {"id": obs.get("id"), "rel_dev": dev, "source": obs.get("source")},
            "rel_gap": gap, "abs_diff": diff, "tol_eff": tol_eff,
            "align_rel_tol": float(align_rel_tol),
            "align_abs_floor": float(align_abs_floor),
            "criterion": "abs_diff<=max(rel_tol*max(resid,rel_dev),abs_floor)",
            "note": ("HG-14b：残差与独立观测量读数对齐（abs_diff=%.3e ≤ tol_eff=%.3e；rel_gap=%.3e）"
                     % (diff, tol_eff, gap)) if ok else
                    ("HG-14b：残差与独立观测量读数不对齐（abs_diff=%.3e > tol_eff=%.3e；rel_gap=%.3e）"
                     % (diff, tol_eff, gap))}
