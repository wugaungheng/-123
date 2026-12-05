"""IRE-AGI V8 原生免疫层（方案 A：原生自研，零外部依赖）。

模块组成：
- prompt_injection.py  反嵌入式提示检测器（scan_text）
- approval_gate.py     多级批准门（classify / request_approval / 允许清单）
- audit.py             审计日志（attack_log.json / approval_audit.log）
- immune.py            ImmuneLayer 集成器（接线 CognitiveCore 主链路）
- immune_config.json   免疫层默认配置
"""

from .immune import ImmuneLayer
from .prompt_injection import scan_text, Detector
from .approval_gate import ApprovalGate, classify

__all__ = [
    "ImmuneLayer",
    "scan_text",
    "Detector",
    "ApprovalGate",
    "classify",
]
