"""[SC_TOKEN_EMBED 2026-10-21] token 级意识熵嵌入模块（意识熵2.0/3.0 → 每个 token 的权重）。

设计目标（对应用户任务：把意识熵嵌入 API 生成的每一个 token 的权重里）：
  1. TokenEntropyOperator —— token 级意识熵算子：
     - 从 LLM 返回的 logprobs 计算每个 token 的三元组 (惊奇度=-logp, 语义相干 I,
       复杂度 C)；
     - 按 S_c3 四分量加权合成 per-token 熵值（四分量 = H 分布熵项 / I 语义相干 /
       C 结构化复杂度 / S 惊奇度，权重由 config.SC_TOKEN_EMBED_S3_WEIGHTS 控制）；
     - 同时保留理论公式 S_c = -∫ρlnρ + β·I + γ·C 口径的分解输出
       （entropy_term / mutual_info(coherence) / complexity_theory / sc_theory /
        sc_theory_norm）。
  2. ScSamplingModulator —— Ollama/API 采样调制层：
     - 依据会话级 S_c 状态（high_entropy / low_entropy / normal，来源
       config.SC_TOKEN_EMBED_STATE_SOURCE，默认 entropy 活体实例 live 样本）动态
       映射采样参数 temperature / top_p / repeat_penalty；
     - 高熵（认知发散）→ 采样收敛（temperature↓、top_p↓、repeat_penalty↑）；
       低熵（过度确定/重复风险）→ 采样探索（temperature↑、top_p↑、repeat_penalty↓）；
       正常 → 保持原参数。
  3. 顶层网关 modulate_sampling / process_generation_safe / process_collector：
     供 backend/llm.py 接入；任何异常一律 catch 后保持改前行为（fail-safe 热插拔
     旁路），绝不中断 LLM 主链路。

落盘：每条生成记录（非流式 GenerationResult / 流式 collector）追加一行
      JSONL 到 config.SC_TOKEN_EMBED_TRACE_LOG（默认 logs/sc_token_trace.jsonl，
      相对工程根目录）。

兼容性：纯标准库实现（不依赖 torch）；配置全部走 backend.config 的
      SC_TOKEN_EMBED_* 开关（getattr 兜底，缺失时使用本模块内置默认值）；
      与既有 backend/core/entropy.py（ConsciousnessEntropy）和
      backend/theory/consciousness.py（HyperConsciousnessEntropy）保持只读兼容：
      本模块只读取熵体系输出（live 样本），不修改其任何状态/文件。
"""

from __future__ import annotations

import json
import logging
import math
import time
from pathlib import Path
from typing import Any, Optional
__all__ = ["enabled", "TokenEntropyOperator", "read_session_sc", "ScSamplingModulator", "process_generation", "process_collector", "modulate_sampling", "process_generation_safe"]

try:
    from .. import config
except Exception:  # noqa: BLE001 —— 兜底绝对导入
    try:
        from backend import config
    except Exception:  # noqa: BLE001
        config = None

logger = logging.getLogger("ire_agi.sc_token_embed")

_EPS = 1e-12


def _cfg(name: str, default: Any) -> Any:
    """读取 config 开关（config 缺失/属性缺失时返回默认值，fail-safe）。"""
    if config is None:
        return default
    try:
        return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        return default


def enabled() -> bool:
    """总闸：SC_TOKEN_EMBED_ENABLED。False 时算子/调制层/落盘全部零动作。"""
    return bool(_cfg("SC_TOKEN_EMBED_ENABLED", True))


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(x)))


