# -*- coding: utf-8 -*-
"""
IRE-AGI 通用框架 — 经验记忆累积 (Experience Memory)
=====================================================
自主循环演化的「经验记忆」层：把运行过程中产生的任务经验统一收集、
去重、聚合统计并持久化落盘，为技能提炼 / 失败自检 / 编排器注入提供
可靠的数据底座，实现「系统越用越聪明」。

    --collect      从既有数据源（audit_log / self_iteration_log / 手工清单）收集经验
    --add          手动注入一条经验（键值 JSON，供外部调用方写入）
    --apply        把新累积的经验批量注入 EvolutionOrchestrator（inject_experience）
    --stats        输出经验库统计

数据文件
--------
    memory/evolution/experiences.json   # 经验记忆主库（唯一持久化源）
    memory/evolution/experience_index.json  # 去重索引（task_key -> exp_id）

经验条目字段（与 EvolutionOrchestrator.inject_experience 对齐）
--------------------------------------------------------------
    exp_id, ts, task, domain, tool_used, task_description,
    final_result(成功/部分成功/失败), success(bool), duration, sc_value

元认知扩展字段（[P0-5 2026-11-04]，使经验条目可承载"熵演化规律"）
--------------------------------------------------------------
    sc_value         决策时刻意识熵 S_c（旧条目缺失时补 0.0）
    sc_outcome       该次执行后的熵观测值（旧条目缺失时为 None，
                     另给 sc_outcome_source ∈ observed|missing 标注真实性）
    entropy_regime   熵档位 CRITICAL|AGITATED|STABLE|ZEN|unknown
                     （缺失时按 sc_value 派生，来源写入 entropy_regime_source）
    decision_source  该次决策来源（provider 名 / config / fallback /
                     audit_log / loop_runs …，缺失时回落为 source）
    读写双向兼容：写入侧补默认值，读取侧 ExperienceMemory.load_experiences
    / normalize_record 为旧条目补齐默认值且不抛异常（旧库可直接读）。

CLI 用法
--------
    python -m backend.evolution.experience_memory --collect
    python -m backend.evolution.experience_memory --add '{"task":"..."}'
    python -m backend.evolution.experience_memory --apply
    python -m backend.evolution.experience_memory --stats
    python -m backend.evolution.experience_memory --demo    # 注入演示样本验证链路
"""

from __future__ import annotations

import argparse
import hashlib
import json

