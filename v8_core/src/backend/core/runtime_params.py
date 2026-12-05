# -*- coding: utf-8 -*-
"""运行时参数总线（熵 → 参数的真实落点，不是展示层编造）。

背景 / 为什么需要这个文件
------------------------------------------------
三熵 (tri_entropy) 早就算出了 mode / dominant / bias，但下游各模块取值仍直接读
config 常量：熵算得再准，也没有一个"可写、可回读、可追溯"的参数落点，于是
"熵驱动"只停留在日志里，看上去像玩具。

本模块提供唯一落点：
    优先级：环境变量 > runtime_params.json > config 常量 > 模块默认

任何熵驱动的参数调整都必须经 set_many() 写入，并落一条 trace：
    {ts, name, before, after, why, evidence, node}
从而做到"调了哪个参数、从多少调到多少、依据是什么"可回放、可核对。

回滚口径
------------------------------------------------
1) 删掉 memory/evolution/runtime_params.json 即回到 config 原值；
2) 单项回滚：set_many 传 after=原 before；
3) 全局关闭：V8_RUNTIME_PARAMS_ENABLED=False，get() 只读 config，不读 json。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
__all__ = ["get", "get_int", "get_float", "source_of", "set_many", "trace", "snapshot"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PARAM_FILE = PROJECT_ROOT / "memory" / "evolution" / "runtime_params.json"
TRACE_FILE = PROJECT_ROOT / "memory" / "evolution" / "runtime_param_trace.jsonl"

_CACHE: Dict[str, Any] = {"mtime": None, "data": {}}

# [FIX-20261108] 文件级元数据键：updated_at 记录最后一次真实落盘时间。
# 早先 set_many 只写参数项、从不维护该字段（值长期停在首次写入时刻），
# 且 _load() 会把它当成一个普通参数项返回（snapshot 里出现伪参数）。
# 现约定：_load() 一律剔除元数据键；set_many 在真正有 applied 时刷新它。
_META_KEYS = ("updated_at",)


def _cfg(name: str, default: Any = None) -> Any:
    try:
        from backend import config as _config  # noqa: WPS433
    except Exception:
        return default
    v = getattr(_config, name, None)
    return default if v is None else v


def _enabled() -> bool:
    env = os.getenv("V8_RUNTIME_PARAMS_ENABLED")
    if env is not None and env != "":
        return str(env).strip().lower() not in ("0", "false", "off", "no", "")
    return bool(_cfg("V8_RUNTIME_PARAMS_ENABLED", True))


def _load() -> Dict[str, Any]:
    if not _enabled():
        return {}
    try:
        st = PARAM_FILE.stat()
    except Exception:
        return {}
    if _CACHE.get("mtime") == st.st_mtime:
        return _CACHE.get("data") or {}
    try:
        data = json.loads(PARAM_FILE.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            data = {}
        for _k in _META_KEYS:
            data.pop(_k, None)
    except Exception:
        data = {}
    _CACHE["mtime"] = st.st_mtime
    _CACHE["data"] = data
    return data


def get(name: str, default: Any = None) -> Any:
    """按 环境变量 > runtime json > config > default 取值。"""
    env = os.getenv(name)
    if env is not None and env != "":
        return env
    data = _load()
    if name in data:
        item = data[name]
        if isinstance(item, dict) and "after" in item:
            return item["after"]
        return item
    return _cfg(name, default)


def get_int(name: str, default: int) -> int:
    try:
        return int(float(get(name, default)))
    except (TypeError, ValueError):
        return int(default)


def get_float(name: str, default: float) -> float:
    try:
        return float(get(name, default))
    except (TypeError, ValueError):
        return float(default)


def source_of(name: str) -> str:
    """该参数当前值的真实来源，用于思维链解释"这个数从哪来"。"""
    if os.getenv(name):
        return "env"
    if name in _load():
        return "runtime_tuned"
    if _cfg(name, None) is not None:
        return "config"
    return "default"


def set_many(items: Iterable[Dict[str, Any]], *, reason: str = "",
             node: str = "", evidence: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """批量写入运行时参数并留痕。items=[{name, after, why, before(可选)}]。

    返回每条的真实落库结果（含 before/after/applied 判定），调用方直接拿去渲染，
    不要在渲染层二次编造。
    """
    out: List[Dict[str, Any]] = []
    items = [i for i in (items or []) if isinstance(i, dict) and i.get("name")]
    if not items:
        return out
    data = _load() if _enabled() else {}
    for it in items:
        name = str(it.get("name"))
        before = it.get("before")
        if before is None:
            # [FIX-20261108] before 取"当前生效值"（runtime json > config > 默认），
            # 原来只取 _cfg(config 常量)，导致：① 同一值重复写入也被判 applied=True；
            # ② trace 里 before 显示的是 config 常量而非上一版真实值，
            # 复盘时看不出参数是从哪一档调过来的。
            before = get(name, _cfg(name, None))
        after = it.get("after")
        if after is None:
            continue
        try:
            if isinstance(before, (int, float)) and isinstance(after, (int, float)):
                changed = abs(float(after) - float(before)) > 1e-9
            else:
                changed = str(after) != str(before)
        except Exception:
            changed = True
        rec = {"ts": round(time.time(), 3),
               "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "node": node, "name": name,
               "before": before, "after": after,
               "why": str(it.get("why") or reason or ""),
               "evidence": evidence or {},
               "applied": bool(changed and _enabled())}
        if rec["applied"]:
            data[name] = {"after": after, "before": before,
                          "why": rec["why"], "iso": rec["iso"], "node": node}
        out.append(rec)
        _append_trace(rec)
    if _enabled():
        try:
            # [FIX-20261108] updated_at 维护：
            #   有 applied → 刷新为本次落盘时刻（真实变更才动时间戳）；
            #   无 applied（全部被拒/无变化）→ 沿用文件原值，绝不因回写而丢时间戳。
            if any(r.get("applied") for r in out):
                data["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            else:
                _prev_upd = None
                try:
                    _prev = json.loads(PARAM_FILE.read_text(encoding="utf-8")) or {}
                    if isinstance(_prev, dict):
                        _prev_upd = _prev.get("updated_at")
                except Exception:
                    _prev_upd = None
                data["updated_at"] = _prev_upd or time.strftime("%Y-%m-%dT%H:%M:%S")
            PARAM_FILE.parent.mkdir(parents=True, exist_ok=True)
            PARAM_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            _CACHE["mtime"] = None
        except Exception:
            pass
    return out


def _append_trace(rec: Dict[str, Any]) -> None:
    try:
        TRACE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with TRACE_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def trace(limit: int = 20) -> List[Dict[str, Any]]:
    try:
        lines = TRACE_FILE.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for ln in lines[-max(1, limit):]:
        try:
            out.append(json.loads(ln))
        except Exception:
            continue
    return out


def snapshot() -> Dict[str, Any]:
    """当前所有被熵改过的参数（含 before/after/why），供思维链整体呈现。"""
    data = _load() if _enabled() else {}
    # [FIX-20261108] 独立暴露 updated_at：它不再是参数项，但仍需可见
    upd = None
    try:
        _raw = json.loads(PARAM_FILE.read_text(encoding="utf-8")) or {}
        if isinstance(_raw, dict):
            upd = _raw.get("updated_at")
    except Exception:
        upd = None
    return {"enabled": _enabled(), "file": str(PARAM_FILE), "n": len(data),
            "updated_at": upd, "items": data}
