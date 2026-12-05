"""IRE-AGI V8 对抗免疫层 —— 防御感知模块（P0）。

目录语义：
- events.py      事件模型与事件总线（分级防御事件，供 T_d 聚合）
- rules.py       分级告警规则（进程/端口/文件/外连 + 配置静态规则）
- b_sensor.py    入侵感知（四类只读 psutil 感知器 + 24h 基线学习 + diff 告警）
- c_assessor.py  漏洞自评估（端口/配置/明文密钥定位/危险工具；只报不改）
- orchestrator.py 编排（生命周期、事件总线、对抗紧张度 T_d、strict_override 旁路）

P0 边界：全部感知与评估均为只读，不修复、不删除、不改配置；
T_d 仅通过 immune.set_strict_override(True/None) 旁路联动严格模式。
"""

from .events import DefenseEvent, EventBus, LEVEL_CODES
from .orchestrator import DefenseOrchestrator

__all__ = ["DefenseEvent", "EventBus", "DefenseOrchestrator", "LEVEL_CODES"]
