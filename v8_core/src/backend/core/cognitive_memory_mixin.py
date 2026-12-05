
"""认知核心：对话管理、技能库、规律得分与工具调度中枢。"""

from __future__ import annotations














import importlib  # noqa: E402  P2-5 策略反射执行








from ..tools.web_query import (  # noqa: E402  V7 抽取逻辑克隆
    extract_search_query,
    is_pure_search_trigger,
    set_semantic_extract_hook,
)



# 原生免疫层（反嵌入式提示检测 + 多级批准 + 意识熵 S_c 联动）。
# 引入失败不应阻断核心加载：免疫层初始化失败时置 self.immune=None，
# 主链路按旧行为运行（不执行输入安检 / 工具批准）。
try:
    from ..security import ImmuneLayer  # noqa: E402
    from ..security import remote_guard  # noqa: E402
except Exception:  # noqa: BLE001
    ImmuneLayer = None
    remote_guard = None


from .cognitive_utils import (
    logger,
)
__all__ = ["CogMemoryMixin"]

class CogMemoryMixin:
    pass  # 占位 mixin（P2 拆分残留，实际实现位于 cognitive_memory.py 的 CognitiveMemoryMixin）
