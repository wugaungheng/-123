# -*- coding: utf-8 -*-
"""P2-5 认知核心解耦：记忆沉淀策略实现。

由 cognitive.py 对应方法【逐字节迁移】而来（见 p2_5_build.py），
第一个形参 host 即 CognitiveCore 实例（原 self）；函数体逻辑与原方法完全一致。
由 cognitive.py 的 _run_strategy 按 skills/cognitive_strategies/memory_store.yaml
描述的 module/func 反射执行（按需加载技能）。
"""

from __future__ import annotations

import logging
import re

import json


from typing import Any, Optional


__all__ = ["try_memory_store_direct"]

try:
    from ...security import remote_guard  # noqa: E402 ; 与 cognitive.py 一致降级 None
except Exception:  # noqa: BLE001
    remote_guard = None


logger = logging.getLogger("ire_agi.cognitive")

def try_memory_store_direct(
    host, text: str
) -> Optional[tuple[str, list[dict[str, Any]]]]:
    """记忆写入/记忆系统测试强制直通：真实调用 knowledge_self_repair add。

    命中"记住/存储/记忆系统测试"且能从消息中提取到事实 KV 时，代码层逐条写入
    事实库并回显 JSON，失败如实说明（含“记忆系统不可用”仅由真实失败触发），
    禁止模型以纯文本计划冒充工具执行。
    """
    if remote_guard is not None and remote_guard.is_remote():
        # 远程受限：写长期记忆会改变系统内部状态，禁止直通
        return None
    if not text or len(text.strip()) < 4:
        return None
    if not host._MEMORY_STORE_RE.search(text):
        return None
    # 纯检索类（"你还记得吗/之前聊过什么"）交给 _try_memory_direct，这里只收写入意图
    if re.search(
        r"(?:你还记得|你还记不记得|你记得.*吗|记得我们|记得你|回忆|回想)"
        r".{0,20}?(?:吗|么|？|\?)?$",
        text.strip(),
        re.IGNORECASE,
    ):
        return None
    claims = [
        m.group(0).strip().strip("\"'“”")
        for m in host._MEMORY_KV_SINGLE_RE.finditer(text)
        if m.group(0) and m.group(0).strip().strip("\"'“”")
    ]
    if not claims:
        # 无明显 KV，但存在明确“记住：xxx”式整句，尝试整段作为一条事实
        m = re.search(
            r"(?:记住|记一下|Remember)\s*[:：]?\s*(.+)$",
            text.strip(),
            re.IGNORECASE,
        )
        if m:
            claim = m.group(1).strip().strip("\"'“”")
            if claim:
                claims = [claim]
    if not claims:
        return None
    logs: list[dict[str, Any]] = []
    stored: list[str] = []
    failed: list[str] = []
    for i, claim in enumerate(claims[:8]):
        try:
            entry = host.tools.call("knowledge_self_repair", {
                "action": "add",
                "claim": claim,
                "confidence": 0.9,
                "category": "user_info" if i == 0 else "general",
            })
            logs.append(entry)
            res = entry.get("result") or {}
            if entry.get("status") == "ok" and (not isinstance(res, dict) or res.get("success") is not False):
                stored.append(claim)
            else:
                reason = ""
                if isinstance(res, dict):
                    reason = str(res.get("reason") or res.get("result") or "")[:200]
                failed.append(f"{claim}（{reason or '工具返回失败'}）")
        except Exception as exc:  # noqa: BLE001
            logs.append({"tool": "knowledge_self_repair", "status": "error",
                         "result": {"error": str(exc)}})
            failed.append(f"{claim}（{exc}）")
    if stored and not failed:
        lines = ["已通过 knowledge_self_repair 工具写入内部记忆，JSON 输出如下：", "{"]
        for j, c in enumerate(stored):
            comma = "," if j < len(stored) - 1 else ""
            lines.append(f'  "fact{j + 1}": "{c}"{comma}')
        lines.append("}")
        lines.append("（以上事实已存入 knowledge_facts.json，可继续追问验证）")
        return "\n".join(lines), logs
    # 全部失败或部分失败：如实报告，禁止谎报成功
    parts = []
    if stored:
        parts.append("已存入：" + "；".join(stored))
    parts.append("记忆系统不可用：" + "；".join(failed[:5]))
    return "；".join(parts), logs
