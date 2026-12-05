# -*- coding: utf-8 -*-
"""P2-3 多Agent自动编排 —— 主链接线桥（AutoDispatchBridge）

把认知层任务主链（cognitive._run_task_workflow）规划出的**线性步骤数组**
桥接到 AutoDispatcher 的多Agent自动编排，使 G4 能力「并行 / 流水 / 表决」
真正生效；同时保证失败、不可用时**自动降级回原本地工具路由**，主链路不中断。

职责边界（协同不越权）：
- 本桥只做「是否触发 + 步骤→任务树组装 + 调 AutoDispatcher + 结果回写/降级」；
- 不替代 TaskQueue.execute_steps 的本地工具路由 —— 未触发 / 降级时，
  调用方（cognitive）走原 _exec_steps 本地路径，行为与改造前完全一致（零回归）；
- team_factory 由外界注入（认知层从 subagent 工具的 SubAgentManager 构建），
  便于独立自测注入 mock 子代理；本模块不反向依赖 cognitive。

[武光衡(WGH)智能体系列兼容] 本桥不直接引用子代理显示名；当 team_factory 注入
SubAgentManager 时，组装的 AgentTeam 通过 subagent_manager 的 WGH 专业角色域
（file/system/app/browser/search/main）自动创建「武光衡(WGH)××智能体」，
未触发/降级时仍走原本地工具路由，主链行为与改造前完全一致。

触发策略：
- 总开关 enabled（对应 config.ENABLE_AUTO_DISPATCH，默认关）；
- 节点门：步骤数 N >= min_nodes（默认 3，1-2 步简单任务不触发，走本地）；
- 上限门：N > max_nodes（默认 20）不触发（防失控）；
- team_factory 不可用（无 SubAgentManager）时不触发。
满足门槛即触发：批量意图消息（分别/逐个/并行…）组**并行组**（parallel_group=p1，
真并行分发到多子Agent）；否则保留原步骤顺序组成**串行依赖链**（逐层 pipeline）。

降级熔断：
- dispatch_tree 构造/调用抛异常 → 返回 mode="fallback"，调用方走本地；
- 分发后存在 failed/skipped/pending（workflow_done=False）→ 返回 mode="fallback"，
  调用方走本地整树重跑，保证确定性（不采信局部不完整结果）；
- 调用方见 fallback / None 一律走原 _exec_steps，主链路不崩。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional

# ── [V8-VARIANT e29907207_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29907207_probe_60
    import time as _v8_time_e29907207_probe_60
    _V8_T0_e29907207_probe_60 = _v8_time_e29907207_probe_60.monotonic()
    _V8_BUDGET_e29907207_probe_60 = 60.0

    def _v8_report_e29907207_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29907207_probe_60.monotonic() - _V8_T0_e29907207_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29907207_probe_60) and _used > _V8_BUDGET_e29907207_probe_60
        print("[V8-VARIANT e29907207_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29907207_probe_60, _over), flush=True)

    _v8_atexit_e29907207_probe_60.register(_v8_report_e29907207_probe_60)
except Exception:  # noqa: BLE001
    pass


__all__ = ["AutoDispatchBridge"]

try:  # noqa: SIM105
    from ..agents.auto_dispatcher import AutoDispatcher
    from .task_planner import ST_DONE, ST_FAILED, ST_SKIPPED, TaskNode, TaskTree
except Exception:  # noqa: BLE001
    AutoDispatcher = None  # type: ignore[assignment]
    ST_DONE, ST_FAILED, ST_SKIPPED = "done", "failed", "skipped"
    TaskNode = TaskTree = None  # type: ignore[assignment]

logger = logging.getLogger("ire_agi.auto_dispatch_bridge")

# 批量/并列意图 → 组装并行组（多子Agent真并行）；否则串行依赖链（逐层 pipeline）
_BATCH_RE = re.compile(
    r"(分别|逐个|每一个|每个|每一|逐条|并行|同时|批量|全部|所有|各[自种份])",
    re.IGNORECASE,
)

# 自动分发团队名
_DEFAULT_TEAM_NAME = "auto_team"


def _has_batch_intent(text: str) -> bool:
    """是否含并列/批量意图：决定任务树组并行组而非串行链。"""
    if not text:
        return False
    try:
        result = _BATCH_RE.search(text) or False
        return bool(result)
    except AttributeError:
        return False


class AutoDispatchBridge:
    """P2-3 主链接线桥：判定 → 步骤→任务树 → AutoDispatcher 分发 → 回写 / 降级。"""

    def __init__(
        self,
        *,
        enabled: bool = False,
        team_factory: Optional[Callable[[str, List[Any], str], Any]] = None,
        generate_fn: Optional[Callable[[str], str]] = None,
        min_nodes: int = 3,
        max_nodes: int = 20,
        cancel_event: Optional[Any] = None,
    ) -> None:
        self.enabled = bool(enabled)
        self._team_factory = team_factory
        self._gen = generate_fn
        self.min_nodes = max(2, int(min_nodes or 3))
        self.max_nodes = max(self.min_nodes, int(max_nodes or 20))
        self.last_report: Optional[Dict[str, Any]] = None
        # 停止键补强（2026-09-14）：共享取消事件注入点（可为 None，None 时运行时
        # 延迟回退 backend.api.server._TASK_CANCEL_EVT，与 desktop_gui /
        # server.py /api/chat/stop 共用同一信号源，见 _shared_cancel_evt）。
        self.cancel_event = cancel_event

    # ------------------------------------------------------------------
    # 停止键补强（2026-09-14）：与 task_planner.TaskQueue 同一信号源/同一语义
    # ------------------------------------------------------------------
    def _shared_cancel_evt(self) -> Optional[Any]:
        """取共享取消事件：优先本实例注入事件；否则延迟解析与 desktop_gui /
        server.py /api/chat/stop 共用的共享事件 backend.api.server._TASK_CANCEL_EVT
        （运行时读取而非构造快照）。无 server 模块返回 None（取消不可用零回归）。"""
        evt = getattr(self, "cancel_event", None)
        if evt is not None:
            return evt
        try:
            from backend.api.server import _TASK_CANCEL_EVT as _evt
            return _evt
        except Exception:  # noqa: BLE001
            return None

    def _stop_requested(self) -> bool:
        """分发编排取消检查：共享取消事件置位即视为用户请求停止。"""
        evt = self._shared_cancel_evt()
        try:
            return bool(evt is not None and evt.is_set())
        except Exception:  # noqa: BLE001
            return False

    def _stopped_report(self) -> Dict[str, Any]:
        """取消置位时的分发结果：dispatched 语义 + "用户已停止"注入，供认知层
        直接采纳（不再启动子Agent、不再触发本地重跑）；文本不含"失败"字样，
        故上游失败补救循环不会误触发重规划（与 task_planner 停止语义一致）。"""
        t0 = getattr(self, "_try_t0", None)
        self.last_report = {
            "mode": "dispatched",
            "cancelled": True,
            "reason": "user_stop",
            "node_count": 0,
            "teams_used": 0,
            "retry_count": 0,
            "downgrade_count": 0,
            "cost_s": round(time.time() - t0, 3) if t0 else 0.0,
            "tree": None,
            "dispatcher_result": None,
            "step_results": ["用户已停止任务（收到停止信号，自动分发已中止后续节点执行）"],
            "logs": [{
                "tool": "__cancel__", "arguments": {},
                "status": "cancelled",
                "result": {"cancelled": True, "cancelled_at": round(time.time(), 3)},
            }],
        }
        return self.last_report

    # ------------------------------------------------------------------
    # 主入口：调用方可安全忽略返回值（None / fallback → 走本地工具路由）
    # ------------------------------------------------------------------
    def try_dispatch(
        self,
        user_message: str,
        tool_names: Optional[List[str]] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        history: str = "",
        extra_ctx: str = "",
    ) -> Optional[Dict[str, Any]]:
        """尝试把规划步骤接入自动分发。

        返回：
        - None                → 未触发（开关关 / 无团队工厂 / 步骤不足 / 上限拦截），走本地；
        - {"mode": "dispatched", ...} → 分发全部成功，结果已回写（step_results/logs）；
        - {"mode": "fallback", ...}   → 分发已尝试但失败/部分失败，调用方必须走本地。
        """
        self.last_report = None
        if not self.enabled or self._team_factory is None:
            return None
        if AutoDispatcher is None or TaskNode is None or TaskTree is None:
            logger.warning("自动分发不可用：AutoDispatcher/TaskTree 导入失败")
            return None
        steps = list(steps or [])
        if len(steps) < 2:
            return None  # 单步/空规划：绝不触发，走本地零回归
        if len(steps) < self.min_nodes:
            return None  # 简单任务（步骤数不足阈值）：走本地
        if len(steps) > self.max_nodes:
            return None  # 节点过多：防失控，走本地

        tree = self._build_tree(user_message, steps)
        if tree is None or len(tree.nodes) < self.min_nodes:
            return None

        # 停止键补强（2026-09-14）：任务树已构建但尚未开始分发时，若取消已置位
        # 则直接返回"用户已停止"结果（dispatched 语义），不再启动子Agent分发，
        # 不触发本地重跑 / 失败重规划（文本不含"失败"字样）。
        if self._stop_requested():
            logger.info("停止键已置位，自动分发未启动（用户已停止任务）")
            return self._stopped_report()

        # 实际分发（AutoDispatcher 内部自带失败重试与整组降级逐节点 pipeline）
        t0 = time.time()
        self._try_t0 = t0
        try:
            dispatcher = AutoDispatcher(
                team_factory=self._team_factory,
                generate_fn=self._gen,
                cancel_event=self._shared_cancel_evt(),
            )
            result = dispatcher.dispatch_tree(
                tree, team_name=_DEFAULT_TEAM_NAME,
            )
        except Exception as exc:  # noqa: BLE001
            self.last_report = {
                "mode": "fallback",
                "reason": f"dispatch_raise:{exc}",
                "cost_s": round(time.time() - t0, 2),
            }
            logger.warning("自动分发整体异常，降级回本地工具路由: %s", exc)
            return self.last_report

        # 停止键补强（2026-09-14）：分发过程中取消被置位（dispatcher 主循环 /
        # 组编排检测到），透传"用户已停止"结果；不当作分发失败降级（避免认知层
        # 把取消误判为失败而陷入本地重跑 / 失败重规划）。
        if result.get("cancelled"):
            logger.info("自动分发检测到停止信号，已中止后续节点分发（用户已停止任务）")
            return self._stopped_report()

        done = bool(result.get("workflow_done"))
        if not done:
            # 分发有 failed/skipped/pending → 强一致降级：整体回本地重跑
            self.last_report = {
                "mode": "fallback",
                "reason": "dispatch_partial_or_failed",
                "failed": result.get("failed") or [],
                "skipped": result.get("skipped") or [],
                "nodes": result.get("nodes") or {},
                "cost_s": round(time.time() - t0, 2),
            }
            logger.warning("自动分发未全部完成（failed=%s, skipped=%s），降级回本地工具路由",
                           self.last_report["failed"], self.last_report["skipped"])
            return self.last_report

        step_results, logs = self._assemble(tree)
        self.last_report = {
            "mode": "dispatched",
            "node_count": len(tree.nodes),
            "teams_used": result.get("teams_used"),
            "retry_count": result.get("retry_count") or 0,
            "downgrade_count": result.get("downgrade_count") or 0,
            "cost_s": round(time.time() - t0, 2),
            "tree": tree,
            "dispatcher_result": result,
            "step_results": step_results,
            "logs": logs,
        }
        return self.last_report

    # ------------------------------------------------------------------
    # 步骤数组 → 任务树（批量意图组并行组，否则串行依赖链）
    # ------------------------------------------------------------------
    def _build_tree(
        self, user_message: str, steps: List[Dict[str, Any]]
    ) -> Optional[TaskTree]:
        tree = TaskTree(goal=(user_message or "").strip()[:200])
        batch = _has_batch_intent(user_message)
        prev: Optional[str] = None
        for idx, step in enumerate(steps, 1):
            nid = f"n{idx}"
            node = TaskNode(
                node_id=nid,
                goal=str(step.get("goal") or "").strip() or f"步骤{idx}",
                description=str(step.get("goal") or "").strip() or f"步骤{idx}",
                tool=str(step.get("tool") or ""),
                arguments=dict(step.get("arguments") or {}),
                deps=set(),
                parallel_group="p1" if batch else "",
            )
            if not batch and prev:
                node.deps.add(prev)  # 保留主链顺序语义（串行链，逐层 pipeline）
            tree.add(node)
            prev = nid
        tree.validate()
        return tree

    # ------------------------------------------------------------------
    # 回写 → 主链兼容结构（step_results 文本 / logs 条目）
    # ------------------------------------------------------------------
    def _assemble(self, tree: TaskTree) -> tuple[List[str], List[Dict[str, Any]]]:
        step_results: List[str] = []
        logs: List[Dict[str, Any]] = []
        for nid in tree.topological_order():
            node = tree.nodes[nid]
            out = node.output or {}
            if node.status == ST_DONE:
                text = str(out.get("agent_result")
                           or out.get("pipeline_output")
                           or out.get("consensus_winner")
                           or out)[:800]
                step_results.append(f"节点{nid}[{node.goal}]: 完成 -> {text}")
            elif node.status == ST_FAILED:
                step_results.append(
                    f"节点{nid}[{node.goal}]: 失败({str(out.get('error') or out)[:120]})")
            else:  # SKIPPED
                step_results.append(f"节点{nid}[{node.goal}]: 已跳过（前置依赖失败）")
            logs.append({
                "tool": node.tool or "subagent",
                "arguments": dict(node.arguments or {}),
                "status": "ok" if node.status == ST_DONE else "error",
                "result": dict(out),
            })
        return step_results, logs
