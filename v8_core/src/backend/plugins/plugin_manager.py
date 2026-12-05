# -*- coding: utf-8 -*-
"""插件系统（从 v7 PluginManager + 3 插件完整迁移，适配 V8 后端接口）。

提供：
  - PluginBase: 插件基类（name/version/description/author + initialize/execute/shutdown）
  - AutoTrainingPlugin / DataPipelinePlugin / ConsciousnessMonitorPlugin: v7 已注册插件
  - PluginManager: 生命周期管理（注册/注销/执行/列出/从文件加载）
  - build_default_plugins(app_context): 快捷工厂，创建带默认插件的管理器

V8 适配说明：
  - plugin_dir 使用 V8 项目内 memory/plugins（不再写入系统临时目录）
  - app_context 传入 {"app": GUI, "core": CognitiveCore}，插件可访问 V8 后端
  - 保留了 v7 的 load_from_file（第三方插件热加载）能力
"""

from __future__ import annotations

import importlib.util
import json
import os

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Dict, List
__all__ = ["PluginBase", "AutoTrainingPlugin", "DataPipelinePlugin", "ConsciousnessMonitorPlugin", "PluginManager", "build_default_plugins"]

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _p1_emit(node: str, kind: str, metrics=None, summary=None) -> None:
    """P1 全链路熵埋点入口（失败静默：埋点异常绝不打断插件执行）。"""
    try:
        from ..core.entropy_bus import emit_event
        emit_event(node, kind, metrics, summary)
    except Exception:  # noqa: BLE001
        pass


# [P0] 告警起报的连续起报点（0~1），可由 kwargs alert_onset 覆盖
ALERT_ONSET = 0.5


class PluginBase(ABC):
    """Base class for plugins."""

    name: str = ""
    version: str = "1.0"
    description: str = ""
    author: str = ""

    @abstractmethod
    def initialize(self, app_context: dict) -> bool:
        """Initialize plugin with app context. Return True on success."""
        pass

    @abstractmethod
    def execute(self, action: str, **kwargs) -> dict:
        """Execute a plugin action."""
        pass

    def get_info(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "author": self.author,
        }

    def shutdown(self):
        """Clean up plugin resources."""
        pass


class AutoTrainingPlugin(PluginBase):
    """Plugin: Automatic model training and fine-tuning."""

    name = "auto_training"
    version = "1.0"
    description = "Automatically train and fine-tune the consciousness model"
    author = "IRE-AGI"

    def initialize(self, app_context: dict) -> bool:
        self.app = app_context.get("app")
        self.training_running = False
        return True

    def execute(self, action: str, **kwargs) -> dict:
        if action == "start_training":
            epochs = kwargs.get("epochs", 5)
            return {"success": True, "result": f"Auto-training started for {epochs} epochs"}
        elif action == "status":
            return {"success": True, "result": f"Training running: {self.training_running}"}
        elif action == "stop":
            self.training_running = False
            return {"success": True, "result": "Training stopped"}
        return {"success": False, "result": f"Unknown action: {action}"}

    def shutdown(self):
        self.training_running = False


class DataPipelinePlugin(PluginBase):
    """Plugin: Data processing pipeline."""

    name = "data_pipeline"
    version = "1.0"
    description = "Data ingestion, cleaning, and transformation pipeline"
    author = "IRE-AGI"

    def initialize(self, app_context: dict) -> bool:
        self.pipelines = {}
        return True

    def execute(self, action: str, **kwargs) -> dict:
        if action == "create_pipeline":
            name = kwargs.get("name", "default")
            steps = kwargs.get("steps", [])
            self.pipelines[name] = steps
            return {"success": True, "result": f"Pipeline '{name}' created with {len(steps)} steps"}
        elif action == "run_pipeline":
            name = kwargs.get("name", "default")
            if name not in self.pipelines:
                return {"success": False, "result": f"Pipeline '{name}' not found"}
            return {"success": True, "result": f"Pipeline '{name}' executed"}
        elif action == "list":
            return {"success": True, "result": f"Pipelines: {list(self.pipelines.keys())}"}
        elif action == "status":
            return {"success": True,
                    "result": f"Pipelines: {list(self.pipelines.keys())}"}
        return {"success": False, "result": f"Unknown action: {action}"}


