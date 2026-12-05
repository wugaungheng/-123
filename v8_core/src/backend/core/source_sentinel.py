# -*- coding: utf-8 -*-
"""source_sentinel.py —— 源码损坏/截断自愈哨兵（P3-GUARD · 2026-11-07）

背景（真实事故）
  2026-11-07 09:50，WGH「好奇心改进」把 backend/core/stage_autodiscover.py
  写成 1203 字节（18 行，仅剩文件头），文件被静默截断：
    - 无写前备份、无写后语法校验；
    - integrity_guard 已取消静态清单，只做"登记窗口内吸收 + 其余回滚"，
      对"登记后写坏"无体检能力，坏文件既没被告警也没被恢复；
    - 随后 WGH 审计仍记录「校验沉淀 success=true」。
  直到外部核查才发现。本哨兵补齐这一环：写坏了自动救回来。

职责单一
  定期（默认 30s）体检源码面，只判三件事，任一命中即认定"损坏"：
    1) 语法坏：compile() 失败；
    2) 体积骤减：基线 >=4KB 且 live < 基线 * 0.5（截断典型特征）；
    3) 空文件：live 为 0 字节且基线非空。
  命中后立即从基线覆盖恢复，并写审计（logs/source_sentinel.jsonl）。
  语法正常、体积正常的改动一律不干预（合法重构不受影响）。

恢复来源优先级
  1) immune/integrity_baseline/<rel>（守卫基线快照）
  2) 工程根 backup/ 下同名文件的最新副本
  3) 都找不到 -> 只告警，不臆造内容

用法
  python -m backend.core.source_sentinel --once
  python -m backend.core.source_sentinel --loop 30
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

__all__ = ["check_once", "restore_file", "main"]

_EXCLUDE_DIRS = {
    "backup", "backups", "temp", "logs", "output", "outputs", "archive",
    "data", "immune", ".git", ".venv", "venv", "venv_ft", "venv_train",
    "venv_stirrup", "node_modules", "dist", "build", "__pycache__",
    ".pytest_cache", "third_party", "sandbox", "sandbox_simulation",
    "source_watch", "workspace_sandbox", "uploads", "answers", "reports",
    "research", "runtime", "models", ".trash", "_trash", "artifacts",
    # 第三方 vendored 代码缓存（含 py2 语法文件，语法坏属正常，绝不干预）
    "code_hub", "third_party_src", "pydantic",
}

_MIN_BASE_BYTES = 4096
_SHRINK_RATIO = 0.5
_RESTORE_COOLDOWN_S = 120.0
# 无法恢复（基线/备份均损坏）时的告警冷却：1 小时一次，防历史坏文件刷爆审计
_ALERT_COOLDOWN_S = 3600.0

_STATE: Dict[str, float] = {}
_AUDIT_REL = os.path.join("logs", "source_sentinel.jsonl")


def project_root() -> str:
    return os.path.normpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def _audit(rec: Dict[str, Any], root: str) -> None:
    try:
        p = os.path.join(root, _AUDIT_REL)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _iter_sources(root: str) -> List[str]:
    out: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in _EXCLUDE_DIRS and not d.startswith(".")]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), root)
            out.append(rel.replace("\\", "/"))
    return out


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except Exception:  # noqa: BLE001
        return -1


def _compiles(path: str) -> Tuple[bool, str]:
    try:
        with open(path, "rb") as f:
            src = f.read()
        compile(src, path, "exec")
        return True, ""
    except SyntaxError as exc:
        return False, "syntax:%s:line%s" % (exc.msg or "SyntaxError", exc.lineno)
    except Exception as exc:  # noqa: BLE001
        return False, "compile_error:%s" % exc.__class__.__name__


def _baseline_path(root: str, rel: str) -> str:
    return os.path.join(root, "immune", "integrity_baseline",
                        rel.replace("/", os.sep))


def _newest_backup(root: str, rel: str) -> Optional[str]:
    name = os.path.basename(rel)
    best: Optional[Tuple[float, str]] = None
    bdir = os.path.join(root, "backup")
    if not os.path.isdir(bdir):
        return None
    for dirpath, _dirnames, filenames in os.walk(bdir):
        if name in filenames:
            p = os.path.join(dirpath, name)
            try:
                m = os.path.getmtime(p)
            except Exception:  # noqa: BLE001
                continue
            if best is None or m > best[0]:
                best = (m, p)
    return best[1] if best else None


def _atomic_copy(src: str, dst: str) -> None:
    data = open(src, "rb").read()
    d = os.path.dirname(dst)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".sentinel_", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dst)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:  # noqa: BLE001
                pass


def restore_file(root: str, rel: str, reason: str) -> Dict[str, Any]:
    now = time.time()
    if now - _STATE.get(rel, 0.0) < _RESTORE_COOLDOWN_S:
        return {"rel": rel, "action": "cooldown_skip", "reason": reason}
    cands: List[Tuple[str, str]] = []
    bp = _baseline_path(root, rel)
    if os.path.isfile(bp):
        cands.append(("baseline", bp))
    nb = _newest_backup(root, rel)
    if nb:
        cands.append(("backup", nb))
    for src_kind, src in cands:
        ok, _why = _compiles(src)
        if not ok:
            continue
        try:
            _atomic_copy(src, os.path.join(root, rel.replace("/", os.sep)))
        except Exception as exc:  # noqa: BLE001
            return {"rel": rel, "action": "restore_failed", "reason": reason,
                    "src": src_kind, "error": str(exc)[:160]}
        _STATE[rel] = now
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "rel": rel,
               "action": "restored", "src": src_kind, "reason": reason,
               "size_after": _size(os.path.join(root, rel.replace("/", os.sep)))}
        _audit(rec, root)
        return rec
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "rel": rel,
           "action": "alert_only", "reason": reason,
           "note": "无可用完好副本（基线/备份均缺失或同样损坏），未做任何覆盖"}
    _STATE[rel] = now + (_ALERT_COOLDOWN_S - _RESTORE_COOLDOWN_S)
    _audit(rec, root)
    return rec


def check_once(root: Optional[str] = None, limit: int = 0) -> Dict[str, Any]:
    root = root or project_root()
    rels = _iter_sources(root)
    if limit:
        rels = rels[:limit]
    checked = 0
    skipped_no_base = 0
    damaged: List[Dict[str, Any]] = []
    actions: List[Dict[str, Any]] = []
    for rel in rels:
        live = os.path.join(root, rel.replace("/", os.sep))
        base = _baseline_path(root, rel)
        if not os.path.isfile(base):
            skipped_no_base += 1
            continue
        checked += 1
        sz_live = _size(live)
        sz_base = _size(base)
        reason = ""
        if sz_live == 0 and sz_base > 0:
            reason = "empty_file"
        elif (sz_base >= _MIN_BASE_BYTES and sz_live > 0
              and sz_live < sz_base * _SHRINK_RATIO):
            reason = "shrunk:%dB->%dB(%.0f%%)" % (
                sz_base, sz_live, 100.0 * sz_live / max(sz_base, 1))
        else:
            ok, why = _compiles(live)
            if not ok:
                reason = why
        if reason:
            damaged.append({"rel": rel, "reason": reason})
            actions.append(restore_file(root, rel, reason))
    return {"root": root, "scanned": len(rels), "checked": checked,
            "no_baseline": skipped_no_base, "damaged": damaged,
            "actions": actions, "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}


def _loop(interval: float, quiet: bool = False) -> None:
    root = project_root()
    while True:
        try:
            r = check_once(root)
            if r["damaged"] or not quiet:
                print(json.dumps({"ts": r["ts"], "checked": r["checked"],
                                  "damaged": r["damaged"],
                                  "actions": r["actions"]}, ensure_ascii=False),
                      flush=True)
        except Exception as exc:  # noqa: BLE001
            print("sentinel_error: %s" % exc, flush=True)
        time.sleep(max(5.0, float(interval)))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="源码损坏/截断自愈哨兵")
    ap.add_argument("--once", action="store_true", help="体检一轮后退出")
    ap.add_argument("--loop", type=float, default=0.0, help="常驻体检间隔秒数")
    ap.add_argument("--limit", type=int, default=0, help="只体检前 N 个文件")
    ap.add_argument("--quiet", action="store_true", help="无损坏时不输出")
    a = ap.parse_args(argv)
    if a.loop > 0:
        _loop(a.loop, quiet=a.quiet)
        return 0
    r = check_once(limit=a.limit)
    print(json.dumps(r, ensure_ascii=False, indent=2))
    return 0 if not r["damaged"] else 1


if __name__ == "__main__":
    sys.exit(main())
