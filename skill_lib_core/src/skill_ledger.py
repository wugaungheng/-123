# -*- coding: utf-8 -*-
"""技能使用-成功账本（P5.7-A：统一账本，用于改善技能召回 hit@1 排序）。

背景
----
技能召回当前只依赖 ``skill_matcher.match_skills`` 的文本相似度打分：真实请求
评测中 66% 的 top1 置信度低于 0.30，说明"召回宽度够、但排序不可信"。文本相似
度无法区分「两个技能都字面相关，但历史上只有一个是真能解决问题」——这正是
hit@1 的主要缺口。

本账本记录「技能被注入 → 本轮最终成败」的真实反馈，为排序提供一层经验加分：
- 高成功率技能：小幅加分，同分/近分时优先排前；
- 反复失败（含软拒绝）技能：小幅减分，让位给更可能奏效的候选。

设计约束（重要）
----------------
1. **只做重排，不做召回**：加分在 ``min_score`` 闸门之后应用，绝不会把低于
   闸门的技能拉进 prompt（不改变"非误触发"语义）。
2. **加分幅度受控**：``SKILL_LEDGER_BONUS_MAX`` 默认 0.10，远小于闸门 0.25；
   冷启动样本少时证据权重压到接近 0，不干扰既有排序。
3. **可回滚**：``config.SKILL_LEDGER_ENABLED = False`` 时 ``bonus()`` 恒返回
   0.0，排序与未接入前逐位等价。
4. **只记真实信号**：成功/失败均来自工具日志与回复软拒绝判定，未验证不记账。

账本文件：``memory/evolution/skill_ledger.json``（原子写，防半截文件）。
"""

from __future__ import annotations

import json

import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable

import logging
__all__ = ["ledger_path", "load", "save", "record_use", "record_outcome", "success_rate", "enabled", "bonus", "apply_bonus", "stats"]

logger = logging.getLogger("cognitive.skill_ledger")

_LEDGER_REL = "memory/evolution/skill_ledger.json"
_MAX_SKILLS = 2000          # 账本条目上限，超出按最近使用淘汰
_LOCK = threading.RLock()
_CACHE: dict[str, Any] | None = None


def _project_root() -> Path:
    # backend/core/skill_ledger.py -> 项目根
    return Path(__file__).resolve().parents[2]


def ledger_path(root: Path | None = None) -> Path:
    return (root or _project_root()) / _LEDGER_REL


def _empty() -> dict[str, Any]:
    return {"version": 1, "updated_at": "", "skills": {}}


