"""subagent 工具：让主模型能够创建/调度子代理（v7 SubAgentTool 完整克隆）。"""

from __future__ import annotations

import os
from typing import Any

from .registry import BaseTool
__all__ = ["SubAgentTool"]


def _p1_emit(node: str, kind: str, metrics=None, summary=None) -> None:
    """P1 全链路熵埋点入口（失败静默：埋点异常绝不打断子代理调度）。

    只记 action / 代理名 / 任务长度等统计特征，不落任务原文。
    """
    try:
        from ..core.entropy_bus import emit_event
        emit_event(node, kind, metrics, summary)
    except Exception:  # noqa: BLE001
        pass


class SubAgentTool(BaseTool):
    name = "subagent"
    description = (
        "委托智能体执行多步任务。action=create 需 agent_name+description；"
        "action=run_sync 需 agent_name+task；action=agent_team 需 mode+team_name+task。"
        "专业角色体系（武光衡(WGH)智能体系列）：file=文件智能体，system=系统智能体，"
        "app=应用智能体，browser=浏览器智能体，search=搜索智能体，main=主智能体；"
        "不传 role 时按任务领域自动路由。"
        "create示例：{\"action\":\"create\",\"agent_name\":\"武光衡(WGH)文件智能体\",\"description\":\"任务是xxx\",\"role\":\"file\"}"
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["create", "run_sync", "run_async", "status", "list", "kill", "agent_team", "autoloop"],
                "description": "操作类型：create(创建智能体), run_sync(同步执行), run_async(异步执行), status(查询状态), list(列出所有), kill(终止), agent_team(多智能体团队协作)"
            },
            "agent_name": {"type": "string", "description": "智能体名称，如 武光衡(WGH)文件智能体（create/run_sync/run_async/status/kill 时必填，可不传由领域自动路由）"},
            "description": {"type": "string", "description": "智能体的任务描述（create 时必填），用自然语言写清楚要做什么"},
            "tools": {"type": "string", "description": "允许的工具列表，逗号分隔，空=全部"},
            "permission_level": {"type": "string", "enum": ["readonly", "readwrite", "highrisk"], "default": "readonly"},
            "task": {"type": "string", "description": "委托执行的具体任务（run_sync/run_async 时必填）"},
            "mode": {"type": "string", "enum": ["pipeline", "parallel", "consensus"], "description": "agent_team 协作模式"},
            "team_name": {"type": "string", "description": "团队名称（agent_team 时必填）"},
            "roles": {"type": "string", "description": "团队角色列表，逗号分隔（agent_team 时必填）：通用 planner/coder/reviewer/researcher/executor/critic，或 WGH 专业域 file/system/app/browser/search/main"},
            "sub_tasks": {"type": "string", "description": "并行模式的子任务列表，用 || 分隔"},
            "options": {"type": "string", "description": "共识投票模式的候选方案，用 || 分隔"},
            "role": {"type": "string", "default": "TaskAgent",
                     "description": "分域角色模板名（武光衡(WGH)智能体系列）：file/system/app/browser/search/main；不传时按任务领域自动路由到对应专业智能体"},
        },
        "required": ["action"],
    }

    def __init__(self, app_ref) -> None:
        self.app = app_ref

    @staticmethod
    def _env(payload: dict, code: int = 0, message: str = "") -> dict:
        """统一 envelope 包装（动态通用接口层 · 阶段二 + 阶段一验收扩展）：
        保留既有 success/result 字段，叠加 version/ok/status/error/result/meta 字段，
        旧调用方零感知；envelope 的 result 增加 acceptance 验收结构
        （success/refusal_reason/artifacts/verification），错误码沿用 2001-2099 区间。"""
        ok = bool(payload.get("success", True))
        err_msg = "" if ok else (message or payload.get("error", "") or payload.get("result", ""))
        result = payload.get("result", payload)
        acceptance = payload.get("acceptance")
        if not isinstance(acceptance, dict):
            if isinstance(result, dict) and isinstance(result.get("acceptance"), dict):
                acceptance = result["acceptance"]
            else:
                acceptance = {
                    "success": bool(ok),
                    "refusal_reason": None if ok else (err_msg or "execution_failed"),
                    "artifacts": SubAgentTool._extract_artifacts(result),
                    "verification": None,
                }
        env = {
            "version": 1,
            "ok": ok,
            "status": "ok" if ok else "error",
            "error": {"code": code, "message": err_msg, "details": {}},
            "result": result,
            "acceptance": acceptance,
            "meta": {"owner": "subagent_tool", "component": "subagent", "kind": "tool"},
        }
        # FIX_20261022：交接产物核验绑定。子代理返回的 artifacts 只提取不核验，
        # 导致「验证交接报告产物 found=false count=0」：报告声称完成但产物未落盘。
        # 这里对显式产物路径做磁盘存在性核验并写入 acceptance.verification；
        # 相对路径（无法判定绝对落点）记为 not_checkable，missing 非空时下游可据此
        # 判定交接失败，而不是默认“成功”。
        if acceptance.get("verification") is None and isinstance(acceptance, dict):
            _checked, _missing, _nocheck = [], [], []
            for _ap in (acceptance.get("artifacts") or []):
                _ap_s = str(_ap).strip()
                if not _ap_s:
                    continue
                if os.path.isabs(_ap_s):
                    if os.path.exists(_ap_s):
                        _checked.append(_ap_s)
                    else:
                        _missing.append(_ap_s)
                else:
                    _nocheck.append(_ap_s)
            acceptance["verification"] = {
                "mode": "disk_check",
                "checked": _checked,
                "missing": _missing,
                "not_checkable": _nocheck,
                "verification_ok": not _missing,
            }
        merged = dict(payload)
        merged.update(env)
        # D.1：envelope 的 result 增加 acceptance（result 为 dict 时注入，非 dict 保持零变化）
        if isinstance(merged.get("result"), dict):
            merged["result"].setdefault("acceptance", acceptance)
        return merged

    @staticmethod
    def _extract_artifacts(result: Any) -> list:
        """从结果中提取产物路径清单（仅认显式产物键，不猜测文本路径，防幻觉）。"""
        if not isinstance(result, dict):
            return []
        out: list = []
        for key in ("artifacts", "artifact_paths", "paths", "file_path",
                    "output_path", "output_file", "created_files", "files"):
            val = result.get(key)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
            elif isinstance(val, (list, tuple)):
                out.extend(str(v).strip() for v in val if str(v).strip())
        seen, uniq = set(), []
        for p in out:
            if p not in seen:
                seen.add(p)
                uniq.append(p)
        return uniq

    @property
    def mgr(self):
        return getattr(self.app, "subagent_manager", None)

    def run(self, action: str = "", agent_name: str = "", description: str = "",
            tools: str = "", permission_level: str = "readwrite", task: str = "",
            mode: str = "pipeline", team_name: str = "", roles: str = "",
            sub_tasks: str = "", options: str = "", role: str = "TaskAgent",
            **kwargs: Any) -> dict:
        mgr = self.mgr
        if mgr is None:
            return self._env({"success": False, "error": "subagent_manager 未初始化"}, code=2004)

        # 防递归守卫：检测是否在子代理上下文中被调用
        import threading as _threading
        current_thread = _threading.current_thread()
        if current_thread.name.startswith("subagent-"):
            return self._env({
                "success": False,
                "result": "禁止递归调用：子代理不允许创建或委托其他子代理。请直接使用 file_write/file_read/code_exec 执行任务。"
            }, code=3001)
        # 关键词拦截：仅拦截"明确递归意图"（子代理嵌套再创建子代理），不拦截任务
        # 描述中作为名词偶然出现的"子代理"（如"检查子代理执行记录"）。
        # WGH_FIX3（2026-10-13）：此前宽泛命中任何含"子代理/递归"的 description，
        # 主链 _try_subagent_direct 传入的任务描述若残留验收元数据即必被拒，
        # 用户收到"[子代理创建失败] 子代理不可递归调用"而误以为 WGH"干不了"。
        if action in ("create", "run_sync", "run_async"):
            probe = (task or "") + " " + (description or "")
            _lp = probe.lower()
            _recursive = (
                ("递归" in probe)
                or ("嵌套" in probe and ("子代理" in probe or "agent" in _lp))
                or ("再创建子代理" in probe)
                or ("子代理再" in probe)
                or ("让子代理" in probe and "创建" in probe)
                or ("create_agent" in _lp and "递归" in probe)
            )
            if _recursive:
                return self._env({
                    "success": False,
                    "result": "子代理不可递归调用，请直接使用 file_write/file_read/code_exec 执行任务。"
                }, code=3001)

        # P1 埋点：子代理派发（只记 action / 代理名 / 任务长度，不落任务原文）
        if action in ("create", "run_sync", "run_async", "agent_team"):
            _p1_emit("subagent.call", "dispatch",
                     metrics={"task_chars": len(task or "")},
                     summary={"action": action,
                              "agent": (agent_name or team_name or ""),
                              "permission": permission_level})

        if action == "create":
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            if not description:
                return self._env({"success": False, "result": "Missing description for create action. 必须指定任务描述。"}, code=1002)
            # WGH 路由：role 未显式指定（默认 TaskAgent）时，按任务领域自动路由到专业智能体
            eff_role = role or "TaskAgent"
            if (eff_role or "").lower() in ("", "taskagent"):
                eff_role = wgh_route_task(description)
            # agent_name 缺省时自动采用专业智能体统一显示名（显式名称优先保留）
            if not agent_name or not agent_name.strip():
                agent_name = wgh_role_name(eff_role)
            tool_list = [t.strip() for t in tools.split(",") if t.strip()] if tools else []
            agent = mgr.create_agent(agent_name.strip(), description, tool_list,
                                     permission_level, role=eff_role)
            # WGH 权限修复 2026-10-17：专业域智能体注入中文回复约束与读写权限语义
            from ..agents.subagent_manager import WGH_ROLE_NAMES, wgh_system_prompt
            if (eff_role or "").strip().lower() in WGH_ROLE_NAMES and \
                    not any(m.get("role") == "system" for m in agent.messages):
                agent.add_message("system",
                                  wgh_system_prompt(eff_role.strip().lower(), description))
            return self._env({"success": True, "result": f"Agent '{agent.name}' created (role={agent.role})"})

        elif action == "run_sync":
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            if not task:
                return self._env({"success": False, "result": "Missing task for run_sync action"}, code=1002)
            if not agent_name or not agent_name.strip():
                # 未指定智能体时：按任务领域路由到对应 WGH 专业智能体
                eff_role = wgh_route_task(task)
                agent_name = wgh_role_name(eff_role)
                mgr.create_wgh_agent(eff_role)
            import time as _t
            _t0 = _t.time()
            result = mgr.run_sync(agent_name, task)
            # P1 埋点：智能体回收（同步执行完成，时延入执行侧熵）
            _p1_emit("subagent.call", "collect",
                     metrics={"ok": True,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"action": "run_sync", "agent": agent_name})
            return self._env({"success": True, "result": result}, code=0)

        elif action == "run_async":
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            if not task:
                return self._env({"success": False, "result": "Missing task for run_async action"}, code=1002)
            if not agent_name or not agent_name.strip():
                eff_role = wgh_route_task(task)
                agent_name = wgh_role_name(eff_role)
                mgr.create_wgh_agent(eff_role)
            result = mgr.run_async(agent_name, task)
            return self._env({"success": True, "result": result}, code=0)

        elif action == "autoloop":
            # [WGH V8 全面落地 · M1+F1] 生产自主循环接线：
            # subagent 工具新增 autoloop 动作，把任务交给 run_loop 自主目标循环。
            # - agent_role/goal：未显式指定时由 wgh_route_task 12 域路由推导；
            # - max_iter：options/max_iter/max_iterations 均可，默认 3；
            # - offline 自动降级：offline=True 或 LLM 未就绪时 run_loop 内部降级离线演练。
            from ..agents.subagent_manager import wgh_role_name, wgh_route_task
            if not task:
                return self._env({"success": False, "result": "Missing task for autoloop action"}, code=1002)
            eff_role = (role or "").strip().lower()
            if not eff_role or eff_role == "taskagent":
                eff_role = wgh_route_task(task)
            if not agent_name or not agent_name.strip():
                agent_name = wgh_role_name(eff_role)
                mgr.create_wgh_agent(eff_role)
            try:
                max_iter = int(kwargs.get("max_iter") or kwargs.get("max_iterations") or 3)
            except (TypeError, ValueError):
                max_iter = 3
            offline = bool(kwargs.get("offline", False))
            try:
                import config as _autocfg
                main_side = bool(getattr(_autocfg, "WGH_MAIN_SIDE_LOOP_ENABLED", True))
            except Exception:  # noqa: BLE001
                main_side = True
            result = mgr.run_loop(
                agent_role=eff_role,
                goal={"type": "create",
                      "target": task[:64],
                      "description": task,
                      "origin": "subagent_tool",
                      "source": "external"},
                max_iter=max_iter,
                guard=offline,          # 演练走子系统闸门；生产走主系统侧自主演化闸门
                offline=offline,
            )
            return self._env({"success": bool(result.get("success")), "result": result}, code=0)

        elif action == "status":
            if not agent_name:
                return self._env({"success": False, "result": "Missing agent_name"}, code=1002)
            status = mgr.get_status(agent_name)
            return self._env({"success": True, "result": status}, code=0)

        elif action == "list":
            agents = mgr.list_agents()
            return self._env({"success": True, "result": agents}, code=0)

        elif action == "kill":
            if not agent_name:
                return self._env({"success": False, "result": "Missing agent_name"}, code=1002)
            result = mgr.kill_agent(agent_name)
            return self._env({"success": True, "result": result}, code=0)

        elif action == "agent_team":
            return self._handle_agent_team(mgr, mode, team_name, roles, task, sub_tasks, options)
        return self._env({"success": False, "result": f"未知 action: {action}"}, code=1001)

    def _handle_agent_team(self, mgr, mode: str, team_name: str, roles: str,
                          task: str, sub_tasks: str, options: str) -> dict:
        """多智能体团队协作入口。"""
        from ..agents.subagent_manager import AgentRole, AgentTeam

        if not team_name:
            return self._env({"success": False, "result": "Missing team_name for agent_team action"}, code=1002)
        if not roles:
            return self._env({"success": False, "result": "Missing roles for agent_team action"}, code=1002)
        if not task:
            return self._env({"success": False, "result": "Missing task for agent_team action"}, code=1002)

        role_map = {
            "planner": AgentRole.PLANNER,
            "coder": AgentRole.CODER,
            "reviewer": AgentRole.REVIEWER,
            "researcher": AgentRole.RESEARCHER,
            "executor": AgentRole.EXECUTOR,
            "critic": AgentRole.CRITIC,
            # WGH 专业角色域（武光衡(WGH)智能体系列）
            "file": "file",
            "system": "system",
            "app": "app",
            "browser": "browser",
            "search": "search",
            "main": "main",
        }
        role_list = []
        for r in roles.split(","):
            r = r.strip().lower()
            if r in role_map:
                role_list.append(role_map[r])
        if not role_list:
            return self._env({"success": False, "result": "无效角色列表，可用: planner,coder,reviewer,researcher,executor,critic 或 file,system,app,browser,search,main"}, code=1002)

        team = AgentTeam(team_name, mgr)
        team.assemble(role_list, task)

        import time as _t
        _t0 = _t.time()

        if mode == "pipeline":
            _r = team.pipeline(task)
            _p1_emit("subagent.call", "collect",
                     metrics={"ok": True,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"action": "agent_team", "mode": mode,
                              "team": team_name, "roles": len(role_list)})
            return self._env({"success": True, "result": _r}, code=0)
        elif mode == "parallel":
            sub = [s.strip() for s in sub_tasks.split("||") if s.strip()] if sub_tasks else []
            if not sub:
                return self._env({"success": False, "result": "parallel 模式需要 sub_tasks（用 || 分隔）"}, code=1002)
            _r = team.parallel(task, sub)
            _p1_emit("subagent.call", "collect",
                     metrics={"ok": True,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"action": "agent_team", "mode": mode,
                              "team": team_name, "roles": len(role_list)})
            return self._env({"success": True, "result": _r}, code=0)
        elif mode == "consensus":
            opts = [o.strip() for o in options.split("||") if o.strip()] if options else []
            if not opts:
                return {"success": False, "result": "consensus 模式需要 options（用 || 分隔）"}
            _r = team.consensus(task, opts)
            _p1_emit("subagent.call", "collect",
                     metrics={"ok": True,
                              "latency_ms": round((_t.time() - _t0) * 1000, 1)},
                     summary={"action": "agent_team", "mode": mode,
                              "team": team_name, "roles": len(role_list)})
            return self._env({"success": True, "result": _r}, code=0)
        return self._env({"success": False, "result": f"未知 agent_team mode: {mode}"}, code=1001)