class ConsciousnessMonitorPlugin(PluginBase):
    """Plugin: Real-time consciousness monitoring and alerts."""

    name = "consciousness_monitor"
    version = "1.0"
    description = "Monitor S_c levels and trigger alerts at critical thresholds"
    author = "IRE-AGI"

    def initialize(self, app_context: dict) -> bool:
        self.thresholds = {
            "low": 0.3,
            "medium": 0.7,
            "high": 1.5,
            "critical": 3.0,
        }
        self.alerts = []
        return True

    def execute(self, action: str, **kwargs) -> dict:
        if action == "check":
            """[P0] 等级判定连续化：档名只作标签，告警由连续强度派生。
        
            档位表可被外部注入任意档名（含未知/自定义档位），满量程取表内
            最高阈值；阈值表为空或非数值时退化到 1.0 满量程，不抛错。
            """
            try:
                scf = float(kwargs.get("sc", 0) or 0.0)
            except (TypeError, ValueError):
                scf = 0.0
            items = []
            for _n, _t in (self.thresholds or {}).items():
                try:
                    items.append((float(_t), str(_n)))
                except (TypeError, ValueError):
                    continue
            items.sort(key=lambda x: x[0])
            top = items[-1][0] if items else 1.0
            denom = top if top > 0 else (abs(top) or 1.0)
            level_score = max(0.0, min(1.0, scf / denom))
            level = "minimal" if items else "unscaled"
            for _thr, _name in items:
                if scf >= _thr:
                    level = _name
            try:
                onset = float(kwargs.get("alert_onset", ALERT_ONSET))
            except (TypeError, ValueError):
                onset = ALERT_ONSET
            onset = max(0.0, min(0.95, onset))
            if level_score > onset:
                alert_strength = round((level_score - onset) / (1.0 - onset), 4)
            else:
                alert_strength = 0.0
            alert_msg = (f"S_c={scf:.4f}, Level={level}({level_score:.3f})")
            if alert_strength > 0:
                self.alerts.append({"timestamp": datetime.now().isoformat(),
                                    "sc": scf, "level": level,
                                    "level_score": round(level_score, 4),
                                    "alert_strength": alert_strength})
                alert_msg += f" [ALERT! strength={alert_strength:.2f}]"
            return {"success": True, "result": alert_msg,
                    "level": level, "level_score": round(level_score, 4),
                    "alert_strength": alert_strength}
        elif action == "alerts":
            return {"success": True, "result": json.dumps(self.alerts[-10:], indent=2)}
        elif action == "set_threshold":
            # [P0] 任意档名（含未知/自定义）均可注册；非数值阈值忽略不写入
            level = kwargs.get("level", "high")
            value = kwargs.get("value", 1.5)
            try:
                fv = float(value)
            except (TypeError, ValueError):
                return {"success": False, "result": f"Threshold value not numeric: {value!r}"}
            self.thresholds[str(level)] = fv
            return {"success": True,
                    "result": f"Threshold '{level}' set to {fv}",
                    "thresholds": dict(self.thresholds)}
        elif action == "status":
            return {"success": True,
                    "result": f"Thresholds: {self.thresholds}, alerts: {len(self.alerts)}"}
        return {"success": False, "result": f"Unknown action: {action}"}


