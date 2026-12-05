# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：意图判定策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/intent_detect.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging
import re



from datetime import datetime


from ... import config
__all__ = ["is_continue_request", "is_bare_continue_request", "continue_ctx_fresh", "looks_like_task"]

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None


logger = logging.getLogger("ire_agi.cognitive")

def is_continue_request(host, text: str) -> bool:
    """判断是否为任务延续语（继续/接着/结果呢…），用于续接最近任务目标。"""
    if not text or len(text.strip()) > 60:
        return False
    return bool(host._CONTINUE_TASK_RE.match(text.strip()))

def is_bare_continue_request(host, text: str) -> bool:
    """裸延续语判定（2026-09-10）：'继续'/'接着'/'然后呢' 等无对象催促。

    带明确对象的延续语（'继续昨天的哥德巴赫任务'）不算裸延续语——它有真实
    检索线索，允许跨窗口回捞续接；裸延续语没有线索，超窗后必须按普通对话
    处理，否则会用陈年目标重跑任务并输出交接报告。
    """
    if not is_continue_request(host, text):
        return False
    stripped = re.sub(r"[\s，,。.！!？?~～、：:]", "", text.strip())
    return len(stripped) <= host._BARE_CONTINUE_MAX_CHARS

def continue_ctx_fresh(host) -> bool:
    """续接时效门：最近任务目标写入时刻距今是否在允许窗口内。"""
    ts = host._last_task_goal_ts
    if ts is None:
        return False
    max_idle = float(getattr(config, "CONTINUE_MAX_IDLE_MINUTES", 30) or 0)
    if max_idle <= 0:
        return True
    try:
        return (datetime.now() - ts).total_seconds() <= max_idle * 60
    except Exception:  # noqa: BLE001
        return False

def looks_like_task(cls, text: str) -> bool:
    """粗判一条用户消息像"任务指令"（含动作词或文件名），用于纯续接语回捞。"""
    return bool(cls._TASK_LIKE_RE.search(str(text or "")))
