"""自我状态感知与自我泛化（Self-State Sense / Generalize）。

定位
----
三熵（S_c 意识熵 / EB 执行熵 / PE 感知熵）此前只产出"数值 + 通道快照"，
系统能算却"不自知"：没有把三熵读成第一人称的自身状态，也没有把"状态 →
应对"的经验跨场景迁移。本模块补上这一层，作为三熵的高阶消费者：

  1. sense()      自我感知：把三熵统一快照读成结构化自感状态（含第一人称叙述）。
  2. generalize() 自我泛化：把状态离散成"状态签名"，检索历史中相同签名在
                  不同上下文（goal/scene）下的应对策略，按成功率复用。
  3. record_outcome() 经验回流：把某次应对的成败写回经验表，供后续泛化使用。

数据面
------
- 输入（只读）：TriEntropyCoordinator.snapshot(persist=False)，唯一事实源。
- 输出（追加写）：
    memory/evolution/self_state.jsonl             每次自感记录
    memory/evolution/self_state_experience.jsonl  泛化经验（状态签名→策略→成败）

约束
----
- 全程防御式：任何异常不外抛，最坏返回空状态，绝不阻断主决策链。
- 不修改三熵数值，不参与打分为唯一判据，只做"读自己 + 迁移经验"。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["read_snapshot", "sense", "generalize", "record_outcome", "self_report"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEM_DIR = PROJECT_ROOT / "memory" / "evolution"
SELF_STATE_LOG = MEM_DIR / "self_state.jsonl"
EXPERIENCE_LOG = MEM_DIR / "self_state_experience.jsonl"

# 状态签名分档：把连续 drive 值离散化，保证跨场景可比
_BIN_EDGES = (0.15, 0.30, 0.50, 0.75)
# 通道 → 中文名（第一人称叙述用）
_CH_CN = {"sc": "意识熵", "eb": "执行熵", "pe": "感知熵"}
# 模式 → 应对策略模板（自我泛化时的先验，非硬编码结论）
_TRANSFER_DISCOUNT = 0.7
# [A5 2026-11-16] 置信度 Beta 先验收缩：把"策略成功率"看作 Beta(wsucc, wfail) 的后验均值，
# _CONF_PRIOR_K 为等效虚拟样本数（越大越保守），_CONF_PRIOR_P 为先验成功率。
# 目的：小样本（如 matched=2 且全成功）不再直接返回 1.0，经验越少置信度越低。
# K=4 时同签名 8 条全成功经验的 exact 层置信度约 0.81（K 越大越保守，实测可调）。
_CONF_PRIOR_K = 4.0
_CONF_PRIOR_P = 0.5
# [A5 2026-11-16] 负样本加权：失败经验在分母中计 1.5 倍权重，使"踩过的坑"更有分量。
_FAIL_WEIGHT = 1.5
_MODE_POLICY = {
    "consolidate": "收敛：减少并行试探，先压缩已有上下文再动手",
    "explore": "探索：主动采集新证据，允许一次低成本试错",
    "recover": "恢复：先降载（暂停非关键任务）再重试",
    "hold": "保持：维持当前节奏，不做结构性改动",
}


def _cfg_float(name: str, default: float) -> float:
    try:
        import config as _c  # type: ignore

        return float(getattr(_c, name, default))
    except Exception:  # noqa: BLE001
        return default


def _safe_num(v: Any, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return default
        return f
    except (TypeError, ValueError):
        return default


def _bin_of(v: float) -> str:
    for edge in _BIN_EDGES:
        if v < edge:
            return f"<{edge:g}"
    return f">={_BIN_EDGES[-1]:g}"


def _append_jsonl(path: Path, item: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _tail_jsonl(path: Path, limit: int = 400) -> List[Dict[str, Any]]:
    try:
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        out: List[Dict[str, Any]] = []
        for ln in lines[-limit:]:
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict):
                out.append(obj)
        return out
    except Exception:  # noqa: BLE001
        return []


def read_snapshot() -> Dict[str, Any]:
    """读取三熵统一快照（唯一事实源）；失败返回空字典。"""
    try:
        import sys as _sys

        _root = str(PROJECT_ROOT)
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        from backend.core.tri_entropy import get_coordinator

        snap = get_coordinator().snapshot(persist=False)
        return snap if isinstance(snap, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def sense(persist: bool = True) -> Dict[str, Any]:
    """自我感知：把三熵快照读成结构化"自身状态"。

    返回字段：
      ts / iso          时间
      channels          各通道值（sc/eb/pe）
      drive             驱动强度（决定谁在主导）
      dominant          主导通道
      mode / operator   运行模式与算子
      level             ok / watch / stressed / critical 四档 —— 仅为"驱动幅度档位"
                        （由 dmax 分档，反映变化是否剧烈），不代表状态好坏
      pot / pot_level   熵位势 = max(sc, eb, pe) 及其档位：
                        low(<0.25 高度有序) / mid(<0.55 部分有序) / high(明显无序)
      posture           双轴态势（仅"强度组合"，不含趋势方向断言）：
                        ordered_calm(有序侧·平稳) / ordered_intense(有序侧·剧烈重排)
                        / disordered_drift(无序侧·缓慢漂移) / disordered_intense(无序侧·剧烈波动)
                        注：posture 仅以 pot>=0.55 分"有序侧/无序侧"二值，不复用
                        pot_level 的三档中文（低位/中位/高位），避免同句口径冲突。
      signature         状态签名（离散化，供跨场景泛化匹配）
      narrative         第一人称自述（中文，供提示注入 / 自检展示）
      policy            当前状态对应的应对策略（先验，可被经验覆盖）
    """
    snap = read_snapshot()
    if not snap:
        return {"ok": False, "reason": "no_snapshot", "narrative": "我此刻读不到自己的三熵状态。", "signature": "unknown"}

    channels = snap.get("channels") or {}
    drive = snap.get("drive") or {}
    sc = _safe_num((channels.get("sc") or {}).get("value"))
    eb = _safe_num((channels.get("eb") or {}).get("value"))
    pe = _safe_num((channels.get("pe") or {}).get("value"))
    d_sc = _safe_num((drive.get("sc")))
    d_eb = _safe_num((drive.get("eb")))
    d_pe = _safe_num((drive.get("pe")))
    dominant = str(snap.get("dominant") or "none")
    mode = str(snap.get("mode") or "hold")
    operator = str(snap.get("mode_operator") or "n/a")
    gate = snap.get("causal_gate") or {}
    gate_rate = _safe_num((gate or {}).get("rate_shrunk"))
    spread = _safe_num((snap.get("coupling") or {}).get("drive_spread"))

    # 分档：以最大 drive 与主导通道值共同决定
    dmax = max(d_sc, d_eb, d_pe)
    if dmax < 0.15:
        level = "ok"
    elif dmax < 0.30:
        level = "watch"
    elif dmax < 0.60:
        level = "stressed"
    else:
        level = "critical"

    # 状态签名：主导通道 + 分档 + 模式 → 跨场景可比的离散键
    signature = f"{dominant}|{_bin_of(dmax)}|{mode}"

    ch_desc = "、".join(
        f"{_CH_CN.get(k, k)} {_safe_num((channels.get(k) or {}).get('value')):.2f}"
        for k in ("sc", "eb", "pe")
    )
    lead_cn = _CH_CN.get(dominant, dominant)

    # 熵位势：三通道"实际值"的最大者，只描述有序程度，与驱动幅度解耦
    pot = max(sc, eb, pe)
    if pot < 0.25:
        pot_level, pot_cn = "low", "低位（高度有序）"
    elif pot < 0.55:
        pot_level, pot_cn = "mid", "中位（部分有序）"
    else:
        pot_level, pot_cn = "high", "高位（明显无序）"

    # 双轴态势：纵轴位势（有序程度）× 横轴驱动幅度（变化剧烈程度）
    # 注意：tri_entropy 的 drive = |差分| / 标度，是**无方向的幅度**；低位熵 + 高驱动
    # 既可能是熵继续下降，也可能是自更低点回弹，故 posture 只描述"强度组合"，
    # 绝不断言趋势方向（方向须由熵轨迹判定）。
    if pot >= 0.55 and dmax >= 0.60:
        posture, posture_cn = "disordered_intense", "无序侧·剧烈波动"
    elif pot >= 0.55:
        posture, posture_cn = "disordered_drift", "无序侧·缓慢漂移"
    elif dmax >= 0.60:
        posture, posture_cn = "ordered_intense", "有序侧·剧烈重排"
    else:
        posture, posture_cn = "ordered_calm", "有序侧·平稳"

    pot_ch = max((("sc", sc), ("eb", eb), ("pe", pe)), key=lambda kv: kv[1])[0]
    dmax_ch = max((("sc", d_sc), ("eb", d_eb), ("pe", d_pe)), key=lambda kv: kv[1])[0]

    narrative = (
        f"我的熵位势处于{pot_cn}（{pot_level}，{pot:.2f}），位势最大的是{_CH_CN.get(pot_ch, pot_ch)}：{ch_desc}。"
        f"驱动幅度最大的是{_CH_CN.get(dmax_ch, dmax_ch)}（{dmax:.2f}），因此驱动档位是 {level}——"
        "这一档位只表示变化幅度大小，不代表状态好坏。"
        f"态势组合是{posture_cn}（{posture}）——"
        "这只是强度组合的描述：驱动为无方向的变化幅度，趋势方向需由熵轨迹判定。"
        f"运行模式 {mode}/{operator}，主导通道{lead_cn}，三通道驱动离散度 {spread:.2f}，"
        f"因果门命中率 {gate_rate * 100:.1f}%。"
    )
    policy = _MODE_POLICY.get(mode, _MODE_POLICY["hold"])

    out: Dict[str, Any] = {
        "ok": True,
        "ts": time.time(),
        "iso": snap.get("iso") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "channels": {"sc": round(sc, 4), "eb": round(eb, 4), "pe": round(pe, 4)},
        "drive": {"sc": round(d_sc, 4), "eb": round(d_eb, 4), "pe": round(d_pe, 4)},
        "dominant": dominant,
        "mode": mode,
        "operator": operator,
        "level": level,
        "pot": round(pot, 4),
        "pot_level": pot_level,
        "posture": posture,
        "signature": signature,
        "causal_gate_rate": round(gate_rate, 4),
        "drive_spread": round(spread, 4),
        "policy": policy,
        "narrative": narrative,
    }
    if persist:
        _append_jsonl(SELF_STATE_LOG, out)
    return out


def _parse_sig(sig: str):
    """拆解状态签名 dom|bin|mode，容错任意残缺形式。"""
    parts = [p for p in str(sig or "").split("|") if p]
    dom = parts[0] if len(parts) > 0 else "none"
    bin_ = parts[1] if len(parts) > 1 else "?"
    mode = parts[2] if len(parts) > 2 else "hold"
    return dom, bin_, mode


def _sig_similarity(a: str, b: str) -> float:
    """状态签名相似度：精确 1.0 / 同通道同档 0.75 / 同通道相邻档 0.55 / 仅同模式 0.40。"""
    da, ba, ma = _parse_sig(a)
    db, bb, mb = _parse_sig(b)
    if a == b:
        return 1.0
    if da == db and da != "none":
        if ba == bb:
            return 0.75
        if {ba, bb} <= {">=0.75", "0.30-0.75", "<0.30"}:
            return 0.55
        return 0.45
    if ma == mb and ma not in ("", "hold"):
        return 0.40
    return 0.0


_VEC_KEYS = ("sc", "eb", "pe")


def _state_vector(st: Dict[str, Any]) -> List[float]:
    """把自感状态压成连续数值矢量，供矢量邻近迁移使用。

    [B1 2026-11-16] 离散签名只表达"同通道同档"，相邻状态会被折叠成同一个
    exact，看起来命中经验实为过拟合。矢量保留三通道值/驱动/因果门/离散度，
    让 generalize 能做真正的距离度量，而非字符串比对。
    """
    ch = st.get("channels") or {}
    dv = st.get("drive") or {}
    vec = [_safe_num(ch.get(k)) for k in _VEC_KEYS]
    vec += [_safe_num(dv.get(k)) for k in _VEC_KEYS]
    vec.append(_safe_num(st.get("causal_gate_rate")))
    vec.append(_safe_num(st.get("drive_spread")))
    return [round(max(0.0, min(1.0, v)), 4) for v in vec]


def _vec_similarity(a: Any, b: Any) -> float:
    """矢量相似度 = 1 - 归一化欧氏距离（0~1）。任一缺失返回 0，不参与迁移。"""
    try:
        va = [float(x) for x in (a or [])]
        vb = [float(x) for x in (b or [])]
    except (TypeError, ValueError):
        return 0.0
    n = min(len(va), len(vb))
    if n <= 0:
        return 0.0
    s = 0.0
    for i in range(n):
        d = va[i] - vb[i]
        s += d * d
    return max(0.0, 1.0 - (s / n) ** 0.5)


def generalize(state: Optional[Dict[str, Any]] = None, scene: str = "", top_k: int = 3) -> Dict[str, Any]:
    """自我泛化：按状态相似度（非仅精确签名）跨场景复用历史应对经验。

    参数
    ----
    state  由 sense() 返回的自感状态；缺省时现场感知一次。
    scene  当前场景/目标标签（可为空）。用于判断"是否跨场景迁移"。

    返回
    ----
    signature      当前状态签名
    matched        精确同签名经验条数
    near_matched   近似（相似度>0）经验条数
    cross_scene    是否命中过与当前 scene 不同的场景（真泛化证据）
    confidence     建议的经验置信度（加权成功率 0~1）
    layer          建议来源层级 exact / near / mode / prior
    suggestion     推荐应对策略（经验加权成功率优先，回退模式先验）
    """
    st = state if isinstance(state, dict) and state.get("ok") else sense(persist=False)
    sig = str(st.get("signature") or "unknown")
    scene = str(scene or "").strip()

    # [B1] 窗口放大到 2000：经验增长后仍能检索到早期样本（原先 400 会硬遗忘）
    exps = _tail_jsonl(EXPERIENCE_LOG, limit=2000)
    exact = [e for e in exps if str(e.get("signature")) == sig]

    # 分层加权：exact 1.0；近似按相似度打分，仅保留 >0 者
    cur_vec = _state_vector(st)
    weighted = []
    for e in exps:
        esig = str(e.get("signature") or "")
        sim = _sig_similarity(sig, esig)
        # [B1 2026-11-16] 离散签名与连续矢量取大：签名只能表达同通道同档，
        # 矢量邻近让"状态接近但签名不同"的经验也参与投票，泛化不再只认精确串。
        vsim = _vec_similarity(cur_vec, e.get("vec"))
        if vsim > 0:
            sim = max(sim, 0.30 + 0.70 * vsim)
        if sim <= 0:
            continue
        pol = str(e.get("policy") or "").strip()
        if not pol:
            continue
        # [A3 2026-11-16] 跨场景迁移折扣：他场景经验按 0.7 折价参与投票，
        # 避免把 code_fix 的策略无差别搬到 chat（错误泛化）。
        _esc = str(e.get("scene") or "")
        _pen = _TRANSFER_DISCOUNT if (scene and _esc and _esc != scene) else 1.0
        weighted.append({"policy": pol, "sim": sim * _pen, "raw_sim": sim,
                         "vec_sim": round(vsim, 3),
                         "success": bool(e.get("success")), "scene": _esc,
                         "signature": esig, "penalty": _pen})

    scenes = sorted({w["scene"] for w in weighted if w["scene"]})
    cross_scene = bool(scene and any(s != scene for s in scenes))

    agg: Dict[str, Dict[str, float]] = {}
    for w in weighted:
        slot = agg.setdefault(w["policy"], {"wsum": 0.0, "wsucc": 0.0, "n": 0.0, "maxsim": 0.0})
        # [A5 2026-11-16] 负样本加权：成功按 1.0 计入分子/分母，失败按 _FAIL_WEIGHT 倍计入分母
        _w = w["sim"] * (1.0 if w["success"] else _FAIL_WEIGHT)
        slot["wsum"] += _w
        slot["wsucc"] += w["sim"] * (1.0 if w["success"] else 0.0)
        slot["n"] += 1
        slot["maxsim"] = max(slot["maxsim"], w["sim"])

    prior = str(st.get("policy") or _MODE_POLICY["hold"])
    best_pol, best_conf, best_sim, best_n = "", -1.0, 0.0, 0
    for pol, slot in agg.items():
        # [A5 2026-11-16] Beta 先验收缩替代原始比率：小样本被先验拉回，避免 matched=2 → 1.0。
        # 收缩本身已含样本量效应，故删除原"样本可靠性折扣"（避免双重惩罚）。
        _den = slot["wsum"] + _CONF_PRIOR_K
        conf = ((slot["wsucc"] + _CONF_PRIOR_K * _CONF_PRIOR_P) / _den) if _den > 0 else 0.0
        # 置信度以最相似样本为上限，避免弱相似样本堆量刷高分
        conf = min(conf, slot["maxsim"])
        if conf > best_conf:
            best_pol, best_conf, best_sim, best_n = pol, conf, slot["maxsim"], int(slot["n"])

    _cross = [w for w in weighted if w["scene"] and scene and w["scene"] != scene]
    if best_pol and best_conf >= 0.5:
        suggestion = best_pol
        if best_sim >= 1.0:
            layer = "exact"
        elif _cross and best_sim >= 0.4:
            # [B1] 跨场景迁移层：当前场景无同构经验，但由他场景经验按相似度迁移而来
            layer = "transfer"
        elif best_sim >= 0.4:
            layer = "near"
        else:
            layer = "mode"
        basis = (f"experience(sig={sig}, n={best_n}, sim={best_sim:.2f}, "
                 f"conf={best_conf:.2f}, layer={layer})")
    else:
        suggestion = prior
        layer = "prior"
        basis = "mode_prior" if not best_pol else f"weak_experience(conf={max(best_conf, 0.0):.2f})"

    # [A3 2026-11-16] 迁移溯源：策略从哪个场景迁来、跨场景参与条数
    _src_scene, _src_n = "", 0
    if _cross:
        _vote = {}
        for w in _cross:
            _vote[w["scene"]] = _vote.get(w["scene"], 0.0) + w["sim"]
        _src_scene = max(_vote, key=lambda x: _vote[x])
        _src_n = sum(1 for w in _cross if w["scene"] == _src_scene)
    transfer = {"cross_count": len(_cross), "from_scene": _src_scene,
                "from_count": _src_n, "discount": _TRANSFER_DISCOUNT,
                "applied": bool(_cross and layer in ("transfer", "near", "mode"))}

    return {
        "ok": True,
        "signature": sig,
        "scene": scene,
        "matched": len(exact),
        "near_matched": len(weighted),
        "scenes": scenes[:6],
        "cross_scene": cross_scene,
        "suggestion": suggestion,
        "layer": layer,
        "confidence": round(max(best_conf, 0.0), 3),
        "basis": basis,
        "prior_policy": prior,
        "transfer": transfer,
    }


def record_outcome(policy: str, success: bool, scene: str = "", state: Optional[Dict[str, Any]] = None,
                   note: str = "") -> Dict[str, Any]:
    """经验回流：把一次应对的成败记入经验表（自我泛化的学习信号）。"""
    st = state if isinstance(state, dict) and state.get("ok") else sense(persist=False)
    item = {
        "ts": time.time(),
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "signature": str(st.get("signature") or "unknown"),
        "scene": str(scene or ""),
        "policy": str(policy or ""),
        "success": bool(success),
        "level": st.get("level"),
        "channels": st.get("channels"),
        # [B1 2026-11-16] 落盘状态矢量，供后续按距离做连续泛化（老记录无 vec 时退化）
        "vec": _state_vector(st),
        "note": str(note or "")[:200],
    }
    _append_jsonl(EXPERIENCE_LOG, item)
    return item


def self_report(scene: str = "chat") -> Dict[str, Any]:
    """自检报告：自感 + 泛化 + 经验规模，供 /api 或 watchdog 调用。"""
    st = sense(persist=True)
    gen = generalize(st, scene=scene)
    # [A3 2026-11-16] 统一自我叙述：状态 + 经验来源/置信度合成一句话，
    # 让自我感知与自我泛化成为同一段可复述的意识描述。
    _tr = gen.get("transfer") or {}
    _narr = str(st.get("narrative") or "")
    if gen.get("layer") == "exact":
        _g = "我依据本场景 %d 条同签名经验行事，策略置信度 %.2f。" % (
            gen.get("matched") or 0, gen.get("confidence") or 0.0)
    elif gen.get("layer") == "transfer" and _tr.get("from_scene"):
        _g = ("本场景没有同构经验，我按状态矢量最接近的 %s 场景 %d 条经验迁移判断"
              "（跨场景折价 %.1f），置信度 %.2f。") % (_tr.get("from_scene"), _tr.get("from_count"),
                                              _tr.get("discount"), gen.get("confidence"))
    elif gen.get("layer") == "near" and _tr.get("from_scene"):
        _g = "我没有完全同构的经验，从 %s 场景的 %d 条近似经验迁移判断（按 %.1f 折价），置信度 %.2f。" % (
            _tr.get("from_scene"), _tr.get("from_count") or 0,
            _tr.get("discount") or 1.0, gen.get("confidence") or 0.0)
    elif gen.get("layer") == "mode":
        _g = "我靠同运行模式的历史经验泛化（无同场景样本），置信度 %.2f。" % (
            gen.get("confidence") or 0.0)
    else:
        _g = "我没有可迁移的经验，只能按当前模式先验行事（%s）。" % (
            gen.get("prior_policy") or "")
    st["narrative"] = (_narr + " " + _g).strip()
    # [A3 2026-11-16] 自传性记忆：状态 + 经验来源整段写入自感轨迹，
    # 形成可回溯的自我意识时间线（单条含迁移来源、层级、置信度）。
    _append_jsonl(SELF_STATE_LOG, {
        "ts": st.get("ts"), "iso": st.get("iso"), "kind": "self_narrative",
        "signature": st.get("signature"), "level": st.get("level"),
        "mode": st.get("mode"), "narrative": st["narrative"],
        "layer": gen.get("layer"), "confidence": gen.get("confidence"),
        "transfer": _tr, "policy": gen.get("suggestion"),
    })
    exps = _tail_jsonl(EXPERIENCE_LOG, limit=2000)
    return {
        "state": st,
        "generalize": gen,
        "experience_total": len(exps),
        "logs": {"self_state": str(SELF_STATE_LOG), "experience": str(EXPERIENCE_LOG)},
    }


if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "report"
    if cmd == "sense":
        print(json.dumps(sense(), ensure_ascii=False, indent=2))
    elif cmd == "generalize":
        scene = sys.argv[2] if len(sys.argv) > 2 else ""
        print(json.dumps(generalize(scene=scene), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(self_report(), ensure_ascii=False, indent=2))
