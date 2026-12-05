#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""entropy_review —— 熵复盘引擎 / 熔断闸门 v1.0.0（2026-11-17）

定位
----
`observer_audit` 只做**只读判定**（五形态，不侵入执行链）；本模块把判定转成
**结构化复盘 JSON + 机器可执行约束**，并为 RSI 主循环提供 `before_round()` 闸门，
实现「熔断即复盘」：空转达阈值 → 暂停空转式迭代 → 熵复盘 → 约束写入下一轮开工条件
→ 满足约束后按约束恢复（不静默跳过、不永久停机）。

铁律（本模块自证，不得放宽）
--------------------------
1. 判定输入**只**来自 observer_audit 的只读采集（文件系统时间关系 + 白名单数值字段）。
   不读 status / ok / running / degraded / last_changed 等自述字段，不使用任何
   LLM 自评、不使用任何"我觉得"式结论。
2. 复盘输出必须为 JSON；每条根因/动作/约束都带 evidence（具体数值或文件时间关系），
   禁止散文式自述。
3. 三道防误伤保护全部基于硬数据：
   ① 用户活跃期不熔断 —— 依据**真实认知帧帧龄/增量**（非对话内容、非自述）；
   ② 冷启动宽限期 —— 依据进程/循环启动时刻与当前时刻之差；
   ③ 连续误判自动降级为仅报警 —— 误判定义为「熔断保持期内出现新的真实认知帧」，
      降级状态落盘 `entropy_review/downgrade.json`，可被 GUI/巡检直接读到。
4. 输出目录仅 `entropy_review/`；禁止写 data/、memory/evolution/、logs/security/。
5. 不提供任何"强制通过/跳过判定"的开关；降级只降到"仅报警"，不降到"判定放行"。

CLI
---
    python -m backend.entropy_review --review --pretty
    python -m backend.entropy_review --status
    python -m backend.entropy_review --before-round
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
__all__ = ["review", "before_round", "assert_no_iteration_claim", "status", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = PROJECT_ROOT / "entropy_review"
REVIEWS_DIR = OUT_DIR / "reviews"
STATE_FILE = OUT_DIR / "state.json"
LATEST_FILE = OUT_DIR / "latest.json"
CONSTRAINTS_FILE = OUT_DIR / "constraints_active.json"
EVENTS_FILE = OUT_DIR / "events.jsonl"
DOWNGRADE_FILE = OUT_DIR / "downgrade.json"

#: 禁止写入的目录前缀（相对项目根）。只拒写，不影响读。
FORBIDDEN_OUT_PREFIX = ("data/", "memory/evolution/", "logs/security/")

ENGINE: Dict[str, Any] = {
    "name": "entropy_review",
    "version": "1.0.0",
    "rule_based": True,
    "llm_self_eval_used": False,
    "decided_by": "arithmetic_on_observer_hard_metrics",
}

#: 触发熔断的形态（HEALTHY/DEGENERATE/AGITATED 不触发；DEGENERATE 只出约束不熔断）
FUSE_FORMS: Tuple[str, ...] = ("FRAME_ONLY", "VACUUM", "COLLAPSE")

#: 默认参数。全部可用环境变量或调用参数覆盖；**不含任何形态判据阈值**（判据在 observer_audit）。
DEFAULTS: Dict[str, Any] = {
    "sustain_rounds": 2,          # 连续命中轮数阈值
    "sustain_s": 600.0,           # 或连续命中持续时长阈值（秒），二者任一满足即触发
    "user_active_window_s": 900.0,  # 保护①：真实认知帧龄 ≤ 该值 → 用户活跃，不熔断
    "cold_start_grace_s": 1800.0,   # 保护②：自启动时刻起宽限期内不熔断、不累计
    "fp_streak_downgrade": 2,       # 保护③：连续误判达该次数 → 降级仅报警
    "downgrade_ttl_s": 3600.0,      # 降级有效期；到期自动复核（无新误判则恢复）
    "hold_max_rounds": 6,           # 约束最长保持轮数（防永久停机）
    "hold_max_s": 3600.0,           # 约束最长保持时长（防永久停机）
    "review_cooldown_s": 240.0,     # 复盘冷却：保持期内重复盘的最小间隔
    "claim_threshold_s": 600.0,     # C1 约束的"已取得真实认知帧"判据（= observer 的 frame_only_gap_s 口径）
}

_ENV_MAP = {
    "sustain_rounds": "V8_ER_SUSTAIN_ROUNDS",
    "sustain_s": "V8_ER_SUSTAIN_S",
    "user_active_window_s": "V8_ER_USER_ACTIVE_S",
    "cold_start_grace_s": "V8_ER_GRACE_S",
    "fp_streak_downgrade": "V8_ER_FP_STREAK",
    "downgrade_ttl_s": "V8_ER_DOWNGRADE_TTL_S",
    "hold_max_rounds": "V8_ER_HOLD_MAX_ROUNDS",
    "hold_max_s": "V8_ER_HOLD_MAX_S",
    "review_cooldown_s": "V8_ER_COOLDOWN_S",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _now() -> float:
    return time.time()


def _iso(ts: Optional[float]) -> Optional[str]:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(ts)))


def _age(now: float, ts: Optional[float]) -> Optional[float]:
    if not ts:
        return None
    return round(max(0.0, float(now) - float(ts)), 1)


def _rel(p: Path) -> str:
    try:
        return str(Path(p).resolve().relative_to(PROJECT_ROOT)).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return str(p)


def _assert_safe_out(p: Path) -> None:
    """只允许写 entropy_review/ 目录；拒写 data/、memory/evolution/、logs/security/。"""
    rp = _rel(p)
    for pre in FORBIDDEN_OUT_PREFIX:
        if rp.startswith(pre):
            raise RuntimeError("entropy_review 禁止写入 %s（只写 entropy_review/）" % rp)
    if not (rp == "entropy_review" or rp.startswith("entropy_review/")):
        raise RuntimeError("entropy_review 输出越界：%s" % rp)


