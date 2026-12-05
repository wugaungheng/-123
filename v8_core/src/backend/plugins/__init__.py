"""信息方程插件化（方案B，2026-09-21）。

设计红线（与四项评估报告一致）：
  1. 独立目录 `backend/plugins/`，**不在** integrity_guard A 类保护清单内
     （A 类 = desktop_gui.py / backend/security/ / cognitive.py）；
  2. 只通过"事件订阅 + engine.run_epoch 单点 hook"接入，不侵入 model/dynamics；
  3. **默认关闭**（PLUGIN_ENABLED=False 时总线调用点一次都不进）；
  4. 插件只读 S_c 真源，读数统一走 trust_guard 派生，禁止自造 S_c 口径；
  5. 插件异常一律被总线吞掉，绝不冒泡进演化主链路。

事件（PLUGIN_ALLOWED_EVENTS 允许清单）：
  epoch_start / epoch_end / cycle_end
"""
from .registry import PluginBase, PluginBus, get_bus  # noqa: F401

__all__ = ["PluginBase", "PluginBus", "get_bus"]
