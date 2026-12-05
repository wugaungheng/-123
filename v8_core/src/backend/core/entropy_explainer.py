# -*- coding: utf-8 -*-
"""熵 → 参数 → 人话：节点级透明解释引擎。

为什么有这个文件
------------------------------------------------
改造前的问题（用户原话："跟黑盒差不多"）：思维链只把 tri_entropy.snapshot()
的原始字段逐个 dump 出来 —— sc=0.9219 / drive.share=0.82 / bias=1.37。
数字是真的，但没有任何一句回答：
    这个数字意味着什么？
    因此要调哪个权重、哪个参数？
    从多少调到多少？为什么这么调？
    哪个节点是瓶颈、下一步该优化谁？

本模块只做一件事：把"真实算出来的熵"翻译成"真实被改的参数"，并且每一跳都给
依据。所有数值来自 snapshot() 与 runtime_params 的真实读写，无任何写死文案。

核心映射（可核对、可回滚）
------------------------------------------------
熵侧                          参数侧（真实存在于 config / v8_sandbox_config）
mode=repair  (E_b 上升)   →   V8_SANDBOX_SCAN_MAX_PROPOSALS 收紧（先修再扩）
mode=probe   (E_b 下降)   →   V8_SANDBOX_SCAN_MAX_PROPOSALS 放宽 = round(base*bias)
mode=think   (S_c 主导)   →   V8_TRI_ENTROPY_HISTORY_READ  放宽 = round(base*bias)
mode=perceive(P_e 主导)   →   V8_TRI_PE_WINDOW_EVENTS      放宽 = round(base*bias)
mode=consolidate(常态)    →   V8_SANDBOX_SCAN_MAX_PROPOSALS 收到 1（先固化）
因果门 rate 低            →   bias 按 rate 收缩（空转不给扩张预算）

节点解释文本形如：
    [N3 主导判定] dominant=pe share=0.8214（容差0.15）
      依据：drive.pe=3.21 是 drive.eb=0.71 的 4.5 倍，pe 唯一最大且超出容差
      结论：本轮由"感知熵"主导 → 模式 perceive
    [N7 参数落地] V8_TRI_PE_WINDOW_EVENTS 60 → 82（perceive × bias1.37）
      依据：感知熵主导且显著，扩大感知窗口让新增事件进入统计
"""
from __future__ import annotations


from typing import Any, Dict, List, Optional

from backend.core import runtime_params as _rp
__all__ = ["build_nodes", "plan_params", "render_nodes", "explain_text", "explain_upgrade"]


# --------------------------------------------------------------------------
# 取值小工具
# --------------------------------------------------------------------------
def _num(v: Any) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _f(v: Any, nd: int = 4) -> str:
    n = _num(v)
    if n is None:
        return "null"
    return ("%." + str(nd) + "f") % n


def _pct(v: Any) -> str:
    n = _num(v)
    return "null" if n is None else "%.1f%%" % (n * 100.0)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


# 通道供数方：熵本身不"计算"通道值，它读上游写下的真实事件。
# 因此某通道 age 很大时，真相不是"熵坏了"，而是上游那个写入方停写了。
_SRC_HINT = {
    "sc": "意识熵来自意识桶 entropy.update（L4 意识循环每轮调用 backend/api/l4_gateway.py 时更新）",
    "eb": "具身熵来自 memory/evolution/entropy_events.jsonl，由 backend/api/l4_gateway.py 意识循环每轮 append",
    "pe": "感知熵来自 data/perception_events.jsonl，由 backend/api/server.py 写入",
}
_CH_ZH = {"sc": "S_c 意识熵", "pe": "P_e 感知熵", "eb": "E_b 具身熵"}