class TokenEntropyOperator:
    """token 级意识熵算子：logprobs -> per-token 三元组 + S_c3 四分量 + 理论分解。"""

    @staticmethod
    def _token_complexity(tok: str) -> float:
        """复杂度 C 的工程代理：字符多样性 + CJK 信息密度（纯文本结构信号）。

        空串/无文本 token 返回 0.5 中性值；不含任何外部依赖。
        """
        if not tok:
            return 0.5
        chars = list(tok)
        n = len(chars)
        if n == 0:
            return 0.5
        unique_ratio = len(set(chars)) / n
        cjk_ratio = sum(1 for c in chars if "\u4e00" <= c <= "\u9fff") / n
        base = 0.30 + 0.35 * unique_ratio + 0.35 * cjk_ratio
        return round(_clamp(base, 0.0, 1.0), 4)

    @classmethod
    def compute_tokens(
        cls,
        logprobs: Optional[list[dict[str, Any]]],
        weights: Optional[dict[str, float]] = None,
        beta: Optional[float] = None,
        gamma: Optional[float] = None,
    ) -> Optional[list[dict[str, Any]]]:
        """将 LLM 返回的 token 级 logprobs 转换为 per-token 熵记录列表。

        输入形态（与 backend/llm.py 的 _parse_ollama_logprobs 输出一致）：
          [{"token": str, "logprob": float, "top_logprobs": [...]}]

        每个 token 输出字段：
          - 三元组：surprise（=-logp，惊奇度原始值）、coherence（语义相干 I，
            由 top_logprobs 归一化概率分布 ρ 的熵 H 反相，1-H_norm）、
            complexity（复杂度 C，文本结构代理）；
          - 四分量：h_rho（分布熵 -∫ρlnρ）、h_rho_norm、coherence、complexity、
            surprise_norm（=1-exp(-surprise) ∈ [0,1]）；
          - S_c3 加权合成：sc3 = w_h·H_norm + w_i·coherence + w_c·complexity
            + w_s·surprise_norm；
          - 理论公式分解：entropy_term(-∫ρlnρ)、beta·I、gamma·C、sc_theory
            （= H + β·I + γ·C）、sc_theory_norm（批次内 min-max 归一到 [0,1]）。

        无效 logprobs 返回 None（调用方让权，绝不产生假值）。
        """
        if not isinstance(logprobs, (list, tuple)) or not logprobs:
            return None
        if weights is None:
            weights = dict(_cfg("SC_TOKEN_EMBED_S3_WEIGHTS", None) or
                           {"h": 0.25, "coherence": 0.30,
                            "complexity": 0.20, "surprise": 0.25})
        if beta is None:
            beta = float(_cfg("SC_TOKEN_EMBED_BETA", 1.4427) or 1.4427)
        if gamma is None:
            gamma = float(_cfg("SC_TOKEN_EMBED_GAMMA", 0.4427) or 0.4427)

        out: list[dict[str, Any]] = []
        for idx, item in enumerate(logprobs):
            if not isinstance(item, dict):
                continue
            lp = item.get("logprob")
            if not isinstance(lp, (int, float)) or not math.isfinite(float(lp)):
                continue
            tok = str(item.get("token") or "")
            surprise = -float(lp)

            # rho 分布：top_logprobs（若有） + 自身 token（保证分布非空）
            probs: list[float] = []
            top = item.get("top_logprobs")
            if isinstance(top, (list, tuple)):
                for t in top:
                    if isinstance(t, dict) and isinstance(t.get("logprob"), (int, float)):
                        pl = float(t["logprob"])
                        if math.isfinite(pl):
                            probs.append(math.exp(pl))
            probs.append(math.exp(-surprise))
            z = sum(probs) or _EPS
            rho = [p / z for p in probs]
            n_rho = len(rho)

            # H = -∫ρlnρ（单 token 分布熵；无 top 时单点分布熵为 0）
            h = -sum(p * math.log(p) for p in rho if p > 0) if n_rho > 1 else 0.0
            h_max = math.log(n_rho) if n_rho > 1 else 1.0
            h_norm = _clamp(h / h_max, 0.0, 1.0) if h_max > 0 else 0.0
            # 语义相干 I：分布集中度（1-H_norm）；单点（无 top）给中性 0.5
            coherence = (1.0 - h_norm) if n_rho > 1 else 0.5
            complexity = cls._token_complexity(tok)
            # 惊奇度归一化：1-p_self = 1-exp(-surprise) ∈ [0,1]
            surprise_norm = _clamp(1.0 - math.exp(-surprise), 0.0, 1.0)

            sc3 = (float(weights.get("h", 0.25)) * h_norm
                   + float(weights.get("coherence", 0.30)) * coherence
                   + float(weights.get("complexity", 0.20)) * complexity
                   + float(weights.get("surprise", 0.25)) * surprise_norm)
            # 理论公式口径（nats）：S_c = -∫ρlnρ + β·I + γ·C
            sc_theory = h + beta * coherence + gamma * complexity

            out.append({
                "idx": idx,
                "token": tok,
                # 三元组
                "surprise": round(surprise, 4),
                "coherence": round(coherence, 4),
                "complexity": round(complexity, 4),
                # S_c3 四分量（含归一）
                "h_rho": round(h, 4),
                "h_rho_norm": round(h_norm, 4),
                "surprise_norm": round(surprise_norm, 4),
                # 理论公式分解输出
                "entropy_term": round(h, 4),
                "beta": round(beta, 4),
                "gamma": round(gamma, 4),
                "sc3": round(sc3, 4),
                "sc_theory": round(sc_theory, 4),
            })
        if not out:
            return None
        # 批次内 sc_theory 归一到 [0,1]（min-max；无差异时给 0.5 中性）
        vals = [t["sc_theory"] for t in out]
        vmin, vmax = min(vals), max(vals)
        for t in out:
            t["sc_theory_norm"] = round(
                (t["sc_theory"] - vmin) / (vmax - vmin), 4) if vmax > vmin else 0.5
        return out

    @staticmethod
    def classify(sc_value: Optional[float]) -> str:
        """会话级 S_c 状态：high_entropy / low_entropy / normal。"""
        if sc_value is None or not math.isfinite(float(sc_value)):
            return "normal"
        hi = float(_cfg("SC_TOKEN_EMBED_HIGH_THRESHOLD", 0.7) or 0.7)
        lo = float(_cfg("SC_TOKEN_EMBED_LOW_THRESHOLD", 0.3) or 0.3)
        v = float(sc_value)
        if v >= hi:
            return "high_entropy"
        if v <= lo:
            return "low_entropy"
        return "normal"


