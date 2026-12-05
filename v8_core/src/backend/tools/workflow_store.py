"""工作流运行台账：把每个 run 的游标与每步结果落进 sqlite，支持重启后断点续跑。

背景（P1，2026-09-10）：Workflow.execute 原来是纯内存同步执行——GUI 一崩、
进程一退，跑到一半的多步工作流全部丢失，只能从头再来；失败步骤也没有重试
与留痕，observability 为零。本模块补两件事：

1. **断点续跑**：每步执行后落库（游标 + 结果 + 重试次数），重启后从游标继续；
2. **两级台账**：runs（一次执行）/ run_steps（逐步明细），供排障与观测。

依赖与失败策略：sqlite 不可用时由调用方降级为纯内存执行，绝不影响主链路。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import uuid
from datetime import datetime
from typing import Any, Optional
__all__ = ["WorkflowRunStore"]

logger = logging.getLogger(__name__)

# status 语义：
#   running  正在执行 / 被中断（可续跑）
#   done     全部步骤执行完毕且无失败步骤
#   failed   执行完毕但存在失败步骤，或执行中抛异常
#   aborted  工作流定义已不存在等原因被放弃
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id     TEXT PRIMARY KEY,
    workflow   TEXT NOT NULL,
    status     TEXT NOT NULL,
    cursor     INTEGER NOT NULL DEFAULT 0,
    context    TEXT,
    error      TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS run_steps (
    run_id     TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    tool       TEXT,
    status     TEXT,
    attempts   INTEGER DEFAULT 0,
    result     TEXT,
    ts         TEXT,
    PRIMARY KEY (run_id, step_index)
);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status);
CREATE INDEX IF NOT EXISTS idx_runs_updated ON runs(updated_at);
"""


def _dumps(obj: Any, limit: int = 4000) -> str:
    """JSON 序列化（工具返回值可能是任意对象，兜底 default=str）。"""
    try:
        return json.dumps(obj, ensure_ascii=False, default=str)[:limit]
    except Exception:  # noqa: BLE001
        return json.dumps({"_unserializable": str(obj)[:500]}, ensure_ascii=False)


def _loads(text: Any, default: Any = None) -> Any:
    try:
        return json.loads(text) if text else default
    except Exception:  # noqa: BLE001
        return default


class WorkflowRunStore:
    """工作流运行台账（sqlite，线程安全，check_same_thread=False + RLock）。"""

    def __init__(self, path: str):
        self.path = os.path.abspath(str(path))
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    # ------------------------------------------------------------------ 写
    def start_run(self, workflow: str, context: Optional[dict] = None,
                  run_id: Optional[str] = None) -> str:
        """开一次新 run，返回 run_id。"""
        rid = str(run_id or ("wf-" + uuid.uuid4().hex[:12]))
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO runs"
                " (run_id, workflow, status, cursor, context, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (rid, str(workflow), "running", 0, _dumps(context or {}), now, now))
            self._conn.commit()
        return rid

    def record_step(self, run_id: str, step_index: int, tool: str, status: str,
                    attempts: int = 1, result: Any = None,
                    cursor: Optional[int] = None) -> None:
        """记录一步执行结果，并推进游标（cursor 缺省取 step_index+1）。"""
        now = datetime.now().isoformat(timespec="seconds")
        cur = int(step_index) + 1 if cursor is None else int(cursor)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO run_steps"
                " (run_id, step_index, tool, status, attempts, result, ts)"
                " VALUES (?,?,?,?,?,?,?)",
                (run_id, int(step_index), str(tool), str(status), int(attempts),
                 _dumps(result), now))
            self._conn.execute(
                "UPDATE runs SET cursor=?, updated_at=? WHERE run_id=?",
                (cur, now, run_id))
            self._conn.commit()

    def heartbeat(self, run_id: str, cursor: int) -> None:
        """只推进游标（长步骤执行前的保活，保证崩溃后不重跑已开始步）。"""
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            self._conn.execute(
                "UPDATE runs SET cursor=?, updated_at=? WHERE run_id=?",
                (int(cursor), now, run_id))
            self._conn.commit()

    def finish_run(self, run_id: str, status: str,
                   cursor: Optional[int] = None, error: Optional[str] = None) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock:
            if cursor is None:
                self._conn.execute(
                    "UPDATE runs SET status=?, error=?, updated_at=? WHERE run_id=?",
                    (str(status), (error or None), now, run_id))
            else:
                self._conn.execute(
                    "UPDATE runs SET status=?, cursor=?, error=?, updated_at=?"
                    " WHERE run_id=?",
                    (str(status), int(cursor), (error or None), now, run_id))
            self._conn.commit()

    # ------------------------------------------------------------------ 读
    def get_run(self, run_id: str) -> Optional[dict]:
        with self._lock:
            cur = self._conn.execute(
                "SELECT run_id, workflow, status, cursor, context, error,"
                " created_at, updated_at FROM runs WHERE run_id=?", (run_id,))
            row = cur.fetchone()
        return self._row_to_run(row) if row else None

    def completed_steps(self, run_id: str) -> list[dict]:
        """按 step_index 升序返回已落库步骤（用于续跑时重建 results）。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT step_index, tool, status, attempts, result, ts"
                " FROM run_steps WHERE run_id=? ORDER BY step_index ASC", (run_id,))
            rows = cur.fetchall()
        out = []
        for idx, tool, status, attempts, result, ts in rows:
            out.append({"step": int(idx), "tool": tool, "status": status,
                        "attempts": int(attempts or 1),
                        "result": _loads(result, {}), "ts": ts})
        return out

    def pending_runs(self, limit: int = 20) -> list[dict]:
        """未完成的 run（进程重启/崩溃遗留），按更新时间升序。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT run_id, workflow, status, cursor, context, error,"
                " created_at, updated_at FROM runs WHERE status='running'"
                " ORDER BY updated_at ASC LIMIT ?", (int(limit),))
            rows = cur.fetchall()
        return [self._row_to_run(r) for r in rows]

    def resume_context(self, run_id: str) -> tuple[list[dict], int, dict]:
        """续跑所需的（已完成步骤, 起始下标, 上下文）。"""
        run = self.get_run(run_id) or {}
        steps = self.completed_steps(run_id)
        cursor = int(run.get("cursor") or len(steps))
        return steps, cursor, (run.get("context") or {})


    def prune(self, keep: int = 200) -> int:
        """只保留最近 keep 个 run，删除更早的 run 与步骤记录。"""
        with self._lock:
            cur = self._conn.execute(
                "SELECT run_id FROM runs ORDER BY updated_at DESC LIMIT -1 OFFSET ?",
                (max(0, int(keep)),))
            stale = [r[0] for r in cur.fetchall()]
            for rid in stale:
                self._conn.execute("DELETE FROM run_steps WHERE run_id=?", (rid,))
                self._conn.execute("DELETE FROM runs WHERE run_id=?", (rid,))
            self._conn.commit()
        return len(stale)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _row_to_run(row: tuple) -> dict:
        run_id, workflow, status, cursor, context, error, created_at, updated_at = row
        return {"run_id": run_id, "workflow": workflow, "status": status,
                "cursor": int(cursor or 0), "context": _loads(context, {}),
                "error": error, "created_at": created_at, "updated_at": updated_at}
