# -*- coding: utf-8 -*-
"""
P2-3 多Agent自动编排 —— 自动分发器（AutoDispatcher）

职责：
- 把 task_planner 的任务树（TaskTree）就绪节点自动分发给多子Agent协作执行：
    * parallel  ：同一 parallel_group / 多个相互独立的就绪节点
                  → AgentTeam.parallel  多角色/多任务真正并行分发
    * pipeline  ：顺序依赖链（单链就绪，依赖前置已产出）
                  → AgentTeam.pipeline  Planner→Coder→Reviewer 链式执行
    * consensus ：同一目标多方案（parallel_group 以 consensus/vote/方案 命名，
                  或节点标记多方案）→ AgentTeam.consensus 多角色表决归并
- 统一回收各协作模式结果并回写任务树节点 output/status；
- 失败子任务支持重试（node.retries < max_retries 回炉重分发）与降级
  （整组运行异常时降级为逐节点 pipeline 单跑）。

依赖约束（协同不越权，自包含可独立自测）：
- 本模块 import backend.agent.task_planner（TaskTree / TaskNode / 状态常量）与
  backend.agents.subagent_manager（AgentRole），不反向依赖 cognitive；
- AgentTeam 通过 __init__ 注入的 team_factory 回调创建（便于单测注入 mock）。

职责边界：
- 本文件只做“任务树节点 ↔ 子Agent协作模式”的编排与结果回收，
  不代替 TaskQueue.run 的本地工具路由（二者互补，TaskQueue 保持默认行为）。
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional

from ..agent.task_planner import (
    ST_DONE,
    ST_FAILED,
    ST_PENDING,
    ST_SKIPPED,
    TaskNode,
    TaskTree,
)
from .subagent_manager import AgentRole

# ── [V8-VARIANT e29912436_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912436_probe_60
    import time as _v8_time_e29912436_probe_60
    _V8_T0_e29912436_probe_60 = _v8_time_e29912436_probe_60.monotonic()
    _V8_BUDGET_e29912436_probe_60 = 60.0

    def _v8_report_e29912436_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912436_probe_60.monotonic() - _V8_T0_e29912436_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912436_probe_60) and _used > _V8_BUDGET_e29912436_probe_60
        print("[V8-VARIANT e29912436_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912436_probe_60, _over), flush=True)

    _v8_atexit_e29912436_probe_60.register(_v8_report_e29912436_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["AutoDispatcher"]

logger = logging.getLogger("ire_agi.auto_dispatcher")

# P2-4 失败闭环学习：惰性接入失败事件记录器（failure_recorder）。
# 记录器缺失时静默跳过，不改变既有编排行为；保持 agents 与 evolution 零强耦合。
try:  # noqa: SIM105
    from backend.evolution.failure_recorder import record_failure as _record_failure
except Exception:  # noqa: BLE001
    _record_failure = None


def _notify_failure(**event: Any) -> None:
    """向失败教训库上报一次失败事件（None 安全、异常吞掉）。"""
    if _record_failure is None:
        return
    try:
        _record_failure(event)
    except Exception:  # noqa: BLE001
        logger.warning("失败事件上报被忽略: %s", event.get("failure_type"))

# parallel_group 命名识别：consensus/vote/方案/表决 → 表决集；parallel/并行/p<数字> → 并行组
_CONSENSUS_RE = re.compile(r"(consensus|vote|表决|多方案|方案集)", re.IGNORECASE)
_PARALLEL_RE = re.compile(r"^(parallel|并行|p\d+)$", re.IGNORECASE)

# 各协作模式对应的角色组成
_ROLES_PARALLEL = [AgentRole.EXECUTOR, AgentRole.CODER, AgentRole.RESEARCHER]
_ROLES_PIPELINE = [AgentRole.PLANNER, AgentRole.CODER, AgentRole.REVIEWER]
_ROLES_CONSENSUS = [
    AgentRole.EXECUTOR, AgentRole.CODER, AgentRole.REVIEWER,
    AgentRole.CRITIC, AgentRole.RESEARCHER,
]


class AutoDispatcher:
    """任务树 → 多子Agent自动编排分发器。

    注入：
    - team_factory(team_name, roles, task) -> AgentTeam：
      按协作模式创建/复用 AgentTeam，需具备 parallel / pipeline / consensus 方法；
    - generate_fn(prompt) -> str：可选，LLM 文本生成（共识降级/路由辅助）。
    """

    PARALLEL = "parallel"
    PIPELINE = "pipeline"
    CONSENSUS = "consensus"

    def __init__(
        self,
        team_factory: Callable[[str, List[AgentRole], str], Any],
        generate_fn: Optional[Callable[[str], str]] = None,
        node_max_retries: int = 2,
        cancel_event: Optional[Any] = None,
    ) -> None:
        self._team_factory = team_factory
        self._gen = generate_fn
        self.node_max_retries = int(node_max_retries or 2)
        self.execution_log: List[dict] = []
        # 停止键补强（2026-09-14）：注入的共享取消事件可为 None，None 时运行时
        # 延迟回退 backend.api.server._TASK_CANCEL_EVT（与 desktop_gui /
        # server.py /api/chat/stop 共用同一信号源，见 _shared_cancel_evt），
        # 注入时机先后不影响生效。
        self.cancel_event = cancel_event

    # ------------------------------------------------------------------
    # 停止键补强（2026-09-14）：与 task_planner.TaskQueue 同一信号源/同一语义
    # ------------------------------------------------------------------
    def _shared_cancel_evt(self) -> Optional[Any]:
        """取共享取消事件：优先本实例注入的事件；否则延迟解析与 desktop_gui /
        server.py /api/chat/stop 共用的共享事件 backend.api.server._TASK_CANCEL_EVT
        （运行时读取而非构造快照）。无 server 模块（独立单测/裸调用）时返回 None，
        取消不可用但零回归（与 task_planner 补强完全一致）。
        """
        evt = getattr(self, "cancel_event", None)
        if evt is not None:
            return evt
        try:
            from backend.api.server import _TASK_CANCEL_EVT as _evt
            return _evt
        except Exception:  # noqa: BLE001
            return None

    def _stop_requested(self) -> bool:
        """分发/组编排/重试循环取消检查：共享取消事件置位即视为用户请求停止。"""
        evt = self._shared_cancel_evt()
        try:
            return bool(evt is not None and evt.is_set())
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------
    # 模式选择（纯函数，便于独立单测）
    # ------------------------------------------------------------------
    @classmethod
    def select_mode(cls, nodes: List[TaskNode]) -> str:
        """按节点 parallel_group / 数量判定协作模式。"""
        if not nodes:
            return cls.PARALLEL
        groups = [n.parallel_group for n in nodes if n.parallel_group]
        if any(_CONSENSUS_RE.search(g) for g in groups):
            return cls.CONSENSUS
        if groups or len(nodes) > 1:
            return cls.PARALLEL
        return cls.PIPELINE

    # ------------------------------------------------------------------
    # 统一 envelope 包装（动态通用接口层 · 阶段二）
    # 在 dispatch 既有字段（task_id/workflow_done/nodes/execution_log…）
    # 基础上叠加 version/ok/status/error/result/meta，内部执行逻辑不变。
    # ------------------------------------------------------------------
    @staticmethod
    def _wrap_env(payload: Dict[str, Any], code: int = 0, message: str = "") -> Dict[str, Any]:
        ok = bool(payload.get("workflow_done", True))
        if payload.get("cancelled"):
            ok = False
            code = 2004
            message = message or "任务被用户取消（cancelled）"
        elif not ok:
            code = 2002
            message = message or "任务树分发未完成"
        result = payload.get("result", payload)
        env = {
            "version": 1,
            "ok": ok,
            "status": "ok" if ok else "error",
            "error": {"code": code, "message": message, "details": {}},
            "result": result,
            "meta": {"owner": "auto_dispatcher", "component": "dispatch_tree", "kind": "dispatch"},
        }
        merged = dict(payload)
        merged.update(env)
        return merged

    # ------------------------------------------------------------------
    # 整树分发（核心入口）
    # ------------------------------------------------------------------
    def dispatch_tree(
        self,
        tree: TaskTree,
        team_name: str = "auto_team",
        parallel: Optional[bool] = None,
        persist_fn: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """按拓扑依赖把任务树所有节点自动分发给多子Agent，并回写结果。

        停止键补强（2026-09-14）：分发入口统一把共享取消事件挂载到全局
        code_exec._GLOBAL_CANCEL_EVENT（与 task_planner.execute_steps 同模式、
        同信号源），使子Agent / 降级 pipeline 内执行 code_exec 的长时子进程在
        取消置位后数秒内 terminate；分发结束（含异常）恢复原状。自包含兜底：
        缺模块 / 无事件时静默降级，行为不变（不影响既有调用方）。
        """
        payload = self._dispatch_core(tree, team_name, parallel, persist_fn)
        return self._wrap_env(payload)

    def _dispatch_core(
        self,
        tree: TaskTree,
        team_name: str,
        parallel: Optional[bool],
        persist_fn: Optional[Callable[[], None]],
    ) -> Dict[str, Any]:
        """（内部）带取消事件挂载的真正分发执行核心。"""
        _ce_mod = _prev_ce_evt = _shared_ce_evt = None
        try:
            from ..tools import code_exec as _ce_mod
            _prev_ce_evt = getattr(_ce_mod, "_GLOBAL_CANCEL_EVENT", None)
            _shared_ce_evt = self._shared_cancel_evt()
            if _shared_ce_evt is not None:
                _ce_mod.set_global_cancel_event(_shared_ce_evt)
        except Exception:  # noqa: BLE001
            _ce_mod = None
        try:
            return self._dispatch_tree_inner(tree, team_name, parallel, persist_fn)
        finally:
            if _ce_mod is not None:
                try:
                    _ce_mod.set_global_cancel_event(_prev_ce_evt)
                except Exception:  # noqa: BLE001
                    pass

    def _dispatch_tree_inner(
        self,
        tree: TaskTree,
        team_name: str = "auto_team",
        parallel: Optional[bool] = None,
        persist_fn: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """按拓扑依赖把任务树所有节点自动分发给多子Agent，并回写结果。"""
        use_parallel = tree.parallel if parallel is None else bool(parallel)
        tree.validate()
        self.execution_log = []
        results_log: List[str] = []
        nodes = tree.nodes  # 直接引用原树，回写 output/status
        finished: set = {nid for nid, n in nodes.items() if n.status == ST_DONE}
        team_counter = 0
        t0 = time.time()
        retry_count = 0
        downgrade_count = 0

        def _deps_done(nid: str) -> bool:
            return all(d in finished and nodes[d].status == ST_DONE
                       for d in nodes[nid].deps)

        def _persist() -> None:
            if persist_fn is not None:
                try:
                    persist_fn()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("auto-dispatcher persist 回调失败: %s", exc)

        def _mark_failed(nid: str, err: str) -> None:
            nodes[nid].status = ST_FAILED
            nodes[nid].output = {"error": str(err)[:300]}
            results_log.append(f"节点{nid}[{nodes[nid].goal}]: 失败({str(err)[:120]})")
            # P2-4：子Agent/节点终态失败上报失败教训库
            _notify_failure(
                failure_type="subagent", task=nodes[nid].goal or nid,
                context=str(err)[:300], attempts=nodes[nid].retries + 1,
                task_id=tree.task_id, source="auto_dispatcher")

        def _maybe_retry(nid: str, mode: str) -> bool:
            """失败重试：未超上限则重置为 pending 回炉重分发。"""
            nonlocal retry_count
            node = nodes[nid]
            if node.retries < self.node_max_retries:
                node.retries += 1
                node.status = ST_PENDING
                retry_count += 1
                results_log.append(f"节点{nid}: 重试 {node.retries}/{self.node_max_retries}（模式={mode}）")
                return True
            _mark_failed(nid, node.output.get("error") or "重试次数用尽")
            return False

        # ---- 单组执行：调用对应协作模式并回写 ----
        def _run_group(grp: List[TaskNode], mode: str) -> None:
            nonlocal team_counter, downgrade_count
            # 停止键补强（2026-09-14）：组编排入口检查取消信号，置位则不再启动
            # 新协作组（子Agent执行），立即返回交由主循环统一终结。
            if self._stop_requested():
                return
            team_counter += 1
            tname = f"{team_name}_{team_counter}"
            task = tree.goal or "多Agent协作任务"
            r: Optional[Dict[str, Any]] = None
            try:
                if mode == self.PARALLEL:
                    team = self._team_factory(tname, list(_ROLES_PARALLEL), task)
                    sub_tasks = [n.goal or n.description or n.node_id for n in grp]
                    r = team.parallel(task, sub_tasks)
                    self._reap_parallel(grp, r, results_log, _maybe_retry)
                elif mode == self.PIPELINE:
                    team = self._team_factory(tname, list(_ROLES_PIPELINE), task)
                    ctx = "\n".join(f"[{n.node_id}] {n.goal}" for n in grp)
                    r = team.pipeline(ctx)
                    self._reap_pipeline(grp, r, results_log)
                else:  # CONSENSUS
                    team = self._team_factory(tname, list(_ROLES_CONSENSUS), task)
                    options = [n.goal or n.description or n.node_id for n in grp]
                    r = team.consensus(task, options)
                    self._reap_consensus(grp, r, results_log)
            except Exception as exc:  # noqa: BLE001
                # 降级：整组运行异常 → 降级为逐节点 pipeline 单跑
                downgrade_count += 1
                results_log.append(f"组[{','.join(n.node_id for n in grp)}] {mode} 异常，"
                                   f"降级为逐节点 pipeline: {str(exc)[:120]}")
                # P2-4：整组协作异常（触发降级）上报失败教训库
                _notify_failure(
                    failure_type="downgrade",
                    task=task,
                    context=f"组[{','.join(n.node_id for n in grp)}] 模式={mode} 异常: {exc}",
                    attempts=1, task_id=tree.task_id, source="auto_dispatcher")
                for n in grp:
                    if n.status == ST_PENDING:
                        try:
                            t_sub = f"{tname}_{n.node_id}"
                            team2 = self._team_factory(t_sub, list(_ROLES_PIPELINE), task)
                            r2 = team2.pipeline(f"[{n.node_id}] {n.goal}")
                            self._reap_pipeline([n], r2, results_log)
                        except Exception as exc2:  # noqa: BLE001
                            _mark_failed(n.node_id, f"降级执行失败: {exc2}")
                            _maybe_retry(n.node_id, self.PIPELINE)
            self.execution_log.append({
                "mode": mode, "team": tname,
                "nodes": [n.node_id for n in grp],
                "result": r if r is not None else {"error": "team call failed"},
            })

        # ---- 拓扑分层调度 ----
        # 停止键补强（2026-09-14）：主调度循环每轮开始检查共享取消事件，置位则
        # 中止后续节点分发（不再启动新的协作组、不再重试），已在等待/回炉节点
        # 统一标记为"用户停止"跳过——结果带 cancelled 语义，不当作失败降级、
        # 不污染失败重规划。
        cancelled = False
        while True:
            if self._stop_requested():
                cancelled = True
                results_log.append("用户已停止任务（收到停止信号，自动分发已中止）")
                for _nid, _n in nodes.items():
                    if _nid not in finished and _n.status == ST_PENDING:
                        _n.status = ST_SKIPPED
                        _n.output = {"error": "用户停止任务，已中止后续执行"}
                        results_log.append(f"节点{_nid}: 已跳过（用户停止任务）")
                        finished.add(_nid)
                break
            ready = [nid for nid in nodes if nid not in finished and _deps_done(nid)]
            if not ready:
                # 无可就绪节点：仅把仍 pending 的节点标记 skipped（失败节点保持 failed）
                leftover = [nid for nid in nodes if nid not in finished]
                for nid in leftover:
                    if nodes[nid].status == ST_PENDING:
                        nodes[nid].status = ST_SKIPPED
                        nodes[nid].output = {"error": "前置依赖失败或不可达，跳过"}
                        results_log.append(f"节点{nid}: 已跳过（前置依赖失败）")
                    finished.add(nid)
                _persist()
                break
            for grp_nodes in self._group_ready(ready, use_parallel, nodes):
                mode = self.select_mode(grp_nodes)
                _run_group(grp_nodes, mode)
            # 仅将终结态（done/failed/skipped）节点计入 finished；
            # 重试回炉节点（_maybe_retry 重置为 pending）不加入，下轮重新算入 ready
            for nid in ready:
                if nodes[nid].status != ST_PENDING:
                    finished.add(nid)
            _persist()
            if len(finished) == len(nodes):
                break

        failed = [nid for nid, n in nodes.items() if n.status == ST_FAILED]
        skipped = [nid for nid, n in nodes.items() if n.status == ST_SKIPPED]
        workflow_done = (not failed and not skipped
                         and all(n.status == ST_DONE for n in nodes.values())
                         and bool(nodes))
        return {
            "task_id": tree.task_id,
            "workflow_done": workflow_done,
            "cancelled": cancelled,
            "results": results_log,
            "nodes": {nid: n.status for nid, n in nodes.items()},
            "failed": failed,
            "skipped": skipped,
            "retry_count": retry_count,
            "downgrade_count": downgrade_count,
            "teams_used": team_counter,
            "execution_log": self.execution_log,
            "duration_s": round(time.time() - t0, 2),
        }

    # ------------------------------------------------------------------
    # 就绪节点分组
    # ------------------------------------------------------------------
    @classmethod
    def _group_ready(cls, ready: List[str], use_parallel: bool,
                     nodes: Dict[str, TaskNode]) -> List[List[TaskNode]]:
        """把就绪节点聚合成协作组：
        - 带 parallel_group 的节点按组名聚合（consensus 组 / parallel 组分开）；
        - 无组名的独立节点聚为一行（plain），由 select_mode 判定模式。
        """
        groups: List[List[TaskNode]] = []
        by_group: Dict[str, List[TaskNode]] = {}
        plain: List[TaskNode] = []
        for nid in ready:
            node = nodes[nid]
            g = node.parallel_group.strip()
            if g:
                by_group.setdefault(g, []).append(node)
            else:
                plain.append(node)
        for g in sorted(by_group):
            groups.append(by_group[g])
        if plain:
            groups.append(plain)
        return groups

    # ------------------------------------------------------------------
    # 结果回收（回写节点 output/status）
    # ------------------------------------------------------------------
    def _reap_parallel(self, grp: List[TaskNode], r: Dict[str, Any],
                       log: List[str], retry_cb) -> None:
        if not r.get("success"):
            err = r.get("error") or "parallel 组失败"
            for n in grp:
                if n.status == ST_PENDING:
                    n.output = {"error": err}
                    retry_cb(n.node_id, self.PARALLEL)
            return
        sub_results = r.get("results") or []
        for idx, n in enumerate(grp):
            if n.status != ST_PENDING:
                continue
            sub = sub_results[idx] if idx < len(sub_results) else {"success": False,
                                                                   "error": "缺子任务结果"}
            if sub and sub.get("success"):
                n.status = ST_DONE
                n.output = {"agent_result": sub.get("response") or sub.get("result") or sub,
                            "role": (r.get("roles_used") or [None] * len(grp))[idx]
                            if idx < len(r.get("roles_used") or []) else None}
                log.append(f"节点{n.node_id}[{n.goal}]: 并行子代理完成 -> "
                           f"{str(n.output['agent_result'])[:120]}")
            else:
                n.output = {"error": (sub and sub.get("error")) or "并行子任务失败"}
                retry_cb(n.node_id, self.PARALLEL)

    def _reap_pipeline(self, grp: List[TaskNode], r: Dict[str, Any], log: List[str]) -> None:
        # 链式：整链作为一个协作单元，产出回写链尾节点（其余节点作 done 打包）
        if r and r.get("success"):
            resp = r.get("response") or r.get("result") or "pipeline 完成"
            for i, n in enumerate(grp):
                if n.status == ST_PENDING:
                    n.status = ST_DONE
                    n.output = {"pipeline_output": resp,
                                "chain_index": i}
            log.append(f"链[{','.join(n.node_id for n in grp)}]: pipeline 完成 -> {str(resp)[:120]}")
        else:
            err = (r and r.get("error")) or "pipeline 组失败"
            for n in grp:
                if n.status == ST_PENDING:
                    n.output = {"error": err}
                    n.status = ST_FAILED
            log.append(f"链[{','.join(n.node_id for n in grp)}]: pipeline 失败({str(err)[:120]})")

    def _reap_consensus(self, grp: List[TaskNode], r: Dict[str, Any], log: List[str]) -> None:
        if not r or not r.get("success"):
            err = (r and r.get("error")) or "consensus 组失败"
            for n in grp:
                if n.status == ST_PENDING:
                    n.output = {"error": err}
                    n.status = ST_FAILED
            log.append(f"表决[{','.join(n.node_id for n in grp)}]: 失败({str(err)[:120]})")
            return
        winner = r.get("winner")
        votes = r.get("votes") or {}
        for n in grp:
            if n.status == ST_PENDING:
                n.status = ST_DONE
                n.output = {"consensus_winner": winner, "votes": votes}
        log.append(f"表决[{','.join(n.node_id for n in grp)}]: 胜出方案 -> {winner}")