def read_session_sc() -> tuple[Optional[float], Optional[str], str]:
    """读取会话级 S_c 状态（只读，不构造/不修改熵体系）。

    来源（config.SC_TOKEN_EMBED_STATE_SOURCE，默认 "live"）：
      - "live"：ConsciousnessEntropy.get_live_instance().last_real_sample()
        返回的 (sc, state)；无活体实例/无样本时返回 (None, None, 原因)。
    任何异常返回 (None, None, "error:<Type>")，由调制层旁路（不调制）。
    """
    try:
        try:
            from ..core.entropy import ConsciousnessEntropy
        except Exception:  # noqa: BLE001
            from backend.core.entropy import ConsciousnessEntropy
    except Exception as exc:  # noqa: BLE001
        return None, None, "entropy_import_failed:" + type(exc).__name__
    try:
        inst = ConsciousnessEntropy.get_live_instance()
        if inst is None:
            return None, None, "no_live_instance"
        sample = inst.last_real_sample()
        if not sample or not isinstance(sample, dict):
            return None, None, "no_sample"
        sc = sample.get("sc")
        if not isinstance(sc, (int, float)) or not math.isfinite(float(sc)):
            return None, None, "bad_sample"
        state = str(sample.get("state") or "normal")
        # [2026-11-01 新鲜度衰减] 陈旧样本不再持续等效压制采样参数（调制器入口）
        if bool(_cfg("SC_TOKEN_STALE_IGNORE_ENABLED", True)):
            max_age = float(_cfg("SC_TOKEN_STALE_MAX_AGE_S", 600.0) or 600.0)
            ts = sample.get("ts")
            if isinstance(ts, (int, float)):
                age = max(0.0, time.time() - float(ts))
                if age > max_age:
                    return None, None, "stale_entropy_live:%.0fs" % age
        return float(sc), state, "entropy.live"
    except Exception as exc:  # noqa: BLE001
        return None, None, "error:" + type(exc).__name__


def live_freshness() -> Dict[str, Any]:
    """读取 sc_live 最新样本新鲜度（只读，不构造/不修改/不写盘），供状态/监控出口使用。

    [2026-11-01] 与 /api/entropy 配套；返回 {available, sc, state, source,
    age_s, threshold_s, stale, ignored}，任何失败返回 available=False + 原因，
    绝不影响主链路。ignored=True 表示该陈旧样本已按新鲜度衰减被调制器忽略。
    """
    try:
        try:
            from ..core.entropy import ConsciousnessEntropy
        except Exception:  # noqa: BLE001
            from backend.core.entropy import ConsciousnessEntropy
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "entropy_import_failed:" + type(exc).__name__}
    try:
        inst = ConsciousnessEntropy.get_live_instance()
        if inst is None:
            return {"available": False, "reason": "no_live_instance"}
        sample = inst.last_real_sample()
        if not sample or not isinstance(sample, dict):
            return {"available": False, "reason": "no_sample"}
        sc = sample.get("sc")
        ts = sample.get("ts")
        age = None
        if isinstance(ts, (int, float)):
            age = max(0.0, time.time() - float(ts))
        threshold = float(_cfg("SC_TOKEN_STALE_MAX_AGE_S", 600.0) or 600.0)
        return {
            "available": True,
            "sc": (round(float(sc), 4) if isinstance(sc, (int, float)) else None),
            "state": str(sample.get("state") or ""),
            "source": str(sample.get("source") or ""),
            "age_s": (round(age, 1) if age is not None else None),
            "threshold_s": threshold,
            "stale": bool(age is not None and age > threshold),
            "ignored": bool(
                age is not None and age > threshold
                and _cfg("SC_TOKEN_STALE_IGNORE_ENABLED", True)
            ),
        }
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": "error:" + type(exc).__name__}


