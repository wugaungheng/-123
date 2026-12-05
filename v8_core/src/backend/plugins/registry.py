"""插件总线（方案B）：事件订阅 + 单点 hook，默认关闭。

对外只暴露三件事：
  · PluginBase           —— 插件基类（name / events / handle）
  · PluginBus            —— 总线（emit / register / describe）
  · get_bus()            —— 进程内单例（受 PLUGIN_ENABLED 与 CLI 先验控制）

安全约束（对齐全局规则）：
  · 本模块**不写任何存量数据**，只做分发；
  · 插件异常被捕获进 report，绝不冒泡到 engine.run_epoch；
  · 事件允许清单 PLUGIN_ALLOWED_EVENTS，允许清单外事件直接丢弃；
  · 单事件耗时超 PLUGIN_HOOK_TIMEOUT_MS（>0 时）即跳过后续插件并留痕。
"""
from __future__ import annotations

import importlib
import os
import time
__all__ = ["PluginBase", "PluginBus", "get_bus", "reset_bus"]

_BUS = None

# 事件允许清单兜底值（config 缺失时使用）
_DEFAULT_EVENTS = ("epoch_start", "epoch_end", "cycle_end")


def _cfg(name, default=None):
    try:
        from backend import config as _c
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        return default


def _cli_prior_enabled() -> bool:
    """CLI / 环境变量先验：IRE_AGI_PLUGINS=1 或含插件名时允许在总开关关闭下加载。

    仅用于"手动先验"调试；不改变 config 里的默认语义。
    """
    if not bool(_cfg("PLUGIN_CLI_PRIOR_ENABLED", True)):
        return False
    v = str(os.environ.get("IRE_AGI_PLUGINS", "") or "").strip().lower()
    return v not in ("", "0", "false", "off", "no")


class PluginBase:
    """插件基类：子类覆写 name / events / handle 即可。"""

    name = "unnamed"
    events: tuple = ()
    priority: int = 100
    enabled: bool = True

    def on_load(self, cfg=None):  # noqa: D401,ANN001
        """加载时回调（可选）。默认不做事。"""
        return None

    def handle(self, event: str, payload: dict, engine=None) -> dict:  # noqa: ANN001
        """事件回调（可选）。默认返回空回报。"""
        return {"ok": True, "plugin": self.name, "event": event, "noop": True}

    def describe(self) -> dict:
        return {"name": self.name, "events": list(self.events),
                "priority": int(self.priority), "enabled": bool(self.enabled),
                "module": type(self).__module__}


class PluginBus:
    """极简同步事件总线。只在 engine.run_epoch 的单点 hook 上被调用。"""

    def __init__(self, plugins=None, enabled: bool = False,
                 allowed_events=None, timeout_ms: float = 0.0):
        self.plugins = list(plugins or [])
        self.enabled = bool(enabled)
        self.allowed_events = tuple(allowed_events or _DEFAULT_EVENTS)
        self.timeout_ms = float(timeout_ms or 0.0)
        self.emit_count = 0
        self.error_count = 0
        self.last_report = None
        if self.enabled:
            for p in self.plugins:
                try:
                    p.on_load(_cfg)
                except Exception:  # noqa: BLE001
                    self.error_count += 1

    # ---------- 构造 ----------
    @classmethod
    def from_config(cls, force: bool = False) -> "PluginBus":
        enabled = bool(_cfg("PLUGIN_ENABLED", False)) or bool(force) or _cli_prior_enabled()
        allowed = _cfg("PLUGIN_ALLOWED_EVENTS", _DEFAULT_EVENTS)
        timeout_ms = float(_cfg("PLUGIN_HOOK_TIMEOUT_MS", 0.0) or 0.0)
        bus = cls(plugins=[], enabled=enabled, allowed_events=allowed,
                  timeout_ms=timeout_ms)
        if enabled:
            bus.load_builtin()
        return bus

    def load_builtin(self) -> int:
        """按 config 装载内置插件（默认关 → 一个都不装）。"""
        n = 0
        if bool(_cfg("PLUGIN_INFO_EQUATION_ENABLED", False)):
            try:
                mod = importlib.import_module(
                    "backend.plugins.sc_info_equation")
                inst = mod.get_plugin()
                self.register(inst)
                n += 1
            except Exception:  # noqa: BLE001
                self.error_count += 1
        try:
            extra = _cfg("PLUGIN_MODULES", ()) or ()
            for name in extra:
                try:
                    mod = importlib.import_module(str(name))
                    inst = getattr(mod, "get_plugin", None)
                    self.register(inst() if callable(inst) else getattr(mod, "PLUGIN"))
                    n += 1
                except Exception:  # noqa: BLE001
                    self.error_count += 1
        except Exception:  # noqa: BLE001
            pass
        return n

    def register(self, plugin) -> bool:  # noqa: ANN001
        if plugin is None or not getattr(plugin, "enabled", True):
            return False
        self.plugins.append(plugin)
        self.plugins.sort(key=lambda p: int(getattr(p, "priority", 100)))
        return True

    # ---------- 分发 ----------
    def emit(self, event: str, payload: dict, engine=None) -> dict:  # noqa: ANN001
        """把事件分发给订阅它的插件；任何异常都被收敛为 report。"""
        if not self.enabled:
            return None
        if self.allowed_events and event not in self.allowed_events:
            return {"ok": True, "event": event, "skipped": "event_not_allowed"}
        t0 = time.perf_counter()
        called, errors = [], {}
        for p in list(self.plugins):
            evs = tuple(getattr(p, "events", ()) or ())
            if evs and event not in evs:
                continue
            if self.timeout_ms > 0 and (time.perf_counter() - t0) * 1000.0 > self.timeout_ms:
                errors[str(getattr(p, "name", "?"))] = "over_timeout_ms"
                continue
            try:
                p.handle(event, payload, engine=engine)
                called.append(str(getattr(p, "name", "?")))
            except Exception as exc:  # noqa: BLE001
                self.error_count += 1
                errors[str(getattr(p, "name", "?"))] = str(exc)[:120]
        self.emit_count += 1
        rep = {"ok": not errors, "event": event, "called": called,
               "errors": errors,
               "ms": round((time.perf_counter() - t0) * 1000.0, 3),
               "plugins": len(self.plugins)}
        self.last_report = rep
        return rep

    def describe(self) -> dict:
        return {"enabled": self.enabled, "emit_count": self.emit_count,
                "error_count": self.error_count,
                "allowed_events": list(self.allowed_events),
                "timeout_ms": self.timeout_ms,
                "plugins": [p.describe() for p in self.plugins]}


def get_bus(force: bool = False) -> PluginBus:
    """进程内单例；PLUGIN_ENABLED=False 且无先验时返回"关闭态"总线。"""
    global _BUS
    if _BUS is None:
        _BUS = PluginBus.from_config(force=force)
    return _BUS


def reset_bus():
    """测试用：清空单例。"""
    global _BUS
    _BUS = None
