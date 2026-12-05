# -*- coding: utf-8 -*-
"""自主演化循环 · 技能库复用桥（IRE-AGI V8 旁路模块，2026-10-02）

────────────────────────────────────────────────────────────────────
【问题】（对应 10-02 文本日志尾部十余条"不会调用技能库技能"）
    自主演化循环 desktop_gui._run_auto_evo_loop 的链路为：
        第1步 加载技能库(仅统计条数) → 第2步 生成任务 → 第3步 直接按任务预设
        工具执行 → 第4步 反思 → 第5步 技能提炼落盘 → 第6步 读 S_c
    第 2→3 步之间**没有任何技能召回/复用环节**——技能库只在第 1 步被"数了数
    有多少个"，第 5 步往里面写，却从不被读出来用，形成"只提炼、不使用"的
    单向闭环。

    经核查 logs/security 与 approval_gate 记录：10-01 / 10-02 批准门
    （免疫层 preflight / approval_gate）**零拦截记录**，本问题与批准门无关。

【修复】不修改任何 A 类文件（desktop_gui.py / cognitive.py / registry.py
    零字节改动），改为在 ToolRegistry.call 外挂一层旁路钩子：
      · 仅当调用栈中出现 _run_auto_evo_loop 时才介入（等价"自主演化上下文"
        标记，无需改动 GUI 代码即可精确圈定作用域）；
      · 从该栈帧读取当轮任务文本 task_desc / domain，调用
        backend.core.skill_matcher.match_skills 做确定性召回；
      · 命中：追加 GUI 演化日志「[第2.5步] 技能复用: ...」并写审计行；
        若命中技能自带可执行 action 且其工具在自主演化允许清单内，则把该
        action 一并登记进审计（供后续调度复用），但**不改写当轮执行**——
        避免技能 args_schema 与当轮参数不对口导致工具调用失败；
      · 未命中：追加「[第2.5步] 技能库无对口技能，回退直调 <tool>」；
      · 任何异常一律吞掉并回退原生行为，绝不阻断演化主链。

【回滚】总开关 config.RUNTIME_PATCH_ENABLED=False；
        或 data/auto_evo_skill_bridge.json -> {"enabled": false}（热生效，
        无需重启）。
────────────────────────────────────────────────────────────────────
"""

from __future__ import annotations

import functools
import json
import logging
import os
import sys
import threading
import time
from typing import Any, List, Optional

