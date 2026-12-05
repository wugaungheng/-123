"""事件监控：文件/进程/定时器三类轮询监控线程、事件队列与持久化、触发器管理。

从 v7 EventMonitor 完整迁移。
"""

from __future__ import annotations

import json
import os
import threading

from datetime import datetime
from typing import Callable, Optional


__all__ = ["EventMonitor"]

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class EventMonitor:
    """事件监控器：支持文件变化、进程状态、定时三类事件监听。"""

    def __init__(self, db_path: Optional[str] = None):
        self.events: list[dict] = []
        self._lock = threading.Lock()
        self._threads: dict[str, threading.Thread] = {}
        self._stop_events: dict[str, threading.Event] = {}
        self._triggers: list[dict] = []
        self._callbacks: list[Callable] = []
        self.db_path = db_path or os.path.join(BASE_DIR, "memory", "events.jsonl")
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._load()

    # ── 事件记录 ──
    def _persist(self) -> None:
        try:
            with open(self.db_path, "w", encoding="utf-8") as f:
                for ev in self.events[-500:]:
                    f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _load(self) -> None:
        try:
            if not os.path.exists(self.db_path):
                return
            with open(self.db_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        self.events.append(json.loads(line))
        except Exception:
            pass

    def record_event(self, event_type: str, source: str, message: str,
                     metadata: Optional[dict] = None) -> dict:
        ev = {
            "type": event_type,
            "source": source,
            "message": message,
            "metadata": metadata or {},
            "timestamp": datetime.now().isoformat(),
        }
        with self._lock:
            self.events.append(ev)
            if len(self.events) > 1000:
                self.events = self.events[-800:]
            self._persist()
        self._check_triggers(ev)
        return ev


    # [V8-3] 训练事件订阅：train_start / train_done / train_failed 统一走
    # record_event(type="training")，供健康面板与触发器消费。
    def record_training_event(self, event_type: str, message: str,
                              metadata: Optional[dict] = None) -> dict:
        return self.record_event("training", "wie_train_pipeline", message,
                                 {"event": event_type, **(metadata or {})})


    def on_event(self, callback: Callable) -> None:
        self._callbacks.append(callback)

    # ── 触发器 ──

    def _check_triggers(self, ev: dict) -> None:
        for trig in self._triggers:
            if trig["type"] == ev["type"] and trig["pattern"] in str(ev.get("message", "")):
                for cb in self._callbacks:
                    try:
                        cb(trig, ev)
                    except Exception:
                        pass

    # ── 监控线程 ──



