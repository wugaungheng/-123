# -*- coding: utf-8 -*-
"""P2-3 关系挖掘编排入口（2026-11-06 重写）

为什么重写
----------
2026-11-06 11:26:59 V8 自主"自我升级"写入本模块时，file_write 的 content 携带的是
字面 `\\n` 转义文本，落盘后整个文件只有 1 行 → ast.parse 直接
`unexpected character after line continuation character`，模块不可导入；
同时 DB_PATH 指向不存在的 `data/memory.db`，且重复实现了 relation_miner 已有能力。

本版不复刻算法，只做既有通道的编排入口：

- 库：`memory/knowledge_graph.db`（由项目根动态推导，不硬编码用户路径）
- 算法：`backend.memory.relation_miner.mine_all`（零新依赖、零名单、幂等）
- 默认 **dry_run**：只统计将新增多少条边，不提交；`--apply` 才真正写库
- 不新建 `skill_graph` 表：图谱边落在既有 `relations` 表，
  避免与 entities/relations 外键约束、增量补链预算（memory_evolution）打架

用法
----
    python -m backend.memory.relation_mining              # dry-run 统计
    python -m backend.memory.relation_mining --apply      # 真实写库
    python -m backend.memory.relation_mining --json       # 机器可读
    python -m backend.memory.relation_mining --db PATH    # 指定库
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, Optional

# 允许 `python backend/memory/relation_mining.py` 与 `python -m ...` 两种入口
_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def project_root() -> Path:
    return _ROOT


def default_db_path() -> Path:
    return _ROOT / "memory" / "knowledge_graph.db"


def _preflight(db: Path) -> Dict[str, Any]:
    """开跑前的硬前置：库在不在、表在不在、有多少可挖数据。"""
    out: Dict[str, Any] = {"db": str(db), "ok": False}
    if not db.exists():
        out["error"] = f"数据库不存在: {db}"
        return out
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except sqlite3.Error as exc:  # noqa: BLE001
        out["error"] = f"数据库打不开: {exc}"
        return out
    try:
        tabs = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        out["tables_ok"] = {"entities": "entities" in tabs,
                            "relations": "relations" in tabs,
                            "memory_entries": "memory_entries" in tabs}
        if "relations" not in tabs or "entities" not in tabs:
            out["error"] = "缺少 entities/relations 表，拒绝运行（图谱库不匹配）"
            return out
        out["entities"] = con.execute(
            "SELECT COUNT(*) FROM entities").fetchone()[0]
        out["relations"] = con.execute(
            "SELECT COUNT(*) FROM relations").fetchone()[0]
        if "memory_entries" in tabs:
            out["memory_entries"] = con.execute(
                "SELECT COUNT(*) FROM memory_entries").fetchone()[0]
        out["ok"] = True
    finally:
        con.close()
    return out


def _p2_3_state() -> Dict[str, Any]:
    """读 relation_miner 的开关状态（只读，不改配置）。"""
    try:
        from backend.memory import relation_miner as rm
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "error": f"{exc.__class__.__name__}: {exc}"[:200]}
    state: Dict[str, Any] = {"available": True}
    try:
        state["p2_3_enabled"] = bool(rm.p2_3_enabled())
    except Exception as exc:  # noqa: BLE001
        state["p2_3_enabled"] = None
        state["p2_3_error"] = str(exc)[:200]
    try:
        state["derived_enabled"] = bool(rm.p2_3_derived_enabled())
    except Exception:  # noqa: BLE001
        state["derived_enabled"] = None
    return state


def run(apply: bool = False, db: Optional[Path] = None,
        **channels: Any) -> Dict[str, Any]:
    """跑一轮关系挖掘编排。

    apply=False（默认）为 dry-run：所有写入后统一 rollback，不改变库内容。
    """
    db = Path(db) if db else default_db_path()
    result: Dict[str, Any] = {"apply": bool(apply), "preflight": _preflight(db)}
    if not result["preflight"].get("ok"):
        result["ok"] = False
        return result

    result["relation_miner"] = _p2_3_state()
    if not result["relation_miner"].get("available"):
        result["ok"] = False
        result["error"] = "relation_miner 不可导入，拒绝自行实现挖掘逻辑"
        return result

    from backend.memory import relation_miner as rm

    con = sqlite3.connect(str(db))
    try:
        stats = rm.mine_all(con, dry_run=not apply, **channels)
    finally:
        if not apply:
            try:
                con.rollback()
            except sqlite3.Error:
                pass
        con.close()

    result["stats"] = stats
    result["ok"] = True
    if not apply:
        result["note"] = "dry-run：未落盘。加 --apply 才真正写入 relations 表。"
    if stats.get("skipped"):
        result["ok"] = False
        result["error"] = f"通道未启用: {stats['skipped']}（config.MEMORY_P2_3_ENABLED）"
    return result


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="P2-3 关系挖掘编排入口（默认 dry-run）")
    ap.add_argument("--apply", action="store_true", help="真实写库（默认 dry-run）")
    ap.add_argument("--db", default=None, help="指定 knowledge_graph.db 路径")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--no-similar", action="store_true", help="跳过向量近邻通道")
    ap.add_argument("--no-derived", action="store_true", help="跳过派生通道")
    args = ap.parse_args(argv)

    res = run(apply=args.apply,
              db=Path(args.db) if args.db else None,
              similar=not args.no_similar,
              derived=not args.no_derived)

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
    else:
        pre = res.get("preflight", {})
        print(f"[前置] 库={pre.get('db')}")
        if pre.get("ok"):
            print(f"[前置] entities={pre.get('entities')} relations={pre.get('relations')} "
                  f"memory_entries={pre.get('memory_entries', 'n/a')}")
        else:
            print(f"[前置] 失败: {pre.get('error')}")
        rm_state = res.get("relation_miner", {})
        print(f"[开关] relation_miner={rm_state.get('available')} "
              f"P2_3={rm_state.get('p2_3_enabled')} derived={rm_state.get('derived_enabled')}")
        stats = res.get("stats") or {}
        if stats:
            print(f"[结果] co_occurs={stats.get('co_occurs')} similar_to={stats.get('similar_to')} "
                  f"same_source={stats.get('same_source')} in_domain={stats.get('in_domain')} "
                  f"derived_from={stats.get('derived_from')} total={stats.get('total')}")
            print(f"[边数] {stats.get('relations_before')} -> {stats.get('relations_after')}")
        if res.get("error"):
            print(f"[错误] {res['error']}")
        if res.get("note"):
            print(f"[提示] {res['note']}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
