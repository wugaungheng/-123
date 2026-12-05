# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：回复评估/续接路由策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/reply_assessment.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging



import time

from typing import Any, Optional

from ... import config
__all__ = ["assess_reply_outcome", "resolve_continue_route"]

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None


logger = logging.getLogger("ire_agi.cognitive")

def assess_reply_outcome(host, text: str, result: Any = None) -> str:
    """判定本轮回复完整性：返回 "complete" / "truncated"。

    优先级：① 上游 finish_reason 硬信号（"length" 等 = 触顶截断；"stop"
    等 = 自然收尾，直接判 complete，不再看文本形貌）；② 后端未提供信号时，
    退回 _looks_truncated 形貌判定（软兜底）。
    """
    fr = str(getattr(result, "finish_reason", "") or "").strip().lower()
    if fr:
        return "truncated" if fr in host._FINISH_TRUNCATED else "complete"
    return "truncated" if host._looks_truncated(text or "") else "complete"

def resolve_continue_route(host) -> str:
    """裸延续语路由（2026-09-11）：按上一轮回合状态分流。

    - "fill_text"   ：上一轮回复被截断（且在时效窗口内）→ 语义为"接着写"
    - "resume_task" ：有任务闭环目标且在续接窗口内 → 续接任务
    - "chat"        ：其余 → 当普通对话处理
    """
    st = host._turn_state or {}
    if str(st.get("outcome") or "") == "truncated":
        try:
            _ts = float(st.get("ts") or 0.0)
        except (TypeError, ValueError):
            _ts = 0.0
        _idle = float(getattr(config, "CONTINUE_FILL_MAX_IDLE_MINUTES", 30) or 30)
        if _ts <= 0 or _idle <= 0 or (time.time() - _ts) <= _idle * 60:
            return "fill_text"
    if host._last_task_goal and host._run_strategy(
            'intent_detect', 'continue_ctx_fresh'):
        return "resume_task"
    return "chat"