_MODE_ZH = {
    "repair": "修复（执行侧熵在上升，先把坏的地方修好，不扩张）",
    "probe": "试探（执行变稳、有余量，放宽探索预算）",
    "think": "深思（意识熵主导，加长历史支撑再决策）",
    "perceive": "感知（感知熵主导，扩大感知窗口吸收新事件）",
    "consolidate": "固化（三通道都在自身常态内，只压缩不扩张）",
    "observe": "观测（无有效驱动通道，本轮不动作）",
}


# --------------------------------------------------------------------------
# 单节点构造
# --------------------------------------------------------------------------
def _node(idx: str, title: str, meaning: str, *, evidence: Optional[List[str]] = None,
          params: Optional[List[Dict[str, Any]]] = None,
          optimize: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "node": idx,
        "title": title,
        "meaning": meaning,
        "evidence": [e for e in (evidence or []) if e],
        "params": params or [],
        "optimize": optimize or [],
    }


def _fmt_param(p: Dict[str, Any]) -> str:
    return ("%s %s → %s（%s）" % (p.get("name"), _fmt_val(p.get("before")),
                                 _fmt_val(p.get("after")), p.get("why") or ""))


def _fmt_val(v: Any) -> str:
    n = _num(v)
    if n is None:
        return "null" if v is None else str(v)
    if abs(n - round(n)) < 1e-9:
        return str(int(round(n)))
    return "%.4f" % n


