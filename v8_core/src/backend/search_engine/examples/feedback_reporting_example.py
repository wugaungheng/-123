# -*- coding: utf-8 -*-
"""P6B 用户行为/满意度信号上报示例（可调用入口演示）。

背景：P6 在 telemetry 层预埋了 write_user_feedback 通道（旁路落盘，绝不
改变搜索行为），P6B 本轮不修改 desktop_gui.py（245KB 主 GUI、无现成
search_multi 事件锚点，改动回归风险高），改为提供真实可调的上报入口与
本示例（见报告「P6 遗留信号接入」小节取舍说明）。

用法：
    python -m backend.search_engine.examples.feedback_reporting_example

真实执行后，可在 backend/search_engine/logs/<当天>/
search_events.jsonl 看到 type=user_feedback 记录。
"""
from __future__ import annotations

import time

from ..telemetry import replay, write_user_feedback
__all__ = ["demo"]


def demo() -> None:
    query = "python asyncio 事件循环 并发"
    # 1) 结果被点击/采纳/复制/跳转（点击后上报，action 区分信号类型）
    demo_url = "https://www.python.org/"
    write_user_feedback(query, action="clicked", url=demo_url, tool="search_multi")
    time.sleep(0.1)
    write_user_feedback(query, action="adopted", url=demo_url, tool="search_multi")
    time.sleep(0.1)
    # 2) 显式满意度评分（1-5）+ 停留时长（秒）
    write_user_feedback(query, action="", url=demo_url,
                        explicit_score=4.0, stay_seconds=23.5,
                        tool="search_multi", source="desktop_gui_hook")
    # 3) 回放校验：当日该 query 的反馈信号是否落盘
    rep = replay(query)
    fb = [r for r in rep["hits"] if r.get("type") == "user_feedback"]
    print(f"[example] query={query!r} feedback_records={len(fb)}")
    for r in fb[:3]:
        print(f"   - action={r.get('action')!r} url={r.get('url')!r} "
              f"sat={r.get('satisfaction')}")
    print("[example] ok: write_user_feedback -> logs/<day>/search_events.jsonl")


if __name__ == "__main__":
    demo()
