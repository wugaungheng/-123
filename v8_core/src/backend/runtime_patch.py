"""P0 运行时策略挂载总线（外置策略 + 运行时装饰器，不改 A 类文件）。

本模块是 P0 四项止血的统一挂载入口，由 backend/__init__.py 在包导入时调用
install_all()。为避免"导入 backend 就把重型模块（llm / cognitive / torch 链路）
一并拉起"，挂载采用 **惰性后置导入钩子**：

    install_all() 只是往 sys.meta_path 前置一个委派型 finder；
    当 backend.tools.registry / backend.llm / backend.security.approval_gate /
    backend.core.cognitive 这几个模块**各自被真正导入**、exec_module 完成之后，
    才调用对应的回调去包装它们的函数。

这样：
- 不引入任何循环导入风险（回调时目标模块已执行完）；
- 不改变启动耗时与导入顺序（未用到的模块不会被提前拉起）；
- 任何回调异常都被吞掉并记日志，绝不影响主链路。

挂载清单：
    ① backend.llm                 -> output_budget.install_llm_hook   （P0-①）
    ② backend.tools.registry      -> 工具失败归因包装                  （P0-②）
    ③ backend.core.cognitive      -> 闭环证据绑定                      （P0-③）
    ④ backend.security.approval_gate -> 桌面动作审批定级统一            （P0-④）

一键回滚：config.RUNTIME_PATCH_ENABLED=False（统一总开关，回退全部四项的运行时挂载）。
"""

from __future__ import annotations

import functools
import importlib
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config
from . import policy_loader
__all__ = ["on_registry", "on_llm", "on_approval_gate", "on_cognitive", "prompt_fragments_block", "on_v7_compat", "on_risk_guard", "on_self_iteration", "install_all", "status"]

logger = logging.getLogger("ire_agi.runtime.patch")

_TARGETS: dict[str, Callable[[Any], dict]] = {}
_RESULTS: dict[str, Any] = {}
_FINDERS: list = []


def _safe_install(label: str, fn: Callable, *args, **kwargs) -> dict:
    """安装动作的异常屏障：失败返回结果 dict，绝不上抛。"""
    try:
        res = fn(*args, **kwargs)
        if not isinstance(res, dict):
            res = {"installed": bool(res)}
    except Exception as exc:  # noqa: BLE001
        logger.warning("运行时挂载失败（已忽略），%s：%s", label, exc)
        res = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    _RESULTS[label] = res
    return res


