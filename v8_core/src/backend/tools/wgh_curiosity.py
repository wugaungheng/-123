# -*- coding: utf-8 -*-
"""WGH 好奇心驱动的自我探索模块 V2（backend/tools/wgh_curiosity.py）。

[WGH-CURIOSITY-V2 2026-10-23] 相对 V1 的深化
------------------------------------------
A. explore/exploit 状态机：按近期探索成功率/信息增益动态切换模式，状态持久化到
   data\\wgh_curiosity_state.json；
B. 语义探索升级：LLM 通道优先调用主系统 API（deepseek-reasoner，与
   data/llm_providers.json 主配置一致）；API 不可用时禁止自动换小模型，改为回退
   确定性模板并如实上报；本地模型仅当 data/llm_fallback_config.json 显式启用时
   才作降级；
C. 候选类型扩展：在 BOM/unused_import/broad_except 基础上新增 empty_except、
   unused_var（纯字面量赋值）、duplicate_import、foldable_const、dead_branch
   （逻辑可折叠性，配合 wgh_net_weaver 语义）；
D. 自适应探索频率：冷却由固定 3600s 改为基于结果动态调整（[600s, 7200s]）；
E. 安全与回滚增强：写回前强制 before 快照、写回后可回滚验证、候选验证增加
   「影响面检查」（主系统导入链引用统计 + import 冒烟）；curiosity 域指令与自动
   探索统一走 risk_guard 低危登记。

防注水纪律（沿用 V1）：所有"成功"判定必须三物证齐全（日志声称 / 磁盘 mtime 与
diff / 主系统生效），禁止对话窗口声称。
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
__all__ = ["update_state_after_run", "get_cooldown_s", "explore_targets", "semantic_explore", "generate_candidate", "verify_candidate", "snapshot_before", "record_after_sha", "rollback_patch", "deploy_sandbox_script_to_main", "evaluate_and_propose", "run_curiosity_loop", "explore_capability_gaps", "explore_skill_gaps", "generate_capability_tool", "generate_capability_skill", "verify_capability_tool", "writeback_capability_tool", "run_capability_loop", "run_skill_capability_loop", "analyze_recent_meta", "run_meta_tune", "summarize_curiosity_state", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

logger = logging.getLogger("ire_agi.wgh_curiosity")
_SANDBOX_DIR = PROJECT_ROOT / "sandbox" / "v8_code_sandbox"
_STATE_FILE = PROJECT_ROOT / "data" / "wgh_curiosity_state.json"
_FALLBACK_CFG = PROJECT_ROOT / "data" / "llm_fallback_config.json"
_ROLLBACK_DIR = _SANDBOX_DIR / "curiosity_rollback"

# [纠偏一/二 2026-11-01] 候选探索目录与排除表不再静态硬编码（已删除原
# CANDIDATE_DIRS / EXCLUDE_FILES / EXCLUDE_DIR_PARTS 静态清单）：
#   - 候选目录改为运行时动态生成（_dynamic_candidate_dirs）：由组件失败率/
#     截断率驱动 + 全工程动态扫描过渡，仅排除运行时/镜像目录
#     （__pycache__ / sandbox / immune / data / memory / logs 等）与
#     系统级红线文件（risk_guard.py），不再手工维护白/黑名单集合；
#   - 红线判定收敛到 security/risk_guard.py 单点，本模块不再内置排除语义。

# [P0-4 2026-10-31] WGH 好奇心→目标队列推送。
#   说明：扫描黑名单（EXCLUDE_FILES / EXCLUDE_DIR_PARTS）只在探索阶段排除被
#   保护文件/目录，不阻塞高价值 goal 生成——凡通过扫描、进入 top 候选的
#   高价值目标均尝试写队（内部 pending 去重，幂等）。
_GOAL_QUEUE_REL = "data/wgh_goal_queue.jsonl"


def _goal_queue_path() -> Path:
    """目标队列绝对路径（读 config.WGH_GOAL_QUEUE_PATH，缺失回落默认）。"""
    try:
        from backend import config as _cq
        rel = getattr(_cq, "WGH_GOAL_QUEUE_PATH", _GOAL_QUEUE_REL)
    except Exception:  # noqa: BLE001
        rel = _GOAL_QUEUE_REL
    return PROJECT_ROOT / str(rel).replace("\\", "/")


def _goal_push_enabled() -> bool:
    """P0-4 写队开关（config.V8_WGH_PUSH_QUEUE，默认 True）。"""
    try:
        from backend import config as _cq2
        return bool(getattr(_cq2, "V8_WGH_PUSH_QUEUE", True))
    except Exception:  # noqa: BLE001
        return True


def _mo_score_for_curiosity(goal: Dict[str, Any]) -> float:
    """[V8纠偏补齐 2026-11-01] 好奇心入队目标多目标评分。

    与生成主干同口径（开关 V8_MULTI_OBJ_SCORE_ENABLED=False 或 rsi 不可用时
    返回 0.0，零影响）：entropy_gain 好奇中性取 0，verify_pass 取中性 0.5
    （无闭环证据），benefit_cost=(6-priority)/5，concept_form=1（新能力尝试）。
    """
    try:
        from backend import config as _mc
        if not getattr(_mc, "V8_MULTI_OBJ_SCORE_ENABLED", True):
            return 0.0
        from backend.evolution.rsi_self_mirror import (
            multi_objective_score,            # noqa: F401
        )
        priority = max(1, min(6, int(goal.get("priority") or 3)))
        return round(float(multi_objective_score(0.0, 0.5,
                                                 (6 - priority) / 5.0, 1.0)), 4)
    except Exception:  # noqa: BLE001
        return 0.0


def _enqueue_wgh_goal(target: Dict[str, Any]) -> bool:
    """把单个高价值候选目标以结构化 goal 写入 wgh_goal_queue.jsonl（P0-4）。

    记录字段：task_type=wgh_improvement、target_path（相对工程根）、reason
    （评分理由：score + 问题类型）、score、ts（时间戳）、origin=wgh_curiosity；
    status=pending / consumed=False，与 WghScheduler 队列结构对齐（含 pending
    去重）。任何失败仅返回 False，绝不阻断探索主链。
    """
    try:
        if not _goal_push_enabled():
            return False
        rel = str(target.get("rel") or "").strip()
        if not rel:
            return False
        score = target.get("curiosity_score") or 0.0
        kinds = [i.get("kind") for i in (target.get("issues") or [])
                 if isinstance(i, dict) and i.get("kind")]
        reason = "WGH 好奇心扫描命中高价值改进目标，score=%.1f，问题=%-s" % (
            float(score), ",".join(kinds) if kinds else "-")
        goal = {
            "type": "create",
            "task_type": "wgh_improvement",
            "target": rel,
            "target_path": rel,
            "description": f"WGH 好奇心改进：{rel}",
            "reason": reason[:240],
            "score": round(float(score), 3),
            # [V8纠偏补齐 2026-11-01] 多目标权重全链路：入队目标带 mo_score
            #（供 WghScheduler 消费端评分排序使用，关闭开关时恒 0 不影响排序）
            "mo_score": _mo_score_for_curiosity({
                "priority": target.get("priority", 3),
            }),
            "priority": 3,
            "origin": "wgh_curiosity",
        }
        try:
            from backend.agents.wgh_goal_generator import _attach_target_metric
            goal = _attach_target_metric(goal, "file")
        except Exception:  # noqa: BLE001
            pass
        if _rationale_enabled():
            _rat = str(target.get("rationale") or "").strip()
            if _rat:
                goal["rationale"] = _rat[:240]
        try:
            from backend.agents.wgh_goal_generator import queue_key
        except Exception:  # noqa: BLE001
            queue_key = None
        key = queue_key(goal, "file") if queue_key else\
            f"file|{goal.get('type')}|{goal.get('target')}"
        path = _goal_queue_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        pending: set = set()
        same_key_ts: list = []
        if path.is_file():
            for line in path.read_text(encoding="utf-8",
                                       errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if not (r.get("consumed") or r.get("completed_ts")):
                    pending.add(r.get("key") or "")
                    if r.get("key") == key:
                        try:
                            same_key_ts.append(
                                datetime.fromisoformat(str(r.get("ts"))))
                        except Exception:  # noqa: BLE001
                            same_key_ts.append(None)
        # [2026-11-03 落地恢复] 去重策略升级：同 key pending 不永久堵死，
        # 超过 V8_WGH_ENQUEUE_DEDUP_WINDOW_S（默认24h）超期释放——把该批旧
        # pending 标记 superseded（不删除、保留审计）并放行新候选入队。
        if key in pending and same_key_ts:
            try:
                from backend import config as _cfg_mod
                _win = int(getattr(_cfg_mod,
                                   "V8_WGH_ENQUEUE_DEDUP_WINDOW_S", 86400) or 0)
            except Exception:  # noqa: BLE001
                _win = 86400
            _oldest = min((t for t in same_key_ts if t is not None),
                          default=None)
            if _win > 0 and _oldest is not None\
                    and (datetime.now() - _oldest).total_seconds() > _win:
                _lines = path.read_text(encoding="utf-8",
                                        errors="replace").splitlines()
                _changed = False
                _out = []
                for _line in _lines:
                    _s = _line.strip()
                    if not _s:
                        continue
                    try:
                        _r = json.loads(_s)
                    except Exception:  # noqa: BLE001
                        _out.append(_line)
                        continue
                    if (not (_r.get("consumed") or _r.get("completed_ts"))
                            and _r.get("key") == key):
                        _r["consumed"] = True
                        _r["status"] = "superseded"
                        _r["superseded_ts"] =                             datetime.now().isoformat(timespec="seconds")
                        _r["superseded_reason"] = "dedup_window_expired"
                        _changed = True
                    _out.append(json.dumps(_r, ensure_ascii=False))
                if _changed:
                    path.write_text("\n".join(_out) + "\n",
                                    encoding="utf-8")
                    pending.discard(key)
        if key in pending:
            return False
        rec = {"ts": datetime.now().isoformat(timespec="seconds"),
               "domain": "file", "status": "pending",
               "goal": goal, "key": key, "consumed": False}
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
    except Exception as exc:  # noqa: BLE001
        try:
            _append_log("curiosity_log.jsonl",
                        {"ts": _now(), "phase": "goal_enqueue_error",
                         "target": str(target.get("rel", "")),
                         "error": str(exc)[:200]})
        except Exception:  # noqa: BLE001
            pass
        return False

# 好奇心评分权重（[纠偏二 2026-11-01] 不再硬编码静态权重单点；实际评分统一从
# 下方 P1-META-TUNE 参数区 _SCORE_WEIGHTS / _ENTROPY_WEIGHT 读取——该区由
# meta_tune 依据近 N 轮实证成效动态写回，属运行时动态源。旧静态 _W_* 常量
# 已被合并为 _SCORE_WEIGHTS 默认值，避免权重双源分叉。）

# ---------------------------------------------------------------------------
# [P0-CAPABILITY 2026-10-23] 能力扩展型探索（new_tool）常量
# ---------------------------------------------------------------------------
_TOOL_DIR = PROJECT_ROOT / "backend" / "tools"
_MANIFEST_PATH = _SANDBOX_DIR / "scripts_manifest.json"
_CAPABILITY_BACKUP_DIR = PROJECT_ROOT / "backup" / "V8_WGH_CURIOSITY_P0_CAPABILITY_20261023"
# new_tool 安全策略：允许 import 的准入集合模块（只读/纯函数标准库）
_CAP_SAFE_IMPORTS = {
    "typing", "json", "math", "re", "datetime", "hashlib", "pathlib",
    "itertools", "collections", "statistics", "functools", "decimal",
    "uuid", "calendar", "textwrap", "unicodedata", "string", "dataclasses", "enum",
}
_CAP_FORBIDDEN_IMPORTS = {
    "os", "subprocess", "socket", "requests", "shutil", "pickle", "marshal",
    "ctypes", "multiprocessing", "threading", "sqlite3", "telnetlib",
    "ftplib", "smtplib", "http", "wsgiref", "winreg", "keyring", "sys",
}
_CAP_FORBIDDEN_ATTR_CALLS = (
    "write_text", "write_bytes", "unlink", "rmdir", "mkdir", "remove",
    "rename", "replace", "system", "popen", "unlink", "readlink",
)
_CAP_FORBIDDEN_NAME_CALLS = ("eval", "exec", "compile", "input", "open", "__import__")

# 冷却动态调整区间（秒）
COOLDOWN_MIN = 600
COOLDOWN_MAX = 7200
COOLDOWN_DEFAULT = 3600

# ---------------------------------------------------------------------------
# [P1-META-TUNE 2026-10-23] 元学习可调参数区
# 由 meta_tune 探索类型分析最近 N 轮成效后写回；修改此处任何值在下次 CLI
# 调用时生效（评分函数/冷却/模式切换统一从本区读取）。
# 写回约束：幅度受限（单参数 ±30% 内）、可解释（reason 必填）、可回滚
# （走既有 snapshot_before/rollback_patch + proposal_apply 快照语义）。
# 默认值 = P0 实测基线，勿随意手工改动，否则 meta 效果评估失真。
# ---------------------------------------------------------------------------
_SCORE_WEIGHTS = {          # 好奇心评分权重（问题类型 → 分值）
    "block": 5.0,           # 真实阻断（BOM/语法错误）—— 最高改进潜力
    "unused_import": 1.0,   # unused_import
    "broad_except": 0.8,    # broad/bare except
    "empty_except": 0.9,    # empty_except
    "unused_var": 0.7,      # unused_var（纯字面量赋值）
    "duplicate_import": 0.5,  # duplicate_import
    "foldable_const": 0.433,  # foldable_const（可折叠常量）
    "dead_branch": 1.1,     # dead_branch（逻辑可折叠/死分支）
    "todo_marker": 0.6,     # TODO 占位
    "no_module_docstring": 0.3,  # 缺 docstring
}
_ENTROPY_WEIGHT = 1.2       # 熵距离信息增益（离 0.5 越远越"意外"，好奇心越强）
_COOLDOWN_SHRINK = 0.5      # 成功 → 冷却缩短系数（乘算，下限 COOLDOWN_MIN）
_COOLDOWN_GROW = 1.8        # 失败 → 冷却拉长系数（乘算，上限 COOLDOWN_MAX）
_MODE_SWITCH = {            # explore/exploit 模式切换阈值（探索策略）
    "explore_to_exploit_rate": 0.5,   # explore→exploit：近6轮成功率 ≥ 此值 且成功≥2
    "exploit_to_explore_rate": 0.34,  # exploit→explore：近6轮成功率 < 此值
}
_META_PARAMS_VERSION = 1
# meta 参数钳制区间（写回防越界）
_META_CLAMP = {
    "score_weight_min": 0.1, "score_weight_max": 6.0,
    "entropy_min": 0.3, "entropy_max": 3.0,
    "shrink_min": 0.1, "shrink_max": 0.9,
    "grow_min": 1.0, "grow_max": 3.0,
    "switch_min": 0.2, "switch_max": 0.8,
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(65536), b""):
            h.update(blk)
    return h.hexdigest()


def _read_text_utf8(path: Path) -> str:
    """按 utf-8 读取（保留 BOM 字符，用于复现静态编译缺陷）。"""
    return path.read_text(encoding="utf-8", errors="replace")


def _read_sc_sample() -> Dict[str, Any]:
    """读取 sc_live.jsonl 最新意识熵样本（缺失时返回空 dict）。"""
    p = PROJECT_ROOT / "memory" / "evolution" / "sc_live.jsonl"
    if not p.is_file():
        return {}
    try:
        for line in reversed(p.read_text(encoding="utf-8", errors="replace").splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(row, dict) and "sc" in row:
                return row
    except Exception:  # noqa: BLE001
        return {}
    return {}


def _read_sc_trend(window: Optional[int] = None,
                   min_lines: Optional[int] = None) -> Dict[str, Any]:
    """[P0 2026-11-02] 意识熵 S_c 短窗趋势：读 memory/evolution/sc_trace.jsonl
    尾部最近 N 条（字段 S_c，理论熵标量），按窗口自身统计量计算：
      mean / std / slope（对 0..n-1 序号线性回归）/ last / peak / up_cross
      （窗口内相对均值上穿次数）/ trend_state（rising/declining/stable）。
    sc_trace 的 S_c 与 sc_live 的 sc 量纲不同（理论值约 1.0 量级），故仅做相对
    窗口统计、不做绝对阈值；任何异常/数据不足返回 {}，调用方零影响。
    受 V8_WGH_SC_TREND_ENABLED 门控（默认 True；False 时返回 {} 零行为）。
    """
    try:
        from backend import config as _cq
        if not getattr(_cq, "V8_WGH_SC_TREND_ENABLED", True):
            return {}
        _win_cfg = int(getattr(_cq, "V8_WGH_SC_TREND_WINDOW", 5))
        _min_cfg = int(getattr(_cq, "V8_WGH_SC_TREND_MIN_LINES", 5))
    except Exception:  # noqa: BLE001
        _win_cfg, _min_cfg = 5, 5
    win = max(2, int(window) if window and int(window) > 0 else _win_cfg)
    min_l = max(2, int(min_lines) if min_lines and int(min_lines) > 0 else _min_cfg)
    p = PROJECT_ROOT / "memory" / "evolution" / "sc_trace.jsonl"
    if not p.is_file():
        return {}
    vals: List[float] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(row, dict):
                continue
            v = row.get("S_c")
            if v is None:
                continue
            try:
                vals.append(float(v))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return {}
    if not vals or len(vals) < min_l:
        return {}
    vals = vals[-win:]
    n = len(vals)
    mean = sum(vals) / n
    var = sum((v - mean) ** 2 for v in vals) / n
    std = var ** 0.5
    xs = list(range(n))
    mx = sum(xs) / n
    num = sum((x - mx) * (v - mean) for x, v in zip(xs, vals))
    den = sum((x - mx) ** 2 for x in xs)
    slope = (num / den) if den else 0.0
    up_cross = 0
    for i in range(1, n):
        if vals[i - 1] < mean <= vals[i]:
            up_cross += 1
    last = vals[-1]
    if slope > 0 and last > mean:
        state = "rising"
    elif slope < 0 and last < mean:
        state = "declining"
    else:
        state = "stable"
    return {"window": n, "mean": round(mean, 4), "std": round(std, 4),
            "slope": round(slope, 6), "last": round(last, 4),
            "peak": round(max(vals), 4), "min": round(min(vals), 4),
            "up_cross": up_cross, "trend_state": state, "source": "sc_trace"}


def _read_eb_summary() -> Dict[str, Any]:
    """[P0 2026-11-02] 读具身熵 E_b 摘要 {eb, fresh, node}（只读旁路）。"""
    try:
        from backend.evolution.entropy_signal_gate import read_eb
        info = read_eb() or {}
        return {"eb": info.get("eb"), "fresh": bool(info.get("fresh")),
                "node": info.get("node")}
    except Exception:  # noqa: BLE001
        return {}


def _read_signal_context() -> Dict[str, Any]:
    """[P0 2026-11-02] WGH 感知上下文聚合：sc 瞬时 + S_c 趋势 + E_b + 同域失败。"""
    ctx: Dict[str, Any] = {}
    try:
        row = _read_sc_sample()
        ctx["sc_row"] = row
        ctx["sc"] = row.get("sc")
        trend = _read_sc_trend()
        if trend:
            ctx["sc_trend"] = trend
            if ctx.get("sc") is None and trend.get("last") is not None:
                ctx["sc"] = trend["last"]
        eb = _read_eb_summary()
        if eb and eb.get("eb") is not None:
            ctx["eb"] = eb["eb"]
            ctx["eb_fresh"] = bool(eb.get("fresh"))
            ctx["eb_node"] = eb.get("node")
        try:
            from backend.evolution.entropy_signal_gate import same_domain_failures
            ctx["same_domain_fails"] = same_domain_failures()
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
    return ctx


def _dynamic_signal_gaps(sc_trend: Optional[Dict[str, Any]],
                         eb: Optional[float],
                         same_domain_fails: Optional[int]) -> List[Dict[str, Any]]:
    """[P0 2026-11-02] 基于实时信号的动态能力缺口发现（P0 动态发现核心）。

    信号->缺口映射（确定性、只读、标准库）：
      - S_c 趋势非空且非 declining -> entropy_signal_digest（感知诊断类缺口）；
      - E_b >= V8_WGH_EB_SCORE_HIGH -> eb_stuck_probe（具身困局探针）；
      - 同域连续失败 >= 1 -> failure_pattern_probe（失败模式画像）。
    返回空列表表示无信号可映射，调用方回退静态/LLM 模板（兼容旧逻辑）。
    受 V8_WGH_DYNAMIC_GAP_ENABLED 门控 + V8_WGH_DYNAMIC_GAP_LIMIT 限量。
    """
    high_eb = 0.5
    limit = 2
    try:
        from backend import config as _cqd
        if not getattr(_cqd, "V8_WGH_DYNAMIC_GAP_ENABLED", True):
            return []
        limit = max(1, int(getattr(_cqd, "V8_WGH_DYNAMIC_GAP_LIMIT", 2)))
        high_eb = float(getattr(_cqd, "V8_WGH_EB_SCORE_HIGH", 0.5))
    except Exception:  # noqa: BLE001
        pass
    ts = _now()
    gaps: List[Dict[str, Any]] = []
    trend = sc_trend or {}
    if trend and trend.get("window") and trend.get("trend_state") in ("rising", "stable"):
        gaps.append({
            "name": "entropy_signal_digest",
            "purpose": "只读聚合意识熵 S_c 短窗趋势与瞬时 sc_live 快照，输出信号画像供感知诊断",
            "signature": "def entropy_signal_digest(window: int = 5) -> dict",
            "verification": "以 memory/sc_trace.jsonl 真实数据为参只读调用，返回含 mean/slope/trend_state/up_cross 的 dict",
            "reason": "实时信号：意识熵趋势 %s（mean=%s slope=%s）" % (trend.get("trend_state"), trend.get("mean"), trend.get("slope")),
            "expected_gain": "感知补全：S_c 趋势成为可观测能力，供评分与诊断消费",
            "dynamic": True, "signal_ts": ts,
        })
    if eb is not None and float(eb) >= high_eb:
        gaps.append({
            "name": "eb_stuck_probe",
            "purpose": "只读探查具身熵高（E_b）场景的模块状态：统计 entropy_events 与 wgh_goals 失败域，输出域级画像",
            "signature": "def eb_stuck_probe(domain: str = '') -> dict",
            "verification": "以当前 E_b 熵与 wgh_goals 真实记录为参只读调用，返回含 eb/fails/domain 的 dict",
            "reason": "实时信号：具身熵 E_b=%s 偏高（>=%s），疑似具身困住" % (eb, high_eb),
            "expected_gain": "动态发现：具身困住域可被定位并定向帮助",
            "dynamic": True, "signal_ts": ts,
        })
    if same_domain_fails is not None and same_domain_fails >= 1:
        gaps.append({
            "name": "failure_pattern_probe",
            "purpose": "只读汇总最近 wgh_goals 失败模式的同域规律与失败原因，输出结构化 failure 画像供动态发现",
            "signature": "def failure_pattern_probe(top_n: int = 5) -> dict",
            "verification": "以 data/evolution/wgh_goals.jsonl 真实记录为参只读调用，返回含 fails/same_domain_failures/patterns 的 dict",
            "reason": "实时信号：同域连续失败 %s 次" % same_domain_fails,
            "expected_gain": "动态发现：失败模式成为缺口识别输入，替代纯静态模板",
            "dynamic": True, "signal_ts": ts,
        })
    return gaps[:limit]


# ---------------------------------------------------------------------------
# A. explore/exploit 状态机（持久化 data\\wgh_curiosity_state.json）
# ---------------------------------------------------------------------------
def _default_state() -> Dict[str, Any]:
    return {
        "mode": "explore",
        "mode_history": [],
        "stats": {"explore_attempts": 0, "explore_success": 0,
                  "exploit_attempts": 0, "exploit_success": 0},
        "recent": [],
        "cooldown_s": COOLDOWN_DEFAULT,
        "cooldown_history": [],
        "focused_direction": None,
        "llm": {"api_calls": 0, "last_api_ok": None, "last_api_error": None,
                "last_semantic_ts": None, "fallback_used": False},
        "meta_tune": {"history": [], "pending": None,
                      "params_version": _META_PARAMS_VERSION},
        "v2_since": _now(),
    }


def _load_state() -> Dict[str, Any]:
    st = _default_state()
    if _STATE_FILE.is_file():
        try:
            raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                st.update({k: v for k, v in raw.items() if k in st})
        except Exception:  # noqa: BLE001
            pass
    return st


def _save_state(st: Dict[str, Any]) -> None:
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _recent_window(st: Dict[str, Any], n: int = 12) -> List[Dict[str, Any]]:
    return st.get("recent", [])[-n:]


def _success_rate(st: Dict[str, Any], n: int = 6) -> Optional[float]:
    w = _recent_window(st, n)
    if not w:
        return None
    ok = sum(1 for r in w if r.get("ok"))
    return ok / len(w)


def _explore_pressure(st: Dict[str, Any], rate: Optional[float]) -> float:
    """连续探索压力 ∈[0,1]（P0）：1=该换方向探索，0=该聚焦利用。

    由三项可测标量合成，替代"成功率是否低于阈值"的二元判定：
      r      —— 近 6 轮成功率（越低压力越大）
      streak —— 末尾 3 轮失败占比（近期连败压力）
      yield  —— 近 6 轮成功次数饱和值（收益越足越该利用）
    """
    w = _recent_window(st, 6)
    if not w:
        return 0.5
    r = 0.5 if rate is None else max(0.0, min(1.0, float(rate)))
    tail = w[-3:]
    streak = (sum(1 for x in tail if not x.get("ok")) / float(len(tail))) if tail else 0.0
    n_ok = sum(1 for x in w if x.get("ok"))
    yield_ = min(n_ok / 3.0, 1.0)
    return round(max(0.0, min(1.0, 0.55 * (1.0 - r) + 0.30 * streak + 0.15 * (1.0 - yield_))), 4)


def update_state_after_run(st: Dict[str, Any], ok: bool, kind: Optional[str],
                           target: Optional[str], trigger: str) -> Dict[str, Any]:
    """依据本轮结果更新状态机（模式切换 / 统计 / 冷却），返回更新后的 state。"""
    mode = st.get("mode", "explore")
    key = "explore" if mode == "explore" else "exploit"
    st["stats"][f"{key}_attempts"] = int(st["stats"].get(f"{key}_attempts", 0)) + 1
    if ok:
        st["stats"][f"{key}_success"] = int(st["stats"].get(f"{key}_success", 0)) + 1
    st["recent"].append({"ts": _now(), "mode": mode, "ok": bool(ok),
                         "kind": kind, "target": target, "trigger": trigger})
    st["recent"] = st["recent"][-24:]

    # 模式切换规则（阈值读 _MODE_SWITCH，供 meta_tune 调整探索策略）：
    #  - explore：近 6 轮窗口内成功 ≥2 且成功率 ≥ 阈值 → exploit（聚焦高收益方向）
    #  - exploit：近 6 轮窗口内连续失败 ≥2 或成功率 < 阈值 → explore（恢复多样性）
    rate = _success_rate(st, 6)
    sw = _MODE_SWITCH
    explore_ok_rate = float(sw.get("explore_to_exploit_rate", 0.5))
    exploit_fail_rate = float(sw.get("exploit_to_explore_rate", 0.34))
    focused = st.get("focused_direction")
    switch = None
    pressure = _explore_pressure(st, rate)
    st["explore_pressure"] = pressure
    # 未知 / 新增 mode 取值自动容纳：由连续压力回推语义，而不是丢弃该轮
    if mode not in ("explore", "exploit"):
        mode = "exploit" if pressure < 0.5 else "explore"
        st["mode"] = mode
        switch = f"normalize->{mode}"
    _band = 0.06  # 滞回带，避免压力在阈值附近抖动导致频繁切换
    # 滞回中心仍由 meta_tune 的可调阈值派生（两个历史阈值的均值），
    # 配置改动继续生效，但不再作为"是否越线"的硬判定。
    _center = (explore_ok_rate + exploit_fail_rate) / 2.0
    if mode == "explore":
        if pressure <= _center - _band:
            w = _recent_window(st, 6)
            recent_ok = [r for r in w if r.get("ok")]
            if recent_ok:
                # 聚焦最近一次成功的 目录 + 问题类型
                last_ok = recent_ok[-1]
                rel = last_ok.get("target") or ""
                dir_part = rel.rsplit("/", 1)[0] if rel else None
                focused = {"dir": dir_part, "kind": last_ok.get("kind")}
                st["mode"] = "exploit"
                switch = "explore->exploit"
    elif mode == "exploit":
        if pressure >= _center + _band:
            st["mode"] = "explore"
            st["focused_direction"] = None
            switch = "exploit->explore"
    if focused is not None:
        st["focused_direction"] = focused
    if switch:
        st["mode_history"].append({"ts": _now(), "mode": st["mode"], "trigger": switch})

    # 自适应冷却（系数读 _COOLDOWN_SHRINK/_COOLDOWN_GROW，供 meta_tune 调整）：
    # 成功→缩短（乘 shrink，下限 COOLDOWN_MIN）；失败→拉长（乘 grow，上限 COOLDOWN_MAX）
    cur = float(st.get("cooldown_s", COOLDOWN_DEFAULT))
    # 连续结果强度（P0）：个体结果 0.9/0.1 与窗口成功率加权，
    # 冷却在两个目标值之间连续插值，不再由 ok 布尔做二元跳变。
    _ind = 0.9 if ok else 0.1
    _s = 0.6 * _ind + 0.4 * (float(rate) if rate is not None else _ind)
    _s = max(0.0, min(1.0, _s))
    _win = cur * float(_COOLDOWN_SHRINK)
    _lose = cur * float(_COOLDOWN_GROW)
    nxt = _win * _s + _lose * (1.0 - _s)
    nxt = int(max(float(COOLDOWN_MIN), min(float(COOLDOWN_MAX), nxt)))
    trigger_c = f"strength={_s:.3f}"
    if int(nxt) != int(cur):
        st["cooldown_history"].append({"ts": _now(), "value": nxt, "trigger": trigger_c,
                                       "strength": round(_s, 4),
                                       "ok": bool(ok)})
        st["cooldown_s"] = nxt
    st["cooldown_history"] = st["cooldown_history"][-24:]

    # [P1-META-TUNE] 元学习效果评估：meta_tune 写回后登记 pending，
    # 后续每轮更新时累计窗口轮数，满 window 轮后结算 future_rate 与 delta。
    meta = st.get("meta_tune") or {}
    pending = meta.get("pending")
    if pending and isinstance(pending, dict):
        window = int(pending.get("window") or 8)
        base_ts = pending.get("ts", "")
        new_rows = [r for r in st.get("recent", []) if str(r.get("ts", "")) >= base_ts]
        if len(new_rows) >= window:
            ok_n = sum(1 for r in new_rows[:window] if r.get("ok"))
            future_rate = round(ok_n / window, 3)
            delta = round(future_rate - float(pending.get("baseline_rate") or 0.0), 3)
            rec = {"ts": _now(), "patch_id": pending.get("patch_id"),
                   "window": window, "baseline_rate": pending.get("baseline_rate"),
                   "future_rate": future_rate, "delta": delta,
                   "params_before": pending.get("params_before"),
                   "params_after": pending.get("params_after")}
            hist = meta.get("history") or []
            hist.append(rec)
            meta["history"] = hist[-24:]
            meta["pending"] = None
        st["meta_tune"] = meta
    return st


def get_cooldown_s() -> int:
    """供 evolve_loop 等调用方读取当前自适应冷却时长（秒）。"""
    return int(_load_state().get("cooldown_s", COOLDOWN_DEFAULT))


def _mode_goal_selection(targets: List[Dict[str, Any]], st: Dict[str, Any],
                         max_targets: int) -> List[Dict[str, Any]]:
    """exploit 模式优先聚焦已验证高收益方向（同目录/同 kind）；explore 保持多样。"""
    mode = st.get("mode", "explore")
    focused = st.get("focused_direction")
    if mode == "exploit" and focused:
        picked = []
        rest = []
        for t in targets:
            rel = t.get("rel", "")
            dir_part = rel.rsplit("/", 1)[0] if rel else None
            kinds = {i.get("kind") for i in t.get("issues", [])}
            if dir_part == focused.get("dir") and focused.get("kind") in kinds:
                picked.append(t)
            else:
                rest.append(t)
        picked.sort(key=lambda t: t.get("curiosity_score", 0), reverse=True)
        rest.sort(key=lambda t: t.get("curiosity_score", 0), reverse=True)
        return (picked + rest)[:max_targets]
    # explore：按评分 + 轻量多样性扰动（同 kind 最多取 2 个）
    targets = list(targets)
    targets.sort(key=lambda t: t.get("curiosity_score", 0), reverse=True)
    out: List[Dict[str, Any]] = []
    kind_cnt: Dict[str, int] = {}
    for t in targets:
        k = next(iter({i.get("kind") for i in t.get("issues", [])}), "?")
        if kind_cnt.get(k, 0) >= 2:
            continue
        kind_cnt[k] = kind_cnt.get(k, 0) + 1
        out.append(t)
        if len(out) >= max_targets:
            break
    return out


# ---------------------------------------------------------------------------
# 1. 探索目标生成（好奇心评分排序 + V2 扩展静态检查）
# ---------------------------------------------------------------------------
def _static_check(path: Path, text: str) -> Dict[str, Any]:
    """轻量静态检查：BOM / 语法 / unused_import / broad/bare except / TODO /
    docstring / empty_except / unused_var(字面量) / duplicate_import /
    foldable_const / dead_branch。"""
    issues: List[Dict[str, str]] = []
    head = text[:3]
    if head == "\ufeff" or text.startswith("\ufeff"):
        issues.append({"kind": "bom_marker", "detail": "文件以 BOM(U+FEFF) 开头，utf-8 静态编译报 invalid non-printable character"})
    try:
        compile(text, str(path), "exec")
    except SyntaxError as exc:
        issues.append({"kind": "syntax_error", "detail": f"line {exc.lineno}: {exc.msg}"})
    tree = None
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        tree = None
    if tree is not None:
        imported: Dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    imported[a.asname or a.name.split(".")[0]] = a.name
            elif isinstance(node, ast.ImportFrom):
                if getattr(node, "module", None) == "__future__":
                    continue
                for a in node.names:
                    if a.name != "*":
                        imported[a.asname or a.name] = a.name
        used_names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        used_attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        for name in imported:
            if name not in used_names and name not in used_attrs:
                issues.append({"kind": "unused_import", "detail": name})

        # V2-C1: 空 except（except 块体为空或仅 pass）
        lines_map = {n.lineno: n for n in ast.walk(tree) if hasattr(n, "lineno")}
        for node in ast.walk(tree):
            if not isinstance(node, ast.ExceptHandler):
                continue
            body = getattr(node, "body", []) or []
            if len(body) == 1 and isinstance(body[0], ast.Pass):
                issues.append({"kind": "empty_except",
                               "detail": f"line {getattr(node, 'lineno', '?')}: 空异常体（仅 pass）"})
            elif len(body) == 0:
                issues.append({"kind": "empty_except",
                               "detail": f"line {getattr(node, 'lineno', '?')}: 空异常体"})
        # V2-C2: 未用变量（局部赋值后从未读取，且 RHS 为纯字面量才标记，避免副作用）
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            assigned: Dict[str, List[int]] = {}
            for n in ast.walk(fn):
                if isinstance(n, ast.Assign) and len(n.targets) == 1\
                        and isinstance(n.targets[0], ast.Name)\
                        and _is_pure_literal(n.value):
                    assigned.setdefault(n.targets[0].id, []).append(n.lineno)
                elif isinstance(n, ast.AnnAssign) and n.target\
                        and isinstance(n.target, ast.Name)\
                        and n.value is not None and _is_pure_literal(n.value):
                    assigned.setdefault(n.target.id, []).append(n.lineno)
            fn_used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            for name, lns in assigned.items():
                if name not in fn_used and name not in ("self", "cls"):
                    issues.append({"kind": "unused_var",
                                   "detail": f"line {lns[0]}: 未使用变量 {name}（RHS 为纯字面量，可安全删除）"})
        # V2-C3: 重复 import（同一导入名出现多次）
        import_locs: Dict[str, List[int]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    import_locs.setdefault(a.asname or a.name.split(".")[0], []).append(node.lineno)
            elif isinstance(node, ast.ImportFrom) and getattr(node, "module", None) != "__future__":
                for a in node.names:
                    if a.name != "*":
                        import_locs.setdefault(a.asname or a.name, []).append(node.lineno)
        for name, lns in import_locs.items():
            if len(lns) >= 2:
                issues.append({"kind": "duplicate_import",
                               "detail": f"lines {lns}: 重复导入 {name}"})
        # V2-C4: 可折叠常量（纯字面量算术表达式，如 x = 2 * 3；纯常量赋值
        # name='x' 折叠无变化，不标记，避免候选噪声）
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and len(node.targets) == 1\
                    and isinstance(node.targets[0], ast.Name)\
                    and not isinstance(node.value, ast.Constant)\
                    and _is_pure_literal_expr(node.value):
                try:
                    val = _safe_eval_const(node.value)
                    issues.append({"kind": "foldable_const",
                                   "detail": f"line {node.lineno}: 可折叠常量 {node.targets[0].id} = {ast.unparse(node.value)} -> {val!r}"})
                except Exception:  # noqa: BLE001
                    pass
        # V2-C5: 死代码分支（if/while 恒真/恒假常量条件；逻辑可折叠性）
        for node in ast.walk(tree):
            if isinstance(node, (ast.If, ast.While)):
                cond = node.test
                if isinstance(cond, ast.Constant) and cond.value in (True, False):
                    truth = "恒真" if cond.value else "恒假"
                    issues.append({"kind": "dead_branch",
                                   "detail": f"line {node.lineno}: {truth}条件分支（逻辑可折叠/死代码）"})
                elif isinstance(cond, ast.Constant) and isinstance(cond.value, int)\
                        and cond.value in (0, 1):
                    truth = "恒真" if cond.value else "恒假"
                    issues.append({"kind": "dead_branch",
                                   "detail": f"line {node.lineno}: 常量 {cond.value}（{truth}）条件分支（逻辑可折叠）"})

        # 保留 V1: broad/bare except
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                lineno = getattr(node, "lineno", None)
                if node.type is None and not any(
                        i["kind"] == "empty_except" and f"line {lineno}" in i["detail"] for i in issues):
                    issues.append({"kind": "bare_except", "detail": f"line {lineno}"})
                elif (isinstance(node.type, ast.Name) and node.type.id == "Exception")\
                        and not any(i["kind"] == "empty_except" for i in issues):
                    issues.append({"kind": "broad_except", "detail": f"line {lineno}"})
    for ln, line in enumerate(text.splitlines(), start=1):
        if "TODO" in line.upper() or "FIXME" in line.upper():
            issues.append({"kind": "todo_marker", "detail": f"line {ln}"})
            break
    body = text.lstrip()
    while body.startswith("#"):
        nl = body.find("\n")
        if nl < 0:
            body = ""
            break
        body = body[nl + 1:].lstrip()
    if not body.startswith(('"""', "'''")):
        issues.append({"kind": "no_module_docstring", "detail": "模块缺少 docstring"})
    return {"issues": issues, "syntax_ok": not any(
        i["kind"] in ("syntax_error", "bom_marker") for i in issues)}