class ScSamplingModulator:
    """会话级 S_c 状态 -> 采样参数（temperature/top_p/repeat_penalty）映射层。"""

    @staticmethod
    def modulate(
        backend: str,
        temperature: float,
        top_p: float,
        repeat_penalty: float,
        sc_value: Optional[float] = None,
        sc_state: Optional[str] = None,
    ) -> dict[str, Any]:
        """计算调制后的采样参数；任何未满足条件均返回原参数（applied=False）。

        返回 dict 键：temperature / top_p / repeat_penalty / applied / state /
        delta_temp / delta_top_p / delta_repeat / reason / source / sc_value。
        """
        out: dict[str, Any] = {
            "temperature": temperature, "top_p": top_p,
            "repeat_penalty": repeat_penalty,
            "applied": False, "state": "normal",
            "delta_temp": 0.0, "delta_top_p": 0.0, "delta_repeat": 0.0,
            "reason": "disabled", "source": "", "sc_value": None,
        }
        if not enabled():
            out["reason"] = "sc_token_embed_disabled"
            return out
        if not bool(_cfg("SC_TOKEN_EMBED_MODULATE_ENABLED", True)):
            out["reason"] = "modulate_disabled"
            return out
        if bool(_cfg("SC_TOKEN_EMBED_OBSERVE_ONLY", False)):
            out["reason"] = "observe_only"
            return out
        b = str(backend or "").strip().lower()
        if b == "ollama":
            if not bool(_cfg("SC_TOKEN_EMBED_MODULATE_OLLAMA", True)):
                out["reason"] = "ollama_modulate_disabled"
                return out
        elif b == "api":
            if not bool(_cfg("SC_TOKEN_EMBED_MODULATE_API", True)):
                out["reason"] = "api_modulate_disabled"
                return out
        else:
            out["reason"] = "unsupported_backend"
            return out
        if sc_value is None:
            sc_value, sc_state, source = read_session_sc()
            out["source"] = source or ""
        if sc_value is None:
            out["reason"] = "no_sc_signal"
            return out
        sc = _clamp(float(sc_value), 0.0, 1.0)
        state = sc_state or TokenEntropyOperator.classify(sc)
        max_dt = float(_cfg("SC_TOKEN_EMBED_MODULATE_DELTA_TEMP", 0.25) or 0.25)
        max_dp = float(_cfg("SC_TOKEN_EMBED_MODULATE_TOP_P_DELTA", 0.12) or 0.12)
        max_dr = float(_cfg("SC_TOKEN_EMBED_MODULATE_REPEAT_DELTA", 0.18) or 0.18)
        # 连续映射：高熵（sc>0.5）→ 收敛；低熵（sc<0.5）→ 探索
        d_temp = -(sc - 0.5) * 2.0 * max_dt
        d_top = -(sc - 0.5) * 2.0 * max_dp
        d_rep = +(sc - 0.5) * 2.0 * max_dr
        new_temp = _clamp(float(temperature if temperature else 0.0) + d_temp, 0.1, 1.5)
        new_top = _clamp(float(top_p if top_p else 1.0) + d_top, 0.5, 1.0)
        new_rep = _clamp(float(repeat_penalty if repeat_penalty else 1.0) + d_rep, 1.0, 2.0)
        out.update({
            "temperature": new_temp, "top_p": new_top, "repeat_penalty": new_rep,
            "applied": True, "state": state,
            "delta_temp": round(d_temp, 4), "delta_top_p": round(d_top, 4),
            "delta_repeat": round(d_rep, 4), "reason": "ok",
            "sc_value": round(sc, 4),
        })
        return out