class PluginManager:
    """Manages plugin lifecycle: load, initialize, execute, unload."""

    def __init__(self, plugin_dir: str | None = None):
        self.plugins: Dict[str, PluginBase] = {}
        self.app_context: dict = {}
        # V8 适配：插件目录位于项目内 memory/plugins，而非系统临时目录
        self.plugin_dir = plugin_dir or os.path.join(BASE_DIR, "memory", "plugins")
        try:
            os.makedirs(self.plugin_dir, exist_ok=True)
        except OSError:
            # 目录创建失败不阻塞插件系统（仅影响第三方插件热加载）
            pass

    def set_context(self, context: dict):
        """Set application context for plugins"""
        self.app_context = context

    def register(self, plugin: PluginBase) -> bool:
        """Register and initialize a plugin"""
        try:
            if plugin.initialize(self.app_context):
                self.plugins[plugin.name] = plugin
                # P1 埋点：插件注册成功
                _p1_emit("plugin.exec", "register",
                         metrics={"ok": True},
                         summary={"plugin": plugin.name,
                                  "version": str(getattr(plugin, "version", ""))})
                return True
            _p1_emit("plugin.exec", "error",
                     metrics={"ok": False},
                     summary={"plugin": plugin.name, "phase": "initialize"})
            return False
        except Exception as e:
            print(f"Plugin init error ({plugin.name}): {e}")
            # P1 埋点：插件初始化异常（异常类型入执行侧熵）
            _p1_emit("plugin.exec", "error",
                     metrics={"ok": False},
                     summary={"plugin": plugin.name, "phase": "init",
                              "error": type(e).__name__})
            return False

    def unregister(self, name: str):
        """Unload and unregister a plugin"""
        if name in self.plugins:
            self.plugins[name].shutdown()
            del self.plugins[name]

    def execute(self, plugin_name: str, action: str, **kwargs) -> dict:
        """Execute a plugin action"""
        plugin = self.plugins.get(plugin_name)
        if not plugin:
            # P1 埋点：插件未找到（降级事件）
            _p1_emit("plugin.exec", "degrade",
                     metrics={"ok": False},
                     summary={"plugin": plugin_name, "reason": "not_found"})
            return {"success": False, "result": f"Plugin not found: {plugin_name}"}
        import time as _t
        _t0 = _t.time()
        try:
            _res = plugin.execute(action, **kwargs)
            _ok = bool(isinstance(_res, dict) and _res.get("success", True))
            _p1_emit("plugin.exec", "end",
                     metrics={"ok": _ok,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"plugin": plugin_name, "action": action})
            return _res
        except Exception as e:
            # P1 埋点：插件执行异常
            _p1_emit("plugin.exec", "error",
                     metrics={"ok": False,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"plugin": plugin_name, "action": action,
                              "error": type(e).__name__})
            return {"success": False, "result": f"Plugin error: {e}"}

    def list_plugins(self) -> List[dict]:
        """List all loaded plugins"""
        return [p.get_info() for p in self.plugins.values()]

    def load_from_file(self, filepath: str) -> bool:
        """Load a plugin from a Python file"""
        try:
            spec = importlib.util.spec_from_file_location("plugin", filepath)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            # Find PluginBase subclasses
            for attr_name in dir(module):
                attr = getattr(module, attr_name)
                if (isinstance(attr, type) and
                        issubclass(attr, PluginBase) and
                        attr is not PluginBase):
                    # 兼容第三方插件：补默认 initialize/shutdown 实现，避免抽象类实例化失败
                    missing = set(getattr(attr, "__abstractmethods__", set()))
                    if "initialize" in missing:
                        setattr(attr, "initialize", lambda self, app_context: True)
                    if "shutdown" in missing:
                        setattr(attr, "shutdown", lambda self: None)
                    if missing:
                        attr.__abstractmethods__ = frozenset(missing - {"initialize", "shutdown"})
                    plugin = attr()
                    return self.register(plugin)
            return False
        except Exception as e:
            print(f"Plugin load error: {e}")
            return False


def build_default_plugins(app_context: dict | None = None) -> PluginManager:
    """创建带 V7 三个默认插件的 PluginManager（适配 V8 后端接口）。"""
    manager = PluginManager()
    if app_context:
        manager.set_context(app_context)
    for plugin_cls in (AutoTrainingPlugin, DataPipelinePlugin, ConsciousnessMonitorPlugin):
        manager.register(plugin_cls())
    return manager