def load(force: bool = False) -> dict[str, Any]:
    """读取账本（带进程内缓存）。文件缺失/损坏时返回空账本，不抛异常。"""
    global _CACHE
    with _LOCK:
        if _CACHE is not None and not force:
            return _CACHE
        data = _empty()
        p = ledger_path()
        try:
            if p.is_file():
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("skills"), dict):
                    data["skills"] = {
                        str(k): v for k, v in raw["skills"].items()
                        if isinstance(v, dict)
                    }
                    data["updated_at"] = str(raw.get("updated_at") or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能账本读取失败，按空账本继续: %s", exc)
            data = _empty()
        _CACHE = data
        return data


def save(state: dict[str, Any] | None = None) -> bool:
    """原子写账本（tmp + os.replace），失败只告警不抛。"""
    global _CACHE
    with _LOCK:
        state = state if state is not None else load()
        state["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        # 淘汰：条目过多时保留最近使用的前 _MAX_SKILLS 个
        skills = state.get("skills") or {}
        if len(skills) > _MAX_SKILLS:
            kept = sorted(
                skills.items(),
                key=lambda kv: str(kv[1].get("last_ts") or ""),
                reverse=True,
            )[:_MAX_SKILLS]
            state["skills"] = dict(kept)
        p = ledger_path()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".skill_ledger_",
                                       suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, p)
            _CACHE = state
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("技能账本写入失败: %s", exc)
            return False


def _rec(state: dict[str, Any], name: str) -> dict[str, Any]:
    skills = state.setdefault("skills", {})
    rec = skills.get(name)
    if not isinstance(rec, dict):
        rec = {"used": 0, "success": 0, "fail": 0, "soft_fail": 0,
               "last_ts": "", "streak": 0, "notes": []}
        skills[name] = rec
    for k in ("used", "success", "fail", "soft_fail", "streak"):
        try:
            rec[k] = int(rec.get(k) or 0)
        except Exception:  # noqa: BLE001
            rec[k] = 0
    if not isinstance(rec.get("notes"), list):
        rec["notes"] = []
    return rec


def record_use(names: Iterable[str], *, save_now: bool = True) -> dict[str, Any]:
    """技能被注入 prompt 时调用：used += 1（成败由 record_outcome 回写）。"""
    names = [str(n) for n in (names or []) if str(n).strip()]
    if not names:
        return load()
    with _LOCK:
        state = load()
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for n in names:
            rec = _rec(state, n)
            rec["used"] += 1
            rec["last_ts"] = ts
        if save_now:
            save(state)
    return state


def record_outcome(names: Iterable[str], ok: bool, note: str = "",
                   *, soft: bool = False) -> dict[str, Any]:
    """回写本轮结果：ok=True → success；ok=False → fail/soft_fail。"""
    names = [str(n) for n in (names or []) if str(n).strip()]
    if not names:
        return load()
    with _LOCK:
        state = load()
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        for n in names:
            rec = _rec(state, n)
            if ok:
                rec["success"] += 1
                rec["streak"] = rec["streak"] + 1 if rec["streak"] >= 0 else 1
            else:
                if soft:
                    rec["soft_fail"] += 1
                else:
                    rec["fail"] += 1
                rec["streak"] = rec["streak"] - 1 if rec["streak"] <= 0 else -1
            rec["last_ts"] = ts
            if note:
                notes = rec["notes"]
                notes.append({"ts": ts, "ok": bool(ok), "soft": bool(soft),
                              "note": str(note)[:120]})
                del notes[:-20]   # 只留最近 20 条
        save(state)
    return state


def success_rate(rec: dict[str, Any]) -> tuple[float, float]:
    """返回 (平滑成功率 p, 证据权重 w)；软失败按半分计入分母。"""
    s = int(rec.get("success") or 0)
    f = int(rec.get("fail") or 0)
    sf = int(rec.get("soft_fail") or 0)
    used = max(int(rec.get("used") or 0), s + f + sf)
    p = (s + 1.0) / (s + f + sf * 0.5 + 2.0)     # Laplace 平滑
    w = used / (used + 5.0)                       # 样本越多越可信
    return p, w


def _bonus_max() -> float:
    try:
        from backend import config  # 延迟导入，避免循环依赖
        return float(getattr(config, "SKILL_LEDGER_BONUS_MAX", 0.10))
    except Exception:  # noqa: BLE001
        return 0.10


def enabled() -> bool:
    try:
        from backend import config
        return bool(getattr(config, "SKILL_LEDGER_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def bonus(name: str) -> float:
    """技能经验加分量：正=历史更可靠，负=历史更易失败；范围 ±BONUS_MAX。"""
    if not enabled() or not name:
        return 0.0
    rec = (load().get("skills") or {}).get(str(name))
    if not isinstance(rec, dict):
        return 0.0
    p, w = success_rate(rec)
    raw = (p - 0.5) * 2.0 * w          # ∈ [-1, 1]，冷启动趋 0
    return round(raw * _bonus_max(), 4)


def apply_bonus(scored: list[tuple[Any, float]],
                name_of=None) -> list[tuple[Any, float]]:
    """对已通过 min_score 的候选做经验重排（不增不减候选集合）。

    Args:
        scored: [(skill, score), ...]
        name_of: skill -> 名称 的取法，默认兼容对象属性与 dict。
    """
    if not scored:
        return scored
    if not enabled():
        return scored
    if name_of is None:
        def name_of(sk: Any) -> str:  # noqa: ANN001
            if isinstance(sk, dict):
                return str(sk.get("name") or "")
            return str(getattr(sk, "name", "") or "")
    out: list[tuple[Any, float, float]] = []
    for sk, sc in scored:
        try:
            b = bonus(name_of(sk))
        except Exception:  # noqa: BLE001
            b = 0.0
        out.append((sk, sc, b))
    out.sort(key=lambda x: (x[1] + x[2], x[1]), reverse=True)
    if any(abs(b) > 1e-9 for _, _, b in out):
        logger.info("技能账本重排: %s",
                    [(name_of(s), round(sc, 3), b) for s, sc, b in out[:5]])
    return [(sk, round(min(1.0, sc + b), 4)) for sk, sc, b in out]


def stats() -> dict[str, Any]:
    """账本概览（供评测/自检使用）。"""
    state = load(force=True)
    skills = state.get("skills") or {}
    used = sum(int(v.get("used") or 0) for v in skills.values())
    succ = sum(int(v.get("success") or 0) for v in skills.values())
    fail = sum(int(v.get("fail") or 0) for v in skills.values())
    soft = sum(int(v.get("soft_fail") or 0) for v in skills.values())
    return {"skills": len(skills), "used": used, "success": succ,
            "fail": fail, "soft_fail": soft,
            "hit_rate": round(succ / used, 4) if used else 0.0,
            "updated_at": state.get("updated_at", "")}