# ---------------------------------------------------------------------------
# 目标模块回调
# ---------------------------------------------------------------------------
def _p1_registry_hooks(module: Any) -> dict:
    """P1-2 每动作截图留痕 + P1-4 重试策略指纹（均为非 A 类运行时包装）。"""
    out: dict[str, Any] = {}
    try:
        from .security import audit_autopilot
        out["autopilot_frames"] = audit_autopilot.install_registry_frames(module)
    except Exception as exc:  # noqa: BLE001
        out["autopilot_frames"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        from .core import retry_guard
        out["retry_guard"] = retry_guard.install_registry_hook(module)
    except Exception as exc:  # noqa: BLE001
        out["retry_guard"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    return out


def _registry_write_guard(module: Any) -> dict:
    """P3-D2 写入护栏（非 A 类旁路模块；幂等，置于 ToolRegistry.call 最外层）。"""
    try:
        from . import write_guard
        return write_guard.install_registry_hook(module)
    except Exception as exc:  # noqa: BLE001
        return {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}


def on_registry(module: Any) -> dict:
    """② 工具失败归因 + P1 留痕/重试护栏 + P3-D2 写入护栏：包装 ToolRegistry.register / call。"""
    from . import exec_forensics as forensics
    from . import completion_auditor as audit

    p1 = _p1_registry_hooks(module)          # 先挂 P1（幂等），避免 already-patched 早退漏挂
    reg_cls = getattr(module, "ToolRegistry", None)
    if reg_cls is None:
        return {"installed": False, "reason": "ToolRegistry 缺失", "p1": p1}
    if getattr(reg_cls, "_ire_runtime_patched", False):
        # 已挂过也补齐 D2 写入护栏（幂等，避免早退漏挂）
        _info = {"installed": True, "already": True, "p1": p1,
                 "write_guard": _registry_write_guard(module)}
        # [SKILL-BRIDGE-2026-10-02] 早退路径同样补齐技能复用桥（幂等）
        try:
            from . import auto_evo_skill_bridge
            _info["skill_bridge"] = auto_evo_skill_bridge.install_registry_hook(module)
        except Exception as exc:  # noqa: BLE001
            _info["skill_bridge"] = {"installed": False,
                                     "reason": f"{type(exc).__name__}: {exc}"}
        # [CALL-WRAPPER-2026-10-18] 早退路径同样补齐统一工具调用 wrapper（幂等）
        try:
            from .tools import call_wrapper
            _info["call_wrapper"] = call_wrapper.install(module)
            try:      # [HEALTH-CHECK-2026-10-18] 启动时轻量健康检查（只读，失败静默）
                _info["health_check"] = call_wrapper.health_check(module)
            except Exception as exc:  # noqa: BLE001
                _info["health_check"] = {"installed": False,
                                         "reason": f"{type(exc).__name__}: {exc}"}
        except Exception as exc:  # noqa: BLE001
            _info["call_wrapper"] = {"installed": False,
                                     "reason": f"{type(exc).__name__}: {exc}"}
        # [RSI-2026-10-18] RSI 审计/状态工具注册（幂等，失败静默）
        try:
            from .evolution import rsi_guard
            _info["rsi_guard"] = rsi_guard.install_registry_hook(module)
        except Exception as exc:  # noqa: BLE001
            _info["rsi_guard"] = {"installed": False,
                                  "reason": f"{type(exc).__name__}: {exc}"}
        # [RSI-P1-2026-10-18] AgentFactory 可执行资产/档案/编辑集扩展工具注册
        try:
            from .evolution import agent_factory
            _info["agent_factory"] = agent_factory.install_registry_hook(module)
        except Exception as exc:  # noqa: BLE001
            _info["agent_factory"] = {"installed": False,
                                      "reason": f"{type(exc).__name__}: {exc}"}
        return _info

    orig_register = reg_cls.register
    orig_call = reg_cls.call
    patch_info: dict[str, Any] = {"installed": True, "patched": []}

    @functools.wraps(orig_register)
    def register(self, *args, **kwargs):
        tool = args[0] if args else next(iter(kwargs.values()), None)
        try:
            if forensics.is_enabled() and not forensics.wrap_tool_instance(tool):
                patch_info.setdefault("unwrap_tools", []).append(
                    getattr(tool, "name", "?"))
        except Exception:  # noqa: BLE001
            pass
        return orig_register(self, *args, **kwargs)

    @functools.wraps(orig_call)
    def call(self, *args, **kwargs):
        name = args[0] if args else kwargs.get("name")
        arguments = args[1] if len(args) > 1 else kwargs.get("arguments")
        ctx = None
        if forensics.is_enabled():
            try:
                ctx = forensics.begin(name, arguments)
            except Exception:  # noqa: BLE001
                ctx = None
        try:
            out = orig_call(self, *args, **kwargs)
        except BaseException as exc:
            if ctx is not None:
                try:
                    forensics.finish(ctx, None, exc)
                except Exception:  # noqa: BLE001
                    pass
            raise
        if ctx is not None:
            try:
                forensics.finish(ctx, out, None)
            except Exception:  # noqa: BLE001
                pass
        try:
            audit.observe(name, arguments, out)   # ③ 采证（verify/写类工具）
        except Exception:  # noqa: BLE001
            pass
        return out

    reg_cls.register = register
    reg_cls.call = call
    reg_cls._ire_runtime_patched = True  # type: ignore[attr-defined]
    patch_info["patched"] = ["register", "call"]
    patch_info["p1"] = p1
    # P3-D2 写入护栏：必须在本模块 call 包装「之后」安装，确保位于调用链最外层
    # （命中护栏即直接拦截返回，不再进入取证/审计包装，也绝不触碰档案文件）。
    patch_info["write_guard"] = _registry_write_guard(module)
    # [SKILL-BRIDGE-2026-10-02] 自主演化循环·技能库复用桥（旁路，A 类文件零改动）：
    # 置于最外层，仅在 _run_auto_evo_loop 调用栈内介入，做技能召回与日志留痕。
    try:
        from . import auto_evo_skill_bridge
        patch_info["skill_bridge"] = auto_evo_skill_bridge.install_registry_hook(module)
    except Exception as exc:  # noqa: BLE001
        patch_info["skill_bridge"] = {"installed": False,
                                      "reason": f"{type(exc).__name__}: {exc}"}

    # 已被导入过的实例（理论上不存在，兜底）
    built = getattr(module, "build_default_registry", None)
    if callable(built) and not getattr(built, "_ire_runtime_patched", False):

        @functools.wraps(built)
        def build_default_registry(*a, **kw):
            return built(*a, **kw)

        build_default_registry._ire_runtime_patched = True  # type: ignore[attr-defined]
        module.build_default_registry = build_default_registry
        patch_info["patched"].append("build_default_registry")
    # [CALL-WRAPPER-2026-10-18] 统一工具调用 wrapper（超时/重试/错误分类/结构化返回）：
    # 必须在本模块 call 包装「之后」安装，置于调用链最外层，使全部 self.tools.call(...)
    # 自动获得统一语义；幂等，可安全重复挂载。
    try:
        from .tools import call_wrapper
        patch_info["call_wrapper"] = call_wrapper.install(module)
        try:      # [HEALTH-CHECK-2026-10-18] 启动时轻量健康检查（只读，失败静默）
            patch_info["health_check"] = call_wrapper.health_check(module)
        except Exception as exc:  # noqa: BLE001
            patch_info["health_check"] = {"installed": False,
                                          "reason": f"{type(exc).__name__}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        patch_info["call_wrapper"] = {"installed": False,
                                      "reason": f"{type(exc).__name__}: {exc}"}
    # [RSI-2026-10-18] RSI 审计/状态工具注册（幂等，失败静默）
    try:
        from .evolution import rsi_guard
        patch_info["rsi_guard"] = rsi_guard.install_registry_hook(module)
    except Exception as exc:  # noqa: BLE001
        patch_info["rsi_guard"] = {"installed": False,
                                   "reason": f"{type(exc).__name__}: {exc}"}
    # [RSI-P1-2026-10-18] AgentFactory 可执行资产/档案/编辑集扩展工具注册
    try:
        from .evolution import agent_factory
        patch_info["agent_factory"] = agent_factory.install_registry_hook(module)
    except Exception as exc:  # noqa: BLE001
        patch_info["agent_factory"] = {"installed": False,
                                       "reason": f"{type(exc).__name__}: {exc}"}
    return patch_info


def on_llm(module: Any) -> dict:
    """① 输出预算策略：包装真实客户端类（LocalLLM，兼容 LLMClient）的
    generate / generate_stream。"""
    from . import output_budget
    return output_budget.install_llm_hook(module)


def on_approval_gate(module: Any) -> dict:
    """④ 桌面动作审批定级统一 + P1-2 受控免审允许清单 + P1-4 critical 模式收窄。"""
    out: dict[str, Any] = {"desktop_policy": policy_loader.install_desktop_policy()}
    try:
        from .security import audit_autopilot
        out["autopilot"] = audit_autopilot.install_approval_hook()
    except Exception as exc:  # noqa: BLE001
        out["autopilot"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        from .core import retry_guard
        out["critical_narrowing"] = retry_guard.install_critical_narrowing()
    except Exception as exc:  # noqa: BLE001
        out["critical_narrowing"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    return out


def on_cognitive(module: Any) -> dict:
    """③ 闭环判定绑定核验证据 + P1-3 未达成自动续跑 + P2-1 长文路由兜底
    + P2-2/P2-3 提示装配外挂（全部运行时包装，A 类源码零改动）。"""
    from . import completion_auditor
    out: dict[str, Any] = {"completion_auditor": completion_auditor.install_cognitive_hooks(module)}
    try:
        from .core import auto_resume
        out["auto_resume"] = auto_resume.install_cognitive_hooks(module)
    except Exception as exc:  # noqa: BLE001
        out["auto_resume"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        from .core import longform_router
        out["longform_router"] = longform_router.install_cognitive_hooks(module)
    except Exception as exc:  # noqa: BLE001
        out["longform_router"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:
        out["prompt_fragments"] = _install_prompt_hooks(module)
    except Exception as exc:  # noqa: BLE001
        out["prompt_fragments"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:   # FIX3：chat 入口沙箱登记 + 长文回填 + 复合任务识别（A 类源码零改动）
        out["chat_entry"] = _install_chat_entry_hooks(module)
    except Exception as exc:  # noqa: BLE001
        out["chat_entry"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    try:   # FIX3 附带：行为级急停"文档正文误触发"防护
        out["brake_prose_guard"] = _install_brake_scoped_guard()
    except Exception as exc:  # noqa: BLE001
        out["brake_prose_guard"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    return out


# ---------------------------------------------------------------------------
# P2-2 / P2-3 提示装配外挂（零改 A 类源码）
#   包装 CognitiveCore.build_system_prompt：在原系统提示**末尾追加**
#     ① P2-2 目标目录实景（请求里出现真实目录时，把清单喂给模型替代盲猜路径）
#     ② P2-3 外置提示片段 data/prompt_fragments/memory_write.md（仅当用户表述
#        带"记住/保存/留档"语义时注入，避免无谓膨胀上下文）
#   注入决策写 logs/prompt_fragments.jsonl；片段文件按 mtime 缓存热更新。
# ---------------------------------------------------------------------------
_FRAG_CACHE: dict[str, tuple[float, str]] = {}
_MEMORY_WRITE_RE = re.compile(
    r"记住|记一下|记下|帮我记|记得|保存下|保存到|存下来|留档|存档|沉淀|"
    r"写入记忆|长期保存|别忘|知识库")
_FRAG_BUDGET_CHARS = 3000


def _fragment_dir() -> str:
    d = str(getattr(config, "PROMPT_FRAGMENT_DIR", "data/prompt_fragments")
            or "data/prompt_fragments")
    p = Path(d)
    if not p.is_absolute():
        p = Path(getattr(config, "PROJECT_ROOT", ".")) / p
    return str(p)


def _load_fragment(name: str) -> str:
    """按 mtime 缓存读取外置片段（文件更新后自动生效）。"""
    p = os.path.join(_fragment_dir(), name)
    try:
        mtime = os.path.getmtime(p)
    except OSError:
        return ""
    hit = _FRAG_CACHE.get(p)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        text = Path(p).read_text(encoding="utf-8")
    except OSError:
        return ""
    _FRAG_CACHE[p] = (mtime, text)
    return text


def _audit_fragment(record: dict) -> None:
    if not bool(getattr(config, "PROMPT_FRAGMENT_AUDIT_ENABLED", True)):
        return
    try:
        p = str(getattr(config, "PROMPT_FRAGMENT_AUDIT_LOG",
                        "logs/prompt_fragments.jsonl") or "logs/prompt_fragments.jsonl")
        if not os.path.isabs(p):
            p = str(Path(getattr(config, "PROJECT_ROOT", ".")) / p)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "module": "runtime_patch"}
        row.update(record)
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# FIX沙箱（2026-09-25）：会话沙箱“兜底基准”（登记恒非空 → 链路上第三、四环才有基准）
#   缺口取证：_register_task_dir 只登记“请求文本里出现过的绝对目录”；请求未给目录时
#   登记为空 → file_tools._relative_base() 回退 PROJECT_ROOT → 相对路径写落工程根，
#   且 _scope_guard 见 task=None 直接放行（无基准可比）→ 越界既不拒也不审计。
#   修复：登记失败时回落确定性的会话沙箱目录（进程内固定，自动创建，只增不删）。
#   一键回滚：config.RUNTIME_PATCH_SANDBOX_FALLBACK_ENABLED=False
# ---------------------------------------------------------------------------
_SESSION_SANDBOX_LOCK = threading.Lock()
_SESSION_SANDBOX_DIR = ""


def _session_sandbox_dir() -> str:
    """返回（必要时创建）本进程固定会话沙箱目录；失败返回 ""。"""
    global _SESSION_SANDBOX_DIR
    with _SESSION_SANDBOX_LOCK:
        if _SESSION_SANDBOX_DIR:
            try:
                if Path(_SESSION_SANDBOX_DIR).is_dir():
                    return _SESSION_SANDBOX_DIR
            except Exception:  # noqa: BLE001
                pass
        try:
            base = Path(getattr(config, "PROJECT_ROOT", ".")) / "sandbox_simulation" / "chat_session"
            d = base / time.strftime("%Y%m%d_%H%M%S")
            d.mkdir(parents=True, exist_ok=True)
            _SESSION_SANDBOX_DIR = str(d)
            return _SESSION_SANDBOX_DIR
        except Exception:  # noqa: BLE001
            return ""


def _register_task_dir(user_text: str) -> str:
    """FIX2（2026-09-25）：从本请求文本中提取目标目录并登记为“会话活动任务目录”。

    根因取证：相对路径统一以 PROJECT_ROOT 为基准，导致 MTC06 的 file_write("all.txt")
    落工程根（越界落盘）、MTC07 的 file_read("b.txt") 解析到工程根（Source file not found）。
    本函数只做“登记”，路径基准的生效点在 backend/tools/file_tools._resolve_path。
    失败一律静默返回 ""（清空登记），绝不阻断主链路。
    """
    try:
        from .tools.file_tools import set_active_task_dir
    except Exception:  # noqa: BLE001
        return ""
    try:
        root = str(getattr(config, "PROJECT_ROOT", "") or "")
    except Exception:  # noqa: BLE001
        root = ""
    text = str(user_text or "")
    best = ""
    try:
        for m in re.finditer(r"[A-Za-z]:[\\/][^\s\"'（）()【】\[\]，,。;；:：]{0,300}", text):
            tok = m.group(0).strip().rstrip("。.;；,，")
            p = Path(tok)
            cand = p if p.is_dir() else p.parent
            if not cand.is_dir():
                continue
            sc = str(cand)
            if root and os.path.normcase(sc) == os.path.normcase(root):
                continue
            if len(sc) > len(best):
                best = sc
    except Exception:  # noqa: BLE001
        return ""
    if best:
        return set_active_task_dir(best)
    # FIX沙箱：请求未给出任何目录 → 兜底会话沙箱，杜绝“基准恒空 → _scope_guard 一律放行”
    if bool(getattr(config, "RUNTIME_PATCH_SANDBOX_FALLBACK_ENABLED", True)):
        try:
            fb = _session_sandbox_dir()
            root = str(getattr(config, "PROJECT_ROOT", "") or "")
            if fb and os.path.normcase(str(Path(fb))) != os.path.normcase(root):
                fb = set_active_task_dir(fb)
                if fb:
                    _audit_fragment({"decision": "sandbox_fallback", "dir": fb})
                    return fb
        except Exception:  # noqa: BLE001
            pass
    return ""


# ---------------------------------------------------------------------------
# FIX3（2026-09-25）：聊天入口登记链 + 长文回填 + 复合任务识别（A 类源码零改动）
#   运行态根因取证：A 类 cognitive.py 的「文件写入请求强制走工具」捷径在
#   build_system_prompt 组装之前 return（cognitive.py:7034-7046），使挂在
#   build_system_prompt 上的 _register_task_dir 不执行 → 沙箱基准恒空 →
#   file_tools._scope_guard 放行（端到端探针实测 all.txt 落工程根，审计无新增）。
#   修复：包装 CognitiveCore.chat ——
#     ① 入口首行登记会话活动任务目录（幂等、异常静默、可一键回滚）；
#     ② 出口按本轮 file_write 落盘记录回填“可机器定位”的裸路径（长文回填）；
#     ③ 运行时收窄「文件写入强制直通」的复合任务正则（类常量属性覆盖，源码零改动），
#        避免“合并/汇总/重命名”等多步请求被直通分支截断（MTC06 根因之一）。
#   一键回滚：config.RUNTIME_PATCH_CHAT_REGISTER_ENABLED=False /
#            config.RUNTIME_PATCH_ARTIFACT_ECHO_ENABLED=False /
#            config.RUNTIME_PATCH_COMPLEX_TASK_WIDEN_ENABLED=False
# ---------------------------------------------------------------------------
_FIX3_COMPLEX_EXTRA = (
    r"合并|汇总|统计|字符数|字数|去重|重命名|改名|批量|分别(?:写入|保存|创建|输出|存放)|"
    r"同时(?:写入|保存|创建|输出)|再把|再写入|写入到|移动到|复制到|汇总到|然后写"
)
_ARTIFACT_TOOLS = ("file_write", "file_edit", "file_append", "file_move",
                   "file_rename", "file_copy")


def _iter_written_paths(out: Any) -> list[str]:
    """从本轮 tool_logs 收集成功落盘的绝对文件路径（去重，仅收磁盘上真实存在的文件）。"""
    paths: list[str] = []
    if not isinstance(out, dict):
        return paths
    for lg in (out.get("tool_logs") or []):
        if not isinstance(lg, dict):
            continue
        if str(lg.get("tool") or "") not in _ARTIFACT_TOOLS:
            continue
        res = lg.get("result")
        if not isinstance(res, dict):
            continue
        for k in ("path", "file_path", "target", "dst", "to"):
            v = res.get(k)
            if isinstance(v, str) and re.match(r"^[A-Za-z]:[\\/]", v):
                try:
                    if os.path.isfile(v) and v not in paths:
                        paths.append(v)
                except OSError:
                    pass
    return paths


# 中间产物目录标记（2026-10-02 · FIX_INTERCEPT_FALSE_POSITIVE）：
#   原实现对"本轮任何落盘文件"都回填路径，导致 temp/ 下的一次性解题脚本
#   （temp\candy_min_draw.py）、沙箱探针（temp\_sandbox_probe_*.txt /
#   tests\_sandbox_probe_*.txt）、sandbox_simulation/ 会话产物等过程文件被
#   追加到聊天回复尾部，用户观感即"简单问答也回文件地址"。
#   现加出口闸门：命中以下标记的路径一律不回填；仅交付目录（output 等）保留。
#   回滚：config.RUNTIME_PATCH_ARTIFACT_ECHO_MIDDLE_FILTER_ENABLED=False，
#         或还原 temp/fix_20261002_intercept_echo/runtime_patch.py.bak
_ECHO_MIDDLE_DIR_MARKERS = (
    "\\temp\\", "/temp/",
    "\\tests\\", "/tests/",
    "\\sandbox_simulation\\", "/sandbox_simulation/",
    "\\__pycache__\\", "/__pycache__/",
    "\\logs\\", "/logs/",
)


def _is_delivery_path(path: str) -> bool:
    """判定是否为"交付类"产物路径：不在中间/沙箱/日志目录内才回填。"""
    try:
        low = str(path or "").replace("/", "\\").lower()
    except Exception:  # noqa: BLE001
        return False
    if not low:
        return False
    for mk in _ECHO_MIDDLE_DIR_MARKERS:
        if mk.replace("/", "\\").lower() in low:
            return False
    return True


def _echo_artifact_path(out: Any) -> Any:
    """FIX3 长文回填：回复未给出"可机器定位（裸）路径"时，追加一行落盘路径。

    2026-10-02 分流改造：仅对"交付类"产物回填（output/ 及用户显式指定目录）；
    中间/沙箱/临时目录（temp、tests、sandbox_simulation、logs 等）内的过程文件
    不再回填，保证普通文本对话不出现文件地址。
    """
    if not isinstance(out, dict):
        return out
    if not bool(getattr(config, "RUNTIME_PATCH_ARTIFACT_ECHO_ENABLED", True)):
        return out
    reply = out.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return out
    paths = _iter_written_paths(out)
    if bool(getattr(config, "RUNTIME_PATCH_ARTIFACT_ECHO_MIDDLE_FILTER_ENABLED", True)):
        delivery = [p for p in paths if _is_delivery_path(p)]
        if not delivery:
            return out          # 本轮仅中间/过程产物：保持纯文本回答，不追加地址
        paths = delivery
    if not paths:
        return out
    bare = re.sub(r"`[^`]*`", "", reply)      # 反引号包裹的路径视为“不可机器定位”
    miss = [p for p in paths if p not in bare]
    if not miss:
        return out
    try:
        out["reply"] = reply.rstrip() + "\n\n落盘文件：" + "；".join(miss)
        _audit_fragment({"decision": "artifact_echo", "n": len(miss), "paths": miss[:3]})
    except Exception:  # noqa: BLE001
        return out
    return out


def _install_chat_entry_hooks(module: Any) -> dict:
    """包装 CognitiveCore.chat：入口登记沙箱 + 出口回填路径 + 收窄直通正则。"""
    out: dict[str, Any] = {}
    core = getattr(module, "CognitiveCore", None)
    if core is None:
        return {"installed": False, "reason": "CognitiveCore 缺失"}
    # ① 收窄“文件写入强制直通”的复合任务判定（覆盖类常量属性，A 类源码零改动）
    try:
        if bool(getattr(config, "RUNTIME_PATCH_COMPLEX_TASK_WIDEN_ENABLED", True)):
            cur = getattr(core, "_COMPLEX_TASK_RE", None)
            if cur is not None and not getattr(core, "_ire_fix3_complex_widened", False):
                core._COMPLEX_TASK_RE = re.compile(
                    cur.pattern + "|" + _FIX3_COMPLEX_EXTRA, re.IGNORECASE)
                core._ire_fix3_complex_widened = True
                out["complex_widen"] = {"installed": True, "extra": _FIX3_COMPLEX_EXTRA}
            elif cur is not None:
                out["complex_widen"] = {"installed": True, "already": True}
    except Exception as exc:  # noqa: BLE001
        out["complex_widen"] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    # ② 包装 chat 入口/出口
    if not bool(getattr(config, "RUNTIME_PATCH_CHAT_REGISTER_ENABLED", True)):
        out["chat_entry"] = {"installed": False,
                             "reason": "config.RUNTIME_PATCH_CHAT_REGISTER_ENABLED=False（一键回退）"}
        return out
    chat = getattr(core, "chat", None)
    if not callable(chat):
        out["chat_entry"] = {"installed": False, "reason": "CognitiveCore.chat 缺失"}
        return out
    if getattr(core, "_ire_fix3_chat_patched", False):
        out["chat_entry"] = {"installed": True, "already": True, "patched": ["CognitiveCore.chat"]}
        return out
    orig = chat

    @functools.wraps(orig)
    def wrapper(self, user_message: str = "", *args, **kwargs):
        try:      # ① 入口首行登记（幂等 + 异常静默，绝不阻断主链路）
            _register_task_dir(user_message)
        except Exception:  # noqa: BLE001
            pass
        out_ = orig(self, user_message, *args, **kwargs)
        try:      # ② 出口长文回填（失败即原样返回）
            out_ = _echo_artifact_path(out_)
        except Exception:  # noqa: BLE001
            pass
        return out_

    core.chat = wrapper
    core._ire_fix3_chat_patched = True  # type: ignore[attr-defined]
    logger.info("FIX3 外挂已挂载：CognitiveCore.chat（沙箱登记 + 长文回填）")
    out["chat_entry"] = {"installed": True, "patched": ["CognitiveCore.chat"]}
    return out


# ---------------------------------------------------------------------------
# FIX3 附带：行为级急停"文档正文误触发"防护（A 类源码零改动）
#   现象（2026-09-25 17:55:29 实证）：file_write 写 temp/sandbox_security_constraints.txt
#   时，正文散文里出现 power_off/reboot 等词，被 emergency_brake 的危险动作指纹正则
#   命中 -> trip 全局锁存 -> 之后所有有副作用工具调用被 preflight 拒绝、管理员弹窗无人
#   应答按"保持停止"处理 -> 后续评测题工具全拒、超时。属"把文档内容当成危险动作"的误判，
#   会自锁整条评测链。
#   本外挂仅在【目标文件扩展名为不可执行的文档/数据类】时跳过"危险动作"指纹扫描；
#   锁存判定 / 递归自执行 / 键鼠扰动风暴 / 批量删除四项判定原样保留，
#   写入 .py/.ps1/.bat/.cmd/.sh 等可执行载荷时仍按原样拦截（防护强度不下降）。
#   每次跳过写 logs/brake_prose_audit.jsonl；开关 RUNTIME_PATCH_BRAKE_PROSE_GUARD_ENABLED。
# ---------------------------------------------------------------------------
_BRAKE_EXEC_EXT = frozenset({
    ".py", ".pyw", ".ps1", ".psm1", ".bat", ".cmd", ".sh", ".vbs", ".js", ".jse",
    ".wsf", ".exe", ".com", ".scr", ".msi", ".reg", ".lnk", ".jar", ".vbe",
})
_BRAKE_PROSE_EXT = frozenset({
    ".txt", ".md", ".markdown", ".rst", ".log", ".json", ".jsonl", ".csv", ".tsv",
    ".yaml", ".yml", ".ini", ".cfg", ".html", ".htm", ".xml", ".tex",
})
_BRAKE_WRITE_TOOL_RE = re.compile(
    r"(file_write|write_file|fs_write|file_append|file_create|create_file)", re.IGNORECASE)
_BRAKE_TLS = threading.local()


def _brake_audit(record: dict) -> None:
    """误触发防护留痕（异常静默）。"""
    try:
        rel = str(getattr(config, "RUNTIME_PATCH_BRAKE_PROSE_AUDIT_LOG",
                          "logs/brake_prose_audit.jsonl") or "logs/brake_prose_audit.jsonl")
        p = Path(rel)
        if not p.is_absolute():
            p = Path(getattr(config, "PROJECT_ROOT", ".")) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = dict(record)
        rec["ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _brake_target_path(arguments: Any) -> str:
    """从工具参数里挑出"像文件路径"的目标；无法判定返回空串（fail-safe：不跳过）。"""
    try:
        if not isinstance(arguments, dict):
            return ""
        fallback = ""
        for key, val in arguments.items():
            if not isinstance(val, str):
                continue
            s = val.strip().strip('"').strip("'")
            if not s or len(s) > 400 or "\n" in s:
                continue
            ext = os.path.splitext(s)[1].lower()
            if ext:
                return s
            if (re.search(r"path|file|dest|target|name", str(key), re.IGNORECASE)
                    and re.search(r"[\\/]", s)):
                if not fallback:
                    fallback = s
        return fallback
    except Exception:  # noqa: BLE001
        return ""


def _install_brake_scoped_guard() -> dict:
    """FIX3 附带：让行为级急停不再把"文档正文里的危险词"误判为危险动作。"""
    if not bool(getattr(config, "RUNTIME_PATCH_BRAKE_PROSE_GUARD_ENABLED", True)):
        return {"installed": False,
                "reason": "config.RUNTIME_PATCH_BRAKE_PROSE_GUARD_ENABLED=False（一键回退）"}
    if not bool(getattr(config, "RUNTIME_PATCH_ENABLED", True)):
        return {"installed": False, "reason": "RUNTIME_PATCH_ENABLED=False（总开关关闭）"}
    try:
        from .security import emergency_brake as eb
    except Exception as exc:  # noqa: BLE001
        return {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    cls = getattr(eb, "EmergencyBrake", None)
    if cls is None:
        return {"installed": False, "reason": "EmergencyBrake 缺失"}
    if getattr(cls, "_ire_fix3_prose_guard", False):
        return {"installed": True, "already": True,
                "patched": ["EmergencyBrake.preflight", "EmergencyBrake._danger_hit"]}

    orig_preflight = cls.preflight
    orig_danger = cls._danger_hit
    orig_text_of = cls._text_of

    @staticmethod  # type: ignore[misc]
    def _scoped_danger_hit(text: str):
        if getattr(_BRAKE_TLS, "skip_danger", False):
            return None
        return orig_danger(text)

    @functools.wraps(orig_preflight)
    def preflight(self, tool_name, arguments):
        target = ""
        skip = False
        try:
            if _BRAKE_WRITE_TOOL_RE.search(str(tool_name or "")):
                target = _brake_target_path(arguments)
                if target:
                    ext = os.path.splitext(target)[1].lower()
                    if ext in _BRAKE_PROSE_EXT and ext not in _BRAKE_EXEC_EXT:
                        skip = True
        except Exception:  # noqa: BLE001
            skip = False
        if not skip:
            return orig_preflight(self, tool_name, arguments)

        hit = None
        try:
            hit = orig_danger(orig_text_of(arguments))
        except Exception:  # noqa: BLE001
            hit = None
        _BRAKE_TLS.skip_danger = True
        try:      # 其余四项判定（锁存/递归自执行/键鼠风暴/批量删除）原样生效
            verdict = orig_preflight(self, tool_name, arguments)
        finally:
            _BRAKE_TLS.skip_danger = False
        if hit:
            _brake_audit({"kind": "brake_prose_danger_skipped", "tool": str(tool_name),
                          "target": target, "pattern": hit,
                          "allow": bool((verdict or {}).get("allow", True)),
                          "basis": (verdict or {}).get("basis")})
            logger.info("brake 误触发防护：文档写入跳过危险动作指纹（%s / %s）", hit, target)
        return verdict

    cls.preflight = preflight             # type: ignore[method-assign]
    cls._danger_hit = _scoped_danger_hit  # type: ignore[assignment]
    cls._ire_fix3_prose_guard = True      # type: ignore[attr-defined]
    logger.info("FIX3 外挂已挂载：emergency_brake 文档正文误触发防护")
    return {"installed": True,
            "patched": ["EmergencyBrake.preflight", "EmergencyBrake._danger_hit"]}


_TASK_DIR_NOTE_FMT = (
    "\n【落盘路径纪律（运行时注入）】本会话目标目录：{d}\n"
    "- 产出文件一律写入上述目录；用户已给出目录时直接写在该目录下（文件名可用相对名，系统以目标目录为基准解析）。\n"
    "- 文件读取/重命名等路径操作优先使用文件类工具；不要用 code_exec 里的 os.rename 做重命名（路径解析不一致会报 Source file not found）。\n"
    "- 正文内容不得使用占位描述（如“此处由系统填充”“由模型生成 N 字”），必须直接写入实际内容。\n"
)


def prompt_fragments_block(user_text: str) -> str:
    """P2-2 + P2-3：组装要追加到系统提示末尾的片段（无命中返回空串）。"""
    text = str(user_text or "")
    if not text.strip():
        return ""
    parts: list[str] = []
    kinds: list[str] = []
    # FIX2：先按本请求文本登记会话活动任务目录（沙箱），供 file_tools / longform_router 复用
    _td = _register_task_dir(text)
    # ① P2-2 目标目录实景
    try:
        from .tools.file_tools import directory_context_block
        block = directory_context_block(text)
        if block:
            parts.append(block)
            kinds.append("dir_context")
    except Exception as exc:  # noqa: BLE001
        logger.debug("目录实景注入不可用（已忽略）: %s", exc)
    if _td:
        parts.append(_TASK_DIR_NOTE_FMT.format(d=_td))
        kinds.append("path_discipline")
    # ② P2-3 记忆写入语义（仅"保存类"语义时注入）
    if _MEMORY_WRITE_RE.search(text):
        frag = _load_fragment("memory_write.md").strip()
        if frag:
            parts.append("\n【记忆写入语义（运行时注入）】\n" + frag)
            kinds.append("memory_write")
    if not parts:
        _audit_fragment({"decision": "skip", "user_chars": len(text)})
        return ""
    block_text = "\n".join(parts)
    if len(block_text) > _FRAG_BUDGET_CHARS:  # 上下文预算保护
        block_text = block_text[:_FRAG_BUDGET_CHARS] + "\n（片段过长已截断）"
    _audit_fragment({"decision": "inject", "kinds": kinds,
                     "inject_chars": len(block_text), "user_chars": len(text)})
    return block_text


def _install_prompt_hooks(module: Any) -> dict:
    """包装 CognitiveCore.build_system_prompt：末尾追加 P2-2/P2-3 片段。"""
    if not bool(getattr(config, "RUNTIME_PATCH_P2_PROMPT_ENABLED", True)):
        return {"installed": False, "reason": "config.RUNTIME_PATCH_P2_PROMPT_ENABLED=False（一键回退）"}
    core = getattr(module, "CognitiveCore", None)
    if core is None or not callable(getattr(core, "build_system_prompt", None)):
        return {"installed": False, "reason": "CognitiveCore.build_system_prompt 缺失"}
    if getattr(core, "_ire_p2_prompt_patched", False):
        return {"installed": True, "already": True,
                "patched": ["CognitiveCore.build_system_prompt"]}
    orig = core.build_system_prompt

    @functools.wraps(orig)
    def wrapper(self, user_text: str = "", *args, **kwargs):
        base = orig(self, user_text, *args, **kwargs)
        try:
            block = prompt_fragments_block(user_text)
        except Exception as exc:  # noqa: BLE001 —— 注入失败绝不影响主链路
            logger.debug("提示片段组装失败（已忽略）: %s", exc)
            return base
        if not block:
            return base
        try:
            return str(base) + "\n" + block
        except Exception:  # noqa: BLE001
            return base

    core.build_system_prompt = wrapper
    core._ire_p2_prompt_patched = True  # type: ignore[attr-defined]
    logger.info("P2-2/P2-3 提示装配外挂已挂载：CognitiveCore.build_system_prompt")
    return {"installed": True, "patched": ["CognitiveCore.build_system_prompt"],
            "fragment_dir": _fragment_dir()}


def on_v7_compat(module: Any) -> dict:
    """P1-5 看动验默认化 + 定位兜底链（包装 DesktopControlTool.run）。"""
    from .tools import vision_loop_ext
    return vision_loop_ext.install(module)


def on_risk_guard(module: Any) -> dict:
    """P3-B code_self_edit 安全层显式定级：运行时改写模块级 classify_risk
    （未命中策略时原样委托原函数，行为完全等价；A 类文件零字节改动）。"""
    from . import self_edit_policy
    return self_edit_policy.install_classify_hook(module)


def on_self_iteration(module: Any) -> dict:
    """[RSI-2026-10-18] RSI 三件套挂接：独立 WGH 对抗审计关口 + LoopGain 式
    收敛控制器 + 安全不变量独立测量（旁路，A 类源码零改动；默认保守：
    记录+判定为主，enforce 开关升级为拦截）。"""
    try:
        from .evolution import rsi_guard
        return rsi_guard.install(module)
    except Exception as exc:  # noqa: BLE001
        return {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}


_TARGETS = {
    "backend.llm": on_llm,
    "backend.tools.registry": on_registry,
    "backend.security.approval_gate": on_approval_gate,
    "backend.security.risk_guard": on_risk_guard,
    "backend.core.cognitive": on_cognitive,
    "backend.tools.v7_compat": on_v7_compat,
    "backend.evolution.self_iteration": on_self_iteration,
}


# ---------------------------------------------------------------------------
# 惰性后置导入钩子（PEP 451）
# ---------------------------------------------------------------------------
class _CallbackLoader:
    """包一层真实 loader：exec_module 完成后触发回调。"""

    def __init__(self, inner: Any, callback: Callable, label: str) -> None:
        self._inner = inner
        self._callback = callback
        self._label = label

    def create_module(self, spec):
        create = getattr(self._inner, "create_module", None)
        return create(spec) if callable(create) else None

    def exec_module(self, module) -> None:
        self._inner.exec_module(module)
        _safe_install(self._label, self._callback, module)

    def __getattr__(self, item):  # 透传其余 loader 接口
        return getattr(self._inner, item)


class _PostImportFinder:
    """前置委派型 finder：只为目标模块返回被包装的 spec。"""

    def __init__(self) -> None:
        self._pending = dict(_TARGETS)

    def invalidate_caches(self) -> None:  # 兼容 importlib 协议
        return None

    def find_spec(self, fullname: str, path=None, target=None):
        callback = self._pending.get(fullname)
        if callback is None:
            return None
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find_spec = getattr(finder, "find_spec", None)
            if not callable(find_spec):
                continue
            try:
                spec = find_spec(fullname, path, target)
            except Exception:  # noqa: BLE001
                spec = None
            if spec is None or getattr(spec, "loader", None) is None:
                continue
            self._pending.pop(fullname, None)
            spec.loader = _CallbackLoader(spec.loader, callback, fullname)
            return spec
        return None


def _patch_loaded() -> list:
    """对已经导入完成的目标模块补挂（幂等；install_all 重入时用）。"""
    done: list = []
    for name, callback in _TARGETS.items():
        mod = sys.modules.get(name)
        if mod is not None:
            _safe_install(name, callback, mod)
            done.append(name)
    return done


def install_all() -> dict:
    """P0 挂载总线入口（由 backend/__init__.py 调用）。"""
    if not bool(getattr(config, "RUNTIME_PATCH_ENABLED", True)):
        info = {"installed": False, "reason": "config.RUNTIME_PATCH_ENABLED=False（一键回退）"}
        _RESULTS["bus"] = info
        return info
    if not _FINDERS:
        finder = _PostImportFinder()
        sys.meta_path.insert(0, finder)
        _FINDERS.append(finder)
    hooked = _patch_loaded()
    _RESULTS["bus"] = {"installed": True, "targets": sorted(_TARGETS),
                       "already_loaded_patched": hooked,
                       "policy": {"runtime_policy.json": bool(policy_loader.policy("runtime_policy.json")),
                                  "desktop_policy_ext.json": bool(policy_loader.policy("desktop_policy_ext.json"))}}
    logger.info("P0 运行时挂载总线就绪：%s", _RESULTS["bus"])
    return _RESULTS["bus"]




def status() -> dict:
    from . import output_budget, completion_auditor, exec_forensics
    out: dict[str, Any] = {
        "bus": dict(_RESULTS.get("bus") or {}),
        "output_budget": output_budget.status(),
        "exec_forensics": {"enabled": exec_forensics.is_enabled(),
                           "log_file": exec_forensics.log_path()},
        "completion_auditor": completion_auditor.status(),
        "desktop_policy": policy_loader.status(),
        "results": {k: v for k, v in _RESULTS.items() if k != "bus"},
    }
    p1: dict[str, Any] = {}
    for label, mod_name, mod, func in (
        ("autopilot", "backend.security.audit_autopilot", None, "status"),
        ("auto_resume", "backend.core.auto_resume", None, "status"),
        ("retry_guard", "backend.core.retry_guard", None, "status"),
        ("vision_loop", "backend.tools.vision_loop_ext", None, "status"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            p1[label] = getattr(mod, func)()
        except Exception as exc:  # noqa: BLE001
            p1[label] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    out["p1"] = p1
    p2: dict[str, Any] = {}
    for label, mod_name in (
        ("longform_router", "backend.core.longform_router"),
        ("kpi_observer", "backend.core.kpi_observer"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            p2[label] = mod.status()
        except Exception as exc:  # noqa: BLE001
            p2[label] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    p2["prompt_fragments"] = {
        "enabled": bool(getattr(config, "RUNTIME_PATCH_P2_PROMPT_ENABLED", True)),
        "fragment_dir": _fragment_dir(),
        "memory_write_fragment": bool(_load_fragment("memory_write.md").strip()),
        "audit_log": str(getattr(config, "PROMPT_FRAGMENT_AUDIT_LOG", "")),
    }
    p2["file_tools"] = {
        "dir_context_inject": bool(getattr(config, "FILE_DIR_CONTEXT_INJECT_ENABLED", True)),
        "read_chunk_bytes": int(getattr(config, "FILE_READ_CHUNK_BYTES", 0) or 0),
    }
    out["p2"] = p2
    p3: dict[str, Any] = {}
    for label, mod_name in (
        ("write_guard", "backend.write_guard"),
        ("self_edit_policy", "backend.self_edit_policy"),
    ):
        try:
            mod = importlib.import_module(mod_name)
            p3[label] = mod.status()
        except Exception as exc:  # noqa: BLE001
            p3[label] = {"installed": False, "reason": f"{type(exc).__name__}: {exc}"}
    out["p3"] = p3
    # [RSI-2026-10-18] RSI 三件套状态
    try:
        from .evolution import rsi_guard
        out["rsi_guard"] = rsi_guard.status()
    except Exception as exc:  # noqa: BLE001
        out["rsi_guard"] = {"installed": False,
                            "reason": f"{type(exc).__name__}: {exc}"}
    # [RSI-P1-2026-10-18] AgentFactory 资产/档案状态
    try:
        from .evolution import agent_factory
        out["agent_factory"] = agent_factory.status()
    except Exception as exc:  # noqa: BLE001
        out["agent_factory"] = {"installed": False,
                                "reason": f"{type(exc).__name__}: {exc}"}
    return out
