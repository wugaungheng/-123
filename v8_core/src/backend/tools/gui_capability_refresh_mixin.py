# -*- coding: utf-8 -*-
"""
[P1-DYNSYNC 2026-10-24] GUI 能力面板热刷新 Mixin（不重启 GUI，事件驱动）

监听 backend.core.event_bus 的 "capability.refresh" 事件（dynamic_registry /
dynsync_service 在能力注册/注销/同步时发布），自动刷新能力列表面板。

使用方式（desktop_gui 主窗口类混入本 Mixin，下次 GUI 加载即生效）：
    from backend.tools.gui_capability_refresh_mixin import GuiCapabilityRefreshMixin
    class MainWindow(GuiCapabilityRefreshMixin, ...): ...
    self.subscribe_capability_refresh()

本模块仅提供订阅与默认回调，不改动 GUI 主循环，符合 deny 名单约束。
"""
from __future__ import annotations

import threading
from typing import Any, Optional
__all__ = ["GuiCapabilityRefreshMixin"]


class GuiCapabilityRefreshMixin:
    """能力刷新事件订阅 Mixin。"""

    _cap_refresh_events: list = []
    _capabilities_cache: Optional[list] = None
    _cap_refresh_bus = None
    _cap_refresh_lock = threading.Lock()

    def subscribe_capability_refresh(self, bus: Optional[Any] = None) -> bool:
        """订阅 capability.refresh 事件。bus 为空时取 dynamic_registry 单例总线。"""
        if self._cap_refresh_bus is not None:
            return True
        if bus is None:
            try:
                from backend.tools.dynamic_registry import get_refresh_bus
                bus = get_refresh_bus()
            except Exception as exc:  # noqa: BLE001
                print(f"[gui_refresh] bus init failed: {exc}")
                return False
        self._cap_refresh_bus = bus
        try:
            bus.subscribe("capability.refresh", self.on_capability_refresh)
        except Exception as exc:  # noqa: BLE001
            print(f"[gui_refresh] subscribe failed: {exc}")
            return False
        with self._cap_refresh_lock:
            if self._cap_refresh_events:
                self.on_capability_refresh(self._cap_refresh_events[-1])
        return True

    def on_capability_refresh(self, event: dict) -> None:
        """默认回调：记录事件并置空能力缓存，触发面板重拉。子类可覆写。"""
        with self._cap_refresh_lock:
            self._cap_refresh_events.append(event)
            if len(self._cap_refresh_events) > 200:
                self._cap_refresh_events = self._cap_refresh_events[-200:]
            self._capabilities_cache = None
        try:
            self.refresh_capability_panel()
        except Exception:  # noqa: BLE001
            pass

    def refresh_capability_panel(self) -> None:
        """默认空实现：子类若实现了能力面板，在此重拉列表。"""
        return None

    def get_capabilities_cache(self) -> Optional[list]:
        with self._cap_refresh_lock:
            return list(self._capabilities_cache) if self._capabilities_cache else None

    def set_capabilities_cache(self, caps: list) -> None:
        with self._cap_refresh_lock:
            self._capabilities_cache = list(caps)