# --------------------------------------------------------------------------
# 主入口：把 snapshot 变成逐节点解释
# --------------------------------------------------------------------------
def build_nodes(snap: Dict[str, Any], *, apply: bool = False,
                emit_label: str = "RSI") -> List[Dict[str, Any]]:
    """snap = tri_entropy.snapshot() 真实返回。返回节点解释列表（不落参数）。"""
    if not isinstance(snap, dict) or not snap.get("ok"):
        reason = (snap or {}).get("reason") if isinstance(snap, dict) else None
        return [_node("N0", "熵中枢未启用",
                      "三熵中枢当前未产出快照（%s），本轮无熵驱动，任何参数都不会被改动。"
                      % (reason or "ok=False"),
                      optimize=["确认 V8_TRI_ENTROPY_ENABLED=True",
                                "确认 memory/evolution/entropy_events.jsonl 有真实事件写入"])]

    nodes: List[Dict[str, Any]] = []
    chans = snap.get("channels") or {}
    deltas = snap.get("deltas") or {}
    drive = snap.get("drive") or {}
    share = snap.get("drive_share") or {}
    scales = snap.get("scales") or {}
    stale = snap.get("stale_channels") or []
    mode = str(snap.get("mode") or "observe")
    dominant = snap.get("dominant")
    bias = _num(snap.get("bias"))
    bias_info = snap.get("bias_info") or {}
    gate = snap.get("causal_gate") or {}
    coupling = snap.get("coupling") or {}
    cfg = snap.get("config") or {}

    # ---------------- N1 采样：三个通道各是什么状态 ----------------
    ev1: List[str] = []
    opt1: List[str] = []
    for k in ("sc", "pe", "eb"):
        c = chans.get(k) or {}
        age = _num(c.get("age_s"))
        fresh = c.get("fresh")
        val = _num(c.get("value"))
        d = _num(deltas.get(k))
        if k in stale:
            ev1.append("%s 值=%s 但 age=%ss 超过新鲜度门限 → 本轮被摘除，不参与主导判定"
                       "（陈旧值若参与会把变异方向带偏：历史实测曾出现 pe 陈旧 68247s 却占 82%% 份额）"
                       % (_CH_ZH[k], _f(val), _f(age, 0)))
            opt1.append("%s 通道供数中断（age=%ss），下一节点应补齐真实事件再入判；供数方：%s"
                        % (_CH_ZH[k], _f(age, 0), _SRC_HINT.get(k, "未登记")))
        else:
            ev1.append("%s 当前值=%s，Δ=%s，新鲜=%s，age=%ss"
                       % (_CH_ZH[k], _f(val), _f(d, 4), "是" if fresh else "否", _f(age, 0)))
        if k == "pe":
            ns = _num(c.get("n_sources"))
            mn = _num(c.get("min_sources"))
            if ns is not None and mn is not None and ns < mn:
                opt1.append("P_e 仅 %d 个真实来源，低于最低要求 %d → 感知熵口径不可信，属于可优化节点"
                            % (int(ns), int(mn)))
    meaning1 = "采样节点决定「本轮拿什么数据说话」：三个通道谁新鲜、谁增量、谁被门禁摘掉，全部在这一步定死。"
    nodes.append(_node("N1", "通道采样与新鲜度门", meaning1, evidence=ev1, optimize=opt1))

    # ---------------- N2 归一化：drive 怎么来 ----------------
    ev2: List[str] = []
    opt2: List[str] = []
    for k in ("eb", "sc", "pe"):
        dv = _num(drive.get(k))
        sc_ = scales.get(k) or {}
        if dv is None:
            ev2.append("%s 无有效 drive（通道缺失或被摘除）" % _CH_ZH[k])
            continue
        src = str(sc_.get("source") or "range")
        ev2.append("%s drive = |Δ%s| / scale(%s) = %s，scale 来源=%s%s"
                   % (_CH_ZH[k], _f(deltas.get(k)), _f(sc_.get("value")), _f(dv),
                      src, "（>1 表示本通道波动已超出自身历史常态 q80）" if dv > 1 else ""))
        if src == "range":
            opt2.append("%s 的标度仍在用 range 兜底（历史样本不足），下一节点应等历史够 %s 条再判定"
                        % (_CH_ZH[k], _fmt_val(cfg.get("min_history"))))
    meaning2 = ("归一化把「绝对变化量」换成「相对自身历史的异常程度」，这样三个不同量纲的熵才能比大小。"
                "scale 用的是各通道自身历史分位，不是写死常数。")
    nodes.append(_node("N2", "归一化与驱动力", meaning2, evidence=ev2, optimize=opt2))

    # ---------------- N3 主导判定 ----------------
    ev3: List[str] = []
    tol = _num(snap.get("dominance_tol"))
    dv_all = {k: _num(v) for k, v in drive.items() if _num(v) is not None}
    if dominant:
        dom_drive = _num(drive.get(dominant))
        others = {k: v for k, v in dv_all.items() if k != dominant}
        top_other = max(others.values()) if others else None
        ratio = (dom_drive / top_other) if (dom_drive and top_other) else None
        ev3.append("主导通道 = %s，份额 %s，容差 %s"
                   % (_CH_ZH.get(dominant, dominant), _pct(share.get(dominant)), _f(tol, 2)))
        ev3.append("判据：%s drive=%s，次高通道 drive=%s%s → %s"
                   % (_CH_ZH.get(dominant, dominant), _f(dom_drive), _f(top_other),
                      ("，是次高的 %.1f 倍" % ratio) if ratio else
                      ("（另两通道本轮无有效 drive，已被新鲜度门摘除，无比较对象；单通道有效时直接取最大）" if top_other is None else ""),
                      "唯一最大值且超出容差，故判定为主导" if (snap.get("significant") is not False)
                      else "为唯一最大值，但未超出自身常态，故只按最大份额取主导、不做扩张"))
        ev3.append("判定理由（引擎原文）：%s" % str(snap.get("dominant_reason") or "-"))
    else:
        ev3.append("无通道达到主导条件（drive 全为 null 或彼此差在容差 %s 内）→ 本轮不指定主导" % _f(tol, 2))
    sign_agree = _num(coupling.get("sign_agree"))
    spread = _num(coupling.get("drive_spread"))
    ev3.append("三通道耦合：方向一致率=%s，驱动力离散度=%s"
               % ("null" if sign_agree is None else "%.1f%%" % (sign_agree * 100), _f(spread)))
    opt3: List[str] = []
    if sign_agree is not None and sign_agree < 1.0:
        opt3.append("三通道方向只有 %.0f%% 一致 → 存在反向抵消，可优化耦合项让主导更明确" % (sign_agree * 100))
    meaning3 = "主导判定回答「这轮到底是谁在推我动」：谁的异常程度最高、且与别人的差距超出容差，谁说了算。"
    nodes.append(_node("N3", "主导判定", meaning3, evidence=ev3, optimize=opt3))

    # ---------------- N4 模式选择 ----------------
    sig = snap.get("significant")
    ev4 = ["显著度 significant=%s（主导 drive %s 1.0，即是否超过其历史 q80 常态线）"
           % ("null" if sig is None else sig, "≥" if sig else "<"),
           "标度就绪 scale_ready=%s，协同算子 mode_operator=%s"
           % (snap.get("scale_ready"), snap.get("mode_operator") or "-"),
           "由 dominant=%s + 方向 + 显著度 推出 mode=%s：%s"
           % (dominant, mode, _MODE_ZH.get(mode, mode))]
    opt4: List[str] = []
    if snap.get("scale_ready") is False:
        opt4.append("标度尚未就绪（历史样本 %s 条），引擎只能停在 observe，无法给出真实模式 → 这是当前最该补的节点"
                    % _fmt_val(snap.get("history_n")))
    meaning4 = ("模式不是标签，是预算开关：repair 就不扩张、probe 才扩张、think/perceive 分别加长历史与感知窗口。"
                "模式错一步，后面所有参数都会调错方向。")
    nodes.append(_node("N4", "模式选择", meaning4, evidence=ev4, optimize=opt4))

    # ---------------- N5 因果门 ----------------
    rate = _num(gate.get("rate"))
    ev5 = ["因果律门 available=%s，命中率 rate=%s（n=%s，命中=%s，空转=%s）"
           % (gate.get("available"), _f(rate), _fmt_val(gate.get("n_total")),
              _fmt_val(gate.get("hit")), _fmt_val(gate.get("dry"))),
           "门的作用：证明这类驱动过去真的能落地 → 完整放大扩张量；证明多是空转 → 收缩回 1.0（只收缩不反向）"]
    opt5: List[str] = []
    if not gate.get("available"):
        opt5.append("因果门无样本（%s），扩张量无法被校准，bias 处于未验证状态 → 建议先积累可闭环的因果链样本"
                    % str(gate.get("reason") or "-"))
    elif rate is not None and rate < 0.5:
        opt5.append("因果命中率仅 %s，说明「熵喊得响但闭环没执行」，这是当前最大空转源头 → 优先修闭环而非加预算"
                    % _pct(rate))
    meaning5 = "因果门是刹车：它拿历史闭环真实命中率，决定这次扩张预算是原样给、还是打折给。"
    nodes.append(_node("N5", "因果律门（刹车）", meaning5, evidence=ev5, optimize=opt5))

    # ---------------- N6 偏置计算 ----------------
    gain = _num(cfg.get("bias_gain"))
    bias_raw = _num(bias_info.get("bias_raw"))
    # bias_info 在 observe/consolidate 模式只带 reason，不带 drive/share，
    # 此处回落到真实 drive/share，避免公示里出现"drive_dom(0.0000) × share(null)"这种假空值。
    _d_dom = _num(bias_info.get("drive"))
    if _d_dom is None and dominant:
        _d_dom = _num(drive.get(dominant))
    _s_dom = _num(bias_info.get("share"))
    if _s_dom is None and dominant:
        _s_dom = _num(share.get(dominant))
    ev6 = ["偏置公式：bias = min(cap, 1 + gain(%.2f) × min(2, drive_dom(%s)) × share(%s))"
           % (gain or 0.0, _f(_d_dom, 4), _pct(_s_dom)),
           "原始 bias_raw=%s → 过因果门后 bias=%s（rate=%s）"
           % (_f(bias_raw), _f(bias), _f(rate))]
    if str(mode) in ("observe", "consolidate"):
        ev6.append("模式=%s 时引擎按设计不扩张：bias 恒为 1.0，所以此节点本轮不产生任何放大预算"
                   "（这不是 bug，是「常态内不折腾」的规则）" % mode)
    meaning6 = ("bias 是全系统唯一的「扩张倍数」：1.0 = 不加也不减，>1 = 本轮允许更多探索预算。"
                "它不是一个显示数字，它下面几步会真的写进参数。")
    nodes.append(_node("N6", "偏置计算", meaning6, evidence=ev6))

    # ---------------- N7 参数落地（用户核心诉求） ----------------
    plan = plan_params(snap)
    applied = _rp.set_many(plan, reason="entropy_drive", node="N7",
                           evidence={"mode": mode, "dominant": dominant, "bias": bias,
                                     "label": emit_label}) if apply else []
    amap = {a.get("name"): a for a in applied}
    ev7: List[str] = []
    params7: List[Dict[str, Any]] = []
    for p in plan:
        a = amap.get(p["name"])
        before = a.get("before") if a else p.get("before")
        after = a.get("after") if a else p.get("after")
        item = {"name": p["name"], "before": before, "after": after,
                "why": p.get("why"), "applied": bool(a.get("applied")) if a else False}
        params7.append(item)
        if abs((_num(after) or 0) - (_num(before) or 0)) < 1e-9:
            ev7.append("%s 保持 %s（%s）" % (p["name"], _fmt_val(before), p.get("why")))
        else:
            ev7.append("%s：%s → %s（%s%s）"
                       % (p["name"], _fmt_val(before), _fmt_val(after), p.get("why"),
                          "，已写入 runtime_params" if item["applied"] else "，本次仅计算未落盘"))
    meaning7 = ("这一步是熵真正影响系统的地方：把 bias 换成具体参数的 before→after。"
                "写入后下游（扫描器 / 演化循环）读到的就是新值，不再读旧常量。")
    nodes.append(_node("N7", "参数落地（熵→真实参数）", meaning7, evidence=ev7, params=params7))

    # ---------------- N8 可优化节点 ----------------
    opt8: List[str] = []
    for k in ("sc", "pe", "eb"):
        c = chans.get(k) or {}
        age = _num(c.get("age_s"))
        if age is not None and age > 300:
            opt8.append("%s 数据陈旧 age=%ss，是本轮解释可信度的第一瓶颈 → 恢复动作：%s"
                        % (_CH_ZH[k], _f(age, 0), _SRC_HINT.get(k, "未登记")))
            if age > 1200:
                opt8.append("%s 已停写 %d 分钟：此时主导判定实际只由剩余通道决定（本轮 dominant=%s），"
                            "全系统 bias 会被压在 1.0，等于扩张预算被冻结——这不是熵算法的问题，"
                            "而是供数循环没在推进" % (_CH_ZH[k], int(age // 60), str(snap.get("dominant") or "-")))
    if (_num(snap.get("history_n")) or 0) < (_num(cfg.get("min_history")) or 12):
        opt8.append("三熵历史仅 %s 条（最低 %s），标度不稳 → 优先补样本"
                    % (_fmt_val(snap.get("history_n")), _fmt_val(cfg.get("min_history"))))
    if not gate.get("available"):
        opt8.append("因果链无样本，bias 未校准")
    if not opt8:
        opt8.append("本轮三通道新鲜、标度就绪、因果门可用，无阻塞节点")
    ev8 = ["瓶颈按「是否影响本轮判定可信度」排序，不按代码行数排序"]
    nodes.append(_node("N8", "可优化节点清单", "这一步回答「下一个该改谁」，而不是把所有模块都列一遍。",
                       evidence=ev8, optimize=opt8))

    return nodes


# --------------------------------------------------------------------------
# 熵 → 参数映射（纯计算，可单独审阅）
# --------------------------------------------------------------------------
def plan_params(snap: Dict[str, Any]) -> List[Dict[str, Any]]:
    """根据真实快照算出参数调整计划（before 取当前真实生效值）。"""
    plan: List[Dict[str, Any]] = []
    if not isinstance(snap, dict) or not snap.get("ok"):
        return plan
    mode = str(snap.get("mode") or "observe")
    bias = _num(snap.get("bias")) or 1.0
    bias = _clamp(bias, 0.5, 2.0)

    def _cur(name: str, default: Any) -> Any:
        return _rp.get(name, default)

    # 1) 扫描宽度 / 提案数：由 mode 决定收紧还是放宽
    base_prop = _num(_cur("V8_SANDBOX_SCAN_MAX_PROPOSALS", 3)) or 3.0
    if mode == "repair":
        new_prop = max(1.0, round(base_prop) - 1)
        why = "mode=repair（执行侧熵上升）→ 先修不扩，提案数收紧 1 个"
    elif mode == "probe":
        new_prop = _clamp(round(base_prop * bias) if base_prop * bias - round(base_prop * bias) >= 0.5
                          else int(base_prop * bias), 1.0, 8.0)
        why = "mode=probe（执行变稳有余量）× bias %.2f → 放宽提案数" % bias
    elif mode == "consolidate":
        new_prop = 1.0
        why = "mode=consolidate（三通道均在常态内）→ 收到 1，先固化不铺开"
    else:
        new_prop = base_prop
        why = "mode=%s 不影响提案数" % mode
    # [RSI-CONTINUOUS 2026-11-14] 连续自迭代下限：常态 consolidate 会把提案数
    # 压到 1，每轮只扫 1 个候选，是「空循环、无实际落盘」的直接成因之一。
    # 连续模式开启时设下限 3，保证每轮有足够候选面（停用连续开关即恢复旧语义）。
    try:
        from backend import config as _cfg_cont
        _cont_on = str(getattr(_cfg_cont, "V8_RSI_CONTINUOUS_ENABLED", 1)) not in (
            "0", "false", "False", "None", "")
    except Exception:  # noqa: BLE001
        _cont_on = True
    if _cont_on and new_prop < 3.0:
        new_prop = 3.0
        why = why + "；连续模式候选配额下限 3"
    plan.append({"name": "V8_SANDBOX_SCAN_MAX_PROPOSALS", "before": base_prop,
                 "after": float(int(new_prop)), "why": why})

    # 2) 历史窗口：think 模式要更多历史支撑
    base_hist = _num(_cur("V8_TRI_ENTROPY_HISTORY_READ", 300)) or 300.0
    if mode == "think":
        new_hist = _clamp(round(base_hist * bias), base_hist, 1200.0)
        why_h = "mode=think（意识熵主导）× bias %.2f → 加长历史窗口" % bias
    else:
        new_hist = base_hist
        why_h = "mode=%s 不改历史窗口" % mode
    plan.append({"name": "V8_TRI_ENTROPY_HISTORY_READ", "before": base_hist,
                 "after": float(int(new_hist)), "why": why_h})

    # 3) 感知窗口：perceive 模式要吸收更多事件
    base_pe = _num(_cur("V8_TRI_PE_WINDOW_EVENTS", 60)) or 60.0
    if mode == "perceive":
        new_pe = _clamp(round(base_pe * bias), base_pe, 600.0)
        why_p = "mode=perceive（感知熵主导）× bias %.2f → 扩大感知窗口" % bias
    else:
        new_pe = base_pe
        why_p = "mode=%s 不改感知窗口" % mode
    plan.append({"name": "V8_TRI_PE_WINDOW_EVENTS", "before": base_pe,
                 "after": float(int(new_pe)), "why": why_p})

    return plan


# --------------------------------------------------------------------------
# 渲染：节点列表 → 全屏可读文本
# --------------------------------------------------------------------------
def render_nodes(nodes: List[Dict[str, Any]], *, width: int = 0) -> str:
    """把节点解释渲染成多行文本（全屏思维链直接用这份）。"""
    out: List[str] = []
    for nd in nodes or []:
        out.append("── [%s] %s" % (nd.get("node"), nd.get("title")))
        if nd.get("meaning"):
            out.append("   含义：%s" % nd["meaning"])
        for e in nd.get("evidence") or []:
            out.append("   依据：%s" % e)
        for p in nd.get("params") or []:
            mark = "已写入" if p.get("applied") else "未落盘"
            if abs((_num(p.get("after")) or 0) - (_num(p.get("before")) or 0)) < 1e-9:
                out.append("   参数：%s 保持 %s（%s）" % (p.get("name"), _fmt_val(p.get("before")), p.get("why")))
            else:
                out.append("   参数：%s  %s → %s  [%s]（%s）"
                           % (p.get("name"), _fmt_val(p.get("before")), _fmt_val(p.get("after")),
                              mark, p.get("why")))
        for o in nd.get("optimize") or []:
            out.append("   可优化：%s" % o)
        out.append("")
    return "\n".join(out).rstrip()


def explain_text(snap: Dict[str, Any], *, apply: bool = False, label: str = "RSI") -> str:
    return render_nodes(build_nodes(snap, apply=apply, emit_label=label))


# --------------------------------------------------------------------------
# 扫描到"某模块要升级"时的解释：为什么升级它、改哪个函数/参数
# --------------------------------------------------------------------------
def explain_upgrade(target: str, reason: str, suggestion: Dict[str, Any],
                    scan_meta: Optional[Dict[str, Any]] = None) -> str:
    """把一个升级提案翻译成"为什么升 / 改哪里 / 改什么"的可读块。

    suggestion 为 self_scan.build_scan_proposal 的 proposed/reason 真实内容。
    """
    sug = suggestion or {}
    meta = scan_meta or {}
    lines: List[str] = []
    lines.append("── [升级判定] %s" % (target or "-"))
    lines.append("   为什么判它要升级：%s" % (reason or "扫描器给出的真实理由为缺失"))
    checks = meta.get("checks") or []
    if checks:
        lines.append("   通过的前置检查：%s" % "、".join(str(c) for c in checks))
    if meta.get("issues"):
        lines.append("   静态检查命中问题：%s" % str(meta.get("issues"))[:500])
    old = sug.get("old_str")
    new = sug.get("new_str")
    if old:
        lines.append("   改动前片段（原文精确匹配）：%s" % str(old).replace("\n", " ⏎ ")[:600])
    if new:
        lines.append("   改动后片段：%s" % str(new).replace("\n", " ⏎ ")[:600])
    if meta.get("n_lines_old") or meta.get("n_lines_new"):
        lines.append("   规模：%s 行 → %s 行" % (meta.get("n_lines_old"), meta.get("n_lines_new")))
    lines.append("   落点：source_code 补丁，写入前须 old_str 在目标文件恰好命中 1 次，"
                 "并先过沙箱验证（py_compile + self_scan_oldstr_hit）")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 自检：命令行直接跑，用来核对解释是否与真实快照一致
# --------------------------------------------------------------------------
def _selftest() -> None:
    try:
        from backend.core import tri_entropy as _te
        snap = _te.snapshot()
    except Exception as exc:  # noqa: BLE001
        print("读取三熵失败：%r" % (exc,))
        return
    print("=== 真实快照摘要 ===")
    print("ok=%s mode=%s dominant=%s bias=%s stale=%s"
          % (snap.get("ok"), snap.get("mode"), snap.get("dominant"),
             snap.get("bias"), snap.get("stale_channels")))
    print()
    print("=== 节点解释（apply=False，不写参数）===")
    print(explain_text(snap, apply=False, label="selftest"))


if __name__ == "__main__":
    _selftest()
