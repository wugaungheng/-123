"""defense/events.py —— 防御事件模型与事件总线。

分级语义：
  info    < low < medium < high < critical
事件等级用于：告警展示、incidents 持久化（>=medium）、对抗紧张度 T_d 聚合。
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional
__all__ = ["level_code", "DefenseEvent", "EventBus"]

LEVEL_CODES: dict[str, int] = {
    "info": 1,
    "low": 2,
    "medium": 3,
    "high": 4,
    "critical": 5,
}
# 离散档位上限为 critical=5，熵归一化除数为 log2(6)
HMAX_BITS: float = math.log2(max(LEVEL_CODES.values()) + 1)


def level_code(level: str) -> int:
    return LEVEL_CODES.get(str(level).lower(), 1)


@dataclass
class DefenseEvent:
    """一次防御事件（来自入侵感知器或自评估器）。"""

    sensor: str = ""
    category: str = "anomaly"
    level: str = "info"
    message: str = ""
    evidence: dict = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    @property
    def code(self) -> int:
        return level_code(self.level)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EventBus:
    """线程安全事件总线：内存环形缓冲 + 订阅者通知。"""

    def __init__(self, maxlen: int = 500) -> None:
        self._lock = threading.Lock()
        self._events: deque[DefenseEvent] = deque(maxlen=maxlen)
        self._subscribers: list[Callable[[DefenseEvent], None]] = []

    def subscribe(self, fn: Callable[[DefenseEvent], None]) -> None:
        with self._lock:
            if fn not in self._subscribers:
                self._subscribers.append(fn)

    def emit(self, event: DefenseEvent) -> None:
        with self._lock:
            self._events.append(event)
            subs = list(self._subscribers)
        for fn in subs:
            try:
                fn(event)
            except Exception:
                pass

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._events)
        return [e.to_dict() for e in items[-limit:]][::-1]

    def clear(self) -> None:
        with self._lock:
            self._events.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._events)