def _perception_channels_from_tokens(tokens: list, avg_sc3: float,
                                     avg_theory: float) -> dict:
    """[P0-3 2026-11-05] 从真实 token 熵记录抽取感知熵多通道原始值。

    四条通道全部来自本批真实 logprobs 派生量，不留空、不填默认值：
      token_level      —— token 级意识熵均值 sc3（不确定性强度）
      token_dispersion —— 批内 sc3 标准差（分布撕裂程度）
      length_profile   —— token 复杂度分布归一香农熵（输出结构杂乱度）
      theory_norm      —— 理论归一熵均值（公式口径交叉校验）
    任何一条算不出来就整体返回空 dict，由调用方按「通道缺失」处理。
    """
    try:
        sc3s = [float(t.get("sc3") or 0.0) for t in tokens if isinstance(t, dict)]
        if not sc3s:
            return {}
        n = len(sc3s)
        mean = sum(sc3s) / n
        var = sum((x - mean) ** 2 for x in sc3s) / n
        disp = var ** 0.5
        # token 复杂度分桶（4 桶）后做归一香农熵
        buckets: dict = {}
        for t in tokens:
            if not isinstance(t, dict):
                continue
            bucket = min(3, max(0, int(float(t.get("complexity") or 0.0) * 4)))
            buckets[bucket] = buckets.get(bucket, 0) + 1
        h = 0.0
        for c in buckets.values():
            p = c / n
            if p > 0:
                h -= p * math.log2(p)
        h_max = math.log2(4)
        length_profile = (h / h_max) if h_max > 0 else 0.0
        return {
            "token_level": float(avg_sc3),
            "token_dispersion": float(disp),
            "length_profile": float(length_profile),
            "theory_norm": float(avg_theory),
        }
    except Exception:  # noqa: BLE001 —— 通道抽取失败不影响主链路
        logger.debug("感知熵通道抽取失败（跳过）", exc_info=True)
        return {}


def _attach_perception_multi(record: dict) -> dict:
    """[P0-3 2026-11-05] 把多通道感知熵挂进 trace 记录（失败静默）。

    自记录自身字段抽取通道，不依赖调用方局部变量，确保流式 / 非流式两条
    链路都能无差别接入。写入 record["perception_multi"]；原 record["avg_sc3"]
    与 ["state"] 保持不变，所有既有下游读取逻辑完全兼容。
    """
    if not isinstance(record, dict):
        return record
    try:
        tokens = record.get("tokens")
        if not isinstance(tokens, list) or not tokens:
            return record
        avg_sc3 = record.get("avg_sc3")
        if not isinstance(avg_sc3, (int, float)):
            return record
        avg_theory = record.get("avg_sc_theory_norm")
        if not isinstance(avg_theory, (int, float)):
            vals = [float(t.get("sc_theory_norm") or 0.0)
                    for t in tokens if isinstance(t, dict)]
            avg_theory = (sum(vals) / len(vals)) if vals else 0.0
        channels = _perception_channels_from_tokens(
            tokens, float(avg_sc3), float(avg_theory))
        if not channels:
            return record
        from .entropy_calculator import calc_perception_entropy_multi
        multi = calc_perception_entropy_multi(channels)
        # 单通道基准值，供离线比对「多通道是否真的改变了分档结论」
        if multi.get("value") is not None:
            multi["single_channel_value"] = round(float(avg_sc3), 4)
            multi["grade_changed"] = bool(
                multi.get("grade") != _grade_of(float(avg_sc3)))
        record["perception_multi"] = multi
    except Exception:  # noqa: BLE001
        logger.debug("感知熵多通道挂载失败（跳过）", exc_info=True)
    return record


def _grade_of(value: float) -> int:
    """按五区间返回等级索引（与 entropy_calculator.PERCEPTION_BANDS 同源）。"""
    try:
        from .entropy_calculator import classify_perception_entropy
        return int(classify_perception_entropy(value).get("grade") or 0)
    except Exception:  # noqa: BLE001
        return 0


def _append_trace(record: dict[str, Any]) -> None:
    """追加一条生成记录到 sc_token_trace.jsonl（自动建目录；失败静默）。"""
    try:
        path = Path(str(_cfg("SC_TOKEN_EMBED_TRACE_LOG", "logs/sc_token_trace.jsonl")))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug("sc_token_trace 落盘失败: %s", exc)


