# -*- coding: utf-8 -*-
"""V8 系统代码沙箱 —— 只读状态聚合（Flask API / GUI 监控 / 自测共用）。

本模块为纯新增只读模块：
- 只读取 sandbox/v8_code_sandbox 下的 sandbox_run.jsonl / loop_state.json
  与沙箱目录运行副本；绝不写入、不修改任何文件；
- 供 backend/api/server.py 的 /api/v8_sandbox/status 路由、
  desktop_gui_parts/gui_sandbox_monitor.py 只读视图以及自测脚本复用，
  保证「GUI 显示口径 == API 返回口径」。

红线：无允许清单；只读聚合，不触碰生产文件。
"""

from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

# ── [V8-VARIANT e29907842_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29907842_probe_60
    import time as _v8_time_e29907842_probe_60
    _V8_T0_e29907842_probe_60 = _v8_time_e29907842_probe_60.monotonic()
    _V8_BUDGET_e29907842_probe_60 = 60.0

    def _v8_report_e29907842_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29907842_probe_60.monotonic() - _V8_T0_e29907842_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29907842_probe_60) and _used > _V8_BUDGET_e29907842_probe_60
        print("[V8-VARIANT e29907842_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29907842_probe_60, _over), flush=True)

    _v8_atexit_e29907842_probe_60.register(_v8_report_e29907842_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["build_v8_sandbox_status"]

_V8_SANDBOX_DIR = Path(__file__).resolve().parent.parent.parent / "sandbox" / "v8_code_sandbox"

# 环境变量覆盖（与 v8_sandbox_config 一致）
_PROJECT_ROOT_OVERRIDE = os.environ.get("IRE_V8_PROJECT_ROOT")
if _PROJECT_ROOT_OVERRIDE:
    _V8_SANDBOX_DIR = Path(_PROJECT_ROOT_OVERRIDE).resolve() / "sandbox" / "v8_code_sandbox"


def _read_jsonl_tail(path: Path, max_lines: int) -> List[dict]:
    """读取 JSONL 文件尾部 max_lines 行（失败静默返回空列表）。"""
    rows: List[dict] = []
    try:
        if not path.exists():
            return rows
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            tail = deque(fh, maxlen=max_lines)
        for line in tail:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return rows


def _read_json(path: Path) -> Optional[dict]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        pass
    return None


def build_v8_sandbox_status(max_recent: int = 10) -> Dict[str, Any]:
    """聚合 V8 沙箱只读状态（GUI 与 API 共用同一口径）。

    返回结构:
    {
      "ok": True,
      "sandbox_dir": str,                 # 沙箱目录绝对路径
      "loop": {paused, epoch_count, last_ts, last_run_id, last_decision,
               last_proposal, paused_at, resumed_at, running},  # loop_state.json 原样+running
      "runs": {total, ok, fail},          # sandbox_run.jsonl 统计
      "recent": [最新运行记录 ...],        # 最近 max_recent 条
      "last_run": {...} 或 None,          # 最新一条
      "sc_signal": {...} 或 None,         # 最近运行中的 S_c 熵信号（若有）
      "generated_at": "ISO 时间",
    }
    """
    base: Dict[str, Any] = {"ok": True, "sandbox_dir": str(_V8_SANDBOX_DIR)}
    record_path = _V8_SANDBOX_DIR / "sandbox_run.jsonl"
    state_path = _V8_SANDBOX_DIR / "loop_state.json"

    # ---- loop_state.json ----
    st = _read_json(state_path) or {}
    base["loop"] = {
        "paused": bool(st.get("paused", False)),
        "epoch_count": int(st.get("epoch_count", 0) or 0),
        "last_ts": st.get("last_ts"),
        "last_run_id": st.get("last_run_id"),
        "last_decision": st.get("last_decision"),
        "last_proposal": bool(st.get("last_proposal", False)),
        "paused_at": st.get("paused_at"),
        "resumed_at": st.get("resumed_at"),
        "running": bool(st.get("running", False)),
        # ---- 自我递归迭代更新提示（GUI 可见位置）----
        "last_notice": st.get("last_notice"),
        "last_notice_ts": st.get("last_notice_ts"),
        "last_applied_patch_id": st.get("last_applied_patch_id"),
        "last_verify": st.get("last_verify"),
        "last_sync": st.get("last_sync"),
    }

    # ---- 自我递归迭代提示文件（self_iteration_notice.json）----
    notice_path = _V8_SANDBOX_DIR / "self_iteration_notice.json"
    notice_file = _read_json(notice_path)
    base["notice"] = notice_file

    # ---- sandbox_run.jsonl 统计与最近记录 ----
    recs = _read_jsonl_tail(record_path, max_lines=max(1, int(max_recent) or 1))
    base["runs"] = {"total": len(recs),
                    "ok": sum(1 for r in recs if r.get("exit_code") == 0),
                    "fail": sum(1 for r in recs if r.get("exit_code") != 0)}
    base["recent"] = recs
    base["last_run"] = recs[-1] if recs else None

    # ---- 最近运行的 S_c 熵信号 ----
    sc_signal: Optional[dict] = None
    for rec in reversed(recs):
        m = rec.get("metrics") or {}
        sc = m.get("sc") if isinstance(m, dict) else None
        if sc is not None:
            sc_signal = {"sc": sc, "run_id": rec.get("run_id"),
                         "ts": rec.get("ts")}
            break
    base["sc_signal"] = sc_signal

    base["generated_at"] = datetime.now().isoformat(timespec="seconds")
    return base
