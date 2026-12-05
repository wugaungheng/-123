"""L4 服务端网关：将 V8 8 个技能包核心能力暴露为 HTTP API（独立进程，端口 1986）。

设计要点：
- 独立 Flask app，不依赖 / 不修改运行中的 GUI daemon（1985 端口服务）。
- 复用 V8 AccessTokenManager 鉴权（data/security/access_tokens.json，多进程热重载）。
- 全部 /api/l4/* 端点需有效令牌（Header X-Access-Token / ?token= / JSON token）。
- /api/l4/healthz 免令牌最小存活探测（供负载均衡 / 连接器可用性探测）。
- SSE 端点 /api/l4/sse/events 满足 WorkBuddy streamableHttp / SSE 要求。
- 各端点懒加载目标模块，统一 JSON 响应 {ok, result|error, latency_ms}。

运行：cd <V8_DIR> && python -m backend.api.l4_gateway
"""

from __future__ import annotations

import json
import logging
import time
from functools import wraps
from typing import Any

from flask import Flask, Response, g, jsonify, request, stream_with_context

from .. import config
from ..security.access_token import AccessTokenManager

# ── [V8-VARIANT e29912555_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912555_probe_60
    import time as _v8_time_e29912555_probe_60
    _V8_T0_e29912555_probe_60 = _v8_time_e29912555_probe_60.monotonic()
    _V8_BUDGET_e29912555_probe_60 = 60.0

    def _v8_report_e29912555_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912555_probe_60.monotonic() - _V8_T0_e29912555_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912555_probe_60) and _used > _V8_BUDGET_e29912555_probe_60
        print("[V8-VARIANT e29912555_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912555_probe_60, _over), flush=True)

    _v8_atexit_e29912555_probe_60.register(_v8_report_e29912555_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["require_token", "ok", "l4_healthz", "l4_health", "l4_rsi_classify_failure", "l4_rsi_guard_status", "l4_rsi_goal_queue", "l4_rsi_goal_queue_enqueue", "l4_rsi_metrics", "l4_rsi_closed_loop_status", "l4_skills_match", "l4_skills_search", "l4_skills_extract", "l4_skills_crystallize", "l4_skills_status", "l4_memory_recall", "l4_memory_store", "l4_memory_embed", "l4_memory_stats", "l4_agents_list", "l4_agents_route", "l4_security_classify_risk", "l4_security_scan", "l4_security_approve", "l4_tts", "l4_asr", "l4_entropy_sc", "l4_entropy_events", "l4_training_test_skill", "l4_training_status", "l4_sse_events"]

logger = logging.getLogger("l4_gateway")
logging.basicConfig(level=logging.INFO)

GATEWAY_HOST = "0.0.0.0"
GATEWAY_PORT = int(getattr(config, "L4_GATEWAY_PORT", 1986))

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False
app.json.ensure_ascii = False

_tokens = AccessTokenManager.get_instance()


# ---------------------------------------------------------------- 鉴权
def _extract_token() -> str:
    tok = request.headers.get("X-Access-Token", "")
    if not tok:
        tok = request.args.get("token", "")
    if not tok:
        body = request.get_json(silent=True) or {}
        tok = str(body.get("token") or "")
    return tok.strip()


def require_token(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        verdict = _tokens.validate(_extract_token())
        if not verdict.get("ok"):
            return jsonify({
                "ok": False,
                "error": "invalid or expired access token",
                "access_denied": True,
                "reason": verdict.get("reason", "invalid"),
            }), 403
        g.access_token_id = verdict.get("token_id")
        g.access_expires_at = verdict.get("expires_at")
        return fn(*args, **kwargs)
    return wrapper


def _timed(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        t0 = time.time()
        try:
            res = fn(*args, **kwargs)
            if isinstance(res, tuple):
                return res
            return res, 200
        except Exception as exc:  # noqa: BLE001
            return jsonify({
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "latency_ms": round((time.time() - t0) * 1000, 1),
            }), 500
    return wrapper


def ok(result: Any, status: int = 200, **extra) -> tuple[Response, int]:
    return jsonify({"ok": True, "result": result, **extra}), status


# ---------------------------------------------------------------- 端点
@app.route("/api/l4/healthz", methods=["GET"])
def l4_healthz() -> Any:
    """免令牌最小存活探测：仅返回网关进程状态与时间。"""
    return jsonify({"ok": True, "service": "v8-l4-gateway",
                    "ts": time.time()})


@app.route("/api/l4/health", methods=["GET"])
@require_token
@_timed
def l4_health() -> Any:
    caps = [
        "rsi.classify_failure", "rsi.guard_status",
        "rsi.goal_queue", "rsi.goal_queue.enqueue", "rsi.metrics", "rsi.closed_loop_status",
        "skills.match", "skills.search", "skills.extract", "skills.crystallize", "skills.status",
        "memory.recall", "memory.store", "memory.embed", "memory.stats",
        "agents.list", "agents.route",
        "security.classify_risk", "security.scan", "security.approve",
        "tts", "asr",
        "entropy.sc", "entropy.events",
        "training.test_skill", "training.status",
        "sse.events",
    ]
    return ok({"service": "v8-l4-gateway", "version": "1.0",
               "caps": caps, "endpoints_count": len(caps),
               "auth": "X-Access-Token"})


# ---- pkg01 RSI 自迭代 ----
@app.route("/api/l4/rsi/classify_failure", methods=["POST"])
@require_token
@_timed
def l4_rsi_classify_failure() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..evolution.failure_lesson import classify_failure
    return ok(classify_failure(text))


@app.route("/api/l4/rsi/guard_status", methods=["GET"])
@require_token
@_timed
def l4_rsi_guard_status() -> Any:
    from ..evolution import rsi_guard
    return ok(rsi_guard.status())


def _wgh_queue_path() -> str:
    from pathlib import Path
    return str(Path(__file__).resolve().parents[2] / "data" / "wgh_goal_queue.jsonl")


def _load_wgh_queue(queue_path: str) -> list[dict]:
    import os
    if not os.path.exists(queue_path):
        return []
    recs: list[dict] = []
    with open(queue_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            recs.append(rec)
    return recs


@app.route("/api/l4/rsi/goal_queue", methods=["GET"])
@require_token
@_timed
def l4_rsi_goal_queue() -> Any:
    """查询 WGH 目标指令队列（data/wgh_goal_queue.jsonl）。

    支持参数：status=pending|completed|failed、domain=file|code|...、limit=默认200。
    """
    limit = int(request.args.get("limit") or 200)
    status = (request.args.get("status") or "").strip()
    domain = (request.args.get("domain") or "").strip()
    recs = _load_wgh_queue(_wgh_queue_path())
    filtered = recs
    if status:
        filtered = [r for r in filtered if r.get("status") == status]
    if domain:
        filtered = [r for r in filtered if r.get("domain") == domain]
    total = len(recs)
    counts = {"pending": 0, "completed": 0, "failed": 0, "in_progress": 0, "other": 0}
    for r in recs:
        s = r.get("status")
        if s in counts:
            counts[s] += 1
        else:
            counts["other"] += 1
    return ok({"total": total, "counts": counts, "filter": {"status": status or None, "domain": domain or None},
               "returned": len(filtered[:limit]), "items": filtered[:limit]})


@app.route("/api/l4/rsi/goal_queue/enqueue", methods=["POST"])
@require_token
@_timed
def l4_rsi_goal_queue_enqueue() -> Any:
    """入队一条 WGH 目标指令（复用 WghScheduler.enqueue_goal_global 防重复）。"""
    data = request.get_json(silent=True) or {}
    goal = data.get("goal")
    if goal is None:
        return jsonify({"ok": False, "error": "缺少 goal（字符串或字典）"}), 400
    if not isinstance(goal, (str, dict)) or (isinstance(goal, dict) and not goal):
        return jsonify({"ok": False, "error": "goal 必须是字符串或非空字典"}), 400
    domain = str(data.get("domain") or "file")
    status = str(data.get("status") or "pending")
    from ..agents.wgh_goal_generator import WghScheduler
    queue_path = _wgh_queue_path()
    enqueued = WghScheduler.enqueue_goal_global(goal, domain=domain, status=status, queue_path=queue_path)
    return ok({"enqueued": enqueued, "domain": domain, "status": status,
               "queue_path": queue_path,
               "note": "enqueued=False 表示重复 pending 目标已跳过"})


@app.route("/api/l4/rsi/metrics", methods=["GET"])
@require_token
@_timed
def l4_rsi_metrics() -> Any:
    """RSI 迭代指标：evolution_state + deploy_benchmark + hot_reload 三源汇总。"""
    import os
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    state: dict = {}
    esp = os.path.join(str(root), "memory", "evolution", "evolution_state.json")
    if os.path.exists(esp):
        with open(esp, "r", encoding="utf-8") as f:
            try:
                state = json.load(f)
            except Exception:
                state = {}
    # deploy_benchmark 统计
    dbp = os.path.join(str(root), "memory", "evolution", "deploy_benchmark.jsonl")
    db_total = db_ok = 0
    if os.path.exists(dbp):
        with open(dbp, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                db_total += 1
                if d.get("ok"):
                    db_ok += 1
    # hot_reload 统计（kind=applied）
    hrp = os.path.join(str(root), "memory", "evolution", "hot_reload.jsonl")
    hr_total = hr_applied = 0
    hr_last_patch = None
    if os.path.exists(hrp):
        with open(hrp, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                hr_total += 1
                if d.get("kind") == "applied":
                    hr_applied += 1
                    hr_last_patch = d.get("patch_id")
    meta = state.get("self_iteration") or {}
    return ok({
        "cycle": {"stage": state.get("stage"), "total_cycles": state.get("total_cycles"),
                  "iteration_count": meta.get("iteration_count"),
                  "last_iteration": meta.get("last_ts"),
                  "last_reason": meta.get("last_reason"),
                  "updated_at": state.get("updated_at")},
        "success_rate": state.get("success_rate"),
        "success_rate_source": state.get("success_rate_source"),
        "deploy_benchmark": {"total": db_total, "passed": db_ok,
                             "pass_rate": round(db_ok / db_total, 6) if db_total else None},
        "hot_reload": {"total": hr_total, "applied": hr_applied, "last_patch_id": hr_last_patch},
        "tasks": {"generated": state.get("tasks_generated"), "completed": state.get("tasks_completed")},
        "discovery_count": state.get("discovery_count"),
        "synthesis_count": state.get("synthesis_count"),
        "last_deploy": state.get("last_deploy"),
    })


@app.route("/api/l4/rsi/closed_loop_status", methods=["GET"])
@require_token
@_timed
def l4_rsi_closed_loop_status() -> Any:
    """WGH 闭环状态：config 开关 + 队列待消费数。"""
    from .. import config
    enabled = bool(getattr(config, "SC_WGH_CLOSED_LOOP_ENABLED", False))
    goal = str(getattr(config, "SC_WGH_CLOSED_LOOP_GOAL", "") or "")
    async_enabled = bool(getattr(config, "WGH_CLOSED_LOOP_ASYNC_ENABLED", False))
    counts = {"pending": 0, "completed": 0, "failed": 0, "in_progress": 0}
    for r in _load_wgh_queue(_wgh_queue_path()):
        s = r.get("status")
        if s in counts:
            counts[s] += 1
    return ok({"closed_loop_enabled": enabled, "closed_loop_goal": goal,
               "async_enabled": async_enabled,
               "queue_counts": counts,
               "active": enabled and counts.get("pending", 0) > 0})


# ---- pkg02 技能结晶 ----
@app.route("/api/l4/skills/match", methods=["POST"])
@require_token
@_timed
def l4_skills_match() -> Any:
    data = request.get_json(silent=True) or {}
    user_text = str(data.get("user_text") or data.get("text") or "")
    skills = data.get("skills") or []
    top_k = int(data.get("top_k") or 3)
    if not user_text:
        return jsonify({"ok": False, "error": "缺少 user_text"}), 400
    from ..core.skill_matcher import match_skills
    return ok(match_skills(user_text, skills, top_k=top_k))


@app.route("/api/l4/skills/search", methods=["POST"])
@require_token
@_timed
def l4_skills_search() -> Any:
    data = request.get_json(silent=True) or {}
    query = str(data.get("query") or "")
    top_k = int(data.get("top_k") or 5)
    if not query:
        return jsonify({"ok": False, "error": "缺少 query"}), 400
    from ..agents.skill_registry import search_skills
    return ok(search_skills(query, top_k=top_k))


def _run_skills_extract(data) -> dict:
    """技能提炼公共实现：调用 SkillExtractor.extract 真实链路并落盘。

    参数: dict  请求体，支持 backfill / domain
      backfill: bool = False  历史产物补录模式：刷新已有自动技能，将累积经验回填技能库
      domain:   str  = ""     按领域过滤返回统计（如 self_evolution / data_analysis）；空则全量
    """
    backfill = bool(data.get("backfill", False))
    domain = str(data.get("domain", "")).strip()
    from ..evolution.skill_extractor import SkillExtractor
    ex = SkillExtractor(verbose=False)
    result = ex.extract(backfill=backfill)
    result["backfill"] = backfill
    if domain:
        clusters = result.get("clusters", {})
        domain_clusters = {k: v for k, v in clusters.items() if k.split("/", 1)[0] == domain}
        result["domain"] = domain
        result["domain_clusters"] = domain_clusters
    return result


@app.route("/api/l4/skills/extract", methods=["POST"])
@require_token
@_timed
def l4_skills_extract() -> Any:
    """技能提炼（服务端真实执行）：从成功经验库提炼技能并落盘。"""
    return ok(_run_skills_extract(request.get_json(silent=True) or {}))


@app.route("/api/l4/skills/crystallize", methods=["POST"])
@require_token
@_timed
def l4_skills_crystallize() -> Any:
    """技能结晶（crystallize）：主动触发成功经验 → 技能结晶落盘。

    与 /skills/extract 同链路，语义化入口：适合对指定领域（domain）做
    批量历史经验结晶（backfill=True 时刷新同名技能并回填累积经验）。
    """
    return ok(_run_skills_extract(request.get_json(silent=True) or {}))


@app.route("/api/l4/skills/status", methods=["GET"])
@require_token
@_timed
def l4_skills_status() -> Any:
    """技能库只读状态：技能目录文件数、库条目数、来源分布。"""
    from ..evolution.skill_extractor import SkillExtractor
    ex = SkillExtractor(verbose=False)
    return ok(ex.status())


# ---- pkg03 统一记忆 ----
@app.route("/api/l4/memory/recall", methods=["POST"])
@require_token
@_timed
def l4_memory_recall() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    limit = int(data.get("limit") or 5)
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..memory.unified_memory import UnifiedMemory
    um = UnifiedMemory(db_path=None, verbose=False)
    return ok(um.query(text, limit=limit))


@app.route("/api/l4/memory/store", methods=["POST"])
@require_token
@_timed
def l4_memory_store() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..memory.unified_memory import UnifiedMemory
    um = UnifiedMemory(db_path=None, verbose=False)
    name = str(data.get("name") or "l4-smoke")
    return ok(um.remember(name=name, content=text))


@app.route("/api/l4/memory/embed", methods=["POST"])
@require_token
@_timed
def l4_memory_embed() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..memory.semantic_index import LocalHashEmbedder
    emb = LocalHashEmbedder(dim=1024)
    vec = emb.embed(text)
    return ok({"dim": len(vec), "vec_head": vec[:8],
               "model": emb.model})


@app.route("/api/l4/memory/stats", methods=["GET"])
@require_token
@_timed
def l4_memory_stats() -> Any:
    from ..memory.unified_memory import UnifiedMemory
    um = UnifiedMemory(db_path=None, verbose=False)
    return ok(um.stats())


# ---- pkg04 多智能体编排 ----
def _deep_plain(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: _deep_plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_deep_plain(v) for v in obj]
    if hasattr(obj, "__dict__"):
        return _deep_plain(vars(obj))
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


@app.route("/api/l4/agents/list", methods=["GET"])
@require_token
@_timed
def l4_agents_list() -> Any:
    from ..agents import agent_registry
    return ok(_deep_plain(agent_registry.list_agents()))


@app.route("/api/l4/agents/route", methods=["POST"])
@require_token
@_timed
def l4_agents_route() -> Any:
    data = request.get_json(silent=True) or {}
    task = str(data.get("task") or "")
    if not task:
        return jsonify({"ok": False, "error": "缺少 task"}), 400

    from ..agents.subagent_manager import wgh_route_task
    return ok(wgh_route_task(task))


# ---- pkg05 免疫安全 ----
@app.route("/api/l4/security/classify_risk", methods=["POST"])
@require_token
@_timed
def l4_security_classify_risk() -> Any:
    data = request.get_json(silent=True) or {}
    tool_name = str(data.get("tool_name") or data.get("tool") or "")
    args = data.get("args") or {}
    if not tool_name:
        return jsonify({"ok": False, "error": "缺少 tool_name"}), 400
    from ..security.risk_guard import classify_risk
    return ok(classify_risk(tool_name, args))


@app.route("/api/l4/security/scan", methods=["POST"])
@require_token
@_timed
def l4_security_scan() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..security.immune import scan_text
    return ok(scan_text(text))


@app.route("/api/l4/security/approve", methods=["POST"])
@require_token
@_timed
def l4_security_approve() -> Any:
    """真实审批：调用 ApprovalGate.request_approval，而非固定占位模板。

    参数兼容：tool_name|tool；arguments|args；risk（字符串或 float 兼容）；
    strict_mode|strict。
    """
    data = request.get_json(silent=True) or {}
    tool_name = str(data.get("tool_name") or data.get("tool") or "")
    args = data.get("arguments") or data.get("args") or {}
    if not isinstance(args, dict):
        args = {"value": args}
    strict = bool(data.get("strict_mode") or data.get("strict") or False)
    # risk 规整为字符串（兼容历史 float 契约：>=0.8→high / >=0.5→medium / 其余→low）
    risk_raw = data.get("risk")
    if isinstance(risk_raw, (int, float)):
        risk = "high" if float(risk_raw) >= 0.8 else ("medium" if float(risk_raw) >= 0.5 else "low")
    else:
        risk = str(risk_raw or "low").strip().lower() or "low"
    # 真实定级优先：用工具名+参数过 risk_guard.classify_risk，定级成功则覆盖携带 risk
    try:
        from ..security.risk_guard import classify_risk
        verdict = classify_risk(tool_name, args) or {}
        real_risk = verdict.get("level") or verdict.get("risk") or ""
        if real_risk:
            risk = str(real_risk).lower()
    except Exception:  # noqa: BLE001
        pass
    from ..security.approval_gate import ApprovalGate
    gate = ApprovalGate()
    result = gate.request_approval(
        action={"tool": tool_name, "arguments": args},
        risk=risk, strict_mode=strict)
    result["gate_ready"] = True
    result["policy"] = "real_approval_gate"
    result["risk_used"] = risk
    return ok(result)


# ---- pkg06 语音具身 ----
@app.route("/api/l4/tts", methods=["POST"])
@require_token
@_timed
def l4_tts() -> Any:
    data = request.get_json(silent=True) or {}
    text = str(data.get("text") or "")
    if not text:
        return jsonify({"ok": False, "error": "缺少 text"}), 400
    from ..tools.tts_engine import synthesize_mp3
    mp3 = synthesize_mp3(text, voice=data.get("voice") or None,
                         rate=data.get("rate") or None)
    if not mp3:
        return jsonify({"ok": False, "error": "合成结果为空（edge-tts 不可用或文本清洗后为空）"}), 422
    from flask import send_file
    import io
    return send_file(io.BytesIO(mp3), mimetype="audio/mpeg",
                     as_attachment=False, download_name="tts.mp3", max_age=0)


@app.route("/api/l4/asr", methods=["POST"])
@require_token
@_timed
def l4_asr() -> Any:
    """接收 multipart 音频文件（字段 audio）或 JSON {audio_path}，转写为文本。"""
    import os
    import tempfile
    from ..multimodal.engine import audio_transcribe
    audio_path = ""
    if request.files and "audio" in request.files:
        f = request.files["audio"]
        fd, tmp = tempfile.mkstemp(suffix=".wav" if f.filename and f.filename.lower().endswith(".wav") else ".bin")
        os.close(fd)
        f.save(tmp)
        audio_path = tmp
    else:
        data = request.get_json(silent=True) or {}
        audio_path = str(data.get("audio_path") or "")
    if not audio_path or not os.path.exists(audio_path):
        return jsonify({"ok": False, "error": "缺少有效音频（multipart audio 或 audio_path）"}), 400
    res = audio_transcribe(audio_path=audio_path, language=request.args.get("language"))
    return ok(res)


# ---- pkg07 熵监控 ----
@app.route("/api/l4/entropy/sc", methods=["POST"])
@require_token
@_timed
def l4_entropy_sc() -> Any:
    """意识熵读数：优先读落盘 sc_trace.jsonl 真实 S_c，无数据时回退 connector 的 base。

    修复参数契约：connector 传 float base 时包装为 {"S_c": base} 交由 rec_sc 处理，
    不再因 float 不匹配 dict 而恒返回 0.0。
    """
    data = request.get_json(silent=True) or {}
    base = data.get("base")
    try:
        fallback = float(data.get("fallback", 0.0))
    except (TypeError, ValueError):  # noqa: BLE001
        fallback = 0.0
    from ..core.sc_unified import read_unified_trace, rec_sc
    try:
        utr = read_unified_trace(max_age_s=3600.0, scan_lines=60)
    except Exception:  # noqa: BLE001
        utr = {}
    if utr:
        rec = utr.get("record") or {}
        sc = rec.get("S_c")
        if sc is None and isinstance(rec.get("sc_theory2"), dict):
            sc = rec["sc_theory2"].get("S_c")
        if sc is not None:
            return ok({"S_c": sc, "source": utr.get("source"),
                       "state": utr.get("state"), "age_s": utr.get("age_s"),
                       "real": True})
    # 无落盘真实读数：包装 connector 的 float base（{"S_c": base}），回退到 base 而非恒 0
    try:
        base_rec = {"S_c": float(base)} if base is not None else None
    except (TypeError, ValueError):  # noqa: BLE001
        base_rec = None
    val = rec_sc(base_rec, fallback=fallback)
    return ok({"S_c": val, "source": "request_base",
               "real": False, "note": "sc_trace 暂无新鲜读数，回退请求基线"})


@app.route("/api/l4/entropy/events", methods=["GET"])
@require_token
@_timed
def l4_entropy_events() -> Any:
    """熵事件：读取落盘 memory/evolution/entropy_events.jsonl 尾部最近 N 条。

    修复：不再读进程内存 ring（重启即丢），改读持久化事件文件。
    """
    try:
        limit = max(1, min(int(request.args.get("limit") or 20), 500))
    except (TypeError, ValueError):  # noqa: BLE001
        limit = 20
    from ..core.sc_unified import read_jsonl_tail
    events = read_jsonl_tail("memory/evolution/entropy_events.jsonl",
                             scan_lines=limit)
    # 最新在前
    events = list(reversed(events))
    return ok({
        "events": events,
        "count": len(events),
        "source": "memory/evolution/entropy_events.jsonl",
        "limit": limit,
        "note": "读取落盘事件文件尾部最近 N 条（进程内存 ring 已不再作为数据源）",
    })


# ---- pkg08 本地微调 ----
@app.route("/api/l4/training/test_skill", methods=["POST"])
@require_token
@_timed
def l4_training_test_skill() -> Any:
    data = request.get_json(silent=True) or {}
    art = data.get("art") or data.get("artifact") or {}
    if not art:
        return jsonify({"ok": False, "error": "缺少 art/artifact"}), 400
    from ..training.wgh_test_gate import test_skill
    return ok(test_skill(art))


@app.route("/api/l4/training/status", methods=["GET"])
@require_token
@_timed
def l4_training_status() -> Any:
    from ..training import self_finetune
    return ok({"engine": "SelfFinetuneEngine", "module_imported": True,
               "toolchain_check": self_finetune.ensure_toolchain.__doc__
               if hasattr(self_finetune, "ensure_toolchain") else None})


# ---- SSE 流式 ----
@app.route("/api/l4/sse/events", methods=["GET"])
@require_token
def l4_sse_events() -> Any:
    def gen() -> Any:
        yield "event: hello\ndata: {\"msg\": \"v8-l4-gateway connected\"}\n\n"
        yield "event: status\ndata: {\"ok\": true, \"service\": \"v8-l4-gateway\", \"ts\": " + str(time.time()) + "}\n\n"
        yield "event: done\ndata: {\"msg\": \"stream end\"}\n\n"
    return Response(stream_with_context(gen()),
                    mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no"})


if __name__ == "__main__":
    import argparse
    # pkg02 技能索引预热：进程启动时加载内置技能库（skills_library.json + 6 域专精），
    # 使 /skills/search 返回真实技能检索结果而非恒空（历史缺陷根因：SKILL_REGISTRY 未预热）。
    try:
        from ..agents.skill_registry import load_builtin_domains
        _warmed = load_builtin_domains()
        logger.info("pkg02 skill index warmed: registered=%s", _warmed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pkg02 skill index warmup failed: %s", exc)
    ap = argparse.ArgumentParser(description="V8 L4 service gateway")
    ap.add_argument("--port", type=int, default=GATEWAY_PORT)
    args = ap.parse_args()
    port = int(args.port or GATEWAY_PORT)
    logger.info("L4 gateway starting on %s:%s", GATEWAY_HOST, port)
    app.run(host=GATEWAY_HOST, port=port, threaded=True)
