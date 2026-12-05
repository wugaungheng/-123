# -*- coding: utf-8 -*-
"""S_c（第 5 层意识熵）**只读**快照 provider —— 供理论侧（武光衡信息内核）单向取数。

P3-⑫（2026-10-07）新增。设计红线（强制闭环检测）：
  1) **只读**：本模块不 import backend.core.entropy / backend.evolution.engine，
     不打开任何写句柄，不写 sc_live.jsonl / sc_history / law_scores / ρ_prior /
     evolution_state.json；仅 open(..., "r")。
  2) **保活过滤**：entropy.keepalive（保活重发、carried=true）不是真实认知回合
     样本，必须排除；否则会把「保活复读」误当新样本（历史自喂闭环的成因之一）。
  3) **指纹回执**：每次取数同时返回源文件指纹（size / mtime_ns / 末行 sha1），
     供调用方做「注入前后字节级不变」的反向写入校验（见
     wuguangheng_cycle.couple_sc_snapshot 的 reverse_write_violation）。
  4) **零副作用**：不联网、不调用付费 API、不修改任何文件。

来源口径：backend/config.py::SC_LIVE_LOG（默认 memory/evolution/sc_live.jsonl），
由 backend/core/entropy.py 写入；本模块对其**只读**。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Dict, List, Optional
__all__ = ["source_path", "is_real_sample", "fingerprint", "latest_snapshot", "series", "closure_manifest"]

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 已知非真实样本来源（保活/回灌），按子串匹配 source 字段
_NON_SAMPLE_SOURCES = ("entropy.keepalive", "keepalive", "cold_start")


def source_path() -> str:
    """sc_live 源文件绝对路径（只读目标）。"""
    rel = "memory/evolution/sc_live.jsonl"
    try:
        from backend import config as _cfg
        rel = str(getattr(_cfg, "SC_LIVE_LOG", rel) or rel)
    except Exception:  # noqa: BLE001
        pass
    return rel if os.path.isabs(rel) else os.path.join(_PROJECT_ROOT, rel)


def _tail_records(path: str, scan_lines: int = 400) -> List[Dict[str, Any]]:
    """只读方式读取文件尾部若干行并解析 JSON（放弃无法解析的行）。"""
    try:
        with open(path, "rb") as f:          # 只读
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, 512 * 1024)
            f.seek(size - block)
            data = f.read(block).decode("utf-8", errors="ignore")
        lines = [ln for ln in data.splitlines() if ln.strip()]
        out: List[Dict[str, Any]] = []
        for ln in lines[-int(scan_lines):]:
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    out.append(obj)
            except Exception:  # noqa: BLE001
                continue
        return out
    except Exception:  # noqa: BLE001
        return []


def is_real_sample(rec: Dict[str, Any]) -> bool:
    """真实认知回合样本判定：排除保活/回灌（carried=true 或 source 命中非样本源）。"""
    if not isinstance(rec, dict):
        return False
    if rec.get("carried") is True:
        return False
    src = str(rec.get("source", "") or "").lower()
    return not any(tag in src for tag in _NON_SAMPLE_SOURCES)


def fingerprint() -> Dict[str, Any]:
    """源文件指纹（只读）；mtime_ns 缺失时回退 mtime。"""
    path = source_path()
    fp: Dict[str, Any] = {"path": path, "exists": os.path.exists(path)}
    try:
        st = os.stat(path)
        fp["size"] = int(st.st_size)
        fp["mtime_ns"] = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        with open(path, "rb") as f:          # 只读
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, 8192)
            f.seek(size - block)
            tail = f.read(block).decode("utf-8", errors="ignore")
        last = [ln for ln in tail.splitlines() if ln.strip()]
        fp["last_line_sha1"] = hashlib.sha1(last[-1].encode("utf-8")).hexdigest() if last else None
    except Exception as exc:  # noqa: BLE001
        fp["error"] = repr(exc)
    return fp


def _parse_snap_time(rec: Dict[str, Any]) -> Optional[float]:
    """解析样本时间（支持 ISO 字符串与 epoch 秒），返回 epoch 秒；无法解析返回 None。"""
    import datetime
    t = rec.get("time")
    if t is None:
        ts = rec.get("ts")
        if isinstance(ts, (int, float)):
            return float(ts)
        return None
    if isinstance(t, (int, float)):
        return float(t)
    s = str(t).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(s, fmt).timestamp()
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:  # noqa: BLE001
        return None


def _snapshot_ttl_seconds() -> float:
    """S_c 快照 TTL（秒）：backend/config.py::SC_SNAPSHOT_TTL_SECONDS，默认 3600。"""
    try:
        from backend import config as _cfg
        return float(getattr(_cfg, "SC_SNAPSHOT_TTL_SECONDS", 3600))
    except Exception:  # noqa: BLE001
        return 3600.0


def latest_snapshot(include_keepalive: bool = False) -> Optional[Dict[str, Any]]:
    """最近一条 S_c 样本（默认**排除**保活/回灌），附源文件指纹与样本序号。

    [20261018 空循环优化] 新增快照新鲜度字段：fresh / age_s / ttl / stale。
    引用方（wuguangheng_cycle.couple_sc_snapshot）据此校验年龄，超 TTL 拒绝
    用快照做调制，避免"超龄快照仍被当新鲜样本消费"的空循环耦合。

    返回 None 表示文件不存在或全部为保活/回灌样本。
    """
    path = source_path()
    recs = _tail_records(path)
    if not recs:
        return None
    picked = None
    for rec in reversed(recs):
        if include_keepalive or is_real_sample(rec):
            picked = rec
            break
    if picked is None:
        return None
    comp = picked.get("components") if isinstance(picked.get("components"), dict) else {}
    # ---- [20261018 空循环优化] 快照新鲜度门禁：年龄计算 + fresh/stale 标记 ----
    ttl = _snapshot_ttl_seconds()
    t0 = _parse_snap_time(picked)
    age_s = (time.time() - t0) if t0 is not None else None
    fresh = (age_s is not None) and (age_s <= ttl)
    return {
        "sc": picked.get("sc"),
        "time": picked.get("time"),
        "state": picked.get("state"),
        "regime": picked.get("regime"),
        "components": {"D_c": comp.get("D_c"), "O_c": comp.get("O_c"),
                       "C_c": comp.get("C_c"), "R_c": comp.get("R_c")},
        "source": picked.get("source"),
        "carried": bool(picked.get("carried", False)),
        "scale_tag": picked.get("scale_tag"),
        "raw_keys": sorted(list(picked.keys()))[:40],
        "read_only": True,
        "keepalive_filtered": not include_keepalive,
        "tail_scanned": len(recs),
        # [20261018 空循环优化] 快照新鲜度门禁字段
        "fresh": fresh,
        "stale": not fresh,
        "age_s": age_s,
        "ttl": ttl,
        "source_fingerprint": fingerprint(),
    }


def series(limit: int = 32, include_keepalive: bool = False) -> Dict[str, Any]:
    """尾部最近 limit 条**真实样本**的 S_c 序列（只读；供消融/差分对照）。"""
    recs = _tail_records(source_path())
    vals: List[Dict[str, Any]] = []
    for rec in recs:
        if include_keepalive or is_real_sample(rec):
            vals.append({"time": rec.get("time"), "sc": rec.get("sc"),
                         "source": rec.get("source"), "ts": rec.get("ts")})
    vals = vals[-int(limit):]
    return {
        "count": len(vals),
        "samples": vals,
        "sc_values": [v.get("sc") for v in vals],
        "read_only": True,
        "keepalive_filtered": not include_keepalive,
        "source_fingerprint": fingerprint(),
    }


def closure_manifest() -> Dict[str, Any]:
    """闭环检测清单（静态可核对）：本模块允许/禁止的读写面。"""
    return {
        "module": "backend.theory.sc_snapshot_provider",
        "access_mode": "read_only",
        "imports_forbidden": ["backend.core.entropy", "backend.evolution.engine"],
        "write_targets_forbidden": ["memory/evolution/sc_live.jsonl",
                                    "memory/evolution/sc_history.jsonl",
                                    "memory/evolution/law_scores.json",
                                    "memory/evolution/evolution_state.json",
                                    "memory/consciousness/*"],
        "write_targets_allowed": [],
        "purpose": "为理论侧提供 S_c 外部观测量（单向输入），不产生任何回写",
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="S_c 只读快照 provider")
    ap.add_argument("--action", default="latest", choices=["latest", "series", "fingerprint", "manifest"])
    ap.add_argument("--limit", type=int, default=16)
    args = ap.parse_args()
    if args.action == "latest":
        out = latest_snapshot()
    elif args.action == "series":
        out = series(limit=args.limit)
    elif args.action == "fingerprint":
        out = fingerprint()
    else:
        out = closure_manifest()
    print(json.dumps(out, ensure_ascii=False, indent=2))
