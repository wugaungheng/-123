# -*- coding: utf-8 -*-
"""轻量事件总线（Event Bus）——V8 统一认知中枢协作底座。

提供 subscribe / publish（同步分发）与事件回放：
- 各子模块（意识熵、具身熵、WGH 智能体、认知中枢）通过 publish 广播状态变更；
- 订阅方通过 subscribe 接收事件并做响应（如熵高时触发降级策略）；
- 保留最近 N 条事件供断言 / 审计 / 报告使用。

线程安全：使用 threading.Lock 保护订阅表与事件缓冲；订阅者异常被捕获统计，
不影响总线自身与其他订阅者。
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional
__all__ = ["EventBus"]

Handler = Callable[[Dict[str, Any]], None]


class EventBus:
    """轻量同步事件总线（订阅/发布 + 环形回放缓冲）。"""

    def __init__(self, max_events: int = 200, persist: bool = True,
                 persist_path: Optional[str] = None) -> None:
        self._lock = threading.Lock()
        self._subscribers: Dict[str, List[Handler]] = {}
        self._events: Deque[Dict[str, Any]] = deque(maxlen=max_events)
        self._seq = 0
        self._handler_errors = 0
        # [P3-20261107] 事件落盘：让事件流成为可被自动发现/复盘的持久事件源。
        # 依赖事件源的模块（主屏六阶段自动发现等）无需改代码即可读到新事件。
        self._persist = bool(persist)
        if persist:
            base = (Path(persist_path) if persist_path
                    else Path(__file__).resolve().parents[2] / "logs" / "event_bus.jsonl")
            self._persist_path = base
            self._persist_max = 8 * 1024 * 1024
            self._persist_errors = 0
        else:
            self._persist_path = None
            self._persist_errors = 0

    # ------------------------------------------------------------------
    # 订阅
    # ------------------------------------------------------------------
    def subscribe(self, event_type: str, handler: Handler) -> bool:
        """订阅某类事件。handler(event) 将在 publish 时同步被调用。

        返回 True 表示注册成功；同一 handler 重复注册会被去重。
        """
        with self._lock:
            if not callable(handler):
                return False
            self._subscribers.setdefault(event_type, [])
            if handler not in self._subscribers[event_type]:
                self._subscribers[event_type].append(handler)
            return True

    def unsubscribe(self, event_type: str, handler: Handler) -> bool:
        """退订某类事件。"""
        with self._lock:
            lst = self._subscribers.get(event_type)
            if not lst:
                return False
            try:
                lst.remove(handler)
            except ValueError:
                return False
            if not lst:
                self._subscribers.pop(event_type, None)
            return True

    # ------------------------------------------------------------------
    # 发布
    # ------------------------------------------------------------------
    def publish(self, event_type: str,
                payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """发布事件：同步分发给订阅者，并写入回放缓冲。

        返回完整事件记录（含 seq / ts / type / payload），供断言与审计。
        """
        with self._lock:
            self._seq += 1
            event: Dict[str, Any] = {
                "seq": self._seq,
                "type": event_type,
                "ts": time.time(),
                "payload": dict(payload or {}),
            }
            self._events.append(event)
            handlers = list(self._subscribers.get(event_type, []))
        for h in handlers:
            try:
                h(event)
            except Exception:  # noqa: BLE001 —— 订阅者异常不得影响总线
                self._handler_errors += 1
        self._persist_event(event)
        return event

    def _persist_event(self, event: Dict[str, Any]) -> None:
        """事件追加写入 JSONL（单文件 8MB 轮转）；任何 IO 异常静默降级。"""
        if not self._persist or self._persist_path is None:
            return
        try:
            line = json.dumps(
                {"seq": event.get("seq"), "ts": event.get("ts"),
                 "type": event.get("type"), "payload": event.get("payload")},
                ensure_ascii=False, default=str)
            with self._lock:
                path = self._persist_path
                path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    if path.stat().st_size >= self._persist_max:
                        path.replace(path.with_suffix(path.suffix + ".1"))
                except OSError:
                    pass
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:  # noqa: BLE001 —— 落盘失败不影响总线语义
            self._persist_errors += 1

    # ------------------------------------------------------------------
    # 回放与统计
    # ------------------------------------------------------------------
    def events(self, event_type: Optional[str] = None) -> List[Dict[str, Any]]:
        """读取回放缓冲（按发布顺序）。event_type 为空返回全部。"""
        with self._lock:
            items = list(self._events)
        if event_type is None:
            return items
        return [e for e in items if e.get("type") == event_type]

    def stats(self) -> Dict[str, Any]:
        """总线统计：发布总数 / 缓冲大小 / 各类型计数 / 订阅者异常数。"""
        with self._lock:
            by_type: Dict[str, int] = {}
            for e in self._events:
                _t = str(e.get("type", "?"))
                by_type[_t] = by_type.get(_t, 0) + 1
            return {
                "published_total": self._seq,
                "buffer_size": len(self._events),
                "by_type": by_type,
                "handler_errors": self._handler_errors,
                "subscriber_types": len(self._subscribers),
            }

    def clear(self) -> None:
        """清空回放缓冲（不影响订阅表与序号）。"""
        with self._lock:
            self._events.clear()
