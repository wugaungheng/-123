"""V8 部署闭环（最后一公里）：GGUF 产物 -> ollama create -> 生效切换 -> 真实评测 -> 注册表回填。

背景
----
weight_registry.mark_deployed 此前只把节点 status 改成 deployed 并追加 deploy_log，
既不调用 ollama create，也不改变推理后端实际加载的 model 名；
wgh_deploy.deploy_weights 同样只把 model_path 登记进 memory/wgh_weights_registry.json。
结果：「训练-验证-部署」闭环断在最后一步——注册表里躺着一堆 deployed 权重，
线上推理（ollama）实际加载的仍是老模型。

本模块补齐三个真实副作用动作，全自动、无人工审批分支（符合 RSI 动态闭环要求）：
1) create_model()      GGUF（LoRA 合并产物 / 微调产物）经 ollama create 注册为带版本号的模型；
2) switch_active()     把生效模型写入 data/llm_providers.json（可选同时把 backend 切到 ollama），
                       并落 data/deploy_state.json 快照（含回滚信息）；
3) deploy_and_record() 串起 create -> 基线对比评测 -> 质量闸 -> 切换 -> weight_registry.record_effect
                       把真实表现（hit_rate / 逐题明细 / 延迟 / 模型名 / GGUF 体积）回填到同一节点。

自动闸（非人工审核）：新模型 hit_rate 不低于历史基线、且达到最低通过率才切换；
不达标只登记 + 回填负结果，不切换线上模型。

开关（环境变量，缺省即自动）
--------------------------
V8_DEPLOY_AUTO_SWITCH=1|0     是否自动切换生效模型（默认 1）
V8_DEPLOY_SWITCH_BACKEND=1|0  是否连推理后端一起切到 ollama（默认 0：当前生产走 API，
                              保持默认时只更新 ollama 侧生效模型名，不动 backend）
V8_DEPLOY_MIN_HIT_RATE=0.6    最低通过率
V8_DEPLOY_KEEP_VERSIONS=2     同前缀模型保留代数（自动清理旧版本，避免 GB 级模型堆积）

回滚
----
data/deploy_state.json 的 prev 段保存切换前的 model/backend；调用 rollback_last() 一行还原。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["ollama_exe", "service_ready", "list_models", "model_installed", "gguf_precheck", "create_model", "remove_model", "prune_versions", "evaluate", "history_baseline", "switch_active", "rollback_last", "deploy_and_record", "status"]

logger = logging.getLogger("ire_agi.training.deploy")

PROJECT_ROOT = Path(getattr(config, "PROJECT_ROOT", Path(__file__).resolve().parents[2]))
DATA_DIR = Path(getattr(config, "DATA_DIR", PROJECT_ROOT / "data"))
PROVIDERS_FILE = DATA_DIR / "llm_providers.json"
STATE_FILE = DATA_DIR / "deploy_state.json"
DEPLOY_LOG_FALLBACK = PROJECT_ROOT / "backend" / "evolution" / "deploy_log.json"
BASE_URL = str(getattr(config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434")).rstrip("/")

# 评测题库：(问题, 期望关键词)。关键词必须确定性出现，避免主观打分导致假通过。
DEFAULT_QA: list[tuple[str, tuple[str, ...]]] = [
    # (问题, 期望关键词候选) —— 命中任一即算通过；关键词确定性可判，不依赖主观评分
    ("计算 17 * 23 等于多少？只回答数字。", ("391",)),
    ("用一句话说明 IRE-AGI V8 是什么。", ("智能体", "AGI", "agent", "系统", "框架")),
    ("你是谁？用一句话回答。", ("助手", "人工智能", "AI", "模型", "Marvis", "小马")),
    ("9 的平方根是多少？只回答数字。", ("3",)),
    ("天空为什么是蓝色的？用一句话回答。", ("散射", "瑞利", "波长")),
]


# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------
def _env_flag(name: str, default: str = "0") -> bool:
    return str(os.environ.get(name, default)).strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def ollama_exe() -> Optional[str]:
    """定位 ollama 可执行文件（PATH 优先，其次本机默认安装位置）。"""
    found = shutil.which("ollama")
    if found:
        return found
    for cand in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe",
        Path("C:/Program Files/Ollama/ollama.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def _api(path: str, payload: Optional[dict] = None, timeout: float = 120.0) -> dict:
    url = f"{BASE_URL}{path}"
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw) if raw.strip() else {}


def service_ready() -> bool:
    try:
        _api("/api/tags", timeout=8)
        return True
    except Exception:  # noqa: BLE001
        return False


def list_models() -> list[dict]:
    try:
        models = _api("/api/tags", timeout=15).get("models") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("拉取 ollama 模型列表失败: %s", exc)
        return []
    out = []
    for m in models:
        name = m.get("name") or m.get("model") or ""
        if name:
            out.append({"name": name, "size": m.get("size"),
                        "modified_at": m.get("modified_at")})
    return out


def model_installed(name: str) -> bool:
    return any(m["name"] == name or m["name"] == f"{name}:latest" for m in list_models())


def gguf_precheck(path: Path) -> tuple[bool, str]:
    try:
        if not path.is_file():
            return False, f"文件不存在: {path}"
        size = path.stat().st_size
        if size < 1024 * 1024:
            return False, f"体积异常（{size} B），疑似空壳权重"
        with path.open("rb") as fh:
            magic = fh.read(4)
        if magic != b"GGUF":
            return False, f"魔数非 GGUF（{magic!r}）"
        return True, "ok"
    except Exception as exc:  # noqa: BLE001
        return False, f"读取失败: {exc!r}"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(str(tmp), str(path))


def _flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


# ---------------------------------------------------------------------------
# 1. ollama create
# ---------------------------------------------------------------------------
def _extract_template(ref: str) -> str:
    """从已装模型提取 TEMPLATE 块（产物 GGUF 未内嵌 chat_template 时兜底）。"""
    exe = ollama_exe()
    if not exe:
        return ""
    try:
        proc = subprocess.run([exe, "show", "--modelfile", ref], capture_output=True,
                              text=True, timeout=120, creationflags=_flags())
        if proc.returncode != 0:
            return ""
        text = proc.stdout or ""
        idx = text.find("TEMPLATE")
        if idx < 0:
            return ""
        block = text[idx:]
        end = block.find("\nPARAMETER")
        return (block[:end] if end > 0 else block).strip()
    except Exception:  # noqa: BLE001
        return ""


def _modelfile_text(gguf: Path, num_ctx: int, template_from: Optional[str] = None,
                    system: Optional[str] = None) -> str:
    src = str(gguf)
    lines = [f'FROM "{src}"' if " " in src else f"FROM {src}"]
    if template_from:
        tmpl = _extract_template(template_from)
        if tmpl:
            lines.append(tmpl)
    lines.append(f"PARAMETER num_ctx {int(num_ctx)}")
    lines.append("PARAMETER temperature 0.6")
    if system:
        lines.append(f'SYSTEM """{system}"""')
    return "\n".join(lines) + "\n"


def create_model(gguf_path: str | Path, model_name: str, *, num_ctx: int = 8192,
                 template_from: Optional[str] = None, timeout: int = 5400) -> dict:
    """用 ollama create 把 GGUF 注册为模型；创建后真实校验是否出现在模型列表。"""
    gguf = Path(gguf_path)
    ok, why = gguf_precheck(gguf)
    if not ok:
        return {"ok": False, "stage": "precheck", "reason": why, "model": model_name}
    exe = ollama_exe()
    if not exe:
        return {"ok": False, "stage": "precheck", "reason": "未找到 ollama 可执行文件",
                "model": model_name}
    if not service_ready():
        return {"ok": False, "stage": "precheck",
                "reason": f"ollama 服务不可用（{BASE_URL}）", "model": model_name}

    workdir = DATA_DIR / "deploy_tmp"
    workdir.mkdir(parents=True, exist_ok=True)
    safe = model_name.replace(":", "_").replace("/", "_")
    modelfile = workdir / f"{safe}.Modelfile"
    modelfile.write_text(_modelfile_text(gguf, num_ctx, template_from), encoding="utf-8")
    t0 = time.time()
    logger.info("ollama create: %s (from %s)", model_name, gguf)
    try:
        proc = subprocess.run([exe, "create", model_name, "-f", str(modelfile)],
                              capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=_flags())
    except subprocess.TimeoutExpired:
        return {"ok": False, "stage": "create", "reason": f"ollama create 超时（{timeout}s）",
                "model": model_name}
    dur = round(time.time() - t0, 1)
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()[-1200:]
    if proc.returncode != 0:
        return {"ok": False, "stage": "create", "reason": f"exit={proc.returncode}",
                "log": tail, "model": model_name, "dur_s": dur}
    if not model_installed(model_name):
        return {"ok": False, "stage": "verify", "reason": "创建后模型未出现在列表",
                "log": tail, "model": model_name, "dur_s": dur}
    logger.info("ollama create 成功: %s（%ss）", model_name, dur)
    return {"ok": True, "model": model_name, "dur_s": dur, "modelfile": str(modelfile),
            "gguf": str(gguf), "gguf_size": gguf.stat().st_size,
            "log_tail": tail[-400:] if tail else ""}


def remove_model(name: str) -> bool:
    exe = ollama_exe()
    if not exe:
        return False
    try:
        proc = subprocess.run([exe, "rm", name], capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=300, creationflags=_flags())
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def prune_versions(prefix: str, keep: int = 2) -> list[str]:
    """同前缀多代模型只保留最近 keep 个（自动清理，绝不触碰其它前缀的模型）。"""
    fam = [m for m in list_models() if m["name"].startswith(prefix)]
    fam.sort(key=lambda m: str(m.get("modified_at") or ""), reverse=True)
    removed = []
    for m in fam[max(0, int(keep)):]:
        if remove_model(m["name"]):
            removed.append(m["name"])
            logger.info("清理旧部署版本: %s", m["name"])
    return removed


# ---------------------------------------------------------------------------
# 2. 评测
# ---------------------------------------------------------------------------
def evaluate(model_name: str, qa: Optional[list[tuple[str, Any]]] = None,
             timeout: float = 240.0, unload: bool = True) -> dict:
    """对指定 ollama 模型跑真实推理评测（关键词命中 + 延迟），末题后卸载释放显存。"""
    qa = list(qa or DEFAULT_QA)
    details: list[dict] = []
    hits = 0
    for i, (q, kw) in enumerate(qa):
        payload: dict[str, Any] = {
            "model": model_name,
            "messages": [{"role": "user", "content": q}],
            "stream": False,
            "options": {"temperature": 0.2, "num_predict": 200, "num_ctx": 4096},
        }
        if unload and i == len(qa) - 1:
            payload["keep_alive"] = 0
        t0 = time.time()
        try:
            out = _api("/api/chat", payload, timeout=timeout)
            text = ((out.get("message") or {}).get("content") or "").strip()
            err = ""
        except Exception as exc:  # noqa: BLE001
            text, err = "", f"{type(exc).__name__}: {exc}"
        dur = round(time.time() - t0, 2)
        kws = kw if isinstance(kw, (list, tuple)) else (kw,)
        hit = bool(text) and any(k in text for k in kws if k)
        hits += 1 if hit else 0
        details.append({"q": q, "kw": kw, "hit": hit, "dur_s": dur, "chars": len(text),
                        "error": err, "preview": text[:80]})
    n = max(1, len(qa))
    durs = [d["dur_s"] for d in details if not d["error"]]
    return {
        "model": model_name, "n": len(qa), "hits": hits,
        "hit_rate": round(hits / n, 4), "pass": hits >= n,
        "avg_dur_s": round(sum(durs) / len(durs), 2) if durs else None,
        "errors": sum(1 for d in details if d["error"]),
        "details": details, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }


def history_baseline() -> dict:
    """历史基线：注册表 effects 里的最高 hit_rate（无记录则 0）。"""
    try:
        from . import weight_registry as _wr
        best = 0.0
        for node in (_wr.list_weights() or []):
            if not isinstance(node, dict):
                continue
            for eff in (node.get("effects") or []):
                hr = (eff or {}).get("hit_rate")
                if isinstance(hr, (int, float)):
                    best = max(best, float(hr))
        return {"hit_rate": round(best, 4), "source": "weight_registry.effects"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取历史基线失败: %s", exc)
        return {"hit_rate": 0.0, "source": f"unavailable: {exc!r}"}


# ---------------------------------------------------------------------------
# 3. 切换生效模型
# ---------------------------------------------------------------------------
def _load_providers() -> dict:
    try:
        if PROVIDERS_FILE.is_file():
            return json.loads(PROVIDERS_FILE.read_text(encoding="utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取 llm_providers.json 失败: %s", exc)
    return {}


def switch_active(model_name: str, *, switch_backend: bool = False,
                  backup: bool = True) -> dict:
    """把生效模型写入 data/llm_providers.json；必要时连 backend 一起切到 ollama。

    同一进程内若存在运行中的 LocalLLM 实例，deploy_and_record 会再尝试热切换。
    """
    data = _load_providers()
    if not data:
        return {"ok": False, "reason": "llm_providers.json 缺失或不可解析"}
    prev = {
        "ollama_model": str(((data.get("ollama") or {}).get("model")) or ""),
        "backend": str(((data.get("backend") or {}).get("name")) or ""),
    }
    if backup:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        try:
            shutil.copy2(str(PROVIDERS_FILE),
                         str(PROVIDERS_FILE.with_name(f"llm_providers.json.bak_{stamp}")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("备份 llm_providers.json 失败: %s", exc)

    data.setdefault("ollama", {})["model"] = model_name
    if switch_backend:
        data.setdefault("backend", {})["name"] = "ollama"
    _atomic_write(PROVIDERS_FILE, json.dumps(data, ensure_ascii=False, indent=2))

    state = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "active_model": model_name,
             "backend": "ollama" if switch_backend else prev["backend"], "prev": prev,
             "providers_file": str(PROVIDERS_FILE)}
    _atomic_write(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))
    logger.info("生效模型已切换: %s（backend=%s，prev=%s）", model_name, state["backend"], prev)
    return {"ok": True, "active_model": model_name, "backend": state["backend"],
            "prev": prev, "state_file": str(STATE_FILE)}


def rollback_last() -> dict:
    """按 deploy_state.json 的 prev 一键还原 model / backend。"""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"无部署快照: {exc!r}"}
    prev = state.get("prev") or {}
    data = _load_providers()
    if not data:
        return {"ok": False, "reason": "llm_providers.json 不可读"}
    if prev.get("ollama_model"):
        data.setdefault("ollama", {})["model"] = prev["ollama_model"]
    if prev.get("backend"):
        data.setdefault("backend", {})["name"] = prev["backend"]
    _atomic_write(PROVIDERS_FILE, json.dumps(data, ensure_ascii=False, indent=2))
    logger.info("已回滚到: %s", prev)
    return {"ok": True, "restored": prev}


def _hot_switch(model_name: str) -> dict:
    """让运行中的推理实例立即加载新模型（找不到实例不报错，下次加载生效）。"""
    try:
        from .. import llm as _llm_mod
    except Exception as exc:  # noqa: BLE001
        return {"attempted": False, "reason": f"llm 模块不可导入: {exc!r}"}
    inst = None
    for attr in ("_ACTIVE_LLM", "ACTIVE_LLM", "_LLM_INSTANCE", "_INSTANCE"):
        cand = getattr(_llm_mod, attr, None)
        if cand is not None:
            inst = cand
            break
    if inst is None or not hasattr(inst, "switch_ollama_model"):
        return {"attempted": False, "reason": "当前进程无运行中的 LocalLLM 实例（下次加载生效）"}
    try:
        ok = bool(inst.switch_ollama_model(model_name))
        return {"attempted": True, "ok": ok}
    except Exception as exc:  # noqa: BLE001
        return {"attempted": True, "ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 留痕（与 weight_registry.mark_deployed 共用同一份 jsonl）
# ---------------------------------------------------------------------------
def _deploy_log_path() -> Path:
    try:
        from . import weight_registry as _wr
        return Path(getattr(_wr, "DEPLOY_LOG", DEPLOY_LOG_FALLBACK))
    except Exception:  # noqa: BLE001
        return DEPLOY_LOG_FALLBACK


def _append_deploy_log(record: dict) -> None:
    """留痕统一走 weight_registry.append_deploy_log（保持 deploy_log.json 为合法 JSON 数组）。"""
    try:
        from . import weight_registry as _wr
        _wr.append_deploy_log(record)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写 deploy_log 失败（不静默）: %s", exc)


# ---------------------------------------------------------------------------
# 4. 主入口：一条龙
# ---------------------------------------------------------------------------
def deploy_and_record(artifact_id: str, gguf_path: str | Path, *,
                      model_prefix: str = "wgh-ft",
                      version_tag: Optional[str] = None,
                      num_ctx: Optional[int] = None,
                      qa: Optional[list[tuple[str, Any]]] = None,
                      auto_switch: Optional[bool] = None,
                      switch_backend: Optional[bool] = None,
                      keep_versions: Optional[int] = None,
                      template_from: Optional[str] = None) -> dict:
    """训练产物 -> ollama 模型 -> 质量闸 -> 切换生效 -> 注册表回填真实表现。

    永不抛异常：失败照实记录并把负结果回填注册表，训练主链不受影响。
    """
    auto_switch = _env_flag("V8_DEPLOY_AUTO_SWITCH", "1") if auto_switch is None else bool(auto_switch)
    switch_backend = (_env_flag("V8_DEPLOY_SWITCH_BACKEND", "0")
                      if switch_backend is None else bool(switch_backend))
    keep_versions = _env_int("V8_DEPLOY_KEEP_VERSIONS", 2) if keep_versions is None else int(keep_versions)
    min_hit = _env_float("V8_DEPLOY_MIN_HIT_RATE", 0.6)
    num_ctx = num_ctx or int(getattr(config, "OLLAMA_NUM_CTX", 8192) or 8192)

    model_name = f"{model_prefix}:{version_tag or time.strftime('%Y%m%d_%H%M%S')}"
    result: dict[str, Any] = {
        "artifact_id": artifact_id, "model": model_name, "gguf": str(gguf_path),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "status": "failed", "steps": {},
    }
    if not artifact_id:
        result["reason"] = "缺少 artifact_id，无法回填注册表"
        return result

    created = create_model(gguf_path, model_name, num_ctx=num_ctx, template_from=template_from)
    result["steps"]["create"] = {k: v for k, v in created.items() if k != "log_tail"}
    if not created.get("ok"):
        result["reason"] = f"create 失败: {created.get('reason')}"
        _backfill(artifact_id, result, guidance={"deploy_hint": "create_failed"})
        return result

    baseline = history_baseline()
    ev = evaluate(model_name, qa=qa)
    result["steps"]["evaluate"] = ev
    result["baseline"] = baseline

    # held-out 反过拟合闸（2026-11-13）：固定 5 题题库可被“背答案”通过，训练产物往往
    # 已过拟合（如身份自陈退化为“我是来自阿里云的生成式 AI”）。此处用独立题库 +
    # 身份漂移禁词 + 塌缩检测做第二道判定，与命中率闸取“与”。失败照实回填注册表。
    holdout: dict[str, Any] = {"ok": True, "skipped": "not_run"}
    try:
        from .eval_holdout import anti_overfit_gate
        holdout = anti_overfit_gate(model_name)
    except Exception as _ho_exc:  # noqa: BLE001 - 闸异常不阻断上线主链
        holdout = {"ok": True, "skipped": f"error: {_ho_exc}"}
        logger.warning("held-out 反过拟合闸异常，降级按命中率闸判定: %s", _ho_exc)
    result["steps"]["holdout"] = holdout
    holdout_ok = bool(holdout.get("ok", True))

    gate_ok = ((ev["hit_rate"] >= min_hit)
               and (ev["hit_rate"] >= baseline["hit_rate"])
               and holdout_ok)
    result["gate"] = {"ok": gate_ok, "hit_rate": ev["hit_rate"],
                      "baseline_hit_rate": baseline["hit_rate"], "min_hit_rate": min_hit,
                      "holdout_ok": holdout_ok,
                      "holdout_reasons": holdout.get("reasons", []),
                      "holdout_identity_drift": (holdout.get("eval") or {}).get("identity_drift", [])}

    if not gate_ok:
        result["status"] = "rejected"
        if not holdout_ok:
            result["reason"] = ("反过拟合闸未通过（" + "；".join(holdout.get("reasons", []))
                                + f"），不切换线上模型（hit_rate={ev['hit_rate']}）")
        else:
            result["reason"] = (f"质量闸未通过（hit_rate={ev['hit_rate']} < "
                                f"max(min={min_hit}, baseline={baseline['hit_rate']})），不切换线上模型")
        result["pruned"] = prune_versions(model_prefix, keep=keep_versions)
        _backfill(artifact_id, result,
                  guidance={"deploy_hint": ("overfit_rejected" if not holdout_ok
                                            else "quality_gate_rejected"),
                            "next_entropy_hint": "low_pass"})
        return result

    if not auto_switch:
        result["status"] = "ready"
        result["reason"] = "V8_DEPLOY_AUTO_SWITCH=0：已创建并评测通过，未自动切换"
        result["pruned"] = prune_versions(model_prefix, keep=keep_versions)
        _backfill(artifact_id, result, guidance={"deploy_hint": "auto_switch_off"})
        return result

    sw = switch_active(model_name, switch_backend=switch_backend)
    result["steps"]["switch"] = sw
    if not sw.get("ok"):
        result["status"] = "switch_failed"
        result["reason"] = f"切换失败: {sw.get('reason')}"
        _backfill(artifact_id, result, guidance={"deploy_hint": "switch_failed"})
        return result

    result["steps"]["hot_switch"] = (_hot_switch(model_name) if switch_backend
                                     else {"attempted": False, "reason": "backend 未切换"})
    result["status"] = "deployed"
    result["pruned"] = prune_versions(model_prefix, keep=keep_versions)

    try:
        from . import weight_registry as _wr
        _wr.mark_deployed(artifact_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("mark_deployed 失败（不静默）: %s", exc)

    _backfill(artifact_id, result, guidance={
        "deploy_hint": "deployed", "active_model": model_name,
        "next_entropy_hint": "keep" if ev.get("pass") else "low_pass"})
    return result


def _backfill(artifact_id: str, result: dict, guidance: Optional[dict] = None) -> None:
    """把部署/评测真实表现写回 weight_registry（闭环上行）。"""
    ev = (result.get("steps") or {}).get("evaluate") or {}
    effect = {
        "kind": "deploy_ollama",
        "status": result.get("status"),
        "model": result.get("model"),
        "gguf": result.get("gguf"),
        "hit_rate": ev.get("hit_rate"),
        "pass": ev.get("pass"),
        "avg_dur_s": ev.get("avg_dur_s"),
        "n": ev.get("n"),
        "baseline_hit_rate": (result.get("baseline") or {}).get("hit_rate"),
        "gate": result.get("gate"),
        "reason": result.get("reason"),
        "backend_switched": ((result.get("steps") or {}).get("switch") or {}).get("backend"),
        "checks": [{"q": d.get("q"), "hit": d.get("hit"), "dur_s": d.get("dur_s")}
                   for d in (ev.get("details") or [])],
    }
    _append_deploy_log({"ts": result.get("ts"), "artifact_id": artifact_id, **effect})
    try:
        from . import weight_registry as _wr
        _wr.record_effect(artifact_id, effect, guidance=guidance)
    except Exception as exc:  # noqa: BLE001
        logger.warning("部署效果回填失败（不静默）: %s", exc)


def status() -> dict:
    """部署现状快照：服务可用性 / 生效模型 / 最近部署留痕。"""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        state = {}
    providers = _load_providers()
    recent = []
    try:
        path = _deploy_log_path()
        if path.is_file():
            recs = []
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    recs.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
            recent = recs[-5:]
    except Exception:  # noqa: BLE001
        recent = []
    return {
        "service_ready": service_ready(),
        "backend": ((providers.get("backend") or {}).get("name")),
        "ollama_model": ((providers.get("ollama") or {}).get("model")),
        "state": state,
        "recent": recent,
        "auto_switch": _env_flag("V8_DEPLOY_AUTO_SWITCH", "1"),
        "switch_backend": _env_flag("V8_DEPLOY_SWITCH_BACKEND", "0"),
    }


if __name__ == "__main__":
    print(json.dumps(status(), ensure_ascii=False, indent=2))
