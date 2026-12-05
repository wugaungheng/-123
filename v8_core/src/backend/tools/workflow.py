"""工作流引擎：链式工具调用、条件执行、定时调度、S_c 事件触发器。

从 v7 Workflow/WorkflowStep/AutomationEngine 完整迁移。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from backend.tools.workflow_store import WorkflowRunStore
__all__ = ["WorkflowStep", "Workflow", "AutomationEngine"]

try:  # 允许脱离主工程单独跑（单测/脚本）时降级
    from backend import config
except Exception:  # noqa: BLE001
    config = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class WorkflowStep:
    """单个工作流步骤：调用一个工具并处理结果。"""

    def __init__(self, tool: str, params: Optional[dict] = None,
                 condition: Optional[str] = None, on_success: Optional[str] = None,
                 on_failure: Optional[str] = None):
        self.tool = tool
        self.params = params or {}
        self.condition = condition      # 表达式，如 "exit_code == 0"
        self.on_success = on_success    # 成功后跳转的步骤名
        self.on_failure = on_failure    # 失败后跳转的步骤名

    def to_dict(self) -> dict:
        return {"tool": self.tool, "params": self.params, "condition": self.condition,
                "on_success": self.on_success, "on_failure": self.on_failure}

    @staticmethod
    def from_dict(d: dict) -> "WorkflowStep":
        return WorkflowStep(tool=d.get("tool", ""), params=d.get("params", {}),
                            condition=d.get("condition"), on_success=d.get("on_success"),
                            on_failure=d.get("on_failure"))


class Workflow:
    """工作流：步骤链 + 上下文变量引用。"""

    def __init__(self, name: str, steps: Optional[list] = None,
                 description: str = "", context: Optional[dict] = None):
        self.name = name
        self.steps = steps or []
        self.description = description
        self.context = context or {}


    def _resolve(self, value: Any) -> Any:
        if isinstance(value, str) and value.startswith("$") and value[1:] in self.context:
            return self.context[value[1:]]
        return value

    def execute(self, tool_registry, store: Optional[WorkflowRunStore] = None,
                run_id: Optional[str] = None, start_index: int = 0,
                max_retries: int = 0,
                prior_results: Optional[list] = None) -> dict:
        """按顺序执行步骤；支持条件、跳转、失败重试与断点续跑。

        P1（2026-09-10）：
          - 传入 ``store``/``run_id`` 时每步执行后把游标与结果落库，
            进程重启后可带 ``start_index``/``prior_results`` 从断点继续；
          - 单步失败按 ``max_retries`` 重试，重试耗尽才走 ``on_failure`` 跳转
            （旧行为是首败即跳转，偶发抖动会把整条流水带偏）。
        """
        results: list[dict] = list(prior_results or [])
        step_index = max(0, int(start_index))
        guard = 0
        overflow = False
        while step_index < len(self.steps) and guard < 50:
            guard += 1
            step = self.steps[step_index]
            # 条件检查
            if step.condition:
                prev = results[-1].get("result") if results else {}
                ok = self._eval_condition(step.condition, prev)
                if not ok:
                    if step.on_failure:
                        step_index = self._step_index(step.on_failure)
                        continue
                    step_index += 1
                    continue
            params = {k: self._resolve(v) for k, v in step.params.items()}
            entry: dict = {}
            res: Any = {}
            status = "error"
            attempts = 0
            for attempt in range(max(1, int(max_retries) + 1)):
                attempts = attempt + 1
                try:
                    entry = tool_registry.call(step.tool, params) or {}
                    res = entry.get("result", {})
                    status = "ok" if entry.get("status") != "error" else "error"
                except Exception as exc:  # noqa: BLE001 单步异常不应中断整条流水
                    res, status = {"error": str(exc)}, "error"
                if status == "ok":
                    break
            self.context["last_result"] = res
            results.append({"step": step_index, "tool": step.tool, "status": status,
                            "result": res, "attempts": attempts})
            if store is not None and run_id:
                try:
                    # cursor 取已执行步数：续跑从该下标继续，已完成的步不会重跑
                    store.record_step(run_id, step_index, step.tool, status,
                                      attempts=attempts, result=res,
                                      cursor=len(results))
                except Exception as exc:  # noqa: BLE001 落库失败不影响执行
                    logger.debug("工作流步骤落库失败: %s", exc)
            if status == "ok" and step.on_success:
                step_index = self._step_index(step.on_success)
            elif status == "error" and step.on_failure:
                step_index = self._step_index(step.on_failure)
            else:
                step_index += 1
        else:
            overflow = guard >= 50 and step_index < len(self.steps)
        out: dict = {"workflow": self.name, "steps": results, "context": self.context}
        if overflow:
            out["error"] = "跳转次数超上限（50），疑似 on_success/on_failure 成环"
        return out

    def _step_index(self, name: str) -> int:
        # 按名称定位（name 字段存于 description 前缀，简化：用下标字符）
        try:
            return int(name)
        except ValueError:
            for i, s in enumerate(self.steps):
                if getattr(s, "name", "") == name:
                    return i
            return 0

    @staticmethod
    def _eval_condition(expr: str, prev: Any) -> bool:
        try:
            return bool(eval(expr, {"__builtins__": {}}, {"result": prev, "exit_code": 0}))  # noqa: S307
        except Exception:
            return False

    def to_dict(self) -> dict:
        return {"name": self.name, "description": self.description,
                "steps": [s.to_dict() for s in self.steps]}

    @staticmethod
    def from_dict(d: dict) -> "Workflow":
        wf = Workflow(name=d.get("name", ""), description=d.get("description", ""))
        for sd in d.get("steps", []):
            wf.steps.append(WorkflowStep.from_dict(sd))
        return wf


class AutomationEngine:
    """自动化引擎：管理工作流、定时调度、基于 S_c 的事件触发器。"""

    def __init__(self, app=None, storage_dir: Optional[str] = None):
        self.app = app
        self.workflows: dict[str, Workflow] = {}
        self.schedules: list[dict] = []
        self.event_triggers: list[dict] = []
        self._thread = None
        self._stop = threading.Event()
        self.storage_dir = storage_dir or os.path.join(BASE_DIR, "memory", "automation")
        os.makedirs(self.storage_dir, exist_ok=True)
        self._load()
        self._register_default_workflows()
        # P1（2026-09-10）：运行台账 + 断点续跑。sqlite 不可用时静默降级为纯内存执行。
        self.store: Optional[WorkflowRunStore] = None
        if getattr(config, "WORKFLOW_RESUME_ENABLED", True) if config else True:
            try:
                db = ""
                if config is not None:
                    db = str(getattr(config, "WORKFLOW_DB_FILE", "") or "")
                self.store = WorkflowRunStore(db or os.path.join(self.storage_dir, "workflow_runs.db"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("工作流台账不可用（断点续跑停用）: %s", exc)
        self._resume_kicked = False
        # 有中断遗留的 run 时自动延迟续跑（无遗留则零动作）
        self._kick_resume()

    def _register_default_workflows(self) -> None:
        if "sc_analysis" not in self.workflows:
            self.workflows["sc_analysis"] = Workflow(
                name="sc_analysis", description="系统意识熵分析",
                steps=[WorkflowStep(tool="system_info", params={"query": "status"})])
        if "data_pipeline" not in self.workflows:
            self.workflows["data_pipeline"] = Workflow(
                name="data_pipeline", description="数据流水线",
                steps=[WorkflowStep(tool="file_read", params={"path": "$input"})])
        if "system_check" not in self.workflows:
            self.workflows["system_check"] = Workflow(
                name="system_check", description="系统自检",
                steps=[WorkflowStep(tool="system_info", params={"query": "status"})])
        # B1（2026-11-01）：截断率窗口定时统计（可经 schedule_workflow 周期调度）
        if "trunc_rate_report" not in self.workflows:
            self.workflows["trunc_rate_report"] = Workflow(
                name="trunc_rate_report",
                description="截断率窗口统计（B1 自动护栏，窗口 7 天）",
                steps=[WorkflowStep(tool="trunc_rate_report",
                                    params={"window_days": 7})])

    def add_workflow(self, workflow: Workflow) -> None:
        self.workflows[workflow.name] = workflow
        self._save()

    def execute_workflow(self, name: str, context: Optional[dict] = None,
                         resume_run_id: Optional[str] = None,
                         resume_from: Optional[int] = None) -> dict:
        """执行工作流；带台账时自动开 run、逐步落库、结束落状态。

        ``resume_run_id`` 非空表示这是一次断点续跑：装载已完成步骤，
        从 ``resume_from``（缺省取库中游标）继续，不重复执行已完成的步。
        """
        wf = self.workflows.get(name)
        if not wf:
            if self.store is not None and resume_run_id:
                self.store.finish_run(resume_run_id, "aborted",
                                      error=f"工作流已不存在: {name}")
            return {"success": False, "error": f"工作流不存在: {name}"}
        if context:
            wf.context.update(context)
        if self.app and hasattr(self.app, "tools"):
            registry = self.app.tools
        else:
            from backend.tools.registry import build_default_registry
            registry = build_default_registry()

        max_retries = int(getattr(config, "WORKFLOW_MAX_RETRIES", 0) or 0) if config else 0
        store, run_id = self.store, resume_run_id
        start_index, prior = max(0, int(resume_from or 0)), []
        if store is not None:
            if resume_run_id:
                prior, saved_cursor, saved_ctx = store.resume_context(resume_run_id)
                if not resume_from:
                    start_index = saved_cursor
                if isinstance(saved_ctx, dict):
                    for k, v in saved_ctx.items():
                        wf.context.setdefault(k, v)
            else:
                run_id = store.start_run(name, wf.context)
        try:
            result = wf.execute(registry, store=store, run_id=run_id,
                                start_index=start_index, max_retries=max_retries,
                                prior_results=prior)
        except Exception as exc:  # noqa: BLE001 整体异常落库，供下次续跑/排障
            logger.exception("工作流执行异常: %s", name)
            if store is not None and run_id:
                store.finish_run(run_id, "failed", error=str(exc))
            return {"success": False, "run_id": run_id, "error": str(exc)}
        statuses = [s.get("status") for s in (result.get("steps") or [])]
        failed = "error" in statuses or bool(result.get("error"))
        if store is not None and run_id:
            store.finish_run(run_id, "failed" if failed else "done",
                             cursor=len(result.get("steps") or []),
                             error=result.get("error"))
            try:
                self.store.prune(int(getattr(config, "WORKFLOW_RUN_KEEP", 200) or 200))
            except Exception:  # noqa: BLE001
                pass
        return {"success": True, "run_id": run_id, "result": result}

    def resume_pending(self, limit: int = 20) -> list[dict]:
        """把上次未跑完的工作流从断点续跑（跑完即出 pending，天然幂等）。"""
        if self.store is None:
            return []
        out: list[dict] = []
        for run in self.store.pending_runs(limit=limit):
            name = str(run.get("workflow") or "")
            if name not in self.workflows:
                self.store.finish_run(run["run_id"], "aborted",
                                      error=f"工作流已不存在: {name}")
                continue
            logger.info("断点续跑: %s（run=%s, 断点 step=%s）",
                        name, run.get("run_id"), run.get("cursor"))
            out.append(self.execute_workflow(name, resume_run_id=run["run_id"],
                                             resume_from=int(run.get("cursor") or 0)))
        return out

    def _kick_resume(self) -> None:
        """GUI 启动后台线程延迟续跑：等工具链就绪，且不抢占启动期资源。"""
        if self._resume_kicked or self.store is None:
            return
        try:
            if not self.store.pending_runs(limit=1):
                return
        except Exception:  # noqa: BLE001
            return
        self._resume_kicked = True

        def _worker() -> None:
            time.sleep(5)
            try:
                runs = self.resume_pending()
                if runs:
                    logger.info("启动续跑完成：%d 条工作流", len(runs))
            except Exception as exc:  # noqa: BLE001
                logger.debug("启动续跑失败: %s", exc)

        threading.Thread(target=_worker, daemon=True, name="WorkflowResume").start()

    def schedule_workflow(self, name: str, interval_seconds: int) -> dict:
        sched = {"id": len(self.schedules) + 1, "workflow": name,
                 "interval": interval_seconds, "next_run": time.time() + interval_seconds,
                 "created_at": datetime.now().isoformat()}
        self.schedules.append(sched)
        if not self._thread or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._schedule_loop, daemon=True,
                                            name="AutomationEngine")
            self._thread.start()
        self._save()
        return sched

    def _schedule_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            for sched in self.schedules:
                if sched["next_run"] <= now:
                    try:
                        self.execute_workflow(sched["workflow"])
                    except Exception:
                        pass
                    sched["next_run"] = now + sched["interval"]
            self._stop.wait(5)



    def run_scheduled(self) -> None:
        now = time.time()
        for sched in self.schedules:
            if sched["next_run"] <= now:
                self.execute_workflow(sched["workflow"])
                sched["next_run"] = now + sched["interval"]

    def stop(self) -> None:
        self._stop.set()

    def _save(self) -> None:
        try:
            path = os.path.join(self.storage_dir, "workflows.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"workflows": [w.to_dict() for w in self.workflows.values()],
                           "schedules": self.schedules}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _load(self) -> None:
        try:
            path = os.path.join(self.storage_dir, "workflows.json")
            if not os.path.exists(path):
                return
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            for wd in data.get("workflows", []):
                wf = Workflow.from_dict(wd)
                self.workflows[wf.name] = wf
            self.schedules = data.get("schedules", [])
        except Exception:
            pass
