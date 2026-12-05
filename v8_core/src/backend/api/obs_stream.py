"""[P1-1 2026-11-06] 观测四本账聚合端点 + SSE 推流（只读旁路）。

背景：GUI 此前对 sc_live / wgh_decision_events / RSI 事件 / 变体评估的引用为 0，
手机端更是完全看不到；熵驱动、bias、策略变异这些"内部机制是否真在跑"没有任何
可视化证据，只能靠人工 grep 日志。本模块把它们统一成一份快照 + 一条 SSE 流：

    GET /api/obs/snapshot   一次性快照（JSON）
    GET /api/obs/stream     text/event-stream，默认 5s 一帧，内容变化才推

设计约束：
1) 纯只读：只读文件尾部与既有只读函数，不写任何账本、不触发 tick。
2) 绝不阻塞主流程：任何子项失败只降级为 {"error": ...}，不让端点整体 500。
3) 远程访问仍走 create_app 的令牌门（本模块不绕过任何安全校验）。
"""
from __future__ import annotations

import glob
import json
import os
import time
from typing import Any, Dict, List, Optional

# ── [V8-VARIANT e29907721_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29907721_probe_60
    import time as _v8_time_e29907721_probe_60
    _V8_T0_e29907721_probe_60 = _v8_time_e29907721_probe_60.monotonic()
    _V8_BUDGET_e29907721_probe_60 = 60.0

    def _v8_report_e29907721_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29907721_probe_60.monotonic() - _V8_T0_e29907721_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29907721_probe_60) and _used > _V8_BUDGET_e29907721_probe_60
        print("[V8-VARIANT e29907721_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29907721_probe_60, _over), flush=True)

    _v8_atexit_e29907721_probe_60.register(_v8_report_e29907721_probe_60)
except Exception:  # noqa: BLE001
    pass


__all__ = ["snapshot", "register_obs_routes"]

_MAX_SERIES = 40


def _root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _rel(path: str) -> str:
    try:
        return os.path.relpath(path, _root()).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return path


def _find(pattern: str, dirs: Optional[List[str]] = None) -> Optional[str]:
    """在 memory/logs/data 下按通配找最新匹配文件。"""
    root = _root()
    base = dirs or ["memory", "logs", "data", "memory/evolution"]
    best, best_m = None, -1.0
    for d in base:
        for p in glob.glob(os.path.join(root, d, "**", pattern), recursive=True):
            try:
                m = os.path.getmtime(p)
            except Exception:  # noqa: BLE001
                continue
            if m > best_m:
                best, best_m = p, m
    return best


def _tail_jsonl(path: Optional[str], limit: int = 40) -> List[Dict[str, Any]]:
    """读 jsonl 尾部若干行（容忍坏行）。"""
    if not path or not os.path.exists(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, 256 * 1024)
            f.seek(size - block)
            raw = f.read().decode("utf-8", "replace").splitlines()
    except Exception:  # noqa: BLE001
        return []
    for ln in raw[-limit:]:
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


def _file_meta(path: Optional[str]) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {"path": None, "exists": False}
    try:
        st = os.stat(path)
        return {"path": _rel(path), "exists": True,
                "size": st.st_size, "mtime": st.st_mtime,
                "age_s": round(time.time() - st.st_mtime, 1),
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}
    except Exception as exc:  # noqa: BLE001
        return {"path": _rel(path), "exists": True, "error": f"{type(exc).__name__}: {exc}"}


def _sc_block() -> Dict[str, Any]:
    """意识熵：曲线 + bias 灯 + 供源归因。"""
    from backend.evolution import sc_self_drive as sd

    live_path = None
    try:
        live_path = sd.live_path()
    except Exception:  # noqa: BLE001
        live_path = _find("sc_live.jsonl")
    series: List[Dict[str, Any]] = []
    for r in _tail_jsonl(live_path, _MAX_SERIES):
        try:
            series.append({
                "t": r.get("ts") or r.get("time") or r.get("timestamp"),
                "sc": round(float(r.get("sc") or 0.0), 4),
                "state": r.get("state") or "",
                "source": r.get("source") or "",
                "real_frame_class": r.get("real_frame_class") or "",
                "carried": bool(r.get("carried")),
            })
        except Exception:  # noqa: BLE001
            continue
    block: Dict[str, Any] = {"file": _file_meta(live_path), "series": series}
    try:
        from backend.evolution import sc_entropy_guidance as g
        block["latest"] = g.read_latest_sc() or {}
        block["bias"] = g.get_exploration_bias() or {}
    except Exception as exc:  # noqa: BLE001
        block["error"] = f"{type(exc).__name__}: {exc}"
    try:
        block["self_drive"] = {k: v for k, v in (sd.status() or {}).items()
                               if k in ("enabled", "interval_s", "snapshot_rows",
                                        "self_drive_ticks", "last_write", "last_result")}
    except Exception:  # noqa: BLE001
        block["self_drive"] = {}
    return block


def _decision_block() -> Dict[str, Any]:
    """决策分支：事件尾部 + 分支计数 + 最近池放大证据。"""
    path = _find("wgh_decision_events*.jsonl")
    rows = _tail_jsonl(path, 60)
    branches: Dict[str, int] = {}
    recent: List[Dict[str, Any]] = []
    for r in rows:
        b = str(r.get("branch") or r.get("decision_point") or "unknown")
        branches[b] = branches.get(b, 0) + 1
        # 真实 schema：bias 在顶层 bias/bias_applied，明细在 bias_detail（_norm_bias 产物）
        bi = r.get("bias_detail") or r.get("bias_info") or {}
        recent.append({
            "t": r.get("ts") or r.get("time"),
            "point": r.get("decision_point") or "",
            "branch": r.get("branch") or "",
            "bias": (r.get("bias") if r.get("bias") is not None else bi.get("bias")),
            "channel": bi.get("bias_channel"),
            "pool_base": bi.get("pool_base"),
            "pool_scaled": bi.get("pool_scaled"),
            "pool_size": r.get("pool_size"),
            "supply": bi.get("sc_supply_class"),
            "sc_branch": bi.get("sc_branch") or r.get("branch"),
            "sc_stale": bi.get("sc_stale"),
        })
    return {"file": _file_meta(path), "branch_counts": branches,
            "recent": recent[-15:]}


def _rsi_block() -> Dict[str, Any]:
    """RSI：周期态 + 轨迹尾部 + 事件流。"""
    out: Dict[str, Any] = {}
    root = _root()
    st = os.path.join(root, "memory", "evolution", "v8_rsi_periodic_state.json")
    if os.path.exists(st):
        try:
            with open(st, encoding="utf-8") as f:
                d = json.load(f)
            out["periodic_state"] = d if isinstance(d, dict) else {"value": d}
            out["periodic_file"] = _file_meta(st)
        except Exception:  # noqa: BLE001
            pass
    tr = os.path.join(root, "memory", "evolution", "rsi_trajectory.json")
    if os.path.exists(tr):
        try:
            with open(tr, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                out["trajectory_tail"] = d[-15:]
            elif isinstance(d, dict):
                for k in ("trajectory", "history", "points"):
                    if isinstance(d.get(k), list):
                        out["trajectory_tail"] = d[k][-15:]
                        break
                else:
                    out["trajectory_summary"] = {k: v for k, v in d.items()
                                                 if not isinstance(v, (list, dict))}
            out["trajectory_file"] = _file_meta(tr)
        except Exception:  # noqa: BLE001
            pass
    ev = _find("*rsi*event*.jsonl") or _find("rsi_loop_events*.json*")
    out["events_file"] = _file_meta(ev)
    out["events"] = _tail_jsonl(ev, 15)
    return out


def _variant_block() -> Dict[str, Any]:
    """变体评估：最近评估事件（文件缺失则 exists=false，不臆造）。"""
    path = (_find("*variant*eval*.jsonl") or _find("*variant*.jsonl")
            or _find("*variant*.json"))
    block: Dict[str, Any] = {"file": _file_meta(path)}
    if path and path.endswith(".jsonl"):
        block["recent"] = _tail_jsonl(path, 15)
    elif path and path.endswith(".json"):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, list):
                block["recent"] = d[-15:]
            elif isinstance(d, dict):
                block["recent"] = [d]
        except Exception as exc:  # noqa: BLE001
            block["error"] = f"{type(exc).__name__}: {exc}"
    return block


def _problems_block() -> Dict[str, Any]:
    """[PROBLEM-LEDGER-20261106] 问题账本快照：手机端可直接看"发现了哪些新问题"。"""
    from backend.evolution import problem_ledger as _pl
    st = _pl.stats()
    top = _pl.top_problems(5)
    return {
        "stats": st,
        "top": [{"scale": r.get("scale"), "weight": r.get("weight"),
                 "count": r.get("count"), "chains": len(r.get("chains") or []),
                 "sig": r.get("sig"), "last_ts": r.get("last_ts"),
                 "samples": (r.get("samples") or [])[:1]} for r in top],
        "drive": _pl.drive_targets(1).get("policy"),
        "families": [{"family": f.get("family"), "sigs": f.get("sigs"),
                      "count": f.get("count"), "scale": f.get("scale"),
                      "weight": f.get("weight")} for f in _pl.families(3)],
    }


def snapshot() -> Dict[str, Any]:
    """四本账一次性聚合快照。子项独立 try，互不牵连。"""
    snap: Dict[str, Any] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "epoch": round(time.time(), 3)}
    for key, fn in (("sc", _sc_block), ("decision", _decision_block),
                    ("rsi", _rsi_block), ("variant", _variant_block),
                    ("problems", _problems_block)):
        try:
            snap[key] = fn()
        except Exception as exc:  # noqa: BLE001
            snap[key] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
    return snap


