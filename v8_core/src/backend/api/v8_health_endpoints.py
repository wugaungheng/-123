# -*- coding: utf-8 -*-
"""V8 只读健康与口径仲裁端点（批次2，2026-11-15）。

GET /api/rsi/status          RSI 守卫 + 三处主开关一致性 + 循环真实暂停态
GET /api/rsi/metrics         RSI 迭代指标（分母限定 epoch_end）+ best 锚
GET /api/v8_sandbox/status   沙箱状态（复用 GUI 同源实现）
GET /api/l4/status           L4 网关 1986 TCP 连通探测
merge_entropy_arbitration()  /api/status 追加 entropy_unified：live/真认知帧/快照三级仲裁

纪律：全部只读、零写入、子项异常一律降级为 error 字段；旧快照过期时 state=STALE、sc=null。
"""
from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── [V8-VARIANT e29912311_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912311_probe_60
    import time as _v8_time_e29912311_probe_60
    _V8_T0_e29912311_probe_60 = _v8_time_e29912311_probe_60.monotonic()
    _V8_BUDGET_e29912311_probe_60 = 60.0

    def _v8_report_e29912311_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912311_probe_60.monotonic() - _V8_T0_e29912311_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912311_probe_60) and _used > _V8_BUDGET_e29912311_probe_60
        print("[V8-VARIANT e29912311_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912311_probe_60, _over), flush=True)

    _v8_atexit_e29912311_probe_60.register(_v8_report_e29912311_probe_60)
except Exception:  # noqa: BLE001
    pass


__all__ = [
    "merge_entropy_arbitration",
    "entropy_frame_snapshot",
    "rsi_status_payload",
    "rsi_metrics_payload",
    "sandbox_status_payload",
    "l4_status_payload",
    "register_health_routes",
]

_ROOT = Path(__file__).resolve().parents[2]
# 纯保活帧识别：source 命中保活源，或既无 components 也无 measure_kind（空保活）
_KEEPALIVE_SOURCES = ("entropy.keepalive", "sc_live_keepalive", "keepalive")
# 自驱探针类实测帧（engine3 真测量，但不是用户认知回合帧）
_SELF_DRIVE_SOURCES = ("self_drive",)
_SWITCH_FILES = (
    ("master_switch", "memory/evolution/rsi_master_switch.json", "on"),
    ("rsi_switch", "memory/evolution/rsi_switch.json", "enabled"),
    ("desktop_gui_switch", "memory/evolution/desktop_gui.rsi_switch.json", "enabled"),
)


def _cfg(name: str, default: Any) -> Any:
    try:
        from backend import config  # noqa: PLC0415
        return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        return default


def _rel_path(rel: str) -> Path:
    p = Path(rel)
    return p if p.is_absolute() else (_ROOT / p)


def _read_json_file(rel: str, default: Any = None) -> Any:
    p = _rel_path(rel)
    if not p.is_file():
        return default
    try:
        with open(p, "r", encoding="utf-8-sig") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return default


def _tail_records(rel: str, tail_bytes: int = 131072) -> Dict[str, Any]:
    p = _rel_path(rel)
    out: Dict[str, Any] = {"path": str(p), "exists": p.is_file(), "records": [], "error": ""}
    if not p.is_file():
        return out
    try:
        size = p.stat().st_size
        with open(p, "rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
                fh.readline()
            raw = fh.read().decode("utf-8", "ignore")
        recs: List[Dict[str, Any]] = []
        for ln in raw.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(obj, dict):
                recs.append(obj)
        out["records"] = recs
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"[:200]
    return out


def _file_age_s(rel: str) -> Optional[float]:
    p = _rel_path(rel)
    try:
        if not p.is_file():
            return None
        return round(max(0.0, time.time() - p.stat().st_mtime), 1)
    except Exception:  # noqa: BLE001
        return None


def entropy_frame_snapshot() -> Dict[str, Any]:
    """从 sc_live.jsonl 尾部还原帧新鲜度，明确区分真认知帧与探针保活帧。"""
    rel = str(_cfg("SC_LIVE_LOG", "memory/evolution/sc_live.jsonl") or "memory/evolution/sc_live.jsonl")
    tail = _tail_records(rel)
    recs = tail.get("records") or []
    now = time.time()
    threshold = float(_cfg("SC_TOKEN_STALE_MAX_AGE_S", 600.0) or 600.0)

    def _one(rec: Dict[str, Any]) -> Dict[str, Any]:
        ts = rec.get("ts")
        ts_f = float(ts) if isinstance(ts, (int, float)) else None
        return {
            "ts": (round(ts_f, 3) if ts_f is not None else None),
            "time": rec.get("time") or rec.get("origin_time"),
            "age_s": (round(max(0.0, now - ts_f), 1) if ts_f is not None else None),
            "sc": rec.get("sc"),
            "raw": rec.get("raw"),
            "raw_cal": rec.get("raw_cal"),
            "sc_engine_scale": rec.get("sc_engine_scale"),
            "cal": rec.get("sd_cal"),
            "state": rec.get("state"),
            "source": str(rec.get("source") or ""),
            "measure_kind": rec.get("measure_kind"),
            "real_frame_class": rec.get("real_frame_class"),
            "regime": rec.get("regime"),
            "has_components": bool(rec.get("components")),
            "components": rec.get("components"),
        }

    def _is_keepalive(rec: Dict[str, Any]) -> bool:
        s = str(rec.get("source") or "").lower()
        if any(k in s for k in _KEEPALIVE_SOURCES):
            return True
        return not rec.get("components") and not rec.get("measure_kind")

    last_any = _one(recs[-1]) if recs else None
    last_measured: Optional[Dict[str, Any]] = None
    last_chat: Optional[Dict[str, Any]] = None
    keepalive_n = 0
    for rec in recs:
        if _is_keepalive(rec):
            keepalive_n += 1
            continue
        one = _one(rec)
        last_measured = one
        if not any(k in str(rec.get("source") or "").lower() for k in _SELF_DRIVE_SOURCES):
            last_chat = one

    return {
        "log": tail.get("path"),
        "log_exists": tail.get("exists"),
        "error": tail.get("error") or "",
        "scanned": len(recs),
        "keepalive_scanned": keepalive_n,
        "threshold_s": threshold,
        "last_any": last_any,
        "last_measured": last_measured,
        "last_chat": last_chat,
        "last_any_stale": bool(last_any and last_any.get("age_s") is not None
                               and last_any["age_s"] > threshold),
        "last_measured_stale": bool(last_measured is None
                                    or (last_measured.get("age_s") or 0) > threshold),
        "keepalive_sources": list(_KEEPALIVE_SOURCES),
        "note": ("last_measured = 最后一条含实测成分的帧（engine3 自驱探针也算实测）；"
                 "last_chat = 最后一条非自驱的认知回合帧；纯保活空帧已剔除"),
    }


def _live_freshness() -> Dict[str, Any]:
    """live 口径包装：sc_token_entropy.live_freshness() 给的是标定后未平滑值(raw_cal)，

    与快照 sc（引擎 scale/平滑）不同源，直接透出会把「标定分裂」伪装成 live 值。
    这里统一到 sc_live.jsonl 尾部同一条实测帧（与 frames.last_measured 同帧同值），
    并补齐 age_s / source / threshold_s，使 stale 判定不依赖缺失字段。
    原值保留在 sc_raw_cal 便于追溯。
    """
    try:
        from backend.core.sc_token_entropy import live_freshness  # noqa: PLC0415
        raw = live_freshness()
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "stale": True, "sc": None, "source": "", "age_s": None,
                "reason": "import_or_call_failed:" + type(exc).__name__}
    if not isinstance(raw, dict):
        return {"available": False, "stale": True, "sc": None, "source": "", "age_s": None,
                "reason": "live_freshness_not_dict"}
    out: Dict[str, Any] = dict(raw)
    try:
        frames = entropy_frame_snapshot()
    except Exception:  # noqa: BLE001
        frames = {}
    fr = (frames.get("last_measured") or {}) if isinstance(frames, dict) else {}
    if fr.get("sc") is not None:
        out["sc_raw_cal"] = raw.get("sc")
        out["sc"] = fr.get("sc")
        out["age_s"] = fr.get("age_s")
        out["source"] = fr.get("source")
        out["frame_time"] = fr.get("time")
        out["sc_engine_scale"] = fr.get("sc_engine_scale")
        thr = float((frames or {}).get("threshold_s") or 600.0)
        out["threshold_s"] = thr
        out["stale"] = bool(fr.get("age_s") is None or fr.get("age_s") > thr)
        out["available"] = True
    else:
        out.setdefault("source", "")
        out.setdefault("age_s", None)
    return out


def merge_entropy_arbitration(body: Dict[str, Any]) -> Dict[str, Any]:
    """把 /api/status 的熵字段升级为单一可判定口径，写入 body["entropy_unified"]。

    仲裁优先级：live 真实样本（新鲜） > sc_live 尾部真认知帧（新鲜） > 快照（过期即 STALE）。
    """
    if not isinstance(body, dict):
        return {"authority": "none", "error": "body_not_dict"}

    live = _live_freshness()
    ed = body.get("entropy_detail") if isinstance(body.get("entropy_detail"), dict) else {}
    snap_sc = body.get("sc")
    snap_state = body.get("entropy_state") or ed.get("state")

    try:
        frames = entropy_frame_snapshot()
    except Exception as exc:  # noqa: BLE001
        frames = {"error": f"{type(exc).__name__}: {exc}"[:200],
                  "last_real": None, "threshold_s": 600.0}

    live_ok = bool(live.get("available") and live.get("sc") is not None and not live.get("stale"))
    frame = ((frames.get("last_measured") or frames.get("last_chat")) if isinstance(frames, dict) else None)
    threshold = float((frames or {}).get("threshold_s") or 600.0)
    frame_fresh = bool(frame and frame.get("age_s") is not None and frame["age_s"] <= threshold)

    if live_ok:
        authority = "live"
    elif frame_fresh:
        authority = "frame"
    else:
        authority = "snapshot_stale"

    if authority == "live":
        unified_sc, unified_state = live.get("sc"), live.get("state")
        note = ("live 真实样本新鲜，采 live 口径；注意 live.sc 为标定后未平滑值，"
                "帧 sc 含平滑，两者差异即标定/平滑口径分裂，见 live / frames.last_measured")
    elif authority == "frame":
        unified_sc, unified_state = frame.get("sc"), frame.get("state")
        note = "live 不可用，但 sc_live 尾部存在新鲜真认知帧，采帧口径"
    else:
        unified_sc, unified_state = None, "STALE"
        note = ("live 与真认知帧均不可用/过期：快照值不得当作现状，"
                "state 置 STALE、sc 置 null，避免旧值冒充 CRITICAL")

    payload = {
        "authority": authority,
        "sc": unified_sc,
        "state": unified_state,
        "stale": authority == "snapshot_stale",
        "threshold_s": threshold,
        "snapshot": {
            "source": ("entropy_detail" if ed else "engine_memory"),
            "sc": snap_sc,
            "state": snap_state,
            "frame_ts": ed.get("ts"),
            "raw": ed.get("raw"),
            "raw_cal": ed.get("raw_cal"),
            "usable": authority != "snapshot_stale",
            "caveat": "snapshot sc 与 sc_live 最近帧同源；live 与快照并存时以 unified 为准",
        },
        "live": live,
        "frames": frames,
        "divergence": {
            "live_sc": live.get("sc"),
            "snapshot_sc": snap_sc,
            "delta": (round(float(live["sc"]) - float(snap_sc), 4)
                      if live.get("sc") is not None and isinstance(snap_sc, (int, float)) else None),
            "same_frame": bool(live.get("frame_time") and ed.get("ts")
                               and str(live.get("frame_time")) == str(ed.get("ts"))),
            "snapshot_source": ("entropy_detail" if ed else
                                "engine_memory:entropy_detail 为空，快照 sc 取自引擎内存，"
                                "与 sc_live 帧非同源，delta 不可当同一帧误差"),
            "note": "live.sc 与 snapshot.sc 的差即口径差（同帧应为 0）；非 0 且 same_frame=false 表示快照落后一帧",
        },
        "note": note,
    }
    body["entropy_unified"] = payload
    return payload


def rsi_status_payload() -> Dict[str, Any]:
    try:
        from backend.evolution import rsi_guard  # noqa: PLC0415
        guard: Dict[str, Any] = rsi_guard.status()
    except Exception as exc:  # noqa: BLE001
        guard = {"error": f"{type(exc).__name__}: {exc}"[:300]}

    switches: Dict[str, Any] = {}
    for name, rel, key in _SWITCH_FILES:
        d = _read_json_file(rel, {}) or {}
        switches[name] = {
            "on": bool(d.get(key)),
            "ts": d.get("ts"),
            "by": d.get("by"),
            "level": d.get("level"),
            "note": d.get("note"),
            "file": rel,
        }
    on_vals = [v["on"] for v in switches.values()]
    consistent = len(set(on_vals)) <= 1

    loop_state = _read_json_file("sandbox/v8_code_sandbox/loop_state.json", {}) or {}
    periodic = _read_json_file("memory/evolution/v8_rsi_periodic_state.json", {}) or {}
    last_iter = periodic.get("last_self_iter_result") or {}

    return {
        "guard": guard,
        "switches": switches,
        "switch_consistency": {
            "consistent": consistent,
            "values": {k: v["on"] for k, v in switches.items()},
            "divergent": ([k for k, v in switches.items() if v["on"] != on_vals[0]]
                          if not consistent else []),
            "note": ("三处一致" if consistent else "三处主开关取值不一致，运行态以最后写入者为准，须人工对齐"),
        },
        "loop": {
            "paused": bool(loop_state.get("paused")),
            "paused_at": loop_state.get("paused_at"),
            "state_file": "sandbox/v8_code_sandbox/loop_state.json",
            "events_log": "logs/rsi_loop_events.jsonl",
            "events_log_age_s": _file_age_s("logs/rsi_loop_events.jsonl"),
        },
        "best": _read_json_file("memory/evolution/rsi_best.json", {}) or {},
        "periodic": {
            "ticks": periodic.get("ticks"),
            "continuous_rounds": periodic.get("continuous_rounds"),
            "last_self_iter_ts": periodic.get("last_self_iter_ts"),
            "last_self_iter_status": last_iter.get("status"),
            "last_self_iter_candidates": last_iter.get("candidate_count"),
            "last_self_iter_deployed": last_iter.get("deployed_count"),
            "last_self_iter_reason": last_iter.get("reason"),
            "last_entropy_refresh": periodic.get("last_entropy_refresh_result"),
        },
    }


def rsi_metrics_payload(minutes: Optional[float] = None) -> Dict[str, Any]:
    from backend.evolution import rsi_metrics  # noqa: PLC0415

    data = rsi_metrics.collect(minutes=minutes)
    loop = data.get("loop") or {}
    epochs = int(loop.get("epochs") or 0)
    applied = int(loop.get("applied") or 0)
    proposals = int(loop.get("proposals") or 0)

    data["iteration_success_rate"] = (applied / epochs) if epochs else None
    data["metric_scope"] = {
        "iteration_success_rate": ("applied / epochs；分母仅 kind==epoch_end 的真实迭代轮，"
                                   "运维事件（无 status 字段）不计入分母，避免口径被稀释"),
        "apply_rate": "applied / proposals；无提案轮不计入分母",
        "epochs": epochs,
        "proposals": proposals,
        "applied": applied,
    }
    data["best"] = _read_json_file("memory/evolution/rsi_best.json", {}) or {}
    return data


def sandbox_status_payload(max_recent: int = 10) -> Dict[str, Any]:
    from backend.api.v8_sandbox_status import build_v8_sandbox_status  # noqa: PLC0415
    return build_v8_sandbox_status(max_recent=int(max_recent))


def l4_status_payload(timeout: float = 0.6) -> Dict[str, Any]:
    port = int(_cfg("L4_GATEWAY_PORT", 1986) or 1986)
    host = "127.0.0.1"
    t0 = time.time()
    alive = False
    err = ""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            alive = (sock.connect_ex((host, port)) == 0)
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"[:200]
    return {
        "host": host,
        "port": port,
        "alive": alive,
        "latency_ms": round((time.time() - t0) * 1000, 1),
        "error": err,
        "module": "backend/api/l4_gateway.py",
        "note": "仅 TCP 连通探测；alive=False 表示网关进程未起，不代表 1985 主服务异常",
    }


def register_health_routes(app: Any, core: Any = None) -> None:
    """把 4 个只读端点挂到既有 Flask app 上（幂等：重复注册直接跳过）。"""
    from flask import jsonify, request  # noqa: PLC0415

    existing = {getattr(r, "rule", "") for r in getattr(app, "url_map", []).iter_rules()}

    if "/api/rsi/status" not in existing:
        @app.get("/api/rsi/status")
        def api_rsi_status() -> Any:
            try:
                return jsonify({"ok": True, **rsi_status_payload()})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}), 500

    if "/api/rsi/metrics" not in existing:
        @app.get("/api/rsi/metrics")
        def api_rsi_metrics() -> Any:
            try:
                raw = request.args.get("minutes")
                minutes = float(raw) if raw not in (None, "") else None
            except Exception:  # noqa: BLE001
                minutes = None
            try:
                return jsonify({"ok": True, **rsi_metrics_payload(minutes=minutes)})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}), 500

    if "/api/v8_sandbox/status" not in existing:
        @app.get("/api/v8_sandbox/status")
        def api_v8_sandbox_status() -> Any:
            try:
                raw = request.args.get("max_recent")
                n = int(raw) if raw not in (None, "") else 10
            except Exception:  # noqa: BLE001
                n = 10
            try:
                return jsonify({"ok": True, **sandbox_status_payload(max_recent=n)})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}), 500

    if "/api/l4/status" not in existing:
        @app.get("/api/l4/status")
        def api_l4_status() -> Any:
            try:
                return jsonify({"ok": True, **l4_status_payload()})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}), 500
