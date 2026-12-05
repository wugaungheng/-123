# -*- coding: utf-8 -*-
"""武光衡「信息一元论 / 信息密度引力理论」——本地只读计算与循环推进工具。

来源：用户 2026-09-20 在 V8 聊天页提交的理论原文（作者：武光衡），
      原文归档于 data/chat_history_archive/chat_2026-09.jsonl 索引 852/853/856。

把该理论接入主链工具注册表，使主模型与演化引擎可直接调用：
  status      查看开关、循环档案与累积结论（只读）
  describe    理论公式与量纲说明（只读）
  self_check  解析求导 vs 数值求导一致性（只读）
  poisson     泊松方程残差检验（只读）
  signs       场强符号 / 转速可定义比例统计（只读）
  asymptotic  大 r / 小 r 渐近行为复核（只读）
  predictions 理论可检验预言清单（只读）
  scan        按 config 网格扫描 lam 并给出验证旗标（只读）
  cycle       真实推进一轮循环演化（写 memory/evolution/wuguangheng_theory/）

安全边界：纯 numpy 本地计算，零联网、零付费 API、不读凭据、不碰系统区；
          cycle 受 config.WUGUANGHENG_CYCLE_ENABLED 约束（默认 False，
          关闭时返回 skipped 且不写任何文件）。
"""

from __future__ import annotations

from typing import Any

from .registry import BaseTool
__all__ = ["WuguanghengTheoryTool"]


class WuguanghengTheoryTool(BaseTool):
    name = "wuguangheng_theory"
    description = (
        "武光衡「信息密度引力理论」计算与循环推进（纯本地，无联网）。"
        "action=status 看状态；describe 看公式；self_check 校验解析求导；"
        "poisson 泊松残差；signs 符号统计；asymptotic 渐近行为；"
        "predictions 可检验预言；scan 扫描 lam 网格；cycle 真实推进一轮演化。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "describe", "self_check", "poisson", "signs",
                         "asymptotic", "predictions", "scan", "cycle"],
                "description": "要执行的动作，默认 status（只读）",
            },
            "lam": {"type": "number",
                    "description": "理论参数 lam（米），默认 1e20"},
            "force": {"type": "boolean",
                      "description": "cycle 是否忽略开关强制推进，默认 false"},
        },
        "required": [],
    }

    def run(self, action: str = "status", lam: float = 1.0e20,
            force: bool = False) -> Any:
        from backend.evolution import wuguangheng_cycle as C
        from backend.theory import wuguangheng_information as T

        act = (action or "status").strip().lower()
        lam = float(lam or 1.0e20)
        if act == "status":
            return C.status()
        if act == "describe":
            return T.describe()
        if act == "self_check":
            return T.self_check(lam=lam)
        if act == "poisson":
            import numpy as np
            r = np.logspace(0.0, float(np.log10(lam)), 240)
            return T.poisson_residual(r, lam=lam)
        if act == "signs":
            return T.sign_statistics(lam=lam)
        if act == "asymptotic":
            return T.asymptotic_report(lam=lam)
        if act == "predictions":
            return T.predictions(lam=lam)
        if act == "scan":
            return T.scan_lambda(C._lambdas())
        if act == "cycle":
            return C.run_cycle(trigger="tool:wuguangheng_theory", force=bool(force))
        return {"error": "unknown action: " + str(action)}