import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ── [V8-VARIANT e1842_probe_30] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e1842_probe_30
    import time as _v8_time_e1842_probe_30
    _V8_T0_e1842_probe_30 = _v8_time_e1842_probe_30.monotonic()
    _V8_BUDGET_e1842_probe_30 = 30.0

    def _v8_report_e1842_probe_30():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e1842_probe_30.monotonic() - _V8_T0_e1842_probe_30
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e1842_probe_30) and _used > _V8_BUDGET_e1842_probe_30
        print("[V8-VARIANT e1842_probe_30] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e1842_probe_30, _over), flush=True)

    _v8_atexit_e1842_probe_30.register(_v8_report_e1842_probe_30)
except Exception:  # noqa: BLE001
    pass



__all__ = ["ExperienceMemory"]

# =============================================================================
# 常量与路径
# =============================================================================

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
MEMORY_EVO_DIR = _PROJECT_ROOT / "memory" / "evolution"
EXPERIENCES_FILE = MEMORY_EVO_DIR / "experiences.json"
INDEX_FILE = MEMORY_EVO_DIR / "experience_index.json"

# 与 V8 编排器对齐的结果取值
SUCCESS_VALUES = {"成功", "success", "成功", "完成"}
PARTIAL_VALUES = {"部分成功", "partial", "部分完成"}
FAIL_VALUES = {"失败", "failed", "error", "错误", "异常"}


def _now() -> str:
    return datetime.now().isoformat()


def _age_seconds(ts: Any) -> float:
    """条目时间戳距今秒数；无法解析时返回 +inf（视为陈旧，不参与回填）。"""
    text = str(ts or "").strip()
    if not text:
        return float("inf")
    for _fmt in (None, "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.fromisoformat(text) if _fmt is None else datetime.strptime(text, _fmt)
            return max(0.0, (datetime.now() - dt).total_seconds())
        except Exception:  # noqa: BLE001
            continue
    return float("inf")


def derive_outcome_fields(final_result: Any = None, success: Any = None,
                          sc_value: Any = None, sc_outcome: Any = None,
                          entropy_regime: Any = None,
                          decision_source: Any = None) -> Dict[str, Any]:
    """[P0-6] 从执行结果派生结果侧四字段（纯函数，无副作用、不抛异常）。

    sc_outcome 取值优先级：显式观测值 → 结果词映射（成功 1.0 / 部分成功 0.5 /
    失败 0.0）→ success 布尔。三者都缺时保持 None（不臆造 0.0）。
    entropy_regime 缺失时按 sc_value 档位派生（阈值同 sc_entropy_guidance）。
    """
    try:
        _sc = _norm_sc_value(sc_value)
    except Exception:  # noqa: BLE001
        _sc = 0.0
    _out = None
    _src = "missing"
    try:
        _out = _norm_sc_outcome(sc_outcome)
        if _out is not None:
            _src = _sc_outcome_source(sc_outcome)
        else:
            _result_word = final_result if final_result not in (None, "") else success
            _out = _norm_sc_outcome(_result_word)
            if _out is not None:
                _src = _sc_outcome_source(_result_word)
    except Exception:  # noqa: BLE001
        pass
    try:
        _regime, _rsrc = _norm_entropy_regime(entropy_regime, _sc)
    except Exception:  # noqa: BLE001
        _regime, _rsrc = DEFAULT_ENTROPY_REGIME, "default"
    return {
        "sc_value": _sc,
        "sc_outcome": _out,
        "sc_outcome_source": _src,
        "entropy_regime": _regime,
        "entropy_regime_source": _rsrc,
        "decision_source": _norm_decision_source(decision_source, ""),
    }


def _read_json(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _redact_text(value: Any, *, source: str = "experience_memory") -> Any:
    """P1.5：自由文本落盘前脱敏（长文本 → ``[REDACTED sha256:.. len:N]``）。

    短枚举/短标签（如"成功""部分成功"）保持原样，避免破坏下游消费语义；
    守卫不可用时原样返回，绝不影响经验记忆主链路。
    """
    try:
        try:
            from backend.core.trust_guard import redact_text as _rt
        except Exception:  # noqa: BLE001
            from ..core.trust_guard import redact_text as _rt  # type: ignore
        return _rt(value, source=source)
    except Exception:  # noqa: BLE001
        return value


_OUTCOME_LEXICON: tuple[tuple[str, float], ...] = (
    ("success", 0.95), ("成功", 0.95), ("完成", 0.92), ("ok", 0.88),
    ("partial", 0.55), ("部分", 0.52),
    ("timeout", 0.16), ("超时", 0.16), ("fail", 0.12), ("失败", 0.12),
    ("error", 0.08), ("错误", 0.08), ("异常", 0.10), ("reject", 0.10),
)


def _success_edge() -> float:
    """[DYN 2026-11-07] 成功刻度下界取自统一刻度表（V8_RISK_EDGE_HIGH 可覆盖）。"""
    from backend.core.dynamic_mapping import edge_of
    return edge_of("high", 0.78)


def _outcome_score(value: Any) -> float:
    """连续完成度 ∈[0,1]（P0）：由语义/数值给出，不再先切三态。

    未知取值返回 0.5（中性）而非默认失败，下游可用连续值做软惩罚，
    未知档名 / 新表述不会被硬判为失败。
    """
    if value is None:
        return 0.5
    if isinstance(value, bool):
        return 0.9 if value else 0.1
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        v = float(value)
        return round(min(1.0, max(0.0, v if v <= 1.0 else v / 100.0)), 4)
    text = str(value).strip()
    if not text:
        return 0.5
    # 精确集合优先（避免"部分成功"被子串"成功"命中而判成满分）
    if text in PARTIAL_VALUES:
        return 0.52
    if text in SUCCESS_VALUES:
        return 0.95
    if text in FAIL_VALUES:
        return 0.10
    low = text.lower()
    best: float | None = None
    for kw, s in _OUTCOME_LEXICON:
        if kw in low:
            if best is None or abs(s - 0.5) > abs(best - 0.5):
                best = s
    if best is not None:
        return round(best, 4)
    try:
        v = float(low)
        return round(min(1.0, max(0.0, v if v <= 1.0 else v / 100.0)), 4)
    except ValueError:
        return 0.5


def _normalize_result(value: Any) -> str:
    """归一化结果为标签（成功/部分成功/失败）：由连续完成度派生。"""
    if value is None:
        return "未知"
    if isinstance(value, bool):
        return "成功" if value else "失败"
    text = str(value).strip()
    known = (text in SUCCESS_VALUES or text in PARTIAL_VALUES
             or text in FAIL_VALUES
             or any(kw in text.lower() for kw, _ in _OUTCOME_LEXICON))
    if not known:
        try:
            float(text)
            known = True
        except ValueError:
            pass
    if not known:
        return text
    score = _outcome_score(value)
    from backend.core.dynamic_mapping import tier_label
    return tier_label(score, names={"low": "失败", "medium": "部分成功",
                                    "high": "成功", "critical": "成功"})


# =============================================================================
# [P0-5 2026-11-04] 元认知字段归一（写入侧补默认值 / 读取侧兼容旧条目）
# =============================================================================

ENTROPY_REGIMES = ("CRITICAL", "AGITATED", "STABLE", "ZEN")
DEFAULT_ENTROPY_REGIME = "unknown"
DEFAULT_DECISION_SOURCE = "unknown"


def _norm_sc_value(value: Any) -> float:
    """决策时刻熵值 S_c；缺失/非法一律 0.0（与旧条目口径一致）。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return 0.0
    if v < 0.0:
        return 0.0
    return round(v, 6)


def _norm_novelty(value: Any) -> Optional[float]:
    """[P0-B 2026-11-16] 外部知识新奇度归一：缺失返回 None（不伪造 0.0）。

    取值域 [0,1]，``novelty = 1 - max_sim``（与 external_entropy_stimulus 同源）。
    历史条目无该字段时为 None，由 deriver 侧标 ``novelty_source="missing"``。
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(max(0.0, min(1.0, f)), 4)


def _norm_sc_outcome(value: Any) -> Optional[float]:
    """执行后观测值（熵观测值或该次执行结果的数值化）。

    接受三种口径，均归一到 [0,1] 浮点，便于跨条目比较：
      1) 数值：熵观测 S_c（>=0），原值保留；
      2) bool：True→1.0 / False→0.0；
      3) 结果词（"成功"/"部分成功"/"失败" 及 success/partial/failed 等）：
         成功→1.0、部分成功→0.5、失败→0.0。
    缺失/非法返回 None（不臆造 0.0，避免与"真实 0 熵/真实失败"混淆）。
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = None
    if v is not None:
        return round(v, 6) if v >= 0.0 else None
    # [P0-CONT 2026-11-06] 不再"先归成三态标签、再查字典反推分数"：
    # 直接返回连续完成度，避免部分成功被压成固定 0.5、未知表述被判 None。
    try:
        return round(float(_outcome_score(value)), 6)
    except Exception:  # noqa: BLE001
        return None


def _sc_outcome_source(value: Any) -> str:
    """标注 sc_outcome 的来源：observed（数值/布尔观测）/ derived_result（结果词映射）/ missing。"""
    if value is None or value == "":
        return "missing"
    if isinstance(value, bool):
        return "observed"
    try:
        float(value)
        return "observed"
    except (TypeError, ValueError):
        pass
    return ("derived_result"
            if _norm_sc_outcome(value) is not None else "missing")


def _regime_from_sc(sc: float) -> str:
    """按 S_c 派生熵档位（阈值与 sc_entropy_guidance._state_key 一致）。"""
    try:
        v = float(sc)
    except (TypeError, ValueError):
        return DEFAULT_ENTROPY_REGIME
    if v <= 0.0:
        return DEFAULT_ENTROPY_REGIME
    if v > 0.75:
        return "CRITICAL"
    if v > 0.5:
        return "AGITATED"
    if v < 0.25:
        return "ZEN"
    return "STABLE"


def _norm_entropy_regime(value: Any, sc_value: float) -> Tuple[str, str]:
    """归一熵档位，返回 (regime, source)。

    source ∈ explicit（条目自带）/ derived（按 sc_value 派生）/ default（unknown）。
    非法值不当异常，降级为派生或 unknown。
    """
    text = str(value or "").strip().upper()
    if text in ENTROPY_REGIMES:
        return text, "explicit"
    derived = _regime_from_sc(sc_value)
    if derived != DEFAULT_ENTROPY_REGIME:
        return derived, "derived"
    return DEFAULT_ENTROPY_REGIME, "default"


def _norm_decision_source(value: Any, fallback: Any = "") -> str:
    """归一决策来源：缺失时回落 source/final_result 之外的默认值，绝不报错。"""
    text = str(value or "").strip()
    if text:
        return text[:80]
    alt = str(fallback or "").strip()
    return alt[:80] if alt else DEFAULT_DECISION_SOURCE


def _task_key(exp: Dict[str, Any]) -> str:
    """任务去重键：task + domain + 结果 + 时间粒度（天）。"""
    task = str(exp.get("task") or exp.get("task_description") or "untitled").strip()
    domain = str(exp.get("domain") or "unknown").strip()
    result = _normalize_result(exp.get("final_result", exp.get("success")))
    ts = str(exp.get("ts") or exp.get("timestamp") or "")[:10]
    return hashlib.sha256(f"{task}|{domain}|{result}|{ts}".encode("utf-8")).hexdigest()[:24]


class ExperienceMemory:
    """经验记忆累积器：收集 → 去重 → 落盘 → 统计 → 注入编排器。"""

    def __init__(self, verbose: bool = True) -> None:
        self.memory_dir = MEMORY_EVO_DIR
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.experiences_file = EXPERIENCES_FILE
        self.index_file = INDEX_FILE
        self.verbose = verbose

    # ------------------------------------------------------------------
    # I/O
    # ------------------------------------------------------------------
    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[ExperienceMemory] {msg}")

    def _load_library(self) -> Dict[str, Any]:
        return _read_json(self.experiences_file, {"experiences": [], "next_id": 1, "updated_at": None})

    def _save_library(self, lib: Dict[str, Any]) -> None:
        lib["updated_at"] = _now()
        _write_json(self.experiences_file, lib)

    def _load_index(self) -> Dict[str, str]:
        return _read_json(self.index_file, {})

    def _save_index(self, idx: Dict[str, str]) -> None:
        _write_json(self.index_file, idx)

    # ------------------------------------------------------------------
    # [P0-5 2026-11-04] 读取侧兼容：旧条目缺元认知字段时补默认值、不抛异常
    # ------------------------------------------------------------------
    def normalize_record(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """为单条经验补齐 sc_value/sc_outcome/entropy_regime/decision_source。

        纯读侧行为：返回**新字典**，不修改库内原条目、不写盘；任何异常都
        降级为"原样返回 + 补默认值"，保证旧库可直接读、不因缺字段报错。
        """
        try:
            out: Dict[str, Any] = dict(rec or {})
        except Exception:  # noqa: BLE001
            return {"sc_value": 0.0, "sc_outcome": None, "sc_outcome_source": "missing",
                    "entropy_regime": DEFAULT_ENTROPY_REGIME,
                    "entropy_regime_source": "default",
                    "decision_source": DEFAULT_DECISION_SOURCE}
        try:
            sc_value = _norm_sc_value(out.get("sc_value"))
            out["sc_value"] = sc_value
            sc_outcome = _norm_sc_outcome(out.get("sc_outcome"))
            out["sc_outcome"] = sc_outcome
            if not str(out.get("sc_outcome_source") or "").strip():
                out["sc_outcome_source"] = _sc_outcome_source(out.get("sc_outcome"))
            regime, rsrc = _norm_entropy_regime(out.get("entropy_regime"), sc_value)
            out["entropy_regime"] = regime
            if not str(out.get("entropy_regime_source") or "").strip():
                out["entropy_regime_source"] = rsrc
            out["decision_source"] = _norm_decision_source(
                out.get("decision_source"), out.get("source"))
        except Exception:  # noqa: BLE001
            out.setdefault("sc_value", 0.0)
            out.setdefault("sc_outcome", None)
            out.setdefault("entropy_regime", DEFAULT_ENTROPY_REGIME)
            out.setdefault("decision_source", DEFAULT_DECISION_SOURCE)
        return out

    def load_experiences(self, limit: Optional[int] = None,
                         normalize: bool = True) -> List[Dict[str, Any]]:
        """读取经验库（可选补齐元认知默认值）；异常返回空列表，绝不抛出。"""
        try:
            lib = self._load_library()
            exps = lib.get("experiences", [])
            if not isinstance(exps, list):
                return []
            if normalize:
                exps = [self.normalize_record(e) for e in exps if isinstance(e, dict)]
            if limit:
                exps = exps[-int(limit):]
            return exps
        except Exception:  # noqa: BLE001
            return []

    # ------------------------------------------------------------------
    # 添加 / 去重
    # ------------------------------------------------------------------
    def add_experience(self, exp: Dict[str, Any], source: str = "manual") -> Dict[str, Any]:
        """添加一条经验（按去重键幂等），返回 {added, exp_id, duplicate_of}。"""
        lib = self._load_library()
        idx = self._load_index()

        _raw_task = str(exp.get("task") or exp.get("task_description") or "untitled").strip()
        _raw_desc = str(exp.get("task_description") or exp.get("task") or "").strip()
        # [P0-5 2026-11-04] 元认知字段归一（旧调用方不传时给默认值，不报错）
        _sc_value = _norm_sc_value(exp.get("sc_value"))
        _sc_outcome = _norm_sc_outcome(exp.get("sc_outcome"))
        _sc_outcome_src = _sc_outcome_source(exp.get("sc_outcome"))
        # [R3 2026-11-04] A5 空转修复：此前只认显式 sc_outcome，凡写入方只给
        # final_result（绝大多数调用方）→ sc_outcome 恒为 None，覆盖率长期 1/1406。
        # 现 sc_outcome 缺失时由 final_result/success 派生（derive_outcome_fields），
        # 并标注来源 derived_result；显式传入时行为不变（向后兼容）。
        if _sc_outcome is None:
            try:
                _derived = derive_outcome_fields(
                    final_result=exp.get("final_result", exp.get("success")),
                    success=exp.get("success"),
                    sc_value=_sc_value,
                    sc_outcome=None,
                    entropy_regime=exp.get("entropy_regime"),
                    decision_source=exp.get("decision_source"))
                if _derived.get("sc_outcome") is not None:
                    _sc_outcome = _derived["sc_outcome"]
                    _sc_outcome_src = _derived.get("sc_outcome_source") or "derived_result"
            except Exception:  # noqa: BLE001
                pass
        _regime, _regime_src = _norm_entropy_regime(exp.get("entropy_regime"), _sc_value)
        norm = {
            # P1.5：自由文本字段落盘前脱敏（去重键基于脱敏后的稳定摘要，仍可区分）
            "task": _redact_text(_raw_task),
            "domain": str(exp.get("domain") or "unknown").strip(),
            "tool_used": str(exp.get("tool_used") or "unknown").strip(),
            "task_description": _redact_text(_raw_desc),
            "final_result": _normalize_result(exp.get("final_result", exp.get("success"))),
            # [P0] 连续完成度：标签仅作展示，下游可用连续值做软惩罚/软奖励
            "outcome_score": _outcome_score(exp.get("final_result", exp.get("success"))),
            "duration": float(exp.get("duration") or 0.0),
            "sc_value": _sc_value,
            # [P0-5] 熵演化元认知：执行后熵观测 + 真实/缺失标注
            "sc_outcome": _sc_outcome,
            "sc_outcome_source": _sc_outcome_src,
            # [R3 2026-11-04] 外部知识归因：feeder 写入时携带外部刺激来源/读数，
            # 使外部知识产生的经验也能被价值归因与反事实分析追溯（缺省为空 dict）。
            "external_attribution": (dict(exp.get("external_attribution"))
                                     if isinstance(exp.get("external_attribution"), dict)
                                     else {}),
            # [R3] 外部刺激强度独立成列（认知 sc 与外部 sc 语义不同，不合并）
            "sc_value_external": _norm_sc_value(exp.get("sc_value_external")),
            # [P0-5] 熵档位（自带优先，否则按 sc_value 派生，并标注来源）
            "entropy_regime": _regime,
            "entropy_regime_source": _regime_src,
            # [P0-5] 该次决策来源（缺失时回落 source，绝不空字符串）
            "decision_source": _norm_decision_source(
                exp.get("decision_source"), exp.get("source") or source),
            # [P0-CONT 2026-11-06] 缺失 success 字段时不再拿"标签是否等于成功"
            # 做判定：改为连续完成度是否越过成功刻度下界（0.78），标签只用于展示。
            "success": bool(exp.get("success")) if "success" in exp else
                       (float(_outcome_score(exp.get("final_result", ""))) >= _success_edge()),
            "source": str(exp.get("source") or source),
            # [V8-EXT-KNOW 2026-11-04] 来源通道（可选，旧调用方不传 → "local"）：
            # 用于区分"本地任务经验"与"外部知识转换经验"(external.arxiv /
            # external.github)，不改去重键（_task_key 只看 task/domain/结果/日期），
            # 也不改任何既有字段语义；旧数据无此字段时读取方按本地通道处理。
            "source_channel": (str(exp.get("source_channel") or "").strip() or "local"),
            # [P0-B 2026-11-16] 外部知识新奇度：采集落盘时由 external_entropy_stimulus
            # 同源计算（novelty = 1 - max_sim）；缺失一律 None + "missing"，绝不
            # 用 0.0 冒充；事后补算的条目标注 "backfilled" 以区分实测值。
            "novelty": _norm_novelty(exp.get("novelty")),
            "novelty_max_sim": _norm_novelty(exp.get("novelty_max_sim")),
            "novelty_source": (str(exp.get("novelty_source") or "").strip()
                               or ("missing" if _norm_novelty(exp.get("novelty")) is None
                                   else "live")),
        }
        norm["ts"] = str(exp.get("ts") or exp.get("timestamp") or _now())

        key = _task_key({**norm, "ts": norm["ts"]})
        if key in idx:
            return {"added": False, "exp_id": idx[key], "duplicate_of": idx[key]}

        exp_id = f"exp{lib['next_id']}"
        lib["next_id"] += 1
        record = {"exp_id": exp_id, **norm}
        # ---- [AGI-REVIEW-P2-01 2026-09-27] 谱系打标（代际/谱系继承）----
        # 仅当 LINEAGE_ENABLED=True 时给新条目追加 lineage_id/generation/
        # parent_lineage_id 三个字段（不改任何既有字段，去重键不受影响）；
        # 关闭开关时此处为 no-op，落盘内容与改动前逐字节一致。
        try:
            from backend.evolution import lineage as _lineage
            _lineage.tag_experience(record)
        except Exception:  # noqa: BLE001
            pass
        lib.setdefault("experiences", []).append(record)
        idx[key] = exp_id

        self._save_library(lib)
        self._save_index(idx)
        self._log(f"新增经验 {exp_id}: [{norm['final_result']}] {_raw_task} ({norm['domain']})")
        return {"added": True, "exp_id": exp_id}

    # ------------------------------------------------------------------
    # [P0-6 2026-11-04] 执行结果侧回填：sc_value / sc_outcome /
    # entropy_regime / decision_source 由执行结束点写回经验条目。
    # 断点背景：决策侧（WGH/演化循环）已写 sc_value，但执行结果侧
    # （agi_core.post_execution_process）拿到 final_result 后未回填，
    # 导致 sc_outcome 覆盖率长期为 0，熵→决策→结果的数据闭环缺右半边。
    # ------------------------------------------------------------------
    def backfill_outcome(self, *,
                         exp_id: Optional[str] = None,
                         task: Optional[str] = None,
                         domain: Optional[str] = None,
                         sc_value: Any = None,
                         sc_outcome: Any = None,
                         entropy_regime: Any = None,
                         decision_source: Any = None,
                         final_result: Any = None,
                         max_age_s: Optional[float] = None,
                         upsert: bool = False,
                         seed: Optional[Dict[str, Any]] = None,
                         overwrite: bool = False) -> Dict[str, Any]:
        """把结果侧四个元认知字段回填到匹配的经验条目（幂等、绝不抛出）。

        匹配优先级：exp_id 精确 → (task/task_description + 可选 domain) 最近一条，
        且该条目 ts 距今不超过 max_age_s（None=不限制）。找不到时若 upsert=True
        且给了 seed，则调用 add_experience 新增一条（带结果侧字段）。

        返回：{ok, matched, exp_id, updated_fields, added, reason}
        """
        out: Dict[str, Any] = {"ok": False, "matched": False, "exp_id": None,
                              "updated_fields": [], "added": False, "reason": ""}
        try:
            lib = self._load_library()
            exps = lib.get("experiences")
            if not isinstance(exps, list):
                exps = []
                lib["experiences"] = exps

            target: Optional[Dict[str, Any]] = None
            if exp_id:
                for e in exps:
                    if isinstance(e, dict) and str(e.get("exp_id")) == str(exp_id):
                        target = e
                        break
                if target is None:
                    out["reason"] = "exp_id_not_found"
            elif task:
                key_task = str(task).strip()
                cands: List[Dict[str, Any]] = []
                for e in exps:
                    if not isinstance(e, dict):
                        continue
                    if key_task not in (str(e.get("task") or "").strip(),
                                        str(e.get("task_description") or "").strip()):
                        continue
                    if domain and str(e.get("domain") or "") != str(domain):
                        continue
                    if max_age_s is not None and _age_seconds(e.get("ts")) > float(max_age_s):
                        continue
                    cands.append(e)
                if cands:
                    target = cands[-1]
                else:
                    out["reason"] = "task_not_found_or_stale"
            else:
                out["reason"] = "no_matcher"

            fields: Dict[str, Any] = {}
            _sc = _norm_sc_value(sc_value)
            _exp_out = _norm_sc_outcome(sc_outcome)
            if _exp_out is None:
                _exp_out = _norm_sc_outcome(final_result)
                _src = _sc_outcome_source(final_result) if _exp_out is not None else "missing"
            else:
                _src = _sc_outcome_source(sc_outcome)
            _regime, _regime_src = _norm_entropy_regime(entropy_regime, _sc)
            _dsrc = _norm_decision_source(decision_source, "")
            fields = {"sc_value": _sc, "sc_outcome": _exp_out,
                      "sc_outcome_source": _src,
                      "entropy_regime": _regime,
                      "entropy_regime_source": _regime_src,
                      "decision_source": _dsrc}

            if target is not None:
                out["matched"] = True
                out["exp_id"] = str(target.get("exp_id") or "")
                changed: List[str] = []
                for k, v in fields.items():
                    cur = target.get(k)
                    if cur == v:
                        continue  # 幂等：值已一致不重复写、不计入 updated_fields
                    if k == "sc_value":
                        need = overwrite or _norm_sc_value(cur) <= 0.0
                    elif k == "sc_outcome":
                        need = overwrite or _norm_sc_outcome(cur) is None
                    elif k == "sc_outcome_source":
                        need = overwrite or _sc_outcome_source(cur) in ("missing",)
                    elif k == "entropy_regime":
                        need = overwrite or str(cur or "").strip() in ("", DEFAULT_ENTROPY_REGIME)
                    elif k == "entropy_regime_source":
                        need = overwrite or not str(cur or "").strip()
                    else:  # decision_source
                        need = overwrite or str(cur or "").strip() in ("", DEFAULT_DECISION_SOURCE)
                    if need and v is not None and v != "":
                        target[k] = v
                        changed.append(k)
                if changed:
                    self._save_library(lib)
                    out["ok"] = True
                    out["updated_fields"] = changed
                else:
                    out["ok"] = True
                    out["reason"] = "already_filled"
                return out

            # 未匹配到条目：按需新增（结果侧字段随记录一次落盘）
            if upsert and isinstance(seed, dict) and seed:
                merged = dict(seed)
                merged.setdefault("sc_value", fields["sc_value"])
                merged.setdefault("sc_outcome", fields["sc_outcome"])
                merged.setdefault("entropy_regime", fields["entropy_regime"])
                merged.setdefault("decision_source", fields["decision_source"])
                r = self.add_experience(merged, source=str(seed.get("source") or "manual"))
                out["ok"] = True
                out["added"] = bool(r.get("added"))
                out["exp_id"] = r.get("exp_id")
                if not r.get("added"):
                    out["reason"] = out["reason"] or "duplicate"
                return out
            out["ok"] = True
            return out
        except Exception as e:  # noqa: BLE001
            out["reason"] = f"{type(e).__name__}: {e}"
            return out

    def _collect_from_audit(self) -> int:
        """从 memory/audit_log.json 收集任务级经验（operation 含 task/evolution 的条目）。"""
        audit = _read_json(_PROJECT_ROOT / "memory" / "audit_log.json", [])
        if not isinstance(audit, list):
            return 0
        added = 0
        for item in audit:
            op = str(item.get("operation") or "")
            if not op:
                continue
            result = str(item.get("result") or "").lower()
            if result not in ("success", "failed", "error", "ok"):
                continue
            exp = {
                "task": op,
                "domain": str(item.get("domain") or item.get("category") or "audit"),
                "tool_used": "audit_log",
                "task_description": str(item.get("details") or op),
                "final_result": _normalize_result(result),
                "outcome_score": _outcome_score(result),
                "duration": float(item.get("duration") or 0.0),
                "ts": str(item.get("ts") or item.get("timestamp") or ""),
                "source": "audit_log",
            }
            r = self.add_experience(exp, source="audit_log")
            if r.get("added"):
                added += 1
        return added

    def _collect_from_iter_log(self) -> int:
        """从 self_iteration_log.json 收集迭代经验（DEPLOYED/REJECTED 视为成功/失败任务）。"""
        log = _read_json(_PROJECT_ROOT / "backend" / "evolution" / "self_iteration_log.json",
                         {"iterations": []})
        added = 0
        for it in log.get("iterations", []):
            ts = str(it.get("ts") or "")
            for cand in it.get("candidates", []):
                status = str(cand.get("status") or "")
                if status not in ("DEPLOYED", "REJECTED", "NOOP"):
                    continue
                exp = {
                    "task": f"self_iteration:{cand.get('type', 'patch')}",
                    "domain": "self_evolution",
                    "tool_used": "self_iteration",
                    "task_description": f"补丁 {cand.get('patch_id', '')} {status}",
                    "final_result": "成功" if status == "DEPLOYED" else "失败",
                    "duration": 0.0,
                    "ts": ts,
                    "source": "self_iteration_log",
                }
                r = self.add_experience(exp, source="self_iteration_log")
                if r.get("added"):
                    added += 1
        return added

    def collect(self) -> Dict[str, Any]:
        """从既有数据源收集经验并落盘。"""
        n_audit = self._collect_from_audit()
        n_iter = self._collect_from_iter_log()
        lib = self._load_library()
        exps = lib.get("experiences", [])
        succ = sum(1 for e in exps if e["final_result"] == "成功")
        fail = sum(1 for e in exps if e["final_result"] == "失败")
        return {
            "collected_from_audit": n_audit,
            "collected_from_iter_log": n_iter,
            "total": len(exps),
            "success": succ,
            "failed": fail,
            "library": str(self.experiences_file),
        }

    # ------------------------------------------------------------------
    # 注入编排器
    # ------------------------------------------------------------------
    def apply_to_orchestrator(self, limit: int = 50) -> Dict[str, Any]:
        """把经验库中 source 未标记 'orchestrator_applied' 的条目注入编排器。

        [AGI-REVIEW-P2-01 2026-09-27] 代际/谱系继承接线：
          - LINEAGE_ENABLED=False（默认）→ 与改动前完全一致：遍历全库（全局共享池）。
          - LINEAGE_ENABLED=True 且 LINEAGE_MODE="selective" → 改为「亲代 → 子代
            选择性继承」：先由 lineage.select_inherited() 按祖先谱系 + 成功过滤 +
            top_k 选出继承集，再按该顺序注入（不再全库漫灌），并把继承统计随返回值
            一并返回；任何异常回退为全库遍历，绝不阻断注入。
        """
        try:
            from backend.agents.subsystems import get_orchestrator
        except Exception as e:
            return {"applied": 0, "error": f"{type(e).__name__}: {e}"}

        lib = self._load_library()
        all_exps = lib.get("experiences", [])

        # ---- [AGI-REVIEW-P2-01] 选择性继承池（默认关闭，关闭时 pool=全库）----
        lineage_stats: Optional[Dict[str, Any]] = None
        pool = all_exps
        try:
            from backend.evolution import lineage as _lineage
            if _lineage.enabled() and _lineage.mode() == "selective":
                # P1-5（2026-10-17）试点域收口：仅对 HEREDITY_PILOT_DOMAINS 试点域经验
                # 做谱系选择性继承；试点域外经验维持原全局池注入（不改变域外行为）。
                _pd: List[str] = []
                try:
                    from backend.evolution.heredity import pilot_domains as _heredity_pd
                    _pd = [str(d) for d in (_heredity_pd() or []) if str(d)]
                except Exception:  # noqa: BLE001
                    _pd = []
                _pilot_exps = [e for e in all_exps
                               if (not _pd) or str(e.get("domain", "unknown")) in _pd]
                sel = _lineage.select_inherited(_pilot_exps)
                by_id = {str(e.get("exp_id")): e for e in all_exps}
                _sel_ids = {str(e.get("exp_id")) for e in sel.get("selected") or []}
                pool = ([by_id[i] for i in _sel_ids if i in by_id]
                        + [e for e in all_exps
                           if str(e.get("exp_id")) not in _sel_ids
                           and (not _pd or str(e.get("domain", "unknown")) not in _pd)])
                lineage_stats = dict(sel.get("stats") or {})
                lineage_stats["pilot_domains"] = _pd
                lineage_stats["pilot_pool_size"] = len(_pilot_exps)
        except Exception:  # noqa: BLE001
            lineage_stats = None
            pool = all_exps

        orch = get_orchestrator()
        applied = 0
        for exp in pool:
            if exp.get("source") == "orchestrator_applied":
                continue
            try:
                orch.inject_experience({
                    "task": exp.get("task", ""),
                    "domain": exp.get("domain", "unknown"),
                    "tool_used": exp.get("tool_used", "unknown"),
                    "task_description": exp.get("task_description", ""),
                    "success": exp["final_result"] == "成功",
                    "final_result": exp.get("final_result", "未知"),
                    "duration": exp.get("duration", 0),
                })
                exp["source"] = "orchestrator_applied"
                applied += 1
                if applied >= limit:
                    break
            except Exception:
                continue
        self._save_library(lib)
        out = {"applied": applied, "library": str(self.experiences_file)}
        if lineage_stats is not None:
            out["lineage"] = lineage_stats
        return out

    # ------------------------------------------------------------------
    # 统计
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        lib = self._load_library()
        exps = lib.get("experiences", [])
        by_domain: Dict[str, int] = {}
        by_result: Dict[str, int] = {}
        # [P0-5 2026-11-04] 熵演化元认知统计（旧条目自动补默认值后计入）
        by_regime: Dict[str, int] = {}
        by_decision: Dict[str, int] = {}
        meta_cov = {"total": len(exps), "with_sc_value": 0, "with_sc_outcome": 0,
                    "legacy_missing": 0}
        _sc_by_result: Dict[str, List[float]] = {}
        _out_by_result: Dict[str, List[float]] = {}
        for e in exps:
            by_domain[e.get("domain", "unknown")] = by_domain.get(e.get("domain", "unknown"), 0) + 1
            by_result[e.get("final_result", "未知")] = by_result.get(e.get("final_result", "未知"), 0) + 1
            n = self.normalize_record(e)
            by_regime[n["entropy_regime"]] = by_regime.get(n["entropy_regime"], 0) + 1
            by_decision[n["decision_source"]] = by_decision.get(n["decision_source"], 0) + 1
            if _norm_sc_value(e.get("sc_value")) > 0:
                meta_cov["with_sc_value"] += 1
            if _norm_sc_outcome(e.get("sc_outcome")) is not None:
                meta_cov["with_sc_outcome"] += 1
            if "entropy_regime" not in e or "decision_source" not in e:
                meta_cov["legacy_missing"] += 1
            res = str(e.get("final_result", "未知"))
            if n["sc_value"] > 0:
                _sc_by_result.setdefault(res, []).append(n["sc_value"])
            if n["sc_outcome"] is not None:
                _out_by_result.setdefault(res, []).append(n["sc_outcome"])
        recent = exps[-10:][::-1]
        return {
            "total": len(exps),
            "by_domain": by_domain,
            "by_result": by_result,
            "by_entropy_regime": by_regime,
            "by_decision_source": by_decision,
            "meta_coverage": meta_cov,
            # 元认知证据：各结果分组的平均决策熵 / 平均执行后熵（熵→结果相关性雏形）
            "sc_value_mean_by_result": {
                k: round(sum(v) / len(v), 4) for k, v in _sc_by_result.items() if v},
            "sc_outcome_mean_by_result": {
                k: round(sum(v) / len(v), 4) for k, v in _out_by_result.items() if v},
            "recent": [{"exp_id": e["exp_id"], "task": e["task"], "final_result": e["final_result"],
                        "ts": e["ts"]} for e in recent],
            "library": str(self.experiences_file),
        }

    # ------------------------------------------------------------------
    # 演示样本（headless 验证链路）
    # ------------------------------------------------------------------
    def demo(self, n: int = 8) -> Dict[str, Any]:
        samples = [
            {"task": "混沌系统仿真", "domain": "self_evolution", "tool_used": "evolution_engine",
             "task_description": "对洛伦兹系统进行数值仿真并分析稳定性", "final_result": "成功",
             "duration": 3.2, "sc_value": 0.82},
            {"task": "知识图谱检索", "domain": "memory", "tool_used": "knowledge_graph",
             "task_description": "检索与技能相关的实体节点", "final_result": "成功",
             "duration": 1.1, "sc_value": 0.0},
            {"task": "自我审计", "domain": "self_evolution", "tool_used": "audit_system",
             "task_description": "对演化结果执行风险审计", "final_result": "部分成功",
             "duration": 0.8, "sc_value": 0.55},
            {"task": "补丁部署", "domain": "self_evolution", "tool_used": "self_iteration",
             "task_description": "部署知识补丁到知识库", "final_result": "成功",
             "duration": 0.4, "sc_value": 0.0},
            {"task": "技能提炼", "domain": "self_evolution", "tool_used": "skill_extractor",
             "task_description": "从成功经验中提炼可复用技能", "final_result": "成功",
             "duration": 0.9, "sc_value": 0.0},
            {"task": "任务失败重试", "domain": "test", "tool_used": "code_exec",
             "task_description": "沙箱验证脚本运行失败", "final_result": "失败",
             "duration": 2.5, "sc_value": 0.0},
            {"task": "演化周期", "domain": "evolution_epoch", "tool_used": "evolution_engine",
             "task_description": "执行一轮演化训练周期", "final_result": "成功",
             "duration": 5.0, "sc_value": 0.77},
            {"task": "经验累积", "domain": "memory", "tool_used": "experience_memory",
             "task_description": "收集并持久化运行经验", "final_result": "成功",
             "duration": 0.2, "sc_value": 0.0},
        ]
        added = 0
        for s in samples[:n]:
            r = self.add_experience(s, source="demo")
            if r.get("added"):
                added += 1
        return {"demo_added": added, "stats": self.stats()}


# =============================================================================
# CLI
# =============================================================================

def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="experience_memory", description="IRE-AGI V8.0 经验记忆累积")
    parser.add_argument("--collect", action="store_true", help="从既有数据源收集经验")
    parser.add_argument("--add", metavar="JSON", help="手动注入一条经验（JSON 字符串）")
    parser.add_argument("--apply", action="store_true", help="注入编排器（inject_experience）")
    parser.add_argument("--stats", action="store_true", help="输出经验库统计")
    parser.add_argument("--demo", action="store_true", help="注入演示样本验证链路")
    args = parser.parse_args(argv)

    mem = ExperienceMemory()

    if args.add:
        try:
            exp = json.loads(args.add)
            r = mem.add_experience(exp, source="manual")
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        except Exception as e:
            print(json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
            return 1

    if args.collect:
        print(json.dumps(mem.collect(), ensure_ascii=False, indent=2))
        return 0

    if args.apply:
        print(json.dumps(mem.apply_to_orchestrator(), ensure_ascii=False, indent=2))
        return 0

    if args.demo:
        print(json.dumps(mem.demo(), ensure_ascii=False, indent=2))
        return 0

    print(json.dumps(mem.stats(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main())
