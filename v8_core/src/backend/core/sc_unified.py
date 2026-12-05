"""意识熵 2.0/3.0 × 信息方程：统一数据管道读取器 + 现场接入批准门（批次7，2026-09-24）。

依据《IRE-AGI_V8_意识熵与信息方程综合核查报告.md》差距清单与改善建议落地：

  差距：三套方程各自独立管道（sc_live.jsonl＝熵3.0专属、sc_trace.jsonl＝信息方程专属、
        plugin_sc_equation.jsonl＝插件专属），字段不统一、消费方为 0。
  方案：以 **sc_trace.jsonl 作为合并枢纽**（每轮 append 一条统一记录），
        sc_live.jsonl 继续充当熵3.0"唯一真源"，本模块提供跨管道的统一只读视图。

职责（全部只读，零副作用）：
  1. `unified_trace_fields()`：把一轮 run_epoch 的三套方程读数折算成统一字段块
     （sc_engine3 / sc_theory2 / sc_field / sc_plugin），供 engine 追加进 trace 记录。
  2. `read_unified_trace()` / `read_plugin_report()`：供消费方读取统一读数与信息方程体检结论。
  3. `gate_check()`：现场接入（提示装配/决策调制）前的批准门咨询，复用
     backend/security/approval_gate.py，口径与 epoch_sidecar 一致（off/observe/enforce）。

红线：
  · 不改写任何存量文件；不自己计算 S_c（一律透传真源读数，缺数据即 NO_DATA，禁止 0.0 顶替）。
  · 本模块**不 import** torch / model，可被认知核心与演化引擎以纯 IO 代价调用。
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

_SENTINEL = object()


# ----------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------
def _cfg(name: str, default: Any) -> Any:
    """读配置（取不到一律回退 default，绝不因配置缺失改变行为）。"""
    try:
        from backend import config as _c
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        return default


def root_dir() -> str:
    """工程根目录（backend/core/sc_unified.py -> 上溯三级）。"""
    return os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))


def _abs(rel: str) -> str:
    p = str(rel)
    return p if os.path.isabs(p) else os.path.join(root_dir(), p)


def read_jsonl_tail(rel: str, scan_lines: int = 60) -> List[Dict[str, Any]]:
    """只读一个 jsonl 的尾部 scan_lines 行（损坏行跳过，文件缺失返回 []）。"""
    path = _abs(rel)
    out: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return out
    try:
        from collections import deque as _deque
        tail: "_deque[str]" = _deque(maxlen=max(1, int(scan_lines)))
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    tail.append(line)
        for line in tail:
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(rec, dict):
                out.append(rec)
    except Exception:  # noqa: BLE001
        return out
    return out


def _age_s(rec: Dict[str, Any]) -> Optional[float]:
    try:
        ts = float(rec.get("ts", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if ts <= 0.0:
        return None
    return max(0.0, time.time() - ts)


def freshness(rec: Optional[Dict[str, Any]], max_age_s: float) -> str:
    """三态新鲜度（与 trust_guard 同语义）：REAL / STALE / NO_DATA。"""
    if not isinstance(rec, dict) or not rec:
        return "NO_DATA"
    age = _age_s(rec)
    if age is None:
        return "REAL"          # 无时间戳的历史记录不冒充陈旧，按可用处理
    return "REAL" if age <= max(0.0, float(max_age_s)) else "STALE"


# ----------------------------------------------------------------------
# ① 统一字段块：把一轮 run_epoch 的三套方程读数折算为统一 schema
# ----------------------------------------------------------------------
def unified_trace_fields(log_entry: Dict[str, Any],
                         base_rec: Optional[Dict[str, Any]] = None
                         ) -> Dict[str, Any]:
    """构造统一字段块（纯函数，不改动入参）。

    统一 schema（v8.unified.1，与 sc_live.jsonl 字段名对齐）：
      time / sc / state         —— 与 sc_live.jsonl 完全同名（跨管道可直接检索比较）
      sc_engine3                —— 熵 3.0 工程层（真源＝sc_live.jsonl 最新新鲜样本）
      sc_theory2                —— 熵 2.0 理论层（HyperConsciousnessEntropy 四分量 + β/γ）
      sc_field                  —— 场态/相位流（δS_c/δΨ 真梯度谱系 + 算力预算）
      sc_plugin                 —— 信息方程体检结论摘要（消费侧引用，不复制全量）
    """
    le = log_entry if isinstance(log_entry, dict) else {}
    try:
        if not bool(_cfg("SC_TRACE_UNIFIED_ENABLED", True)):
            return {}
    except Exception:  # noqa: BLE001
        return {}

    live = le.get("live_sc") or {}
    if not isinstance(live, dict):
        live = {}
    le_law = le.get("last_law_evolve") or {}
    if not isinstance(le_law, dict):
        le_law = {}
    fw = le.get("field_wire") or {}
    if not isinstance(fw, dict):
        fw = {}
    fb = le.get("field_budget") or {}
    if not isinstance(fb, dict):
        fb = {}
    pl = le.get("plugin") or {}
    if not isinstance(pl, dict):
        pl = {}

    # E4-D P4（2026-10-02，OBS-2 消歧义）：理论层读数**来源模式**显式标注。
    # chat 回合（stage=chat_turn）的理论层读数系按新鲜度**透传**最近一次真实演化轮
    # 的读数（rec.theory2_passthrough=True），与 engine 演化行的**本回合独立计算**
    # 共用同一条字段路径，极易被误读为"两口径独立计算结果一致"。此处以三态 mode 显式区分：
    #   independent —— 本回合独立计算（engine 演化行；四分量存在）
    #   passthrough —— 透传最近一次真实演化轮读数（chat 行；age_s 为**源数据年龄**，
    #                  非本回合计算时刻，比较/聚合时不得与独立计算值同等对待）
    #   none        —— 本行无理论层读数
    _t2_keys = ("posterior_entropy", "mutual_info", "complexity", "beta", "gamma")
    _t2_has = any(le.get(_k) is not None for _k in _t2_keys)
    _t2_mode = ("none" if not _t2_has
                else ("passthrough" if base_rec.get("theory2_passthrough") else "independent"))
    _t2_age = base_rec.get("theory2_age_s")

    sc2_map = {
        "S_c": le.get("S_c"),
        "posterior_entropy": le.get("posterior_entropy"),
        "mutual_info": le.get("mutual_info"),
        "complexity": le.get("complexity"),
        "beta": le.get("beta"),
        "gamma": le.get("gamma"),
        # 2026-09-25（修复1/3）：理论层熵项量纲口径标注（tau_weighted_sum＝旧口径；
        # lnN_normalized＝修正口径），供展示层与理论层分口径判读，纯追加。
        "entropy_scale": le.get("entropy_scale"),
        # E4-D P4（2026-10-02）：来源模式 + 源数据年龄，与 sc_engine3.age_s 对称，
        # 供消费侧在读取四分量前先判"这条读数是不是本回合独立算出来的"。
        "mode": _t2_mode,
        "age_s": (None if _t2_age is None else round(float(_t2_age), 1)),
    }
    sc_field = {
        "grad_source": le_law.get("grad_source"),
        "sc_state": le_law.get("sc_state"),
        "sc_grad_norm": fw.get("sc_grad_norm"),
        "complex_mode": fw.get("complex_mode"),
        "write_back": fw.get("write_back"),
        "budget_skipped": bool(fb.get("skipped")),
        "budget_reason": fb.get("reason"),
    }
    sc_plugin = {
        "ok": pl.get("ok"),
        "mode": pl.get("mode"),
        "call": pl.get("call"),
        "warnings": list(pl.get("warnings") or [])[:8],
        "warnings_count": len(pl.get("warnings") or []),
    }
    out: Dict[str, Any] = {
        "schema_version": str(_cfg("SC_TRACE_SCHEMA_VERSION", "v8.unified.1")),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        # 与 sc_live.jsonl 同名别名，便于跨管道统一检索（值直接透传真源，不重算）
        "sc": rec_sc(base_rec, fallback=le.get("S_c")),
        "state": str(le.get("live_sc_state") or "NO_DATA"),
        "sc_engine3": {
            "sc": live.get("sc"),
            "state": str(le.get("live_sc_state") or "NO_DATA"),
            "raw": live.get("raw"),
            "raw_cal": live.get("raw_cal"),
            "regime": live.get("regime"),
            "components": live.get("components"),
            "source": live.get("source"),
            "age_s": live.get("age_s"),
            # 2026-09-25（修复3）：显示层标定口径标签（engine3.0 归一区间/标定模式）
            "scale_tag": live.get("scale_tag"),
        },
        "sc_theory2": sc2_map,
        "sc_field": sc_field,
        "sc_plugin": sc_plugin,
    }
    # 2026-09-25（修复3）：分层口径显式标注块（避免 3.0 归一值 vs 2.0 nats 值混读）
    if bool(_cfg("SC_V3_CAL_DISPLAY_SCALE_TAG", True)):
        out["scale_tags"] = {
            "engine3": {"unit": "normalized[0,1]",
                        "cal": live.get("scale_tag"),
                        "truth_source": "memory/evolution/sc_live.jsonl"},
            # E4-D P2（2026-10-02）：三态判定——仅在显式 lnN_normalized /
            # tau_weighted_sum 下标注对应口径；缺失或未知一律置 unknown，
            # 不再默认 nats_tau_weighted（避免二态误标）。
            "theory2": {"unit": ("normalized_lnN"
                                 if le.get("entropy_scale") == "lnN_normalized"
                                 else ("nats_tau_weighted"
                                       if le.get("entropy_scale") == "tau_weighted_sum"
                                       else "unknown")),
                        "entropy_scale": le.get("entropy_scale"),
                        # E4-D P4（2026-10-02，OBS-2）：口径标签同步携带来源模式，
                        # 下游只读 scale_tags 时也不会把透传值当独立计算值。
                        "mode": _t2_mode},
        }
    # E4-D P5（2026-10-02，OBS-3 消歧义）：三口径时效集中视图 + 同帧混态显式标记。
    # 实测三口径时效链相互独立（engine3.age_s 最大 1.3e5 s 而 sc_state 仍为 REAL），
    # 只读数值会误判为"同帧可用"。此处集中暴露各口径 state / age 并给出：
    #   flags.<layer> ∈ {fresh, stale, unknown}
    #   mixed = 同一行内既有 stale 又有 fresh（读数不可直接横向比较）
    # theory2 无 stale 态：其超龄即不透传（mode=none），透传成功即为新鲜（age_s 为源年龄）。
    _e3_state = str(le.get("live_sc_state") or "NO_DATA")
    _e3_age = live.get("age_s")
    _fd_state = sc_field.get("sc_state")

    def _fresh_flag(state: Any) -> str:
        _s = str(state or "").strip()
        if _s in ("", "NO_DATA", "None"):
            return "unknown"
        return "stale" if "STALE" in _s.upper() else "fresh"

    _flags = {
        "engine3": _fresh_flag(_e3_state),
        "theory2": ("unknown" if _t2_mode == "none" else "fresh"),
        "field": _fresh_flag(_fd_state),
    }
    out["freshness"] = {
        "engine3_state": _e3_state,
        "engine3_age_s": _e3_age,
        "theory2_mode": _t2_mode,
        "theory2_age_s": (None if _t2_age is None else round(float(_t2_age), 1)),
        "field_state": _fd_state,
        "flags": _flags,
        "mixed": ("stale" in _flags.values() and "fresh" in _flags.values()),
    }
    return out


def rec_sc(base_rec: Optional[Dict[str, Any]], fallback: Any = None) -> Any:
    """取记录里的 S_c（优先 base_rec.S_c，其次 fallback），缺值返回 None。"""
    if isinstance(base_rec, dict) and base_rec.get("S_c") is not None:
        return base_rec.get("S_c")
    return fallback


# ----------------------------------------------------------------------
# ①-b 修复5（2026-09-25）：认知回合（含 DeepSeek/API 后端）补挂统一管道
# ----------------------------------------------------------------------
def _latest_field_passthrough() -> tuple:
    """只读：取最近一条带场读数（sc_field 非全空）的 sc_trace 统一记录的场数据。

    返回 ({last_law_evolve, field_wire, field_budget}, age_s, source)；无可用记录时
    返回 ({}, None, "NO_DATA")。

    口径纪律（与 sc_theory2 透传同源，P5_SC_FIX2，2026-09-29）：
      · 只接受 sc_field 中至少一项非 None 的记录；
      · 只接受**非透传来源**的记录（field_source 不以 sc_trace.jsonl 开头），避免
        链式透传把旧场数据反复"续期"成新鲜读数（新鲜度必须以真实演化轮时刻计）；
      · 超过 SC_UNIFIED_CHAT_FIELD_MAX_AGE_S 一律不返回（禁止 0.0 顶替）。
    """
    try:
        max_age = float(_cfg("SC_UNIFIED_CHAT_FIELD_MAX_AGE_S", 3600.0) or 0.0)
    except Exception:  # noqa: BLE001
        max_age = 3600.0
    try:
        scan = int(_cfg("SC_TRACE_UNIFIED_SCAN_LINES", 60) or 60)
    except Exception:  # noqa: BLE001
        scan = 60
    rel = str(_cfg("SC_TRACE_LOG", "memory/evolution/sc_trace.jsonl"))
    try:
        tail = read_jsonl_tail(rel, scan_lines=scan)
    except Exception:  # noqa: BLE001
        return {}, None, "NO_DATA"
    for rec in reversed(tail):
        sf = rec.get("sc_field")
        if not isinstance(sf, dict):
            continue
        if all(sf.get(_k) is None for _k in
               ("grad_source", "sc_state", "sc_grad_norm",
                "complex_mode", "write_back")):
            continue
        if str(rec.get("field_source") or "").startswith("sc_trace.jsonl"):
            continue
        age = _age_s(rec)
        if max_age > 0.0 and age is not None and age > max_age:
            continue
        data = {
            "last_law_evolve": {"grad_source": sf.get("grad_source"),
                                "sc_state": sf.get("sc_state")},
            "field_wire": {"sc_grad_norm": sf.get("sc_grad_norm"),
                           "complex_mode": sf.get("complex_mode"),
                           "write_back": sf.get("write_back")},
            "field_budget": {"skipped": bool(sf.get("budget_skipped")),
                             "reason": sf.get("budget_reason")},
        }
        return data, age, "sc_trace.jsonl(passthrough)"
    return {}, None, "NO_DATA"


def append_chat_trace(live_rec: Dict[str, Any],
                      source: str = "entropy.update",
                      backend_info: Optional[Dict[str, Any]] = None,
                      state: Optional[str] = None,
                      field_wire: Optional[Dict[str, Any]] = None,
                      last_law_evolve: Optional[Dict[str, Any]] = None,
                      field_budget: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把一次认知回合的 sc_live 真源读数折算成 v8.unified.1 记录，追加进 sc_trace.jsonl。

    背景（诊断报告 §5）：api 模式回合此前只写 sc_live.jsonl，**不写** sc_trace.jsonl，
    导致统一管道在云端后端下断采（api 回合零记录）。本函数在 sc_live 落盘成功后
    由 entropy._emit_live_sample 调用，使 api 回合与本地链路口径完全一致。

    口径纪律（与 unified_trace_fields 同源）：
      · sc_engine3 取本回合 sc_live 真源读数（不重算）；
      · sc_theory2 四分量**透传**最近一条 sc_trace 的理论层读数（超龄则不透传），
        因认知回合不跑理论层前向，禁止 0.0 顶替；
      · sc_field（P5_SC_FIX2 起不再恒为 None）：优先级
        ① 调用方显式传入本回合场读数（field_wire / last_law_evolve / field_budget）；
        ② 未传入时按 sc_theory2 同口径透传最近一条**非透传来源**的场读数，并以
        field_source / field_age_s 标注（超龄/缺失一律 None，禁止 0.0 顶替）；
      · sc_plugin 在本回合无读数，保持 None（NO_DATA 语义）。

    只读留痕：不改动入参、不改写任何存量记录；失败静默返回 {"skipped": ...}。
    """
    try:
        if not bool(_cfg("SC_TRACE_ENABLED", True)):
            return {"skipped": "trace_disabled"}
        if not bool(_cfg("SC_UNIFIED_CHAT_TRACE_ENABLED", True)):
            return {"skipped": "chat_trace_disabled"}
        if not isinstance(live_rec, dict) or not live_rec:
            return {"skipped": "no_live_rec"}
    except Exception:  # noqa: BLE001
        return {"skipped": "no_config"}

    bi = backend_info if isinstance(backend_info, dict) else {}
    sc_val = live_rec.get("sc")
    st = str(state or live_rec.get("state") or "NO_DATA")

    # ---- sc_theory2 透传（只透传新鲜的理论层读数，超龄/缺失一律 None） ----
    max_age = 3600.0
    try:
        max_age = float(_cfg("SC_UNIFIED_CHAT_THEORY2_MAX_AGE_S", 3600.0))
    except Exception:  # noqa: BLE001
        pass
    t2: Dict[str, Any] = {}
    t2_age: Optional[float] = None
    t2_src = "NO_DATA"
    try:
        prev = read_unified_trace(max_age_s=max_age)
        if prev and isinstance(prev.get("record"), dict):
            _pr = prev["record"].get("sc_theory2") or {}
            for _k in ("posterior_entropy", "mutual_info", "complexity",
                       "beta", "gamma", "entropy_scale"):
                if _pr.get(_k) is not None:
                    t2[_k] = _pr.get(_k)
            t2_age = prev.get("age_s")
            t2_src = "sc_trace.jsonl(passthrough)"
    except Exception:  # noqa: BLE001
        pass

    # ---- sc_field 透传（P5_SC_FIX2，2026-09-29） ----
    # 认知回合不跑场前向（信息场演化发生在 model.forward 且 torch.is_grad_enabled()
    # 的批次内），故本回合无自有场读数。此前一律置 None → chat 回合 sc_field 恒 null，
    # 统一管道在"只对话、无演化轮"时段断采。现按两级口径补齐：
    #   ① 调用方显式传入本回合真实场读数（field_wire / last_law_evolve / field_budget）；
    #   ② 未传入时按 sc_theory2 同一透传纪律，取最近一条**非透传来源**的场读数并
    #      标注 field_source / field_age_s（超龄/缺失一律 None，禁止 0.0 顶替）。
    fw_in: Dict[str, Any] = dict(field_wire) if isinstance(field_wire, dict) else {}
    fw_le: Dict[str, Any] = (dict(last_law_evolve)
                             if isinstance(last_law_evolve, dict) else {})
    fb_in: Dict[str, Any] = dict(field_budget) if isinstance(field_budget, dict) else {}
    field_age: Optional[float] = None
    field_src = "this_turn" if (fw_in or fw_le) else "NO_DATA"
    if not (fw_in or fw_le):
        _pt, _pt_age, _pt_src = _latest_field_passthrough()
        if _pt:
            fw_le = dict(_pt.get("last_law_evolve") or {})
            fw_in = dict(_pt.get("field_wire") or {})
            fb_in = dict(_pt.get("field_budget") or {})
            field_age = _pt_age
            field_src = _pt_src

    le: Dict[str, Any] = {
        # 本回合 S_c 一律取 sc_live 真源读数（禁止重算/顶替）
        "S_c": sc_val,
        "live_sc": {
            "sc": sc_val,
            "raw": live_rec.get("raw"),
            "raw_cal": live_rec.get("raw_cal"),
            "regime": live_rec.get("regime"),
            "components": live_rec.get("components"),
            "source": live_rec.get("source") or source,
            "age_s": 0.0,
            "scale_tag": live_rec.get("scale_tag"),
        },
        "live_sc_state": st,
        "entropy_scale": t2.get("entropy_scale"),
        "posterior_entropy": t2.get("posterior_entropy"),
        "mutual_info": t2.get("mutual_info"),
        "complexity": t2.get("complexity"),
        "beta": t2.get("beta"),
        "gamma": t2.get("gamma"),
        # P5_SC_FIX2：场读数（本回合真读数，或按口径透传的最近一次真实演化轮读数）；
        # 供 unified_trace_fields 折算 sc_field，为空时统一置 None（消费侧按 {} 处理）。
        "field_wire": (fw_in or None),
        "last_law_evolve": (fw_le or None),
        "field_budget": (fb_in or None),
    }
    rec: Dict[str, Any] = {
        "ts": float(live_rec.get("ts") or time.time()),
        "epoch": -1,
        "stage": "chat_turn",
        "channel": "chat",
        "source": str(live_rec.get("source") or source),
        "S_c": sc_val,
        "live_sc": le["live_sc"],
        "live_sc_state": st,
        "entropy_scale": t2.get("entropy_scale"),
        "backend": bi.get("backend"),
        "model": bi.get("model"),
        # 2026-09-25：标注 backend/model 的解析来源（injected_provider /
        # llm_accessor / llm_instance / config_declared / unresolved），
        # 便于排查"标注为空"时究竟是取不到实例还是本就未配置。
        "backend_source": bi.get("backend_source"),
        "logprobs_available": bi.get("logprobs_available"),
        "theory2_passthrough": bool(t2),
        "theory2_age_s": (None if t2_age is None else round(float(t2_age), 1)),
        "theory2_source": t2_src,
        # P5_SC_FIX2：场读数来源标注（this_turn=本回合真读数 /
        # sc_trace.jsonl(passthrough)=透传最近一次真实演化轮读数 / NO_DATA=无可用读数）
        "field_passthrough": field_src.startswith("sc_trace.jsonl"),
        "field_age_s": (None if field_age is None else round(float(field_age), 1)),
        "field_source": field_src,
    }
    try:
        uni = unified_trace_fields(le, rec)
        if uni:
            rec.update(uni)
    except Exception as _uerr:  # noqa: BLE001
        rec["unified_error"] = f"{type(_uerr).__name__}: {_uerr}"[:120]

    try:
        rel = str(_cfg("SC_TRACE_LOG", "memory/evolution/sc_trace.jsonl"))
        path = _abs(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception as exc:  # noqa: BLE001 —— 留痕失败绝不影响主链路
        return {"skipped": "error", "error": f"{type(exc).__name__}: {exc}"[:120]}

    _maybe_trim_chat_trace(path)
    return {"ok": True, "path": path, "channel": "chat"}


def _maybe_trim_chat_trace(path: str) -> None:
    """体量超阈值时滚动裁剪 sc_trace.jsonl（保留尾部 KEEP 行）；失败静默。

    仅在文件字节数超过 SC_UNIFIED_CHAT_TRACE_MAX_BYTES 时才触发，避免每轮重写。
    """
    try:
        limit = int(_cfg("SC_UNIFIED_CHAT_TRACE_MAX_BYTES", 8388608) or 8388608)
        if limit <= 0:
            return
        if os.path.getsize(path) <= limit:
            return
        keep = max(200, int(_cfg("SC_UNIFIED_CHAT_TRACE_KEEP", 2000) or 2000))
        from collections import deque as _deque
        tail: "_deque[str]" = _deque(maxlen=keep)
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if line.strip():
                    tail.append(line if line.endswith("\n") else line + "\n")
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(tail)
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------
# ② 消费侧读取：统一 trace / 信息方程体检结论
# ----------------------------------------------------------------------
def read_unified_trace(max_age_s: float = 3600.0,
                       scan_lines: int = 60) -> Dict[str, Any]:
    """读 sc_trace.jsonl 最新一条带统一字段（sc_theory2）的记录。

    返回 {record, age_s, state, source, role, decision_usable}；无数据返回 {}。
    **本函数是观察面，不是决策面**：role 恒为 observe_only、
    decision_usable 恒为 False——决策熵唯一真源是 sc_live（memory/evolution/
    sc_live.jsonl）。任何决策/目标生成链路若拿本函数结果当 S_c 用，即为
    已下线的降级旁路，须改为读 sc_live。禁止 0.0 顶替缺值。
    """
    rel = str(_cfg("SC_TRACE_LOG", "memory/evolution/sc_trace.jsonl"))
    scan = int(_cfg("SC_TRACE_UNIFIED_SCAN_LINES", scan_lines) or scan_lines)
    for rec in reversed(read_jsonl_tail(rel, scan_lines=scan)):
        if not isinstance(rec.get("sc_theory2"), dict):
            continue
        age = _age_s(rec)
        state = freshness(rec, max_age_s)
        return {"record": rec, "age_s": age, "state": state,
                "source": "sc_trace.jsonl",
                "role": "observe_only", "decision_usable": False}
    return {}


def read_plugin_report(max_age_s: float = 3600.0,
                       scan_lines: int = 50) -> Dict[str, Any]:
    """读信息方程插件旁路日志最新一条体检结论（只读）。"""
    rel = str(_cfg("PLUGIN_INFO_EQUATION_LOG",
                   "memory/evolution/plugin_sc_equation.jsonl"))
    scan = int(_cfg("PLUGIN_INFO_EQUATION_SCAN_LINES", scan_lines) or scan_lines)
    tail = read_jsonl_tail(rel, scan_lines=scan)
    if not tail:
        return {}
    rec = tail[-1]
    age = _age_s(rec)
    return {"report": rec, "age_s": age, "state": freshness(rec, max_age_s),
            "ok": bool(rec.get("ok", False)),
            "warnings": list(rec.get("warnings") or []),
            "mode": rec.get("mode"), "call": rec.get("call")}


# ----------------------------------------------------------------------
# ③ 现场接入批准门（off / observe / enforce，口径与 epoch_sidecar 一致）
# ----------------------------------------------------------------------
def gate_check(mode: str, tool: str, arguments: Dict[str, Any],
               ttl_s: float = 3600.0, log_rel: Optional[str] = None,
               enabled: bool = True) -> Dict[str, Any]:
    """咨询批准门。

    返回 {consulted, mode, allow, decision, risk, basis, error?}。
    安全语义：off＝放行；observe＝只体检留痕、放行；enforce＝真实批准，
    取不到门实例时 **fail-safe deny**（allow=False），绝不"无门即放行"。
    """
    m = str(mode or "off").strip().lower()
    if not enabled:
        return {"consulted": False, "mode": "disabled", "allow": True,
                "basis": "gate_disabled"}
    if m == "off":
        return {"consulted": False, "mode": "off", "allow": True,
                "basis": "gate_off"}

    action = {"tool": str(tool or "sc_unified_gate"), "arguments": dict(arguments or {})}
    risk = "unknown"
    gate_err: Optional[str] = None
    _ag = None
    try:
        from backend.security import approval_gate as _ag_mod
        _ag = _ag_mod
        clz = _ag.classify(action) or {}
        risk = str(clz.get("risk") or "medium")
    except Exception as exc:  # noqa: BLE001
        gate_err = f"{type(exc).__name__}: {exc}"

    if m != "enforce":
        out: Dict[str, Any] = {
            "consulted": True, "mode": "observe", "allow": True, "risk": risk,
            "would_decision": ("approval_required"
                               if risk in ("high", "medium", "critical") else "auto"),
            "basis": "observe_only", "ts": time.time(),
        }
        if gate_err:
            out["error"] = gate_err
        _gate_append(log_rel, out)
        return out

    gate = None
    strict = False
    try:
        from backend.defense.orchestrator import DefenseOrchestrator
        core = getattr(DefenseOrchestrator.get_instance(), "core", None)
        immune = getattr(core, "immune", None)
        gate = getattr(immune, "gate", None)
        try:
            strict = bool(immune.is_strict_mode())
        except Exception:  # noqa: BLE001
            strict = False
    except Exception:  # noqa: BLE001
        gate = None
    if gate is None and _ag is not None:
        try:
            gate = _ag.ApprovalGate()
        except Exception as exc:  # noqa: BLE001
            gate_err = f"{type(exc).__name__}: {exc}"

    if gate is None:
        out = {"consulted": True, "mode": "enforce", "allow": False,
               "decision": "deny", "risk": risk, "strict": strict,
               "basis": "gate_unavailable", "ts": time.time(),
               "error": gate_err or "no_gate_instance"}
    else:
        try:
            res = gate.request_approval(action, risk, strict_mode=strict) or {}
            allow = bool(res.get("allow", res.get("approved", False)))
            out = {"consulted": True, "mode": "enforce", "allow": allow,
                   "decision": "allow" if allow else "deny", "risk": risk,
                   "strict": strict, "basis": "approval_result",
                   "ts": time.time()}
        except Exception as exc:  # noqa: BLE001
            out = {"consulted": True, "mode": "enforce", "allow": False,
                   "decision": "deny", "risk": risk, "strict": strict,
                   "basis": "gate_exception", "ts": time.time(),
                   "error": f"{type(exc).__name__}: {exc}"[:160]}
    _gate_append(log_rel, out, tool=str(tool or ""))
    return out


def _gate_append(log_rel: Optional[str], out: Dict[str, Any],
                 tool: str = "") -> None:
    """门留痕（append-only，失败静默——留痕失败绝不影响主链路）。"""
    if not log_rel:
        return
    try:
        path = _abs(str(log_rel))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = dict(out)
        rec["ts_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
        rec["source"] = "sc_unified.gate"
        if tool:
            rec["gate_tool"] = tool
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception:  # noqa: BLE001
        pass


def schema_map() -> Dict[str, Any]:
    """统一 schema 映射表（供离线复算/报告引用，只读常量）。"""
    return {
        "version": str(_cfg("SC_TRACE_SCHEMA_VERSION", "v8.unified.1")),
        "hub": str(_cfg("SC_TRACE_LOG", "memory/evolution/sc_trace.jsonl")),
        "sources": {
            "sc_engine3": "memory/evolution/sc_live.jsonl（熵3.0 工程层，唯一真源）",
            "sc_theory2": "HyperConsciousnessEntropy（熵2.0 理论层，β/γ 锚定）",
            "sc_field": "FieldConsciousnessEntropy 相位流/真梯度谱系（field_wire）",
            "sc_plugin": "plugin_sc_equation.jsonl（信息方程体检结论）",
        },
        "shared_fields": ["time", "sc", "state", "components", "regime", "source"],
    }


__all__ = ["unified_trace_fields", "read_unified_trace", "read_plugin_report",
           "gate_check", "schema_map", "read_jsonl_tail", "freshness",
           "append_chat_trace", "root_dir"]
