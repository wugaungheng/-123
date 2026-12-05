"""统一幻觉风险检测器（HALLUCINATION_GUARD）

2026-10-21 整合 OpenWorkBuddy 证据门后的新增模块：
- 在 API 生成链路出口统一计算幻觉风险信号（困惑度/重复度/低信息密度/空话率）；
- logprobs 可用时以困惑度为主信号；不可用时以文本自洽信号替代
  （deepseek-reasoner 等不支持 logprobs 的场景，绝不伪造困惑度）；
- 检测结果同时：
    1) 附加到 GenerationResult（hallucination 字段）；
    2) 落盘 logs/hallucination_guard.jsonl（JSONL，供 WGH 审计链取用）；
    3) high 风险写 logger.warning 便于观察。

设计约束：
- 纯标准库实现，不引入第三方依赖；
- 只读、无副作用（写日志除外），可在生成链路热插拔；
- 所有信号归一化到 [0,1]，level 由阈值决定；
- 任一信号不可用时显式置 None/0 权重，严禁编造数值。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from typing import Any, Optional
__all__ = ["detect_hallucination", "latest"]

logger = logging.getLogger("ire_agi.core.hallucination_guard")

_PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# 空话/套话触发词（权重低，仅作辅助信号，避免误报）
_BUZZWORDS = re.compile(
    r"(综上所述|总而言之|总的来说|根据以上|可以看出|我们需要注意|"
    r"需要注意的是|首先|其次|再次|最后|综上所述)")
# 句切分（中英文标点）
_SENT_SPLIT = re.compile(r"[。！？!?；;\n]")

# 风险阈值
_LOW_BOUND = 0.35
_MED_BOUND = 0.60
# 困惑度归一化上限（超过视为高困惑/高幻觉倾向）
_PERP_CAP = 50.0


def _perplexity(logprobs: Optional[list[dict[str, Any]]]) -> Optional[float]:
    """由 token 级 logprobs 计算困惑度 exp(mean(-logprob))。缺失返回 None。"""
    if not logprobs:
        return None
    vals: list[float] = []
    for item in logprobs:
        if isinstance(item, dict):
            lp = item.get("logprob")
            if isinstance(lp, (int, float)) and math.isfinite(float(lp)):
                vals.append(float(lp))
    if not vals:
        return None
    nll = -sum(vals) / len(vals)      # 平均负对数概率
    if nll < 0:
        nll = 0.0
    try:
        perp = math.exp(min(nll, 40.0))
    except OverflowError:  # pragma: no cover
        perp = float("inf")
    return perp


def _repeat_ratio(text: str) -> float:
    """重复度：重复句占比与字符 bigram 重复率的较大者，∈[0,1]。"""
    if not text:
        return 0.0
    sents = [s.strip() for s in _SENT_SPLIT.split(text) if len(s.strip()) >= 8]
    dup = 0.0
    if sents:
        seen: set[str] = set()
        d = 0
        for s in sents:
            if s in seen:
                d += 1
            else:
                seen.add(s)
        dup = d / len(sents)
    # 字符级 bigram 重复（短文本鲁棒）
    body = re.sub(r"\s+", "", text)
    if len(body) >= 12:
        grams = [body[i:i + 2] for i in range(len(body) - 1)]
        uniq = len(set(grams))
        bigram_rep = max(0.0, 1.0 - uniq / max(1, len(grams)))
        return max(dup, bigram_rep * 0.7)
    return dup


def _info_density(text: str) -> float:
    """信息密度：唯一 token 比例，∈[0,1]。越高越有信息量。"""
    if not text:
        return 0.0
    toks = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", text.lower())
    if not toks:
        return 0.0
    return len(set(toks)) / len(toks)


def _buzzword_ratio(text: str) -> float:
    """空话率：套话触发词命中数 / 句数，∈[0,1]。"""
    if not text:
        return 0.0
    sents = [s for s in _SENT_SPLIT.split(text) if s.strip()]
    if not sents:
        return 0.0
    hits = len(_BUZZWORDS.findall(text))
    return min(1.0, hits / len(sents) * 1.5)


def _risk_level(risk: float) -> str:
    if risk < _LOW_BOUND:
        return "low"
    if risk < _MED_BOUND:
        return "medium"
    return "high"


def detect_hallucination(text: str,
                         logprobs: Optional[list[dict[str, Any]]] = None,
                         model: str = "",
                         prompt_tokens: int = 0,
                         completion_tokens: int = 0,
                         thinking: str = "",
                         persist: bool = True) -> dict[str, Any]:
    """统一幻觉风险检测入口。

    返回 {risk_score, level, perplexity, signals, text_preview}。
    - risk_score ∈ [0,1]；
    - perplexity 仅在 logprobs 可用时给出（否则 None，不伪造）；
    - persist=True 时落盘 logs/hallucination_guard.jsonl。
    """
    perp = _perplexity(logprobs)
    rep = _repeat_ratio(text)
    density = _info_density(text)
    buzz = _buzzword_ratio(text)

    signals: dict[str, Any] = {
        "perplexity": perp,
        "repeat_ratio": round(rep, 4),
        "info_density": round(density, 4),
        "buzzword_ratio": round(buzz, 4),
    }
    # 权重：logprobs 可用 → 困惑度为主；不可用 → 文本自洽信号为主
    if perp is not None:
        perp_norm = min(1.0, perp / _PERP_CAP)
        risk = (0.50 * perp_norm
                + 0.20 * rep
                + 0.15 * (1.0 - density)
                + 0.15 * buzz)
        signals["primary_signal"] = "perplexity"
    else:
        risk = (0.35 * rep
                + 0.40 * (1.0 - density)
                + 0.25 * buzz)
        signals["primary_signal"] = "text_self_consistency"
    risk = max(0.0, min(1.0, risk))
    level = _risk_level(risk)

    det = {
        "risk_score": round(risk, 4),
        "level": level,
        "perplexity": perp,
        "signals": signals,
        "text_preview": text[:120] + ("..." if len(text) > 120 else ""),
    }
    if persist:
        _append_log(det, model, prompt_tokens, completion_tokens, thinking)
    return det


def _append_log(det: dict[str, Any], model: str, prompt_tokens: int,
                completion_tokens: int, thinking: str) -> None:
    """落盘 logs/hallucination_guard.jsonl（JSONL，UTF-8，追加）。"""
    try:
        log_dir = os.path.join(_PROJECT_ROOT, "logs")
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, "hallucination_guard.jsonl")
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "thinking_tokens": len(thinking) if thinking else 0,
            "risk_score": det.get("risk_score"),
            "level": det.get("level"),
            "perplexity": det.get("perplexity"),
            "signals": det.get("signals"),
            "text_preview": det.get("text_preview"),
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("hallucination_guard 落盘失败（忽略）: %s", exc)


def latest(limit: int = 5) -> list[dict[str, Any]]:
    """读取最近 N 条幻觉检测记录（供 WGH 审计链 / 状态查询取用）。"""
    try:
        path = os.path.join(_PROJECT_ROOT, "logs", "hallucination_guard.jsonl")
        if not os.path.isfile(path):
            return []
        out: list[dict[str, Any]] = []
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:  # noqa: BLE001
                    continue
        return out[-limit:]
    except Exception:  # noqa: BLE001
        return []
