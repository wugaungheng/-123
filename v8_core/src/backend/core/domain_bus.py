# -*- coding: utf-8 -*-
"""全局事件总线（entropy_bus 统一实现）——P2 通用框架化跨域事件中枢。

在 backend/core/event_bus.EventBus（内存订阅/发布/回放）基础上增强：
- 按 topic 持久化：publish 事件同步落盘 data/events/<topic>.jsonl（jsonl 追加），
  兼容 P1 既有 capability_refresh.jsonl 文件（sanitize 规则保证命名一致）；
- 统一承载跨域事件：evolution / tools / agents / gui / sandbox / dynsync /
  capability / plugins 等 domain 全部走本总线；
- 对外接口兼容：subscribe / unsubscribe / publish 签名与 EventBus 完全一致，
  P1 Mixin（gui_capability_refresh_mixin）与 registry._emit 无需改签名；
- fail-safe：持久化/订阅者异常不阻断发布主流程。

注意：backend/core/entropy_bus.py 为 P1 熵埋点总线（emit 模型），本模块是
P2 统一事件总线（publish/subscribe 模型），两者分工不冲突。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .event_bus import EventBus

# ── [V8-VARIANT e29913633_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29913633_probe_60
    import time as _v8_time_e29913633_probe_60
    _V8_T0_e29913633_probe_60 = _v8_time_e29913633_probe_60.monotonic()
    _V8_BUDGET_e29913633_probe_60 = 60.0

    def _v8_report_e29913633_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29913633_probe_60.monotonic() - _V8_T0_e29913633_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29913633_probe_60) and _used > _V8_BUDGET_e29913633_probe_60
        print("[V8-VARIANT e29913633_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29913633_probe_60, _over), flush=True)

    _v8_atexit_e29913633_probe_60.register(_v8_report_e29913633_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["sanitize_topic", "DomainBus", "get_domain_bus"]

logger = logging.getLogger("ire_agi.core.domain_bus")

# 跨域 topic 常量（P2 统一承载的 domain 集合）
DOMAIN_TOPICS: tuple[str, ...] = (
    "evolution", "tools", "agents", "gui", "sandbox", "dynsync",
    "capability", "plugins",
)

# 常用事件类型（统一命名：<domain>.<action>）
EV_CAPABILITY_REFRESH = "capability.refresh"
EV_CAPABILITY_REGISTER = "capability.register"
EV_CAPABILITY_UNREGISTER = "capability.unregister"
EV_CAPABILITY_UPDATE = "capability.update"
EV_PLUGINS_REGISTER = "plugins.register"
EV_PLUGINS_UNREGISTER = "plugins.unregister"
EV_AGENTS_AGENT_REGISTER = "agents.agent_register"
EV_AGENTS_AGENT_UNREGISTER = "agents.agent_unregister"
EV_AGENTS_SKILL_HOTLOAD = "agents.skill_hotload"
EV_AGENTS_SKILL_HOTUNLOAD = "agents.skill_hotunload"
EV_DYNSYNC_SYNC = "dynsync.sync"
EV_DYNSYNC_DEPLOY = "dynsync.deploy"
EV_DYNSYNC_ROLLBACK = "dynsync.rollback"


def sanitize_topic(topic: str) -> str:
    """topic 安全化：非 [A-Za-z0-9_-] 字符替换为 '_'，防路径穿越/非法文件名。

    "capability.refresh" -> "capability_refresh"（与 P1 落盘文件名对齐）。
    """
    t = re.sub(r"[^A-Za-z0-9_-]", "_", str(topic or "misc"))
    t = t.strip("_") or "misc"
    return t[:120]


def _default_events_dir() -> Path:
    """默认事件持久化目录：项目根 data/events/（由本文件位置向上推导）。"""
    root = Path(__file__).resolve().parents[2]  # backend/core/domain_bus.py -> 项目根
    return root / "data" / "events"


class DomainBus(EventBus):
    """全局事件总线：EventBus + 按 topic jsonl 持久化 + domain 常量。"""

    def __init__(self, events_dir: str | Path | None = None,
                 max_events: int = 500) -> None:
        super().__init__(max_events=max_events)
        self._events_dir = Path(events_dir) if events_dir else _default_events_dir()
        self._persist_lock = threading.Lock()
        self._persist_count = 0
        self._persist_failures = 0
        try:
            self._events_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("事件持久化目录创建失败（fail-safe）: %s", exc)

    # ------------------------------------------------------------------
    # 发布（重写：内存分发 + jsonl 落盘）
    # ------------------------------------------------------------------
    def publish(self, event_type: str,
                payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        event = super().publish(event_type, payload)
        event["topic"] = str(event_type).split(".", 1)[0]
        try:
            self._persist_jsonl(event)
        except Exception as exc:  # noqa: BLE001 —— 落盘失败不阻断总线
            self._persist_failures += 1
            logger.warning("事件持久化失败（fail-safe）: %s", exc)
        return event

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------
    def _persist_jsonl(self, event: Dict[str, Any]) -> None:
        """按 topic 分文件追加写 data/events/<topic>.jsonl。"""
        topic = sanitize_topic(str(event.get("type", "misc")))
        with self._persist_lock:
            fpath = self._events_dir / f"{topic}.jsonl"
            line = json.dumps(event, ensure_ascii=False)
            with fpath.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            self._persist_count += 1

    # ------------------------------------------------------------------
    # 统计增强
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        base = super().stats()
        base.update({
            "persist_count": self._persist_count,
            "persist_failures": self._persist_failures,
            "events_dir": str(self._events_dir),
        })
        return base

    def topic_files(self) -> list[str]:
        """列出当前已落盘的 topic 文件名（供审计）。"""
        try:
            return sorted(p.name for p in self._events_dir.glob("*.jsonl"))
        except Exception:  # noqa: BLE001
            return []


# ------------------------------------------------------------------ 单例
_BUS: DomainBus | None = None
_BUS_LOCK = threading.Lock()


def get_domain_bus(events_dir: str | Path | None = None) -> DomainBus:
    """返回全局事件总线单例（惰性创建；events_dir 仅首次生效）。"""
    global _BUS
    if _BUS is None:
        with _BUS_LOCK:
            if _BUS is None:
                _BUS = DomainBus(events_dir=events_dir)
    return _BUS