# ── [V8-VARIANT e29907955_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29907955_probe_60
    import time as _v8_time_e29907955_probe_60
    _V8_T0_e29907955_probe_60 = _v8_time_e29907955_probe_60.monotonic()
    _V8_BUDGET_e29907955_probe_60 = 60.0

    def _v8_report_e29907955_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29907955_probe_60.monotonic() - _V8_T0_e29907955_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29907955_probe_60) and _used > _V8_BUDGET_e29907955_probe_60
        print("[V8-VARIANT e29907955_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29907955_probe_60, _over), flush=True)

    _v8_atexit_e29907955_probe_60.register(_v8_report_e29907955_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["is_enabled", "try_skill_reuse", "install_registry_hook", "status"]

logger = logging.getLogger("ire_agi.evolution.skill_bridge")


class _SkillView:
    """把技能 JSON dict 适配为 skill_matcher 需要的属性对象。

    注意：backend.core.skill_matcher 只走 getattr(sk, 'name'/'description'/'prompt')，
    直接传 dict 会导致技能侧 token 全空、召回恒为 0（2026-10-02 实测踩坑）。
    """

    __slots__ = ("name", "description", "prompt", "action", "raw")

    def __init__(self, d: dict):
        self.raw = d
        self.name = str(d.get("name") or "")
        self.description = str(d.get("description") or "")
        self.prompt = str(d.get("prompt") or "")
        self.action = d.get("action")

    def get(self, k, default=None):
        return self.raw.get(k, default)

    def __getitem__(self, k):
        return self.raw[k]


_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_POLICY_FILE = os.path.join(_PROJECT_ROOT, "data", "auto_evo_skill_bridge.json")
_AUDIT_FILE = os.path.join(_PROJECT_ROOT, "logs", "auto_evo_skill_bridge.jsonl")

# 目标栈帧函数名（自主演化循环主函数）
_LOOP_FUNC = "_run_auto_evo_loop"
_MAX_FRAME_DEPTH = 48
_MIN_SCORE = 0.25
_TOP_K = 3

_SKILL_CACHE: dict = {"ts": 0.0, "dir_mtime": 0.0, "skills": []}
_SKILL_CACHE_TTL = 30.0
_LOCK = threading.Lock()

# 自主演化后台循环工具允许清单（镜像 desktop_gui._AUTO_EVO_SAFE_TOOLS，只读用途：
# 判断命中技能的绑定工具是否可在后台安全复用；不参与任何执行决策）
# P5-STAGE1（2026-10-12）：允许清单外置 data/auto_evo_tools.json，本常量降级为
# 兜底默认值（JSON 缺失/损坏时启用，与 desktop_gui 保持一致）。
_SAFE_TOOLS_FALLBACK = frozenset({
    "code_exec", "calculator", "file_read", "file_write", "search_files",
    "data_analysis", "system_info", "gpu_dynamic", "env_probe",
    "date_calculator", "consciousness_entropy", "sandbox_simulation",
    "embodied_entropy", "sc_analysis", "system_check", "data_pipeline",
    "verify_artifact", "knowledge_self_repair", "watchdog",
})


# P6_FIX（2026-10-12）：真正取消演化允许清单——allow_all=true 时技能命中判断
# 不再受 _SAFE_TOOLS 限制（动作工具可复用；风险由注释兜底说明）。
_SAFE_ALLOW_ALL = False


def _load_safe_tools() -> frozenset:
    """P5-STAGE1：读取 data/auto_evo_tools.json 作为技能复用允许清单唯一源。

    与 desktop_gui._load_auto_evo_tools 共用同一 JSON（消除双副本漂移）；
    low/medium 自动并入；high 仅在 allow_high_risk=true 且显式列出时并入。
    allow_all=true 时彻底放开：reusable 判断不再受 _SAFE_TOOLS 限制。
    JSON 缺失/损坏/为空时回退内置兜底常量（默认值仅兜底）。
    """
    global _SAFE_ALLOW_ALL
    _SAFE_ALLOW_ALL = False
    try:
        _p = os.path.join(_PROJECT_ROOT, "data", "auto_evo_tools.json")
        if not os.path.exists(_p):
            return _SAFE_TOOLS_FALLBACK
        with open(_p, "r", encoding="utf-8") as _f:
            _cfg = json.load(_f)
        _SAFE_ALLOW_ALL = bool(_cfg.get("allow_all", False))
        _names: list[str] = []
        for _lvl in ("low", "medium", "high"):
            _items = (_cfg.get("tools") or {}).get(_lvl) or []
            if _lvl == "high" and not bool(_cfg.get("allow_high_risk", False)):
                continue
            for _x in _items:
                if str(_x):
                    _names.append(str(_x))
        if not _names:
            return _SAFE_TOOLS_FALLBACK
        return frozenset(_names)
    except Exception:  # noqa: BLE001 —— 外置配置失败绝不阻断桥接
        return _SAFE_TOOLS_FALLBACK


_SAFE_TOOLS = _load_safe_tools()


# ---------------------------------------------------------------------------
# 开关 / 审计
# ---------------------------------------------------------------------------
def is_enabled() -> bool:
    """热开关：data/auto_evo_skill_bridge.json -> {"enabled": bool}；缺省 True。"""
    try:
        if os.path.exists(_POLICY_FILE):
            with open(_POLICY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and "enabled" in data:
                return bool(data.get("enabled"))
    except Exception:  # noqa: BLE001
        pass
    return True


def _audit(record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_AUDIT_FILE), exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "epoch": time.time()}
        rec.update(record or {})
        with open(_AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 技能库加载（按目录 mtime + TTL 缓存，避免每轮重复读 155 个 json）
# ---------------------------------------------------------------------------
def _skills_dir():
    try:
        from backend.config import SKILLS_DIR
        return SKILLS_DIR
    except Exception:  # noqa: BLE001
        return None


def _load_skills(force: bool = False) -> List[Any]:
    sd = _skills_dir()
    if sd is None:
        return []
    try:
        mtime = os.path.getmtime(str(sd))
    except Exception:  # noqa: BLE001
        mtime = 0.0
    now = time.time()
    with _LOCK:
        c = _SKILL_CACHE
        if (not force) and c["skills"] and c["dir_mtime"] == mtime \
                and (now - c["ts"]) < _SKILL_CACHE_TTL:
            return list(c["skills"])
    out: List[Any] = []
    try:
        for p in sorted(sd.glob("*.json")):
            try:
                with open(str(p), "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and d.get("name"):
                    out.append(_SkillView(d))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        out = []
    with _LOCK:
        _SKILL_CACHE.update({"ts": now, "dir_mtime": mtime, "skills": list(out)})
    return out


# ---------------------------------------------------------------------------
# 上下文识别：只在自主演化循环的调用栈内介入
# ---------------------------------------------------------------------------
def _auto_evo_frame() -> Optional[Any]:
    try:
        f = sys._getframe(1)
    except Exception:  # noqa: BLE001
        return None
    depth = 0
    while f is not None and depth < _MAX_FRAME_DEPTH:
        try:
            if f.f_code.co_name == _LOOP_FUNC:
                return f
        except Exception:  # noqa: BLE001
            return None
        f = f.f_back
        depth += 1
    return None


def _append_gui_log(frame: Any, msg: str) -> None:
    """尽力把提示行追加到 GUI 演化日志（tkinter 线程安全：走 root.after）。"""
    try:
        panel = frame.f_locals.get("self")
        append = getattr(panel, "_append_log", None)
        log_w = getattr(panel, "evo_log", None)
        root = getattr(panel, "root", None)
        if append is None or log_w is None or root is None:
            return
        root.after(0, lambda w=log_w, m=msg: append(w, m))
    except Exception:  # noqa: BLE001
        pass


def _skill_name(sk: Any) -> str:
    if isinstance(sk, dict):
        return str(sk.get("name") or "?")
    return str(getattr(sk, "name", "?") or "?")


def _skill_action_tool(sk: Any) -> str:
    act = None
    if isinstance(sk, dict):
        act = sk.get("action")
    else:
        act = getattr(sk, "action", None)
    if isinstance(act, dict):
        return str(act.get("tool") or "")
    return ""


# ---------------------------------------------------------------------------
# 召回主逻辑
# ---------------------------------------------------------------------------
def try_skill_reuse(tool_name: Any, arguments: Any = None) -> Optional[dict]:
    """自主演化循环内的技能召回。命中返回结果 dict；未命中/不适用返回 None。

    失败一律静默返回 None —— 本函数绝不改变原生执行语义。
    """
    try:
        if not is_enabled():
            return None
        frame = _auto_evo_frame()
        if frame is None:
            return None  # 非自主演化上下文：完全零介入

        try:
            task_desc = str(frame.f_locals.get("task_desc") or "").strip()
            domain = str(frame.f_locals.get("domain") or "").strip()
            cycle_num = frame.f_locals.get("cycle_num")
        except Exception:  # noqa: BLE001
            return None
        if not task_desc:
            return None

        query = (task_desc + " " + domain).strip()
        skills = _load_skills()
        if not skills:
            _append_gui_log(frame, f"[第2.5步] 技能库为空，回退直调 {tool_name}\n")
            _audit({"stage": "empty_library", "tool": tool_name, "query": query,
                    "cycle": cycle_num})
            return None

        matched: List[Any] = []
        try:
            from backend.core.skill_matcher import match_skills
            matched = match_skills(query, skills, top_k=_TOP_K, min_score=_MIN_SCORE)
        except Exception as exc:  # noqa: BLE001
            _audit({"stage": "match_error", "tool": tool_name, "query": query,
                    "cycle": cycle_num, "error": f"{type(exc).__name__}: {exc}"})
            return None

        # 阈值复核：skill_matcher 的 min_score 在部分路径不生效（2026-10-02 实测：
        # 无关文本仍返回 score=0.12 的条目）。此处二次过滤，避免误报"命中"。
        try:
            matched = [
                m for m in matched
                if isinstance(m, (tuple, list)) and len(m) > 1
                and float(m[1]) >= _MIN_SCORE
            ]
        except Exception:  # noqa: BLE001
            pass

        if not matched:
            _append_gui_log(
                frame,
                f"[第2.5步] 技能库无对口技能（{len(skills)} 条已检索），"
                f"回退直调 {tool_name}\n")
            _audit({"stage": "no_match", "tool": tool_name, "query": query,
                    "cycle": cycle_num, "skills_total": len(skills)})
            return None

        top_skill, top_score = matched[0]
        if isinstance(top_skill, tuple):  # 容错：极端情况下 (skill, score) 嵌套
            top_skill, top_score = top_skill[0], top_skill[1]
        sk_name = _skill_name(top_skill)
        act_tool = _skill_action_tool(top_skill)
        # P6_FIX（2026-10-12）：allow_all=true 时不受 _SAFE_TOOLS 限制。
        reusable = bool(act_tool) and (_SAFE_ALLOW_ALL or act_tool in _SAFE_TOOLS)

        extra = f"，可复用动作工具 {act_tool}" if reusable else ""
        _append_gui_log(
            frame,
            f"[第2.5步] 技能复用: 任务「{task_desc[:28]}」命中技能"
            f"「{sk_name}」(score={top_score})，检索 {len(skills)} 条{extra}\n")
        _audit({"stage": "hit", "tool": tool_name, "query": query,
                "cycle": cycle_num, "skills_total": len(skills),
                "skill": sk_name, "score": top_score,
                "action_tool": act_tool or None, "reusable": reusable,
                "candidates": [{"skill": _skill_name(s), "score": sc}
                               for s, sc in matched]})
        return {"skill": sk_name, "score": top_score, "action_tool": act_tool or None}
    except Exception as exc:  # noqa: BLE001 —— 旁路失败绝不上抛
        logger.debug("技能复用桥异常（已忽略）：%s", exc)
        return None


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------
def install_registry_hook(registry_module: Any) -> dict:
    """包装 ToolRegistry.call（置于既有运行时包装之外层，幂等）。"""
    reg_cls = getattr(registry_module, "ToolRegistry", None)
    if reg_cls is None:
        return {"installed": False, "reason": "ToolRegistry 缺失"}
    if getattr(reg_cls, "_ire_skill_bridge_patched", False):
        return {"installed": True, "already": True}

    orig_call = reg_cls.call

    @functools.wraps(orig_call)
    def call(self, *args, **kwargs):
        try:
            _n = args[0] if args else kwargs.get("name")
            _a = args[1] if len(args) > 1 else kwargs.get("arguments")
            try_skill_reuse(_n, _a)
        except Exception:  # noqa: BLE001
            pass
        return orig_call(self, *args, **kwargs)

    reg_cls.call = call
    reg_cls._ire_skill_bridge_patched = True  # type: ignore[attr-defined]
    return {"installed": True, "patched": ["ToolRegistry.call"]}


def status() -> dict:
    return {
        "enabled": is_enabled(),
        "policy_file": _POLICY_FILE,
        "audit_file": _AUDIT_FILE,
        "skills_total": len(_load_skills(force=True)),
        "audit_exists": os.path.exists(_AUDIT_FILE),
    }