def _atomic_json(p: Path, obj: Any) -> None:
    _assert_safe_out(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(str(tmp), str(p))


def _append_jsonl(p: Path, obj: Any) -> None:
    _assert_safe_out(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _cfg(override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    c = dict(DEFAULTS)
    for k, env in _ENV_MAP.items():
        v = os.environ.get(env)
        if v not in (None, ""):
            try:
                c[k] = float(v) if isinstance(DEFAULTS[k], float) else int(float(v))
            except Exception:  # noqa: BLE001
                pass
    if override:
        for k, v in override.items():
            if k in c and v is not None:
                c[k] = v
    return c


def _state_file() -> Path:
    """state 落盘路径；V8_ER_STATE_FILE 仅用于历史回放隔离，不改变任何判定逻辑。"""
    override = os.environ.get("V8_ER_STATE_FILE")
    return Path(override) if override else STATE_FILE


def _read_state() -> Dict[str, Any]:
    try:
        with open(_state_file(), "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(st: Dict[str, Any]) -> None:
    _atomic_json(_state_file(), st)


def _append_event(ev: Dict[str, Any]) -> None:
    rec = {"ts": _now(), "ts_iso": _iso(_now())}
    rec.update(ev)
    try:
        _append_jsonl(EVENTS_FILE, rec)
    except Exception:  # noqa: BLE001
        pass


def _sha16_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# 现场采样（全部为文件系统硬事实）
# ---------------------------------------------------------------------------
def _observe_snapshot(cfg: Dict[str, Any],
                      as_of: Optional[float] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """调用 observer_audit 只读观测（write=False）。as_of 仅用于历史时点回放。"""
    try:
        from backend import observer_audit as oa  # noqa: WPS433
    except Exception as exc:  # noqa: BLE001
        return None, "import observer_audit: %s: %s" % (type(exc).__name__, exc)
    try:
        kw: Dict[str, Any] = {"root": str(PROJECT_ROOT), "write": False}
        if as_of:
            kw["as_of"] = float(as_of)
        snap = oa.observe(**kw)
        if not isinstance(snap, dict):
            return None, "observe returned %s" % type(snap).__name__
        return snap, ""
    except Exception as exc:  # noqa: BLE001
        return None, "observe: %s: %s" % (type(exc).__name__, exc)


def _boot_ts() -> Tuple[Optional[float], str]:
    """冷启动基准：取可取证的最早启动时刻。

    优先级：heartbeat 的 started_at/born/up_since → rsi_boot_latest* 的 mtime。
    全部缺失则返回 None，由调用方回落到 state.first_seen_ts（持久化、跨进程）。
    禁止回落 heartbeat 文件 mtime：该文件每轮刷新，会把 since_boot 永久压到 0，
    使保护②的宽限期永不结束（等价于放宽判定让熔断永远不触发）。
    """
    hb = PROJECT_ROOT / "memory" / "evolution" / "rsi_autoloop_heartbeat.json"
    try:
        with open(hb, "r", encoding="utf-8") as f:
            d = json.load(f)
        for k in ("started_at", "born", "up_since", "started_ts"):
            v = d.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return float(v), "heartbeat.%s" % k
            if isinstance(v, str) and v:
                try:
                    return time.mktime(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S")), "heartbeat.%s" % k
                except Exception:  # noqa: BLE001
                    pass
    except Exception:  # noqa: BLE001
        pass
    try:
        cands = sorted((PROJECT_ROOT / "memory" / "evolution").glob("rsi_boot_latest*"))
        if cands:
            return cands[0].stat().st_mtime, "rsi_boot_latest.mtime"
    except Exception:  # noqa: BLE001
        pass
    return None, "none"


def _queue_fingerprint() -> Dict[str, Any]:
    """目标域指纹：wgh_goal_queue 尾行的域相关字段 + 行数。

    "强制切换目标域"必须可核验，因此指纹只用队列文件的**文件事实**（行数 + 尾行
    内容哈希），不读任何自述状态。
    """
    out: Dict[str, Any] = {"lines": None, "tail_sha16": "", "size": None}
    p = PROJECT_ROOT / "data" / "wgh_goal_queue.jsonl"
    try:
        out["size"] = p.stat().st_size
        with open(p, "rb") as f:
            f.seek(max(0, out["size"] - 200000))
            tail = f.read().decode("utf-8", "ignore").splitlines()
        rows = [x for x in tail if x.strip()]
        out["lines"] = len(rows)
        if rows:
            last = rows[-1]
            try:
                d = json.loads(last)
                keys = [k for k in ("domain", "goal", "py", "kind", "task", "id", "title") if k in d]
                out["tail_sha16"] = _sha16_text(json.dumps({k: d[k] for k in keys},
                                                          ensure_ascii=False, sort_keys=True))
            except Exception:  # noqa: BLE001
                out["tail_sha16"] = _sha16_text(last[:2000])
    except Exception as exc:  # noqa: BLE001
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    # 指纹只取尾行域字段：队列自然追加不算"切换域"，否则 C3 会形同虚设
    out["fingerprint"] = out.get("tail_sha16") or ""
    return out


def _targets_brief(snap: Dict[str, Any]) -> Dict[str, Any]:
    """从 observer 的 targets 里只取数值/时间事实（字段名以 observer_audit 实测输出为准）。"""
    out: Dict[str, Any] = {}
    tg = snap.get("targets") or {}
    if isinstance(tg, dict):
        for role, d in tg.items():
            if not isinstance(d, dict):
                continue
            item = {}
            for k in ("age_s", "size_bytes", "rows", "entries", "exists", "mtime", "mtime_iso",
                      "kind", "blank_lines", "sha256"):
                if k in d and isinstance(d[k], (int, float, str, bool)):
                    item[k] = d[k]
            out[str(role)] = item
    return out


def _frame_counts(snap: Dict[str, Any]) -> Dict[str, Any]:
    """帧分类计数：observer 把计数挂在 forms.<FORM>.frame_class_counts 上（顶层无 counts 键）。"""
    forms = snap.get("forms") or {}
    for name in ("VACUUM", "FRAME_ONLY", "COLLAPSE", "DEGENERATE", "AGITATED"):
        d = forms.get(name) or {}
        cc = d.get("frame_class_counts") or d.get("frame_origin_counts")
        if isinstance(cc, dict) and cc:
            return dict(cc)
    for key in ("counts", "frame_classes", "origin_counts"):
        cc = snap.get(key)
        if isinstance(cc, dict) and cc:
            return dict(cc)
    return {}


def _evidence(snap: Dict[str, Any], now: Optional[float] = None) -> Dict[str, Any]:
    """把 observer 判定转成复盘用的硬证据（数值 + 文件时间关系）。"""
    now = now or _now()
    forms = snap.get("forms") or {}
    fo = forms.get("FRAME_ONLY") or {}
    vac = forms.get("VACUUM") or {}
    col = forms.get("COLLAPSE") or {}
    deg = forms.get("DEGENERATE") or {}
    agi = forms.get("AGITATED") or {}
    counts = _frame_counts(snap)
    return {
        "verdict": snap.get("verdict"),
        "hits": list(snap.get("hits") or []),
        "judged_at": snap.get("iso") or _iso(now),
        "frame_time_relations": {
            "real_cognitive_last_ts": fo.get("last_real_cognitive_ts"),
            "real_cognitive_age_s": fo.get("last_real_cognitive_age_s"),
            "any_frame_last_ts": fo.get("last_any_frame_ts"),
            "any_frame_age_s": fo.get("last_any_frame_age_s"),
            "machine_backfill_last_ts": fo.get("backfill_last_ts"),
            "machine_backfill_age_s": fo.get("backfill_last_age_s"),
            "probe_last_age_s": fo.get("probe_last_age_s"),
            "frame_criteria_basis": ((snap.get("frame_criteria") or {}).get("basis")
                                     or fo.get("basis")),
        },
        "frame_counts": {
            "real_cognitive": counts.get("real_cognitive"),
            "machine_backfill": counts.get("machine_backfill"),
            "machine_backfill_sc_confirmed": counts.get("machine_backfill_sc_confirmed"),
            "probe": counts.get("probe"),
            "keepalive": counts.get("keepalive"),
            "parsed_in_window": counts.get("parsed_in_window"),
            "autoloop_rounds": counts.get("autoloop_rounds"),
        },
        "thresholds": {
            "vacuum_gap_s": vac.get("threshold_s"),
            "frame_only_gap_s": fo.get("threshold_s"),
            "frame_only_active_s": fo.get("active_threshold_s"),
            "collapse_std": col.get("threshold_std"),
            "collapse_range": col.get("threshold_range"),
            "degenerate_ratio": deg.get("threshold_ratio"),
            "agitated": agi.get("thresholds"),
        },
        "form_metrics": {
            "VACUUM": {"hit": bool(vac.get("hit")), "value": vac.get("value")},
            "FRAME_ONLY": {"hit": bool(fo.get("hit")), "value": fo.get("value"),
                           "why": fo.get("why")},
            "COLLAPSE": {"hit": bool(col.get("hit")), "value": col.get("value"),
                         "basis": col.get("basis"), "why": col.get("why"),
                         "stats": col.get("stats")},
            "DEGENERATE": {"hit": bool(deg.get("hit")), "value": deg.get("value"),
                           "detail": deg.get("detail"), "why": deg.get("why")},
            "AGITATED": {"hit": bool(agi.get("hit")), "value": agi.get("value"),
                         "detail": agi.get("detail")},
        },
        "targets": _targets_brief(snap),
        "observer": {
            "version": snap.get("observer_version"),
            "snapshot_id": snap.get("snapshot_id"),
            "config_used": snap.get("config"),
            "isolation": snap.get("isolation"),
        },
    }


# ---------------------------------------------------------------------------
# 分类 / 根因 / 动作 / 约束（纯规则）
# ---------------------------------------------------------------------------
def _classification(ev: Dict[str, Any]) -> Dict[str, Any]:
    hits = [h for h in ev["hits"]]
    primary = "none"
    for name in ("VACUUM", "FRAME_ONLY", "COLLAPSE", "DEGENERATE", "AGITATED"):
        if name in hits:
            primary = name.lower()
            break
    if not hits:
        primary = "healthy"
    return {
        "primary": primary,
        "forms": ev["form_metrics"],
        "hit_forms": hits,
        "multi": len(hits) > 1,
        "mapping": {
            "vacuum": "VACUUM", "frame_only": "FRAME_ONLY", "collapse": "COLLAPSE",
            "degenerate": "DEGENERATE", "agitated": "AGITATED",
        },
    }


def _fmt_ts(v: Any) -> str:
    return str(v) if v else "null"


def _root_causes(ev: Dict[str, Any], cls: Dict[str, Any], st: Dict[str, Any],
                 qfp: Dict[str, Any]) -> List[Dict[str, Any]]:
    """根因分类：每条都必须带上触发它的具体数值（数值来自 observer 只读采集）。"""
    tr = ev["frame_time_relations"]
    fc = ev["frame_counts"]
    th = ev["thresholds"]
    tm = ev["form_metrics"]
    causes: List[Dict[str, Any]] = []

    if tm["VACUUM"].get("hit"):
        causes.append({
            "code": "RC_TOTAL_SILENCE",
            "class": "input_starvation",
            "confidence": "deterministic",
            "basis": "forms.VACUUM.hit",
            "evidence": {"any_frame_age_s": tr["any_frame_age_s"],
                         "threshold_s": th["vacuum_gap_s"],
                         "note": "全部 sc_live 帧（含补帧/探针）末次 ts 龄超阈值，彻底断供"},
        })

    if tm["FRAME_ONLY"].get("hit"):
        causes.append({
            "code": "RC_NO_REAL_COGNITIVE_FRAME",
            "class": "feed_without_cognition",
            "confidence": "deterministic",
            "basis": "forms.FRAME_ONLY.hit = real_cognitive_age_s > frame_only_gap_s 且 any_frame_age_s <= frame_only_active_s",
            "evidence": {"real_cognitive_age_s": tr["real_cognitive_age_s"],
                         "real_cognitive_last_ts": _fmt_ts(tr["real_cognitive_last_ts"]),
                         "any_frame_age_s": tr["any_frame_age_s"],
                         "threshold_s": th["frame_only_gap_s"],
                         "file_time_relation": ("末真实认知帧(%s) 与 末任意帧(%s) 的时间差 = %s s"
                                                % (_fmt_ts(tr["real_cognitive_last_ts"]),
                                                   _fmt_ts(tr["any_frame_last_ts"]),
                                                   (round(float(tr["any_frame_age_s"]) - float(tr["real_cognitive_age_s"]), 1)
                                                    if tr["any_frame_age_s"] is not None and tr["real_cognitive_age_s"] is not None
                                                    else "null")))},
        })

    sc_conf = fc.get("machine_backfill_sc_confirmed")
    if tm["FRAME_ONLY"].get("hit") and isinstance(sc_conf, (int, float)) and sc_conf > 0:
        causes.append({
            "code": "RC_BACKFILL_MASQUERADE",
            "class": "self_produced_frame_masquerade",
            "confidence": "deterministic",
            "basis": "counts.machine_backfill_sc_confirmed > 0（补帧 sc 与本轮实测值精确匹配）",
            "evidence": {"machine_backfill_sc_confirmed": sc_conf,
                         "machine_backfill_total": fc.get("machine_backfill"),
                         "machine_backfill_last_ts": _fmt_ts(tr["machine_backfill_last_ts"]),
                         "note": "机器补帧把 sc_live 的 mtime 刷新鲜，但补帧不计入认知"},
        })

    if tm["COLLAPSE"].get("hit"):
        stt = tm["COLLAPSE"].get("stats") or {}
        causes.append({
            "code": "RC_SC_COLLAPSE",
            "class": "self_test_loop",
            "confidence": "deterministic",
            "basis": "forms.COLLAPSE.hit（真实认知帧 sc 波动消失或众数占比超阈值）",
            "evidence": {"std": stt.get("std"), "range": stt.get("range"),
                         "n": stt.get("n"), "threshold_std": th["collapse_std"],
                         "threshold_range": th["collapse_range"], "why": tm["COLLAPSE"].get("why"),
                         "basis_field": tm["COLLAPSE"].get("basis")},
        })

    if tm["DEGENERATE"].get("hit"):
        d = tm["DEGENERATE"].get("detail") or {}
        causes.append({
            "code": "RC_STIMULUS_SATURATION",
            "class": "novelty_exhausted",
            "confidence": "deterministic",
            "basis": "forms.DEGENERATE.hit（external_stimulus.novelty 并列饱和/多样性枯竭）",
            "evidence": {"n": d.get("n"), "max": d.get("max"), "max_ties": d.get("max_ties"),
                         "unique": d.get("unique"), "unique_ratio": d.get("unique_ratio"),
                         "threshold_ratio": th["degenerate_ratio"]},
        })

    if tm["AGITATED"].get("hit"):
        d = tm["AGITATED"].get("detail") or {}
        causes.append({
            "code": "RC_OSCILLATION_NO_CONVERGE",
            "class": "unstable_control",
            "confidence": "deterministic",
            "basis": "forms.AGITATED.hit（sc 区间幅度/反转率/末段不收敛同时超阈值）",
            "evidence": dict(d),
        })

    # 锚点冻结：rsi_best.json 龄（文件事实）
    best = (ev.get("targets") or {}).get("rsi_best") or {}
    if isinstance(best.get("age_s"), (int, float)) and best["age_s"] > 21600:
        causes.append({
            "code": "RC_BEST_ANCHOR_FROZEN",
            "class": "output_stagnation",
            "confidence": "deterministic",
            "basis": "targets.rsi_best.age_s > 21600（6h 无更新）",
            "evidence": {"rsi_best_age_s": best.get("age_s"), "size": best.get("size")},
        })

    # 重复踩坑：连续复盘指纹相同（域未切换）
    last = st.get("last_review") or {}
    if last and last.get("queue_fingerprint") == qfp.get("fingerprint"):
        causes.append({
            "code": "RC_REPEAT_SAME_DOMAIN",
            "class": "repeat_failure",
            "confidence": "deterministic",
            "basis": "本次 queue_fingerprint == 上次复盘 queue_fingerprint（目标域未变）",
            "evidence": {"fingerprint": qfp.get("fingerprint"),
                         "lines": qfp.get("lines"),
                         "prev_review_id": last.get("review_id"),
                         "prev_review_iso": last.get("ts_iso")},
        })

    # 队列堆积未决：队列行数增长但部署审计无新增
    smp = st.get("sample") or {}
    q_lines = qfp.get("lines")
    dep = (ev.get("targets") or {}).get("deploy_audit") or {}
    dep_lines = dep.get("rows")
    if (isinstance(smp.get("queue_lines"), int) and isinstance(q_lines, int)
            and isinstance(smp.get("deploy_lines"), int) and isinstance(dep_lines, int)):
        if q_lines > smp["queue_lines"] and dep_lines <= smp["deploy_lines"]:
            causes.append({
                "code": "RC_QUEUE_GROWTH_WITHOUT_DEPLOY",
                "class": "candidate_pileup",
                "confidence": "deterministic",
                "basis": "上次采样以来 wgh_queue 行数增加且 deploy_audit 行数未增加",
                "evidence": {"queue_lines_prev": smp["queue_lines"], "queue_lines_now": q_lines,
                             "deploy_lines_prev": smp["deploy_lines"],
                             "deploy_lines_now": dep_lines},
            })
    return causes


def _actions(ev: Dict[str, Any], causes: List[Dict[str, Any]], st: Dict[str, Any]) -> List[Dict[str, Any]]:
    codes = {c["code"] for c in causes}
    acts: List[Dict[str, Any]] = []
    if "RC_NO_REAL_COGNITIVE_FRAME" in codes or "RC_TOTAL_SILENCE" in codes:
        acts.append({
            "action": "停止以机器补帧/探针帧刷新熵源，改为接入真实认知回合供料",
            "priority": "P0",
            "why": "真实认知帧末龄 %s s 已超阈值 %s s，而任意帧仍在产出，说明活跃是补帧制造的"
                   % (ev["frame_time_relations"]["real_cognitive_age_s"],
                      ev["thresholds"]["frame_only_gap_s"]),
            "verify": "entropy_review 下一次复盘 evidence.frame_time_relations.real_cognitive_age_s 回落 ≤ 阈值",
        })
    if "RC_BACKFILL_MASQUERADE" in codes:
        acts.append({
            "action": "把 machine_backfill 帧从任何『复活/有效』判据中剔除，仅作运行遥测",
            "priority": "P0",
            "why": "补帧 sc 与本轮实测值精确匹配 %s 条，本质是自产自销"
                   % ev["frame_counts"].get("machine_backfill_sc_confirmed"),
            "verify": "复盘 constraints 中 C2_NO_BACKFILL_AS_REVIVAL 保持 open 且被引用",
        })
    if "RC_REPEAT_SAME_DOMAIN" in codes:
        acts.append({
            "action": "强制切换目标域后再迭代（不得在同一域继续空转重试）",
            "priority": "P0",
            "why": "与上次复盘 (%s) 目标域指纹相同：%s"
                   % ((st.get("last_review") or {}).get("review_id"),
                      (st.get("last_review") or {}).get("queue_fingerprint")),
            "verify": "下次复盘 root_causes 不再出现 RC_REPEAT_SAME_DOMAIN",
        })
    if "RC_SC_COLLAPSE" in codes:
        acts.append({
            "action": "引入外部真实刺激（external_stimulus 新条目）后重算再判",
            "priority": "P1",
            "why": "真实认知帧 sc 波动消失：%s" % (ev["form_metrics"]["COLLAPSE"].get("why") or "std/range/众数超阈值"),
            "verify": "复盘 evidence.form_metrics.COLLAPSE.hit == false",
        })
    if "RC_STIMULUS_SATURATION" in codes:
        acts.append({
            "action": "更换刺激来源（当前 novelty 已饱和，同源再加只会并列入库）",
            "priority": "P1",
            "why": "novelty 并列/多样性指标超阈值",
            "verify": "复盘 evidence.form_metrics.DEGENERATE.hit == false",
        })
    if "RC_BEST_ANCHOR_FROZEN" in codes:
        acts.append({
            "action": "在取得真实认知帧前，不更新也不宣告 rsi_best 进展",
            "priority": "P1",
            "why": "rsi_best 龄 %s s" % ((ev.get("targets") or {}).get("rsi_best") or {}).get("age_s"),
            "verify": "targets.rsi_best.age_s 出现下降（真实更新，而非 touch）",
        })
    if not acts:
        acts.append({
            "action": "无需动作：本轮未命中任何空转形态",
            "priority": "P2",
            "why": "hits=%s" % (ev["hits"] or []),
            "verify": "—",
        })
    return acts


def _build_constraints(ev: Dict[str, Any], causes: List[Dict[str, Any]],
                       qfp: Dict[str, Any], hold: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """约束：机器可读 check + 人可读 rule。enforcement 指向真实执行点。"""
    tr = ev["frame_time_relations"]
    th = ev["thresholds"]
    base = (hold or {}).get("queue_fingerprint") or qfp.get("fingerprint")
    cons: List[Dict[str, Any]] = [
        {
            "id": "C1_NO_ITERATION_CLAIM_WITHOUT_REAL_FRAME",
            "rule": "取得真实认知帧前不得宣告迭代成果",
            "detail": ("real_cognitive_age_s ≤ %s 才算取得认知帧；在此之前任何『迭代有效/已复活/性能提升』"
                       "结论一律不得输出" % th["frame_only_gap_s"]),
            "check": {"type": "threshold", "metric": "real_cognitive_age_s",
                      "op": "<=", "value": th["frame_only_gap_s"]},
            "current": {"real_cognitive_age_s": tr["real_cognitive_age_s"]},
            "enforced_by": "entropy_review.before_round -> hold_round=True（主循环本轮不跑深迭代）",
            "blocks": "iteration_claim",
        },
        {
            "id": "C2_NO_BACKFILL_AS_REVIVAL",
            "rule": "机器补帧与探针帧不得作为熵源复活或迭代有效的证据",
            "detail": "machine_backfill / probe 帧只作运行遥测；不得计入 real_cognitive",
            "check": {"type": "policy", "metric": "machine_backfill_sc_confirmed",
                      "forbidden_use": ["revival_evidence", "iteration_claim"]},
            "current": {"machine_backfill_sc_confirmed": ev["frame_counts"].get("machine_backfill_sc_confirmed")},
            "enforced_by": "observer_audit.classify_frame_origin（帧来源三分）+ 本模块复盘引用",
            "blocks": "evidence_reuse",
        },
        {
            "id": "C3_FORCE_TARGET_DOMAIN_SWITCH",
            "rule": "强制切换目标域：同域重复复盘超过 1 次即必须先换域",
            "detail": "以 wgh_goal_queue 的行数+尾行内容指纹为准，指纹不同才算已切换",
            "check": {"type": "fingerprint_changed", "metric": "queue_fingerprint",
                      "expected_not": base},
            "current": {"queue_fingerprint": qfp.get("fingerprint"), "lines": qfp.get("lines"),
                        "fingerprint_at_hold": base},
            "enforced_by": "entropy_review.before_round -> 指纹不变则解除条件不成立，hold 继续",
            "blocks": "same_domain_iteration",
        },
        {
            "id": "C4_NO_SELF_REPORT_EVIDENCE",
            "rule": "禁止以 status/ok/running/degraded/last_changed 等自述字段作为推进证据",
            "detail": "判定与复盘只认文件系统时间关系与白名单数值字段",
            "check": {"type": "policy", "metric": "forbidden_fields",
                      "forbidden": ["status", "ok", "running", "degraded", "last_changed",
                                    "fail_streak", "last_ok"]},
            "current": {"observer_forbidden_fields_blocked":
                        (ev.get("observer", {}).get("isolation") or {}).get("forbidden_fields_blocked")},
            "enforced_by": "observer_audit.Isolation + FORBIDDEN_FIELDS",
            "blocks": "self_report_evidence",
        },
    ]
    return cons


def _eval_constraint(c: Dict[str, Any], ev: Dict[str, Any],
                     qfp: Dict[str, Any]) -> Tuple[bool, str]:
    """返回 (satisfied, why)。policy 类恒 satisfied（结构性约束，不阻断恢复）。"""
    chk = c.get("check") or {}
    t = chk.get("type")
    if t == "threshold":
        cur = (c.get("current") or {}).get(chk.get("metric"))
        if cur is None:
            return False, "%s=null（无法确认已取得真实认知帧）" % chk.get("metric")
        try:
            ok = float(cur) <= float(chk.get("value"))
        except Exception:  # noqa: BLE001
            return False, "metric 非数值"
        return ok, "%s=%s %s %s -> %s" % (chk.get("metric"), cur, chk.get("op"),
                                          chk.get("value"), "satisfied" if ok else "unsatisfied")
    if t == "fingerprint_changed":
        exp = chk.get("expected_not")
        cur = qfp.get("fingerprint")
        ok = bool(cur) and cur != exp
        return ok, "queue_fingerprint now=%s vs hold=%s -> %s" % (
            cur, exp, "changed" if ok else "unchanged")
    if t == "policy":
        return True, "policy（结构性约束，不参与恢复判定）"
    return True, "unknown check type treated as policy"


# ---------------------------------------------------------------------------
# 复盘主流程
# ---------------------------------------------------------------------------
def review(trigger: str = "manual", snap: Optional[Dict[str, Any]] = None,
           cfg: Optional[Dict[str, Any]] = None, st: Optional[Dict[str, Any]] = None,
           write: bool = True, as_of: Optional[float] = None) -> Dict[str, Any]:
    """执行一次熵复盘，返回结构化 JSON（并落盘 latest/reviews/constraints）。"""
    c = _cfg(cfg)
    st = st if st is not None else _read_state()
    now = _now()
    err = ""
    if snap is None:
        snap, err = _observe_snapshot(c, as_of=as_of)
    if snap is None:
        out = {
            "review_id": "ER-%s-err" % time.strftime("%Y%m%dT%H%M%S", time.localtime(now)),
            "ts": round(now, 3), "ts_iso": _iso(now), "engine": ENGINE,
            "ok": False, "error": err or "observer snapshot unavailable",
            "rule": "观察者不可用时不产生任何判定结论，也不解除任何约束",
        }
        if write:
            try:
                _append_event({"event": "review_failed", "error": out["error"]})
            except Exception:  # noqa: BLE001
                pass
        return out

    ev = _evidence(snap, now)
    cls = _classification(ev)
    qfp = _queue_fingerprint()
    causes = _root_causes(ev, cls, st, qfp)
    hold = st.get("hold") or None
    cons = _build_constraints(ev, causes, qfp, hold)
    acts = _actions(ev, causes, st)

    sustain = st.get("sustain") or {}
    review_id = "ER-%s-%s" % (time.strftime("%Y%m%dT%H%M%S", time.localtime(now)),
                              _sha16_text("%s|%s|%s" % (now, ev.get("verdict"), qfp.get("fingerprint")))[:4])
    out = {
        "review_id": review_id,
        "ts": round(now, 3),
        "ts_iso": _iso(now),
        "ok": True,
        "trigger": trigger,
        "engine": ENGINE,
        "input": {
            "observer_version": ev["observer"].get("version"),
            "observer_snapshot_id": ev["observer"].get("snapshot_id"),
            "verdict": ev["verdict"],
            "hits": ev["hits"],
            "frame_criteria_basis": ev["frame_time_relations"].get("frame_criteria_basis"),
            "observer_config": ev["observer"].get("config_used"),
        },
        "classification": cls,
        "evidence": {
            "frame_time_relations": ev["frame_time_relations"],
            "frame_counts": ev["frame_counts"],
            "thresholds": ev["thresholds"],
            "targets": ev["targets"],
            "sustain": {"rounds": int(sustain.get("rounds") or 0),
                        "first_ts_iso": _iso(sustain.get("first_ts")),
                        "duration_s": _age(now, sustain.get("first_ts"))},
            "queue_fingerprint": qfp,
        },
        "root_causes": causes,
        "actions": acts,
        "constraints": cons,
        "policy": {
            "no_whitelist": True,
            "no_exemption": True,
            "no_manual_gate": True,
            "no_threshold_relax": True,
            "no_llm_self_eval": True,
            "prohibition": "本复盘不提供任何强制通过/跳过判定的开关；降级只降到仅报警",
        },
        "config": c,
    }
    if write:
        day_file = REVIEWS_DIR / (time.strftime("%Y%m%d", time.localtime(now)) + ".jsonl")
        try:
            _append_jsonl(day_file, out)
        except Exception:  # noqa: BLE001
            pass
        _atomic_json(LATEST_FILE, out)
        _atomic_json(CONSTRAINTS_FILE, {
            "ts": _iso(now), "review_id": review_id, "verdict": ev["verdict"],
            "constraints": cons,
            "note": "下一轮开工条件：before_round 逐条评估 check，未满足的约束出现在 open_constraints",
        })
        st["last_review"] = {
            "review_id": review_id, "ts": now, "ts_iso": _iso(now),
            "verdict": ev["verdict"], "hits": ev["hits"],
            "root_codes": [x["code"] for x in causes],
            "queue_fingerprint": qfp.get("fingerprint"),
        }
        st["sample"] = {
            "ts": now, "queue_lines": qfp.get("lines"),
            "deploy_lines": ((ev.get("targets") or {}).get("deploy_audit") or {}).get("lines"),
        }
        _write_state(st)
    return out


def _release_hold(st: Dict[str, Any], reason: str, now: float,
                  detail: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    hold = st.get("hold") or {}
    rec = {"reason": reason, "review_id": hold.get("review_id"),
           "held_rounds": int(hold.get("rounds_held") or 0),
           "held_s": _age(now, hold.get("started_ts")),
           "detail": detail or {}}
    st["hold"] = None
    _append_event({"event": "hold_released", **_jsonable(rec)})
    return rec


def _jsonable(d: Any) -> Any:
    try:
        json.dumps(d, ensure_ascii=False)
        return d
    except Exception:  # noqa: BLE001
        return json.loads(json.dumps(d, ensure_ascii=False, default=str))


def before_round(round_no: Optional[int] = None, do_round: Optional[bool] = None,
                 cfg: Optional[Dict[str, Any]] = None,
                 snap: Optional[Dict[str, Any]] = None,
                 write: bool = True,
                 as_of: Optional[float] = None) -> Dict[str, Any]:
    """RSI 主循环每轮开始前的闸门：读观察者 verdict → 判定是否转入复盘态。

    返回字段（写入 trace / heartbeat，供人直接看到熔断态）：
      state        GRACE | USER_ACTIVE | HEALTHY | REVIEW | CONSTRAINED |
                   CONSTRAINED_EXPIRED | ALERT_ONLY | OBSERVER_ERROR
      hold_round   本轮是否禁止空转式迭代（True 时主循环跳过 do_round 深迭代）
      open_constraints  未满足的约束 id 列表（= 下一轮开工条件）
    """
    c = _cfg(cfg)
    st = _read_state()
    now = _now()
    st["rounds_seen"] = int(st.get("rounds_seen") or 0) + 1
    if not st.get("first_seen_ts"):
        st["first_seen_ts"] = now
    out: Dict[str, Any] = {
        "ok": True, "ts": _iso(now), "round_no": round_no,
        "requested_do_round": bool(do_round) if do_round is not None else None,
        "state": "", "hold_round": False, "review_id": "",
        "verdict": "", "hits": [], "open_constraints": [],
        "protection": {}, "sustain": {}, "evidence": {}, "error": "",
        "as_of": _iso(as_of) if as_of else None,
        "replay": bool(as_of),
    }

    # ---------- 保护② 冷启动宽限 ----------
    boot, boot_src = _boot_ts()
    if not boot:
        boot = float(st.get("first_seen_ts") or now)
        boot_src = "first_seen_in_state"
    since_boot = round(max(0.0, now - float(boot)), 1)
    grace = {"in_grace": since_boot < float(c["cold_start_grace_s"]),
             "since_boot_s": since_boot, "grace_s": float(c["cold_start_grace_s"]),
             "boot_ts": _iso(boot), "boot_source": boot_src}
    out["protection"]["cold_start"] = grace

    snap2, err = (snap, "") if snap is not None else _observe_snapshot(c, as_of=as_of)
    if snap2 is None:
        out.update({"ok": False, "state": "OBSERVER_ERROR", "error": err})
        st["last_check_ts"] = now
        st["last_gate"] = {"ts": now, "state": "OBSERVER_ERROR", "error": err}
        if write:
            _append_event({"event": "observer_error", "error": err, "hold_round": False})
            _write_state(st)
        return out

    ev = _evidence(snap2, now)
    tr = ev["frame_time_relations"]
    fc = ev["frame_counts"]
    out["verdict"] = ev["verdict"]
    out["hits"] = ev["hits"]

    # ---------- 保护① 用户活跃期（真实认知帧帧龄/增量，非对话内容） ----------
    prev_real = st.get("last_real_count")
    cur_real = fc.get("real_cognitive")
    delta_real = None
    if isinstance(prev_real, int) and isinstance(cur_real, int):
        delta_real = cur_real - prev_real
    real_age = tr["real_cognitive_age_s"]
    active_by_age = real_age is not None and float(real_age) <= float(c["user_active_window_s"])
    active_by_delta = bool(delta_real and delta_real > 0)
    user_active = bool(active_by_age or active_by_delta)
    out["protection"]["user_active"] = {
        "active": user_active,
        "real_cognitive_age_s": real_age,
        "window_s": float(c["user_active_window_s"]),
        "real_cognitive_count": cur_real,
        "delta_since_last_round": delta_real,
        "basis": ("real_cognitive_frame_age" if active_by_age else
                  ("real_cognitive_frame_delta" if active_by_delta else "none")),
        "note": "判据是真实认知帧的文件时间关系与增量，与对话内容/自述无关",
    }
    st["last_real_count"] = cur_real if isinstance(cur_real, int) else prev_real

    # ---------- 熔断保持 / 误判检测（保护③） ----------
    hold = st.get("hold") or None
    fp_note = ""
    if hold:
        hold["rounds_held"] = int(hold.get("rounds_held") or 0) + 1
        new_real_during_hold = False
        hold_real0 = hold.get("real_count_at_start")
        if isinstance(hold_real0, int) and isinstance(cur_real, int) and cur_real > hold_real0:
            new_real_during_hold = True
        if new_real_during_hold and active_by_age:
            # 判定说"无真实认知帧"，但保持期内出现了新的真实认知帧 → 这是误判
            fp = {"ts": now, "ts_iso": _iso(now), "review_id": hold.get("review_id"),
                  "verdict_at_trigger": hold.get("verdict"),
                  "real_count_at_hold_start": hold_real0, "real_count_now": cur_real,
                  "real_cognitive_age_s": real_age,
                  "reason": "new_real_cognitive_frame_during_hold"}
            st.setdefault("fp_history", []).append(fp)
            st["fp_history"] = (st["fp_history"] or [])[-20:]
            st["fp_streak"] = int(st.get("fp_streak") or 0) + 1
            if write:
                _append_event({"event": "false_positive", **fp,
                               "fp_streak": st["fp_streak"]})
            rel = _release_hold(st, "false_positive:real_frame_appeared", now, fp)
            out["protection"]["false_positive"] = fp
            hold = None
            if int(st["fp_streak"]) >= int(c["fp_streak_downgrade"]):
                st["mode"] = "ALERT_ONLY"
                st["downgrade"] = {
                    "ts": now, "ts_iso": _iso(now),
                    "until_ts": now + float(c["downgrade_ttl_s"]),
                    "until_iso": _iso(now + float(c["downgrade_ttl_s"])),
                    "ttl_s": float(c["downgrade_ttl_s"]),
                    "fp_streak": int(st["fp_streak"]),
                    "reason": "连续 %d 次误判（熔断保持期内出现新的真实认知帧）" % int(st["fp_streak"]),
                    "effect": "仅报警并记录，不再转入复盘态（仍写 alerts/trace）",
                    "last_false_positive": fp,
                }
                if write:
                    _atomic_json(DOWNGRADE_FILE, st["downgrade"])
                    _append_event({"event": "downgrade_to_alert_only", **st["downgrade"]})
            st["hold"] = None
        elif user_active:
            # 保持期内用户活跃但未见新帧（元数据可能滞后）：解除保持，不计误判
            _release_hold(st, "user_active_during_hold", now,
                          {"real_cognitive_age_s": real_age})
            hold = None

    if hold and (cur_real is not None and isinstance(cur_real, int)):
        hold["real_count_now"] = cur_real
    st["hold"] = hold

    # 降级复核（到期且无新误判则恢复 ARMED）
    dg = st.get("downgrade") or None
    if dg and st.get("mode") == "ALERT_ONLY":
        if now >= float(dg.get("until_ts") or 0):
            st["mode"] = "ARMED"
            rec = dict(dg)
            rec["restored_ts"] = now
            rec["restored_iso"] = _iso(now)
            rec["restore_note"] = "降级 TTL 到期且期间无新误判 → 恢复熔断能力"
            st["downgrade"] = None
            st["last_downgrade"] = rec
            if write:
                _atomic_json(DOWNGRADE_FILE, rec)
                _append_event({"event": "downgrade_expired_restored", **rec})

    # ---------- 冷启动宽限：不熔断、不累计 ----------
    if grace["in_grace"]:
        out["state"] = "GRACE"
        st["sustain"] = {"hits": ev["hits"], "rounds": 0, "first_ts": None,
                         "last_ts": now, "verdict": ev["verdict"]}
        out["sustain"] = {"rounds": 0, "threshold_rounds": int(c["sustain_rounds"]),
                          "threshold_s": float(c["sustain_s"]), "triggered": False}
        if write:
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"]}
            _write_state(st)
        return out

    # ---------- 无熔断形态命中：HEALTHY，清零累计、不进入复盘态 ----------
    if not [h for h in ev["hits"] if h in FUSE_FORMS]:
        out["state"] = "HEALTHY"
        st["sustain"] = {"hits": ev["hits"], "rounds": 0, "first_ts": None,
                         "last_ts": now, "verdict": ev["verdict"]}
        out["sustain"] = {"rounds": 0, "threshold_rounds": int(c["sustain_rounds"]),
                          "threshold_s": float(c["sustain_s"]), "triggered": False}
        if write:
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"]}
            _write_state(st)
        return out

    # ---------- 保护① 用户活跃：不熔断且清零累计 ----------
    if user_active:
        out["state"] = "USER_ACTIVE"
        st["sustain"] = {"hits": ev["hits"], "rounds": 0, "first_ts": None,
                         "last_ts": now, "verdict": ev["verdict"]}
        out["sustain"] = {"rounds": 0, "threshold_rounds": int(c["sustain_rounds"]),
                          "threshold_s": float(c["sustain_s"]), "triggered": False}
        if write:
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"]}
            _write_state(st)
        return out

    # ---------- 持续命中累计 ----------
    fuse_hits = [h for h in ev["hits"] if h in FUSE_FORMS]
    sus = st.get("sustain") or {}
    if fuse_hits:
        rounds = int(sus.get("rounds") or 0) + 1
        first_ts = sus.get("first_ts") or now
    else:
        rounds = 0
        first_ts = None
    dur = _age(now, first_ts) if first_ts else 0.0
    triggered = bool(fuse_hits) and (
        rounds >= int(c["sustain_rounds"]) or (dur is not None and dur >= float(c["sustain_s"])))
    st["sustain"] = {"hits": ev["hits"], "rounds": rounds, "first_ts": first_ts,
                     "last_ts": now, "verdict": ev["verdict"]}
    out["sustain"] = {"rounds": rounds, "duration_s": dur,
                      "threshold_rounds": int(c["sustain_rounds"]),
                      "threshold_s": float(c["sustain_s"]), "triggered": triggered}

    # ---------- 降级态：仅报警 ----------
    if st.get("mode") == "ALERT_ONLY":
        out["state"] = "ALERT_ONLY"
        st["hold"] = None
        if write:
            _append_event({"event": "alert_only", "verdict": ev["verdict"],
                           "hits": ev["hits"], "sustain_rounds": rounds,
                           "downgrade": st.get("downgrade") or st.get("last_downgrade")})
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"]}
            _write_state(st)
        return out

    # ---------- 未达阈值 ----------
    if not triggered:
        if not fuse_hits:
            out["state"] = "HEALTHY"
        else:
            out["state"] = "ARMING"   # 命中但持续未达阈值：只记录，不动作
        if write:
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"]}
            _write_state(st)
        return out

    # ---------- 已在保持态：评估约束是否满足 ----------
    if hold:
        cons = _load_active_constraints(st)
        open_ids, sat_detail = [], {}
        for cst in cons:
            ok, why = _eval_constraint(cst, ev, _queue_fingerprint())
            sat_detail[cst["id"]] = why
            if not ok:
                open_ids.append(cst["id"])
        expired = (int(hold.get("rounds_held") or 0) > int(c["hold_max_rounds"])
                   or (hold.get("held_s_from_start") or 0) > float(c["hold_max_s"])
                   or _age(now, hold.get("started_ts")) > float(c["hold_max_s"]))
        out["open_constraints"] = open_ids
        out["constraints_check"] = sat_detail
        out["review_id"] = hold.get("review_id") or ""
        if not open_ids:
            rel = _release_hold(st, "constraints_satisfied", now, sat_detail)
            out["state"] = "RECOVERED"
            out["released"] = rel
            if write:
                st["last_check_ts"] = now
                _write_state(st)
            return out
        if expired:
            rel = _release_hold(st, "hold_expired", now,
                                {"open_constraints": open_ids,
                                 "rounds_held": hold.get("rounds_held")})
            out["state"] = "CONSTRAINED_EXPIRED"
            out["released"] = rel
            if write:
                _append_event({"event": "hold_expired", "review_id": hold.get("review_id"),
                               "open_constraints": open_ids,
                               "note": "超上限强制释放：只报警不放宽判定，主循环恢复迭代但约束仍记录"})
                st["last_check_ts"] = now
                _write_state(st)
            return out
        out["state"] = "CONSTRAINED"
        out["hold_round"] = True
        out["hold"] = {"review_id": hold.get("review_id"),
                       "rounds_held": hold.get("rounds_held"),
                       "started_ts_iso": _iso(hold.get("started_ts")),
                       "max_rounds": int(c["hold_max_rounds"]),
                       "max_s": float(c["hold_max_s"])}
        if write:
            _append_event({"event": "hold_active", "review_id": hold.get("review_id"),
                           "rounds_held": hold.get("rounds_held"),
                           "open_constraints": open_ids})
            st["last_check_ts"] = now
            st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"],
                               "open_constraints": open_ids}
            _write_state(st)
        return out

    # ---------- 首次触发：执行复盘并进入保持态 ----------
    last = st.get("last_review") or {}
    reuse = (last.get("ts") and (now - float(last["ts"])) < float(c["review_cooldown_s"])
             and last.get("verdict") == ev["verdict"])
    if reuse:
        rv = _read_latest_review() or {}
    else:
        rv = review(trigger=("auto_sustain_rounds=%d" % rounds), snap=snap2, cfg=c,
                    st=st, write=write, as_of=as_of)
    cons = rv.get("constraints") or []
    if not cons:
        cons = _build_constraints(ev, [], _queue_fingerprint(), None)
    open_ids, sat_detail = [], {}
    for cst in cons:
        ok, why = _eval_constraint(cst, ev, _queue_fingerprint())
        sat_detail[cst["id"]] = why
        if not ok:
            open_ids.append(cst["id"])
    st["hold"] = {
        "review_id": rv.get("review_id") or "",
        "started_ts": now,
        "rounds_held": 1,
        "verdict": ev["verdict"],
        "constraints": cons,
        "real_count_at_start": cur_real,
        "queue_fingerprint": _queue_fingerprint().get("fingerprint"),
        "max_rounds": int(c["hold_max_rounds"]),
        "max_s": float(c["hold_max_s"]),
    }
    out.update({
        "state": "REVIEW",
        "hold_round": True,
        "review_id": rv.get("review_id") or "",
        "open_constraints": open_ids,
        "constraints_check": sat_detail,
        "review_trigger": ("reuse_within_cooldown" if reuse else "fresh_review"),
        "root_codes": [x.get("code") for x in (rv.get("root_causes") or [])],
        "hold": {"review_id": rv.get("review_id") or "", "rounds_held": 1,
                 "max_rounds": int(c["hold_max_rounds"]), "max_s": float(c["hold_max_s"])},
    })
    if write:
        _append_event({"event": "fuse_to_review", "review_id": rv.get("review_id"),
                       "verdict": ev["verdict"], "hits": ev["hits"],
                       "sustain_rounds": rounds, "sustain_s": dur,
                       "open_constraints": open_ids,
                       "root_codes": out["root_codes"],
                       "hold_max_rounds": int(c["hold_max_rounds"])})
        st["last_check_ts"] = now
        st["last_gate"] = {"ts": now, "state": out["state"], "verdict": ev["verdict"],
                           "review_id": out["review_id"], "open_constraints": open_ids}
        _write_state(st)
    return out


def _read_latest_review() -> Optional[Dict[str, Any]]:
    try:
        with open(LATEST_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _load_active_constraints(st: Dict[str, Any]) -> List[Dict[str, Any]]:
    hold = st.get("hold") or {}
    if hold.get("constraints"):
        return list(hold["constraints"])
    try:
        with open(CONSTRAINTS_FILE, "r", encoding="utf-8") as f:
            return list((json.load(f) or {}).get("constraints") or [])
    except Exception:  # noqa: BLE001
        return []


def assert_no_iteration_claim(cfg: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """供"宣告迭代成果"前调用：约束 C1 未满足时返回 allowed=False。"""
    st = _read_state()
    hold = st.get("hold") or None
    latest = _read_latest_review() or {}
    ev_cons = latest.get("constraints") or []
    c1 = next((x for x in (hold.get("constraints") if hold else ev_cons) or []
               if x.get("id") == "C1_NO_ITERATION_CLAIM_WITHOUT_REAL_FRAME"), None)
    if not c1:
        return {"allowed": True, "reason": "无 C1 约束记录（尚未复盘）", "review_id": latest.get("review_id")}
    cur = (c1.get("current") or {}).get("real_cognitive_age_s")
    ok = cur is not None and float(cur) <= float((c1.get("check") or {}).get("value") or 0)
    return {"allowed": bool(ok), "reason": ("已取得真实认知帧" if ok else
                                            "未取得真实认知帧（real_cognitive_age_s=%s）" % cur),
            "review_id": (hold or {}).get("review_id") or latest.get("review_id"),
            "constraint": c1}


def status() -> Dict[str, Any]:
    st = _read_state()
    latest = _read_latest_review() or {}
    return {
        "engine": ENGINE,
        "state_path": str(STATE_FILE),
        "out_dir": str(OUT_DIR),
        "mode": st.get("mode") or "ARMED",
        "hold": st.get("hold"),
        "sustain": st.get("sustain"),
        "fp_streak": int(st.get("fp_streak") or 0),
        "downgrade": st.get("downgrade") or st.get("last_downgrade"),
        "last_gate": st.get("last_gate"),
        "last_review": st.get("last_review"),
        "latest_review_id": latest.get("review_id"),
        "latest_verdict": (latest.get("input") or {}).get("verdict"),
        "rounds_seen": st.get("rounds_seen"),
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="entropy_review 熵复盘引擎")
    ap.add_argument("--review", action="store_true", help="执行一次复盘并打印 JSON")
    ap.add_argument("--before-round", action="store_true", help="跑一次主循环闸门判定")
    ap.add_argument("--status", action="store_true", help="打印当前状态")
    ap.add_argument("--assert-claim", action="store_true", help="检查是否允许宣告迭代成果")
    ap.add_argument("--no-write", action="store_true", help="只计算，不落盘")
    ap.add_argument("--sustain-rounds", type=int, default=None)
    ap.add_argument("--sustain-s", type=float, default=None)
    ap.add_argument("--user-active-s", type=float, default=None)
    ap.add_argument("--grace-s", type=float, default=None)
    ap.add_argument("--pretty", action="store_true")
    a = ap.parse_args(argv)
    ov = {"sustain_rounds": a.sustain_rounds, "sustain_s": a.sustain_s,
          "user_active_window_s": a.user_active_s, "cold_start_grace_s": a.grace_s}
    c = _cfg({k: v for k, v in ov.items() if v is not None})
    if a.status:
        out: Any = status()
    elif a.before_round:
        out = before_round(cfg=c, write=not a.no_write)
    elif a.assert_claim:
        out = assert_no_iteration_claim(c)
    else:
        out = review(trigger="manual_cli", cfg=c, write=not a.no_write)
    print(json.dumps(out, ensure_ascii=False, indent=(2 if a.pretty else None),
                     default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