def process_generation(
    result: Any,
    backend: str = "",
    model_name: str = "",
    session_id: str = "",
    extra: Optional[dict[str, Any]] = None,
) -> Any:
    """非流式生成结果 -> per-token 熵记录 + 落盘 sc_token_trace.jsonl。

    将 per-token 汇总挂到 result.sc_token（{avg_sc3, state, n_tokens, trace_log}）。
    任何异常旁路：返回原 result，不中断主链路。
    """
    if not enabled():
        return result
    logprobs = getattr(result, "logprobs", None)
    if not logprobs:
        return result
    try:
        tokens = TokenEntropyOperator.compute_tokens(
            logprobs, weights=None, beta=None, gamma=None)
        if not tokens:
            return result
        sc3s = [t["sc3"] for t in tokens]
        theory_norms = [t["sc_theory_norm"] for t in tokens]
        avg_sc3 = sum(sc3s) / len(sc3s)
        avg_theory = sum(theory_norms) / len(theory_norms)
        state = TokenEntropyOperator.classify(avg_sc3)
        record: dict[str, Any] = {
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": str(backend or getattr(result, "backend", "") or ""),
            "model": str(model_name or getattr(result, "model_name", "") or ""),
            "session_id": session_id or "",
            "n_tokens": len(tokens),
            "prompt_tokens": int(getattr(result, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(result, "completion_tokens", 0) or 0),
            "avg_sc3": round(avg_sc3, 4),
            "state": state,
            "avg_sc_theory_norm": round(avg_theory, 4),
            "tokens": tokens,
        }
        if extra:
            record.update({k: v for k, v in dict(extra).items() if k not in record})
        _attach_perception_multi(record)
        _append_trace(record)
        try:
            setattr(result, "sc_token", {
                "avg_sc3": round(avg_sc3, 4),
                "state": state,
                "n_tokens": len(tokens),
                "trace_log": str(_cfg("SC_TOKEN_EMBED_TRACE_LOG", "logs/sc_token_trace.jsonl")),
            })
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001 —— fail-safe：任何故障旁路，主链路不受影响
        logger.debug("SC_TOKEN 熵算子处理失败（旁路）: %s", exc)
    return result


def process_collector(
    collector: Optional[dict[str, Any]],
    backend: str = "",
    model_name: str = "",
    session_id: str = "",
) -> Optional[dict[str, Any]]:
    """流式 collector -> per-token 熵记录 + 落盘（O(1) 收尾处理，不阻塞流）。"""
    if not enabled() or not isinstance(collector, dict):
        return None
    logprobs = collector.get("logprobs")
    if not logprobs:
        return None
    try:
        tokens = TokenEntropyOperator.compute_tokens(logprobs)
        if not tokens:
            return None
        sc3s = [t["sc3"] for t in tokens]
        avg = sum(sc3s) / len(sc3s)
        state = TokenEntropyOperator.classify(avg)
        record = {
            "ts": time.time(),
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "backend": str(backend or ""),
            "model": str(model_name or ""),
            "session_id": session_id or "",
            "n_tokens": len(tokens),
            "prompt_tokens": int(collector.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(collector.get("completion_tokens", 0) or 0),
            "avg_sc3": round(avg, 4),
            "state": state,
            "stream": True,
            "tokens": tokens,
        }
        _attach_perception_multi(record)
        _append_trace(record)
        return record
    except Exception as exc:  # noqa: BLE001
        logger.debug("SC_TOKEN 流式处理失败（旁路）: %s", exc)
        return None


def modulate_sampling(
    backend: str,
    temperature: float,
    top_p: float,
    repeat_penalty: float,
) -> dict[str, Any]:
    """供 backend/llm.py 前置调用：会话级 S_c -> 调制后采样参数（fail-safe）。"""
    try:
        return ScSamplingModulator.modulate(
            backend, temperature, top_p, repeat_penalty)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SC_TOKEN 采样调制失败（旁路）: %s", exc)
        return {
            "temperature": temperature, "top_p": top_p,
            "repeat_penalty": repeat_penalty,
            "applied": False, "state": "normal",
            "delta_temp": 0.0, "delta_top_p": 0.0, "delta_repeat": 0.0,
            "reason": "error:" + type(exc).__name__, "source": "", "sc_value": None,
        }


def process_generation_safe(
    result: Any,
    backend: str = "",
    model_name: str = "",
    session_id: str = "",
) -> Any:
    """供 backend/llm.py 后置调用：熵算子 + 落盘（fail-safe 包装）。"""
    try:
        return process_generation(result, backend, model_name, session_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("SC_TOKEN 后置处理失败（旁路）: %s", exc)
        return result
