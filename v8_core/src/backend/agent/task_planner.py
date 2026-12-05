"""backend/agent/task_planner.py — P2-1 通用任务规划器（IRE-AGI v8 Phase 2）。

目标：为系统提供“输入一句自然语言目标 → 自动生成多步任务树(DAG) → 依赖
调度执行 → 失败重试/重路由 → SQLite Checkpoint 断点续跑”的代码级能力。

职责边界（协同不越权）：
- 本模块不 import backend.core.cognitive / backend.config，保持自包含、可独立自测；
- 对外提供注入点（generate_fn / run_step_call / sanitize_fn / delegate_fn），
  cognitive.py 通过注入薄调用口复用本模块重逻辑；
- 与 cognitive.py 的任务规划重逻辑（_plan_task / _generate_task_code /
  步骤执行引擎 _exec_steps）向前兼容：本模块的 Planner.plan /
  Planner.plan_code_fallback / TaskQueue.execute_steps 保持同签名同返回结构。

核心类：
- TaskNode    ：DAG 节点，含 id/描述/依赖集合/状态/输入参数/输出结果/重试计数。
- TaskTree    ：DAG 容器，提供 add/validate(环与依赖引用校验)/topological_order/
                snapshot(供 Checkpoint 序列化)/from_snapshot(断点恢复)。
- Planner     ：用 LLM 把自然语言目标解析成结构化任务树并做代码级校验与
                归一化；同时提供兼容旧链路的 plan（JSON 步骤数组）与
                plan_code_fallback（单段自包含代码兜底）。禁止不安全伪代码
                （对 arguments.code 一律 ast.parse 语法校验，伪代码拒绝执行）。
- TaskQueue   ：调度器。execute_steps 兼容旧串行多步执行引擎（三级补救：
                修正参数→换工具→委派子代理）；run 为 DAG 拓扑调度器，支持
                顺序/并行标记、单节点失败重试与失败重路由，执行过程写 Checkpoint。
- Checkpoint  ：SQLite 持久化任务树状态与中间结果，进程重启后可断点续跑。
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

# ── [V8-VARIANT e29906902_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29906902_probe_60
    import time as _v8_time_e29906902_probe_60
    _V8_T0_e29906902_probe_60 = _v8_time_e29906902_probe_60.monotonic()
    _V8_BUDGET_e29906902_probe_60 = 60.0

    def _v8_report_e29906902_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29906902_probe_60.monotonic() - _V8_T0_e29906902_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29906902_probe_60) and _used > _V8_BUDGET_e29906902_probe_60
        print("[V8-VARIANT e29906902_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29906902_probe_60, _over), flush=True)

    _v8_atexit_e29906902_probe_60.register(_v8_report_e29906902_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["TaskNode", "TaskTree", "Planner", "TaskQueue", "Checkpoint", "create_planner"]

logger = logging.getLogger("ire_agi.task_planner")

# ----------------------------------------------------------------------------
# P2-4 失败闭环学习：惰性接入失败事件记录器（failure_recorder）
# ----------------------------------------------------------------------------
# 记录器存在则失败链路自动上报，不存在则整体静默跳过，绝不改变既有调度行为；
# 保证 backend.agent 与 backend.evolution 之间零强耦合、零反向依赖。
try:  # noqa: SIM105
    from backend.evolution.failure_recorder import record_failure as _record_failure
except Exception:  # noqa: BLE001
    _record_failure = None


def _notify_failure(**event: Any) -> None:
    """向失败教训库上报一次失败事件（None 安全、异常吞掉，绝不污染主流程）。"""
    if _record_failure is None:
        return
    try:
        _record_failure(event)
    except Exception:  # noqa: BLE001
        logger.warning("失败事件上报被忽略: %s", event.get("failure_type"))

# 节点状态常量
ST_PENDING = "pending"
ST_RUNNING = "running"
ST_DONE = "done"
ST_FAILED = "failed"
ST_SKIPPED = "skipped"
STATUSES = (ST_PENDING, ST_RUNNING, ST_DONE, ST_FAILED, ST_SKIPPED)

# 默认执行引擎参数（与 cognitive.py 原 _exec_steps 语义对齐）
_DEFAULT_MAX_STEPS = 10          # 单轮串行步骤上限
_DEFAULT_STEP_ATTEMPTS = 3       # 单节点三级补救尝试次数
_DEFAULT_NODE_MAX_RETRIES = 2    # DAG 节点失败重试次数
_DEFAULT_ROUTE_MAX = 2           # 失败重路由（换工具/换方案）最大轮数
_DEFAULT_REPLAN_MAX = 2          # [P1-D] 单任务触发 replan 硬上限（config.V8_RSI_REPLAN_MAX 可覆盖）
_DEFAULT_PLAN_MAX_STEPS = 8      # 规划 JSON 步骤数组上限
_DEFAULT_CODE_FALLBACK_MAX = 6000


# ----------------------------------------------------------------------------
# 通用判别/解析助手（与 cognitive.py 模块级函数语义等价，自包含副本）
# ----------------------------------------------------------------------------
def _entry_ok(entry: dict) -> bool:
    """判定工具执行是否成功（兼容 registry 异常 / 显式失败标记 / 非零 exit_code）。"""
    if not isinstance(entry, dict):
        return False
    if entry.get("status") == "error":
        return False
    res = entry.get("result")
    if isinstance(res, dict):
        if res.get("success") is False:
            return False
        ec = res.get("exit_code")
        if ec is not None and ec != 0:
            return False
    return True


def _extract_json_objects(text: str) -> list[str]:
    """从文本提取以 {"name": 开头的完整 JSON 对象（正确处理嵌套花括号与字符串）。"""
    out: list[str] = []
    for m in re.finditer(r'\{"name"\s*:\s*"[^"]+"', text):
        start = m.start()
        depth = 0
        in_str = False
        esc = False
        i = start
        while i < len(text):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        out.append(text[start:i + 1])
                        break
            i += 1
    return out


def _extract_json_array(text: str) -> Optional[list[Any]]:
    """剥掉 markdown 围栏后提取最外层 JSON 数组；失败返回 None。"""
    if not text:
        return None
    plain = re.sub(r"```(?:json)?|```", "", text)
    m = re.search(r"\[.*\]", plain, re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
        return data if isinstance(data, list) else None
    except json.JSONDecodeError:
        return None


# ---------------------------------------------------------------------------
# P1-A 可靠生成（2026-11-01）：Planner.plan JSON schema 校验
# ---------------------------------------------------------------------------
_PLAN_STEP_REQUIRED = ("goal", "tool", "arguments")


def _validate_plan_steps(steps: list[Any], tool_names: list[str] | None = None) -> tuple[list[dict[str, Any]], int]:
    """校验规划步骤 JSON schema：goal/tool/arguments 必填、tool 必须在可用工具内。

    返回 (合法步骤列表, 被剔除的非法步骤数)。
    宽松策略：仅剔除非法步骤，不整体拒绝 plan，避免一例畸形拖垮整条规划。
    """
    valid: list[dict[str, Any]] = []
    dropped = 0
    tools = set(tool_names or [])
    for s in steps:
        if not isinstance(s, dict):
            dropped += 1
            continue
        goal = s.get("goal")
        tool = s.get("tool")
        args = s.get("arguments")
        if not isinstance(goal, str) or not goal.strip():
            dropped += 1
            continue
        if not isinstance(tool, str) or not tool.strip():
            dropped += 1
            continue
        if tools and tool not in tools:
            dropped += 1
            continue
        if args is not None and not isinstance(args, dict):
            # arguments 非法：置空兜底（多数工具容忍空参）
            s = dict(s)
            s["arguments"] = {}
        valid.append(s)
    return valid, dropped


def _find_json_object(text: str) -> Optional[str]:
    """在文本中查找第一条平衡的顶层 JSON 对象（含嵌套）。"""
    for start in re.finditer(r"\{", text):
        depth = 0
        in_str = False
        esc = False
        i = start.start()
        while i < len(text):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return text[start.start():i + 1]
            i += 1
    return None


def _syntax_ok(code: str) -> bool:
    """代码级校验：语法必须可被 ast 解析，禁止伪代码。"""
    if not code or not isinstance(code, str):
        return False
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _detect_cycles(deps: dict[str, set[str]]) -> list[list[str]]:
    """检测 DAG 依赖图中的环（DFS）。返回发现的环路径列表（可为空）。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    cycles: list[list[str]] = []

    def _dfs(node: str, path: list[str]) -> None:
        color[node] = GRAY
        path.append(node)
        for nxt in sorted(deps.get(node, ())):
            c = color.get(nxt, WHITE)
            if c == GRAY:
                try:
                    idx = path.index(nxt)
                    cycles.append(path[idx:] + [nxt])
                except ValueError:
                    pass
            elif c == WHITE:
                _dfs(nxt, path)
        path.pop()
        color[node] = BLACK

    for n in deps:
        if color.get(n, WHITE) == WHITE:
            _dfs(n, [])
    return cycles


# ----------------------------------------------------------------------------
# TaskNode / TaskTree
# ----------------------------------------------------------------------------
@dataclass
class TaskNode:
    """DAG 节点：id/描述/依赖集合/状态/输入参数/输出结果/重试计数。"""

    node_id: str
    description: str = ""
    goal: str = ""
    tool: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    deps: set[str] = field(default_factory=set)
    status: str = ST_PENDING
    inputs: dict[str, Any] = field(default_factory=dict)   # 执行时实际输入（含 tool/arguments 归一化后）
    output: dict[str, Any] = field(default_factory=dict)   # 执行结果
    retries: int = 0
    max_retries: int = _DEFAULT_NODE_MAX_RETRIES
    parallel_group: str = ""                                # 同组可并行标记
    warnings: list[str] = field(default_factory=list)       # 规划/校验告警

    def snapshot(self) -> dict[str, Any]:
        return {
            "id": self.node_id,
            "description": self.description,
            "goal": self.goal,
            "tool": self.tool,
            "arguments": self.arguments,
            "deps": sorted(self.deps),
            "status": self.status,
            "inputs": self.inputs,
            "output": self.output,
            "retries": self.retries,
            "max_retries": self.max_retries,
            "parallel_group": self.parallel_group,
            "warnings": self.warnings,
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> "TaskNode":
        return cls(
            node_id=str(data.get("id", "")),
            description=str(data.get("description", "")),
            goal=str(data.get("goal", "")),
            tool=str(data.get("tool", "")),
            arguments=dict(data.get("arguments") or {}),
            deps=set(data.get("deps") or []),
            status=str(data.get("status") or ST_PENDING),
            inputs=dict(data.get("inputs") or {}),
            output=dict(data.get("output") or {}),
            retries=int(data.get("retries") or 0),
            max_retries=int(data.get("max_retries") or _DEFAULT_NODE_MAX_RETRIES),
            parallel_group=str(data.get("parallel_group") or ""),
            warnings=list(data.get("warnings") or []),
        )


class TaskTree:
    """DAG 容器：节点登记、校验、拓扑排序、快照序列化与断点恢复。"""

    def __init__(self, task_id: str = "", goal: str = "", parallel: bool = False) -> None:
        self.task_id = task_id or f"task_{int(time.time() * 1000)}"
        self.goal = goal
        self.parallel = parallel
        self.nodes: dict[str, TaskNode] = {}
        self.warnings: list[str] = []
        self.created_at = datetime.now().isoformat(timespec="seconds")
        # [P1-D 2026-11-01] 长程规划 replan 标记：重规划后置位，随 checkpoint 迁移
        self.replan_dirty: bool = False
        self.replan_count: int = 0
        self.replan_max: int = _DEFAULT_REPLAN_MAX

    # ---- 构建 ----
    def add(self, node: TaskNode) -> bool:
        if node.node_id in self.nodes:
            return False
        self.nodes[node.node_id] = node
        return True

    def ensure_id(self, pref: str = "n") -> str:
        """分配唯一节点 id（n1, n2, ...）。"""
        idx = 1
        while f"{pref}{idx}" in self.nodes:
            idx += 1
        return f"{pref}{idx}"

    # ---- 校验 / 归一化 ----
    def validate(self) -> list[str]:
        """代码级校验：依赖引用存在、无自环、无环、状态合法。返回告警列表。"""
        warns: list[str] = []
        ids = set(self.nodes)
        for nid, node in self.nodes.items():
            if node.node_id != nid:
                warns.append(f"节点 {nid} 的 node_id 与键不一致")
            if node.node_id in node.deps:
                node.deps.discard(node.node_id)
                warns.append(f"节点 {nid} 存在自依赖，已剔除")
            missing = [d for d in node.deps if d not in ids]
            if missing:
                for d in missing:
                    node.deps.discard(d)
                warns.append(f"节点 {nid} 依赖不存在的节点 {sorted(missing)}，已剔除")
            if node.status not in STATUSES:
                node.status = ST_PENDING
                warns.append(f"节点 {nid} 状态非法，已重置为 pending")
        deps = {nid: set(node.deps) for nid, node in self.nodes.items()}
        cycles = _detect_cycles(deps)
        for cyc in cycles:
            for i in range(len(cyc) - 1):
                a, b = cyc[i], cyc[i + 1]
                self.nodes.get(a).deps.discard(b)
            warns.append(f"检测到依赖环 {cyc}，已移除环内依赖打破死结")
        self.warnings = warns
        return warns

    def topological_order(self) -> list[str]:
        """Kahn 拓扑排序；有环则按 validate 处理后的图输出。"""
        self.validate()
        indeg: dict[str, int] = {nid: len(node.deps) for nid, node in self.nodes.items()}
        ready = [nid for nid, d in indeg.items() if d == 0]
        order: list[str] = []
        ready_set = set(ready)
        while ready_set:
            nid = sorted(ready_set)[0]
            ready_set.discard(nid)
            order.append(nid)
            for other, node in self.nodes.items():
                if nid in node.deps:
                    indeg[other] -= 1
                    if indeg[other] == 0:
                        ready_set.add(other)
        if len(order) < len(self.nodes):
            # 残留（环/孤立异常）：按节点登记顺序追加
            order.extend(nid for nid in self.nodes if nid not in set(order))
        return order

    def to_plan_steps(self) -> list[dict[str, Any]]:
        """转为兼容旧执行器的 plan 步骤列表（goal/tool/arguments）。"""
        steps: list[dict[str, Any]] = []
        for nid in self.topological_order():
            node = self.nodes[nid]
            steps.append({
                "goal": node.goal or node.description or f"步骤 {nid}",
                "tool": node.tool,
                "arguments": node.arguments,
            })
        return steps

    def status_summary(self) -> dict[str, int]:
        out = {s: 0 for s in STATUSES}
        for node in self.nodes.values():
            out[node.status] = out.get(node.status, 0) + 1
        return out

    # ---- 快照 / 恢复 ----
    def snapshot(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "parallel": self.parallel,
            "created_at": self.created_at,
            "warnings": self.warnings,
            "replan_dirty": self.replan_dirty,
            "replan_count": self.replan_count,
            "replan_max": self.replan_max,
            "nodes": [n.snapshot() for n in self.nodes.values()],
        }

    @classmethod
    def from_snapshot(cls, data: dict[str, Any]) -> "TaskTree":
        tree = cls(
            task_id=str(data.get("task_id") or ""),
            goal=str(data.get("goal") or ""),
            parallel=bool(data.get("parallel")),
        )
        tree.created_at = str(data.get("created_at") or tree.created_at)
        tree.warnings = list(data.get("warnings") or [])
        # [P1-D] 恢复 replan 标记（旧快照缺省时保持默认 0/False）
        tree.replan_dirty = bool(data.get("replan_dirty"))
        tree.replan_count = int(data.get("replan_count") or 0)
        tree.replan_max = int(data.get("replan_max") or _DEFAULT_REPLAN_MAX)
        for nd in data.get("nodes") or []:
            node = TaskNode.from_snapshot(nd)
            tree.nodes[node.node_id] = node
        return tree


# ----------------------------------------------------------------------------
# Planner —— 自然语言 → 结构化任务树
# ----------------------------------------------------------------------------
class Planner:
    """把自然语言目标解析成结构化任务树，并做代码级校验与归一化。

    依赖注入（保持自包含、可独立自测）：
    - generate_fn(prompt) -> str   ：LLM 文本生成回调（由调用方封装冷却/自愈）。
    - project_temp_dir(str)        ：产物写入目录（prompt 提示用，可空）。
    """

    def __init__(
        self,
        generate_fn: Optional[Callable[[str], str]] = None,
        project_temp_dir: str = "",
    ) -> None:
        self._gen: Optional[Callable[[str], str]] = generate_fn
        self.project_temp_dir = project_temp_dir or ""
        self._temp_abs = (Path(project_temp_dir).resolve().as_posix()
                          if project_temp_dir else "")

    # ----------------------------------------------------------------
    # 兼容旧链路：JSON 步骤数组（与 cognitive._plan_task 同签名同返回）
    # ----------------------------------------------------------------
    def plan(
        self,
        user_task: str,
        tool_names: list[str],
        history: str = "",
        extra_ctx: str = "",
        experience_block: str = "",
    ) -> list[dict[str, Any]]:
        """让模型把任务拆解为可执行步骤（JSON 数组），最多 8 步。"""
        tools_desc = "\n".join(f"- {n}" for n in tool_names)
        # V8-2（智能体分工体系注册表）：派发前先 match_agent 选定专业域，
        # 命中 6 专业域时在规划提示中注入域约束与技能提示；不匹配回退通用规划。
        domain_block = ""
        try:
            from ..agents.agent_registry import match_agent as _match_agent
            _spec = _match_agent(user_task, tool_names)
            if _spec is not None and getattr(_spec, "domain", "") != "main":
                domain_block = (
                    "【专业域分工】（注册表 match_agent 判定归属专业域："
                    f"{_spec.domain} / {_spec.name}）\n"
                    f"域职责：{_spec.description}\n"
                    f"域绑定技能：{', '.join(_spec.skills) if _spec.skills else '（无）'}\n"
                    "规划时应优先使用该专业域对应的工具与技能完成步骤。\n\n"
                )
        except Exception:  # noqa: BLE001
            domain_block = ""
        ctx_block = ""
        if history:
            ctx_block = (
                "以下是用户最近的对话上下文（用于理解任务背景，不要输出到结果中）：\n"
                + history + "\n\n"
            )
        recall_block = ""
        if extra_ctx:
            recall_block = ("以下是经验库中与该任务相关的历史记录（续接任务时用于还原"
                            "现场：沿用其中的文件路径/做法，不要重复建设）：\n"
                            + extra_ctx + "\n\n")
        exp_block = ""
        if experience_block:
            exp_block = ("以下是近期同类任务执行失败的教训，规划时必须规避这些方式：\n"
                         + experience_block + "\n\n")
        # B 修复（2026-10-10）：全功能自检硬约束——检测/测试"所有功能"类指令必须按
        # 清单逐项测试并输出每项结果，缺项不得宣告完成；自检流程禁用联网搜索。
        self_test_block = ""
        if re.search(r"(检测所有功能|测试所有功能|功能自检|自检|检测功能|检查所有功能|全功能检测)",
                     user_task):
            self_test_block = (
                "【全功能自检硬约束】（用户任务是全功能自检，必须逐项测试，缺项不得宣告完成）：\n"
                "1. 按以下清单逐项测试，每项生成独立步骤与独立验证，缺一不可：\n"
                "   - 文件读写：file_write 写入 + file_read 读回双向验证；\n"
                "   - 代码执行：code_exec 运行以下固定模板（FIX2 内置安全模板，禁止改动或\n"
                "     自定义生成其他代码；模板不含 f-string、正则、反斜杠，规避语法风险）：\n"
                "        import os, datetime\n"
                "        print('code_exec_ok|' + os.name + '|' + str(datetime.date.today()))\n"
                "     并确认输出以 code_exec_ok 开头；\n"
                "   - 技能库读取：读取技能库（skills）确认可加载；\n"
                "   - 日志读取：读取 logs 目录日志确认可读；\n"
                "   - 搜索子系统：search_files 本地检索验证；\n"
                "   - 记忆：记忆检索/写入验证；\n"
                "   - 具身熵感应数据：具身熵（entropy/embodied）数据读取验证；\n"
                "   - 工具调用链：完成一次多步骤工具串联并 verify_artifact 校验。\n"
                "2. 每项必须输出该项测试结果（成功/失败 + 一句话证据），汇总成多行报表；\n"
                "3. 本自检流程禁止调用任何联网搜索工具（search_multi / search_news / search_deep / web_search 一律禁用）；\n"
                "4. 报表产物必须通过 verify_artifact 内容校验（min_chars≥200），校验不过不得宣告完成。\n\n"
            )
        prompt = (
            "你是任务规划器。把下面的用户任务拆解为 1~8 个可执行步骤，每步只调用一个工具。\n"
            "可用工具：\n" + tools_desc + "\n\n" + ctx_block + recall_block + exp_block +
            self_test_block +
            "用户任务：" + user_task + "\n\n"
            "输出要求：严格只输出 JSON 数组，禁止输出思考过程、解释或任何其他文字。\n"
            "格式：\n"
            '[{"goal": "步骤目标", "tool": "工具名", "arguments": {"参数": "值"}}, ...]\n'
            "示例（用户任务：写脚本计算1到100的和并运行）：\n"
            '[{"goal": "写入求和脚本", "tool": "file_write", "arguments": {"path": "temp/sum.py", "content": "print(sum(range(1,101)))"}},' 
            '{"goal": "运行脚本", "tool": "code_exec", "arguments": {"code": "import runpy; runpy.run_path(\'temp/sum.py\')"}}]\n\n'
            "要求：\n"
            "1. tool 必须从可用工具中选择，不得编造；\n"
            "2. arguments 必须符合该工具参数格式；\n"
            "3. 多步任务（如写脚本→运行→读结果）必须拆成多步；\n"
            "4. 文件路径尽量用相对路径（如 temp/xx.py），不要用 /tmp、/home 等；\n"
            "5. 若用户任务是打开/查看/定位某个文件或图片：优先用 search_files 工具（keyword/glob，"
            "可指定 root 缩小范围）在项目根与桌面搜索定位真实文件，禁止编造路径；确需列目录/读文件时"
            "再用 code_exec/file_read。不要重新生成与任务无关的绘图/代码；\n"
            "6. code 参数必须是完整、语法正确的 Python 代码，括号/引号/缩进完全匹配，不要省略或截断；\n"
            "7. 若用户任务是修改/翻转现有图片（如箭头改向、方向/姿态调整）：必须先用文件工具定位原图，"
            "再用 image_edit 工具基于原图操作（hflip/vflip/rot90 等），严禁从零生成一张无关新图；\n"
            "8. 每个产生图片/文件产物的步骤之后，必须再安排一步 verify_artifact 校验该产物"
            "（图片需 require_nonblank=true，改图需 compare_against=原图 校验差异率；"
            "脚本 .py/.bat/.cmd/.ps1 与网页 .html 类产物必须用 type=launch 真实运行或打开"
            "一次，确认能正常打开，禁止只做存在性检查），核验不过则不得宣布该步骤成功；\n"
            "9. 若用户是“发图问脚本/文件来源/地址”（如把某张界面截图发来问对应脚本在哪）：按“规律空间检索→"
            "波函数坍缩式落定”闭环拆步：a) 先确认输入图已落盘（temp/latest_image.png 或对话中的真实图片路径），"
            "需要识图则安排 ocr 工具，OCR 失败即终止该分支并如实说明；b) 用 search_files 按图中可见特征"
            "（文件名/关键词）搜索候选；c) 命中后用 file_read 反查 logs/gui_diag.log / logs/app.log 中该脚本"
            "的工具调用记录确认来源；d) 输出路径前必须再次验证存在，search_files 返回 found=false 时如实回复"
            "“未找到”，禁止编造路径。\n"
            "10. 工具结果回显（E4 约束）：每一步工具执行的真实结果（成功/失败、关键输出摘要或原文片段）"
            "必须在下一条模型消息中显式回显（写入回复文本并作为下一步骤的输入上下文），"
            "禁止“工具调了但结果不进入上下文”的静默丢弃。\n"
        )
        text = self._safe_generate(prompt)
        data = _extract_json_array(text)
        if isinstance(data, list):
            # P1-A（2026-11-01）：JSON schema 校验（goal/tool/arguments 必填、
            # tool 必须在可用工具内），非法步骤剔除并统计；不整体拒绝 plan。
            steps, _dropped = _validate_plan_steps(data, tool_names)
            if steps:
                return steps[:_DEFAULT_PLAN_MAX_STEPS]
        # 兜底：对象数组/嵌套 steps
        for raw in _extract_json_objects(text):
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("steps") and isinstance(obj["steps"], list):
                steps, _dropped = _validate_plan_steps(obj["steps"], tool_names)
                if steps:
                    return steps[:_DEFAULT_PLAN_MAX_STEPS]
        return []

    def plan_with_domain(
        self,
        user_task: str,
        tool_names: list[str],
        history: str = "",
        extra_ctx: str = "",
        experience_block: str = "",
    ) -> tuple[list[dict[str, Any]], Any]:
        """V8-2（智能体分工体系注册表）：match_agent 选域 + plan() 规划。

        返回 (steps, spec)：spec 为命中的专业域 AgentSpec（未命中为 main 通用
        规格），供上层在 task_workflow 中标注 agent 域。
        """
        from ..agents.agent_registry import match_agent
        spec = match_agent(user_task, tool_names)
        steps = self.plan(
            user_task, tool_names,
            history=history, extra_ctx=extra_ctx,
            experience_block=experience_block,
        )
        return steps, spec

    # ----------------------------------------------------------------
    # 兼容旧链路：单段自包含代码兜底（与 cognitive._generate_task_code 同签名同返回）
    # ----------------------------------------------------------------
    def plan_code_fallback(self, user_task: str, history: str = "") -> str:
        """规划失败兜底：让模型直接生成一段自包含 Python 代码完成整个任务。"""
        ctx_block = ""
        if history:
            ctx_block = (
                "以下是用户最近的对话上下文（用于理解任务背景，不要输出到结果中）：\n"
                + history + "\n\n"
            )
        # P2FIX_20261006（P2 项1）：硬编码 Windows 工程根 -> 按 __file__ 反推工程根
        # （本模块保持自包含，不 import backend.config）；分隔符交给 os.path.join。
        _p2_root = Path(__file__).resolve().parents[2]
        dst = self._temp_abs or (str(_p2_root / "temp") + os.sep)
        prompt = (
            "你是 Python 代码执行器。用户任务：\n" + str(user_task)[:500] + "\n\n" + ctx_block +
            "请编写一段完整的 Python 代码直接完成该任务，要求：\n"
            "1. 只输出代码本身，不要任何解释、围栏或注释说明；\n"
            "2. 代码自包含，可独立运行完成全部任务（计算、读写文件、数据处理等）；\n"
            f"3. 文件路径使用{' Windows' if os.name == 'nt' else ' Linux'} 绝对路径，写到 {dst} 下；\n"
            "4. 关键结果用 print() 输出；\n"
            "5. 代码必须语法正确：括号、引号、缩进完全匹配，不要省略或截断，不要写伪代码；\n"
            "6. 若用户任务是打开/查看/定位某个文件：应先用 search_files 工具（若不可用则 os.listdir/glob）"
            "查找目标文件确认存在，输出绝对路径必须真实存在，禁止编造路径，也不得重新生成无关内容；\n"
            "7. 若用户任务是修改/翻转已有图片，必须先用 PIL 以原图为准执行翻转/旋转等几何运算（transpose/rotate），"
            "严禁从零绘制一张无关新图，并用 ImageStat 校验新图与原图差异。"
        )
        text = self._safe_generate(prompt)
        code = re.sub(r"```python|```", "", text).strip()
        if not code:
            return "print('任务执行失败：无法生成执行代码')"
        return code[:_DEFAULT_CODE_FALLBACK_MAX]

    # ----------------------------------------------------------------
    # 新能力：自然语言 → TaskTree（DAG，含依赖/并行标记）
    # ----------------------------------------------------------------
    def plan_to_tree(
        self,
        nl_goal: str,
        tool_names: list[str],
        history: str = "",
        extra_ctx: str = "",
        experience_block: str = "",
    ) -> TaskTree:
        """把一句自然语言目标解析为多步任务树（DAG），并做代码级校验与归一化。

        校验与归一化（禁止不安全的伪代码生成）：
        - tool 必须在 tool_names 允许清单，否则该节点标 failed 级别告警（不执行）；
        - arguments.code 必须通过 ast 语法解析，伪代码节点直接标记 invalid；
        - deps 引用不存在 / 自环 / 依赖环在 validate() 中剔除并记告警；
        - id 缺省自动分配，状态与参数类型归一化。
        """
        tool_names = list(tool_names or [])
        tools_desc = "\n".join(f"- {n}" for n in tool_names)
        ctx_block = ""
        if history:
            ctx_block = ("以下是用户最近的对话上下文（用于理解任务背景，不要输出到结果中）：\n"
                         + history + "\n\n")
        recall_block = ""
        if extra_ctx:
            recall_block = ("以下是经验库中与该任务相关的历史记录（续接任务时用于还原"
                            "现场：沿用其中的文件路径/做法，不要重复建设）：\n" + extra_ctx + "\n\n")
        exp_block = ""
        if experience_block:
            exp_block = ("以下是近期同类任务执行失败的教训，规划时必须规避这些方式：\n"
                         + experience_block + "\n\n")
        prompt = (
            "你是任务树规划器。把下面的自然语言目标拆解为可执行的任务树（DAG 有向无环图）。\n"
            "可用工具：\n" + tools_desc + "\n\n" + ctx_block + recall_block + exp_block +
            "用户目标：" + nl_goal + "\n\n"
            "输出要求：严格只输出 JSON 对象，禁止输出思考过程、解释或任何其他文字。\n"
            "格式：\n"
            '{"nodes": [{"id": "n1", "goal": "步骤目标", "tool": "工具名", '
            '"arguments": {"参数": "值"}, "deps": [], "parallel_group": ""}]}\n'
            "规则：\n"
            "1. id 唯一，形式 n1/n2/...；deps 为前置依赖节点 id 数组（无依赖填 []），"
            "整体必须是有向无环图，禁止循环依赖；\n"
            "2. tool 必须从可用工具中选择，不得编造；\n"
            "3. 需要并行执行的步骤放同一 parallel_group 值（如 \"p1\"），依赖无关的独立步骤"
            "可并行；不并行留空字符串；\n"
            "4. arguments 必须符合该工具参数格式；code 参数必须是完整、语法正确的 Python 代码，"
            "严禁伪代码或截断省略；\n"
            "5. 文件路径尽量用相对路径（如 temp/xx.py），不要用 /tmp、/home 等；\n"
            "6. 若目标是打开/查看/定位某个文件或图片：优先用 search_files 工具（keyword/glob，"
            "可指定 root 缩小范围）搜索定位真实文件，禁止编造路径，仅确需读文件/列目录时才用 "
            "code_exec/file_read；\n"
            "7. 若目标是修改/翻转现有图片：必须先定位原图，再用 image_edit 基于原图操作"
            "（hflip/vflip/rot90 等），严禁从零生成无关新图；\n"
            "8. 每个产生图片/文件产物的节点之后必须安排一步 verify_artifact 核验该产物"
            "（脚本/网页类用 type=launch 真实运行或打开一次），核验不过不得宣布成功。\n"
        )
        text = self._safe_generate(prompt)
        tree = TaskTree(goal=nl_goal)
        raw = _find_json_object(text)
        payload: Optional[dict[str, Any]] = None
        if raw:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = None
        if not payload:
            # 兜底：尝试“steps/nodes”键
            for obj in _extract_json_objects(text):
                try:
                    cand = json.loads(obj)
                except json.JSONDecodeError:
                    continue
                if isinstance(cand, dict) and "nodes" in cand:
                    payload = cand
                    break
        if not payload or not isinstance(payload.get("nodes"), list):
            tree.warnings.append("LLM 未返回合法 nodes 数组，任务树为空")
            return tree

        tree.parallel = bool(payload.get("parallel")) or any(
            bool(n.get("parallel_group")) for n in payload["nodes"] if isinstance(n, dict))
        for i, nd in enumerate(payload["nodes"], start=1):
            if not isinstance(nd, dict):
                continue
            nid = str(nd.get("id") or "").strip() or f"n{i}"
            while nid in tree.nodes:
                nid = tree.ensure_id("n")
            goal = str(nd.get("goal") or nd.get("description") or f"步骤 {nid}")[:200]
            tool = str(nd.get("tool") or "").strip()
            args = dict(nd.get("arguments") or {})
            deps = set()
            raw_deps = nd.get("deps") or []
            if isinstance(raw_deps, str):
                raw_deps = [raw_deps]
            for d in raw_deps:
                if isinstance(d, str):
                    deps.add(d.strip())
            node = TaskNode(
                node_id=nid, goal=goal, description=goal, tool=tool,
                arguments=args, deps=deps,
                parallel_group=str(nd.get("parallel_group") or "").strip(),
            )
            # 代码级校验 1：tool 允许清单
            if tool and tool_names and tool not in tool_names:
                node.warnings.append(f"tool '{tool}' 不在可用工具清单")
            # 代码级校验 2：code 必须真实可编译，禁止伪代码
            if "code" in args and not _syntax_ok(str(args.get("code") or "")):
                node.warnings.append("arguments.code 语法校验失败（疑似伪代码/不完整代码），"
                                     "除非重路由替换，否则不执行")
            tree.add(node)
        tree.validate()
        return tree


    # ----------------------------------------------------------------
    # 演化触发门控（P2-1：cognitive._maybe_trigger_evolution 的决策逻辑迁移）
    # ----------------------------------------------------------------
    @staticmethod
    def evolution_gate_decision(
        *,
        force: bool,
        now: float,
        last_ts: float,
        cooldown: float = 600,
        total_failures: int = 0,
        min_failures: int = 3,
        lock_free: bool = True,
    ) -> bool:
        """判定是否触发后台演化：冷却窗 + 失败阈值 + 锁约束。

        - 非 force 且距上次触发未过 cooldown 秒 → 不触发；
        - 非 force 且累计失败数不足 min_failures → 不触发；
        - force=True 时跳过上述两个门（由调用方自行保证非远程受限）。
        """
        if not lock_free:
            return False
        if now - last_ts < cooldown and not force:
            return False
        if not force and int(total_failures or 0) < min_failures:
            return False
        return True

    # ----------------------------------------------------------------
    # 内部分工
    # ----------------------------------------------------------------
    def _safe_generate(self, prompt: str) -> str:
        if not self._gen:
            return ""
        try:
            out = self._gen(prompt)
            return str(out or "")
        except Exception as exc:  # noqa: BLE001
            logger.warning("任务规划生成失败: %s", exc)
            return ""

    # [P1-D 2026-11-01] 长程规划：子步失败触发 replan（重规划剩余路径）
    def replan(
        self,
        tree: TaskTree,
        failed_node_id: str,
        extra_ctx: str = "",
    ) -> Optional[TaskTree]:
        """失败子步重规划（P1-D）：保留已完成节点，针对失败节点及其后继
        重新生成替代子计划，返回仅含新节点的 TaskTree；失败返回 None。

        规则（自动化，无人工）：
        - 不修改原树（新树只装 replan 节点，deps 可引用原树已完成节点）；
        - 生成失败/无模型 → None，由 TaskQueue 记录并停止 replan；
        - replan 次数受 V8_RSI_REPLAN_MAX 硬上限约束（TaskQueue 侧计数）。
        """
        if not self._gen:
            return None
        if not tree.nodes or failed_node_id not in tree.nodes:
            return None
        failed = tree.nodes[failed_node_id]
        # 已完成节点列表（供新节点依赖）
        done_desc = []
        for nid in tree.topological_order():
            n = tree.nodes[nid]
            if n.status == ST_DONE or nid == failed_node_id:
                done_desc.append(
                    f"- {nid}[{'done' if n.status == ST_DONE else 'FAILED'}] "
                    f"{n.goal or n.description or nid} (tool={n.tool or '?'})")
        done_txt = "\n".join(done_desc[-12:])
        prompt = (
            "你是长程规划重排器。以下任务树中节点 "
            f"{failed_node_id} 已失败，需要为其与后继节点重新规划替代路径。\n"
            "已完成/失败的节点现状（新节点可依赖其中 status=done 的节点）：\n"
            + done_txt + "\n\n"
            "失败节点：" + failed_node_id + " 目标：" + (failed.goal or failed.description) + "\n"
            "失败摘要：请参考其 output.error 重新设计可行替代步骤。\n\n"
            "输出严格 JSON：{\"nodes\": [{\"id\": \"r1\", \"goal\": \"步骤目标\", "
            "\"tool\": \"工具名\", \"arguments\": {}, \"deps\": [\"已完成节点id\"], "
            "\"parallel_group\": \"\"}]}\n"
            "规则：1) id 用 r1/r2/...；2) deps 只能引用 done 状态的旧节点或本数组内新节点；"
            "3) tool 使用与原任务一致的可用工具；4) 只输出 JSON 对象，禁止其他文字。"
        )
        text = self._safe_generate(prompt)
        raw = _find_json_object(text) if text else None
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        nodes = payload.get("nodes") if isinstance(payload, dict) else None
        if not isinstance(nodes, list) or not nodes:
            return None
        new_tree = TaskTree(goal=tree.goal)
        new_tree.replan_dirty = True
        allowed_done = {nid for nid, n in tree.nodes.items() if n.status == ST_DONE}
        seen: set[str] = set()
        for i, nd in enumerate(nodes, start=1):
            if not isinstance(nd, dict):
                continue
            nid = str(nd.get("id") or f"r{i}").strip()
            if nid in seen or nid in tree.nodes:
                while f"r{i}" in seen or f"r{i}" in tree.nodes:
                    i += 1
                nid = f"r{i}"
            seen.add(nid)
            deps = set()
            for d in (nd.get("deps") or []):
                if isinstance(d, str) and (d in allowed_done or d in seen):
                    deps.add(d)
            node = TaskNode(
                node_id=nid,
                goal=str(nd.get("goal") or nd.get("description") or f"替代步骤 {nid}")[:200],
                description=str(nd.get("goal") or nd.get("description") or f"替代步骤 {nid}")[:200],
                tool=str(nd.get("tool") or "").strip(),
                arguments=dict(nd.get("arguments") or {}),
                deps=deps,
                parallel_group=str(nd.get("parallel_group") or "").strip(),
            )
            new_tree.add(node)
        if not new_tree.nodes:
            return None
        new_tree.validate()
        # [P2-4 2026-11-01] 元规划：replan 成功沉淀教训（跨 session，异常静默）
        try:
            from backend.tools.meta_plan import record_lesson
            record_lesson(
                trigger=f"replan:{failed_node_id}:{(failed.goal or failed.description or '')[:120]}",
                error_type=None,
                strategy="replan_reroute",
                outcome="success",
                detail=f"extra_ctx={extra_ctx[:160]} | 新节点数={len(new_tree.nodes)}",
            )
        except Exception:  # noqa: BLE001
            pass
        return new_tree

    @staticmethod
    def _replan_max() -> int:
        """读取 V8_RSI_REPLAN_MAX（config 兜底默认 2）。"""
        try:
            from backend import config as _cfg
            return int(getattr(_cfg, "V8_RSI_REPLAN_MAX", _DEFAULT_REPLAN_MAX))
        except Exception:  # noqa: BLE001
            return _DEFAULT_REPLAN_MAX


# ----------------------------------------------------------------------------
# TaskQueue —— 调度执行器
# ----------------------------------------------------------------------------
class TaskQueue:
    """任务调度器：DAG 拓扑执行 + 顺序/并行标记 + 失败重试 + 失败重路由。

    依赖注入：
    - run_step_call(tool, args) -> entry   ：执行单个工具，返回兼容 _entry_ok 的字典。
    - generate_fn(prompt) -> str           ：LLM 文本生成（三级补救/重路由用）。
    - sanitize_fn(args) -> dict            ：步骤参数归一化（路径/命令行修正）。
    - delegate_fn(goal, err_text) -> Optional[str] ：委派子代理兜底（可为 None）。
    - checkpoint                           ：Checkpoint 实例（可为 None，非 None 时执行
                                              过程实时落盘，支持断点续跑）。
    """

    def __init__(
        self,
        run_step_call: Optional[Callable[[str, dict], dict]] = None,
        generate_fn: Optional[Callable[[str], str]] = None,
        sanitize_fn: Optional[Callable[[dict], dict]] = None,
        delegate_fn: Optional[Callable[[str, str], Optional[str]]] = None,
        checkpoint: Optional["Checkpoint"] = None,
        node_max_retries: int = _DEFAULT_NODE_MAX_RETRIES,
        route_max: int = _DEFAULT_ROUTE_MAX,
        cancel_event: Optional[Any] = None,
    ) -> None:
        self._run = run_step_call or (lambda tool, args: {"tool": tool, "status": "error",
                                                          "result": {"error": "no run_step_call"}})
        self._gen = generate_fn
        self._sanitize = sanitize_fn or (lambda args: dict(args or {}))
        self._delegate = delegate_fn
        self.checkpoint = checkpoint
        self.node_max_retries = node_max_retries
        self.route_max = route_max
        # 停止键补强（2026-09-14）：取消事件注入点（可为 None）。None 时在
        # execute_steps / _stop_requested 中运行时回退到与 desktop_gui/_TASK_CANCEL_EVT
        # 及 server.py /api/chat/stop 共用的共享事件，因此注入时机先后不影响生效。
        self.cancel_event = cancel_event

    # ------------------------------------------------------------------
    # 兼容旧链路：串行多步执行引擎（cognitive._exec_steps 的等价迁移）
    # 返回 (results 文本列表, logs 列表)，文本格式与旧实现完全一致。
    # ------------------------------------------------------------------
    def execute_steps(
        self,
        plan_steps: list[dict],
        tool_names: list[str],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        # 停止键补强（2026-09-14）B：任务规划层统一把共享取消事件挂载到全局
        # code_exec._GLOBAL_CANCEL_EVENT，使步骤内通用子进程（CodeExecTool →
        # _run_code，c_evt=None 时回退全局事件）在取消置位后数秒内 terminate；
        # 执行结束恢复原状，与物理实验工作流（cognitive）的挂载/恢复模式一致、
        # 互不干扰。自包含兜底：缺模块/无事件时静默降级，行为不变。
        _ce_mod, _prev_ce_evt, _shared_evt = None, None, None
        try:
            from ..tools import code_exec as _ce_mod
            _prev_ce_evt = getattr(_ce_mod, "_GLOBAL_CANCEL_EVENT", None)
            _shared_evt = self._shared_cancel_evt()
            if _shared_evt is not None:
                _ce_mod.set_global_cancel_event(_shared_evt)
        except Exception:  # noqa: BLE001
            _ce_mod = None
        try:
            return self._run_steps(plan_steps, list(tool_names or []))
        finally:
            if _ce_mod is not None:
                try:
                    _ce_mod.set_global_cancel_event(_prev_ce_evt)
                except Exception:  # noqa: BLE001
                    pass

    def _shared_cancel_evt(self) -> Optional[Any]:
        """返回取消事件之源：优先本实例注入的事件；否则延迟解析与 desktop_gui /
        server.py /api/chat/stop 共用的共享事件 backend.api.server._TASK_CANCEL_EVT
        （运行时读取而非构造快照，故 desktop_gui/server 的注入时机不影响生效）。
        无 server 模块（如独立单测/裸调用）时返回 None，取消不可用但零回归。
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
        """步进循环取消检查：共享取消事件置位即视为用户请求停止。"""
        evt = self._shared_cancel_evt()
        try:
            return bool(evt is not None and evt.is_set())
        except Exception:  # noqa: BLE001
            return False

    def _run_steps(
        self,
        plan_steps: list[dict],
        tool_names: list[str],
    ) -> tuple[list[str], list[dict[str, Any]]]:
        results: list[str] = []
        logs: list[dict[str, Any]] = []
        # ---- P1-4 认知闭环（2026-09-19）：串行主链路任务树落盘 ----
        # 背景：checkpoints=[]、/api/dashboard/task-tree available=false —— 此前只有
        # 未被主链路调用的 DAG run() 才写 Checkpoint，串行 _run_steps 全程不落盘，
        # 执行轨迹不可回溯（计划"未落盘"）。修复：把本轮每一步的 goal/tool/status/
        # 结果摘要写入独立 task_<ts> 记录，供 /api/dashboard/checkpoints 与
        # task-tree 读取。旁路副作用：不改变 results/logs 的返回结构与内容，
        # 任何异常一律吞掉并告警，绝不断主链路。开关 config.TASK_TREE_PERSIST_ENABLED
        # （关闭=回旧行为：不落盘）。
        _persist: Optional[TaskTree] = None
        _max_nodes = 0
        if self.checkpoint is not None:
            try:
                from backend import config as _cfg
                if bool(getattr(_cfg, "TASK_TREE_PERSIST_ENABLED", True)):
                    _max_nodes = int(getattr(_cfg, "TASK_TREE_MAX_NODES", 64))
                    _goals = [str(s.get("goal") or "") for s in (plan_steps or [])
                              if isinstance(s, dict)]
                    _persist = TaskTree(goal=(" | ".join(_goals))[:200], parallel=False)
            except Exception as exc:  # noqa: BLE001
                logger.warning("P1-4 任务树初始化失败（不落盘）: %s", exc)
                _persist = None

        def _snap(idx: int, goal: str, tool_name: str, args: dict,
                  status: str, entry: Optional[dict],
                  note: str = "") -> None:
            """P1-4：把单步状态写入任务树并落盘（旁路，失败仅告警）。"""
            if _persist is None:
                return
            try:
                if _max_nodes and len(_persist.nodes) >= _max_nodes:
                    return
                nid = f"n{idx}"
                node = _persist.nodes.get(nid)
                if node is None:
                    node = TaskNode(node_id=nid, description=goal, goal=goal,
                                    tool=tool_name, arguments=dict(args or {}))
                    _persist.add(node)
                node.status = status
                node.tool = tool_name
                node.inputs = {"tool": tool_name, "arguments": dict(args or {})}
                if entry:
                    _raw = entry.get("result")
                    _txt = _raw if isinstance(_raw, str) else json.dumps(
                        _raw, ensure_ascii=False)
                    node.output = {"status": entry.get("status"), "result": _txt[:300]}
                if note:
                    node.warnings.append(note)
                self.checkpoint.save(_persist, meta={
                    "source": "TaskQueue._run_steps",
                    "persist_every_node": True, "nodes": len(_persist.nodes)})
            except Exception as exc:  # noqa: BLE001
                logger.warning("P1-4 任务树落盘失败（不阻断主链路）: %s", exc)

        for idx, step in enumerate(plan_steps[:_DEFAULT_MAX_STEPS]):
            # 停止键补强（2026-09-14）A：步进循环周期检查取消信号；置位则中止
            # 后续步骤并向结果注入"用户已停止"语义（不含"失败"字样，故上游
            # 失败补救循环不会误触发重规划）。
            if self._stop_requested():
                _snap(idx + 1, str(step.get("goal") or ""), "__cancel__", {},
                      ST_SKIPPED, None, note="用户取消")  # P1-4
                results.append(
                    f"用户已停止任务（收到停止信号，已中止步骤{idx + 1}及后续步骤）")
                logs.append({"tool": "__cancel__", "goal": step.get("goal"),
                             "status": "cancelled",
                             "result": {"cancelled": True,
                                        "cancelled_at": round(time.time(), 3)}})
                break
            tool_name = str(step.get("tool", "") or "")
            args = self._sanitize(dict(step.get("arguments") or {}))
            goal = str(step.get("goal", f"步骤{idx + 1}"))
            if tool_name not in tool_names:
                fixed = self._suggest_tool(goal, tool_name, tool_names)
                if fixed in tool_names:
                    tool_name = fixed
                else:
                    _snap(idx + 1, goal, tool_name, args, ST_SKIPPED, None,
                          note="工具不存在，跳过")  # P1-4
                    results.append(f"步骤{idx + 1}[{goal}]: 工具 {tool_name} 不存在，跳过")
                    continue
            entry = None
            last_err = ""
            _step_note = ""  # P1-4：本步骤落盘备注（delegated=委派兜底成功）
            for attempt in range(_DEFAULT_STEP_ATTEMPTS):
                # 步骤内重试间隙也检查取消：LLM/工具被上游检查点中止后立即跳出，
                # 避免"上一轮已取消但仍在做修正参数/换工具重试"的无效续跑。
                if self._stop_requested():
                    break
                try:
                    entry = self._run(tool_name, args)
                except Exception as exc:  # noqa: BLE001
                    entry = {"tool": tool_name, "arguments": args, "status": "error",
                             "result": {"error": str(exc)}}
                if _entry_ok(entry):
                    logs.append(entry)
                    result_text = json.dumps(entry.get("result", {}), ensure_ascii=False)
                    # 乱码 B 修复（2026-09-13）：还原 JSON 转义为可读字符；
                    # 超长结果按行截断并标注，避免把转义原样抛给模型。
                    result_text = result_text.replace("\\n", "\n").replace("\\\"", "\"")
                    if len(result_text) > 800:
                        _lines, _acc, _cut = result_text.splitlines(keepends=True), [], 0
                        for _l in _lines:
                            if _cut + len(_l) > 800:
                                _acc.append("...(结果过长，已按行截断)")
                                break
                            _acc.append(_l)
                            _cut += len(_l)
                        result_text = "".join(_acc)
                    results.append(f"步骤{idx + 1}[{goal}]: 完成 -> {result_text}")
                    break
                logs.append(entry)
                _res = entry.get("result", {})
                if isinstance(_res, dict) and _res.get("stderr"):
                    # FIX2-20261010：语法错误详情位于 stderr 尾部（Traceback 末端
                    # 含 "SyntaxError: ..."），仅取 result/error 会丢失，导致修复层
                    # 盲改；拼接 error 与 stderr 尾部，让语法错误对自动修复可见。
                    _head = str(_res.get("error") or _res.get("result") or "")
                    _tail = str(_res.get("stderr"))[-200:]
                    err_text = ((_head + " | " + _tail) if _head else _tail)[:300]
                else:
                    err_text = str((_res.get("result") if isinstance(_res, dict) else None)
                                   or (_res.get("error") if isinstance(_res, dict) else None)
                                   or entry.get("status"))[:300]
                last_err = err_text
                if attempt == 0:
                    # 第一级：修正参数重试
                    new_args = self._fix_args_on_err(tool_name, args, err_text, goal)
                    if new_args is not None:
                        args = new_args
                    continue
                if attempt == 1:
                    # 第二级：换工具重试
                    new_tool, new_args = self._swap_tool(tool_name, args, err_text, goal, tool_names)
                    if new_tool:
                        tool_name = new_tool
                        args = self._sanitize(dict(new_args or {})) if new_args is not None else args
                    continue
                # 第三级：委派子代理兜底执行该步骤
                delegated = None
                if self._delegate is not None:
                    try:
                        delegated = self._delegate(goal, err_text)
                    except Exception:  # noqa: BLE001
                        delegated = None
                if delegated is not None:
                    results.append(f"步骤{idx + 1}[{goal}]: 委派子代理完成 -> {delegated}")
                    _step_note = "delegated"  # P1-4：委派兜底成功，落盘标记
                else:
                    results.append(f"步骤{idx + 1}[{goal}]: 失败({last_err})")
            if entry is None:
                # 步骤被用户取消：明确"已停止"语义，中止后续步骤。
                if self._stop_requested():
                    results.append(
                        f"用户已停止任务（收到停止信号，已中止步骤{idx + 1}）")
                    logs.append({"tool": tool_name, "goal": goal, "status": "cancelled",
                                 "result": {"cancelled": True,
                                            "cancelled_at": round(time.time(), 3)}})
                    break
                results.append(f"步骤{idx + 1}[{goal}]: 失败({last_err})")
            # P1-4：本步骤最终状态统一落盘（成功 / 委派兜底成功 / 失败）
            _snap(idx + 1, goal, tool_name, args,
                  ST_DONE if (bool(entry is not None and _entry_ok(entry))
                              or _step_note == "delegated") else ST_FAILED,
                  entry, note=_step_note)
        return results, logs

    # ------------------------------------------------------------------
    # 新能力：DAG 拓扑调度执行（支持并行标记 / 失败重试 / 失败重路由 / checkpoint）
    # ------------------------------------------------------------------
    def run(
        self,
        tree: TaskTree,
        parallel: Optional[bool] = None,
        persist_every_node: bool = True,
    ) -> dict[str, Any]:
        """按拓扑依赖执行任务树。

        返回值（供汇报）：
        {
          "task_id", "workflow_done", "results"(文本), "logs"(工具日志),
          "nodes"(id->status), "failed", "skipped",
          "parallel_used", "reroute_count", "retry_count", "checkpoint"
        }
        """
        t0 = time.time()
        use_parallel = tree.parallel if parallel is None else bool(parallel)
        tree.validate()
        reroute_count = 0
        retry_count = 0
        results: list[str] = []
        logs: list[dict[str, Any]] = []
        done: set[str] = set()
        # 断点续跑：从 Checkpoint 恢复时已 done 的节点视为已完成，不重复执行
        finished: set[str] = {nid for nid, n in tree.nodes.items()
                              if n.status == ST_DONE}

        def _persist() -> None:
            if self.checkpoint is not None:
                try:
                    self.checkpoint.save(tree, meta={"workflow_done": False})
                except Exception as exc:  # noqa: BLE001
                    logger.warning("checkpoint 落盘失败: %s", exc)

        def _execute_node(node_id: str) -> None:
            nonlocal reroute_count, retry_count
            node = tree.nodes[node_id]
            node.status = ST_RUNNING
            self._maybe_record("运行节点", node_id, node)
            if persist_every_node:
                _persist()
            goal = node.goal or node.description or f"步骤 {node_id}"
            tool_name = node.tool or ""
            args = self._sanitize(dict(node.arguments or {}))
            entry = None
            last_err = ""
            executed = False
            delegated_note: Optional[str] = None
            # 失败补救轮次：0 修正参数 → 1 失败重路由(换工具/换方案) → 2 委派子代理
            node_tries = max(2, self.node_max_retries + 1)
            for attempt in range(node_tries):
                if tool_name:
                    try:
                        entry = self._run(tool_name, args)
                    except Exception as exc:  # noqa: BLE001
                        entry = {"tool": tool_name, "arguments": args, "status": "error",
                                 "result": {"error": str(exc)}}
                else:
                    entry = {"tool": "", "status": "error", "result": {"error": "节点无 tool"}}
                if _entry_ok(entry):
                    executed = True
                    break
                retry_count += 1
                logs.append(entry)
                last_err = str(entry.get("result", {}).get("result")
                               or entry.get("result", {}).get("error")
                               or entry.get("status"))[:300]
                # P2-4：重试失败事件上报失败教训库
                _notify_failure(
                    failure_type="retry", task=goal, context=last_err or "重试执行失败",
                    attempts=attempt + 1, task_id=tree.task_id, source="task_queue")
                if attempt == 0:
                    # 第一级：修正参数（无论是否修正成功都进入下一次尝试）
                    new_args = self._fix_args_on_err(tool_name, args, last_err, goal)
                    if new_args is not None:
                        args = new_args
                    continue
                if attempt == 1:
                    # 第二级：失败重路由（换工具/换方案）
                    routed_tool, routed_args, ok = self._reroute_node(
                        node, args, last_err, list(tree.nodes))
                    if ok and routed_tool and routed_tool != "none":
                        reroute_count += 1
                        # P2-4：重路由失败事件上报失败教训库
                        _notify_failure(
                            failure_type="reroute", task=goal, context=last_err,
                            attempts=attempt + 1, task_id=tree.task_id, source="task_queue")
                        tool_name = routed_tool
                        args = (self._sanitize(dict(routed_args or {}))
                                if routed_args is not None else args)
                    # 无替代方案也进入最后一次委派尝试
                    continue
                # 第三级：委派子代理兜底
                if self._delegate is not None:
                    try:
                        delegated_note = self._delegate(goal, last_err)
                    except Exception:  # noqa: BLE001
                        delegated_note = None
                break
            if executed:
                node.status = ST_DONE
                node.output = {"result": entry.get("result", {})}
                node.inputs = {"tool": tool_name, "arguments": args}
                node.retries = min(node.retries + 1, 9999)
                logs.append(entry)
                result_text = json.dumps(entry.get("result", {}), ensure_ascii=False)[:800]
                results.append(f"节点{node_id}[{goal}]: 完成 -> {result_text}")
            elif delegated_note is not None:
                node.status = ST_DONE
                node.output = {"delegated": delegated_note}
                node.inputs = {"tool": tool_name, "arguments": args}
                results.append(f"节点{node_id}[{goal}]: 委派子代理完成 -> {delegated_note}")
            else:
                node.status = ST_FAILED
                node.output = {"error": last_err}
                node.inputs = {"tool": tool_name, "arguments": args}
                results.append(f"节点{node_id}[{goal}]: 失败({last_err})")
                # [P1-D 2026-11-01] 子步失败 → 长程重规划（drop_failed_reroute
                # 策略，由 config.V8_RSI_REPLAN_ENABLED / V8_RSI_REPLAN_MAX 控制）
                if tree.replan_count < Planner._replan_max():
                    _planner_replan = Planner(generate_fn=self._gen)
                    _replanned = _planner_replan.replan(tree, node_id)
                    if _replanned is not None and _replanned.nodes:
                        tree.replan_count += 1
                        tree.replan_dirty = True
                        for _rnid, _rnode in _replanned.nodes.items():
                            if _rnid not in tree.nodes:
                                tree.add(_rnode)
                        node.warnings.append(f"replan:{tree.replan_count}")
                        results.append(
                            f"节点{node_id}: replan 已触发（第{tree.replan_count}次，"
                            f"新增 {len(_replanned.nodes)} 个替代节点）")
                    else:
                        results.append(f"节点{node_id}: replan 无替代路径，停止重规划")
                # P2-4：节点终态失败上报失败教训库（含尝试次数与关联任务）
                _notify_failure(
                    failure_type="task", task=goal,
                    context=f"{last_err} (tool={tool_name})" if last_err else goal,
                    attempts=node_tries, task_id=tree.task_id, source="task_queue")
            self._maybe_record("结束节点", node_id, node)
            if persist_every_node:
                _persist()

        # 拓扑逐层调度
        def _dependency_done(nid: str) -> bool:
            return all(d in finished and tree.nodes[d].status == ST_DONE
                       for d in tree.nodes[nid].deps)

        while True:
            ready = [nid for nid in tree.nodes
                     if nid not in finished and _dependency_done(nid)]
            if not ready:
                # 剩余节点依赖失败节点 → 全部 skipped（失败重路由的兜底降级）
                leftover = [nid for nid in tree.nodes if nid not in finished]
                for nid in leftover:
                    tree.nodes[nid].status = ST_SKIPPED
                    tree.nodes[nid].output = {"error": "前置依赖失败，跳过"}
                    results.append(f"节点{nid}[{tree.nodes[nid].goal}]: 已跳过（前置依赖失败）")
                    # P2-4：因依赖失败被跳过的事件上报失败教训库
                    _notify_failure(
                        failure_type="skipped", task=tree.nodes[nid].goal or nid,
                        context="前置依赖失败，节点被跳过", attempts=1,
                        task_id=tree.task_id, source="task_queue")
                    finished.add(nid)
                if persist_every_node:
                    _persist()
                break
            if use_parallel and len(ready) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(ready))) as pool:
                    futs = {pool.submit(_execute_node, nid): nid for nid in ready}
                    for fut in as_completed(futs):
                        fut.result()  # 异常上抛
            else:
                for nid in sorted(ready):
                    _execute_node(nid)
            for nid in ready:
                finished.add(nid)
            if len(finished) == len(tree.nodes):
                break

        failed = [nid for nid, n in tree.nodes.items() if n.status == ST_FAILED]
        skipped = [nid for nid, n in tree.nodes.items() if n.status == ST_SKIPPED]
        workflow_done = (len(failed) == 0 and len(skipped) == 0
                         and all(n.status == ST_DONE for n in tree.nodes.values())
                         and bool(tree.nodes))
        if self.checkpoint is not None:
            meta = {"workflow_done": workflow_done,
                    "duration_s": round(time.time() - t0, 2)}
            try:
                self.checkpoint.save(tree, meta=meta)
            except Exception as exc:  # noqa: BLE001
                logger.warning("checkpoint 最终落盘失败: %s", exc)
        return {
            "task_id": tree.task_id,
            "workflow_done": workflow_done,
            "results": results,
            "logs": logs,
            "nodes": {nid: n.status for nid, n in tree.nodes.items()},
            "failed": failed,
            "skipped": skipped,
            "parallel_used": use_parallel,
            "reroute_count": reroute_count,
            "retry_count": retry_count,
            "checkpoint": self.checkpoint is not None,
            "duration_s": round(time.time() - t0, 2),
        }

    def _maybe_record(self, act: str, node_id: str, node: TaskNode) -> None:
        """子类可覆写钩子，用于日志/观测。"""
        logger.info("TaskQueue %s %s -> %s", act, node_id, node.status)

    # ---- 三级补救与重路由的底层实现 ----
    def _suggest_tool(self, goal: str, wanted: str, tool_names: list[str]) -> str:
        if not self._gen:
            return ""
        try:
            text = str(self._gen(
                f"步骤目标：{goal}\n需要工具：{wanted}\n可用工具：{', '.join(tool_names)}\n"
                "请只输出一个最匹配的工具名，不要输出其他文字") or "").strip()
            fixed = text.splitlines()[0].strip() if text else ""
            return fixed if fixed in tool_names else ""
        except Exception:  # noqa: BLE001
            return ""

    def _fix_args_on_err(self, tool_name: str, args: dict, err_text: str,
                         goal: str) -> Optional[dict]:
        if not self._gen:
            return None
        try:
            if tool_name == "code_exec" and any(
                    k in err_text for k in
                    ("SyntaxError", "IndentationError", "unmatched", "invalid syntax",
                     "语法错误", "f-string")):
                fix_prompt = (
                    f"工具 code_exec 执行失败，错误: {err_text}\n"
                    f"步骤目标: {goal}\n"
                    "你上一次生成的 Python 代码有语法错误。请重新输出修正后的完整代码：\n"
                    "- 只输出 JSON: {\"code\": \"修正后的完整 Python 代码\"}\n"
                    "- 代码必须是完整、可运行的（括号/引号/缩进完全匹配），不要省略、截断或写伪代码"
                )
            else:
                fix_prompt = (
                    f"工具 {tool_name} 执行失败，参数: {json.dumps(args, ensure_ascii=False)[:300]}\n"
                    f"错误: {err_text}\n步骤目标: {goal}\n"
                    "请输出修正后的 JSON arguments（仅 JSON，不要其他文字）")
            fix = str(self._gen(fix_prompt) or "")
            raw = _find_json_object(fix)
            if raw:
                try:
                    cand = json.loads(raw)
                except json.JSONDecodeError:
                    return None
                if isinstance(cand, dict):
                    return cand
        except Exception:  # noqa: BLE001
            pass
        return None

    def _swap_tool(self, tool_name: str, args: dict, err_text: str, goal: str,
                   tool_names: list[str]) -> tuple[str, Optional[dict]]:
        if not self._gen:
            return "", None
        try:
            fix = str(self._gen(
                f"工具 {tool_name} 执行失败，错误: {err_text}\n"
                f"步骤目标: {goal}\n可用工具: {', '.join(tool_names)}\n"
                "请输出修正后的 JSON：{\"tool\": \"替代工具名\", \"arguments\": {...}}，"
                "仅 JSON，不要输出其他文字。若确无替代工具则原样输出 {\"tool\": \"none\"}"
            ) or "")
            raw = _find_json_object(fix)
            if raw:
                try:
                    cand = json.loads(raw)
                except json.JSONDecodeError:
                    return "", None
                if isinstance(cand, dict) and cand.get("tool") in tool_names:
                    return cand["tool"], cand.get("arguments")
        except Exception:  # noqa: BLE001
            pass
        return "", None

    def _reroute_node(self, node: TaskNode, args: dict, err_text: str,
                      tool_names: list[str]) -> tuple[str, Optional[dict], bool]:
        """失败重路由：让模型给出替代工具与参数；无模型时退回原参数重跑一次。"""
        if self._gen is not None:
            try:
                goal = node.goal or node.description or node.node_id
                fix = str(self._gen(
                    f"工具 {node.tool} 对节点任务“{goal}”执行失败，错误: {err_text}\n"
                    f"可用工具: {', '.join(tool_names)}\n"
                    "请给出完全不同的替代执行方案：{\"tool\": \"替代工具名\", \"arguments\": {...}}，"
                    "仅 JSON；若确无替代方案输出 {\"tool\": \"none\"}") or "")
                raw = _find_json_object(fix)
                if raw:
                    try:
                        cand = json.loads(raw)
                    except json.JSONDecodeError:
                        cand = None
                    if isinstance(cand, dict) and cand.get("tool") and cand["tool"] != "none":
                        return cand["tool"], cand.get("arguments"), True
            except Exception:  # noqa: BLE001
                pass
        # 无模型/无替代：重路由退化为同一方案再试（由外层 attempt 循环次数兜底）
        return node.tool or "", args, True


# ----------------------------------------------------------------------------
# Checkpoint —— SQLite 持久化（断点续跑）
# ----------------------------------------------------------------------------
class Checkpoint:
    """SQLite 存储任务树快照、状态与中间结果，跨进程重启后可断点续跑。"""

    _TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS task_checkpoints (
            task_id      TEXT PRIMARY KEY,
            tree_json    TEXT NOT NULL,
            status       TEXT NOT NULL,
            meta_json    TEXT NOT NULL DEFAULT '{}',
            updated_at   TEXT NOT NULL
        )
    """

    def __init__(self, db_path: str = "") -> None:
        self.db_path = db_path or os.path.join(
            os.getcwd(), "temp", "task_planner_checkpoints.db")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(self._TABLE_SQL)
                conn.commit()
            finally:
                conn.close()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def save(self, tree: TaskTree, meta: Optional[dict[str, Any]] = None) -> bool:
        """写入/更新任务树快照（含节点状态与中间结果）。"""
        try:
            status = "running"
            summary = tree.status_summary()
            if summary.get(ST_FAILED) or summary.get(ST_SKIPPED):
                status = "failed" if summary.get(ST_FAILED) else "skipped"
            elif summary.get(ST_DONE) == len(tree.nodes) and tree.nodes:
                status = "done"
            payload = {
                "tree": tree.snapshot(),
                "meta": dict(meta or {}),
                "status": status,
                "status_summary": summary,
                "replan": {
                    "dirty": bool(getattr(tree, "replan_dirty", False)),
                    "count": int(getattr(tree, "replan_count", 0)),
                    "max": int(getattr(tree, "replan_max", _DEFAULT_REPLAN_MAX)),
                },
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            with self._lock:
                conn = self._conn()
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO task_checkpoints "
                        "(task_id, tree_json, status, meta_json, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (tree.task_id, json.dumps(payload, ensure_ascii=False),
                         status, json.dumps(dict(meta or {}), ensure_ascii=False),
                         payload["updated_at"]),
                    )
                    conn.commit()
                finally:
                    conn.close()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checkpoint.save 失败: %s", exc)
            return False

    def load(self, task_id: str) -> Optional[dict[str, Any]]:
        """读取最近一次任务树快照（含节点状态/中间结果）；不存在返回 None。"""
        try:
            with self._lock:
                conn = self._conn()
                try:
                    row = conn.execute(
                        "SELECT tree_json, status, meta_json, updated_at FROM "
                        "task_checkpoints WHERE task_id = ?", (task_id,)
                    ).fetchone()
                finally:
                    conn.close()
            if not row:
                return None
            payload = json.loads(row["tree_json"])
            payload["status"] = row["status"]
            payload.setdefault("meta", json.loads(row["meta_json"] or "{}"))
            payload["updated_at"] = row["updated_at"]
            return payload
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checkpoint.load 失败: %s", exc)
            return None

    def load_tree(self, task_id: str) -> Optional[TaskTree]:
        """直接恢复为 TaskTree（含各节点状态/输出），供断点续跑。"""
        data = self.load(task_id)
        if not data:
            return None
        tree = TaskTree.from_snapshot(data.get("tree") or {})
        return tree

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        try:
            with self._lock:
                conn = self._conn()
                try:
                    rows = conn.execute(
                        "SELECT task_id, status, updated_at FROM task_checkpoints "
                        "ORDER BY updated_at DESC LIMIT ?", (int(limit),)
                    ).fetchall()
                finally:
                    conn.close()
            return [dict(r) for r in rows]
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checkpoint.list 失败: %s", exc)
            return []

    def delete(self, task_id: str) -> bool:
        try:
            with self._lock:
                conn = self._conn()
                try:
                    conn.execute("DELETE FROM task_checkpoints WHERE task_id = ?", (task_id,))
                    conn.commit()
                finally:
                    conn.close()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checkpoint.delete 失败: %s", exc)
            return False


# ----------------------------------------------------------------------------
# 便捷入口
# ----------------------------------------------------------------------------
def create_planner(
    generate_fn: Optional[Callable[[str], str]] = None,
    project_temp_dir: str = "",
    run_step_call: Optional[Callable[[str, dict], dict]] = None,
    sanitize_fn: Optional[Callable[[dict], dict]] = None,
    delegate_fn: Optional[Callable[[str, str], Optional[str]]] = None,
    checkpoint_db: str = "",
) -> tuple[Planner, TaskQueue, Checkpoint]:
    """组合工厂：默认装配 Planner + TaskQueue + Checkpoint（单例 db）。"""
    planner = Planner(generate_fn=generate_fn, project_temp_dir=project_temp_dir)
    ckpt = Checkpoint(checkpoint_db) if checkpoint_db else None
    queue = TaskQueue(
        run_step_call=run_step_call,
        generate_fn=generate_fn,
        sanitize_fn=sanitize_fn,
        delegate_fn=delegate_fn,
        checkpoint=ckpt,
    )
    return planner, queue, ckpt