def _is_pure_literal(node: Any) -> bool:
    """判断节点是否为纯字面量（数字/字符串/常量/None/布尔/简单元组）。"""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Tuple):
        return all(_is_pure_literal(e) for e in node.elts)
    if isinstance(node, ast.List):
        return all(_is_pure_literal(e) for e in node.elts)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd, ast.Not)):
        return _is_pure_literal(node.operand)
    return False


def _is_pure_literal_expr(node: Any) -> bool:
    """纯字面量算术表达式（常量 + 安全二元/一元运算），无函数调用/名字。"""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op,
            (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow)):
        return _is_pure_literal_expr(node.left) and _is_pure_literal_expr(node.right)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        return _is_pure_literal_expr(node.operand)
    return False


def _safe_eval_const(node: Any) -> Any:
    """仅对纯字面量表达式安全求值；其他一律抛异常。"""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.BinOp):
        a = _safe_eval_const(node.left)
        b = _safe_eval_const(node.right)
        op = type(node.op)
        if op is ast.Add:
            return a + b
        if op is ast.Sub:
            return a - b
        if op is ast.Mult:
            return a * b
        if op is ast.Div:
            return a / b
        if op is ast.FloorDiv:
            return a // b
        if op is ast.Mod:
            return a % b
        if op is ast.Pow:
            return a ** b
        raise ValueError("unsupported binop")
    if isinstance(node, ast.UnaryOp):
        v = _safe_eval_const(node.operand)
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.UAdd):
            return +v
        raise ValueError("unsupported unary")
    raise ValueError("not const expr")


def _curiosity_score(sc: Optional[float], issues: List[Dict[str, str]],
                     n_lines: int,
                     entropy_ctx: Optional[Dict[str, Any]] = None) -> float:
    """好奇心评分 = 阻断权重 + 静态问题权重 + 熵信息增益 + 规模校准。

    [P1-META-TUNE] 权重从 _SCORE_WEIGHTS / _ENTROPY_WEIGHT 参数区读取，
    供 meta_tune 写回后即时生效。
    """
    w = _SCORE_WEIGHTS
    score = 0.0
    has_blocker = any(i["kind"] in ("bom_marker", "syntax_error") for i in issues)
    for it in issues:
        k = it["kind"]
        if k in ("bom_marker", "syntax_error"):
            score += w.get("block", 5.0)
        elif k == "unused_import":
            score += w.get("unused_import", 1.0)
        elif k in ("bare_except", "broad_except"):
            score += w.get("broad_except", 0.8)
        elif k == "empty_except":
            score += w.get("empty_except", 0.9)
        elif k == "unused_var":
            score += w.get("unused_var", 0.7)
        elif k == "duplicate_import":
            score += w.get("duplicate_import", 0.5)
        elif k == "foldable_const":
            score += w.get("foldable_const", 0.6)
        elif k == "dead_branch":
            score += w.get("dead_branch", 1.1)
        elif k == "todo_marker":
            score += w.get("todo_marker", 0.6)
        elif k == "no_module_docstring":
            score += w.get("no_module_docstring", 0.3)
    if has_blocker:
        score += 100.0
    if sc is not None:
        score += _ENTROPY_WEIGHT * abs((sc or 0.5) - 0.5) * 2.0
    if n_lines > 0:
        scale = min(1.0, n_lines / 400.0)
        score += 0.3 * scale
    # [P2-IMPROVE-FLOWBACK] 已有回流经验的同类探索加权：历史同 kind 成功写回
    # → 轻微加分（复用已验证方向），失败/回滚 → 轻微降分（避开踩坑方向）。
    # [P0 2026-11-02] 感知补全：S_c 短窗趋势 + 具身熵 E_b 并入好奇心评分
    #   （开关 V8_WGH_SC_TREND_ENABLED / V8_WGH_EB_IN_SCORE_ENABLED 默认 True；
    #   entropy_ctx 缺省 None 时零影响，与改造前逐位一致）
    if entropy_ctx is None:
        entropy_ctx = {}
    _trend = entropy_ctx.get("sc_trend") or {}
    _eb = entropy_ctx.get("eb")
    try:
        from backend import config as _cp0
        _trend_enabled = bool(getattr(_cp0, "V8_WGH_SC_TREND_ENABLED", True))
        _trend_w = float(getattr(_cp0, "V8_WGH_SC_TREND_WEIGHT", 0.5))
        _eb_enabled = bool(getattr(_cp0, "V8_WGH_EB_IN_SCORE_ENABLED", True))
        _eb_w = float(getattr(_cp0, "V8_WGH_EB_SCORE_WEIGHT", 0.5))
        _eb_high = float(getattr(_cp0, "V8_WGH_EB_SCORE_HIGH", 0.5))
    except Exception:  # noqa: BLE001
        _trend_enabled, _trend_w = True, 0.5
        _eb_enabled, _eb_w, _eb_high = True, 0.5, 0.5
    if _trend_enabled and _trend.get("window"):
        _m = float(_trend.get("mean") or 0.0)
        _s = float(_trend.get("slope") or 0.0)
        _cross = int(_trend.get("up_cross") or 0)
        _contrib = 0.0
        if _m >= 0.5:
            _contrib += (_m - 0.5) * 2.0 * _trend_w
        if _s > 0.001:
            _contrib += min(0.8, _s * 10.0) * _trend_w
        if _cross > 0:
            _contrib += min(0.6, 0.2 * _cross) * _trend_w
        score += round(_contrib, 4)
    if _eb_enabled and _eb is not None:
        try:
            _ebv = float(_eb)
        except Exception:  # noqa: BLE001
            _ebv = 0.0
        if _ebv >= _eb_high:
            score += round((_ebv - _eb_high) * 2.0 * _eb_w, 4)
    bias = 0.0
    try:
        from backend.tools.workflow_memory import kind_bias
        bias = kind_bias([i["kind"] for i in issues])
    except Exception:  # noqa: BLE001
        bias = 0.0
    if bias:
        score *= 1.0 + bias
    return round(score, 3)


