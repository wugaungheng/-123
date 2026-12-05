# desktop_gui_parts/common.py —— P2-1 拆分产物：desktop_gui.py 模块级常量/工具函数与 EvolutionEngineV2
# 原样迁出，不改变业务逻辑；desktop_gui.py 与各 mixin 均从此导入。

# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 桌面版（高级意识舱 2.0）。

1:1 复刻旧版 v7.0 高级意识舱 GUI 布局与功能键：
  - 左侧：意识熵 S_c / 规律后验 / 互信息 / 复杂度 / β / 阶段 / 信任度条 / VRAM / 模型信息
  - 自我演化 v2：训练轮次、矛盾率、开始演、启动自主演、损失显示
  - AGI 好奇心引擎：好奇心级别滑块（联动温度等推理参数）
  - 右侧：对话+工具 / 演化监控 / 意识网可视化 / 自动化 四个标签页
  - 底部：发送 / 取消 按钮 + 状态栏（S_c / VRAM / T/P/Max）+ 垂直工具栏（发送 / 历史 / 编辑）
与旧版唯一差异：移除 LLM 引擎开关（V8 使用固定本地蒸馏模型，无需切换）。
"""

from __future__ import annotations

# P2-1 兼容桥：本文件迁自 desktop_gui.py 模块级区，__file__ 基准须保持原位置（工程根），
# 否则 PROJECT_ROOT / faulthandler 日志路径等会漂移到 desktop_gui_parts/ 下。
import os as _p2_os_bridge
__file__ = _p2_os_bridge.path.abspath(
    _p2_os_bridge.path.join(_p2_os_bridge.path.dirname(__file__), "..", "desktop_gui.py"))

import faulthandler
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, simpledialog, ttk

# 崩溃诊断：C 层崩溃（segfault）时把 Python 栈写入文件
# [V13 2026-11-14] 打开日志前必须确保 logs/ 存在：logs 属运行期产物、不入版本库，
# 沙箱验证镜像、全新部署环境、被清理过的旧目录都缺该目录，原先直接 open() 会在
# import 阶段抛 FileNotFoundError 使整个 GUI 包不可导入（RSI 沙箱 smoke 因此 100%
# 失败，代码级补丁全部被判 code_validation_failed）。此处补建目录即可自愈。
_LOGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
try:
    os.makedirs(_LOGS_DIR, exist_ok=True)
except OSError:  # 只读环境等极端情况：降级为不落盘，绝不阻断导入
    pass
faulthandler.enable(open(os.path.join(_LOGS_DIR, "faulthandler.log"), "w"))

# 关键：llama.cpp(LLVM OpenMP) 与 torch(Intel OpenMP) 同进程共存会触发
# OMP Error #15 导致推理时崩溃闪退；该变量是官方认可的绕过方式，必须在
# 任何 OpenMP 库加载前设置。
os.environ["KMP_DUPLICATE_LIB_OK"] = "TRUE"

# 文档双通道：与后端 document_read 工具（backend/tools/document_read.py）
# 支持的文本类扩展名保持一致；选中文档走文本注入，不送 VLM、不落盘 latest_image。
_DOC_UPLOAD_EXTS = (".pdf", ".txt", ".md", ".csv", ".json")

# PDF 页面图可见+识别：有文本 PDF 默认渲染前 2 页预览；扫描版整页渲染上限 6 页（防刷屏）
_PDF_RENDER_PREVIEW_PAGES = 2
_PDF_RENDER_SCAN_MAX = 6

# 允许直接运行脚本时正确导入 backend 包
# [FIX-20261028] PROJECT_ROOT 语义统一为工程根（与 backend/config.py 一致）：
# 旧实现 PROJECT_ROOT=本文件所在目录(desktop_gui_parts)，导致 _log_diag 及
# data/memory/logs/sandbox 等读路径漂移到 desktop_gui_parts\ 下形成日志双副本 &
# 读路径错位；现统一为工程根。GUI_PKG_DIR 保留 GUI 代码目录语义，供确实需要
# 定位 GUI 代码文件的场景使用（sys.path 同时挂载两处，兼容性不变）。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
GUI_PKG_DIR = Path(__file__).resolve().parent
if str(GUI_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(GUI_PKG_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
# [P2-DATA-20261024] 工程根（desktop_gui_parts 的父目录）：sandbox / logs /
# memory 等真实数据源均在工程根下，读数据一律以 ENGINE_ROOT 为基准。
# （FIX-20261028：ENGINE_ROOT 与 PROJECT_ROOT 现已同根，保留别名防旧引用挂接。）
ENGINE_ROOT = PROJECT_ROOT
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from backend import config  # noqa: E402
from backend import model_manager as _model_mgr  # noqa: E402
from backend.core.cognitive import CognitiveCore  # noqa: E402
from backend.core.entropy_calculator import calc_char_stats  # noqa: E402  # CORE_OVERHAUL：统一字符统计口径
from backend.llm import LocalLLM  # noqa: E402
from backend.tools import build_default_registry  # noqa: E402
from backend.api import create_app  # noqa: E402
from backend.api import server as _api_server  # noqa: E402  # 复用 /api/chat/stop 的共享取消事件
from backend.tools.mcp_client import auto_start_mcp_services  # noqa: E402

# 阶段3b（2026-09-29）：多话题元数据存储（话题 id/标题/创建时间/当前话题索引）。
# 导入失败时整体退化为单话题形态，不影响 GUI 启动。
try:
    from backend.core import topic_store as _topic_store  # noqa: E402
except Exception:  # noqa: BLE001
    _topic_store = None
# 任务2：v7 核心能力 —— 好奇心引擎 / 演化编排 / 怀疑引擎 / 自审升级
from backend.agents.agi_core import AGIUpgradeManager, AGISelfAudit, AuditSystem, CuriosityEngine  # noqa: E402
from backend.agents.subsystems import EvolutionOrchestrator  # noqa: E402
from backend.agents.suspicion import SuspicionEngine  # noqa: E402
# 任务3：v7 子代理系统完整克隆 —— 子代理管理器 / 通信总线 / 多智能体团队
from backend.agents.subagent_manager import SubAgentBus, SubAgentManager  # noqa: E402
# 任务5：v7 插件系统 —— PluginManager + 3 个默认插件（AutoTraining/DataPipeline/ConsciousnessMonitor）
from backend.plugins.plugin_manager import (  # noqa: E402
    AutoTrainingPlugin, ConsciousnessMonitorPlugin, DataPipelinePlugin, PluginManager)

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None

BG = "#f5f6f8"
FG = "#1f2937"
ACCENT = "#2563eb"
ACCENT_LIGHT = "#dbeafe"
GREEN = "#16a34a"
GREEN_LIGHT = "#dcfce7"
RED = "#ef4444"
RED_LIGHT = "#fee2e2"
GRAY = "#9ca3af"

# 自主演化/好奇心后台循环工具准入集合（弹窗根治 2026-09-09）：后台无聊天链路，
# 没有模型工具拦截，只允许无外部副作用的纯本地安全工具；open_url / browser_use /
# direct_browser / web_search / web_fetch / network_request / download / subagent /
# desktop_control / automation / gui_automation / mcp_call 等一律禁止执行。
# P5-STAGE1（2026-10-12）：准入集合外置 data/auto_evo_tools.json，本常量降级为
# 兜底默认值（JSON 缺失/损坏时启用，保证改造前行为不变）。
_AUTO_EVO_SAFE_TOOLS_FALLBACK = frozenset({
    "code_exec", "calculator", "file_read", "file_write", "search_files",
    "data_analysis", "system_info", "gpu_dynamic", "env_probe",
    "date_calculator", "consciousness_entropy", "sandbox_simulation",
    "embodied_entropy", "sc_analysis", "system_check", "data_pipeline",
    "verify_artifact", "knowledge_self_repair", "watchdog",
})


# P6_FIX（2026-10-12）：真正取消演化准入集合——allow_all=true 时后台演化可用
# 注册表全部 enabled 工具，不再受名单交集限制（安全兜底仅保留注释说明）。
_AUTO_EVO_ALLOW_ALL = False


def _load_auto_evo_tools() -> frozenset:
    """P5-STAGE1：读取 data/auto_evo_tools.json 作为演化准入集合唯一源。

    结构：{"version":1, "allow_high_risk":bool, "allow_all":bool,
           "tools":{"low":[...], "medium":[...], "high":[...]}}。
    low/medium 自动并入；high 仅在 allow_high_risk=true 且显式列出时并入。
    allow_all=true 时彻底放开：不再与名单取交集（仍保留注册表 enabled 过滤）。
    JSON 缺失/损坏/为空时回退内置兜底常量（默认值仅兜底）。
    """
    global _AUTO_EVO_ALLOW_ALL
    _AUTO_EVO_ALLOW_ALL = False
    try:
        _p = PROJECT_ROOT / "data" / "auto_evo_tools.json"
        if not _p.is_file():
            return _AUTO_EVO_SAFE_TOOLS_FALLBACK
        with open(_p, "r", encoding="utf-8") as _f:
            _cfg = json.load(_f)
        # P6_FIX：顶层 allow_all=true 表示后台演化放开名单限制。
        _AUTO_EVO_ALLOW_ALL = bool(_cfg.get("allow_all", False))
        if _AUTO_EVO_ALLOW_ALL:
            # 仍解析名单用于兼容日志/兜底，但调用方以 _AUTO_EVO_ALLOW_ALL 分支
            # 直接使用注册表全部 enabled 工具，不与此名单取交集。
            pass
        _names: list[str] = []
        for _lvl in ("low", "medium", "high"):
            _items = (_cfg.get("tools") or {}).get(_lvl) or []
            if _lvl == "high" and not bool(_cfg.get("allow_high_risk", False)):
                continue
            for _x in _items:
                if str(_x):
                    _names.append(str(_x))
        if not _names:
            return _AUTO_EVO_SAFE_TOOLS_FALLBACK
        return frozenset(_names)
    except Exception:  # noqa: BLE001 —— 外置配置失败绝不阻断 GUI 启动
        return _AUTO_EVO_SAFE_TOOLS_FALLBACK


def _load_capability_enabled_names() -> set:
    """P5-STAGE1：读取 data/capability_registry.json 中 enabled=True 的工具名。

    作为 dynamic_registry 持久化源的本地视图（GUI 进程不持有注册表实例，
    与 backend/api/server.py 读取同一份 JSON）。缺失/异常返回空集，
    由调用方回退为仅按准入集合过滤的旧行为。
    """
    try:
        _p = PROJECT_ROOT / "data" / "capability_registry.json"
        if not _p.is_file():
            return set()
        with open(_p, "r", encoding="utf-8") as _f:
            _cfg = json.load(_f)
        _names: set = set()
        for _name, _item in (_cfg.get("baseline") or {}).items():
            if bool(_item.get("enabled", True)) and str(_name):
                _names.add(str(_name))
        for _ext_name, _item in (_cfg.get("externals") or {}).items():
            if isinstance(_item, dict) and bool(_item.get("enabled", True)):
                _n = str(_item.get("name") or _ext_name)
                if _n:
                    _names.add(_n)
        return _names
    except Exception:  # noqa: BLE001
        return set()


_AUTO_EVO_SAFE_TOOLS = _load_auto_evo_tools()


# P1-4（2026-10-17）自驱总闸二次审计：只读优先 + 写操作准入集合 + 频率闸。
# 常规准入集合模式仍走原安全闸门；allow_all=true 放开名单时，本审计层兜底：
#   - 只读优先：写操作类工具必须命中 _AUTO_EVO_AUDIT_WRITE_TOOLS 准入集合；
#   - 未知工具（不在只读/写两份名单）一律拦截；
#   - 频率闸：同一工具两次调用间隔不得小于 _AUTO_EVO_TOOL_MIN_INTERVAL_S。
# 任何 deny 都会写入 memory/evolution/auto_evo_audit.jsonl 留痕。
_AUTO_EVO_AUDIT_READ_TOOLS = frozenset({
    "calculator", "file_read", "search_files", "data_analysis", "system_info",
    "gpu_dynamic", "env_probe", "date_calculator", "consciousness_entropy",
    "embodied_entropy", "sc_analysis", "system_check", "watchdog",
})
_AUTO_EVO_AUDIT_WRITE_TOOLS = frozenset({
    "code_exec", "file_write", "data_pipeline", "sandbox_simulation",
    "verify_artifact", "knowledge_self_repair",
})
# T3 分级细分（2026-10-17）：
#  - 沙箱工具：L1/L2 允许（code_exec 沙箱执行、data_analysis 分析等），
#    L0 只读级拒绝。其副作用由 RiskAssessor 批准门兜底，分级不绕过。
#  - 写盘工具：仅 L2 允许，且目标路径必须命中沙箱写盘准入集合
#    （is_sandbox_write_path 校验，拒绝系统路径与项目核心区）。
_AUTO_EVO_AUDIT_SANDBOX_TOOLS = frozenset({
    "code_exec", "data_analysis", "sandbox_simulation",
    "verify_artifact", "knowledge_self_repair",
})
_AUTO_EVO_AUDIT_PERSIST_TOOLS = frozenset({
    "file_write", "data_pipeline",
})
_AUTO_EVO_AUDIT_PATH = PROJECT_ROOT / "memory" / "evolution" / "auto_evo_audit.jsonl"
_AUTO_EVO_TOOL_MIN_INTERVAL_S = float(
    getattr(config, "AUTO_EVO_TOOL_MIN_INTERVAL_S", 60.0))
_AUTO_EVO_TOOL_LAST_TS: dict = {}


def _extract_target_paths(params: dict) -> list:
    """从任务参数中提取可能的写盘目标路径（递归找 path/file_path/output 等）。"""
    found = []
    _KEYS = ("path", "file_path", "output", "output_path", "target", "save_to",
             "dest", "destination", "dir", "directory", "filename")
    def _walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                kk = str(k).lower()
                if any(kk == x or kk.endswith("_" + x) or kk.endswith(x)
                       for x in _KEYS):
                    if isinstance(v, str) and v:
                        found.append(v)
                _walk(v)
        elif isinstance(node, (list, tuple)):
            for it in node:
                _walk(it)
    _walk(params)
    return found


def _auto_evo_audit_tool(tool_name: str, task_params: dict,
                         allow_all: bool, level: str = "") -> tuple[bool, str]:
    """P1-4/T3 审计层：返回 (是否放行, 原因)。deny 一律落审计日志留痕。

    level 为空时自动读总闸分级（backend.evolution.autonomy_gate.read_level）。
    分级规则：
      - L0：仅只读工具；沙箱工具与写盘工具拒绝。
      - L1：只读 + 沙箱工具放行；写盘工具拒绝。
      - L2：只读 + 沙箱工具 + 写盘工具（目标路径须命中沙箱写盘准入集合）。
      - 高危动作（删除/覆盖/系统级）不因分级自动放行，仍走批准门。
    """
    try:
        from backend.evolution.autonomy_gate import (
            LEVEL_L0, LEVEL_L1, LEVEL_L2, read_level, is_sandbox_write_path,
        )
    except Exception:  # noqa: BLE001
        LEVEL_L0, LEVEL_L1, LEVEL_L2, read_level, is_sandbox_write_path = (
            "L0", "L1", "L2", lambda: "L1", lambda _p: (True, "gate unavailable"))
    ok, why = True, "ok"
    try:
        _lvl = str(level or "").strip().upper() or read_level()
        _now = time.time()
        _last = _AUTO_EVO_TOOL_LAST_TS.get(tool_name, 0.0)
        if (_now - _last) < _AUTO_EVO_TOOL_MIN_INTERVAL_S:
            ok, why = False, (
                f"频率闸：{tool_name} 距上次调用不足 "
                f"{int(_AUTO_EVO_TOOL_MIN_INTERVAL_S)}s")
        elif tool_name in _AUTO_EVO_AUDIT_PERSIST_TOOLS:
            # 写盘工具：仅 L2 允许，且目标路径必须在沙箱准入集合内。
            if _lvl != LEVEL_L2:
                ok, why = False, f"level={_lvl} 拒绝写盘工具 {tool_name}（仅 L2 开放）"
            else:
                targets = _extract_target_paths(task_params or {})
                if not targets:
                    ok, why = False, f"写盘工具 {tool_name} 未提供目标路径，拒绝"
                else:
                    for _t in targets:
                        _p_ok, _p_why = is_sandbox_write_path(_t)
                        if not _p_ok:
                            ok, why = False, f"写盘路径拒绝: {_p_why}"
                            break
        elif tool_name in _AUTO_EVO_AUDIT_SANDBOX_TOOLS:
            # 沙箱工具：L1/L2 放行；L0 只读级拒绝。
            if _lvl not in (LEVEL_L1, LEVEL_L2):
                ok, why = False, f"level={_lvl} 拒绝沙箱工具 {tool_name}（仅 L0 只读）"
        elif tool_name in _AUTO_EVO_AUDIT_READ_TOOLS:
            # 只读工具：任意分级放行。
            pass
        else:
            ok, why = False, f"未知工具不在只读/沙箱/写盘准入集合：{tool_name}"
        if ok:
            _AUTO_EVO_TOOL_LAST_TS[tool_name] = _now
        _rec = {"ts": _now, "tool": tool_name,
                "params": str(task_params)[:120],
                "allow_all": bool(allow_all),
                "level": _lvl,
                "decision": ("allow" if ok else "deny"),
                "reason": why}
        try:
            _AUTO_EVO_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(_AUTO_EVO_AUDIT_PATH, "a", encoding="utf-8") as _f:
                _f.write(json.dumps(_rec, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        ok, why = False, f"audit exception: {type(task_params).__name__}"
    return ok, why


def _vram_mb() -> tuple[float, float] | None:
    """读取 nvidia-smi 当前显存使用/总量（MB）。失败返回 None。"""
    try:
        kwargs = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        _r = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=5, **kwargs,
        )
        # [FIX-ENC-20261118] 显式 utf-8 解码 + 判空，避免 cp936 解码崩溃
        out = (_r.stdout or "").strip()
        if not out:
            return None
        used, total = out.splitlines()[0].split(",")
        return float(used.strip()), float(total.strip())
    except Exception:
        return None


def _is_normalized_sc(sc) -> bool:
    """GUI S_c 口径守卫：仅接受 [0,1] 归一化感知熵合法值。

    用于拦截历史 bug —— 知识库/固化技能数（如 27）被顶替进 S_c 后
    数值远超 [0,1]。此处将非归一化、非有限、负值一律判为非法，
    主面板据此回退 backend/core/entropy.py 的归一化感知熵（sc_live 真源），
    杜绝任何计数冒充。
    """
    try:
        v = float(sc)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and 0.0 <= v <= 1.0


def _phase_of(sc: float) -> str:
    # 阶段映射仅对 [0,1] 归一化刻度有效：先 clamp，杜绝 nats/计数超界值误判阶段
    sc = max(0.0, min(1.0, float(sc)))
    if sc >= 0.5:
        return "Expansion"
    if sc >= 0.25:
        return "Solidification"
    return "Consolidation"


# ── 沙箱递归演化接入：模块级 helper（加载沙箱主脚本 + 报告字段映射）──
_SANDBOX_LOOP_PATH = os.path.join(
    str(ENGINE_ROOT), "sandbox", "recursive_evolution", "recursive_evolution_loop.py")


# ── WIE-AGI 接入（2026-10-16）：受 WIE_AGI_ENABLED 环境变量控制 ──
# WIE_AGI_ENABLED 非关闭值（未设置 / 1 / true / yes 等）时，演化监控区改为加载并
# 运行 sandbox/wie_agi/wie_agi_core.py（importlib + run_smoke），不再加载
# recursive_evolution_loop.py；WIE_AGI_ENABLED=0/false/off 时保持旧递归演化链路
# （降级开关）。Flask 后端 / WGH 控制台 / 防御 Tab / 意识熵可视化均不受影响。
_WIE_AGI_ENABLED = os.environ.get(
    "WIE_AGI_ENABLED", "1").strip().lower() not in ("0", "false", "off")
_WIE_AGI_CORE_PATH = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "wie_agi_core.py")
_WIE_AGI_REPORT_PATH = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "reports", "wie_agi_report.json")
# ── 自演化循环 WIE-AGI 接入与空闲降频（2026-10-16）──
# _WIE_AGI_SMOKE_EVERY_CYCLES：自演化循环（_run_auto_evo_loop）每 N 轮调用
# 一次 run_smoke 并落盘报告（模块级常量便于调整，后续如需环境变量覆盖可在此扩展）。
_WIE_AGI_SMOKE_EVERY_CYCLES = 5
# 空闲降频：无用户在线且无任务执行（_evolution_idle_ok() 为 True）时，
# 自演化轮间隔从 1s/轮升为 20s/轮，保留空转降频防刷屏语义。
# 提速（2026-10-17）：主动状态轮间隔 10s→1s（近似连续性自我递归迭代，
# 1s 呼吸 sleep 仅为避免 GUI 线程空转）；空闲状态 60s→20s（仍比主动慢
# 20 倍，防高频空转）。防御演练每 4 轮 / 技能聚合每 10 轮等轮数节流
# 语义与 delay 解耦，不受本改动影响。
_AUTO_EVO_ACTIVE_DELAY_S = 1.0
_AUTO_EVO_IDLE_DELAY_S = 20.0
# ── 自演化循环 WIE 规律蒸馏-验证接入（L2，2026-10-16）──
# _WIE_DISTILL_ENABLED：蒸馏-验证开关（环境变量 WIE_DISTILL_ENABLED 覆盖，
# 0/false/off 关闭；默认 1）。每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮与 WIE-AGI
# 冒烟同步执行一次 模拟→蒸馏→验证 三环（无样本时由 run_pipeline 自动生成
# 一份样本），结果摘要追加到演化监控 Tab；异常一律降级记日志，不阻断主链。
_WIE_DISTILL_ENABLED = os.environ.get(
    "WIE_DISTILL_ENABLED", "1").strip().lower() not in ("0", "false", "off")
_WIE_DISTILL_TRAIN_N = 6
_WIE_DISTILL_VAL_N = 2
_WIE_DISTILL_REPORT_DIR = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "reports", "distill")
_WIE_DISTILL_RULES_PATH = os.path.join(
    _WIE_DISTILL_REPORT_DIR, "distilled_rules.json")
_WIE_DISTILL_VALIDATION_PATH = os.path.join(
    _WIE_DISTILL_REPORT_DIR, "validation_report.json")
# ── 自演化循环 WIE 熵参考系对齐接入（L3，2026-10-16）──
# _WIE_ENTROPY_REF_ENABLED：熵参考系开关（环境变量 WIE_ENTROPY_REF_ENABLED
# 覆盖，0/false/off 关闭；默认 1）。每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮与
# WIE-AGI 冒烟同步执行一次：以 WIE 规律熵（谱熵基线/暗能量演化熵）为参考
# 基准，对齐 V8 归一化感知熵/意识熵，输出 entropy_reference.json +
# entropy_align_report.json，摘要（感知熵 vs 参考熵偏差/对齐分数）追加到
# 演化监控 Tab；异常一律降级记日志，不阻断主链。熵单位映射（bit↔意识熵
# 单位）为启发式定义、未物理锚定，标【本项目扩展】待验证。
_WIE_ENTROPY_REF_ENABLED = os.environ.get(
    "WIE_ENTROPY_REF_ENABLED", "1").strip().lower() not in ("0", "false", "off")
_WIE_ENTROPY_REF_DIR = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "entropy_ref")
_WIE_ENTROPY_REF_REPORT_DIR = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "reports", "entropy_ref")
_WIE_ENTROPY_REF_PATH = os.path.join(
    _WIE_ENTROPY_REF_REPORT_DIR, "entropy_reference.json")
_WIE_ENTROPY_ALIGN_PATH = os.path.join(
    _WIE_ENTROPY_REF_REPORT_DIR, "entropy_align_report.json")
# ── 自演化循环 WIE 涌现观测接入（L4，2026-10-16）──
# _WIE_EMERGENCE_ENABLED：涌现观测器开关（环境变量 WIE_EMERGENCE_ENABLED
# 覆盖，0/false/off 关闭；默认 1）。每 _WIE_AGI_SMOKE_EVERY_CYCLES 轮与
# WIE-AGI 冒烟同步执行一次：监测 V8 多通道信号（sc_live 感知熵/gui_diag
# 演化时间线/蒸馏规则/技能桥接）与 WIE 涌现带（L1 模拟器 in_emergence_band），
# 输出 emergence_observations.json + emergence_report.json，摘要（事件数/
# 最新事件类型）追加到演化监控 Tab；异常一律降级记日志，不阻断主链。
# 涌现检测为统计启发式，非物理涌现证明，标【本项目扩展】待验证。
_WIE_EMERGENCE_ENABLED = os.environ.get(
    "WIE_EMERGENCE_ENABLED", "1").strip().lower() not in ("0", "false", "off")
_WIE_EMERGENCE_DIR = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "emergence")
_WIE_EMERGENCE_REPORT_DIR = os.path.join(
    str(ENGINE_ROOT), "sandbox", "wie_agi", "reports", "emergence")
_WIE_EMERGENCE_REPORT_PATH = os.path.join(
    _WIE_EMERGENCE_REPORT_DIR, "emergence_report.json")


def _load_wie_agi_core():
    """按绝对路径加载 WIE-AGI 核心模块（importlib，临时插入 sandbox/wie_agi 到 sys.path）。

    wie_agi_core.py 与 config_wie_agi.py 同目录，加载期间临时把该目录插入
    sys.path 供兄弟模块解析，加载完成后立即复原（对齐 _load_sandbox_loop 风格）。
    """
    import importlib.util
    mod_path = _WIE_AGI_CORE_PATH
    wie_dir = os.path.dirname(mod_path)
    spec = importlib.util.spec_from_file_location("wie_agi_core_sandbox", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {mod_path} 加载 WIE-AGI 核心模块")
    added = False
    if wie_dir not in sys.path:
        sys.path.insert(0, wie_dir)
        added = True
    try:
        mod = importlib.util.module_from_spec(spec)
        # 必须注册 sys.modules：wie_agi_core.py 内部使用 @dataclass，
        # 装饰器需经 sys.modules[cls.__module__] 取类模块命名空间，不注册会报
        # AttributeError('NoneType' object has no attribute '__dict__')
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        if added:
            try:
                sys.path.remove(wie_dir)
            except ValueError:
                pass
    return mod


def _load_wie_agi_distill():
    """按绝对路径加载 WIE 规律蒸馏-验证入口（importlib，临时插入 distill 目录）。

    run_distill.py 内部 import uni_distiller / uni_validator（兄弟模块），
    加载期间临时把 sandbox/wie_agi/distill 插入 sys.path，完成后立即复原
    （对齐 _load_wie_agi_core 风格）。run_pipeline 在样本缺失时会自动调用
    L1 模拟器生成样本（uni_sample_generator），故无样本不阻塞蒸馏-验证。
    """
    import importlib.util
    mod_path = os.path.join(
        str(PROJECT_ROOT), "sandbox", "wie_agi", "distill", "run_distill.py")
    dist_dir = os.path.dirname(mod_path)
    spec = importlib.util.spec_from_file_location("wie_agi_distill_sandbox", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {mod_path} 加载 WIE 蒸馏-验证入口")
    added = False
    if dist_dir not in sys.path:
        sys.path.insert(0, dist_dir)
        added = True
    try:
        mod = importlib.util.module_from_spec(spec)
        # run_distill.py 顶层 import uni_distiller / uni_validator，
        # 注册 sys.modules 保证兄弟模块解析与 __module__ 归属一致。
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        if added:
            try:
                sys.path.remove(dist_dir)
            except ValueError:
                pass
    return mod


def _load_wie_agi_entropy_ref():
    """按绝对路径加载 WIE 熵参考系入口（importlib，临时插入 entropy_ref 目录）。

    run_entropy_ref.py 内部 import uni_entropy_reference / uni_entropy_align /
    uni_sample_generator（兄弟模块），加载期间临时把 sandbox/wie_agi/entropy_ref
    与 sandbox/wie_agi 插入 sys.path，完成后立即复原（对齐 _load_wie_agi_distill
    风格）。run_pipeline 在参考系缺失且无样本时自动调用 L1 模拟器生成样本，
    故无样本不阻塞对齐。
    """
    import importlib.util
    mod_path = os.path.join(_WIE_ENTROPY_REF_DIR, "run_entropy_ref.py")
    ent_dir = os.path.dirname(mod_path)
    spec = importlib.util.spec_from_file_location("wie_agi_entropy_ref_sandbox", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {mod_path} 加载 WIE 熵参考系入口")
    added = []
    for _p in (ent_dir, os.path.dirname(ent_dir)):
        if _p not in sys.path:
            sys.path.insert(0, _p)
            added.append(_p)
    try:
        mod = importlib.util.module_from_spec(spec)
        # run_entropy_ref.py 顶层 import uni_entropy_reference / uni_entropy_align，
        # 注册 sys.modules 保证兄弟模块解析与 __module__ 归属一致。
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        for _p in added:
            try:
                sys.path.remove(_p)
            except ValueError:
                pass
    return mod


def _load_wie_agi_emergence():
    """按绝对路径加载 WIE 涌现观测器入口（importlib，临时插入 emergence 目录）。

    run_emergence.py 内部 import uni_emergence_observer / uni_emergence_report
    （兄弟模块），加载期间临时把 sandbox/wie_agi/emergence 插入 sys.path，
    完成后立即复原（对齐 _load_wie_agi_entropy_ref 风格）。run_pipeline
    在数据源缺失时自动降级返回 ok=False，不阻断演化主链。
    """
    import importlib.util
    mod_path = os.path.join(_WIE_EMERGENCE_DIR, "run_emergence.py")
    emg_dir = os.path.dirname(mod_path)
    spec = importlib.util.spec_from_file_location(
        "wie_agi_emergence_sandbox", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {mod_path} 加载 WIE 涌现观测器入口")
    added = []
    for _p in (emg_dir, os.path.dirname(emg_dir)):
        if _p not in sys.path:
            sys.path.insert(0, _p)
            added.append(_p)
    try:
        mod = importlib.util.module_from_spec(spec)
        # run_emergence.py 顶层 import uni_emergence_observer /
        # uni_emergence_report，注册 sys.modules 保证兄弟模块解析一致。
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
    finally:
        for _p in added:
            try:
                sys.path.remove(_p)
            except ValueError:
                pass
    return mod


# ─────────────────────────────────────────────────────────────
# P0-3（2026-10-16）：WIE 冒烟 indeterminate 收敛策略
# 对齐 self_iteration DIVERGE_STREAK_LIMIT 模式：连续 N 次 indeterminate 视为
# 不收敛 → 降级 fail 并落日志，使冒烟结果可判读、异常模块及时暴露。
_WIE_INDET_STREAK_LIMIT = 3            # 连续 indeterminate 次数阈值（对齐 DIVERGE_STREAK_LIMIT 模式）
_WIE_INDET_STREAK: dict = {}           # capability key → 当前连续 indeterminate 次数
# 每个 WIE 子模块可重试次数与收敛判据（key 缺省时用 _WIE_INDET_STREAK_LIMIT）
_WIE_CAP_RETRY_LIMITS: dict = {
    "C-1": 3, "C-2": 3, "C-3": 3, "C-4": 3,
    "C-5": 3, "C-6": 3, "C-7": 3, "C-8": 3,
}


def _apply_wie_indeterminate_policy(raw_report: dict) -> dict:
    """P0-3：对 WIE 冒烟报告应用 indeterminate 收敛策略（就地修改 capabilities）。

    对每个能力模块维护"连续 indeterminate"计数：
      - status == indeterminate → 计数 +1；达到该模块重试上限 → 就地降级为
        fail，note 追加降级原因并落 gui_diag.log；
      - status == pass/fail（确定结果）→ 视为收敛，重置该模块计数。
    返回处理后的报告（与 _write_wie_agi_report / _map_wie_agi_report 共用，
    保证落盘与 GUI 展示口径一致）。
    """
    try:
        caps = raw_report.get("capabilities", {}) or {}
        for _k, _c in caps.items():
            _st = str(_c.get("status", "--"))
            _limit = int(_WIE_CAP_RETRY_LIMITS.get(_k, _WIE_INDET_STREAK_LIMIT))
            if _st == "indeterminate":
                _WIE_INDET_STREAK[_k] = _WIE_INDET_STREAK.get(_k, 0) + 1
                if _WIE_INDET_STREAK[_k] >= _limit:
                    _c["status"] = "fail"
                    _old_note = str(_c.get("note", ""))
                    _c["note"] = (f"[P0-3] 连续{_limit}次indeterminate→降级fail"
                                  + (f"；原note: {_old_note}" if _old_note else ""))
                    _log_gui_diag(
                        f"[P0-3] WIE 冒烟能力 {_k} 连续 {_WIE_INDET_STREAK[_k]} 次"
                        f" indeterminate 未收敛，降级为 fail（重试上限={_limit}）")
            else:
                # 收敛判据：出现确定结果（pass/fail）即视为收敛，重置计数
                if _WIE_INDET_STREAK.pop(_k, None) is not None:
                    _log_gui_diag(
                        f"[P0-3] WIE 冒烟能力 {_k} 收敛（status={_st}），重置 indeterminate 计数")
    except Exception as exc:  # noqa: BLE001 —— 策略异常不阻断冒烟主流程
        _log_gui_diag(f"[P0-3] indeterminate 收敛策略执行异常(降级): {exc!r}")
    return raw_report


# ─────────────────────────────────────────────────────────────
# P0-4（2026-10-16）：能力矩阵动态读取 + 未接线/待验证占位
# 能力清单顺序优先从 wie_agi_core.AGI_CAPABILITIES 动态读取（不再硬编码
# C-1..C-5）；未接线能力（config_wie_agi.CAPABILITY_INDETERMINATE_REASONS
# 声明的待验证项，如 C-5/C-6）显示"未接线/待验证"占位，并从"已启用能力"
# 计数中移出，使能力矩阵与真实实现一致。
_WIE_CAP_ORDER_CACHE: list = []
_WIE_UNWIRED_CACHE: set = None


def _get_wie_capability_order(fallback_keys: list) -> list:
    """P0-4：动态读取能力清单顺序（优先 wie_agi_core.AGI_CAPABILITIES）。

    读取失败或清单为空时回退到报告 capabilities 键（保持向后兼容）。
    """
    global _WIE_CAP_ORDER_CACHE
    if _WIE_CAP_ORDER_CACHE:
        return _WIE_CAP_ORDER_CACHE
    order: list = []
    try:
        _mod = _load_wie_agi_core()
        _caps_def = getattr(_mod, "AGI_CAPABILITIES", None)
        if isinstance(_caps_def, dict):
            order = [str(_k) for _k in _caps_def.keys()]
        elif isinstance(_caps_def, (list, tuple)):
            # 元素可能是 dict（含 id/name/check）或裸字符串，统一取 id
            for _item in _caps_def:
                if isinstance(_item, dict):
                    _kid = _item.get("id")
                    if _kid:
                        order.append(str(_kid))
                elif isinstance(_item, str):
                    order.append(_item)
    except Exception:  # noqa: BLE001 —— 动态读取失败回退 fallback
        order = []
    if not order:
        order = list(fallback_keys)
    _WIE_CAP_ORDER_CACHE = order
    return order


def _get_wie_unwired_capabilities() -> set:
    """P0-4：未接线/待验证能力集合（读 config_wie_agi.CAPABILITY_INDETERMINATE_REASONS）。"""
    global _WIE_UNWIRED_CACHE
    if _WIE_UNWIRED_CACHE is not None:
        return _WIE_UNWIRED_CACHE
    unwired: set = set()
    try:
        import importlib.util
        _cfg_p = PROJECT_ROOT / "sandbox" / "wie_agi" / "config_wie_agi.py"
        _spec = importlib.util.spec_from_file_location(
            "wie_config_unwired", str(_cfg_p))
        _cfg_m = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_cfg_m)
        _reasons = getattr(_cfg_m, "CAPABILITY_INDETERMINATE_REASONS", {}) or {}
        unwired = {str(_k) for _k in _reasons.keys()}
    except Exception:  # noqa: BLE001 —— 读取失败视为无未接线项
        unwired = set()
    _WIE_UNWIRED_CACHE = unwired
    return unwired


def _map_wie_agi_report(r: dict) -> dict:
    """WIE-AGI 冒烟报告 → GUI「论文循环演化」期望字段映射。

    对齐 _map_sandbox_report 语义红线：技能/条目计数只作统计展示，S_c 恒 0.0
    （主面板回退 backend/core/entropy.py 归一化感知熵真源）。能力矩阵三态
    摘要（pass/indeterminate/fail）放入 _wie_agi 附加键供演化监控 Tab 可视化。
    """
    caps = r.get("capabilities", {}) or {}
    statuses = [c.get("status", "--") for c in caps.values()]
    pass_n = sum(1 for s in statuses if s == "pass")
    indet_n = sum(1 for s in statuses if s == "indeterminate")
    fail_n = sum(1 for s in statuses if s == "fail")
    traj = r.get("trajectory", {}) or {}
    try:
        steps = int(traj.get("steps", 0) or 0)
    except (TypeError, ValueError):
        steps = 0
    try:
        mean_err = float(r.get("sequence_task", {}).get("mean_error", 0.0) or 0.0)
    except (TypeError, ValueError):
        mean_err = 0.0
    stage = f"WIE-AGI 冒烟完成 pass={pass_n} indeterminate={indet_n} fail={fail_n}"
    return {
        "cycle_at": steps,
        "fetched": 0,
        "added": 0,
        "kb_size": len(caps),
        "skills_count": len(caps),
        "epochs_run": 1,
        "avg_loss": round(mean_err, 4),
        "avg_sc": 0.0,
        "last": {
            "loss": round(mean_err, 4),
            "S_c": 0.0,
            "posterior_entropy": 0.0,
            "mutual_info": 0.0,
            "complexity": 0.0,
            "stage": stage,
        },
        "_wie_agi": {
            "agent": str(r.get("agent", "--")),
            "steps": steps,
            "mean_error": round(mean_err, 4),
            "pass": pass_n,
            "indeterminate": indet_n,
            "fail": fail_n,
            "capabilities": caps,
        },
    }


def _log_gui_diag(text: str) -> None:
    """复用 MainGUI._log_diag 既有通道 logs\\gui_diag.log（不依赖实例）。

    run_paper_cycles 所在 EvolutionEngineV2 无 _log_diag 方法，故以模块级
    函数对齐同一切口，保证 GUI 主流程日志与诊断日志归属同一通道。
    """
    try:
        with open(os.path.join(PROJECT_ROOT, "logs", "gui_diag.log"), "a",
                  encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {text}\n")
    except Exception:  # noqa: BLE001
        pass


def _write_wie_agi_report(raw_report: dict) -> None:
    """将 WIE-AGI 冒烟结果按 wie_agi_core.main() 既有报告格式落盘。

    与 wie_agi_core.py main() 写报告逻辑保持一致：json.dump(indent=2,
    ensure_ascii=False, default=str)，原样保存 run_smoke() 返回结构
    （agent / R_star / sequence_task / self_model_task / three_channel /
    capabilities 三态矩阵 / trajectory / epistemic_boundary）。
    写入失败仅记 gui_diag.log 降级，绝不阻断演化主流程。
    """
    # P0-3（2026-10-16）：落盘前先应用 indeterminate 收敛策略（就地降级
    # 连续不收敛能力为 fail），保证落盘报告与 GUI 展示口径一致。
    raw_report = _apply_wie_indeterminate_policy(raw_report)
    try:
        os.makedirs(os.path.dirname(_WIE_AGI_REPORT_PATH), exist_ok=True)
        with open(_WIE_AGI_REPORT_PATH, "w", encoding="utf-8") as f:
            json.dump(raw_report, f, indent=2, ensure_ascii=False, default=str)
        _log_gui_diag(f"WIE-AGI 冒烟报告已写入: {_WIE_AGI_REPORT_PATH}")
    except Exception as exc:  # noqa: BLE001 —— 报告落盘失败降级：仅记日志
        _log_gui_diag(f"WIE-AGI 冒烟报告写入失败(降级): {exc!r}")


def _load_sandbox_loop():
    """按绝对路径加载沙箱递归演化主模块（importlib，避免 sys.path 长期污染）。

    沙箱兄弟模块（multi_source_fetcher / self_evolver / skill_extractor /
    skill_persister）依赖沙箱目录在 sys.path 中解析，故加载期间临时插入、
    加载完成后立即复原。
    """
    import importlib.util
    mod_path = _SANDBOX_LOOP_PATH
    sandbox_dir = os.path.dirname(mod_path)
    spec = importlib.util.spec_from_file_location(
        "recursive_evolution_loop_sandbox", mod_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法从 {mod_path} 加载沙箱演化模块")
    added = False
    if sandbox_dir not in sys.path:
        sys.path.insert(0, sandbox_dir)
        added = True
    try:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if added:
            try:
                sys.path.remove(sandbox_dir)
            except ValueError:
                pass
    return mod


def _map_sandbox_report(r: dict) -> dict:
    """沙箱报告 → GUI「论文循环演化」期望字段映射。

    语义映射（修复：技能/论文计数一律不得冒充 S_c）：
        kb_size      ← 沙箱已固化技能数 skills_count（仅统计展示）
        added        ← 本轮固化技能数（仅统计展示）
        skills_count ← 沙箱固化技能总数（独立统计字段，供"固化技能=N 条"展示）
        avg_loss     ← 平均置信度（非损失，界面按置信度语义展示）
        avg_sc       ← 恒 0.0：沙箱递归闭环不产真实感知熵，禁止再以 skills_count 顶替
        last.S_c     ← 恒 0.0：主面板据此回退 backend/core/entropy.py 归一化感知熵（真源）
        last.stage   ← 当前阶段名（沙箱如实生成"迭代#N 固化M条"）
    输出的映射报告保证 kb_size/added/skills_count/avg_loss/avg_sc/last.stage
    键齐全，供 _on_paper_cycle_progress / _on_paper_evolve_done 直接消费不报错。
    """
    ac = r.get("avg_confidence")
    try:
        avg_loss = round(float(ac), 3) if ac is not None else 0.0
    except (TypeError, ValueError):
        avg_loss = 0.0
    try:
        skills_count = int(r.get("skills_count", 0) or 0)
    except (TypeError, ValueError):
        skills_count = 0
    return {
        "cycle_at": r.get("iteration", 0),
        "fetched": r.get("fetched", 0),
        "added": r.get("added", 0),
        "kb_size": skills_count,
        "skills_count": skills_count,
        "epochs_run": 1,
        "avg_loss": avg_loss,
        "avg_sc": 0.0,
        "last": {
            "loss": avg_loss,
            "S_c": 0.0,
            "posterior_entropy": 0.0,
            "mutual_info": 0.0,
            "complexity": 0.0,
            "stage": str(r.get("stage")) if r.get("stage") else "--",
        },
    }


class EvolutionEngineV2:
    """自我演化 v2（桥接真实武光理论演化引擎）。

    内部使用 backend/evolution/bridge.EvolutionBridge：
    基于 Gibbs 后验 + 互信息 + 复杂度泛函计算 S_c，
    驱动信息场动力学 / 规律库演化 / 波函数坍缩，模型为意识感知模型。
    保留原 GUI 接口：run_epochs(epochs, contradiction_rate, progress_cb, stop_flag)。
    """

    def __init__(self, skills_dir: Path):
        self.skills_dir = skills_dir
        self.loss_history: list[float] = []
        self.running = False
        self._stop_flag = False
        self._bridge = None
        self.last_metrics: dict = {}
        try:
            from backend.evolution.bridge import EvolutionBridge
            self._bridge = EvolutionBridge()
        except Exception as exc:  # noqa: BLE001
            self._bridge_error = str(exc)
        else:
            self._bridge_error = ""

    def list_skills(self) -> list[dict]:
        """读取技能库列表（只读，供意识网可视化展示）。"""
        result = []
        if not self.skills_dir.exists():
            return result
        for p in sorted(self.skills_dir.glob("*.json")):
            try:
                result.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
        return result

    def run_epochs(self, epochs: int, contradiction_rate: float,
                   progress_cb=None, stop_flag=None) -> list[float]:
        """连续演化 epochs 轮，返回每轮损失列表。"""
        self.running = True
        self.loss_history = []
        results: list[float] = []
        if self._bridge is None:
            self.running = False
            return results
        try:
            logs = self._bridge.run_epochs(
                epochs, contradiction_rate,
                progress_cb=lambda i, log: self._on_bridge_progress(
                    i, log, progress_cb, stop_flag))
            for log in logs:
                self.loss_history.append(float(log.get("loss", 0.0)))
                results.append(float(log.get("loss", 0.0)))
            if logs:
                last = logs[-1]
                self.last_metrics = {
                    "S_c": float(last.get("S_c", 0.0)),
                    "H": float(last.get("posterior_entropy", 0.0)),
                    "I": float(last.get("mutual_info", 0.0)),
                    "C": float(last.get("complexity", 0.0)),
                    "beta": float(last.get("beta", 0.0)),
                    "gamma": float(last.get("gamma", 0.0)),
                    "stage": str(last.get("stage", "")),
                }
        except Exception:  # noqa: BLE001
            self.running = False
            return results
        self.running = False
        return results

    def _on_bridge_progress(self, i, log, progress_cb, stop_flag):
        if stop_flag is not None and stop_flag():
            return
        loss = float(log.get("loss", 0.0))
        self.last_metrics = {
            "S_c": float(log.get("S_c", 0.0)),
            "H": float(log.get("posterior_entropy", 0.0)),
            "I": float(log.get("mutual_info", 0.0)),
            "C": float(log.get("complexity", 0.0)),
            "beta": float(log.get("beta", 0.0)),
            "gamma": float(log.get("gamma", 0.0)),
            "stage": str(log.get("stage", "")),
        }
        if progress_cb:
            progress_cb(i, loss)

    def run_paper_cycles(self, cycles: int, epochs_per_cycle: int,
                         progress_cb=None, stop_flag=None) -> list[dict]:
        """论文驱动的自我循环演化：爬取 arXiv → 知识入库 → 演化迭代。

        与 run_epochs 共用底层意识感知模型，区别在于训练数据来自真实论文
        知识（PaperEnvGenerator），而非随机环境，实现持续自我学习。

        WIE-AGI 接入（2026-10-16）：WIE_AGI_ENABLED 非关闭值时改加载并运行
        sandbox/wie_agi/wie_agi_core.py（importlib + run_smoke 等价循环入口），
        不再加载 recursive_evolution_loop.py；WIE_AGI_ENABLED=0/false/off 时
        保持原旧递归演化链路（降级开关）。
        """
        self.running = True
        try:
            if _WIE_AGI_ENABLED:
                # ── 新链路：WIE-AGI 单独运行（importlib + run_smoke）──
                loop = _load_wie_agi_core()
                reports_holder: list[dict] = []

                def _paper_cb(raw: dict):
                    mapped = _map_wie_agi_report(raw)
                    reports_holder.append(mapped)
                    if progress_cb:
                        progress_cb(mapped)

                raw_report = loop.run_smoke()
                if raw_report:
                    # 冒烟结果按 wie_agi_core.main() 既有格式落盘，供演化监控
                    # Tab 的 _refresh_wie_agi_status 轮询展示最新结果；
                    # 写入失败降级仅记日志，不阻断演化主流程。
                    _write_wie_agi_report(raw_report)
                    _paper_cb(raw_report)
                reports = reports_holder
                if reports:
                    last = reports[-1]["last"]
                    self.last_metrics = {
                        "S_c": float(last.get("S_c", 0.0)),
                        "H": float(last.get("posterior_entropy", 0.0)),
                        "I": float(last.get("mutual_info", 0.0)),
                        "C": float(last.get("complexity", 0.0)),
                        "stage": str(last.get("stage", "")),
                    }
                return reports

            # ── 旧链路：沙箱递归演化（降级开关，WIE_AGI_ENABLED=0 时保持原样）──
            loop = _load_sandbox_loop()
            reports_holder: list[dict] = []

            def _paper_cb(raw: dict):
                mapped = _map_sandbox_report(raw)
                reports_holder.append(mapped)
                if progress_cb:
                    progress_cb(mapped)

            raw_reports = loop.run_continuous(
                cycles=cycles, stop_flag=stop_flag, progress_cb=_paper_cb)
            reports = reports_holder or [
                _map_sandbox_report(r) for r in (raw_reports or [])]
            if reports:
                last = reports[-1]["last"]
                self.last_metrics = {
                    "S_c": float(last.get("S_c", 0.0)),
                    "H": float(last.get("posterior_entropy", 0.0)),
                    "I": float(last.get("mutual_info", 0.0)),
                    "C": float(last.get("complexity", 0.0)),
                    "stage": str(last.get("stage", "")),
                }
            return reports
        finally:
            self.running = False




__all__ = ['faulthandler', 'json', 'math', 'os', 'random', 'subprocess', 'sys', 'threading', 'time', 'tk', 'Path', 'filedialog', 'messagebox', 'scrolledtext', 'simpledialog', 'ttk', '_DOC_UPLOAD_EXTS', '_PDF_RENDER_PREVIEW_PAGES', '_PDF_RENDER_SCAN_MAX', 'PROJECT_ROOT', 'ENGINE_ROOT', 'config', '_model_mgr', 'CognitiveCore', 'calc_char_stats', 'LocalLLM', 'build_default_registry', 'create_app', '_api_server', 'auto_start_mcp_services', 'AGIUpgradeManager', 'AGISelfAudit', 'AuditSystem', 'CuriosityEngine', 'EvolutionOrchestrator', 'SuspicionEngine', 'SubAgentBus', 'SubAgentManager', 'AutoTrainingPlugin', 'ConsciousnessMonitorPlugin', 'DataPipelinePlugin', 'PluginManager', 'BG', 'FG', 'ACCENT', 'ACCENT_LIGHT', 'GREEN', 'GREEN_LIGHT', 'RED', 'RED_LIGHT', 'GRAY', '_AUTO_EVO_SAFE_TOOLS_FALLBACK', '_AUTO_EVO_ALLOW_ALL', '_load_auto_evo_tools', '_load_capability_enabled_names', '_AUTO_EVO_SAFE_TOOLS', '_AUTO_EVO_AUDIT_READ_TOOLS', '_AUTO_EVO_AUDIT_WRITE_TOOLS', '_AUTO_EVO_AUDIT_PATH', '_AUTO_EVO_TOOL_MIN_INTERVAL_S', '_AUTO_EVO_TOOL_LAST_TS', '_auto_evo_audit_tool', '_vram_mb', '_is_normalized_sc', '_phase_of', '_SANDBOX_LOOP_PATH', '_WIE_AGI_ENABLED', '_WIE_AGI_CORE_PATH', '_WIE_AGI_REPORT_PATH', '_WIE_AGI_SMOKE_EVERY_CYCLES', '_AUTO_EVO_ACTIVE_DELAY_S', '_AUTO_EVO_IDLE_DELAY_S', '_WIE_DISTILL_ENABLED', '_WIE_DISTILL_TRAIN_N', '_WIE_DISTILL_VAL_N', '_WIE_DISTILL_REPORT_DIR', '_WIE_DISTILL_RULES_PATH', '_WIE_DISTILL_VALIDATION_PATH', '_WIE_ENTROPY_REF_ENABLED', '_WIE_ENTROPY_REF_DIR', '_WIE_ENTROPY_REF_REPORT_DIR', '_WIE_ENTROPY_REF_PATH', '_WIE_ENTROPY_ALIGN_PATH', '_WIE_EMERGENCE_ENABLED', '_WIE_EMERGENCE_DIR', '_WIE_EMERGENCE_REPORT_DIR', '_WIE_EMERGENCE_REPORT_PATH', '_load_wie_agi_core', '_load_wie_agi_distill', '_load_wie_agi_entropy_ref', '_load_wie_agi_emergence', '_WIE_INDET_STREAK_LIMIT', '_WIE_INDET_STREAK', '_WIE_CAP_RETRY_LIMITS', '_apply_wie_indeterminate_policy', '_WIE_CAP_ORDER_CACHE', '_WIE_UNWIRED_CACHE', '_get_wie_capability_order', '_get_wie_unwired_capabilities', '_map_wie_agi_report', '_log_gui_diag', '_write_wie_agi_report', '_load_sandbox_loop', '_map_sandbox_report', 'EvolutionEngineV2', '_topic_store']
