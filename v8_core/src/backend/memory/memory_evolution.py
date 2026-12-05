# -*- coding: utf-8 -*-
"""P4-b 空闲期记忆演化引擎（2026-09-26）。

定位
----
把"用户空闲时让记忆自己演化"从机制底座（P4-a）变成**可开关的调度骨架**：

    既有 MemoryMaintainer 线程（周期 3600s，跑 kg.maintain()）
      └─ 每轮末尾追加一次 memory_evolution.tick()      ← P4-b 唯一挂载点
           ├─ 空闲判定：阈值 config.MEMORY_P4_IDLE_SECONDS（默认 1800，挂在关闸门下）
           ├─ 子任务① 合并：复用 kg._dedupe_close_entries() / kg._archive_stale()
           ├─ 子任务② 补链：给 relation_miner 补周期调用点，全局预算
           │              config.MEMORY_P4_LINK_MAX_PER_RUN（默认 200 条/轮）
           └─ 子任务③ 主题提炼：只读关联聚类 + 审计行（不建实体、不加边、不落文件）

红线（与 P4-a 一脉相承）
------------------------
1. **默认全关 = 原行为**：MEMORY_P4_ENABLED=False 时 tick() 在第一个判断即返回，
   不读活跃度文件、不开关联数据库、不写日志行、不落任何文件；三项子任务各自
   还有独立开关，可单项灰度。
2. **零新依赖**：只用标准库 + 既有 relation_miner / knowledge_graph 能力，
   不新增第三方包、不新增配置开关（P4 开关总数仍为 11）。
3. **不做 LLM 外呼**：MEMORY_P4_LLM_ENABLED 仅为后续阶段预留；本模块任何路径
   都不调用模型、不联网。该开关为 True 时也只走零 LLM 规则并在返回体标注
   llm_used=False，同时打一条 warning 说明未实现，绝不静默外呼。
4. **不改关系挖掘代码**：补链直接复用 relation_miner 的既有通道函数，预算在
   "写 relations 表"这一层由 _RelationBudget 强制，relation_miner 零改动。
5. **不删存量数据**：合并只把重复/超期条目置 archived，补链只 INSERT OR IGNORE，
   主题提炼只读。删本文件 + 还原 semantic_index.py 即完全回滚。
6. **不改变既有周期**：MemoryMaintainer 的 interval（3600s）与 maintain() 返回体
   一字未动，仅在每轮末尾追加一次 tick 调用。

可观测点
--------
* ``memory_evolution.status()`` —— 开关态 / 空闲秒数 / 阈值 / 上限 / 上轮结果；
* ``MemoryMaintainer.last_evolution`` / ``.last_evolution_at`` —— 线程对象的上一轮结果；
* 日志：真正执行时 INFO 一行 ``P4-b 空闲演化完成 ...``；跳过时仅 DEBUG；
* 数据表 ``memory_evolution_log``（P4-a 已建）：每轮每子任务一行审计，run_id 串联；
* 预算耗尽：返回体 subtasks.link.dropped > 0 或 channels 内出现 budget_exhausted。
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import config

logger = logging.getLogger(__name__)

__all__ = [
    "RUN_COOLDOWN_S",
    "TOPIC_MAX_CLUSTERS",
    "p4_on",
    "llm_enabled",
    "idle_seconds",
    "idle_gate",
    "tick",
    "status",
    "transform_to_experience",
]

# --------------------------------------------------------------------------
# 内置常量（刻意不新增开关，保持 P4 开关总数 11 不变）
# --------------------------------------------------------------------------
RUN_COOLDOWN_S = 300.0          # 两轮空闲演化的最小间隔（秒）
TOPIC_MAX_CLUSTERS = 5          # 单轮主题提炼最多输出的话题数
TOPIC_CLUSTER_MAX_MEMBERS = 12  # 单个话题最多纳入的成员数（含种子点）
TOPIC_DEGREE_CAP = 12           # 聚类时每个种子最多展开的邻居数（控复杂度、保确定性）
TOPIC_EDGE_TYPES = ("co_occurs", "similar_to")
PHASE = "P4-b"

# 运行态（进程内，只读观测用；不落文件，重启即回到初始值）
_run_lock = threading.Lock()
_state: Dict[str, Any] = {"last_run_at": 0.0, "last_result": {}, "runs": 0}


# --------------------------------------------------------------------------
# 配置读取：任何异常 / 缺失一律按"关闭"处理（保守让路）
# --------------------------------------------------------------------------
def _cfg(name: str, default: Any = None) -> Any:
    try:
        return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        return default


def _on(name: str) -> bool:
    return bool(_cfg(name, False))


def p4_on(sub: str = "") -> bool:
    """总闸 +（可选）子开关是否同时开启。"""
    if not _on("MEMORY_P4_ENABLED"):
        return False
    return _on(sub) if sub else True


def llm_enabled() -> bool:
    """P4 是否允许 LLM 外呼（本阶段未实现 LLM 路径，仅用于上报与告警）。"""
    return p4_on("MEMORY_P4_LLM_ENABLED")


# --------------------------------------------------------------------------
# 空闲判定（数据源与 autonomy_gate 同源：runtime/user_activity.json）
# --------------------------------------------------------------------------
def _activity_path() -> Optional[Path]:
    raw = str(_cfg("AUTONOMY_ACTIVITY_FILE", "runtime/user_activity.json") or "")
    if not raw:
        return None
    p = Path(raw)
    if p.is_absolute():
        return p
    root = _cfg("PROJECT_ROOT", None)
    try:
        return (Path(root) / p) if root else None
    except Exception:  # noqa: BLE001
        return None


def _idle_from_activity_file() -> float:
    """兜底：直接读活跃度台账（与 autonomy_gate 同文件同字段，只读）。"""
    path = _activity_path()
    if path is None:
        return -1.0
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        last = float(data.get("last_active_ts", 0.0) or 0.0)
    except Exception:  # noqa: BLE001
        return -1.0
    if last <= 0:
        return -1.0
    return max(0.0, time.time() - last)


def idle_seconds() -> float:
    """距用户最近一次活跃的秒数；-1.0 表示"无活跃记录"。

    优先复用已有 autonomy_gate.idle_seconds()；但 backend.evolution 包的
    __init__ 会连带加载 model/engine（重依赖），故仅在包已被主进程加载时
    取用，否则按同一份台账自行计算——避免在后台线程里触发重导入。
    """
    import sys
    mod = sys.modules.get("backend.evolution.autonomy_gate")
    if mod is None and "backend.evolution" in sys.modules:
        try:
            import importlib
            mod = importlib.import_module("backend.evolution.autonomy_gate")
        except Exception:  # noqa: BLE001
            mod = None
    if mod is not None:
        try:
            return float(mod.idle_seconds())
        except Exception:  # noqa: BLE001
            pass
    return _idle_from_activity_file()


def idle_gate() -> Tuple[bool, str]:
    """(本轮是否允许空闲演化, 中文原因)。只读，无副作用。"""
    if not _on("MEMORY_P4_ENABLED"):
        return False, "MEMORY_P4_ENABLED=False"
    if not _on("MEMORY_P4_IDLE_ENABLED"):
        return False, "MEMORY_P4_IDLE_ENABLED=False"
    thr = float(_cfg("MEMORY_P4_IDLE_SECONDS", 1800) or 1800)
    gap = idle_seconds()
    if gap < 0:
        return True, f"无用户活跃记录，按空闲处理（阈值 {thr:.0f}s）"
    if gap >= thr:
        return True, f"用户已空闲 {gap:.0f}s >= {thr:.0f}s"
    return False, f"用户活跃中（空闲 {gap:.0f}s < {thr:.0f}s，本轮让路）"


# --------------------------------------------------------------------------
# 调度骨架：单轮 tick
# --------------------------------------------------------------------------
def tick(kg: Any, source: str = "memory-maintainer") -> Dict[str, Any]:
    """空闲演化单轮调度骨架（返回体即观测体，可直接挂到线程对象上）。

    默认全关时零副作用：不读活跃度文件、不碰数据库、不写日志行。
    """
    if not _on("MEMORY_P4_ENABLED"):
        # 一键回退路径：任何 I/O 之前返回
        return {"skipped": "MEMORY_P4_ENABLED=False", "llm_used": False}

    allowed, why = idle_gate()
    if not allowed:
        logger.debug("P4-b 空闲演化跳过: %s", why)
        return {"skipped": why, "llm_used": False}

    now = time.time()
    last = float(_state.get("last_run_at") or 0.0)
    if last and (now - last) < RUN_COOLDOWN_S:
        return {"skipped": f"冷却中（距上轮 {now - last:.0f}s < {RUN_COOLDOWN_S:.0f}s）",
                "llm_used": False}

    if not _run_lock.acquire(blocking=False):
        return {"skipped": "上一轮空闲演化仍在执行", "llm_used": False}
    try:
        return _run_once(kg, source, now, why)
    finally:
        _run_lock.release()


def _run_once(kg: Any, source: str, started_at: float, idle_reason: str) -> Dict[str, Any]:
    run_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(started_at))
    result: Dict[str, Any] = {
        "run_id": run_id,
        "phase": PHASE,
        "source": source,
        "idle_reason": idle_reason,
        "started_at": started_at,
        "llm_used": False,
        "subtasks": {},
    }
    sub = result["subtasks"]

    if _on("MEMORY_P4_MERGE_ENABLED"):
        sub["merge"] = _guard(lambda: _tick_merge(kg, run_id), "merge")
    else:
        sub["merge"] = {"skipped": "MEMORY_P4_MERGE_ENABLED=False"}

    if _on("MEMORY_P4_LINK_ENABLED"):
        sub["link"] = _guard(lambda: _tick_link(kg, run_id), "link")
    else:
        sub["link"] = {"skipped": "MEMORY_P4_LINK_ENABLED=False"}

    if _on("MEMORY_P4_TOPIC_ENABLED"):
        sub["topic"] = _guard(lambda: _tick_topic(kg, run_id), "topic")
    else:
        sub["topic"] = {"skipped": "MEMORY_P4_TOPIC_ENABLED=False"}

    result["finished_at"] = time.time()
    result["duration_s"] = round(result["finished_at"] - started_at, 3)
    result["changed"] = any(int(v.get("total") or v.get("added") or 0) > 0
                            for v in sub.values() if isinstance(v, dict))
    _state["last_run_at"] = started_at
    _state["last_result"] = result
    _state["runs"] = int(_state.get("runs", 0)) + 1

    if llm_enabled():
        logger.warning("P4-b：MEMORY_P4_LLM_ENABLED=True，但本阶段未实现 LLM 路径，"
                       "已按零 LLM 规则执行（无任何外呼）")
    logger.info("P4-b 空闲演化完成 run=%s 用时 %.2fs: %s",
                run_id, result["duration_s"], _brief(sub))
    return result


def _guard(fn: Callable[[], Dict[str, Any]], name: str) -> Dict[str, Any]:
    """子任务级异常隔离：任一子项失败不影响其它子项，也不冒泡到维护线程。"""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        logger.debug("P4-b 子任务 %s 失败: %s", name, exc)
        return {"error": f"{exc.__class__.__name__}: {exc}"[:200]}


def _brief(sub: Dict[str, Any]) -> str:
    parts: List[str] = []
    m = sub.get("merge") or {}
    if isinstance(m, dict) and "skipped" not in m:
        parts.append(f"合并 {int(m.get('total') or 0)}")
    l = sub.get("link") or {}
    if isinstance(l, dict) and "skipped" not in l:
        parts.append(f"补链 {int(l.get('added') or 0)}/{int(l.get('budget') or 0)}")
    t = sub.get("topic") or {}
    if isinstance(t, dict) and "skipped" not in t:
        parts.append(f"主题 {len(t.get('clusters') or [])}")
    return "，".join(parts) if parts else "无子任务开启"


# --------------------------------------------------------------------------
# 子任务① 合并：去重 + 超期归档（复用既有能力，只置 archived，不删数据）
# --------------------------------------------------------------------------
def _tick_merge(kg: Any, run_id: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"dedupe_merged": 0, "archived": 0, "total": 0}
    dedupe = getattr(kg, "_dedupe_close_entries", None)
    archive = getattr(kg, "_archive_stale", None)
    if not callable(dedupe) or not callable(archive):
        out["skipped"] = "knowledge_graph 缺少去重/归档能力"
        return out
    # 两个方法内部各自持有 kg._lock，这里不得再嵌套加锁（避免自锁）
    try:
        out["dedupe_merged"] = int(dedupe() or 0)
    except Exception as exc:  # noqa: BLE001
        out["dedupe_error"] = f"{exc.__class__.__name__}: {exc}"[:200]
    try:
        out["archived"] = int(archive() or 0)
    except Exception as exc:  # noqa: BLE001
        out["archive_error"] = f"{exc.__class__.__name__}: {exc}"[:200]
    out["total"] = out["dedupe_merged"] + out["archived"]
    _log(kg, run_id, action="merge",
         after_state=json.dumps({"dedupe_merged": out["dedupe_merged"],
                                 "archived": out["archived"]}, ensure_ascii=False))
    return out


# --------------------------------------------------------------------------
# 子任务② 补链：relation_miner 周期调用点 + 全局预算护栏
# --------------------------------------------------------------------------
class _NullCursor:
    """预算耗尽后的空游标：rowcount=0，调用方按"没写进去"处理。"""

    rowcount = 0
    lastrowid = None

    def fetchone(self) -> Any:
        return None

    def fetchall(self) -> List[Any]:
        return []

    def fetchmany(self, *args: Any, **kwargs: Any) -> List[Any]:
        return []

    def close(self) -> None:
        return None

    def __iter__(self) -> Any:
        return iter(())


class _RelationBudget:
    """sqlite 连接代理：对 relations 表的 INSERT 施加全局预算。

    预算用尽后超出的 INSERT 不再下发（返回空游标，rowcount=0），因此新增边数
    严格 <= cap；其余语句（SELECT / PRAGMA / commit / rollback）原样透传。
    这样就能把 relation_miner 的既有通道直接复用为"周期补链"，而 relation_miner
    保持零改动（不改其签名、不加其开关）。
    """

    _NEEDLE = "INTO RELATIONS"

    def __init__(self, conn: Any, cap: int):
        self._conn = conn
        self.cap = max(int(cap), 0)
        self.used = 0
        self.dropped = 0

    @classmethod
    def _is_relation_insert(cls, sql: Any) -> bool:
        try:
            text = " ".join(str(sql).upper().split())
        except Exception:  # noqa: BLE001
            return False
        return text.startswith("INSERT") and cls._NEEDLE in text

    def execute(self, sql: Any, params: Any = ()) -> Any:
        if not self._is_relation_insert(sql):
            return self._conn.execute(sql, params or ())
        if self.used >= self.cap:
            self.dropped += 1
            return _NullCursor()
        cur = self._conn.execute(sql, params or ())
        try:
            if int(cur.rowcount or 0) > 0:
                self.used += 1
        except Exception:  # noqa: BLE001
            pass
        return cur

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _link_channels(rm: Any) -> List[Tuple[str, Callable[[Any], Any]]]:
    """既有零 LLM 规则通道的有序清单（向量通道仅用本地既有向量，不外呼）。"""

    def _derived(conn: Any) -> Dict[str, Any]:
        return rm.mine_derived(conn)

    candidates: List[Tuple[str, Optional[Any]]] = [
        ("co_occurs", getattr(rm, "mine_cooccur", None)),
        ("in_domain", getattr(rm, "mine_skill_domain", None)),
        ("same_source", getattr(rm, "mine_same_source", None)),
        ("similar_to", getattr(rm, "mine_similar", None)),
        ("derived_from", getattr(rm, "mine_derived", None) and _derived),
    ]
    return [(n, f) for n, f in candidates if callable(f)]


def _tick_link(kg: Any, run_id: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"added": 0, "budget": 0, "dropped": 0,
                           "channels": {}, "llm_used": False}
    try:
        from . import relation_miner as rm
    except Exception as exc:  # noqa: BLE001
        out["skipped"] = f"relation_miner 不可用: {exc.__class__.__name__}"[:200]
        return out

    cap = int(_cfg("MEMORY_P4_LINK_MAX_PER_RUN", 200) or 0)
    out["budget"] = cap
    if cap <= 0:
        out["skipped"] = "MEMORY_P4_LINK_MAX_PER_RUN<=0（性能护栏已关闭本次补链）"
        return out

    try:
        p2_3 = bool(rm.p2_3_enabled())
    except Exception:  # noqa: BLE001
        p2_3 = False
    if not p2_3:
        out["skipped"] = "MEMORY_P2_3_ENABLED=False（零 LLM 规则通道未启用）"
        return out

    conn = getattr(kg, "_conn", None)
    if conn is None:
        out["skipped"] = "kg 无 _conn"
        return out

    guard = _RelationBudget(conn, cap)
    lock = getattr(kg, "_lock", None)
    with (lock if lock is not None else contextlib.nullcontext()):
        try:
            guard.execute("PRAGMA foreign_keys=ON")
        except Exception:  # noqa: BLE001
            pass
        for name, fn in _link_channels(rm):
            if guard.used >= cap:
                out["channels"][name] = "budget_exhausted"
                continue
            before = guard.used
            try:
                res = fn(guard)
                delta = guard.used - before
                if isinstance(res, dict):
                    out["channels"][name] = int(res.get("total", delta) or delta)
                else:
                    out["channels"][name] = int(delta)
            except Exception as exc:  # noqa: BLE001
                out["channels"][name] = f"error:{exc.__class__.__name__}"
                logger.debug("P4-b 补链通道 %s 失败: %s", name, exc)
        try:
            conn.commit()
        except Exception:  # noqa: BLE001
            pass

    out["added"] = int(guard.used)
    out["dropped"] = int(guard.dropped)
    out["total"] = out["added"]
    out["llm_used"] = False
    _log(kg, run_id, action="link", target_table="relations",
         after_state=json.dumps({"added": out["added"], "budget": cap,
                                 "dropped": out["dropped"]}, ensure_ascii=False),
         metadata={"budget": cap, "dropped": out["dropped"],
                   "channels": out["channels"]})
    return out


# --------------------------------------------------------------------------
# 子任务③ 主题提炼：零 LLM 只读关联聚类（不建实体、不加边、不落文件）
# --------------------------------------------------------------------------
def _entity_map(conn: Any, ids: List[int]) -> Dict[int, Tuple[str, str]]:
    if not ids:
        return {}
    out: Dict[int, Tuple[str, str]] = {}
    try:
        for i in range(0, len(ids), 400):        # 分批，避开 SQLite 变量数上限
            batch = ids[i:i + 400]
            ph = ",".join("?" * len(batch))
            for rid, name, etype in conn.execute(
                    f"SELECT id, name, entity_type FROM entities WHERE id IN ({ph})",
                    tuple(batch)).fetchall():
                out[int(rid)] = (str(name or ""), str(etype or ""))
    except Exception as exc:  # noqa: BLE001
        logger.debug("P4-b 主题提炼取实体名失败: %s", exc)
    return out


def _tick_topic(kg: Any, run_id: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"clusters": [], "edges_scanned": 0, "nodes": 0, "total": 0}
    conn = getattr(kg, "_conn", None)
    if conn is None:
        out["skipped"] = "kg 无 _conn"
        return out

    try:
        ph = ",".join("?" * len(TOPIC_EDGE_TYPES))
        rows = conn.execute(
            f"SELECT source_id, target_id FROM relations "
            f"WHERE relation_type IN ({ph})", TOPIC_EDGE_TYPES).fetchall()
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{exc.__class__.__name__}: {exc}"[:200]
        return out

    out["edges_scanned"] = len(rows)
    adj: Dict[int, List[int]] = {}
    for src, dst in rows:
        try:
            s, d = int(src), int(dst)
        except Exception:  # noqa: BLE001
            continue
        if s == d:
            continue
        adj.setdefault(s, []).append(d)
        adj.setdefault(d, []).append(s)

    out["nodes"] = len(adj)
    if not adj:
        _log(kg, run_id, action="topic", after_state='{"clusters": 0}')
        return out

    names = _entity_map(conn, list(adj.keys()))
    order = sorted(adj.keys(), key=lambda nid: (-len(adj[nid]), nid))
    assigned: set = set()
    clusters: List[Dict[str, Any]] = []
    for seed in order:
        if len(clusters) >= TOPIC_MAX_CLUSTERS:
            break
        if seed in assigned:
            continue
        assigned.add(seed)
        members = [seed]
        for nid in sorted(adj[seed], key=lambda x: (-len(adj.get(x, [])), x)):
            if len(members) >= TOPIC_CLUSTER_MAX_MEMBERS:
                break
            if nid in assigned:
                continue
            assigned.add(nid)
            members.append(nid)
        if len(members) < 2:          # 孤立点不构成话题
            continue
        seed_name, seed_type = names.get(seed, (str(seed), ""))
        cluster = {
            "topic_id": int(seed),
            "topic": seed_name or str(seed),
            "type": seed_type,
            "size": len(members),
            "members": [names.get(m, (str(m), ""))[0] for m in members[1:]],
        }
        clusters.append(cluster)
        _log(kg, run_id, action="topic_extract", target_table="relations",
             target_id=int(seed),
             after_state=json.dumps({"topic": cluster["topic"],
                                     "size": cluster["size"],
                                     "members": cluster["members"]},
                                    ensure_ascii=False))

    out["clusters"] = clusters
    out["total"] = len(clusters)
    _log(kg, run_id, action="topic",
         after_state=json.dumps({"clusters": len(clusters),
                                 "nodes": out["nodes"]}, ensure_ascii=False))
    return out


# --------------------------------------------------------------------------
# 审计行（写 memory_evolution_log；表缺失时只记 DEBUG，不中断演化）
# --------------------------------------------------------------------------
def _log(kg: Any, run_id: str, *, action: str, target_table: str = "",
         target_id: Optional[int] = None, before_state: str = "",
         after_state: str = "", status: str = "ok", error: str = "",
         metadata: Optional[Dict[str, Any]] = None) -> None:
    conn = getattr(kg, "_conn", None)
    if conn is None:
        return
    try:
        conn.execute(
            "INSERT INTO memory_evolution_log (run_id, phase, action, "
            "target_table, target_id, before_state, after_state, status, error, "
            "metadata) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (str(run_id), PHASE, str(action), str(target_table), target_id,
             str(before_state or ""), str(after_state or ""), str(status),
             str(error or ""), json.dumps(metadata or {}, ensure_ascii=False)))
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        logger.debug("P4-b 审计行写入跳过（表未建？）: %s", exc)


# --------------------------------------------------------------------------
# 观测入口
# --------------------------------------------------------------------------
def status() -> Dict[str, Any]:
    """可观测快照（只读）。总闸关闭时不做任何空闲判定、不读任何文件。"""
    thr = float(_cfg("MEMORY_P4_IDLE_SECONDS", 1800) or 1800)
    if not _on("MEMORY_P4_ENABLED"):
        idle_info: Dict[str, Any] = {
            "seconds": None, "threshold_s": thr, "allowed": False,
            "reason": "MEMORY_P4_ENABLED=False（未做空闲判定）",
        }
    else:
        allowed, why = idle_gate()
        gap = idle_seconds()
        idle_info = {"seconds": (None if gap < 0 else round(gap, 1)),
                     "threshold_s": thr, "allowed": allowed, "reason": why}
    return {
        "phase": PHASE,
        "switches": {
            "MEMORY_P4_ENABLED": _on("MEMORY_P4_ENABLED"),
            "MEMORY_P4_IDLE_ENABLED": _on("MEMORY_P4_IDLE_ENABLED"),
            "MEMORY_P4_MERGE_ENABLED": _on("MEMORY_P4_MERGE_ENABLED"),
            "MEMORY_P4_TOPIC_ENABLED": _on("MEMORY_P4_TOPIC_ENABLED"),
            "MEMORY_P4_LINK_ENABLED": _on("MEMORY_P4_LINK_ENABLED"),
            "MEMORY_P4_WRITE_LINK_SIM_ENABLED": _on("MEMORY_P4_WRITE_LINK_SIM_ENABLED"),
            "MEMORY_P4_LLM_ENABLED": _on("MEMORY_P4_LLM_ENABLED"),
        },
        "idle": idle_info,
        "limits": {
            "link_max_per_run": int(_cfg("MEMORY_P4_LINK_MAX_PER_RUN", 200) or 0),
            "run_cooldown_s": RUN_COOLDOWN_S,
            "topic_max_clusters": TOPIC_MAX_CLUSTERS,
        },
        "last_run_at": float(_state.get("last_run_at") or 0.0),
        "runs": int(_state.get("runs", 0)),
        "last_result": dict(_state.get("last_result") or {}),
        "llm_used": False,
    }


# --------------------------------------------------------------------------
# [V8-阶段3 2026-11-03] 记忆 → 经验沉淀：transform_to_experience
# --------------------------------------------------------------------------
def _projects_root() -> Path:
    """工程根（backend/memory/ → 工程根）。"""
    return Path(__file__).resolve().parent.parent.parent


def _read_json_quiet(path: Path, default: Any = None) -> Any:
    """只读 JSON；任何异常 / 缺失返回 default（保守降级）。"""
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return default


def _exp_from_loop_run(run: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把一条演化循环 run 状态提炼为经验条目（缺字段返回 None）。"""
    try:
        results = run.get("results") or {}
        orch = results.get("orchestrator") or {}
        stage = str(orch.get("stage") or "unknown")
        sc = orch.get("sc_value")
        sc_source = str(orch.get("sc_source") or "")
        ts = str(run.get("ts") or "")
        precip = results.get("memory_precipitate") or {}

        # 结果三态：沉淀环节曾报错 → 失败；sc 有值按阈值；否则按状态新鲜度
        run_result = "部分成功"
        if isinstance(precip, dict) and precip.get("error"):
            run_result = "失败"
        elif sc not in (None, ""):
            try:
                v = float(sc)
                run_result = "成功" if v > 0.6 else ("部分成功" if v > 0.3 else "失败")
            except Exception:  # noqa: BLE001
                run_result = "部分成功"
        elif "none" in sc_source or "stale" in sc_source:
            run_result = "部分成功"

        desc = f"演化循环沉淀 ts={ts} sc={sc_source} stage={stage}"
        return {
            "task": f"wgh_loop:{stage}",
            "domain": "evolution_loop",
            "tool_used": "memory_precipitate",
            "task_description": desc[:200],
            "final_result": run_result,
            "duration": 0.0,
            "ts": ts,
            "source": "loop_runs",
        }
    except Exception:  # noqa: BLE001
        return None


