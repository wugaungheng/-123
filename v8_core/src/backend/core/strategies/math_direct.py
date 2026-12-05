# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：数学直通策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/math_direct.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging
import re




from typing import Any, Optional


__all__ = ["extract_math_expression", "try_math_direct"]

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None


logger = logging.getLogger("ire_agi.cognitive")

def extract_math_expression(host, text: str) -> Optional[str]:
    """从用户消息中提取数学表达式；非计算请求返回 None。"""
    if not text:
        return None
    if not re.search(r"\d|一二三四五六七八九十百千万亿", text):
        return None
    # 中文幂描述：X的N次方/平方/立方（须在"的"替换前处理）
    norm = re.sub(r"(\d+)\s*的\s*(\d+)\s*次方", r"\1**\2", text)
    norm = re.sub(r"(\d+)\s*的\s*平方", r"\1**2", norm)
    norm = re.sub(r"(\d+)\s*的\s*立方", r"\1**3", norm)
    norm = norm.replace("然后", " ").replace("接着", " ").replace("再减去", "-").replace("再乘以", "*").replace("再除以", "/").replace("再加上", "+")
    norm = norm.translate(host._CHAR_MAP)
    for zh, op in host._CHINESE_OP_MAP:
        norm = norm.replace(zh, op)
    norm = norm.replace("^", "**")
    # 整段即为纯数学表达式（如 "123+456*789"）直接认定；否则需含数学意图关键词
    compact = re.sub(r"\s+", "", norm)
    pure_expr = (
        bool(re.fullmatch(r"[0-9+\-*/%^().,%a-zA-Z]+", compact))
        and bool(re.search(r"[+\-*/%^]", compact))
        and bool(re.search(r"\d", compact))
    )
    if not pure_expr and not host._MATH_HINT_RE.search(text):
        return None
    candidates = re.findall(r"[0-9+\-*/%^().,a-zA-Z\s]+", norm)
    best = ""
    for cand in candidates:
        cand = cand.strip()
        if not cand:
            continue
        # 必须含运算符或函数调用，且至少含一个数字，才算计算表达式
        if not re.search(r"[+\-*/%^]", cand) and not re.search(r"[a-zA-Z]{2,}\(", cand):
            continue
        if not re.search(r"\d", cand):
            continue
        if cand.count("(") != cand.count(")"):
            continue
        if len(cand) > len(best):
            best = cand
    return best or None

def try_math_direct(host, user_message: str) -> Optional[str]:
    """检测数学计算请求，强制走 calculator 工具返回结果；非计算请求返回 None。"""
    expr = extract_math_expression(host, user_message)
    if not expr:
        return None
    # 复合任务例外：文本含文件/生成/整理等任务意图时交由任务闭环，
    # 避免“生成平方表保存到文件”这类请求被数学路由截胡
    if re.search(
        r"(生成|创建|新建|写入|文件|脚本|整理|归类|批量|下载|读取|制作|表格|报告|工作区|目录|转换)",
        user_message,
    ):
        compact = re.sub(r"\s+", "", user_message)
        if not re.fullmatch(r"[0-9+\-*/%^().,%a-zA-Z=]+", compact):
            return None
    try:
        entry = host.tools.call("calculator", {"expression": expr})
    except Exception as exc:  # noqa: BLE001
        logger.warning("强制计算失败: %s", exc)
        return None
    if not isinstance(entry, dict) or entry.get("status") != "ok":
        logger.warning("强制计算未成功: %s", entry)
        return None
    result = entry.get("result")
    if isinstance(result, dict) and "result" in result:
        value = result["result"]
    else:
        value = result
    if value is None:
        return None
    return f"计算结果：{expr} = {value}", value