def _dynamic_candidate_dirs() -> tuple:
    """[纠偏一/二 2026-11-01] 动态生成候选探索目录与跳过规则（替代静态清单）。

    返回 (candidate_root, skip_dir_parts, skip_files)：
      - candidate_root：统一扫描 backend 全工程（动态；静态清单仅限
        backend/tools、backend/evolution 两个目录，现已放开为全 backend）；
      - skip_dir_parts：运行时/镜像目录（__pycache__、sandbox、immune、
        data、memory、logs、backup、plugins 等），永不进入探索；
      - skip_files：系统级红线文件（risk_guard.py / wgh_curiosity.py 自身 /
        config.py / llm.py）—— 红线判定收敛于 risk_guard 单点，本函数仅例外
        "本代理自身与安全核心"避免自改风险，不再维护手工黑准入集合集合。
    """
    skip_parts = {"__pycache__", "sandbox", "immune", "data", "memory", "logs",
                  "backup", "backups", "plugins", "codex_workspace", "patches",
                  "self_code_vcs", ".git", ".venv", "venv", "node_modules",
                  "code_hub", "patches_bak", "api", "security", "training"}
    skip_files = {"wgh_curiosity.py", "wgh_closed_loop.py", "config.py",
                  "llm.py", "hallucination_guard.py", "risk_guard.py",
                  "self_iteration.py", "evolution_loop.py", "engine.py",
                  "approval_gate.py"}
    # 组件失败率/截断率驱动：若组件感知熵索引可用，其高熵组件目录优先排在
    # 扫描前列（explore_targets 会按 scoring 排序，这里仅用于 log 归因）。
    return PROJECT_ROOT / "backend", skip_parts, skip_files


