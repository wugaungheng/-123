# -*- coding: utf-8 -*-
"""统一认知中枢（Cognitive Hub）——V8 整合升级·阶段5。

把 V8 的三大认知子系统整合到统一状态机：
  1. 意识熵 3.0（core/entropy.ConsciousnessEntropy）—— 本体意识熵 S_c；
  2. 意识熵 2.0 理论耦合（calculate_coupling）—— 理论层 beta/gamma 参与运行时；
  3. 具身熵（tools/embodied_entropy.EmbodiedEntropyTool）—— 执行侧熵 E_b；
  4. WGH 智能体（evolution/wuguangheng_cycle.run_cycle）—— 目标循环推进；
  5. 事件总线（core/event_bus.EventBus）—— 子模块协作与事件回放。

主循环 run_cycle(user_input) 统一编排「感知 → 认知 → 决策 → 执行 → 反馈」，
各环节失败均不阻断主循环（返回 error 标记），保持与原认知链路兼容。

本文件为新增文件，不改动任何既有代码；cognitive.py 仅做可选钩子接入。
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from backend.core.event_bus import EventBus
__all__ = ["WGHAgent", "CognitiveHub"]

# 延迟导入（避免模块级耦合）：意识熵 / 具身熵 / WGH 均在方法内导入，
# 保证 cognitive_hub 可在最小依赖下被 import。


class WGHAgent:
    """WGH 智能体薄封装：以 wuguangheng_cycle.run_cycle 为执行内核。

    链路可用性判定：只要内核调用未抛异常即认为 WGH 正常（内部开关关闭时
    内核返回 skipped，属于受控行为，不视为故障）。
    """

    def __init__(self, event_bus: Optional[EventBus] = None) -> None:
        self.event_bus = event_bus
        self._last: Dict[str, Any] = {}

    def process(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """推进一轮 WGH 循环（trigger=cognitive_hub）。"""
        try:
            from backend.evolution.wuguangheng_cycle import run_cycle
            res = run_cycle(trigger="cognitive_hub")
            self._last = {"ok": True, "result": res,
                          "trigger": "cognitive_hub"}
        except Exception as exc:  # noqa: BLE001
            self._last = {"ok": False,
                          "error": f"{type(exc).__name__}: {exc}"}
        if self.event_bus is not None:
            try:
                self.event_bus.publish("wgh.process", {
                    "ok": bool(self._last.get("ok")),
                    "user_input_len": len(user_input or ""),
                })
            except Exception:  # noqa: BLE001
                pass
        return self._last

    @property
    def last_result(self) -> Dict[str, Any]:
        return self._last


class CognitiveHub:
    """统一认知中枢：感知 → 认知 → 决策 → 执行 → 反馈。

    run_cycle(user_input=None) 为统一入口，返回结构化结果：
        {ok, entropy, coupling, embodied_eb, wgh, events_published,
         experience, cycle_ts}
    """

    def __init__(self, event_bus: Optional[EventBus] = None,
                 verbose: bool = False) -> None:
        self.verbose = verbose
        self.event_bus = event_bus or EventBus()
        self.entropy_engine = None       # 懒加载
        self.embodied_entropy = None     # 懒加载
        self.wgh_agent = WGHAgent(event_bus=self.event_bus)
        self._cycles = 0

    # ------------------------------------------------------------------
    # 子模块懒加载
    # ------------------------------------------------------------------
    def _ensure_entropy(self) -> Any:
        if self.entropy_engine is None:
            from backend.core.entropy import ConsciousnessEntropy
            self.entropy_engine = ConsciousnessEntropy()
        return self.entropy_engine

    def _ensure_embodied(self) -> Any:
        if self.embodied_entropy is None:
            from backend.tools.embodied_entropy import EmbodiedEntropyTool
            self.embodied_entropy = EmbodiedEntropyTool()
        return self.embodied_entropy

    # ------------------------------------------------------------------
    # 感知层
    # ------------------------------------------------------------------
    def perceive(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """感知层：具身熵 E_b（执行侧）+ 意识熵 3.0 状态快照。"""
        embodied: Dict[str, Any] = {}
        try:
            tool = self._ensure_embodied()
            embodied = tool.run(source="execution")
        except Exception as exc:  # noqa: BLE001
            embodied = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        self.event_bus.publish("hub.perceive", {
            "stage": "perceive",
            "embodied_eb": float(embodied.get("eb", 0.0) or 0.0),
            "embodied_ok": bool(embodied.get("available", True)),
        })
        return embodied

    # ------------------------------------------------------------------
    # 认知层
    # ------------------------------------------------------------------
    def cognize(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """认知层：意识熵 3.0 采样 + 2.0 理论耦合计算。"""
        entropy = self._ensure_entropy()
        text = str(user_input or "cognitive_hub cycle heartbeat unified")
        try:
            sc = entropy.update(response_text=text, query=user_input)
        except Exception as exc:  # noqa: BLE001
            sc = 0.0
            self.event_bus.publish("hub.cognize",
                                   {"stage": "cognize", "ok": False,
                                    "error": type(exc).__name__})
        try:
            coupling = entropy.calculate_coupling()
        except Exception as exc:  # noqa: BLE001
            coupling = {"ok": False, "error": type(exc).__name__}
        self.event_bus.publish("hub.cognize", {
            "stage": "cognize",
            "sc": float(sc or 0.0),
            "coupling_ok": bool(coupling.get("ok")),
            "sc_theory2": float(coupling.get("coupling", {}).get("sc_theory2", 0.0)),
        })
        return {"sc": float(sc or 0.0), "coupling": coupling}

    # ------------------------------------------------------------------
    # 决策层
    # ------------------------------------------------------------------
    def decide(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """决策层：WGH 智能体推进。"""
        # [P3-20261107] 阶段事件自证：decide 阶段真实发生时落盘，供事件源自动发现
        self.event_bus.publish("hub.decide", {
            "stage": "decide",
            "user_input": str(user_input or "")[:160],
        })
        res = self.wgh_agent.process(user_input)
        return res

    # ------------------------------------------------------------------
    # 执行层
    # ------------------------------------------------------------------
    def execute(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """执行层：真实工具调用（具身熵取数，作为本轮执行样本）。"""
        try:
            tool = self._ensure_embodied()
            result = tool.run(source="execution")
            ok = True
        except Exception as exc:  # noqa: BLE001
            result = {"error": f"{type(exc).__name__}: {exc}"}
            ok = False
        self.event_bus.publish("hub.execute", {"stage": "execute", "ok": ok})
        return {"ok": ok, "result": result}

    # ------------------------------------------------------------------
    # 反馈层
    # ------------------------------------------------------------------
    def register_stage(self, stage: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """登记一次真实阶段事件（P6 · 2026-11-07）：事件名 hub.<stage>，payload 带 stage 自证字段。

        主链路（对话/工具/记忆）每轮真实发生的环节，由调用方把真实量化值登记进
        事件总线，使六阶段事件源拥有真实数据；不空跑主循环、不臆造数值。
        阶段合法性取自本类公有可调用成员的动态集合（无白名单、无硬映射）。
        """
        import inspect as _inspect  # noqa: E402  局部导入，避免模块级副作用

        name = str(stage or "").strip()
        allowed = set()
        for _n in dir(type(self)):
            if _n.startswith("_"):
                continue
            _fn = getattr(type(self), _n, None)
            if not callable(_fn):
                continue
            try:
                _sig = _inspect.signature(_fn)
            except (TypeError, ValueError):
                continue
            _req = [q for q in _sig.parameters.values()
                    if q.default is _inspect.Parameter.empty
                    and q.name not in ("self", "cls")
                    and q.kind in (q.POSITIONAL_OR_KEYWORD, q.KEYWORD_ONLY)]
            # 必填参数本身就是阶段名（登记接口自身）的成员不是阶段
            if any(str(q.name).strip().lower() in ("stage", "phase", "mode", "step")
                   for q in _req):
                continue
            allowed.add(_n)
        if not name or name not in allowed:
            return {"ok": False, "error": "unknown_stage", "stage": name}
        body: Dict[str, Any] = dict(payload or {})
        body["stage"] = name
        try:
            self.event_bus.publish("hub." + name, body)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "stage": name}
        return {"ok": True, "event": "hub." + name, "stage": name}

    def precipitate_experience(self, cycle_result: Dict[str, Any]) -> Dict[str, Any]:
        """反馈层：将本轮中枢循环沉淀为经验记忆（真实落盘，失败不阻断）。"""
        # [P3-20261107] 阶段事件自证：沉淀经验阶段真实发生
        self.event_bus.publish("hub.precipitate", {
            "stage": "precipitate_experience",
            "cycle_ok": bool(cycle_result),
        })
        try:
            from backend.evolution.experience_memory import ExperienceMemory
            mem = ExperienceMemory(verbose=False)
            added = mem.add_experience({
                "task": "cognitive_hub.cycle",
                "domain": "cognitive_hub",
                "tool_used": "cognitive_hub.run_cycle",
                "task_description": (
                    f"认知中枢统一循环第 {self._cycles + 1} 轮："
                    f"sc={cycle_result.get('sc', 0.0):.4f}, "
                    f"eb={cycle_result.get('embodied_eb', 0.0):.4f}"),
                "final_result": "成功",
                "success": True,
                "sc_value": float(cycle_result.get("sc", 0.0) or 0.0),
            }, source="cognitive_hub")
            return {"ok": True, "added": added}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------------
    # 统一主循环
    # ------------------------------------------------------------------
    def run_cycle(self, user_input: Optional[str] = None) -> Dict[str, Any]:
        """主循环：感知 → 认知 → 决策 → 执行 → 反馈。

        返回 {ok, entropy, coupling, embodied_eb, wgh, events_published,
         experience, cycle_ts}。wgh 为 True 表示 WGH 链路正常调用。
        """
        t0 = time.time()
        self._cycles += 1
        # 1. 感知
        embodied = self.perceive(user_input)
        # 2. 认知
        cogn = self.cognize(user_input)
        # 3. 决策
        wgh = self.decide(user_input)
        # 4. 执行
        exec_r = self.execute(user_input)
        # 5. 反馈
        cycle_result = {
            "sc": cogn.get("sc", 0.0),
            "embodied_eb": float(embodied.get("eb", 0.0) or 0.0),
        }
        exp = self.precipitate_experience(cycle_result)

        self.event_bus.publish("hub.cycle", {
            "stage": "run_cycle",
            "cycle": self._cycles,
            "sc": cogn.get("sc", 0.0),
            "wgh_ok": bool(wgh.get("ok")),
            "exec_ok": bool(exec_r.get("ok")),
        })
        events_n = len(self.event_bus.events())
        return {
            "ok": True,
            "entropy": float(cogn.get("sc", 0.0) or 0.0),
            "coupling": cogn.get("coupling", {}),
            "embodied_eb": float(embodied.get("eb", 0.0) or 0.0),
            "embodied_available": bool(embodied.get("available", False)),
            "wgh": bool(wgh.get("ok")),
            "wgh_detail": wgh,
            "exec": exec_r,
            "events_published": events_n,
            "experience": exp,
            "cycle": self._cycles,
            "cycle_ts": time.time(),
            "duration_s": round(time.time() - t0, 4),
        }