def transform_to_experience(source: str = "evolution_loop", limit: int = 5) -> Dict[str, Any]:
    """[V8-阶段3] 记忆 → 经验沉淀：把近期记忆/状态提炼为可复用经验条目。

    WGH 统一方程设计意图：记忆/状态 → 提炼为可复用经验（experiences.json）。
    数据源（全部只读，任一失败即降级跳过，绝不抛异常）：
      1. ``memory/evolution/loop_runs.json`` —— 最近 ``limit`` 条演化循环 run
         状态（此前调用即 AttributeError，本函数补齐后把它们沉淀为经验条目，
         幂等去重）；2. 复用 ExperienceMemory 既有审计 / self_iteration 收集
         （幂等，重复调用为 no-op）。

    返回体兼容两个调用方（evolution_loop._step_memory_precipitate 与
    cognitive_chat 记忆闭环）：
      {"ok": bool, "added": int, "experiences": [...], "limit": int,
       "source": str, "llm_used": False, ...}
    """
    started = time.time()
    nlimit = max(int(limit), 0)
    out: Dict[str, Any] = {
        "ok": True, "added": 0, "experiences": [], "limit": nlimit,
        "source": str(source), "llm_used": False, "failed": 0, "skipped": [],
    }

    # 延迟导入统一经验库，避免 memory ↔ evolution 包级循环依赖；仅函数内生效。
    try:
        from backend.evolution.experience_memory import ExperienceMemory
        em = ExperienceMemory(verbose=False)
    except Exception as exc:  # noqa: BLE001
        out["ok"] = False
        out["error"] = f"{exc.__class__.__name__}: {exc}"[:200]
        out["duration_s"] = round(time.time() - started, 3)
        return out

    # 1) loop_runs.json 最近 limit 条 → 经验条目（幂等去重）
    try:
        data = _read_json_quiet(_projects_root() / "memory" / "evolution"
                                / "loop_runs.json", {}) or {}
        recent = list(data.get("runs") or [])[-nlimit:] if nlimit > 0 else []
        for run in recent:
            exp = _exp_from_loop_run(run)
            if exp is None:
                continue
            try:
                r = em.add_experience(exp, source="loop_runs")
                if r.get("added"):
                    out["added"] += 1
                    out["experiences"].append({
                        "exp_id": r.get("exp_id"),
                        "task": str(exp.get("task")),
                        "final_result": str(exp.get("final_result")),
                    })
            except Exception as exc:  # noqa: BLE001
                out["failed"] += 1
                logger.debug("P4-b 经验沉淀单条失败: %s", exc)
    except Exception as exc:  # noqa: BLE001
        out["skipped"].append(f"loop_runs: {exc.__class__.__name__}: {exc}"[:120])

    # 2) 复用既有审计 / self_iteration 经验收集（幂等 no-op 兼容）
    try:
        out["added"] += int(em._collect_from_audit() or 0)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        out["skipped"].append(f"collect_from_audit: {exc.__class__.__name__}"[:80])
    try:
        out["added"] += int(em._collect_from_iter_log() or 0)  # type: ignore[attr-defined]
    except Exception as exc:  # noqa: BLE001
        out["skipped"].append(f"collect_from_iter_log: {exc.__class__.__name__}"[:80])

    out["duration_s"] = round(time.time() - started, 3)
    return out