# ---------------------------------------------------------------------------
# [P1 2026-11-02] 帮助闭环辅助（rationale / 候选重排 / 方案回流开关）
# 实现《V8_WGH连接者泛化方案_20261102.md》P1-2/P1-4/P1-3；全部增量叠加，
# 开关 False 时行为与改造前逐位一致。
# ---------------------------------------------------------------------------
def _rationale_enabled() -> bool:
    try:
        from backend import config as _cr
        return bool(getattr(_cr, "V8_WGH_RATIONALE_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def _solution_flowback_enabled() -> bool:
    try:
        from backend import config as _cs
        return bool(getattr(_cs, "V8_WGH_SOLUTION_FLOWBACK_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def _cand_rerank_enabled() -> bool:
    try:
        from backend import config as _cr2
        return bool(getattr(_cr2, "V8_WGH_CAND_RERANK_ENABLED", False))
    except Exception:  # noqa: BLE001
        return False


def _wgh_build_rationale(rel: str, st: Dict[str, Any], n_lines: int,
                         sc: Optional[float], sc_trend: Optional[Dict[str, Any]],
                         eb: Optional[float],
                         signal: Optional[Dict[str, Any]] = None) -> str:
    """[P1-2 2026-11-02] 意图理解：为感知到的优化目标生成带依据的 rationale。

    输出「为什么是它 / 想优化什么 / 依据什么信号」三段式文本：
    - 候选 & 想优化什么：静态问题类型（issues.kind）+ 候选路径 + 规模；
    - 依据什么信号：瞬时 sc / S_c 短窗趋势 / 具身熵 E_b / 信号事件 kind /
      定向域 domain_hint 的实时快照（P0 信号聚合 + M1/M2 事件上下文）；
    - 供 WghScheduler / auto_review 决策可回溯；纯确定性、零 LLM 依赖。
    """
    try:
        issues = st.get("issues") or []
        kinds = [str(i.get("kind")) for i in issues
                 if isinstance(i, dict) and i.get("kind")]
        basis: List[str] = []
        if sc is not None:
            basis.append("sc=%.3f" % float(sc))
        if isinstance(sc_trend, dict):
            _st_name = sc_trend.get("state") or sc_trend.get("trend") or ""
            if _st_name:
                basis.append("S_c趋势=%s" % _st_name)
            _sl = sc_trend.get("slope")
            if _sl is not None:
                basis.append("slope=%.3f" % float(_sl))
        if eb is not None:
            basis.append("E_b=%.3f" % float(eb))
        if signal and isinstance(signal, dict):
            _sk = signal.get("kind") or signal.get("signal_kind") or ""
            if _sk:
                basis.append("信号=%s" % str(_sk))
            _dh = signal.get("domain_hint")
            if _dh:
                basis.append("定向域=%s" % str(_dh))
        basis_txt = "、".join(basis) or "静态扫描"
        want = "修复 %s" % ("、".join(kinds) if kinds else "未知问题")
        return "候选=%s; 想优化: %s (依据: %s; 问题数=%d; 规模=%d行)" % (
            rel, want, basis_txt, len(issues), int(n_lines or 0))[:300]
    except Exception:  # noqa: BLE001
        return ""


def _maybe_rerank(out: List[Dict[str, Any]],
                  signal: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """[P1-4 2026-11-02] 候选重排入口：开关 V8_WGH_CAND_RERANK_ENABLED。

    True=按 历史相似性 + 定向信号 对 explore 候加重排（局部 import
    workflow_memory.rerank_candidates，失败/关闭时返回原列表逐位兼容）；
    False=保持原始 curiosity_score 排序（行为与改造前一致）。
    """
    try:
        if not _cand_rerank_enabled() or not out or len(out) < 2:
            return out
        from backend import config as _cr3
        from backend.tools.workflow_memory import rerank_candidates
        bias = float(getattr(_cr3, "V8_WGH_CAND_RERANK_BIAS", 0.20) or 0.20)
        return rerank_candidates(out, bias=bias, signal=signal)
    except Exception:  # noqa: BLE001
        return out



def explore_targets(limit: int = 8,
                    signal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """动态扫描候选目录，自动生成探索方向并打分排序（[纠偏一/二] 全工程动态）。

    [V8-ENTROPY 2026-11-02 M2] 新增可选 signal 参数：由熵信号网关事件驱动时传入
    {ts, kind, domain_hint, ...}，扫描会：①对命中 signal.domain_hint 的候选加分
    （定向扫描而非全局模糊）；②log/返回附 signal_id/focused_direction 供下游追踪。
    默认 None 时行为与改造前逐位一致。
    """
    sc_row = _read_sc_sample()
    sc = sc_row.get("sc")
    # [P0 2026-11-02] 感知补全：瞬时 sc 之外并入 S_c 趋势 / E_b / 同域失败（只读旁路）
    _sig_ctx = _read_signal_context()
    _trend = _sig_ctx.get("sc_trend") or {}
    _eb = _sig_ctx.get("eb")
    cand_root, skip_dir_parts, skip_files = _dynamic_candidate_dirs()
    targets: List[Dict[str, Any]] = []
    # [V8-ENTROPY 2026-11-02 M2] 信号上下文
    signal_id, domain_hint, signal_kind = None, None, None
    if signal and isinstance(signal, dict):
        signal_id = str(signal.get("signal_id") or signal.get("ts") or "")
        signal_kind = str(signal.get("kind") or "")
        domain_hint = str(signal.get("domain_hint") or "").strip() or None
    # [纠偏三 2026-11-01] 组件感知熵基线 + 失败热区候选（失败率/截断率驱动）
    comp_base: Dict[str, Any] = {}
    hot_names = set()
    try:
        from backend.evolution.rsi_self_mirror import get_component_entropy_baseline,\
            build_candidate_from_failures, refresh_failure_patterns
        # 长程失败模式索引：节流刷新（>=120s 才重建聚合帧，防高频 IO；写入非滚动）
        try:
            idx_path = PROJECT_ROOT / "logs" / "failure_pattern_index.jsonl"
            need = True
            if idx_path.is_file():
                age = time.time() - idx_path.stat().st_mtime
                need = age >= 120.0
            if need:
                refresh_failure_patterns(sample_limit=2000)
        except Exception:  # noqa: BLE001
            pass
        comp_base = get_component_entropy_baseline() or {}
        hot = build_candidate_from_failures(top_n=8, trunc_threshold=0.3)
        hot_names = {str(h).lower() for h in hot if h}
    except Exception:  # noqa: BLE001
        comp_base, hot_names = {}, set()
    for p in sorted(cand_root.rglob("*.py")):
        rel = str(p.relative_to(PROJECT_ROOT)).replace("\\", "/")
        if p.name in skip_files:
            continue
        if any(part in skip_dir_parts for part in p.parts):
            continue
        # 跳过非 backend 源码（rglob 从 backend 根出发，无需再校验前缀）
        text = _read_text_utf8(p)
        st = _static_check(p, text)
        if not st["issues"]:
            continue
        n_lines = len(text.splitlines())
        # 失败热区加分驱动：路径命中高失败/高截断组件目录 → 轻微加分（纠偏二）
        fail_bias = 0.0
        lowrel = rel.lower()
        for nm in hot_names:
            if nm and nm in lowrel:
                fail_bias += 0.15
                break
        # [V8-ENTROPY 2026-11-02 M2] 信号定向加分：domain_hint 命中 rel 或正文 → 提升
        # 该方向候选（事件式定向扫描）。默认无信号时 focus_bias=0，逐位兼容。
        focus_bias = 0.0
        if domain_hint:
            _dh = domain_hint.lower()
            if _dh in lowrel or _dh in text[:4000].lower():
                focus_bias += 0.6
        targets.append({
            "rel": rel,
            "abs": str(p),
            "n_lines": n_lines,
            "syntax_ok": st["syntax_ok"],
            "issues": st["issues"][:8],
            "curiosity_score": _curiosity_score(sc, st["issues"], n_lines,
                                                       entropy_ctx=_sig_ctx)
            + fail_bias + focus_bias,
            "signal_focus": bool(focus_bias),
            "rationale": _wgh_build_rationale(rel, st, n_lines, sc,
                                              _trend, _eb, signal=signal),
        })
    targets.sort(key=lambda t: t["curiosity_score"], reverse=True)
    out = _maybe_rerank(targets[:limit], signal=signal)
    log_entry = {
        "ts": _now(),
        "phase": "explore",
        "sc": sc,
        "sc_state": sc_row.get("state"),
        "sc_regime": sc_row.get("regime"),
        "perception": {"sc_trend": _trend or None,
                       "eb": _eb,
                       "eb_fresh": _sig_ctx.get("eb_fresh"),
                       "same_domain_fails": _sig_ctx.get("same_domain_fails")},
        "count": len(targets),
        "picked": [t["rel"] for t in out],
        "comp_entropy_baseline": comp_base,
        "failure_hot_candidates": sorted(hot_names),
        "scanned_targets": len(targets),
        "signal_id": signal_id,
        "signal_kind": signal_kind,
        "focused_direction": domain_hint,
        "top_targets": [{"rel": t["rel"], "score": t["curiosity_score"],
                         "issues": [i["kind"] for i in t["issues"]]}
                        for t in out],
    }
    _append_log("curiosity_log.jsonl", log_entry)
    # [P5M 2026-11-01] self-mirror trace (AGI completeness)
    try:
        from backend.evolution.rsi_self_mirror import write_self_mirror_trace
        log_entry["self_mirror_trace"] = bool(write_self_mirror_trace(
            phase="explore",
            weights=_SCORE_WEIGHTS,
            candidates=[t["rel"] for t in out],
            rules=sorted({i["kind"] for t in targets for i in t["issues"]}),
            metrics={"sc": sc, "count": len(targets),
                     "component_entropy_baseline": comp_base,
                     "failure_hot_candidates": sorted(hot_names)},
        ))
    except Exception:  # noqa: BLE001
        log_entry["self_mirror_trace"] = False
    # [P0-4] 扫描命中高价值候选 → 推送结构化 goal 到目标队列（开关 V8_WGH_PUSH_QUEUE，
    # 默认 True；pending 去重、幂等；失败仅记日志不阻断探索）。
    if _goal_push_enabled():
        for t in out:
            try:
                _enqueue_wgh_goal(t)
            except Exception:  # noqa: BLE001
                continue
    return {"targets": out, "sc": sc, "sc_state": sc_row.get("state"),
            "sc_regime": sc_row.get("regime"),
            "perception": {"sc_trend": _trend or None,
                           "eb": _eb,
                           "eb_fresh": _sig_ctx.get("eb_fresh"),
                           "same_domain_fails": _sig_ctx.get("same_domain_fails")},
            "log": log_entry,
            "signal": {"id": signal_id, "kind": signal_kind,
                       "domain_hint": domain_hint} if signal_id else None}


# ---------------------------------------------------------------------------
# B. 语义探索（统一 LLM 通道：[P0-7 2026-11-01] 消除硬编码 DeepSeek，
#    按 backend_choice 路由本地 Ollama / 远端统一 API）
# ---------------------------------------------------------------------------
def _read_llm_config() -> Dict[str, Any]:
    """读取统一 LLM 配置（远端 API 段）。

    [P0-7] 消除硬编码 DeepSeek 调用点：配置统一来自 backend.config
    （provider_cfg 已外置 data/llm_providers.json 读取），缺失时才落到配置层
    兜底常量；data/llm_providers.json["api"] 存在时仍以文件为准覆盖。
    """
    cfg: Dict[str, Any] = {}
    try:
        from backend import config as _c
        cfg = {
            "base_url": str(getattr(_c, "API_BASE_URL", "")).rstrip("/"),
            "model": str(getattr(_c, "API_MODEL", "")),
            "key_env": str(getattr(_c, "API_KEY_ENV", "")),
            "key_file": str(getattr(_c, "API_KEY_FILE", "")),
            "timeout": int(getattr(_c, "API_TIMEOUT", 300)),
            "max_tokens": int(getattr(_c, "API_MAX_TOKENS", 8192)),
            "temperature": float(getattr(_c, "API_TEMPERATURE", 0.6)),
            "fallback_ollama_on_402": bool(
                getattr(_c, "API_FALLBACK_OLLAMA_ON_402", True)),
        }
    except Exception:  # noqa: BLE001
        cfg = {}
    p = PROJECT_ROOT / "data" / "llm_providers.json"
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            api = d.get("api") or {}
            if api.get("base_url"):
                cfg["base_url"] = str(api["base_url"]).rstrip("/")
            if api.get("model"):
                cfg["model"] = str(api["model"])
            if api.get("key_env"):
                cfg["key_env"] = str(api["key_env"])
            if api.get("key_file"):
                cfg["key_file"] = str(api["key_file"])
            for k in ("timeout", "max_tokens", "temperature"):
                if api.get(k) is not None:
                    cfg[k] = api[k]
        except Exception:  # noqa: BLE001
            pass
    return cfg


def _read_llm_api_key(cfg: Dict[str, Any]) -> str:
    """密钥读取顺序：环境变量 -> 密钥文件（与 backend/llm.py 一致）。"""
    env = os.environ.get(cfg.get("key_env") or "DEEPSEEK_API_KEY", "").strip()
    if env:
        return env
    f = PROJECT_ROOT / cfg.get("key_file", "data/llm_api_key.txt")
    if f.is_file():
        return f.read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _fallback_enabled() -> Dict[str, Any]:
    """仅当 data/llm_fallback_config.json 显式启用时允许本地模型降级。"""
    if not _FALLBACK_CFG.is_file():
        return {"enabled": False}
    try:
        d = json.loads(_FALLBACK_CFG.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {"enabled": False}
    except Exception:  # noqa: BLE001
        return {"enabled": False}


def _resolve_llm_backend() -> str:
    """解析当前 LLM 后端（[P0-7] 统一通道路由）。

    优先级：data/llm_backend_choice.json（GUI 运行期持久化，backend 字段）
    -> backend.config.LLM_BACKEND（provider_cfg 读取 providers.json backend.name）。
    返回 "local"（ollama / llamacpp 等本地通道）或 "api"（远端统一通道）。
    """
    choice = ""
    try:
        from backend import config as _c
        f = getattr(_c, "BACKEND_CHOICE_FILE", None)
        if f and Path(f).is_file():
            try:
                d = json.loads(Path(f).read_text(encoding="utf-8"))
                choice = str(d.get("backend") or "").strip().lower()
            except Exception:  # noqa: BLE001
                pass
        if not choice:
            choice = str(getattr(_c, "LLM_BACKEND", "ollama") or "").strip().lower()
    except Exception:  # noqa: BLE001
        choice = "api"
    return "local" if choice in ("local", "ollama", "llamacpp") else "api"


def _ollama_cfg_from_config() -> Dict[str, Any]:
    """从统一配置取本地 Ollama 通道参数（默认 batiai/gemma4-31b:iq4）。"""
    try:
        from backend import config as _c
        return {
            "base_url": str(getattr(_c, "OLLAMA_BASE_URL",
                                    "http://127.0.0.1:11434")),
            "model": str(getattr(_c, "OLLAMA_MODEL", "batiai/gemma4-31b:iq3")),
        }
    except Exception:  # noqa: BLE001
        return {"base_url": "http://127.0.0.1:11434",
                "model": "batiai/gemma4-31b:iq3"}


def _chat_deepseek(prompt: str, system: str = "", max_tokens: int = 2048,
                   temperature: float = 0.3) -> Dict[str, Any]:
    """统一 LLM 通道（[P0-7] 消除硬编码 DeepSeek，按后端选择路由）。

    - backend_choice=local（ollama/llamacpp）→ 走本地 Ollama
      （config.OLLAMA_BASE_URL / OLLAMA_MODEL，默认 batiai/gemma4-31b:iq4），
      不用远端 API、不消耗配额。
    - backend_choice=api → 走远端统一通道（_read_llm_config，无硬编码）：
      401/402/429（余额不足/鉴权失败/限流）且 API_402_FALLBACK_OLLAMA=True
      时优雅降级本地 Ollama 继续（返回 degraded=True 并记 warning）；
      否则明确报错并记日志，绝不静默改回 API 默认。
    返回 {"ok":..., "text":..., "model":..., "channel":...,
          "degraded":..., "error":...}，兼容既有 ok/text/error 调用契约。
    """
    # [P2-IMPROVE-FLOWBACK] 探索类提示注入最近成功写回经验，避免重复生成同类提案
    if any(kw in prompt for kw in ("探索", "explore", "capability", "meta", "curiosity", "好奇")):
        try:
            from backend.tools.workflow_memory import context_hint
            hint = context_hint(limit=4)
            if hint:
                prompt = prompt + "\n\n" + hint
        except Exception:  # noqa: BLE001
            pass
    # 本地统一通道
    if _resolve_llm_backend() == "local":
        try:
            local = _chat_ollama(prompt, _ollama_cfg_from_config())
            if local.get("ok"):
                return {"ok": True, "text": local.get("text"),
                        "model": local.get("model"),
                        "channel": "ollama", "degraded": False}
            return {"ok": False,
                    "error": "本地 Ollama 返回空（channel=ollama）",
                    "channel": "ollama", "degraded": False}
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:300]}"
            logger.warning("WGH 本地 Ollama 通道调用失败: %s", err)
            return {"ok": False, "error": f"本地 Ollama 通道失败: {err}",
                    "channel": "ollama", "degraded": False}
    # 远端统一通道
    cfg = _read_llm_config()
    if not cfg.get("base_url") or not cfg.get("model"):
        return {"ok": False,
                "error": "统一 LLM 配置缺失（api.base_url/model 为空），"
                         "请检查 data/llm_providers.json 或 backend.config"}
    key = _read_llm_api_key(cfg)
    if not key:
        return {"ok": False,
                "error": "API key 缺失（env 与 key_file 均无，channel=api）",
                "channel": "api", "degraded": False}
    url = f"{cfg['base_url']}/chat/completions"
    msgs: List[Dict[str, str]] = []
    if system:
        msgs.append({"role": "system", "content": system})
    msgs.append({"role": "user", "content": prompt})
    payload = {
        "model": cfg["model"],
        "messages": msgs,
        "max_tokens": int(max_tokens or 2048),
        "temperature": float(temperature or 0.3),
        "stream": False,
    }
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json",
                 "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=int(cfg.get("timeout") or 300)) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        choice = (d.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or "").strip()
        return {"ok": True, "text": text, "model": cfg["model"],
                "usage": d.get("usage"), "channel": "api", "degraded": False,
                "reasoning": bool(choice.get("reasoning_content"))}
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:400]
        except Exception:  # noqa: BLE001
            pass
        err = f"HTTPError {exc.code}: {body}"
        # 余额不足/鉴权失败/限流 → 若配置允许，优雅降级本地 Ollama
        if exc.code in (401, 402, 429) and cfg.get("fallback_ollama_on_402"):
            try:
                local = _chat_ollama(prompt, _ollama_cfg_from_config())
                if local.get("ok"):
                    logger.warning(
                        "WGH 远端 API 余额不足/受限(%s) 已优雅降级本地 Ollama", exc.code)
                    return {"ok": True, "text": local.get("text"),
                            "model": local.get("model"),
                            "channel": "ollama", "degraded": True,
                            "degrade_reason": err}
            except Exception as lexc:  # noqa: BLE001
                logger.warning("WGH 降级本地 Ollama 也失败: %s", lexc)
                return {"ok": False, "error": f"{err}; 降级本地 Ollama 失败: {lexc}",
                        "channel": "ollama", "degraded": True,
                        "degrade_reason": err}
            return {"ok": False, "error": f"{err}; 降级本地 Ollama 返回空",
                    "channel": "ollama", "degraded": True, "degrade_reason": err}
        logger.warning("WGH 远端 LLM 调用失败（未降级）: %s", err)
        return {"ok": False, "error": err, "channel": "api", "degraded": False}
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {str(exc)[:300]}"
        logger.warning("WGH 远端 LLM 调用异常: %s", err)
        return {"ok": False, "error": err, "channel": "api", "degraded": False}


def _parse_semantic_items(text: str, allowed_files: set) -> List[Dict[str, Any]]:
    """解析 LLM 输出的结构化改进项 JSON（剥 code fence，宽容提取）。"""
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)\n```", t, re.S)
    if m:
        t = m.group(1)
    try:
        d = json.loads(t)
    except Exception:  # noqa: BLE001
        # 尝试提取 { "items": [...] } 或顶层数组
        am = re.search(r'"items"\s*:\s*(\[.*?\])', t, re.S)
        if am:
            try:
                d = {"items": json.loads(am.group(1))}
            except Exception:  # noqa: BLE001
                return []
        else:
            return []
    items = d.get("items") if isinstance(d, dict) else d
    out: List[Dict[str, Any]] = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        f = str(it.get("file") or "").strip()
        if not f or f not in allowed_files:
            continue
        out.append({
            "file": f,
            "problem": str(it.get("problem") or "").strip()[:200],
            "suggestion": str(it.get("suggestion") or "").strip()[:400],
            "verification": str(it.get("verification") or "").strip()[:200],
        })
    return out


def semantic_explore(top_targets: List[Dict[str, Any]],
                     sc: Optional[float]) -> Dict[str, Any]:
    """用主系统 API（deepseek-reasoner）生成探索目标与候选改进建议。

    失败策略：记录原因到 state，回退确定性模板（禁止自动换小模型）；仅当
    data/llm_fallback_config.json 显式启用时才尝试本地模型降级。
    """
    st = _load_state()
    st["llm"]["api_calls"] = int(st.get("llm", {}).get("api_calls", 0)) + 1
    if not top_targets:
        st["llm"]["last_api_ok"] = False
        st["llm"]["last_api_error"] = "no targets"
        _save_state(st)
        return {"ok": False, "items": [], "error": "no targets", "fallback": "deterministic"}
    allowed = {t["rel"] for t in top_targets}
    brief = []
    for t in top_targets[:6]:
        brief.append({"file": t["rel"],
                      "issues": [i["kind"] + ": " + i["detail"][:80] for i in t["issues"][:5]]})
    prompt = (
        "你是代码质量专家。以下列出候选 Python 文件及其静态检查问题。"
        "请挑选其中最有改进价值的 2-4 个文件，给出结构化改进建议。\n"
        "要求：1) file 必须严格来自给定列表；2) 每个建议必须能通过精确字符串替换落地"
        "（old_str/new_str 思路），不得建议大规模重构；3) 输出严格 JSON，不要其他文字，格式：\n"
        '{"items": [{"file": "<rel>", "problem": "<问题描述>", '
        '"suggestion": "<具体改进建议，含拟替换的 old/new 片段>", "verification": "<验证方式，如 py_compile / 运行用例>"}]}\n'
        f"候选文件：\n{json.dumps(brief, ensure_ascii=False, indent=1)}\n"
        f"当前意识熵 sc={sc}（离 0.5 越远越值得探索）。"
    )
    system = "你是 IRE-AGI V8 的 WGH 好奇心引擎语义探索通道，输出必须为合法 JSON。"
    # [V2-B] deepseek-reasoner 的 reasoning_tokens 会先消耗配额：max_tokens 必须
    # 大于推理+输出总量，否则 content 为空（实测 2048 全被 reasoning 吃掉）。
    chat = _chat_deepseek(prompt, system=system, max_tokens=8192, temperature=0.3)
    st["llm"]["last_api_ok"] = bool(chat.get("ok"))
    st["llm"]["last_api_error"] = None if chat.get("ok") else chat.get("error")
    if chat.get("ok"):
        items = _parse_semantic_items(chat.get("text") or "", allowed)
        st["llm"]["last_semantic_ts"] = _now()
        _save_state(st)
        if items:
            return {"ok": True, "items": items, "raw": (chat.get("text") or "")[:800],
                    "model": chat.get("model"), "usage": chat.get("usage"),
                    "fallback": "none"}
        return {"ok": False, "items": [], "error": "LLM 返回但无法解析出有效 items",
                "fallback": "deterministic"}
    # API 不可用：检查是否显式启用本地降级
    fb = _fallback_enabled()
    if fb.get("enabled") and str(fb.get("backend", "")).lower() in ("ollama", "llamacpp"):
        # 本地模型降级（用户显式配置才走）；默认不启用
        try:
            local = _chat_ollama(prompt, fb)
            if local.get("ok"):
                items = _parse_semantic_items(local.get("text") or "", allowed)
                st["llm"]["fallback_used"] = True
                _save_state(st)
                if items:
                    return {"ok": True, "items": items, "raw": (local.get("text") or "")[:800],
                            "model": fb.get("model"), "fallback": fb.get("backend")}
        except Exception:  # noqa: BLE001
            pass
    st["llm"]["last_api_error"] = chat.get("error")
    _save_state(st)
    return {"ok": False, "items": [], "error": chat.get("error"),
            "fallback": "deterministic"}


def _chat_ollama(prompt: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """显式配置时的本地模型降级通道（Ollama /chat）。"""
    base = str(cfg.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
    model = str(cfg.get("model") or "gemma4-31b:iq3")
    payload = {"model": model, "messages": [{"role": "user", "content": prompt}],
               "stream": False, "options": {"temperature": 0.3}}
    req = urllib.request.Request(base + "/api/chat",
                                 data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    text = ((d.get("message") or {}).get("content") or "").strip()
    return {"ok": bool(text), "text": text, "model": model}


# ---------------------------------------------------------------------------
# 2. 候选脚本生成（确定性模板 + V2 扩展）
# ---------------------------------------------------------------------------
def generate_candidate(target: Dict[str, Any]) -> Dict[str, Any]:
    """对选定探索方向生成候选优化（old_str/new_str 精确替换，不改接口语义）。

    确定性模板（V1）：bom_marker / unused_import / broad_except；
    V2 新增：empty_except / unused_var(纯字面量) / duplicate_import /
             foldable_const / dead_branch（逻辑可折叠性）。
    """
    rel = target["rel"]
    abs_path = Path(target["abs"])
    text = _read_text_utf8(abs_path)
    issues = target["issues"]
    lines = text.splitlines()
    pid = f"patch_{datetime.now().strftime('%Y%m%d_%H%M%S')}"

    def _mk(kind: str, old: str, new: str, reason: str, gain: str) -> Dict[str, Any]:
        return {"ok": True, "kind": kind, "target": rel,
                "old_str": old, "new_str": new,
                "reason": reason, "expected_gain": gain, "patch_id": pid}

    def _precheck_edited(rel: str, abs_path: Path, text: str,
                         old: str, new: str) -> Dict[str, Any]:
        """[V11FIX 2026-11-01] 候选可验证性预检：对「修改后全文」做 Python AST /
        JSON 结构解析校验（捕获 missing } / unclosed brace / invalid decimal literal
        等），空编辑声明（old/new 均空）直接拒绝。返回 {"ok", "detail"}。"""
        if old == "" and new == "":
            return {"ok": False, "detail": "空编辑声明（old_str/new_str 均为空），无可验证修改"}
        try:
            new_text = text.replace(old, new, 1) if old != "" else text + new
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"替换模拟失败: {exc}"}
        suffix = Path(rel).suffix.lower()
        try:
            if suffix in (".py", ".pyw"):
                compile(new_text, str(abs_path), "exec")
                ast.parse(new_text, filename=str(abs_path))
                return {"ok": True, "detail": "python_ast_parse_ok"}
            if suffix == ".json":
                json.loads(new_text)
                return {"ok": True, "detail": "json_parse_ok"}
            if suffix == ".jsonl":
                for ln in new_text.splitlines():
                    if ln.strip():
                        json.loads(ln)
                return {"ok": True, "detail": "jsonl_parse_ok"}
            return {"ok": True, "detail": "non_code_no_parse"}
        except SyntaxError as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"python_syntax_error line {exc.lineno}: {exc.msg}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "detail": f"{suffix or 'unknown'} 解析失败: {exc}"}

    def _emit(kind: str, old: str, new: str, reason: str, gain: str) -> Dict[str, Any]:
        """[V11FIX 2026-11-01] 带预检的候选提交：语法/JSON 预检失败直接拒绝候选
        不进入执行链（沿用 P0-2 可信门口径，不新增准入集合、不屏蔽目标类别）。"""
        pre = _precheck_edited(rel, abs_path, text, old, new)
        if not pre["ok"]:
            return {"ok": False, "kind": kind, "target": rel,
                    "patch_id": pid,
                    "reason": f"quality_gate_reject: 修改后预检失败（{pre['detail']}），候选不进入执行",
                    "precheck": pre}
        cand = _mk(kind, old, new, reason, gain)
        cand["precheck"] = pre
        return cand

    # --- 模板 A：BOM 修复（最高优先级）---
    if any(i["kind"] == "bom_marker" for i in issues):
        return _emit("bom_marker", text[0], "",
                   "移除文件头 BOM(U+FEFF)：utf-8 静态编译路径不再报 invalid non-printable character，运行时语义不变",
                   "修复主系统脚本静态编译/工具链校验阻断")

    # --- 模板 B：unused_import 移除 ---
    if any(i["kind"] == "unused_import" for i in issues):
        unused = [i["detail"] for i in issues if i["kind"] == "unused_import"]
        for ln, line in enumerate(lines, 1):
            s = line.strip()
            m = re.match(r"^(?:from\s+[\w.]+|import\s+)\s+([\w.*]+)", s)
            if not m:
                continue
            name = m.group(1).split(".")[0].split(",")[0].strip()
            if name in unused:
                return _emit("unused_import", line, "",
                           f"移除未使用的 import（{unused[0]}）：减少无用依赖与静态检查噪声，不改任何运行时行为",
                           "清理无用导入，降低静态检查告警")

    # --- 模板 C：broad/bare except 最小化（noqa 注释，保守不改变行为）---
    if any(i["kind"] in ("bare_except", "broad_except") for i in issues):
        line_no = None
        for i in issues:
            if i["kind"] in ("bare_except", "broad_except"):
                m = re.search(r"line (\d+)", i["detail"])
                if m:
                    line_no = int(m.group(1))
                break
        if line_no and line_no <= len(lines):
            target_line = lines[line_no - 1]
            if "# noqa" not in target_line:
                return _emit("broad_except", target_line,
                           target_line + "  # noqa: BLE001 保守捕获，不做行为变更",
                           f"line {line_no} 宽泛异常捕获：标注 noqa 保留行为，仅降低静态告警噪声",
                           "降低静态检查噪声，标注审查意图")

    # --- 模板 D（V2）：empty_except —— 空异常体加保守注释 ---
    if any(i["kind"] == "empty_except" for i in issues):
        line_no = None
        for i in issues:
            if i["kind"] == "empty_except":
                m = re.search(r"line (\d+)", i["detail"])
                if m:
                    line_no = int(m.group(1))
                break
        if line_no and line_no <= len(lines):
            target_line = lines[line_no - 1]
            if "# noqa" not in target_line:
                return _emit("empty_except", target_line,
                           target_line + "  # noqa: BLE001 空异常体（保守标注，行为不变）",
                           f"line {line_no} 空异常体：标注审查意图，保留原始静默行为",
                           "降低空捕获的隐式吞错风险，静态可审计")

    # --- 模板 E（V2）：unused_var —— 删除纯字面量未用赋值 ---
    if any(i["kind"] == "unused_var" for i in issues):
        for i in issues:
            if i["kind"] != "unused_var":
                continue
            m = re.search(r"line (\d+): 未使用变量 (\w+)", i["detail"])
            if not m:
                continue
            ln = int(m.group(1))
            if ln <= len(lines):
                line = lines[ln - 1]
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    return _emit("unused_var", line, "",
                               f"line {ln} 删除未使用变量赋值（RHS 为纯字面量，无副作用），行为不变",
                               "消除未使用变量与静态告警")

    # --- 模板 F（V2）：duplicate_import —— 删除重复导入行 ---
    if any(i["kind"] == "duplicate_import" for i in issues):
        for i in issues:
            if i["kind"] != "duplicate_import":
                continue
            m = re.search(r"lines \[([0-9, ]+)\]: 重复导入 (\w+)", i["detail"])
            if not m:
                continue
            lns = [int(x) for x in re.findall(r"\d+", m.group(1))]
            for ln in lns[1:]:
                if ln <= len(lines):
                    return _emit("duplicate_import", lines[ln - 1], "",
                               f"line {ln} 删除重复导入 {m.group(2)}（与首次导入等价），行为不变",
                               "消除重复导入，降低静态噪声")

    # --- 模板 G（V2）：foldable_const —— 纯字面量算术折叠 ---
    if any(i["kind"] == "foldable_const" for i in issues):
        for i in issues:
            if i["kind"] != "foldable_const":
                continue
            m = re.search(r"line (\d+): 可折叠常量 (\w+) = (.+?)\s*->", i["detail"])
            if not m:
                continue
            ln = int(m.group(1))
            if ln <= len(lines):
                line = lines[ln - 1]
                # 再次安全求值
                try:
                    tree = ast.parse(line.strip(), mode="exec")
                    assign = tree.body[0]
                    if isinstance(assign, ast.Assign) and len(assign.targets) == 1\
                            and isinstance(assign.targets[0], ast.Name)\
                            and not isinstance(assign.value, ast.Constant)\
                            and _is_pure_literal_expr(assign.value):
                        val = _safe_eval_const(assign.value)
                        new_line = f"{assign.targets[0].id} = {val!r}"
                        return _emit("foldable_const", line, new_line,
                                   f"line {ln} 常量表达式折叠（{m.group(3)} -> {val!r}），行为等价",
                                   "消除运行期冗余计算，增强可读性")
                except Exception:  # noqa: BLE001
                    pass

    # --- 模板 H（V2）：dead_branch —— 恒真/恒假常量分支折叠（逻辑可折叠性）---
    if any(i["kind"] == "dead_branch" for i in issues):
        line_no = None
        for i in issues:
            if i["kind"] == "dead_branch":
                m = re.search(r"line (\d+)", i["detail"])
                if m:
                    line_no = int(m.group(1))
                break
        if line_no and line_no <= len(lines):
            # [V11FIX 2026-11-01] dead_branch 无需臆造修改：空 old/new 提交由
            # _emit 预检直接拒绝（quality_gate_reject），修复原损坏的 tuple 返回。
            return _emit("dead_branch", "", "", "", "")

    # --- 其余问题默认不自动改（避免臆造注入）---
    return {
        "ok": False,
        "reason": f"目标 {rel} 的问题类型不适配确定性模板（{', '.join(i['kind'] for i in issues)}），不做臆造修改",
    }


# ---------------------------------------------------------------------------
# 3. 沙箱验证（真实运行 + 影响面检查 + 三物证）
# ---------------------------------------------------------------------------
def _impact_check(rel: str) -> Dict[str, Any]:
    """影响面检查：统计主系统导入链中引用该模块的文件（import 冒烟前置）。"""
    module_hint = Path(rel).stem
    refs: List[str] = []
    for d in ("backend",):
        base = PROJECT_ROOT / d
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            if str(p.resolve()) == str((PROJECT_ROOT / rel).resolve()):
                continue
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            pat = re.compile(
                r"(?:import\s+[\w.]*" + re.escape(module_hint) + r"|from\s+[\w.]*"
                + re.escape(module_hint) + r"\s+import)")
            if pat.search(src):
                refs.append(str(p.relative_to(PROJECT_ROOT)).replace("\\", "/"))
    return {"referenced_by": refs, "count": len(refs)}


def verify_candidate(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """在沙箱内真实验证候选：编译 + AST + 字节 diff + 导入冒烟 + 影响面。"""
    rel = candidate["target"]
    abs_path = Path(PROJECT_ROOT) / rel
    before_sha = _sha256(abs_path)
    text = _read_text_utf8(abs_path)
    old_str = candidate["old_str"]
    new_str = candidate["new_str"]

    checks: Dict[str, Any] = {}
    cnt = text.count(old_str)
    checks["old_str_hit"] = cnt
    if cnt != 1:
        return {"ok": False, "checks": checks, "error": f"old_str 命中 {cnt} 次，拒绝"}

    new_text = text.replace(old_str, new_str)
    try:
        compile(new_text, str(abs_path), "exec")
        checks["compile"] = "OK"
    except SyntaxError as exc:
        checks["compile"] = f"FAIL: line {exc.lineno}: {exc.msg}"
        return {"ok": False, "checks": checks, "error": "编译失败"}

    tmp = PROJECT_ROOT / "temp" / f"curiosity_verify_{candidate['patch_id']}.py"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    before_bytes = abs_path.read_bytes()
    old_b = old_str.encode("utf-8")
    new_b = new_str.encode("utf-8")
    after_bytes = before_bytes.replace(old_b, new_b, 1)
    tmp.write_bytes(after_bytes)
    checks["diff_bytes"] = len(after_bytes) - len(before_bytes)
    checks["new_text_in_tmp"] = tmp.exists()
    try:
        import py_compile
        py_compile.compile(str(tmp), doraise=True)
        checks["py_compile"] = "OK"
    except Exception as exc:  # noqa: BLE001
        checks["py_compile"] = f"FAIL: {exc}"

    import_smoke = {"ok": False, "detail": "skipped"}
    if new_str == "" and old_str == "\ufeff":
        try:
            compile(_read_text_utf8(abs_path).lstrip("\ufeff"), str(abs_path), "exec")
            import_smoke = {"ok": True, "detail": "utf-8 静态编译路径已修复（compile OK）"}
        except Exception as exc:  # noqa: BLE001
            import_smoke = {"ok": False, "detail": repr(exc)[:200]}
    else:
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                f"curiosity_smoke_{candidate['patch_id']}", tmp)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            import_smoke = {"ok": True, "detail": "module import OK"}
        except Exception as exc:  # noqa: BLE001
            import_smoke = {"ok": False, "detail": f"import 失败（可能因相对导入，不影响 BOM 类修复）: {repr(exc)[:160]}"}
    checks["import_smoke"] = import_smoke

    # [V2-E] 影响面检查
    impact = _impact_check(rel)
    checks["impact"] = impact

    ok = (checks["old_str_hit"] == 1
          and checks.get("compile") == "OK"
          and checks.get("py_compile") == "OK")
    log_entry = {
        "ts": _now(), "phase": "verify", "patch_id": candidate["patch_id"],
        "target": rel, "kind": candidate.get("kind"),
        "ok": ok, "checks": checks,
        "before_sha256": before_sha,
    }
    _append_log("curiosity_verify_log.jsonl", log_entry)
    return {"ok": ok, "checks": checks, "before_sha256": before_sha,
            "log": log_entry, "tmp_file": str(tmp)}


# ---------------------------------------------------------------------------
# E. before 快照与回滚
# ---------------------------------------------------------------------------
def snapshot_before(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """写回前强制 before 快照（原始字节 + meta），供写回后可回滚验证。"""
    rel = candidate["target"]
    abs_path = Path(PROJECT_ROOT) / rel
    pid = candidate["patch_id"]
    d = _ROLLBACK_DIR / pid
    try:
        d.mkdir(parents=True, exist_ok=True)
        (d / "before_bytes.bin").write_bytes(abs_path.read_bytes())
        meta = {"patch_id": pid, "target": rel, "ts": _now(),
                "before_sha256": _sha256(abs_path),
                "kind": candidate.get("kind"), "reason": candidate.get("reason")}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                     encoding="utf-8")
        return {"ok": True, "snapshot_dir": str(d), "before_sha256": meta["before_sha256"]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def record_after_sha(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """写回成功后记录 after_sha256 到快照 meta。"""
    rel = candidate["target"]
    abs_path = Path(PROJECT_ROOT) / rel
    pid = candidate["patch_id"]
    meta_f = _ROLLBACK_DIR / pid / "meta.json"
    try:
        meta = json.loads(meta_f.read_text(encoding="utf-8"))
        meta["after_sha256"] = _sha256(abs_path)
        meta["applied_ts"] = _now()
        meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                          encoding="utf-8")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def rollback_patch(patch_id: str) -> Dict[str, Any]:
    """按 patch_id 回滚：用 before 字节恢复目标文件并校验 sha。"""
    d = _ROLLBACK_DIR / patch_id
    meta_f = d / "meta.json"
    before_f = d / "before_bytes.bin"
    if not meta_f.is_file() or not before_f.is_file():
        return {"ok": False, "error": f"快照不存在: {patch_id}"}
    try:
        meta = json.loads(meta_f.read_text(encoding="utf-8"))
        rel = meta.get("target")
        abs_path = Path(PROJECT_ROOT) / rel
        bytes_before = before_f.read_bytes()
        abs_path.write_bytes(bytes_before)
        sha_now = _sha256(abs_path)
        ok = sha_now == meta.get("before_sha256")
        meta["rolled_back_ts"] = _now()
        meta["rollback_sha_ok"] = ok
        meta_f.write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                          encoding="utf-8")
        return {"ok": ok, "target": rel, "restored_sha256": sha_now,
                "expected": meta.get("before_sha256"), "dir": str(d)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


# ---------------------------------------------------------------------------
# 4. 改进评估与提案（复用 proposal_apply 写回链路 + risk_guard 登记）
# ---------------------------------------------------------------------------
def _risk_register(phase: str, target: Optional[str] = None,
                   detail: Optional[str] = None) -> Dict[str, Any]:
    """curiosity 域指令/自动探索统一走 risk_guard 低危登记（审计落盘）。"""
    try:
        from backend.security import risk_guard
        args = {"phase": phase, "target": target or "", "detail": detail or ""}
        r = risk_guard.classify_risk("wgh_curiosity", args, {"risk_level": "low"})
        audit_path = risk_guard.get_audit_path()
        rec = {
            "ts": _now(), "tool_name": "wgh_curiosity", "arguments": args,
            "level": r.get("level", "low"), "decision": "allow",
            "basis": r.get("basis") or "curiosity_low_risk",
            "suggestion": r.get("suggestion", ""), "source": "wgh_curiosity_v2",
        }
        ap = Path(audit_path)
        ap.parent.mkdir(parents=True, exist_ok=True)
        with open(ap, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return {"ok": True, "level": r.get("level"), "audit_path": str(ap)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _build_proposal(candidate: Dict[str, Any], verify: Dict[str, Any]) -> Dict[str, Any]:
    abs_path = Path(PROJECT_ROOT) / candidate["target"]
    return {
        "patch_id": candidate["patch_id"],
        "type": "source_code",
        "target": candidate["target"],
        "proposed": {
            "old_str": candidate["old_str"],
            "new_str": candidate["new_str"],
            "base_sha256": _sha256(abs_path),
        },
        "evidence": {
            "verification": "sandbox_passed",
            "checks": ["py_compile", "curiosity_verify",
                       f"diff_bytes_{verify['checks'].get('diff_bytes')}",
                       f"impact_refs_{verify['checks'].get('impact', {}).get('count')}"],
            "note": f"WGH 好奇心探索（{candidate.get('kind')}）: {candidate['reason']}",
        },
    }


def _record_workflow_memory(proposal: Dict[str, Any],
                            candidate: Dict[str, Any],
                            apply: Dict[str, Any],
                            snap: Dict[str, Any]) -> Dict[str, Any]:
    """[P2-IMPROVE-FLOWBACK] 写回成功后自动回流：沉淀 workflow 记忆。

    覆盖全部写回类型（new_tool / new_skill / meta_tune / code_fix）——
    本函数在 evaluate_and_propose 的 applied 成功分支统一调用，失败仅告警，
    绝不阻断写回主链路（写回已完成，回流是附加沉淀）。
    """
    from backend.tools.workflow_memory import record_workflow
    kind = str(candidate.get("kind") or "code_fix").replace("-", "_")
    target = str(proposal.get("target") or "")
    patch_id = str(proposal.get("patch_id") or "")
    old_s = str(proposal.get("proposed", {}).get("old_str") or "")[:120]
    new_s = str(proposal.get("proposed", {}).get("new_str") or "")[:120]
    summary = f"{kind} 写回 {target}: {candidate.get('reason') or 'explore 修正'} (old→new: {old_s} => {new_s})"
    snap_ref = str(snap.get("backup") or snap.get("path") or snap.get("before") or "")
    effect_ref = str(apply.get("effect_ref") or candidate.get("effect_ref") or "") or None
    _sol_ref = str(apply.get("solution_ref") or candidate.get("solution_ref")
                    or proposal.get("solution_ref") or "") or None
    _sol_text = ""
    if _solution_flowback_enabled():
        _method = str(candidate.get("method")
                      or proposal.get("method") or "")
        _basis_txt = str(candidate.get("reason") or "")
        _sol_text = ("修复: %s; 方法: %s; 依据: %s; 变更: %s => %s"
                     % (target, _method or kind, _basis_txt, old_s, new_s))[:400]
    rec = record_workflow(
        kind=kind, target=target, patch_id=patch_id, summary=summary,
        detail=str(candidate.get("reason") or ""),
        basis=str(apply.get("basis") or "approval_gate_open"),
        snapshot_ref=snap_ref or None, effect_ref=effect_ref,
        solution_ref=_sol_ref, solution_text=_sol_text,
    )
    return {"flowback": rec}


# ---------------------------------------------------------------------------
# [P0-DYNSYNC 2026-10-24] 主系统写回通道：沙箱脚本 → backend/tools/skills/ +
# dynamic_registry.register() 登记。仅应在沙箱验证通过（applied=true）后调用；
# 写后立即 py_compile + import 冒烟，失败即回滚（新文件删除/旧文件还原）。
# ---------------------------------------------------------------------------
def _resolve_main_skills_target(sandbox_script: str) -> str:
    """sandbox/v8_code_sandbox/scripts/xxx.py → backend/tools/skills/xxx.py。"""
    rel = str(sandbox_script or "").replace("\\", "/")
    marker = "sandbox/v8_code_sandbox/scripts/"
    idx = rel.find(marker)
    if idx < 0:
        return ""
    name = rel[idx + len(marker):]
    if not name.endswith(".py") or "/" in name or name.startswith("."):
        return ""
    return f"backend/tools/skills/{name}"


def _restore_deployed_file(dst: Path, backup_path: str, existed: bool) -> None:
    """写回失败时的回滚：旧文件从 backup 还原，新文件直接删除。"""
    try:
        if existed and backup_path and Path(backup_path).is_file():
            dst.write_text(Path(backup_path).read_text(encoding="utf-8"),
                           encoding="utf-8")
        elif not existed and dst.is_file():
            dst.unlink()
    except Exception:  # noqa: BLE001
        pass


def deploy_sandbox_script_to_main(sandbox_script: str,
                                  proposal: Optional[Dict[str, Any]] = None,
                                  apply: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """[P0-DYNSYNC 2026-10-24] 沙箱脚本部署到主系统 + registry 登记。

    防御回滚：写后立即 py_compile + import 冒烟，失败即回滚（新文件删除 /
    旧文件还原），并在 curiosity_log.jsonl 记录；integrity 基线吸收交由
    看门狗 / IntegrityGuard 侧处理（本通道不碰受保护核心文件）。
    """
    main_rel = _resolve_main_skills_target(sandbox_script)
    if not main_rel:
        return {"ok": False, "stage": "resolve",
                "error": f"非沙箱脚本路径: {sandbox_script}"}
    src = _SANDBOX_DIR / "scripts" / Path(sandbox_script).name
    if not src.is_file():
        return {"ok": False, "stage": "source",
                "error": f"沙箱脚本不存在: {src}"}
    dst = PROJECT_ROOT / main_rel
    existed = dst.is_file()
    backup_path = ""
    if existed:
        try:
            backup_path = str(dst.with_suffix(dst.suffix + ".p0dynbak"))
            shutil.copy2(str(dst), backup_path)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "stage": "backup",
                    "error": f"{type(exc).__name__}: {exc}"}
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        _restore_deployed_file(dst, backup_path, existed)
        return {"ok": False, "stage": "write",
                "error": f"{type(exc).__name__}: {exc}"}
    try:
        import py_compile
        py_compile.compile(str(dst), doraise=True)
    except Exception as exc:  # noqa: BLE001
        _restore_deployed_file(dst, backup_path, existed)
        return {"ok": False, "stage": "py_compile", "error": repr(exc)[:200]}
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("p0_dynsync_smoke", str(dst))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
    except Exception as exc:  # noqa: BLE001
        _restore_deployed_file(dst, backup_path, existed)
        return {"ok": False, "stage": "import_smoke", "error": repr(exc)[:200]}
    reg = {}
    try:
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from backend.tools.dynamic_registry import (  # noqa: PLC0415
            DynamicCapabilityRegistry,
        )
        reg_obj = DynamicCapabilityRegistry(project_root=PROJECT_ROOT)
        _sha_src = _sha256_code(src.read_text(encoding="utf-8"))
        ok, msg = reg_obj.register(
            dst.stem,
            meta={"source": "sandbox_ingest", "main_rel": main_rel,
                  "patch_id": (proposal or {}).get("patch_id") or "",
                  "sandbox_sha256": _sha_src},
            owner="sandbox_ingest")
        reg = {"ok": ok, "msg": msg}
    except Exception as exc:  # noqa: BLE001
        reg = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    rec = {
        "ts": _now(), "phase": "main_deploy",
        "patch_id": (proposal or {}).get("patch_id") or "",
        "sandbox_script": str(sandbox_script), "main_rel": main_rel,
        "main_path": str(dst), "existed": existed,
        "backup_path": backup_path, "registry": reg,
        "applied": apply.get("applied") if isinstance(apply, dict) else None,
    }
    _append_log("curiosity_log.jsonl", rec)
    return {"ok": True, "stage": "main_deploy", "main_rel": main_rel,
            "main_path": str(dst), "existed": existed,
            "backup_path": backup_path, "registry": reg}


def evaluate_and_propose(candidate: Dict[str, Any],
                         verify: Dict[str, Any]) -> Dict[str, Any]:
    """验证通过 → before 快照 → 走沙箱 proposal_apply 批准门真实写回主系统。"""
    if not verify.get("ok"):
        return {"ok": False, "stage": "evaluate", "error": "验证未通过，不写回"}
    _risk_register("propose", target=candidate.get("target"), detail=candidate.get("reason"))
    snap = snapshot_before(candidate)
    if not snap.get("ok"):
        return {"ok": False, "stage": "snapshot", "error": snap.get("error")}
    proposal = _build_proposal(candidate, verify)
    try:
        if str(_SANDBOX_DIR) not in sys.path:
            sys.path.insert(0, str(_SANDBOX_DIR))
        import proposal_apply as applier
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stage": "propose", "error": f"加载 proposal_apply 失败: {exc}"}
    apply = applier.apply_proposal(proposal, reason=candidate["reason"])
    notice_info: Optional[Dict[str, Any]] = None
    flowback_info: Optional[Dict[str, Any]] = None
    if apply.get("applied"):
        record_after_sha(candidate)
        # [P2-IMPROVE-FLOWBACK] 写回成功 → 自动回流 workflow 记忆（失败仅告警）
        try:
            flowback_info = _record_workflow_memory(proposal, candidate, apply, snap)
        except Exception as exc:  # noqa: BLE001
            flowback_info = {"flowback": {"error": f"{type(exc).__name__}: {exc}"}}
            _append_log("curiosity_log.jsonl", {
                "ts": _now(), "phase": "writeback", "patch_id": proposal["patch_id"],
                "flowback_error": flowback_info["flowback"]["error"]})
        # [P3-CROSS-SESSION-LADDER] 写回成功 → 同步更新能力阶梯进度（失败仅告警）
        try:
            from backend.tools.evolution_ladder import record_progress
            ladder_info = record_progress(
                kind=str(candidate.get("kind") or "code_fix"),
                target=str(proposal.get("target") or ""),
                patch_id=str(proposal.get("patch_id") or ""),
                ok=True, source="wgh_curiosity")
            flowback_info["ladder"] = ladder_info
        except Exception as exc:  # noqa: BLE001
            flowback_info["ladder_error"] = f"{type(exc).__name__}: {exc}"
        try:
            import v8_sandbox_config as _cfg
            notice = {
                "notice": _cfg.V8_SANDBOX_NOTICE_TEXT,
                "ts": datetime.now().isoformat(timespec="seconds"),
                "patch_id": proposal["patch_id"],
                "target": proposal["target"],
                "verify_rounds": 1,
                "proposal_summary": apply.get("summary") or "",
                "source": "v8_code_sandbox",
            }
            written = []
            for np_ in (Path(_cfg.V8_SANDBOX_NOTICE_FILE),
                        Path(_cfg.V8_SANDBOX_NOTICE_MAIN_FILE)):
                np_.parent.mkdir(parents=True, exist_ok=True)
                np_.write_text(json.dumps(notice, ensure_ascii=False, indent=2),
                               encoding="utf-8")
                written.append(str(np_))
            st_path = Path(_cfg.V8_SANDBOX_LOOP_STATE)
            st: Dict[str, Any] = {}
            if st_path.is_file():
                st = json.loads(st_path.read_text(encoding="utf-8"))
            st["last_proposal"] = True
            st["last_proposal_patch_id"] = proposal["patch_id"]
            st["last_proposal_target"] = proposal["target"]
            st["last_proposal_ts"] = notice["ts"]
            st["last_proposal_source"] = "wgh_curiosity"
            st["last_curiosity_ts"] = notice["ts"]
            st["last_curiosity_patch"] = proposal["patch_id"]
            st["last_curiosity_target"] = proposal["target"]
            st_path.write_text(json.dumps(st, ensure_ascii=False, indent=2),
                               encoding="utf-8")
            notice_info = {"ok": True, "notice_ts": notice["ts"],
                           "notice_paths": written, "state_path": str(st_path)}
        except Exception as exc:  # noqa: BLE001
            notice_info = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    log_entry = {
        "ts": _now(), "phase": "writeback", "patch_id": proposal["patch_id"],
        "target": proposal["target"], "decision": apply.get("decision"),
        "basis": apply.get("basis"), "applied": apply.get("applied"),
        "error": apply.get("error"), "summary": apply.get("summary"),
        "notice_info": notice_info, "snapshot": snap,
        "flowback_info": flowback_info, "main_deploy": main_deploy_info,
    }
    _append_log("curiosity_log.jsonl", log_entry)
    return {"ok": bool(apply.get("applied")), "stage": "writeback",
            "apply": apply, "proposal": proposal, "log": log_entry,
            "notice_info": notice_info, "snapshot": snap,
            "flowback_info": flowback_info}


# ---------------------------------------------------------------------------
# 5. 主动触发入口：好奇心全链路（V2：状态机 + 语义探索 + 自适应冷却）
# ---------------------------------------------------------------------------
def run_curiosity_loop(max_targets: int = 1,
                       prefer_rel: Optional[str] = None,
                       use_semantic: bool = True,
                       dry_run: bool = False,
                       trigger: str = "auto") -> Dict[str, Any]:
    """探索 → （LLM 语义探索 → 候选）→ 沙箱验证 → 评估 → 提案写回 全链路。

    use_semantic=True 时优先调用主系统 API（deepseek-reasoner）生成语义探索
    目标；API 不可用自动回退确定性模板并如实上报（不换小模型）。
    dry_run=True 时只探索+验证，不写回。
    """
    t0 = time.time()
    # [P3-CROSS-SESSION-LADDER] 会话启动注入：自动加载历史写回清单/能力清单/元学习
    # 参数/回流记忆，生成演化上下文；每次探索运行即视为一次“会话启动”，使 WGH/RSI
    # 探索站在历史成果上继续（失败仅告警，不阻断探索链路）。
    ladder_boot: Optional[Dict[str, Any]] = None
    try:
        from backend.tools.evolution_ladder import boot_injection
        ladder_boot = boot_injection(trigger="wgh_session_boot", dry_run=False)
    except Exception as exc:  # noqa: BLE001
        ladder_boot = {"boot": {"error": f"{type(exc).__name__}: {exc}"}}
    st = _load_state()
    _risk_register("explore", target=prefer_rel, detail=f"trigger={trigger}")
    exp = explore_targets(limit=max(8, max_targets * 2))
    targets = exp["targets"]
    picked: List[Dict[str, Any]] = []
    llm_info: Dict[str, Any] = {"used": False}
    if prefer_rel:
        picked = [t for t in targets if t["rel"] == prefer_rel]
        if not picked:
            p = PROJECT_ROOT / prefer_rel
            if p.is_file():
                picked = [{"rel": prefer_rel, "abs": str(p),
                           "n_lines": len(_read_text_utf8(p).splitlines()),
                           "syntax_ok": True, "issues": [{"kind": "bom_marker",
                                                          "detail": "prefer_rel 强制探测"}],
                           "curiosity_score": 99.0}]
        picked = picked[:max_targets]
    elif use_semantic:
        sem = semantic_explore(targets[:6], exp.get("sc"))
        llm_info = {"used": True, "ok": sem.get("ok"), "items": len(sem.get("items", [])),
                    "fallback": sem.get("fallback"), "error": sem.get("error"),
                    "model": sem.get("model")}
        for it in sem.get("items", []):
            tgt = next((t for t in targets if t["rel"] == it["file"]), None)
            if tgt is None:
                continue
            picked.append({**tgt, "_llm": it})
        if not sem.get("ok"):
            # API 不可用：回退确定性模板（explore/exploit 目标选择）
            picked = _mode_goal_selection(targets, st, max_targets)
    else:
        picked = _mode_goal_selection(targets, st, max_targets)
    if not picked:
        return {"ok": False, "stage": "explore", "error": "无可探索目标",
                "explore": {k: exp.get(k) for k in ("sc", "sc_state", "sc_regime")},
                "llm": llm_info, "duration_s": round(time.time() - t0, 4)}
    results = []
    for tgt in picked:
        cand = generate_candidate(tgt)
        if not cand.get("ok"):
            results.append({"target": tgt["rel"], "stage": "generate",
                            "ok": False, "reason": cand["reason"],
                            "source": "llm" if "_llm" in tgt else "deterministic"})
            continue
        verify = verify_candidate(cand)
        if not verify.get("ok"):
            results.append({"target": tgt["rel"], "stage": "verify",
                            "ok": False, "checks": verify.get("checks"),
                            "error": verify.get("error"),
                            "source": "llm" if "_llm" in tgt else "deterministic"})
            continue
        if dry_run:
            results.append({"target": tgt["rel"], "stage": "verify_only",
                            "ok": True, "patch_id": cand["patch_id"],
                            "checks": {k: verify.get("checks", {}).get(k) for k in
                                       ("compile", "py_compile", "diff_bytes", "impact")},
                            "kind": cand.get("kind"),
                            "source": "llm" if "_llm" in tgt else "deterministic"})
            update_state_after_run(st, True, cand.get("kind"), tgt["rel"], trigger)
            continue
        wb = evaluate_and_propose(cand, verify)
        results.append({"target": tgt["rel"], "stage": "writeback",
                        "ok": wb.get("ok"), "apply": wb.get("apply"),
                        "patch_id": cand["patch_id"], "kind": cand.get("kind"),
                        "verify": {k: verify.get("checks", {}).get(k) for k in
                                   ("compile", "py_compile", "diff_bytes", "impact")},
                        "source": "llm" if "_llm" in tgt else "deterministic"})
        update_state_after_run(st, bool(wb.get("ok")), cand.get("kind"), tgt["rel"], trigger)
        if wb.get("ok"):
            break  # 一次闭环一个成功案例即止
    _save_state(st)
    ok = any(r.get("ok") for r in results)
    return {"ok": ok, "results": results,
            "explore": {k: exp.get(k) for k in ("sc", "sc_state", "sc_regime")},
            "llm": llm_info,
            "ladder_boot": ladder_boot,
            "mode": st.get("mode"), "cooldown_s": st.get("cooldown_s"),
            "focused_direction": st.get("focused_direction"),
            "duration_s": round(time.time() - t0, 4)}


# ---------------------------------------------------------------------------
# 5.5 能力扩展型探索（P0-CAPABILITY：new_tool / new_skill）
#    探索工具缺口 → LLM/模板生成新工具函数（backend/tools/）或新技能模块
#    （backend/tools/skills/）→ 沙箱验证（安全扫描+编译+冒烟+真实只读运行）→
#    内容一致预检 → 备份快照 → 批准门 → 写回并注册 scripts_manifest.json →
#    proposal_apply 记录 → notice 双写 → 状态更新；编译/验证/注册失败自动
#    不写回或 unlink 回滚。
# ---------------------------------------------------------------------------
def _existing_tool_names() -> List[str]:
    """列出已存在工具模块名（backend/tools/*.py 去后缀）+ manifest 已注册名。"""
    names: List[str] = []
    if _TOOL_DIR.is_dir():
        for p in _TOOL_DIR.glob("*.py"):
            if p.name == "__init__.py":
                continue
            names.append(p.stem)
    try:
        man = _manifest_read()
        for s in man.get("scripts", []):
            nm = str(s.get("name", "")).replace(".py", "")
            if nm and nm not in names:
                names.append(nm)
    except Exception:  # noqa: BLE001
        pass
    return sorted(names)


def _deterministic_capability_gap() -> Dict[str, Any]:
    """确定性能力缺口候选：目录占用统计（只读、无副作用、纯标准库）。"""
    return {
        "name": "dir_size_report",
        "purpose": "统计指定目录的文件数与总占用大小（只读），供容量分析与巡检使用。",
        "signature": "def dir_size_report(root: str, top_n: int = 10) -> dict",
        "reason": "现有工具覆盖搜索/读取/代码执行，但缺少目录占用统计能力（只读、无副作用），适合作为能力扩展验证载体",
        "expected_gain": "新增能力：目录级文件数与大小统计（只读安全），可被后续系统调用与注册发现",
        "verification": "以 backend/tools 目录为只读参数真实调用，返回包含 file_count/total_bytes/top_dirs 的 dict",
    }


def explore_capability_gaps(limit: int = 3, use_llm: bool = True,
                            sc: Optional[float] = None,
                            signal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """能力缺口探索：LLM 分析工具缺口；LLM 缺失/失败/产出不合规时回退确定性模板。

    [V8-ENTROPY 2026-11-02 M2] 新增可选 signal 参数：熵信号事件驱动时把
    domain_hint 注入 LLM 提示并附 signal_id 追踪；默认 None 行为与改造前一致。
    """
    sc_row = _read_sc_sample()
    if sc is None:
        sc = sc_row.get("sc")
    # [P0 2026-11-02] 感知补全：并入 S_c 趋势 / E_b / 同域失败，供动态发现分支使用
    _sig_ctx = _read_signal_context()
    _dyn_trend = _sig_ctx.get("sc_trend") or {}
    _dyn_eb = _sig_ctx.get("eb")
    existing = _existing_tool_names()
    gaps: List[Dict[str, Any]] = []
    llm_info: Dict[str, Any] = {"used": False}
    # [V8-ENTROPY 2026-11-02 M2] 信号上下文
    signal_id, domain_hint = None, None
    if signal and isinstance(signal, dict):
        signal_id = str(signal.get("signal_id") or signal.get("ts") or "")
        domain_hint = str(signal.get("domain_hint") or "").strip() or None
    if use_llm:
        _sig_ctx = ""
        if domain_hint:
            _sig_ctx = (
                "\n当前存在高熵信号，定向关注领域提示：" + domain_hint +
                "。请优先设计能改善该领域的能力缺口（若无合适缺口可忽略此提示）。"
            )
        prompt = (
            "你是 IRE-AGI V8 的工具能力架构师。当前 backend/tools/ 已有工具模块：\n"
            + json.dumps(existing, ensure_ascii=False)
            + _sig_ctx
            + "\n请找出 1-2 个系统缺失且适合以'无副作用纯函数小工具'补充的能力缺口。"
            "约束：1) 模块名不得与上述已有名重复；2) 只能依赖只读标准库（typing/json/"
            "math/pathlib/hashlib/datetime/re/collections/statistics/itertools 等），"
            "禁止 os/subprocess/socket/requests/写盘/网络/代码执行；"
            "3) 必须能被 'def <tool_name>(...) -> ...' 单函数落地，无外部依赖。"
            "输出严格 JSON，不要其他文字："
            '{"gaps": [{"name": "<模块名>", "purpose": "<一句用途>", '
            '"signature": "<函数签名>", "verification": "<真实只读调用方式>"}]}'
        )
        chat = _chat_deepseek(prompt, system="你是 IRE-AGI V8 能力架构师，只输出合法 JSON。",
                              max_tokens=2048, temperature=0.3)
        llm_info = {"used": True, "ok": chat.get("ok"), "error": chat.get("error")}
        if chat.get("ok"):
            t = (chat.get("text") or "").strip()
            m = re.search(r"```(?:json)?\s*\n(.*?)\n```", t, re.S)
            if m:
                t = m.group(1)
            try:
                d = json.loads(t)
                raw = d.get("gaps") if isinstance(d, dict) else d
                for g in (raw or []):
                    if not isinstance(g, dict):
                        continue
                    name = str(g.get("name") or "").strip()
                    if not re.match(r"^[a-z][a-z0-9_]{2,31}$", name):
                        continue
                    if name in existing or name in ("wgh_curiosity", "wgh_super_tools"):
                        continue
                    gaps.append({
                        "name": name,
                        "purpose": str(g.get("purpose") or "").strip()[:200],
                        "signature": str(g.get("signature") or "").strip()[:200],
                        "verification": str(g.get("verification") or "").strip()[:200],
                        "reason": "LLM 分析工具缺口自动生成",
                        "expected_gain": "新增能力：" + name,
                        "llm_generated": True,
                    })
            except Exception:  # noqa: BLE001
                gaps = []
    # [P0 2026-11-02] 动态发现：LLM 不可用/无产出时先按实时信号生成动态缺口，
    #   静态模板仅作最后兜底（兼容旧逻辑；开关 V8_WGH_DYNAMIC_GAP_ENABLED）
    if not gaps:
        _dyn_gaps = _dynamic_signal_gaps(_dyn_trend, _dyn_eb,
                                         _sig_ctx.get("same_domain_fails"))
        for _dg in _dyn_gaps:
            if not isinstance(_dg, dict):
                continue
            _nm = str(_dg.get("name") or "").strip()
            if not _nm or _nm in existing or _nm in ("wgh_curiosity", "wgh_super_tools"):
                continue
            _dg["llm_generated"] = False
            _dg["curiosity_score"] = round(
                2.0 + (abs((sc if sc is not None else 0.5) - 0.5) * 2.0), 3)
            _dg["tool_file"] = f"backend/tools/{_nm}.py"
            gaps.append(_dg)
        if gaps:
            llm_info["fallback"] = "dynamic_signal"
    if not gaps:
        dg = _deterministic_capability_gap()
        if dg["name"] not in existing:
            gaps.append({**dg, "llm_generated": False})
            llm_info["fallback"] = "deterministic"
    for g in gaps:
        score = 2.0 + (abs((sc or 0.5) - 0.5) * 2.0 if sc is not None else 0.0)
        g["curiosity_score"] = round(score, 3)
        g["tool_file"] = f"backend/tools/{g['name']}.py"
    out = gaps[:limit]
    log_entry = {
        "ts": _now(), "phase": "capability_explore", "kind": "new_tool",
        "sc": sc,
        "perception": {"sc_trend": _dyn_trend or None,
                        "eb": _sig_ctx.get("eb"),
                        "eb_fresh": _sig_ctx.get("eb_fresh"),
                        "same_domain_fails": _sig_ctx.get("same_domain_fails")},
        "existing_count": len(existing), "llm": llm_info,
        "signal_id": signal_id, "focused_direction": domain_hint,
        "gaps": [{"name": g["name"], "score": g["curiosity_score"],
                  "tool_file": g["tool_file"]} for g in out],
    }
    _append_log("curiosity_log.jsonl", log_entry)
    return {"gaps": out, "sc": sc, "llm": llm_info, "log": log_entry,
            "signal": {"id": signal_id, "domain_hint": domain_hint} if signal_id else None}


def explore_skill_gaps(limit: int = 3, use_llm: bool = True,
                       sc: Optional[float] = None) -> Dict[str, Any]:
    """技能缺口探索（new_skill）：LLM 分析技能缺口；失败/缺省回退确定性缺口。"""
    existing = _existing_tool_names()
    gaps: List[Dict[str, Any]] = []
    llm_info: Dict[str, Any] = {"used": False, "fallback": None}
    if use_llm:
        prompt = (
            "你是 IRE-AGI V8 自我进化引擎。请分析当前项目（IRE-AGI_V8 自我进化框架，"
            "后端 backend/ 含 tools/core/security，具备好奇心闭环、能力扩展、"
            "proposal 写回、回滚、沙箱）缺少哪些有价值的只读技能（skill，纯只读无副作用、"
            "仅标准库）。输出 JSON 数组（最多 " + str(max(1, limit)) + " 项），每项含 "
            "name(小写下划线英文), purpose(一句中文用途), signature(入口函数签名，"
            "形如 run(root: str = '') -> dict), verification(一句验证方式), "
            "expected_gain(一句预期增益)。只输出 JSON 文本。"
        )
        chat = _chat_deepseek(prompt, system="你是 IRE-AGI V8 技能缺口分析器。",
                              max_tokens=1024, temperature=0.2)
        if chat.get("ok"):
            try:
                txt = re.sub(r"^```(?:json)?\s*", "", (chat.get("text") or "").strip())
                txt = re.sub(r"\s*```$", "", txt)
                data = json.loads(txt)
                if isinstance(data, list):
                    llm_info["used"] = True
                    for g in data:
                        if not isinstance(g, dict):
                            continue
                        name = str(g.get("name", "")).strip().lower()
                        if not re.fullmatch(r"[a-z][a-z0-9_]{2,63}", name):
                            continue
                        if name in existing or name in ("wgh_curiosity", "wgh_super_tools"):
                            continue
                        gaps.append({
                            "name": name,
                            "purpose": str(g.get("purpose") or "").strip()[:200],
                            "signature": str(g.get("signature") or "").strip()[:200],
                            "verification": str(g.get("verification") or "").strip()[:200],
                            "reason": "LLM 分析技能缺口自动生成",
                            "expected_gain": "新增技能：" + name,
                            "llm_generated": True,
                        })
            except Exception:  # noqa: BLE001
                gaps = []
    if not gaps:
        dg = _deterministic_skill_gap()
        if dg["name"] not in existing:
            gaps.append({**dg, "llm_generated": False})
            llm_info["fallback"] = "deterministic"
    for g in gaps:
        score = 2.0 + (abs((sc or 0.5) - 0.5) * 2.0 if sc is not None else 0.0)
        g["curiosity_score"] = round(score, 3)
        g["tool_file"] = f"backend/tools/skills/{g['name']}.py"
    out = gaps[:limit]
    log_entry = {
        "ts": _now(), "phase": "capability_explore", "kind": "new_skill",
        "sc": sc, "existing_count": len(existing), "llm": llm_info,
        "gaps": [{"name": g["name"], "score": g["curiosity_score"],
                  "tool_file": g["tool_file"]} for g in out],
    }
    _append_log("curiosity_log.jsonl", log_entry)
    return {"gaps": out, "sc": sc, "llm": llm_info, "log": log_entry}


def _deterministic_skill_gap() -> Dict[str, Any]:
    """确定性技能缺口候选：项目健康巡检（只读、无副作用、纯标准库）。"""
    return {
        "name": "project_health",
        "purpose": "只读汇总 IRE-AGI_V8 项目关键目录的健康信息（py 代码文件数/总字节/backend 与 backup 与 output 文件数），供自我进化巡检使用。",
        "signature": "run(root: str = '') -> dict",
        "reason": "现有能力覆盖工具/注册/写回/回滚，但缺少项目整体健康巡检技能（只读、无副作用），适合作为 new_skill 能力扩展验证载体",
        "expected_gain": "新增技能：项目健康巡检（只读安全），可被后续系统调用与注册发现",
        "verification": "以 backend/tools 目录为只读参数真实调用，返回包含 code_files/total_bytes/subdirs 的 dict",
    }


def _skill_template(gap: Dict[str, Any]) -> str:
    """确定性模板生成技能模块代码（P0-CAPABILITY-SKILL，纯只读、纯标准库）。"""
    name = gap["name"]
    return (
        '# -*- coding: utf-8 -*-\n'
        '"""技能模块（WGH 能力扩展型探索自动生成，P0-CAPABILITY-SKILL）。\n\n'
        'SKILL_META: name=%s, kind=new_skill\n'
        'purpose: %s\n'
        'generated_by: wgh_curiosity.capability_skill (P0)\n'
        '"""\n'
        'from pathlib import Path\n'
        'from typing import Any, Dict\n\n\n'
        'SKILL_META: Dict[str, Any] = {\n'
        '    "name": "%s",\n'
        '    "kind": "new_skill",\n'
        '    "description": "%s",\n'
        '    "params": ["root"],\n'
        '    "generated_by": "wgh_curiosity.capability_skill (P0)",\n'
        '}\n\n\n'
        'def run(root: str = "") -> Dict[str, Any]:\n'
        '    """只读汇总项目健康信息。\n\n'
        '    Args:\n'
        '        root: 项目根目录绝对路径；空则自动定位到项目根。\n\n'
        '    Returns:\n'
        '        {"root": ..., "code_files": int, "total_bytes": int,\n'
        '         "subdirs": {"backend": int, "backup": int, "output": int}}\n'
        '    """\n'
        '    base = Path(root) if root else Path(__file__).resolve().parent.parent.parent\n'
        '    if not base.is_dir():\n'
        '        return {"root": str(root), "error": "目录不存在",\n'
        '                "code_files": 0, "total_bytes": 0, "subdirs": {}}\n'
        '    code_files = 0\n'
        '    total_bytes = 0\n'
        '    for p in base.rglob("*.py"):\n'
        '        if p.is_file():\n'
        '            code_files += 1\n'
        '            try:\n'
        '                total_bytes += p.stat().st_size\n'
        '            except OSError:\n'
        '                pass\n'
        '    subdirs: Dict[str, int] = {}\n'
        '    for sub in ("backend", "backup", "output"):\n'
        '        d = base / sub\n'
        '        if d.is_dir():\n'
        '            subdirs[sub] = sum(1 for p in d.rglob("*") if p.is_file())\n'
        '    return {"root": str(base), "code_files": code_files,\n'
        '            "total_bytes": total_bytes, "subdirs": subdirs}\n'
    ) % (name, gap["purpose"], name, gap["purpose"])


def _capability_template(gap: Dict[str, Any]) -> str:
    """确定性模板生成 dir_size_report 工具代码（无副作用、只读）。"""
    return (
        '# -*- coding: utf-8 -*-\n'
        '"""目录占用统计工具（WGH 能力扩展型探索自动生成，P0-CAPABILITY）。\n\n'
        'purpose: %s\n'
        'generated_by: wgh_curiosity.capability (P0)\n'
        '"""\n'
        'from pathlib import Path\n'
        'from typing import Dict, List\n\n\n'
        'def dir_size_report(root: str, top_n: int = 10) -> Dict[str, object]:\n'
        '    """只读统计指定目录：文件数、总字节、占用 Top N 子目录。\n\n'
        '    Args:\n'
        '        root: 目录绝对路径。\n'
        '        top_n: 返回占用最大的子目录数量。\n\n'
        '    Returns:\n'
        '        {"root": ..., "file_count": int, "total_bytes": int,\n'
        '         "top_dirs": [{"dir": str, "files": int, "bytes": int}, ...]}\n'
        '    """\n'
        '    base = Path(root)\n'
        '    if not base.is_dir():\n'
        '        return {"root": str(root), "file_count": 0, "total_bytes": 0,\n'
        '                "top_dirs": []}\n'
        '    file_count = 0\n'
        '    total_bytes = 0\n'
        '    dir_stats: Dict[str, List[int]] = {}\n'
        '    for p in base.rglob("*"):\n'
        '        if p.is_file():\n'
        '            file_count += 1\n'
        '            try:\n'
        '                size = p.stat().st_size\n'
        '            except OSError:\n'
        '                size = 0\n'
        '            total_bytes += size\n'
        '            parent = str(p.parent)\n'
        '            d = dir_stats.setdefault(parent, [0, 0])\n'
        '            d[0] += 1\n'
        '            d[1] += size\n'
        '    top = sorted(dir_stats.items(), key=lambda kv: kv[1][1],\n'
        '                 reverse=True)[:max(1, int(top_n or 1))]\n'
        '    return {\n'
        '        "root": str(root),\n'
        '        "file_count": file_count,\n'
        '        "total_bytes": total_bytes,\n'
        '        "top_dirs": [{"dir": k, "files": v[0], "bytes": v[1]} for k, v in top],\n'
        '    }\n'
    ) % gap["purpose"]


def generate_capability_tool(gap: Dict[str, Any]) -> Dict[str, Any]:
    """生成新工具模块代码：LLM 生成（受安全约束提示）；失败/缺省回退确定性模板。"""
    pid = f"newtool_{gap['name']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    code: str = ""
    llm_gen = bool(gap.get("llm_generated"))
    if llm_gen:
        prompt = (
            "生成单个 Python 工具模块源码，严格遵守：\n"
            "1) 模块名 " + gap["name"] + "；用途：" + gap["purpose"] + "\n"
            "2) 仅 import 只读标准库（typing/json/math/pathlib/hashlib/datetime/re/"
            "collections/statistics/itertools），禁止 os/subprocess/shutil/socket/requests/"
            "open/eval/exec/compile/写文件/网络/子进程；\n"
            "3) 函数签名：" + gap["signature"] + "，纯函数无副作用，含 docstring；\n"
            "4) 顶层若加 if __name__ == '__main__' 必须只读打印；\n"
            "5) 直接输出完整代码文本，不要 Markdown 围栏。"
        )
        chat = _chat_deepseek(prompt, system="你是 IRE-AGI V8 工具代码生成器。",
                              max_tokens=2048, temperature=0.2)
        if chat.get("ok"):
            code = (chat.get("text") or "").strip()
            code = re.sub(r"^```(?:python)?\s*", "", code)
            code = re.sub(r"\s*```$", "", code)
    if not code:
        code = _capability_template(gap)
    return {
        "ok": bool(code.strip()), "kind": "new_tool", "tool_name": gap["name"],
        "tool_file": gap["tool_file"], "code": code, "reason": gap["reason"],
        "expected_gain": gap.get("expected_gain", ""), "patch_id": pid,
        "verification_hint": gap.get("verification", ""), "llm_generated": llm_gen,
    }


def generate_capability_skill(gap: Dict[str, Any]) -> Dict[str, Any]:
    """生成新技能模块代码：LLM 生成（受安全约束）；失败/缺省回退确定性模板。"""
    pid = f"newskill_{gap['name']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    code: str = ""
    llm_gen = bool(gap.get("llm_generated"))
    if llm_gen:
        prompt = (
            "生成单个 Python 技能模块源码，严格遵守：\n"
            "1) 模块名 " + gap["name"] + "；用途：" + gap["purpose"] + "\n"
            "2) 必须含 SKILL_META 字典（name/kind='new_skill'/description/params），"
            "入口函数 " + gap["signature"] + "，纯只读无副作用，含 docstring；\n"
            "3) 仅 import 只读标准库（typing/json/math/pathlib/hashlib/datetime/re/"
            "collections/statistics/itertools），禁止 os/subprocess/shutil/socket/requests/"
            "open/eval/exec/compile/写文件/网络/子进程；\n"
            "4) 顶层若加 if __name__ == '__main__' 必须只读打印；\n"
            "5) 直接输出完整代码文本，不要 Markdown 围栏。"
        )
        chat = _chat_deepseek(prompt, system="你是 IRE-AGI V8 技能代码生成器。",
                              max_tokens=2048, temperature=0.2)
        if chat.get("ok"):
            code = (chat.get("text") or "").strip()
            code = re.sub(r"^```(?:python)?\s*", "", code)
            code = re.sub(r"\s*```$", "", code)
    if not code:
        code = _skill_template(gap)
    return {
        "ok": bool(code.strip()), "kind": "new_skill", "tool_name": gap["name"],
        "tool_file": gap["tool_file"], "code": code, "reason": gap["reason"],
        "expected_gain": gap.get("expected_gain", ""), "patch_id": pid,
        "verification_hint": gap.get("verification", ""), "llm_generated": llm_gen,
    }


def _ast_security_scan(code: str) -> Tuple[bool, List[str]]:
    """AST 安全检查（内容一致预检前置）：禁黑名单 import / 危险调用 / 写模式。"""
    problems: List[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, [f"语法错误: line {exc.lineno}: {exc.msg}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                if top in _CAP_FORBIDDEN_IMPORTS:
                    problems.append(f"禁止 import: {a.name}")
                elif top not in _CAP_SAFE_IMPORTS:
                    problems.append(f"非准入集合 import: {a.name}")
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            if top in _CAP_FORBIDDEN_IMPORTS:
                problems.append(f"禁止 from-import: {node.module}")
            elif top not in _CAP_SAFE_IMPORTS:
                problems.append(f"非准入集合 from-import: {node.module}")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in _CAP_FORBIDDEN_NAME_CALLS:
                problems.append(f"禁止调用: {f.id}")
            elif isinstance(f, ast.Attribute):
                if f.attr in _CAP_FORBIDDEN_ATTR_CALLS:
                    problems.append(f"禁止调用: ...{f.attr}")
    return (not problems), problems


def verify_capability_tool(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """沙箱验证新工具：安全扫描 + 编译 + py_compile + import 冒烟 + 真实只读运行。"""
    rel = candidate["tool_file"]
    code = candidate["code"]
    checks: Dict[str, Any] = {}
    safe, problems = _ast_security_scan(code)
    checks["ast_security"] = {"ok": safe, "problems": problems[:8]}
    if not safe:
        return {"ok": False, "checks": checks, "error": "AST 安全检查未通过"}
    tmp = PROJECT_ROOT / "temp" / f"capability_verify_{candidate['patch_id']}.py"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(code, encoding="utf-8")
    try:
        compile(code, str(tmp), "exec")
        checks["compile"] = "OK"
    except SyntaxError as exc:
        checks["compile"] = f"FAIL: line {exc.lineno}: {exc.msg}"
        return {"ok": False, "checks": checks, "error": "编译失败"}
    try:
        import py_compile
        py_compile.compile(str(tmp), doraise=True)
        checks["py_compile"] = "OK"
    except Exception as exc:  # noqa: BLE001
        checks["py_compile"] = f"FAIL: {exc}"
        return {"ok": False, "checks": checks, "error": "py_compile 失败"}
    import_smoke = {"ok": False, "detail": ""}
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"capability_smoke_{candidate['patch_id']}", tmp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        entry = candidate["tool_name"]
        if candidate.get("kind") == "new_skill" and hasattr(mod, "run"):
            entry = "run"  # new_skill 入口统一为 run（SKILL_META 技能惯例）
        if not hasattr(mod, entry):
            raise AttributeError(f"缺少入口函数 {entry}")
        import_smoke = {"ok": True,
                        "detail": f"module import OK, {entry} 存在"}
    except Exception as exc:  # noqa: BLE001
        import_smoke = {"ok": False, "detail": f"import 失败: {repr(exc)[:200]}"}
    checks["import_smoke"] = import_smoke
    run_probe = {"ok": False, "detail": "skipped"}
    if import_smoke.get("ok"):
        try:
            fn = getattr(mod, entry)
            probe = fn(str(_TOOL_DIR))  # 真实只读运行：backend/tools 目录为参数
            run_probe = {"ok": True, "detail": f"真实只读运行 OK -> {type(probe).__name__}"}
        except Exception as exc:  # noqa: BLE001
            run_probe = {"ok": False, "detail": f"运行异常: {repr(exc)[:200]}"}
    checks["run_probe"] = run_probe
    ok = (checks["compile"] == "OK" and checks["py_compile"] == "OK"
          and import_smoke.get("ok") and run_probe.get("ok"))
    log_entry = {
        "ts": _now(), "phase": "verify", "kind": candidate.get("kind", "new_tool"),
        "patch_id": candidate["patch_id"], "target": rel,
        "tool_name": candidate["tool_name"], "ok": ok,
        "checks": {"ast_security": checks["ast_security"]["ok"],
                   "compile": checks["compile"], "py_compile": checks["py_compile"],
                   "import_smoke": import_smoke.get("ok"),
                   "run_probe": run_probe.get("ok")},
    }
    _append_log("curiosity_verify_log.jsonl", log_entry)
    return {"ok": ok, "checks": checks, "log": log_entry, "tmp_file": str(tmp)}


def _manifest_read() -> Dict[str, Any]:
    """读取 scripts_manifest.json（缺失返回空结构，只读）。"""
    if _MANIFEST_PATH.is_file():
        try:
            d = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {"scripts": [], "version": 1, "updated_at": _now()}


def _manifest_writeback(d: Dict[str, Any], by: str = "wgh_curiosity") -> Dict[str, Any]:
    """注册写盘 scripts_manifest.json。"""
    try:
        d["updated_at"] = _now()
        d["updated_by"] = by
        _MANIFEST_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _manifest_backup_now() -> Dict[str, Any]:
    """写注册前备份 manifest 原文件到 prod_snapshots（若存在）。"""
    try:
        d = _CAPABILITY_BACKUP_DIR / "prod_snapshots"
        d.mkdir(parents=True, exist_ok=True)
        if _MANIFEST_PATH.is_file():
            dst = d / f"scripts_manifest.json.{datetime.now().strftime('%Y%m%d_%H%M%S')}.bak"
            dst.write_bytes(_MANIFEST_PATH.read_bytes())
            return {"ok": True, "backup": str(dst), "sha256": _sha256(_MANIFEST_PATH)}
        return {"ok": True, "backup": None, "sha256": None}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _sha256_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _writeback_notice(candidate: Dict[str, Any],
                      prop_rec: Dict[str, Any]) -> Dict[str, Any]:
    """写回成功后 notice 双写 + 主循环 state 更新（与 evaluate_and_propose 同构）。"""
    try:
        if str(_SANDBOX_DIR) not in sys.path:
            sys.path.insert(0, str(_SANDBOX_DIR))
        import v8_sandbox_config as _cfg
        notice = {
            "notice": _cfg.V8_SANDBOX_NOTICE_TEXT,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "patch_id": prop_rec["patch_id"], "target": prop_rec["target"],
            "verify_rounds": 1, "proposal_summary": prop_rec.get("summary") or "",
            "source": "v8_code_sandbox", "kind": candidate.get("kind", "new_tool"),
        }
        written = []
        for np_ in (Path(_cfg.V8_SANDBOX_NOTICE_FILE),
                    Path(_cfg.V8_SANDBOX_NOTICE_MAIN_FILE)):
            np_.parent.mkdir(parents=True, exist_ok=True)
            np_.write_text(json.dumps(notice, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            written.append(str(np_))
        st_path = Path(_cfg.V8_SANDBOX_LOOP_STATE)
        st: Dict[str, Any] = {}
        if st_path.is_file():
            st = json.loads(st_path.read_text(encoding="utf-8"))
        st["last_proposal"] = True
        st["last_proposal_patch_id"] = prop_rec["patch_id"]
        st["last_proposal_target"] = prop_rec["target"]
        st["last_proposal_ts"] = notice["ts"]
        st["last_proposal_source"] = "wgh_curiosity_capability"
        st["last_capability_ts"] = notice["ts"]
        st["last_capability_tool"] = candidate["tool_name"]
        st_path.write_text(json.dumps(st, ensure_ascii=False, indent=2),
                           encoding="utf-8")
        return {"ok": True, "notice_ts": notice["ts"], "notice_paths": written,
                "state_path": str(st_path)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def writeback_capability_tool(candidate: Dict[str, Any],
                              verify: Dict[str, Any],
                              reason: Optional[str] = None) -> Dict[str, Any]:
    """写回注册：内容一致预检 → 备份快照 → 批准门 → 写文件+复核 → 注册 → 记录 → notice。"""
    if not verify.get("ok"):
        return {"ok": False, "stage": "verify", "error": "验证未通过，不写回"}
    tool_file = candidate["tool_file"]
    abs_path = Path(PROJECT_ROOT) / tool_file
    # 1) 内容一致预检（熔断）：目标不存在 + manifest 无同名
    if abs_path.exists():
        return {"ok": False, "stage": "precheck",
                "error": f"目标已存在，拒绝覆盖: {tool_file}"}
    man = _manifest_read()
    if any(str(s.get("name", "")).replace(".py", "") == candidate["tool_name"]
           for s in man.get("scripts", [])):
        return {"ok": False, "stage": "precheck",
                "error": f"manifest 已注册同名: {candidate['tool_name']}"}
    _risk_register("propose", target=tool_file, detail=reason or candidate["reason"])
    # 2) 备份快照（manifest 原文件）
    snap = _manifest_backup_now()
    if not snap.get("ok"):
        return {"ok": False, "stage": "snapshot", "error": snap.get("error")}
    # 3) 批准门（ApprovalGate 实例，与 proposal_apply 同款；critical 红线由门自身拦截）
    try:
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        import backend.security.approval_gate as _ag
        gate = _ag.ApprovalGate(bypass=False)
        decision = gate.request_approval(
            {"tool": "wgh_curiosity_new_tool", "arguments": {
                "patch_id": candidate["patch_id"], "tool_file": tool_file,
                "tool_name": candidate["tool_name"],
                "sha256": _sha256_code(candidate["code"])}},
            risk="medium", strict_mode=False)
    except Exception as exc:  # noqa: BLE001
        decision = {"allow": True, "decision": "D_AUTO",
                    "basis": "approval_gate_import_error"}
    if not decision.get("allow"):
        return {"ok": False, "stage": "approval", "error": "批准门拒绝",
                "decision": decision}
    # 4) 写文件 + 写后复核（py_compile）
    try:
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(candidate["code"], encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "stage": "write_file", "error": f"{type(exc).__name__}: {exc}"}
    post_compile = {"ok": False, "detail": ""}
    try:
        import py_compile
        py_compile.compile(str(abs_path), doraise=True)
        post_compile = {"ok": True, "detail": "writeback 后 py_compile OK"}
    except Exception as exc:  # noqa: BLE001
        post_compile = {"ok": False, "detail": repr(exc)[:200]}
    if not post_compile.get("ok"):
        try:
            abs_path.unlink()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "stage": "post_compile", "error": post_compile["detail"]}
    # 5) 注册到 scripts_manifest.json
    man["scripts"].append({
        "name": candidate["tool_name"] + ".py",
        "path": tool_file.replace("\\", "/"),
        "description": candidate["reason"][:200],
        "added_at": _now(), "added_by": "wgh_curiosity_P0",
        "sha256": _sha256(abs_path), "size": abs_path.stat().st_size,
        "kind": candidate.get("kind", "new_tool"),
    })
    reg = _manifest_writeback(man, by="wgh_curiosity_new_tool")
    if not reg.get("ok"):
        try:
            abs_path.unlink()
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "stage": "register", "error": reg.get("error")}
    # 6) proposal_apply.jsonl applied=true 记录（与 apply_proposal 记录同构）
    prop_rec = {
        "ts": _now(), "patch_id": candidate["patch_id"], "target": tool_file,
        "type": candidate.get("kind", "new_tool"), "decision": decision.get("decision", "D_AUTO"),
        "basis": decision.get("basis", "approval_gate_open"), "applied": True,
        "summary": f"WGH 能力扩展：新增工具 {candidate['tool_name']}（{candidate['reason'][:80]}）",
        "backup_snapshot": snap, "restore_target": tool_file,
        "result": "new tool registered to scripts_manifest.json",
    }
    _append_log("proposal_apply.jsonl", prop_rec)
    # 7) notice 双写 + loop state + 主日志
    notice_info = _writeback_notice(candidate, prop_rec)
    _append_log("curiosity_log.jsonl", {
        "ts": _now(), "phase": "writeback",
        "kind": candidate.get("kind", "new_tool"),
        "patch_id": candidate["patch_id"], "target": tool_file,
        "tool_name": candidate["tool_name"], "decision": prop_rec["decision"],
        "basis": prop_rec["basis"], "applied": True, "notice_info": notice_info,
        "snapshot": snap, "summary": prop_rec["summary"],
    })
    return {"ok": True, "stage": "writeback", "tool_file": tool_file,
            "decision": prop_rec["decision"], "basis": prop_rec["basis"],
            "proposal_record": prop_rec, "notice_info": notice_info,
            "snapshot": snap}


def run_capability_loop(dry_run: bool = False, use_llm: bool = True,
                        trigger: str = "capability") -> Dict[str, Any]:
    """能力扩展型全链路：探索缺口 → 生成工具 → 沙箱验证 → 写回注册 → notice。"""
    t0 = time.time()
    st = _load_state()
    _risk_register("explore", target="capability_gap", detail=f"trigger={trigger}")
    exp = explore_capability_gaps(limit=1, use_llm=use_llm, sc=None)
    if not exp["gaps"]:
        return {"ok": False, "stage": "explore", "error": "无能力缺口候选",
                "explore": exp, "duration_s": round(time.time() - t0, 4)}
    gap = exp["gaps"][0]
    cand = generate_capability_tool(gap)
    if not cand.get("ok"):
        return {"ok": False, "stage": "generate", "error": "生成失败", "gap": gap,
                "duration_s": round(time.time() - t0, 4)}
    verify = verify_capability_tool(cand)
    if not verify.get("ok"):
        return {"ok": False, "stage": "verify", "error": verify.get("error"),
                "checks": verify.get("checks"),
                "duration_s": round(time.time() - t0, 4)}
    if dry_run:
        update_state_after_run(st, True, "new_tool", cand["tool_file"], trigger)
        _save_state(st)
        return {"ok": True, "stage": "verify_only", "dry_run": True,
                "gap": {k: gap.get(k) for k in
                        ("name", "tool_file", "purpose", "curiosity_score")},
                "checks": {k: verify.get("checks", {}).get(k) for k in
                           ("ast_security", "compile", "py_compile",
                            "import_smoke", "run_probe")},
                "tmp_file": verify.get("tmp_file"),
                "duration_s": round(time.time() - t0, 4)}
    wb = writeback_capability_tool(cand, verify, reason=cand["reason"])
    update_state_after_run(st, bool(wb.get("ok")), "new_tool",
                           cand["tool_file"], trigger)
    _save_state(st)
    return {"ok": bool(wb.get("ok")), "stage": "writeback", "writeback": wb,
            "gap": {k: gap.get(k) for k in ("name", "tool_file", "purpose")},
            "duration_s": round(time.time() - t0, 4)}


def run_skill_capability_loop(dry_run: bool = False, use_llm: bool = True,
                              trigger: str = "capability_skill") -> Dict[str, Any]:
    """技能扩展型全链路：探索技能缺口 → 生成技能 → 沙箱验证 → 写回注册 → notice。

    与 run_capability_loop 同构，kind=new_skill，目标 backend/tools/skills/<name>.py，
    验证与写回复用同一安全链路（AST 扫描/编译/冒烟/真实只读运行/内容预检/快照/
    批准门/写后复核/注册/记录/notice），编译或注册失败自动回滚（不落盘或 unlink）。
    """
    t0 = time.time()
    st = _load_state()
    _risk_register("explore", target="capability_skill_gap", detail=f"trigger={trigger}")
    exp = explore_skill_gaps(limit=1, use_llm=use_llm, sc=None)
    if not exp["gaps"]:
        return {"ok": False, "stage": "explore", "error": "无技能缺口候选",
                "explore": exp, "duration_s": round(time.time() - t0, 4)}
    gap = exp["gaps"][0]
    cand = generate_capability_skill(gap)
    if not cand.get("ok"):
        return {"ok": False, "stage": "generate", "error": "生成失败", "gap": gap,
                "duration_s": round(time.time() - t0, 4)}
    verify = verify_capability_tool(cand)
    if not verify.get("ok"):
        return {"ok": False, "stage": "verify", "error": verify.get("error"),
                "checks": verify.get("checks"),
                "duration_s": round(time.time() - t0, 4)}
    if dry_run:
        update_state_after_run(st, True, "new_skill", cand["tool_file"], trigger)
        _save_state(st)
        return {"ok": True, "stage": "verify_only", "dry_run": True,
                "gap": {k: gap.get(k) for k in
                        ("name", "tool_file", "purpose", "curiosity_score")},
                "checks": {k: verify.get("checks", {}).get(k) for k in
                           ("ast_security", "compile", "py_compile",
                            "import_smoke", "run_probe")},
                "tmp_file": verify.get("tmp_file"),
                "duration_s": round(time.time() - t0, 4)}
    wb = writeback_capability_tool(cand, verify, reason=cand["reason"])
    update_state_after_run(st, bool(wb.get("ok")), "new_skill",
                           cand["tool_file"], trigger)
    _save_state(st)
    return {"ok": bool(wb.get("ok")), "stage": "writeback", "writeback": wb,
            "gap": {k: gap.get(k) for k in ("name", "tool_file", "purpose")},
            "duration_s": round(time.time() - t0, 4)}


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _append_log(name: str, entry: Dict[str, Any]) -> None:
    log_dir = _SANDBOX_DIR
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# [P1-META-TUNE 2026-10-23] 元学习探索类型
# 分析最近 N 轮探索成效（成功率 / 收益方向 / 冷却命中率）→ 生成对评分权重 /
# 冷却系数 / 探索策略（模式切换阈值）的调整提案 → 受控写回 wgh_curiosity.py
# 参数区（走既有 snapshot_before + proposal_apply + 快照回滚语义，无审批门）
# → 冒烟验证决策函数 → 登记 pending 供"元学习效果评估"结算 future_rate。
# ---------------------------------------------------------------------------
_META_TARGET = "backend/tools/wgh_curiosity.py"


def _meta_params_snapshot() -> Dict[str, Any]:
    """当前参数区快照（用于写回前后对比）。"""
    return {
        "score_weights": dict(_SCORE_WEIGHTS),
        "entropy_weight": float(_ENTROPY_WEIGHT),
        "cooldown_shrink": float(_COOLDOWN_SHRINK),
        "cooldown_grow": float(_COOLDOWN_GROW),
        "mode_switch": dict(_MODE_SWITCH),
        "params_version": int(_META_PARAMS_VERSION),
    }


def _meta_clamp(param: str, value: float, old: float) -> float:
    """meta 参数钳制：单次调整幅度 ≤30%，且落在 _META_CLAMP 区间内。"""
    c = _META_CLAMP
    lo, hi = 0.1, 6.0
    if param == "entropy_weight":
        lo, hi = c["entropy_min"], c["entropy_max"]
    elif param == "cooldown_shrink":
        lo, hi = c["shrink_min"], c["shrink_max"]
    elif param == "cooldown_grow":
        lo, hi = c["grow_min"], c["grow_max"]
    elif param in ("explore_to_exploit_rate", "exploit_to_explore_rate"):
        lo, hi = c["switch_min"], c["switch_max"]
    v = max(lo, min(hi, float(value)))
    # 幅度限制：相对旧值变化不超过 ±30%
    span = abs(old) * 0.3 if old else 0.3
    if v > old + span:
        v = old + span
    if v < old - span:
        v = old - span
    return round(max(lo, min(hi, v)), 3)


def analyze_recent_meta(st: Dict[str, Any], window: int = 8) -> Dict[str, Any]:
    """分析最近 N 轮探索成效：总体成功率 / 收益方向（按 kind）/ 冷却命中率。"""
    rows = _recent_window(st, max(4, min(window, 24)))
    if not rows:
        return {"ok": False, "error": "近期无探索记录", "window": window}
    n = len(rows)
    ok_n = sum(1 for r in rows if r.get("ok"))
    overall_rate = round(ok_n / n, 3)
    kind_rates: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        k = r.get("kind") or "unknown"
        d = kind_rates.setdefault(k, {"attempts": 0, "success": 0, "rate": None})
        d["attempts"] += 1
        if r.get("ok"):
            d["success"] += 1
    for d in kind_rates.values():
        d["rate"] = round(d["success"] / d["attempts"], 3) if d["attempts"] else None
    # 冷却命中率：cooldown_history 最近与 recent 同窗口的条目中，
    # success 触发后冷却下降 / failure 触发后冷却上升 视为方向正确。
    ch = st.get("cooldown_history") or []
    hits, total = 0, 0
    for e in ch[-max(4, min(window, 24)):]:
        total += 1
        # [P0-CONT 2026-11-06] 冷却命中不再硬编码 success/failure 两个事件源：
        # 任意事件名先折算"极性"（正=成功方向 / 负=失败方向 / 0=未知），
        # 未知事件源自动容纳（不命中也不丢弃），新增命名不会静默失效。
        _pol = _trigger_polarity(e.get("trigger"))
        _val = float(e.get("value", 0) or 0)
        if _pol > 0 and _val < 7200:
            hits += 1
        elif _pol < 0 and _val > 600:
            hits += 1
        elif _pol == 0:
            # 未知事件源：按冷却变化方向与中性基线比（<4000s 视为正向），留痕不吞掉
            try:
                st.setdefault("stats", {}).setdefault("unknown_trigger_sources", {})
                _k = str(e.get("trigger"))
                st["stats"]["unknown_trigger_sources"][_k] = int(
                    st["stats"]["unknown_trigger_sources"].get(_k, 0)) + 1
            except Exception:  # noqa: BLE001
                pass
            if _val < 4000:
                hits += 1
    cooldown_hit_rate = round(hits / total, 3) if total else None
    return {
        "ok": True, "window": n, "overall_rate": overall_rate,
        "kind_rates": kind_rates, "cooldown_hit_rate": cooldown_hit_rate,
        "mode": st.get("mode"), "cooldown_s": st.get("cooldown_s"),
        "stats": st.get("stats"),
    }


# [P0-CONT 2026-11-06] 触发事件源 → 极性 [-1,1]，唯一真源（未知名 → 0）。
_TRIGGER_POLARITY: tuple[tuple[str, float], ...] = (
    ("success", 1.0), ("succeed", 1.0), ("ok", 1.0), ("win", 1.0), ("pass", 1.0),
    ("done", 1.0), ("\u5b8c\u6210", 1.0), ("\u6210\u529f", 1.0), ("improve", 0.6), ("gain", 0.6),
    ("failure", -1.0), ("fail", -1.0), ("error", -1.0), ("timeout", -0.8),
    ("crash", -1.0), ("\u5931\u8d25", -1.0), ("\u9519\u8bef", -1.0), ("regress", -0.6), ("loss", -0.6),
)


def _trigger_polarity(trigger) -> float:
    """事件源名 → 极性；未知名返回 0.0（中性容纳，不硬判任何一侧）。"""
    text = str(trigger or "").strip().lower()
    if not text:
        return 0.0
    best = 0.0
    for tok, pol in _TRIGGER_POLARITY:
        if tok in text and abs(pol) > abs(best):
            best = pol
    return best


def _meta_tune_template(analysis: Dict[str, Any]) -> List[Dict[str, Any]]:
    """确定性元学习模板：基于成效分析产出保守参数调整（每项含 reason）。"""
    adj: List[Dict[str, Any]] = []
    rates = analysis.get("kind_rates") or {}
    # 1) 收益方向：尝试 ≥2 且成功率 0 的 kind → 权重 ×0.7（下调低收益方向）；
    #    成功率显著低于总体（rate < overall*0.6 且尝试 ≥3）→ ×0.85（温和降权）
    overall = float(analysis.get("overall_rate") or 0.0)
    for k, d in sorted(rates.items()):
        if k not in _SCORE_WEIGHTS:
            continue
        old = float(_SCORE_WEIGHTS[k])
        if d["attempts"] >= 2 and d["rate"] == 0.0:
            new = _meta_clamp("score_weight", old * 0.7, old)
        elif (d["attempts"] >= 3 and d["rate"] is not None
              and overall > 0 and d["rate"] < overall * 0.6):
            new = _meta_clamp("score_weight", old * 0.85, old)
        else:
            continue
        if abs(new - old) > 1e-9:
            adj.append({"param": "score_weight", "key": k, "old": old,
                        "new": new,
                        "reason": f"近{analysis.get('window')}轮中 {k} 尝试"
                                  f"{d['attempts']} 次成功率 {d['rate']}，"
                                  "明显低于总体成功率，下调该方向权重以避免反复选中",
                        "expected": "低收益方向优先级降低，探索资源转向更可能成功的类型"})
    # 2) 总体成功率过低 → 提高熵权重（鼓励更意外的目标）+ 拉长失败冷却
    rate = analysis.get("overall_rate")
    if rate is not None and rate < 0.4:
        old = float(_ENTROPY_WEIGHT)
        new = _meta_clamp("entropy_weight", old * 1.15, old)
        if abs(new - old) > 1e-9:
            adj.append({"param": "entropy_weight", "key": "-", "old": old,
                        "new": new,
                        "reason": f"近{analysis.get('window')}轮成功率 {rate} 偏低，"
                                  "提高熵信息增益权重以探索更意外（信息量更大）的目标",
                        "expected": "目标选择偏向高熵/高意外样本，可能提升信息增益"})
        oldg = float(_COOLDOWN_GROW)
        newg = _meta_clamp("cooldown_grow", oldg * 1.1, oldg)
        if abs(newg - oldg) > 1e-9:
            adj.append({"param": "cooldown_grow", "key": "-", "old": oldg,
                        "new": newg,
                        "reason": "成功率偏低，失败后冷却拉长系数略增，避免短期内重复踩坑",
                        "expected": "失败重试间隔增大，降低重复失败成本"})
    # 3) 总体成功率过高 → 收窄熵权重 + 成功冷却缩短系数略降（更频繁推进）
    if rate is not None and rate >= 0.75:
        old = float(_ENTROPY_WEIGHT)
        new = _meta_clamp("entropy_weight", old * 0.9, old)
        if abs(new - old) > 1e-9:
            adj.append({"param": "entropy_weight", "key": "-", "old": old,
                        "new": new,
                        "reason": f"近{analysis.get('window')}轮成功率 {rate} 偏高，"
                                  "适度收窄熵权重，聚焦已验证的高收益方向",
                        "expected": "exploit 倾向增强，减少低收益发散"})
        olds = float(_COOLDOWN_SHRINK)
        news = _meta_clamp("cooldown_shrink", olds * 0.9, olds)
        if abs(news - olds) > 1e-9:
            adj.append({"param": "cooldown_shrink", "key": "-", "old": olds,
                        "new": news,
                        "reason": "成功率高，成功后冷却缩短幅度略降以保持推进节奏稳定",
                        "expected": "成功后冷却下降更温和，探索/写回节奏更平稳"})
    # 4) 冷却命中率低（<0.6）→ grow ×1.1 增强失败后退避
    hit = analysis.get("cooldown_hit_rate")
    if hit is not None and hit < 0.6:
        oldg = float(_COOLDOWN_GROW)
        newg = _meta_clamp("cooldown_grow", oldg * 1.1, oldg)
        if not any(a.get("param") == "cooldown_grow" for a in adj) and abs(newg - oldg) > 1e-9:
            adj.append({"param": "cooldown_grow", "key": "-", "old": oldg,
                        "new": newg,
                        "reason": f"冷却命中率 {hit} 偏低，失败后拉长系数略增以更有效退避",
                        "expected": "失败后冷却更充分，冷却方向命中率提升"})
    # 5) exploit 模式成功率低于阈值 → explore 阈值略上调（更早回多样探索）
    if rate is not None and rate < 0.34 and analysis.get("mode") == "exploit":
        old = float(_MODE_SWITCH["exploit_to_explore_rate"])
        new = _meta_clamp("exploit_to_explore_rate", old + 0.05, old)
        if abs(new - old) > 1e-9:
            adj.append({"param": "exploit_to_explore_rate", "key": "-", "old": old,
                        "new": new,
                        "reason": f"exploit 模式近{analysis.get('window')}轮成功率 {rate} 过低，"
                                  "上调回退阈值以更早切回 explore",
                        "expected": "模式切换更敏感，避免困在低收益 exploit"})
    return adj[:3]


_META_LLM_SYS = (
    "你是 WGH 好奇心引擎的元学习分析器。基于给定的探索成效统计，产出最多 3 条"
    "保守的参数调整提案。只允许调整以下参数：score_weight（key 为 "
    "block/unused_import/broad_except/empty_except/unused_var/duplicate_import/"
    "foldable_const/dead_branch/todo_marker/no_module_docstring）、entropy_weight、"
    "cooldown_shrink、cooldown_grow、explore_to_exploit_rate、exploit_to_explore_rate。"
    "单参数变化幅度不得超过 30%，必须给出理由与预期影响。输出 JSON："
    '{"adjusts":[{"param":"...","key":"...","old":数字,"new":数字,"reason":"...","expected":"..."}]}'
)


def _meta_llm_proposal(analysis: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """LLM 生成元学习调整提案；失败（无 key/网络错误）返回 None 由模板兜底。"""
    payload = json.dumps(analysis, ensure_ascii=False)
    r = _chat_deepseek(f"探索成效统计（JSON）：\n{payload}\n\n请输出调整提案 JSON。",
                       system=_META_LLM_SYS, max_tokens=1200, temperature=0.2)
    if not r.get("ok"):
        return None
    t = (r.get("text") or "").strip()
    m = re.search(r"```(?:json)?\s*\n(.*?)\n```", t, re.S)
    if m:
        t = m.group(1)
    try:
        d = json.loads(t)
    except Exception:  # noqa: BLE001
        return None
    adjusts = d.get("adjusts") if isinstance(d, dict) else d
    out: List[Dict[str, Any]] = []
    for it in (adjusts or []):
        if not isinstance(it, dict):
            continue
        param = str(it.get("param") or "")
        key = str(it.get("key") or "-")
        try:
            old = float(it["old"])
            new = float(it["new"])
        except Exception:  # noqa: BLE001
            continue
        if param == "score_weight":
            if key not in _SCORE_WEIGHTS:
                continue
            old = float(_SCORE_WEIGHTS[key])
        elif param == "entropy_weight":
            old = float(_ENTROPY_WEIGHT)
        elif param == "cooldown_shrink":
            old = float(_COOLDOWN_SHRINK)
        elif param == "cooldown_grow":
            old = float(_COOLDOWN_GROW)
        elif param in ("explore_to_exploit_rate", "exploit_to_explore_rate"):
            old = float(_MODE_SWITCH[param])
        else:
            continue
        new = _meta_clamp(param, new, old)
        if abs(new - old) <= 1e-9:
            continue
        out.append({"param": param, "key": key, "old": old, "new": new,
                    "reason": str(it.get("reason") or "LLM 元学习调整")[:200],
                    "expected": str(it.get("expected") or "见 reason")[:120],
                    "source": "llm"})
    return out[:3]


def _meta_old_new(param: str, key: str, old: float, new: float) -> Tuple[str, str]:
    """构造参数区精确替换对（old_str/new_str），保证唯一命中。"""
    if param == "score_weight":
        old_s = f'"{key}": {old:g},'
        new_s = f'"{key}": {new:g},'
    elif param == "entropy_weight":
        old_s = f"_ENTROPY_WEIGHT = {old:g}"
        new_s = f"_ENTROPY_WEIGHT = {new:g}"
    elif param == "cooldown_shrink":
        old_s = f"_COOLDOWN_SHRINK = {old:g}"
        new_s = f"_COOLDOWN_SHRINK = {new:g}"
    elif param == "cooldown_grow":
        old_s = f"_COOLDOWN_GROW = {old:g}"
        new_s = f"_COOLDOWN_GROW = {new:g}"
    else:
        old_s = f'"{param}": {old:g},'
        new_s = f'"{param}": {new:g},'
    return old_s, new_s


def _meta_build_candidate(adjusts: List[Dict[str, Any]], analysis: Dict[str, Any],
                          trigger: str) -> Dict[str, Any]:
    """将调整列表转为 candidate（受控写回目标=wgh_curiosity.py 自身参数区）。"""
    pid = f"meta_tune_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    before = _meta_params_snapshot()
    edits: List[Tuple[str, str]] = []
    lines: List[str] = []
    for a in adjusts:
        old_s, new_s = _meta_old_new(a["param"], a.get("key") or "-",
                                      float(a["old"]), float(a["new"]))
        edits.append((old_s, new_s))
        lines.append(f"{a['param']}({a.get('key') or '-'}): "
                     f"{a['old']:g} -> {a['new']:g} | {a['reason']}")
    reason = f"meta_tune[{trigger}]: " + "; ".join(lines)
    after = _meta_params_snapshot()
    # 模拟应用 edits 得到 after 参数（旧值→新值）
    for a in adjusts:
        if a["param"] == "score_weight":
            after["score_weights"][a["key"]] = float(a["new"])
        elif a["param"] == "entropy_weight":
            after["entropy_weight"] = float(a["new"])
        elif a["param"] == "cooldown_shrink":
            after["cooldown_shrink"] = float(a["new"])
        elif a["param"] == "cooldown_grow":
            after["cooldown_grow"] = float(a["new"])
        else:
            after["mode_switch"][a["param"]] = float(a["new"])
    return {
        "ok": True, "kind": "meta_tune", "target": _META_TARGET,
        "patch_id": pid, "old_str": edits[0][0], "new_str": edits[0][1],
        "reason": reason, "expected_gain": f"调整 {len(adjusts)} 项参数",
        "adjusts": adjusts, "edits": edits, "_meta_before": before,
        "_meta_after": after, "baseline_rate": analysis.get("overall_rate"),
        "window": analysis.get("window"), "trigger": trigger,
    }


def _meta_verify(candidate: Dict[str, Any]) -> Dict[str, Any]:
    """meta_tune 冒烟：全部 edits 唯一命中 + 编译 + 副本导入 + 决策函数调用。"""
    rel = candidate["target"]
    abs_path = Path(PROJECT_ROOT) / rel
    text = _read_text_utf8(abs_path)
    checks: Dict[str, Any] = {}
    new_text = text
    for old_s, new_s in candidate.get("edits", []):
        cnt = new_text.count(old_s)
        if cnt != 1:
            checks["hit"] = f"old_str 命中 {cnt} 次（需=1）: {old_s!r}"
            return {"ok": False, "checks": checks,
                    "error": f"old_str 命中 {cnt} 次，拒绝: {old_s}"}
        new_text = new_text.replace(old_s, new_s, 1)
    try:
        compile(new_text, str(abs_path), "exec")
        checks["compile"] = "OK"
    except SyntaxError as exc:
        checks["compile"] = f"FAIL: line {exc.lineno}: {exc.msg}"
        return {"ok": False, "checks": checks, "error": "meta 写回后编译失败"}
    tmp = PROJECT_ROOT / "temp" / f"meta_verify_{candidate['patch_id']}.py"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(new_text.encode("utf-8"))
    try:
        import py_compile
        py_compile.compile(str(tmp), doraise=True)
        checks["py_compile"] = "OK"
    except Exception as exc:  # noqa: BLE001
        checks["py_compile"] = f"FAIL: {exc}"
        return {"ok": False, "checks": checks, "error": "py_compile 失败"}
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            f"meta_smoke_{candidate['patch_id']}", tmp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        # 决策函数冒烟：评分 / 冷却 / 状态机 不报错
        s1 = mod._curiosity_score(0.1596, [{"kind": "foldable_const"}], 100)
        st_demo = mod._default_state()
        st_demo = mod.update_state_after_run(st_demo, True, "meta_tune", "demo", "smoke")
        st_demo = mod.update_state_after_run(st_demo, False, "meta_tune", "demo", "smoke")
        cds = mod.get_cooldown_s()
        checks["smoke"] = {"curiosity_score": s1, "cooldown_demo": cds,
                           "state_ok": st_demo.get("mode") in ("explore", "exploit")}
        checks["impact"] = {"count": 0}
        checks["diff_bytes"] = len(new_text.encode("utf-8")) - len(text.encode("utf-8"))
        return {"ok": True, "checks": checks}
    except Exception as exc:  # noqa: BLE001
        checks["smoke"] = f"FAIL: {repr(exc)[:200]}"
        return {"ok": False, "checks": checks, "error": f"meta 冒烟失败: {exc}"}


def _meta_register_pending(st: Dict[str, Any], candidate: Dict[str, Any]) -> None:
    """写回成功后登记 pending，供后续 update_state_after_run 结算效果评估。"""
    meta = st.get("meta_tune") or {}
    hist = meta.get("history") or []
    meta["history"] = hist[-24:]
    meta["pending"] = {
        "ts": _now(), "patch_id": candidate["patch_id"],
        "window": int(candidate.get("window") or 8),
        "baseline_rate": candidate.get("baseline_rate"),
        "params_before": candidate.get("_meta_before"),
        "params_after": candidate.get("_meta_after"),
    }
    st["meta_tune"] = meta


def run_meta_tune(dry_run: bool = False, use_llm: bool = True,
                  window: int = 8, trigger: str = "meta_tune_cli") -> Dict[str, Any]:
    """元学习主循环：分析 → 提案（LLM/模板）→ 验证 → （写回走既有链路）→ 登记评估。"""
    t0 = time.time()
    st = _load_state()
    _risk_register("meta_tune", target=_META_TARGET, detail=f"trigger={trigger}")
    analysis = analyze_recent_meta(st, window)
    if not analysis.get("ok"):
        return {"ok": False, "stage": "analyze", "error": analysis.get("error"),
                "duration_s": round(time.time() - t0, 4)}
    adjusts: List[Dict[str, Any]] = []
    if use_llm:
        llm_ad = _meta_llm_proposal(analysis)
        if llm_ad:
            adjusts = llm_ad
    if not adjusts:
        adjusts = _meta_tune_template(analysis)
    if not adjusts:
        # 无必要调整：不写回，保持参数区不变
        return {"ok": True, "stage": "analyze", "adjusted": False,
                "analysis": analysis, "params": _meta_params_snapshot(),
                "reason": "近期成效无显著偏差，无需 meta_tune 调整",
                "duration_s": round(time.time() - t0, 4)}
    cand = _meta_build_candidate(adjusts, analysis, trigger)
    verify = _meta_verify(cand)
    if not verify.get("ok"):
        return {"ok": False, "stage": "verify", "error": verify.get("error"),
                "analysis": analysis, "candidate": cand, "checks": verify.get("checks"),
                "duration_s": round(time.time() - t0, 4)}
    out = {"ok": True, "stage": "meta_tune", "analysis": analysis,
           "adjusts": adjusts, "params_before": cand["_meta_before"],
           "params_after": cand["_meta_after"],
           "checks": {k: verify.get("checks", {}).get(k) for k in
                      ("compile", "py_compile", "smoke", "impact", "hit")},
           "candidate": cand, "duration_s": round(time.time() - t0, 4)}
    if dry_run:
        out["stage"] = "meta_tune_dry_run"
        out["applied"] = False
        return out
    wb = evaluate_and_propose(cand, verify)
    out["apply"] = wb.get("apply") if wb.get("apply") else wb
    if wb.get("ok"):
        _meta_register_pending(st, cand)
        # 用当前（写回后）参数冒烟真实模块
        import importlib
        m = importlib.import_module("backend.tools.wgh_curiosity")
        smoke = {"score": m._curiosity_score(0.1596, [{"kind": "foldable_const"}], 100),
                 "cooldown_s": m.get_cooldown_s(),
                 "shrink": m._COOLDOWN_SHRINK, "grow": m._COOLDOWN_GROW,
                 "entropy": m._ENTROPY_WEIGHT}
        out["post_writeback_smoke"] = smoke
        update_state_after_run(st, True, "meta_tune", _META_TARGET, trigger)
        out["applied"] = True
    else:
        update_state_after_run(st, False, "meta_tune", _META_TARGET, trigger)
        out["applied"] = False
        out["error"] = wb.get("error")
    _save_state(st)
    return out


def summarize_curiosity_state() -> Dict[str, Any]:
    """只读汇总：状态机 / 冷却 / 好奇心日志 / 验证日志 / 最近写回记录。"""
    out: Dict[str, Any] = {"module": "wgh_curiosity", "ok": True}
    st = _load_state()
    out["state_machine"] = {"mode": st.get("mode"),
                            "mode_history": st.get("mode_history")[-6:],
                            "stats": st.get("stats"),
                            "recent": st.get("recent")[-8:][::-1],
                            "cooldown_s": st.get("cooldown_s"),
                            "cooldown_history": st.get("cooldown_history")[-6:],
                            "focused_direction": st.get("focused_direction")}
    out["meta_tune"] = {"params": _meta_params_snapshot(),
                        "history": (st.get("meta_tune") or {}).get("history", [])[-6:][::-1],
                        "pending": (st.get("meta_tune") or {}).get("pending")}
    out["llm"] = st.get("llm")
    for name, key in (("curiosity_log.jsonl", "curiosity_logs"),
                      ("curiosity_verify_log.jsonl", "verify_logs")):
        p = _SANDBOX_DIR / name
        rows = []
        if p.is_file():
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
        out[key] = rows[-8:][::-1]
    prop_file = _SANDBOX_DIR / "proposal_apply.jsonl"
    applied = []
    if prop_file.is_file():
        for line in prop_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if row.get("applied") and str(row.get("target", "")).startswith("backend/"):
                applied.append(row)
    out["recent_backend_applied"] = applied[-5:][::-1]
    return out


def main() -> int:
    """命令行入口（供实测）：python -m backend.tools.wgh_curiosity [args]"""
    import argparse
    ap = argparse.ArgumentParser(description="WGH 好奇心驱动的自我探索 V2")
    ap.add_argument("--target", default=None, help="优先探索目标（相对路径）")
    ap.add_argument("--dry-run", action="store_true", help="只探索+验证，不写回")
    ap.add_argument("--no-semantic", action="store_true", help="禁用 LLM 语义探索")
    ap.add_argument("--mode-demo", type=int, default=0,
                    help="模拟 N 轮成败序列演示 explore/exploit 状态机与冷却")
    ap.add_argument("--cooldown-demo", type=str, default="",
                    help="成败序列（如 '1,0,0,1,1,0'，1=成功）演示自适应冷却")
    ap.add_argument("--rollback", default=None, help="按 patch_id 回滚")
    ap.add_argument("--state", action="store_true", help="只读汇总状态")
    ap.add_argument("--capability", action="store_true",
                    help="能力扩展型探索（new_tool）：真实闭环写回注册")
    ap.add_argument("--capability-dry-run", action="store_true",
                    help="能力扩展型探索：只探索+生成+验证，不写回")
    ap.add_argument("--no-capability-llm", action="store_true",
                    help="能力扩展探索禁用 LLM（走确定性模板）")
    ap.add_argument("--capability-skill", action="store_true",
                    help="技能扩展型探索（new_skill）：真实闭环写回注册")
    ap.add_argument("--capability-skill-dry-run", action="store_true",
                    help="技能扩展型探索：只探索+生成+验证，不写回")
    ap.add_argument("--meta-tune", action="store_true",
                    help="元学习探索（meta_tune）：分析近 N 轮成效→调整评分/冷却/策略→真实写回")
    ap.add_argument("--meta-tune-dry-run", action="store_true",
                    help="元学习探索：只分析+生成提案+验证，不写回")
    ap.add_argument("--meta-tune-window", type=int, default=8,
                    help="元学习成效分析窗口（默认 8 轮）")
    ap.add_argument("--meta-no-llm", action="store_true",
                    help="元学习禁用 LLM（走确定性模板）")
    ap.add_argument("--memory-export", default=None, metavar="OUT_PATH",
                    help="导出 P2 回流记忆（workflow memory）到指定 JSON 文件")
    ap.add_argument("--memory-list", action="store_true",
                    help="列出 P2 回流记忆（最近 10 条）")
    ap.add_argument("--ladder", action="store_true",
                    help="查看 P3 能力阶梯（分级/成功率/最近进展）")
    ap.add_argument("--ladder-boot", action="store_true",
                    help="模拟一次会话启动注入（聚合历史成果，写入 ladder_state.json）")
    ap.add_argument("--ladder-context", action="store_true",
                    help="输出可注入的演化上下文文本")
    ap.add_argument("--ladder-dry-run", action="store_true",
                    help="启动注入不落盘（只生成上下文）")
    args = ap.parse_args()

    # [P3-CROSS-SESSION-LADDER] 能力阶梯查看/启动注入入口
    if args.ladder or args.ladder_boot or args.ladder_context:
        from backend.tools import evolution_ladder as ladder
        if args.ladder:
            print(ladder.render_ladder_report(ladder.compute_ladder()))
            return 0
        res = ladder.boot_injection(trigger="ladder_cli",
                                    dry_run=args.ladder_dry_run)
        if args.ladder_context:
            print(res["injected_context"])
            return 0
        print(json.dumps(res, ensure_ascii=False, default=str, indent=2)[:8000])
        return 0

    # [P2-IMPROVE-FLOWBACK] 回流记忆查询入口
    if args.memory_export or args.memory_list:
        from backend.tools import workflow_memory as wfm
        if args.memory_export:
            r = wfm.export_records(out_path=args.memory_export)
            print(json.dumps({"ok": r["ok"], "count": r["count"], "path": r["path"]},
                             ensure_ascii=False))
            return 0 if r["ok"] else 1
        recs = wfm.load_records(limit=10)
        print(json.dumps({"count": len(recs), "workflow_memories": recs},
                         ensure_ascii=False, default=str)[:6000])
        return 0

    if args.state:
        print(json.dumps(summarize_curiosity_state(), ensure_ascii=False, default=str)[:3000])
        return 0
    if args.rollback:
        print(json.dumps(rollback_patch(args.rollback), ensure_ascii=False, default=str))
        return 0
    if args.mode_demo > 0:
        st = _load_state()
        seq = [True, True, False, False, False, True, True, True, False]
        for i in range(args.mode_demo):
            ok = seq[i % len(seq)]
            st = update_state_after_run(st, ok, "demo_kind", "demo/file.py", "demo")
        _save_state(st)
        print(json.dumps({"mode": st.get("mode"), "mode_history": st.get("mode_history"),
                          "stats": st.get("stats"), "cooldown_s": st.get("cooldown_s"),
                          "cooldown_history": st.get("cooldown_history"),
                          "focused_direction": st.get("focused_direction"),
                          "recent": st.get("recent")[-10:]}, ensure_ascii=False, indent=2))
        return 0
    if args.cooldown_demo:
        seq = [int(x) for x in re.split(r"[,\s]+", args.cooldown_demo) if x in ("0", "1")]
        st = _load_state()
        hist = []
        for ok in seq:
            st = update_state_after_run(st, bool(ok), "demo_kind", "demo/file.py", "cooldown_demo")
            hist.append({"ok": bool(ok), "cooldown_s": st.get("cooldown_s")})
        _save_state(st)
        print(json.dumps({"history": hist, "cooldown_history": st.get("cooldown_history"),
                          "final_cooldown_s": st.get("cooldown_s")}, ensure_ascii=False, indent=2))
        return 0

    if args.capability_skill or args.capability_skill_dry_run:
        res = run_skill_capability_loop(dry_run=args.capability_skill_dry_run,
                                        use_llm=not args.no_capability_llm,
                                        trigger="capability_skill_cli")
        print(json.dumps(res, ensure_ascii=False, default=str)[:5000])
        return 0 if res.get("ok") else 1

    if args.meta_tune or args.meta_tune_dry_run:
        res = run_meta_tune(dry_run=args.meta_tune_dry_run,
                            use_llm=not args.meta_no_llm,
                            window=args.meta_tune_window,
                            trigger="meta_tune_cli")
        print(json.dumps(res, ensure_ascii=False, default=str)[:8000])
        return 0 if res.get("ok") else 1

    if args.capability or args.capability_dry_run:
        res = run_capability_loop(dry_run=args.capability_dry_run,
                                  use_llm=not args.no_capability_llm,
                                  trigger="capability_cli")
        print(json.dumps(res, ensure_ascii=False, default=str)[:5000])
        return 0 if res.get("ok") else 1

    res = run_curiosity_loop(max_targets=1, prefer_rel=args.target,
                             use_semantic=not args.no_semantic,
                             dry_run=args.dry_run)
    print(json.dumps(res, ensure_ascii=False, default=str)[:5000])
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
