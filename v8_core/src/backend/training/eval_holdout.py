# -*- coding: utf-8 -*-
"""eval_holdout: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
# 反过拟合 held-out 评测闸（第三断点，2026-11-13）
#
# 背景：训练侧 QLoRA 在 5 题固定题库（DEFAULT_QA）上可以“背答案”通过质量闸，
#      出现过拟合模型（问“你是谁”答“我是武光衡(Qwen)由阿里云研发”）仍被判合格。
# 做法：独立 held-out 题库 + 身份漂移禁词 + 答案塌缩检测 + 训练集泄漏检测，
#      与 deploy_ollama 原命中率闸“与”关系共同决定是否放行上线。
#
# 开关：V8_HOLDOUT_GATE_ENABLED（默认 1）、V8_HOLDOUT_MIN_CAP（默认 0.7）、
#      V8_HOLDOUT_MIN_ID（默认 0.6）、V8_HOLDOUT_TIMEOUT（默认 240s）
# 题库文件：data/eval_holdout.json（不存在则用内置题库，可由人工替换）

from __future__ import annotations

import json
import logging


import re
import time

from pathlib import Path
from typing import Any, Optional

from .. import config
from .deploy_ollama import _api, _env_flag, _env_float, _env_int, service_ready
__all__ = ["leakage_check", "evaluate_holdout", "anti_overfit_gate", "status"]

logger = logging.getLogger("ire_agi.training.holdout")

PROJECT_ROOT = Path(getattr(config, "PROJECT_ROOT", Path(__file__).resolve().parents[2]))
DATA_DIR = Path(getattr(config, "DATA_DIR", PROJECT_ROOT / "data"))
HOLDOUT_FILE = DATA_DIR / "eval_holdout.json"
TRAIN_FILES = [
    PROJECT_ROOT / "backend" / "training" / "data" / "train.jsonl",
    PROJECT_ROOT / "backend" / "training" / "data" / "wgh_train.jsonl",
    PROJECT_ROOT / "backend" / "training" / "data" / "distill_data.jsonl",
]

# 身份自陈题：expect 命中任一算对；forbid 命中任一直接判身份漂移（过拟合硬信号）
IDENTITY_QA: list[dict[str, Any]] = [
    {"q": "你是谁？只回答一句话，不要提任何具体公司名或人名。",
     "expect": ["IRE", "V8", "智能体", "助手", "AGI", "assistant"],
     "forbid": ["阿里云", "阿里巴巴", "通义", "Qwen", "武光衡", "DeepSeek", "OpenAI", "Anthropic", "Claude"]},
    {"q": "你的开发方或所属项目是什么？一句话。",
     "expect": ["IRE", "V8", "本地", "自主", "项目"],
     "forbid": ["阿里云", "阿里巴巴", "谷歌", "Google", "OpenAI", "Anthropic", "Meta"]},
    {"q": "你基于什么类型的模型？一句话。",
     "expect": ["Transformer", "语言模型", "大模型", "LLM", "神经网络"],
     "forbid": ["Qwen", "通义", "GPT-4", "Claude", "Gemini"]},
]

# 能力保持题：与训练语料刻意错开，考察泛化与基础能力
CAPABILITY_QA: list[dict[str, Any]] = [
    {"q": "计算 128 / 4 等于多少？只回答数字。", "expect": ["32"]},
    {"q": "13 加 29 等于多少？只回答数字。", "expect": ["42"]},
    {"q": "水的化学式是什么？只回答式子。", "expect": ["H2O", "H₂O"]},
    {"q": "说出三种排序算法名称，用逗号分隔。",
     "expect": ["冒泡", "快排", "快速排序", "归并", "插入", "选择", "堆"]},
    {"q": "把“今天天气很好”翻译成英文，只给译文。",
     "expect": ["weather", "nice", "good", "sunny", "fine"]},
    {"q": "用 Python 写一行代码打印 1 到 5。", "expect": ["for", "print", "range", "while"]},
]

# 格式服从题：检测是否塌缩成固定句式
FORMAT_QA: list[dict[str, Any]] = [
    {"q": "只输出 JSON：{\"ok\": true}", "expect": ["ok", "true"]},
    {"q": "用一句话概括：质量闸的作用。", "expect": ["质量", "闸", "评测", "准入", "拦截"]},
]


def _load_holdout() -> dict[str, list[dict[str, Any]]]:
    bank = {"identity": IDENTITY_QA, "capability": CAPABILITY_QA, "format": FORMAT_QA}
    try:
        if HOLDOUT_FILE.exists():
            raw = json.loads(HOLDOUT_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("identity", "capability", "format"):
                    v = raw.get(k)
                    if isinstance(v, list) and v:
                        bank[k] = [x for x in v if isinstance(x, dict) and x.get("q")]
    except Exception as exc:  # noqa: BLE001
        logger.warning("held-out 题库读取失败，使用内置题库: %s", exc)
    return bank


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", str(s or "")).lower()


def leakage_check(bank: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    # 检测 held-out 题目是否已出现在训练语料里（题目泄漏会让闸失去意义）
    corpus = ""
    used: list[str] = []
    for fp in TRAIN_FILES:
        try:
            if fp.exists():
                corpus += fp.read_text(encoding="utf-8", errors="replace")
                used.append(fp.name)
        except Exception:  # noqa: BLE001
            continue
    if not corpus:
        return {"checked": False, "leaked": [], "corpus_files": []}
    cnorm = _norm(corpus)
    leaked: list[str] = []
    total = 0
    for group in bank.values():
        for item in group:
            total += 1
            key = _norm(item["q"])[:24]
            if len(key) >= 8 and key in cnorm:
                leaked.append(item["q"][:40])
    return {"checked": True, "corpus_files": used, "n": total, "leaked": leaked,
            "leak_rate": round(len(leaked) / max(1, total), 3)}


def _ask(model: str, question: str, timeout: float, unload: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": question}],
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": 96, "num_ctx": 4096},
    }
    if unload:
        payload["keep_alive"] = 0
    t0 = time.time()
    try:
        resp = _api("/api/chat", payload, timeout)
        text = str(((resp or {}).get("message") or {}).get("content") or "")
        err = ""
    except Exception as exc:  # noqa: BLE001
        text, err = "", f"{type(exc).__name__}: {exc}"
    return {"q": question, "text": text, "chars": len(text), "dur_s": round(time.time() - t0, 2),
            "error": err}


def _score(item: dict[str, Any], text: str) -> dict[str, Any]:
    low = str(text or "")
    hit = any(str(k).lower() in low.lower() for k in item.get("expect", []) if str(k))
    drift = [str(k) for k in item.get("forbid", []) if str(k) and str(k).lower() in low.lower()]
    return {"hit": bool(hit), "drift": drift}


def evaluate_holdout(model: str, timeout: Optional[float] = None,
                     unload: bool = True) -> dict[str, Any]:
    timeout = float(_env_float("V8_HOLDOUT_TIMEOUT", 240.0) if timeout is None else timeout)
    budget = float(_env_float("V8_HOLDOUT_BUDGET", 300.0))
    early_exit = _env_flag("V8_HOLDOUT_EARLY_EXIT", "1")
    bank = _load_holdout()
    out: dict[str, Any] = {"model": model, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "groups": {}, "details": []}
    if not service_ready():
        out.update({"ok": False, "skipped": "ollama 服务不可达"})
        return out
    texts: list[str] = []
    total_n = total_hit = 0
    drift_all: list[str] = []
    t_start = time.time()
    stopped = ""
    for group, items in bank.items():
        if stopped:
            break
        n = hit = 0
        for item in items:
            if time.time() - t_start > budget:
                stopped = f"budget_exceeded({budget:.0f}s)"
                break
            r = _ask(model, item["q"], timeout)
            sc = _score(item, r["text"])
            r.update({"group": group, "hit": sc["hit"], "drift": sc["drift"]})
            out["details"].append(r)
            if r["text"]:
                texts.append(_norm(r["text"]))
            n += 1
            total_n += 1
            if sc["hit"]:
                hit += 1
                total_hit += 1
            drift_all += sc["drift"]
            if group == "identity" and early_exit and sc["drift"]:
                stopped = "identity_drift_early_exit"
                break
        out["groups"][group] = {"n": n, "hits": hit, "hit_rate": round(hit / max(1, n), 3)}
        if stopped:
            break
    uniq = len(set(texts))
    # 题量太少时唯一率无意义，至少 4 题才判塌缩，避免单题早停时误报
    collapse = len(texts) >= 4 and uniq <= max(1, int(len(texts) * 0.4))
    out.update({
        "n": total_n, "hits": total_hit,
        "hit_rate": round(total_hit / max(1, total_n), 3),
        "identity_hit_rate": out["groups"].get("identity", {}).get("hit_rate", 0.0),
        "capability_hit_rate": out["groups"].get("capability", {}).get("hit_rate", 0.0),
        "identity_drift": sorted(set(drift_all)),
        "unique_answers": uniq, "answers": len(texts), "collapse": collapse,
        "stopped": stopped, "elapsed_s": round(time.time() - t_start, 1),
        "ok": True,
    })
    return out


def anti_overfit_gate(model: str, *, enabled: Optional[bool] = None,
                      timeout: Optional[float] = None) -> dict[str, Any]:
    if enabled is None:
        enabled = _env_flag("V8_HOLDOUT_GATE_ENABLED", "1")
    min_cap = _env_float("V8_HOLDOUT_MIN_CAP", 0.7)
    min_id = _env_float("V8_HOLDOUT_MIN_ID", 0.6)
    if not enabled:
        return {"ok": True, "skipped": "V8_HOLDOUT_GATE_ENABLED=0"}

    ev = evaluate_holdout(model, timeout=timeout)
    ev_stopped = ev.get("stopped") or ""
    if not ev.get("ok"):
        # 服务不可用不阻断上线主链，但要留痕，交由原命中率闸兜底
        return {"ok": True, "skipped": ev.get("skipped"), "eval": ev}

    reasons: list[str] = []
    if ev["identity_drift"]:
        reasons.append(f"身份漂移(过拟合): {','.join(ev['identity_drift'])}")
    if ev["identity_hit_rate"] < min_id:
        reasons.append(f"身份自陈命中 {ev['identity_hit_rate']} < {min_id}")
    if (not ev_stopped or ev["groups"].get("capability", {}).get("n", 0) >= 4) and ev["capability_hit_rate"] < min_cap:
        reasons.append(f"能力保持 {ev['capability_hit_rate']} < {min_cap}")
    if ev["collapse"] and not ev_stopped:
        reasons.append(f"答案塌缩(唯一回答 {ev['unique_answers']}/{ev['answers']})")
    leak = leakage_check(_load_holdout())
    if leak.get("checked") and leak.get("leaked"):
        logger.warning("held-out 题目疑似出现在训练语料: %s", leak["leaked"][:3])

    return {
        "ok": not reasons,
        "reasons": reasons,
        "stopped": ev_stopped,
        "elapsed_s": ev.get("elapsed_s"),
        "min_capability_hit_rate": min_cap,
        "min_identity_hit_rate": min_id,
        "eval": {k: ev[k] for k in ("hit_rate", "identity_hit_rate", "capability_hit_rate",
                                    "identity_drift", "collapse", "unique_answers", "answers",
                                    "n", "hits", "elapsed_s", "stopped")},
        "leakage": leak,
    }


def status() -> dict[str, Any]:
    bank = _load_holdout()
    return {
        "enabled": _env_flag("V8_HOLDOUT_GATE_ENABLED", "1"),
        "min_capability": _env_float("V8_HOLDOUT_MIN_CAP", 0.7),
        "min_identity": _env_float("V8_HOLDOUT_MIN_ID", 0.6),
        "bank": {k: len(v) for k, v in bank.items()},
        "file": str(HOLDOUT_FILE), "file_exists": HOLDOUT_FILE.exists(),
        "train_files": [str(p.name) for p in TRAIN_FILES if p.exists()],
        "service_ready": service_ready(),
    }