def _signature(snap: Dict[str, Any]) -> str:
    """变化指纹：只取会变的度量，避免整包 JSON 比对开销。"""
    try:
        sc = snap.get("sc") or {}
        bias = (sc.get("bias") or {})
        dec = snap.get("decision") or {}
        rsi = snap.get("rsi") or {}
        series = sc.get("series") or []
        return "|".join([
            str(len(series)),
            str((series[-1] or {}).get("sc") if series else None),
            str(bias.get("bias")), str(bias.get("branch")), str(bias.get("supply_class")),
            str(len(dec.get("recent") or [])),
            str(len(rsi.get("events") or [])),
            str((rsi.get("periodic_state") or {}).get("period") if isinstance(rsi.get("periodic_state"), dict) else ""),
        ])
    except Exception:  # noqa: BLE001
        return str(time.time())


def register_obs_routes(app: Any) -> None:
    """把 /api/obs/* 挂到既有 Flask app（幂等：重复注册直接返回）。"""
    if getattr(app, "_obs_routes_registered", False):
        return
    from flask import Response, jsonify, request

    @app.get("/api/obs/snapshot")
    def api_obs_snapshot():  # noqa: ANN202
        return jsonify({"ok": True, "data": snapshot()})

    @app.get("/api/obs/stream")
    def api_obs_stream():  # noqa: ANN202
        interval = 5.0
        try:
            interval = max(1.0, min(30.0, float(request.args.get("interval") or 5.0)))
        except Exception:  # noqa: BLE001
            interval = 5.0

        def _stream():  # noqa: ANN202
            last = None
            try:
                while True:
                    snap = snapshot()
                    sig = _signature(snap)
                    if sig != last:
                        last = sig
                        yield ("data: " + json.dumps(
                            {"event": "obs", "data": snap}, ensure_ascii=False) + "\n\n")
                    else:
                        yield ": keepalive\n\n"
                    time.sleep(interval)
            except GeneratorExit:
                return
            except Exception as exc:  # noqa: BLE001
                yield ("data: " + json.dumps(
                    {"event": "error", "error": f"{type(exc).__name__}: {exc}"},
                    ensure_ascii=False) + "\n\n")
                return

        return Response(_stream(), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    app._obs_routes_registered = True


if __name__ == "__main__":  # 本地自检：直接打印快照摘要
    import sys
    sys.path.insert(0, _root())
    s = snapshot()
    print(json.dumps({
        "sc_latest": (s.get("sc") or {}).get("latest"),
        "bias": (s.get("sc") or {}).get("bias"),
        "series_n": len((s.get("sc") or {}).get("series") or []),
        "decision_branches": (s.get("decision") or {}).get("branch_counts"),
        "rsi_events_n": len((s.get("rsi") or {}).get("events") or []),
        "variant_file": (s.get("variant") or {}).get("file"),
    }, ensure_ascii=False, indent=2))
