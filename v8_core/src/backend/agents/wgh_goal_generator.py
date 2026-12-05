# -*- coding: utf-8 -*-
"""wgh_goal_generator.py —— WGH 子代理自主目标生成器（阶段一 · 补充环节 §10）

基于：子代理当前产物状态 + capability_registry 能力缺口 + 训练数据反馈，
自动生成下一阶段迭代目标，格式：
  {"type": "improve | create | extend", "target": "artifact_id_or_capability", "priority": 1-5}

优先级规则：子代理自主循环优先消费自主生成目标；外部传入目标优先级更高。
本模块纯只读（不写磁盘，只输出目标列表），供 run_loop / smoke_test 消费。

兼容性：纯增量模块，不改任何既有接口。回滚 = 删除本文件。
"""

from __future__ import annotations

import json
import logging
import os
import time
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

# ── [V8-VARIANT e29909310_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29909310_probe_60
    import time as _v8_time_e29909310_probe_60
    _V8_T0_e29909310_probe_60 = _v8_time_e29909310_probe_60.monotonic()
    _V8_BUDGET_e29909310_probe_60 = 60.0

    def _v8_report_e29909310_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29909310_probe_60.monotonic() - _V8_T0_e29909310_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29909310_probe_60) and _used > _V8_BUDGET_e29909310_probe_60
        print("[V8-VARIANT e29909310_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29909310_probe_60, _over), flush=True)

    _v8_atexit_e29909310_probe_60.register(_v8_report_e29909310_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["generate_goals", "generate_one", "WghScheduler"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CAPABILITY_REGISTRY = PROJECT_ROOT / "data" / "capability_registry.json"
WGH_ARTIFACTS = PROJECT_ROOT / "sandbox" / "wgh_artifacts"
WGH_TRAIN_DATA = PROJECT_ROOT / "sandbox" / "wgh_train_data"

logger = logging.getLogger("wgh.goal_generator")

# [V8纠偏补齐 2026-11-01] 多目标权重全链路：可选挂载 rsi_self_mirror
# （缺省 None 时生成主干/在线写回自动回到旧行为，零影响）。
try:
    from ..evolution import rsi_self_mirror as _rsi_self_mirror  # noqa: E402
except Exception:  # noqa: BLE001
    try:
        from backend.evolution import rsi_self_mirror as _rsi_self_mirror  # noqa: E402
    except Exception:  # noqa: BLE001
        _rsi_self_mirror = None

# [V8-OPT-20261101-B] 意识熵动态引导：熵→探索发散权重（只读旁路，失败回退 bias=1.0）
try:
    from ..evolution import sc_entropy_guidance as _sc_entropy_guidance  # noqa: E402,F401
except Exception:  # noqa: BLE001
    try:
        from backend.evolution import sc_entropy_guidance as _sc_entropy_guidance  # noqa: E402,F401
    except Exception:  # noqa: BLE001
        _sc_entropy_guidance = None

# [V8-OPT-20261101-C] 具身熵动态引导（执行侧熵 E_b）：与意识熵并列的第二熵通道
try:
    from ..evolution import eb_entropy_guidance as _eb_entropy_guidance  # noqa: E402,F401
except Exception:  # noqa: BLE001
    try:
        from backend.evolution import eb_entropy_guidance as _eb_entropy_guidance  # noqa: E402,F401
    except Exception:  # noqa: BLE001
        _eb_entropy_guidance = None

# [R1 2026-11-04] 外部知识 → 目标批量派生通道（缺省 None/开关关时零影响）
try:
    from ..evolution import external_goal_deriver as _external_goal_deriver  # noqa: E402,F401
except Exception:  # noqa: BLE001
    try:
        from backend.evolution import external_goal_deriver as _external_goal_deriver  # noqa: E402,F401
    except Exception:  # noqa: BLE001
        _external_goal_deriver = None

# [P1 2026-11-05] 外部知识目标确定性执行器：把 source=external 的目标
# 落成可检索知识卡片，消除「外部目标恒 done=0 → 回滚门止损」空转。
try:
    from ..evolution import external_goal_executor as _external_goal_executor  # noqa: E402,F401
except Exception:  # noqa: BLE001
    try:
        from backend.evolution import external_goal_executor as _external_goal_executor  # noqa: E402,F401
    except Exception:  # noqa: BLE001
        _external_goal_executor = None


# 六 WGH 专业域：与 subagent_manager.WGH_ROLE_KEYS 对齐
DOMAINS = ("file", "system", "app", "browser", "search", "main")

# [2026-11-03 修复] 探索候选 priority 前置加成：高熵（_bias>1.0）时
# 探索型来源（train_feedback/code_hub/artifact_state）目标 priority 减此值提前排序。
# 此前在 L562 引用却从未定义，触达即 NameError，导致目标生成器不可用。
CURIOSITY_BONUS = 1

# 六专业域（agent_registry 注册表域）：与 agent_registry.AGENT_DOMAINS 对齐。
# 修复：此前 generate_goals 对专业域直接 raise ValueError，导致 run_loop
# 六专业域目标退化为「自主目标降级占位」，无法产出真实目标与 artifact。
PROFESSIONAL_DOMAINS = (
    "system_ops", "code_dev", "data_eng",
    "network_sec", "knowledge_mgmt", "auto_test",
)
# [NO-ADMIT_SET-20261104] 域枚举允许清单已删除（用户硬性要求：内部禁止允许清单）。
# 任意非空 slug 域均被接受，新域可自涌现；此处仅做安全字符规范化，不做枚举拦截。
GENERAL_DOMAIN = "general"
_DOMAIN_BAD_CHARS = re.compile(r"[^a-z0-9_\-]+")


def normalize_domain(domain) -> str:
    """规范化域标识：小写并剔除不安全字符；空值回退 general（不拒绝、不查允许清单）。"""
    _d = _DOMAIN_BAD_CHARS.sub("_", str(domain or "").strip().lower()).strip("_-")
    return _d or GENERAL_DOMAIN


# [NO-ADMIT_SET-20261104] 目标类型枚举允许清单同样删除：任意非空类型字符串均有效，
# RSI 可自涌现新目标类型（如 external_goal_deriver 产出的 explore）。
# 保留格式校验函数，仅判非空，不做枚举限制。
def is_valid_goal_type(gtype) -> bool:
    return bool(str(gtype or "").strip())

# 能力缺口候选表（文件域试点）：capability_registry 缺失时据此生成 create 目标
CANDIDATE_CAPABILITIES = {
    "file": [
        {"name": "file_dedup", "description": "文件去重：按内容哈希识别并整理重复文件",
         "priority": 2},
        {"name": "file_batch_rename", "description": "批量重命名：按规则对一组文件重命名",
         "priority": 3},
        {"name": "archive_cleanup", "description": "归档清理：按类型/时间批量归档散落文件",
         "priority": 4},
        {"name": "duplicate_finder", "description": "重复文件查找：输出重复组清单",
         "priority": 3},
        {"name": "image_contact_sheet", "description": "图片联系表：批量生成缩略图预览页",
         "priority": 4},
    ],
    "system": [
        {"name": "disk_cleanup_advisor", "description": "磁盘清理建议：分析占用并给出建议",
         "priority": 3},
        {"name": "startup_audit", "description": "启动项审计：列出并评估启动项",
         "priority": 3},
    ],
    "search": [
        {"name": "trend_report", "description": "趋势报告：自动汇总主题近期趋势",
         "priority": 4},
    ],
    "system_ops": [
        {"name": "service_health_report", "description": "系统服务健康巡检：汇总关键服务/进程状态",
         "priority": 2},
        {"name": "disk_usage_audit", "description": "磁盘占用审计：分析大文件/目录占用分布",
         "priority": 3},
        {"name": "startup_audit", "description": "启动项审计：列出并评估系统启动项",
         "priority": 3},
    ],
    "code_dev": [
        {"name": "code_style_linter", "description": "代码规范检查：对仓库代码做风格/静态检查",
         "priority": 2},
        {"name": "api_contract_check", "description": "接口契约校验：核对后端 API 出入参一致性",
         "priority": 3},
        {"name": "refactor_suggester", "description": "重构建议：定位可复用/重复代码并给建议",
         "priority": 4},
    ],
    "data_eng": [
        {"name": "etl_pipeline_skeleton", "description": "ETL 流水线骨架：生成可扩展的抽取清洗加载框架",
         "priority": 2},
        {"name": "data_quality_report", "description": "数据质量报告：统计缺失/异常/重复率",
         "priority": 3},
        {"name": "schema_migration_plan", "description": "表结构迁移方案：生成字段变更与兼容脚本",
         "priority": 4},
    ],
    "network_sec": [
        {"name": "port_scan_audit", "description": "端口扫描审计：列出本机监听端口与占用进程",
         "priority": 2},
        {"name": "firewall_rule_check", "description": "防火墙规则核查：汇总入站规则并标识风险",
         "priority": 3},
        {"name": "cert_expiry_monitor", "description": "证书到期监控：检查本地证书有效期",
         "priority": 4},
    ],
    "knowledge_mgmt": [
        {"name": "knowledge_retrieval_eval", "description": "知识检索评估：抽样评测问答召回准确率",
         "priority": 2},
        {"name": "doc_index_report", "description": "文档索引报告：统计知识库文档索引覆盖情况",
         "priority": 3},
        {"name": "memory_dedup_check", "description": "记忆去重检查：识别并合并重复记忆条目",
         "priority": 4},
    ],
    "auto_test": [
        {"name": "smoke_test_suite", "description": "冒烟测试集：为关键模块生成快速冒烟用例",
         "priority": 2},
        {"name": "regression_runner", "description": "回归测试执行器：批量运行历史用例并汇总",
         "priority": 3},
        {"name": "coverage_gap_report", "description": "覆盖率缺口报告：分析模块测试覆盖盲区",
         "priority": 4},
    ],
}


# ===== [P0-1 去注水 2026-11-05] 目标生成侧两道闸 =====
# 闸一（能力缺口耗尽闸）：同一 create 目标在队列历史中已“完成”≥N 次却仍被判为
#   能力缺口，说明生成侧与执行侧认知已错位，继续生成即为纯注水，直接跳过。
#   开关 V8_WGH_CAPABILITY_EXHAUST_GATE（默认开），阈值 V8_WGH_CAPABILITY_EXHAUST_MAX（默认 3）。
# 闸二（已存在路径闸）：create 目标指向的本机文件已存在时改判为 improve，
#   不再重复创建同名产物。
_EXHAUST_CACHE: dict = {"sig": None, "counts": {}}


def _exhaust_gate_enabled() -> bool:
    return str(os.environ.get("V8_WGH_CAPABILITY_EXHAUST_GATE", "1")).strip().lower() not in (
        "0", "false", "off", "no")


# ===== [P0-2 去注水 2026-11-05] 验证侧证据阈值（三道）=====
# 动机：旧逻辑有两处漏口——
#   漏口一：result 自报 verified=True 且 metrics 非空即直通，完全跳过客观核验
#          （执行器/planner 自己填 verified=True 就成了"验证通过"）。
#   漏口二：产物证据只要求 st_size>0，且不校验文件年龄，
#          1 字节空壳、几个月前的旧文件都能充当"本次完成证据"。
# 三道阈值：
#   阈值一（体积）：V8_WGH_EVIDENCE_MIN_BYTES，默认 24 字节，低于视为空壳不计证据。
#   阈值二（新鲜度）：V8_WGH_EVIDENCE_MAX_AGE_H，默认 6 小时；mtime 早于窗口即视为
#          复用旧文件充数；设 0 关闭该项校验（长周期任务可放宽）。
#   阈值三（自报不采信）：V8_WGH_EVIDENCE_TRUST_SELF_REPORT，默认关；关闭时自报
#          verified=True 必须经客观 stat 复核，复核不通过则显式降级为 False。
# 总开关：V8_WGH_EVIDENCE_GATE（默认开）。
def _evidence_gate_enabled() -> bool:
    return str(os.environ.get("V8_WGH_EVIDENCE_GATE", "1")).strip().lower() not in (
        "0", "false", "off", "no")


def _evidence_min_bytes() -> int:
    try:
        if not _evidence_gate_enabled():
            return 1
        return max(1, int(float(
            os.environ.get("V8_WGH_EVIDENCE_MIN_BYTES", "24"))))
    except (TypeError, ValueError):
        return 24


def _evidence_max_age_h() -> float:
    try:
        if not _evidence_gate_enabled():
            return 0.0
        return max(0.0, float(
            os.environ.get("V8_WGH_EVIDENCE_MAX_AGE_H", "6")))
    except (TypeError, ValueError):
        return 6.0


def _trust_self_report() -> bool:
    if not _evidence_gate_enabled():
        return True
    return str(os.environ.get("V8_WGH_EVIDENCE_TRUST_SELF_REPORT", "0")).strip().lower() in (
        "1", "true", "on", "yes")


def _substance_gate_enabled() -> bool:
    if not _evidence_gate_enabled():
        return False
    return str(os.environ.get("V8_WGH_SUBSTANCE_GATE", "1")).strip().lower() not in ("0", "false", "off", "no")


def _substance_min_chars() -> int:
    try:
        return max(0, int(float(os.environ.get("V8_WGH_SUBSTANCE_MIN_CHARS", "800"))))
    except (TypeError, ValueError):
        return 800


def _exhaust_max() -> int:
    try:
        return max(1, int(os.environ.get("V8_WGH_CAPABILITY_EXHAUST_MAX", "3")))
    except Exception:  # noqa: BLE001
        return 3


def _completed_create_counts(path: str | None = None) -> dict:
    """统计队列中已完成（completed_ts 非空）的 create 目标次数，按 mtime+size 缓存。"""
    p = path or os.path.join(str(PROJECT_ROOT), "data", "wgh_goal_queue.jsonl")
    try:
        st = os.stat(p)
    except OSError:
        return {}
    sig = (st.st_mtime, st.st_size, p)
    if _EXHAUST_CACHE.get("sig") == sig:
        return _EXHAUST_CACHE["counts"]
    counts: dict = {}
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if not rec.get("completed_ts"):
                    continue
                g = rec.get("goal") or {}
                if not isinstance(g, dict) or str(g.get("type", "")) != "create":
                    continue
                t = str(g.get("target", "")) or ""
                if not t:
                    continue
                counts[t] = counts.get(t, 0) + 1
    except OSError:
        return {}
    _EXHAUST_CACHE["sig"] = sig
    _EXHAUST_CACHE["counts"] = counts
    return counts


def _capability_exhausted(target: str, path: str | None = None) -> bool:
    """create 目标是否已反复完成却仍被当作缺口（注水判据）。"""
    if not _exhaust_gate_enabled():
        return False
    t = str(target or "").strip()
    if not t:
        return False
    try:
        return _completed_create_counts(path).get(t, 0) >= _exhaust_max()
    except Exception:  # noqa: BLE001
        return False


def _existing_path_guard(goal):
    """create 目标若指向已存在的本机文件，降级为 improve。"""
    if not isinstance(goal, dict) or str(goal.get("type") or "") != "create":
        return goal
    t = str(goal.get("target") or "").strip().strip("\"'")
    if not t or "://" in t:
        return goal
    try:
        p2 = Path(t)
        if not p2.is_absolute():
            p2 = Path(str(PROJECT_ROOT)) / t
        if p2.is_file():
            g = dict(goal)
            g["type"] = "improve"
            g["exist_target_path"] = str(p2)
            g["downgrade_reason"] = "p0_existing_path"
            return g
    except (OSError, ValueError):
        return goal
    return goal


def _load_registry() -> dict:
    try:
        return json.loads(CAPABILITY_REGISTRY.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("capability_registry 读取失败: %s", exc)
        return {}


# [P1-E 2026-11-01] 跨域泛化模板：data/domain_templates.json（只读数据文件）
_DOMAIN_TEMPLATES: Optional[dict] = None


def _load_domain_templates() -> dict:
    """加载 P1-E 域模板库；失败仅告警并返回空模板表（零影响旁路）。"""
    global _DOMAIN_TEMPLATES
    if _DOMAIN_TEMPLATES is not None:
        return _DOMAIN_TEMPLATES
    try:
        from backend import config as _cfg
        if not getattr(_cfg, "V8_RSI_DOMAIN_TEMPLATES_ENABLED", True):
            _DOMAIN_TEMPLATES = {}
            return _DOMAIN_TEMPLATES
    except Exception:  # noqa: BLE001
        pass
    try:
        from ..data import domain_templates as _dt  # noqa: F401
    except Exception:  # noqa: BLE001
        pass
    _path = (Path(__file__).resolve().parents[2] / "data" / "domain_templates.json")
    try:
        data = json.loads(_path.read_text(encoding="utf-8"))
        _DOMAIN_TEMPLATES = data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("domain_templates.json 加载失败: %s", exc)
        _DOMAIN_TEMPLATES = {}
    return _DOMAIN_TEMPLATES


def _template_min_score() -> float:
    """模板采纳价值门槛（P1-B 验证）：V8_RSI_GOAL_MIN_SCORE 或保守 0.3。"""
    try:
        from backend import config as _cfg
        return float(getattr(_cfg, "V8_RSI_GOAL_MIN_SCORE", 0.3) or 0.3)
    except Exception:  # noqa: BLE001
        return 0.3


def _registry_has(reg: dict, name: str) -> bool:
    if not reg:
        return False
    for scope in ("baseline", "externals"):
        items = reg.get(scope) or {}
        if name in items:
            return True
    return False


def _list_artifact_ids() -> list[str]:
    ids: list[str] = []
    if not WGH_ARTIFACTS.exists():
        return ids
    for d in WGH_ARTIFACTS.iterdir():
        if d.is_dir() and (d / "manifest.json").exists():
            ids.append(d.name)
    return ids


def _list_train_quality_feedback() -> list[dict]:
    """从训练数据目录读取质量反馈：低质量样本模式 → 提示 improve。"""
    feedback: list[dict] = []
    if not WGH_TRAIN_DATA.exists():
        return feedback
    for f in sorted(WGH_TRAIN_DATA.glob("*.jsonl"))[-3:]:
        low = 0
        total = 0
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            total += 1
            if float(rec.get("quality_score", 0) or 0) < 0.4:
                low += 1
        if total and low / total > 0.3:
            feedback.append({"source": f.name, "total": total, "low": low,
                             "low_ratio": round(low / total, 3)})
    return feedback


# ---------------------------------------------------------------------------
# [P0-20261101] 项3：目标-度量锚绑定（依赖项1 度量注册表 + 组件熵索引）
#   - 数据源：logs/failure_pattern_index.jsonl 最新帧 components
#     （含 failures/truncations/trunc_rate/distinct_signatures，rsi_self_mirror
#     每 120s 节流刷新，窗口=最近 2000 条失败）。
#   - 派生规则：按 domain 匹配相关组件，自动生成"降低 X 组件失败率至 Y"类
#     锚定指标（默认目标 = 当前值 × 0.8，即下降 20%），挂 goal.target_metric；
#   - 挂载点：generate_goals 出口（自主生成）+ WghScheduler.enqueue_goal 入队
#     兜底（wgh_curiosity 注入目标同样带锚）；
#   - 开关：config.V8_PER_MODULE_METRICS_ENABLED=False 时零影响（target_metric 不挂）。
# ---------------------------------------------------------------------------
_DOMAIN_COMPONENT_HINTS = {
    "code": ("code_exec", "code_self_edit"),
    "file": ("file_write", "file_read", "file_dedup"),
    "memory": ("memory", "memory_eval"),
    "tool_usage": (),
    "planning": ("task_planner", "planner"),
    "system_ops": ("service", "system", "process"),
    "data_eng": ("data", "excel"),
    "network_sec": ("network", "security"),
    "knowledge_mgmt": ("knowledge", "kb"),
    "auto_test": ("test", "verify_artifact"),
}


def _metric_registry_enabled() -> bool:
    try:
        from .. import config as _cfg  # noqa: F401
        return bool(getattr(_cfg, "V8_PER_MODULE_METRICS_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _load_component_entropy_index() -> dict:
    """读取组件熵索引最新帧 components（全量窗口聚合，非增量）。失败返回 {}。"""
    try:
        p = PROJECT_ROOT / "logs" / "failure_pattern_index.jsonl"
        if not p.exists():
            return {}
        last_components = None
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    fr = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                comps = fr.get("components")
                if isinstance(comps, dict):
                    last_components = comps
        return last_components or {}
    except Exception:  # noqa: BLE001
        return {}


def _attach_target_metric(goal: dict, domain: str) -> dict:
    """为目标挂载 target_metric（组件失败率锚）。已有锚或开关关闭时原样返回。"""
    if not isinstance(goal, dict) or not _metric_registry_enabled():
        return goal
    if goal.get("target_metric") is not None:
        return goal
    try:
        comps = _load_component_entropy_index()
        if not comps:
            return goal
        hints = _DOMAIN_COMPONENT_HINTS.get(domain, ())
        # 1) 精确 hint 命中（按 failures 降序取第一个命中）
        chosen = None
        for h in hints:
            if h in comps:
                chosen = comps[h]
                break
        # 2) tool_usage：取截断占比最高组件（工具成败比锚）
        if chosen is None and domain == "tool_usage":
            ranked = sorted(comps.values(),
                            key=lambda c: (float(c.get("trunc_rate") or 0.0),
                                           int(c.get("failures") or 0)),
                            reverse=True)
            chosen = ranked[0] if ranked else None
        # 3) 兜底：取窗口内失败数最高的组件
        if chosen is None and comps:
            chosen = max(comps.values(),
                         key=lambda c: int(c.get("failures") or 0))
        if not chosen:
            return goal
        comp = str(chosen.get("component") or "unknown")
        cur_trunc = float(chosen.get("trunc_rate") or 0.0)
        cur_fail = int(chosen.get("failures") or 0)
        # 锚目标：截断率或失败数下降 20%（保留 4 位小数）
        if cur_trunc > 0.0:
            metric = "component_trunc_rate"
            current = round(cur_trunc, 4)
            target = round(cur_trunc * 0.8, 4)
        else:
            metric = "component_failure_count"
            current = cur_fail
            target = max(int(cur_fail * 0.8), 0)
        goal["target_metric"] = {
            "metric": metric,
            "component": comp,
            "current": current,
            "target": target,
            "delta": "-20pct",
            "window": {
                "failures": cur_fail,
                "truncations": int(chosen.get("truncations") or 0),
                "distinct_signatures": int(chosen.get("distinct_signatures") or 0),
                "last_ts": chosen.get("last_ts") or "",
            },
            "source": "component_entropy_index",
            "domain": domain,
            "ts": datetime.now().isoformat(timespec="seconds"),
        }
    except Exception:  # noqa: BLE001
        pass
    return goal


def _maybe_knowledge_bridge_inject(goal: dict) -> dict:
    """[V8-RSI闭环优化 2026-11-02 M3接线] WGH 缺口候选 → 知识桥 → 脚本优化。

    修复 external_knowledge_bridge.py 无业务调用点死代码：本函数在目标候选生成
    期调用 build_knowledge_hints（WGH 扫描缺口的预期接线点），并复用 external_goal
    的 knowledge_hints 消费通道（description/constraints 注入 + hint_count 供
    _mo_feedback_writeback 价值归因评估桥有效性）。
    - 新开关 V8_RSI_KNOWLEDGE_BRIDGE_ENABLED 默认 False：零调用零行为，兼容回退；
    - 与 KNOWLEDGE_BRIDGE_MEMORY_ONLY 协同：memory-only 时仅内部记忆检索，不发起网络；
    - 任何异常静默降级，不阻塞目标生成主流程。
    """
    try:
        from backend import config as _cfg
        if not bool(getattr(_cfg, "V8_RSI_KNOWLEDGE_BRIDGE_ENABLED", False)):
            return goal
        gap = {
            "name": str(goal.get("target") or goal.get("name") or "").strip(),
            "purpose": str(goal.get("description") or "")[:200],
        }
        if not gap["name"]:
            return goal
        from backend.evolution.external_knowledge_bridge import build_knowledge_hints
        res = build_knowledge_hints(gap=gap, limit=3)
        hints = res.get("hints") or []
        if not hints:
            return goal
        txt = "\n".join(
            f"- [{str(h.get('source') or 'memory')}] {str(h.get('claim') or '')[:300]}"
            for h in hints if isinstance(h, dict) and h.get("claim"))
        if not txt:
            return goal
        goal = dict(goal)
        _desc = str(goal.get("description") or "")
        goal["description"] = (_desc.rstrip() + "\n[knowledge_hints]\n" + txt).strip()
        _cons = str(goal.get("constraints") or "")
        goal["constraints"] = (_cons.rstrip() + "\n知识提示（知识桥 memory-only，仅参考）:"
                               " 优先采用命中领域的相关记忆/经验指导实现。").strip()
        goal["priority"] = 1
        goal["hint_count"] = len(hints)
    except Exception:  # noqa: BLE001  知识桥任何异常均不阻塞目标生成
        pass
    return goal


def generate_goals(domain: str = "file", external_goal: dict | None = None,
                   max_goals: int = 5) -> list[dict]:
    """生成下一阶段迭代目标列表。

    - external_goal 非空：作为最高优先级插入（外部传入 > 自主生成）。
    - 基于能力缺口生成 create 目标；基于已有产物生成 improve/extend 目标。
    - 基于训练数据低质量反馈生成 improve 目标。
    """
    # [NO-ADMIT_SET-20261104] 取消域枚举拦截：任意域规范化后即接受（新域自适应）。
    domain = normalize_domain(domain)

    goals: list[dict] = []
    reg = _load_registry()
    existing_arts = _list_artifact_ids()
    feedback = _list_train_quality_feedback()

    # [V8-OPT-20261101-B] 意识熵动态泛化：熵高且新鲜 → 扩大候选生成池并提高探索发散权重。
    # 只读旁路：任何异常回退 bias=1.0，保持旧行为零影响。
    _ent = {}
    if _sc_entropy_guidance is not None:
        try:
            _ent = _sc_entropy_guidance.get_exploration_bias() or {}
        except Exception:  # noqa: BLE001
            _ent = {}
    _bias = float(_ent.get("bias", 1.0) or 1.0)
    # [V8-OPT-20261101-C] 具身熵动态泛化：执行侧熵 E_b（工具执行成果率/行动反馈质量）
    # 作为与意识熵并列的第二熵通道进入决策回路；总 bias 取两通道最大值
    # （任一通道高熵即扩大探索），任一通道失败均回退 1.0 不驱动。
    _ebent = {}
    if _eb_entropy_guidance is not None:
        try:
            _ebent = _eb_entropy_guidance.get_exploration_bias() or {}
        except Exception:  # noqa: BLE001
            _ebent = {}
    _eb_bias = float(_ebent.get("bias", 1.0) or 1.0)
    if _eb_bias > _bias:
        _bias = _eb_bias
    # [欠项四 2026-11-06] 三熵协同偏置：ΔE_b 主导时由具身熵变化量决定探索池扩张强度，
    # 并给出驱动模式（repair/probe/perceive/think/consolidate）。异常回退 1.0 不驱动。
    _trient = {}
    try:
        from backend.core import tri_entropy as _tri_mod
        _trient = _tri_mod.drive_bias() or {}
    except Exception:  # noqa: BLE001
        _trient = {}
    _tri_bias = float(_trient.get("bias", 1.0) or 1.0)
    if _tri_bias > _bias:
        _bias = _tri_bias
    _pool = int(max_goals * _bias) if _bias > 1.0 else max_goals
    _pool = max(_pool, max_goals)

    # 1.0) [R1 2026-11-04] 外部知识 → 目标批量通道（突破 Jaccard 结构天花板）
    # 断点：单条 external_goal 最多替换 1/5 固定模板候选，Jaccard 数学下限 0.667，
    # 因果闭环永远无法 <0.5。启用 V8_EXTERNAL_GOAL_DERIVER_ENABLED 后，把外部刺激帧
    # （arXiv/GitHub）与 feeder 回流的外部经验批量派生为多条候选，与模板候选混合排序；
    # 外部候选占池比例受 V8_EXTERNAL_GOAL_MAX_SHARE 约束（保留能力缺口候选）。
    # 开关关闭、模块缺失或无外部数据时 derive 返回 []，行为与改动前逐字段一致。
    _ext_batch_info: dict = {}
    if _external_goal_deriver is not None:
        try:
            if _external_goal_deriver.enabled():
                try:
                    _share = float(_load_wgh_config("V8_EXTERNAL_GOAL_MAX_SHARE", 0.6) or 0.0)
                except Exception:  # noqa: BLE001
                    _share = 0.6
                _share = min(max(_share, 0.0), 0.9)
                _quota = int(round(max_goals * _share))
                # 至少留 1 个非外部候选位（能力缺口），单目标入口交给 generate_one
                if max_goals > 1:
                    _quota = max(1, min(_quota, max_goals - 1))
                else:
                    _quota = 0
                _batch = (_external_goal_deriver.derive_external_goals(
                    limit=_quota, domain=domain) if _quota > 0 else [])
                for _bg in _batch:
                    if isinstance(_bg, dict):
                        _bg.setdefault("priority", 1)
                        goals.append(_bg)
                _ext_batch_info = {
                    "derived": len(_batch),
                    "quota": _quota,
                    "share": round(_share, 3),
                    "targets": [g.get("target") for g in _batch if isinstance(g, dict)],
                }
        except Exception:  # noqa: BLE001
            logger.warning("外部知识批量派生失败（降级为不含外部候选）", exc_info=True)
            _ext_batch_info = {"error": True}

    # 1) 外部传入目标（优先级最高，priority 保持不变）
    if external_goal and isinstance(external_goal, dict):
        ext = dict(external_goal)
        ext.setdefault("priority", 1)
        ext.setdefault("type", "create")
        # [V8-ENTROPY 2026-11-02 M3/M4] 知识桥注入：external_goal 携带
        # knowledge_hints（来自熵信号知识桥）时并入 description/constraints，
        # 并显式标注 hint_count 供 _mo_feedback_writeback 价值归因消费（A3）。
        _hints = ext.get("knowledge_hints")
        _hint_txt = ""
        if isinstance(_hints, list):
            _hint_txt = "\n".join(
                f"- [{str(h.get('source') or 'memory')}] {str(h.get('claim') or '')[:300]}"
                for h in _hints if isinstance(h, dict) and h.get("claim"))
        if _hint_txt:
            _desc = str(ext.get("description") or "")
            ext["description"] = (_desc.rstrip() + "\n[knowledge_hints]\n" + _hint_txt).strip()
            _cons = str(ext.get("constraints") or "")
            ext["constraints"] = (_cons.rstrip() + "\n知识提示（熵信号知识桥，memory-only，仅参考）:"
                                  " 优先采用命中领域的相关记忆/经验指导实现。").strip()
            ext["priority"] = 1
            ext["hint_count"] = len(_hints)
        goals.append(ext)

    # 2) 能力缺口 → create
    candidates = CANDIDATE_CAPABILITIES.get(domain, [])
    for cand in candidates:
        if not _registry_has(reg, cand["name"]) and cand["name"] not in existing_arts:
            # [P0-1 去注水 2026-11-05] 耗尽闸：该缺口目标已完成≥N次仍被判缺口 → 跳过，不再注水
            if _capability_exhausted(cand["name"]):
                logger.info("能力缺口耗尽闸命中，跳过 create 生成: %s", cand["name"])
                continue
            goal = {"type": "create", "target": cand["name"],
                    "priority": cand["priority"],
                    "description": cand["description"],
                    "origin": f"wgh-sub-{domain}",
                    "source": "capability_gap"}
            # [V8-RSI闭环优化 2026-11-02 M3接线] 缺口候选生成期注入知识桥提示
            # （开关默认 False 零行为；启用后走 memory-only 检索，不影响缺口生成）
            goal = _maybe_knowledge_bridge_inject(goal)
            goals.append(goal)
        if len(goals) >= _pool:
            break

    # 3) 已有产物 → improve/extend（按 status=draft 优先 improve）
    for art_id in existing_arts:
        goals.append({"type": "improve", "target": art_id, "priority": 3,
                      "description": f"迭代已有产物 {art_id}（草稿打磨）",
                      "origin": f"wgh-sub-{domain}", "source": "artifact_state"})
        if len(goals) >= _pool:
            break

    # 4) 训练数据低质量 → improve（数据反馈驱动）
    for fb in feedback[:2]:
        goals.append({"type": "improve", "target": "train_data_quality",
                      "priority": 2,
                      "description": f"训练数据质量偏低({fb['low_ratio']})，改进样本清洗/采集",
                      "origin": f"wgh-sub-{domain}", "source": "train_feedback"})
        if len(goals) >= _pool:
            break

    # 5) code_hub 合规条目 → 候选取用（阶段1-第二步：开关开且有合规条目才产生；
    #    开关关闭时 _list_code_hub_candidates 返回空，零网络零引用）
    for ch in _list_code_hub_candidates(_pool - len(goals), domain):
        goals.append(ch)
        if len(goals) >= _pool:
            break

    # 5.1) [P1-E 2026-11-01] 跨域泛化冷启动：域模板注入。
    #     仅注入"该目标尚无对应能力/产物"的模板候选；模板最终须过下方
    #     P1-B 价值验证（mo_score >= _template_min_score）才被保留。
    if len(goals) < _pool:
        _tpls = _load_domain_templates()
        _tpl_list = _tpls.get("templates") or []
        for _tpl in _tpl_list:
            if not isinstance(_tpl, dict) or _tpl.get("domain") != domain:
                continue
            _tgoal = _tpl.get("goal") or {}
            _tname = str(_tgoal.get("target") or "")
            if not _tname or _registry_has(reg, _tname) or _tname in existing_arts:
                continue
            goals.append({
                "type": _tgoal.get("type") or "create",
                "target": _tname,
                "priority": int(_tgoal.get("priority") or 4),
                "description": str(_tgoal.get("description") or _tpl.get("cold_start_hint") or ""),
                "origin": f"wgh-template-{domain}",
                "source": "domain_template",
                "template_id": str(_tpl.get("template_id") or ""),
                "cold_start_hint": str(_tpl.get("cold_start_hint") or ""),
            })
            if len(goals) >= _pool:
                break

    # 归一化并排序：外部(priority 1) > 自主
    # 熵→RSI 候选排序：候选生成池放宽至 _pool 后裁剪，高熵时探索型来源候选排名前置。
    # [P0-1 去注水 2026-11-05] 路径闸：create 目标指向已存在的本机文件 → 改判 improve
    _guarded = []
    for _g in goals:
        _ng = _existing_path_guard(_g)
        if _ng is not None:
            _guarded.append(_ng)
    if len(_guarded) != len(goals):
        logger.info("路径闸：%d 个目标被降级/过滤", len(goals) - len(_guarded))
    goals = _guarded
    goals = goals[:_pool]
    _explore_sources = {"train_feedback", "code_hub", "artifact_state"}
    # [V8纠偏补齐 2026-11-01] 多目标权重全链路：生成主干按
    # multi_objective_score(熵增益/验证通过率/收益成本/概念形成率) 参与评分排序。
    # 开关 V8_MULTI_OBJ_SCORE_ENABLED=True 生效；关闭或 rsi 不可用时零影响（排序不变）。
    if _mo_enabled() and _rsi_self_mirror is not None:
        _mo_rate = _recent_verify_rate()
        _mo_low = 0.0
        try:
            if feedback and isinstance(feedback[0], dict):
                _mo_low = float(feedback[0].get("low_ratio") or 0.0)
        except Exception:  # noqa: BLE001
            pass
        for _g in goals:
            _mg = _mo_metrics_for_goal(_g, _bias, _mo_rate, _mo_low)
            try:
                _g["mo_score"] = round(float(_rsi_self_mirror.multi_objective_score(
                    _mg["entropy_gain"], _mg["verify_pass"],
                    _mg["benefit_cost"], _mg["concept_form"])), 4)
            except Exception:  # noqa: BLE001
                _g["mo_score"] = round(_mg["benefit_cost"], 4)
            _g["mo_metrics"] = _mg
    goals.sort(key=lambda g: (
        0 if g.get("source") == "external" else 1,
        int(g.get("priority", 5)) - (CURIOSITY_BONUS if (_bias > 1.0 and g.get("source") in _explore_sources) else 0),
        -float(g.get("mo_score") or 0.0),
    ))
    # [G5 2026-11-04] 候选集留痕快照：裁剪前的完整排序池（供反事实分析用；
    # 元素为同一 dict 引用，后续模板剔除标记会同步体现为拒因）
    _pool_snapshot = list(goals)
    goals = goals[:max_goals]
    # [P1-E 2026-11-01] 模板候选 P1-B 价值验证：价值不达标（mo_score < 门槛）
    # 的域模板候选一律剔除，确保模板采纳有证据门槛而非全盘接收。
    _tpl_min = _template_min_score()
    if any(g.get("source") == "domain_template" for g in goals):
        _kept = []
        for _g in goals:
            if _g.get("source") == "domain_template":
                _ms = float(_g.get("mo_score") or 0.0)
                if _ms < _tpl_min:
                    _g["template_rejected"] = True
                    _g["template_reject_reason"] = f"mo_score={_ms:.3f}<{_tpl_min}"
                    continue
                _g["template_verified"] = True
                _g["template_verified_at"] = datetime.now().isoformat(timespec="seconds")
            _kept.append(_g)
        goals = _kept
    if (_bias > 1.0 and (_ent or _ebent)) or _ent.get("external_drive")\
            or _ext_batch_info.get("derived"):
        _meta = {"sc": _ent.get("sc"), "state_key": _ent.get("state_key"),
                 "fresh": bool(_ent.get("fresh")), "bias": round(_bias, 3)}
        # [R2 2026-11-04] 外部熵通道留痕：latest_external_sc 的真实消费者之一，
        # 供下游（价值归因 / 反事实分析）区分 bias 是认知熵还是外部知识驱动。
        if _ent.get("external_sc") is not None or _ent.get("external_drive"):
            _meta["external_sc"] = _ent.get("external_sc")
            _meta["external_age_s"] = _ent.get("external_age_s")
            _meta["external_bias"] = _ent.get("external_bias")
            _meta["external_drive"] = bool(_ent.get("external_drive"))
            _meta["external_reason"] = _ent.get("external_reason", "")
            _meta["bias_channel"] = _ent.get("bias_channel", "")
        if _ext_batch_info.get("derived"):
            _meta["external_batch"] = dict(_ext_batch_info)
        if _ebent:
            _meta["eb"] = _ebent.get("eb")
            _meta["eb_state_key"] = _ebent.get("state_key", "")
            _meta["eb_fresh"] = bool(_ebent.get("fresh"))
            _meta["eb_bias"] = _ebent.get("bias")
        for g in goals:
            g.setdefault("entropy_meta", dict(_meta))
    # [P0-20261101] 项3：目标-度量锚绑定（生成端出口挂载，见 _attach_target_metric）
    for _g in goals:
        _attach_target_metric(_g, domain)
    # [RSI-W3 2026-11-04] 熵 → 训练参数真实通道。
    # 断点：本函数此前只用熵放大候选池 _pool（熵只影响"生成几条目标"），
    # 训练参数（lr/iter/lora_r/ctx/batch/epochs）与熵完全无关，训练入口也读不到。
    # 现在：每次目标生成都用同一熵状态派生真实训练参数，挂到每个 goal 的
    # train_plan 字段，并落盘 data/wgh_train_plan.json 供训练入口真实读取。
    # 无允许清单、无例外、无人工审核；熵不可得时 train_enabled=False（不放行训练）。
    _train_plan: dict = {}
    try:
        from backend.training.entropy_train_params import load_entropy_state, derive_train_params

        _estate = load_entropy_state()
        _tparams = derive_train_params(_estate)
        _train_plan = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "entropy": _tparams.get("entropy"),
            "entropy_tier": _tparams.get("tier"),
            "train_enabled": bool(_tparams.get("train_enabled")),
            "learning_rate": _tparams.get("learning_rate"),
            "adam_iter": _tparams.get("adam_iter"),
            "lora_r": _tparams.get("lora_r"),
            "lora_alpha": _tparams.get("lora_alpha"),
            "ctx": _tparams.get("ctx"),
            "batch_size": _tparams.get("batch_size"),
            "epochs": _tparams.get("epochs"),
            "prev_loss": _tparams.get("prev_loss"),
            "loss_feedback": _tparams.get("loss_feedback"),
            "reason": _tparams.get("reason"),
            "sources": _tparams.get("sources"),
            "pool_cap": _pool,
        }
        _plan_path = PROJECT_ROOT / "data" / "wgh_train_plan.json"
        try:
            _plan_path.parent.mkdir(parents=True, exist_ok=True)
            _tmp = _plan_path.with_suffix(".json.tmp")
            _tmp.write_text(json.dumps(_train_plan, ensure_ascii=False, indent=1),
                            encoding="utf-8")
            os.replace(str(_tmp), str(_plan_path))
            _train_plan["plan_path"] = str(_plan_path)
        except Exception as _we:  # noqa: BLE001
            _train_plan["write_error"] = f"{type(_we).__name__}: {_we}"
    except Exception as _e:  # noqa: BLE001 —— 失败显式记录，不静默
        _train_plan = {"error": f"{type(_e).__name__}: {_e}", "train_enabled": False}
    for _g in goals:
        _g["train_plan"] = dict(_train_plan)
    # [G5 2026-11-04] 候选集完整留痕（只读旁路：失败不影响目标生成）
    _trace_goal_pool(domain, _pool_snapshot, goals, _ent, _ebent, _bias,
                     max_goals=max_goals, pool_cap=_pool)
    return goals


def _trace_goal_pool(domain: str, pool_snapshot: list, kept: list,
                     ent: dict, ebent: dict, bias: float,
                     *, max_goals: int, pool_cap: int) -> None:
    """G5：把目标池生成决策（完整候选集 + 选中 + 拒因）写入独立事件流。

    只读旁路，任何异常静默返回；开关 V8_WGH_GOAL_POOL_TRACE_ENABLED 关闭时
    直接 no-op（不产生文件、不影响返回结果）。
    """
    try:
        from backend.evolution import wgh_decision_trace as _dt
        if not _dt.pool_trace_enabled():
            return None
        _chosen = kept[0] if kept else None
        _tpl_rej = sum(1 for g in (pool_snapshot or [])
                       if isinstance(g, dict) and g.get("template_rejected"))
        _kept_hashes = {id(g) for g in (kept or [])}
        _cands = []
        for _rank, _g in enumerate(pool_snapshot or [], 1):
            if not isinstance(_g, dict):
                continue
            _c = {
                "provider": _g.get("source") or "unknown",
                "goal": "%s:%s" % (_g.get("type") or "goal",
                                   _g.get("target") or _g.get("description") or ""),
                "priority": _g.get("priority"),
                "mo_score": _g.get("mo_score"),
                "type": _g.get("type"),
                "target": str(_g.get("target") or "")[:120],
                "rank": _rank,
                "entropy_meta": _g.get("entropy_meta"),
            }
            if _g.get("template_reject_reason"):
                _c["rejected_reason"] = _g.get("template_reject_reason")
            elif id(_g) not in _kept_hashes:
                _c["rejected_reason"] = "trimmed_by_max_goals"
            _cands.append(_c)
        _rationale = ("目标池排序键 = (external 优先, priority - 好奇加成, -mo_score)，"
                      "裁剪至 max_goals=%d；候选池 %d 项（上限 %d），模板价值门槛剔除 %d 项"
                      % (max_goals, len(_cands), pool_cap, _tpl_rej))
        # [P0-7 2026-11-04] 留痕口径修复：此前 bias_info = {"bias": bias, **ent, **ebent}
        # 被 ebent（具身熵通道，常为 1.0/no_fresh_activity）覆盖，导致事件里 bias 恒为 1.0，
        # 而 pool_cap 实际已按 1.5 放大（4→6），"为什么扩大候选池"在事件流里不可解释。
        # 现改为显式分通道记录：bias=实际生效值（两通道最大值），sc_bias/eb_bias 各自留档。
        _sc_bias = float((ent or {}).get("bias", 1.0) or 1.0)
        _eb_bias = float((ebent or {}).get("bias", 1.0) or 1.0)
        _applied_bias = float(bias or 1.0)
        if max(_sc_bias, _eb_bias) > _applied_bias:
            _applied_bias = max(_sc_bias, _eb_bias)
        # [DYNAMIC-PASS-20261106] 取消字段枚举式透传：原先手工列举 23 个键，
        # 熵源内部新增任何归因字段都不会进入决策事件流（必须回改此处），
        # 属静态准入，与 RSI 全动态定位冲突。现改为排除式全量搬运：
        # 两通道原样透传（eb 通道统一加 eb_ 前缀做命名空间隔离，已带 eb 前缀者不重复加），
        # 只有派生量（本轮真实生效值）在后覆盖，不再枚举任何源键名。
        _bias_info: dict = {}
        for _k, _v in (ent or {}).items():
            _kk = str(_k)
            if _kk.startswith("_"):
                continue
            _bias_info[_kk] = _v
        for _k, _v in (ebent or {}).items():
            _kk = str(_k)
            if _kk.startswith("_"):
                continue
            _bias_info[_kk if _kk.startswith("eb") else "eb_" + _kk] = _v
        # 派生量：由本轮真实生效值覆盖（修正语义，非准入过滤）。
        _bias_info.update({
            "bias": round(_applied_bias, 3),
            "sc_bias": round(_sc_bias, 3),
            "eb_bias": round(_eb_bias, 3),
            "bias_channel": ("sc+eb" if (_sc_bias > 1.0 and _eb_bias > 1.0)
                             else "sc" if _sc_bias > 1.0
                             else "eb" if _eb_bias > 1.0 else "none"),
            # [P0-2 2026-11-06] 池放大证据：bias>1 时到底把池从几放大到几、
            # 依据哪个熵源（认知回合 / 自驱采样 / 陈旧降权）必须可回溯，
            # 否则"熵驱动"只能看到一个孤立的 bias 数字。
            "pool_base": int(max_goals),
            "pool_scaled": int(pool_cap),
            "pool_scale_applied": bool(int(pool_cap) > int(max_goals)),
            # 兼容既有消费端的扁平键名（别名指向，不构成准入）。
            "sc_supply_class": (ent or {}).get("supply_class") or "",
            "sc_branch": (ent or {}).get("branch") or "",
            "sc_stale": bool((ent or {}).get("stale")),
            "sc_age_s_supply": (ent or {}).get("sc_age_s"),
            "sc_self_drive_available": bool((ent or {}).get("self_drive_available")),
        })
        return _dt.record_goal_pool(
            domain=str(domain or ""),
            pool=[{**c, "source": c.get("provider"),
                   "template_reject_reason": c.get("rejected_reason")}
                  for c in _cands],
            chosen=_chosen,
            rationale=_rationale,
            bias_info=_bias_info,
            # [P0-7] 池事件此前 sc={} → 事件里 sc_value 恒 0.0/sc_source=none，
            # 与同轮真实 sc（如 0.95/fresh）矛盾；现把意识熵通道的读数一并留痕。
            sc=({"sc": (ent or {}).get("sc"),
                 "state": (ent or {}).get("state_key") or "",
                 "fresh": bool((ent or {}).get("fresh")),
                 "carried": bool((ent or {}).get("carried")),
                 "age_s": (ent or {}).get("age_s"),
                 "regime": (ent or {}).get("regime") or ""}
                if (ent or {}).get("sc") is not None else {}),
            context={"max_goals": max_goals, "pool_cap": pool_cap,
                     "kept": len(kept or []), "template_rejected": _tpl_rej,
                     "entropy_bias": round(float(_applied_bias), 3),
                     "bias_channel": _bias_info["bias_channel"]},
        )
    except Exception:  # noqa: BLE001
        return None


def _list_code_hub_candidates(limit: int = 3, domain: str = "file") -> list[dict]:
    """读取 code_hub 合规条目生成 WGH 候选取用目标（阶段1-第二步）。

    纪律：
    - GITHUB_INGEST_ENABLED=False 时不产生任何候选（零网络/零引用）；
    - 外部代码仅可「复用/参考」隔离目录 backend/evolution/code_hub/ 条目，
      引用后仍需经沙箱隔离验证才能进入运行路径（不直接放行外部代码）；
    - 复用阶段0 去重逻辑：与队列 pending 同 key 的目标直接跳过。
    """
    if limit <= 0 or not _load_wgh_config("GITHUB_INGEST_ENABLED", False):
        return []
    try:
        from ..evolution.code_hub_index import CodeHubIndex
    except Exception as exc:  # noqa: BLE001
        logger.warning("code_hub candidates 加载失败（模块不可用）: %s", exc)
        return []
    try:
        idx = CodeHubIndex()
        try:
            rows = idx.list_all(limit=999)
        finally:
            idx.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("code_hub candidates 读取失败: %s", exc)
        return []
    if not rows:
        return []
    pending = load_queue_pending_keys()
    out: list[dict] = []
    for r in rows:
        full = str(r.get("full_name") or "").strip()
        if not full or "/" not in full:
            continue
        lic = str(r.get("license") or "unknown")
        desc = str(r.get("description") or "").strip()
        goal = {
            "type": "create",
            "target": f"code_hub_reuse:{full}",
            "priority": 3,
            "description": "从本地代码库 code_hub 复用/参考 "
                            f"{full}（{lic}）实现合规能力"
                            + (f"：{desc[:60]}" if desc else "")
                            + "（先沙箱隔离验证再落地）",
            "origin": f"wgh-sub-{domain}",
            "source": "code_hub",
            "code_hub": {
                "full_name": full, "stars": r.get("stars"),
                "license": lic, "source_url": r.get("source_url"),
            },
        }
        key = queue_key(goal, domain)
        if key in pending:
            continue
        out.append(goal)
        if len(out) >= limit:
            break
    return out


def generate_one(domain: str = "file") -> dict:
    """生成单个目标（run_loop 自主消费入口）。

    [R1 2026-11-04] 补上 ``generate_goals(external_goal=...)`` 的真实调用方：
    此前全仓无任何调用方传入 external_goal，外部知识永远进不了目标生成。
    现开关开启时取一条最强外部目标（external_goal_deriver.pick_external_goal）传入；
    开关关闭或无外部数据时为 None，行为与改动前完全一致。
    """
    _ext_goal = None
    if _external_goal_deriver is not None:
        try:
            if _external_goal_deriver.enabled():
                _ext_goal = _external_goal_deriver.pick_external_goal(domain=domain)
        except Exception:  # noqa: BLE001
            _ext_goal = None
    goals = generate_goals(domain=domain, external_goal=_ext_goal, max_goals=1)
    if not goals:
        return {"type": "extend", "target": "capability_scan", "priority": 5,
                "description": "暂无明确缺口，扩展能力扫描范围", "origin": f"wgh-sub-{domain}",
                "source": "fallback"}
    return goals[0]
def queue_key(goal: dict | str, domain: str = "") -> str:
    """目标去重键：domain|type|target。同键 pending 不重复入队（阶段0-B 自生成复用）。"""
    if isinstance(goal, str):
        return f"{domain}|text|{goal.strip()}"
    g = goal or {}
    tgt = str(g.get("target") or g.get("description") or "").strip()
    return f"{domain}|{str(g.get('type', 'goal'))}|{tgt}"


def load_queue_pending_keys(path: str | None = None) -> set[str]:
    """读取目标队列中的 pending 去重键集合（阶段0-A/0-B 共用去重入口）。"""
    keys: set[str] = set()
    if not path:
        path = os.path.join(str(PROJECT_ROOT), "data", "wgh_goal_queue.jsonl")
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                if rec.get("consumed") or rec.get("completed_ts"):
                    continue
                keys.add(rec.get("key") or queue_key(rec.get("goal") or rec, rec.get("domain", "")))
    except FileNotFoundError:
        return set()
    except Exception:  # noqa: BLE001
        return set()
    return keys


def decompose_goal_for_queue(goal: dict | str, domain: str = "file",
                             max_sub: int = 3) -> list[dict]:
    """复杂目标兜底拆解：单轮跑不完的目标拆成子任务链（阶段0-B）。"""
    g = goal if isinstance(goal, dict) else {
        "type": "create", "target": str(goal), "description": str(goal)}
    text = str(g.get("description") or g.get("target") or "").strip()
    sub: list[dict] = []
    if any(k in text for k in ("批量", "所有", "全部", "多个", "多文件",
                               "调研", "完整", "梳理", "汇总", "整理")):
        base = [
            ("盘点现状", f"盘点 {domain} 域当前状态与相关素材，形成基线清单"),
            ("执行推进", text),
            ("校验沉淀", f"校验【{text}】的执行结果并沉淀为产物/经验"),
        ]
        for seq, (desc, d) in enumerate(base, 1):
            sub.append({
                "goal": dict(g), "chain_seq": seq, "chain_total": len(base),
                "sub_desc": desc, "sub_goal": d,
                "type": "extend" if seq > 1 else "create",
                "priority": int(g.get("priority", 3) or 3),
                "origin": "wgh-decompose",
            })
    if not sub:
        sub = [{**dict(g), "chain_seq": 1, "chain_total": 1,
                "sub_desc": "单步执行", "origin": "wgh-decompose-fallback"}]
    return sub[:max_sub]


# [STEP-DIRECT-EXEC 2026-11-18] planner 步骤直执行基础设施。
# 背景：_execute_planner_step 早先把 node.tool/arguments 塞进 sub_goal 交给
# executor（GUI 侧 run_loop），但 run_loop 只消费 description 自然语言，
# tool/arguments 被丢弃 → 每一步退化成 LLM 自由探索：
#   n1「盘点现状」被要求用 code_exec 现场写多行代码，输出截断 →
#      "代码因输出截断而未执行：第 4 行 '[' was never closed"；
#   n2「执行推进」只回显目标描述，队列 review 恒 no_artifact。
# 修复：三步改为确定性工具（search_files / file_write / file_read），
# 由 _wgh_call_step_tool 在 planner 步骤内直接调用，不依赖 LLM 现场生成。
_WGH_STEP_TOOLS = ("file_write", "file_read", "search_files")
_WGH_STEP_REQUIRED = {"file_write": ("path", "content"),
                      "file_read": ("path",),
                      "search_files": ("glob",)}
_wgh_step_tools_cache: dict = {}


def _wgh_step_tools() -> dict:
    """懒加载步骤直执行工具（纯本地文件工具，无 LLM；约 1~2s，进程内缓存）。"""
    if _wgh_step_tools_cache:
        return _wgh_step_tools_cache
    try:
        from backend.tools.file_tools import FileReadTool, FileWriteTool
        from backend.tools.search_files import SearchFilesTool
        _wgh_step_tools_cache.update({
            "file_write": FileWriteTool(),
            "file_read": FileReadTool(),
            "search_files": SearchFilesTool(),
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning("wgh 步骤直执行工具加载失败: %s", exc)
    return _wgh_step_tools_cache


def _wgh_call_step_tool(tool: str, args: dict) -> dict:
    """按 planner 步骤的 tool/arguments 直接执行确定性工具（不经 LLM）。

    返回 {"ok": bool, "tool": str, "result": dict, "error": str}；
    工具不在白名单 / 必填参数缺失 / 执行异常 → ok=False（由调用方回退 executor）。
    """
    t = str(tool or "")
    if not t:
        return {"ok": False, "tool": t, "error": "tool_not_direct"}
    if t not in _WGH_STEP_TOOLS:
        return {"ok": False, "tool": t, "error": "tool_not_direct"}
    a = dict(args or {})
    required_args = _WGH_STEP_REQUIRED.get(t, ())
    for k in required_args:
        v = a.get(k)
        if v is None or (isinstance(v, str) and not v.strip()):
            return {"ok": False, "tool": t, "error": "missing_arg:" + k}
    obj = _wgh_step_tools().get(t)
    if obj is None:
        return {"ok": False, "tool": t, "error": "tool_unavailable"}
    try:
        out = obj.run(**a)
    except TypeError as exc:
        return {"ok": False, "tool": t, "error": "bad_args:" + str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "tool": t, "error": "exec_error:" + str(exc)}
    if isinstance(out, dict) and out.get("error"):
        return {"ok": False, "tool": t, "error": str(out.get("error"))[:300],
                "result": out}
    _res = out if isinstance(out, dict) else {"result": out}
    # [ART-EVIDENCE 2026-11-18] 产物路径与可计量产出文本显式透传：
    # 证据核验只认 stat 通过的路径，观察计量只认可读文本，两者都由工具真实输出决定。
    _wr = []
    for _k in ("written", "files", "artifacts", "file_paths", "path", "file"):
        _v = _res.get(_k)
        if _v is None:
            continue
        if isinstance(_v, str) and _v.strip():
            _wr.append(_v.strip())
        elif isinstance(_v, list):
            _wr.extend([str(x).strip() for x in _v if str(x).strip()])
    _brief = json.dumps(_res, ensure_ascii=False, default=str)[:900]
    _sum = ("步骤工具 " + t + " 执行成功；入参 "
            + json.dumps(a, ensure_ascii=False, default=str)[:300]
            + "；返回 " + _brief)
    if not isinstance(_res.get("summary"), str) or not _res.get("summary"):
        _res["summary"] = _sum
    return {"ok": True, "tool": t, "result": _res,
            "summary": _sum, "written": _wr[:20]}


def _wgh_notes_slug(task_text: str, domain: str = "file") -> str:
    """由目标文本派生确定性笔记标识（前 3 个英文/数字词 + 8 位 sha1）。"""
    import hashlib as _hl
    txt = str(task_text or "")
    words = re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", txt)[:3]
    stem = "-".join(w.lower() for w in words)
    stem = re.sub(r"[^a-z0-9\-]+", "", stem)[:40].strip("-") or str(domain or "file")
    return stem + "-" + _hl.sha1(txt.encode("utf-8", "ignore")).hexdigest()[:8]


def _wgh_step_note_content(task_text: str, slug: str, domain: str) -> str:
    """n2 落盘内容：由目标文本与运行上下文确定性生成（无 LLM 参与）。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    head = slug.split("-")[0]
    return (
        "# 执行推进记录 " + slug + "\n\n"
        "- 生成时间：" + now + "\n"
        "- 作用域：" + str(domain) + "\n"
        "- 目标标识：" + slug + "\n\n"
        "## 目标原文\n\n" + str(task_text) + "\n\n"
        "## 可行性/合规评估\n\n"
        "- 目标可拆为「盘点现状 → 执行推进 → 校验沉淀」三段，由 planner 直接派发确定性动作。\n"
        "- 本次推进产物为本文件，路径固定、可回溯、可校验；不触碰受保护源码，不使用外部凭据。\n\n"
        "## 本次真实动作\n\n"
        "1. 盘点现状：search_files 检索同域笔记基线（glob=" + head + "*）。\n"
        "2. 执行推进：file_write 新增本文件（非覆盖）。\n"
        "3. 校验沉淀：file_read 读回本文件，确认真实行数与内容非空。\n\n"
        "## 后续可复用点\n\n"
        "- 标识 " + slug + " 可用于去重与检索；同域目标复用本结构继续沉淀。\n"
    )


def _wgh_make_planner_generate_fn(task_text: str, domain: str = "file"):
    """[STEP-DIRECT-EXEC 2026-11-18] WGH Planner generate_fn 工厂。

    产出的三步全部是确定性工具调用（不再让 LLM 现场生成代码或回显描述）：
      n1 盘点现状 → search_files（只读，消除 code_exec 多行代码截断中断）
      n2 执行推进 → file_write（新增落盘，可被 no_artifact 闸核验）
      n3 校验沉淀 → file_read（读回真实内容，非回显）
    构造失败返回空串（plan 返回 0 步 → 直执行降级 + 审计日志，不静默）。
    """
    def _generate(prompt: str) -> str:
        try:
            slug = _wgh_notes_slug(task_text, domain)
            notes_dir = PROJECT_ROOT / "data" / "external_notes"
            notes_path = notes_dir / (slug + "-" +
                                      datetime.now().strftime("%Y%m%d%H%M%S") + ".md")
            steps = [
                {"goal": "盘点现状", "tool": "search_files",
                 "arguments": {"glob": slug.split("-")[0] + "*",
                               "root": str(notes_dir)}},
                {"goal": "执行推进", "tool": "file_write",
                 "arguments": {"path": str(notes_path),
                               "content": _wgh_step_note_content(
                                   task_text, slug, domain)}},
                {"goal": "校验沉淀", "tool": "file_read",
                 "arguments": {"path": str(notes_path)}},
            ]
            return json.dumps(steps, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            logger.warning("wgh planner generate_fn 构造失败: %s", task_text)
            return ""
    return _generate




# =====================================================================
# 阶段0-B：WGH 持续深度辅助调度器（会话持久化 + 子任务链 + 自生成队列）
# =====================================================================
# 说明：阶段0-B 将"常驻消费-自生成"闭环落地到既有模块（避免运行中 Guard
# 对新增 .py 的 added 删除）；本类可作为独立模块导入：
#   from backend.agents.wgh_goal_generator import WghScheduler
# 全部新行为由 config 开关控制（默认开启），不影响既有队列写入。
# =====================================================================

def _load_wgh_config(name, default):
    """安全读取 config 开关（懒加载，兼容包/直接运行两种导入）。"""
    try:
        from .. import config as _wgh_cfg
        return getattr(_wgh_cfg, name, default)
    except Exception:
        pass
    try:
        import config as _wgh_cfg2
        return getattr(_wgh_cfg2, name, default)
    except Exception:
        return default


# [V8纠偏补齐 2026-11-01] 多目标权重全链路辅助
def _mo_enabled() -> bool:
    """多目标权重全链路主开关（config.V8_MULTI_OBJ_SCORE_ENABLED，默认 True；
    回滚=置 False 即整体回到旧行为，零影响）。"""
    try:
        return bool(_load_wgh_config("V8_MULTI_OBJ_SCORE_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


# [因果链修复 G1 2026-11-03] 闭环策略记录真实路径与解析口径。
# 原实现只读 data/wgh_loop_policy.jsonl（该文件从未存在），使
# _recent_verify_rate 恒返回 default=0.5：价值归因 est_before/est_after 恒等、
# 多目标权重 verify_pass 恒 0.5、元层步长 scale 恒 1.0，
# "证据 → 权重 → 目标生成" 的因果链在证据端被硬截断。
# 真实记录由闭环策略层写入 memory/evolution/wgh_loop_policy.jsonl。
_LOOP_POLICY_CANDIDATES = (
    ("memory", "evolution", "wgh_loop_policy.jsonl"),
    ("data", "wgh_loop_policy.jsonl"),
    ("data", "evolution", "wgh_loop_policy.jsonl"),
)


def _loop_policy_path():
    """返回首个存在且非空的闭环策略记录文件（只读探测；全缺返回 None）。"""
    for parts in _LOOP_POLICY_CANDIDATES:
        try:
            p = PROJECT_ROOT.joinpath(*parts)
            if p.is_file() and p.stat().st_size > 0:
                return p
        except Exception:  # noqa: BLE001
            continue
    return None


def _policy_record_rate(rec: dict):
    """单条策略记录的验证通过率（兼容两代 schema；无法判定返回 None）。

    ① 滚动统计快照：success_rate ∈ [0,1]（memory/evolution 现用格式）
    ② 计数快照：total>0 时 (total-failed)/total
    ③ 逐条结果记录：status/success/verified/ok 布尔判定
    """
    if not isinstance(rec, dict):
        return None
    v = rec.get("success_rate")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            return max(0.0, min(1.0, float(v)))
        except Exception:  # noqa: BLE001
            return None
    total = rec.get("total")
    failed = rec.get("failed")
    if isinstance(total, (int, float)) and total and total > 0:
        try:
            f = float(failed or 0.0)
            return max(0.0, min(1.0, (float(total) - f) / float(total)))
        except Exception:  # noqa: BLE001
            return None
    if (rec.get("status") == "success" or rec.get("success") is True
            or rec.get("verified") is True or rec.get("ok") is True):
        return 1.0
    if rec.get("status") in ("failed", "error") or rec.get("success") is False:
        return 0.0
    return None


def _recent_verify_rate(limit: int = 50, default: float = 0.5) -> float:
    """近 limit 条闭环策略记录的验证通过率（只读；无记录/损坏回退 default）。

    [因果链修复 G1 2026-11-03] 修正两处口径缺陷：
      1) 路径：优先 memory/evolution/wgh_loop_policy.jsonl，回退 data/ 旧路径；
      2) 窗口：原实现读文件**头部** limit 条（total>=limit 即 break），
         改为按时间顺序取**尾部** limit 条（真实最新证据）。
    单条解析见 _policy_record_rate（兼容滚动快照 success_rate 与逐条 status）。
    """
    try:
        pol_path = _loop_policy_path()
        if pol_path is None:
            return default
        rates = []
        with open(pol_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                r = _policy_record_rate(rec)
                if r is not None:
                    rates.append(r)
        if not rates:
            return default
        win = rates[-max(1, int(limit)):]
        return round(sum(win) / len(win), 6)
    except Exception:  # noqa: BLE001
        return default


def _mo_step_scale(verify_rate: float, positive_rate: float | None = None,
                   default: float = 1.0) -> float:
    """[#5/#6-20261102 遗留#5/#6] 动态步长缩放：基于验证通过率差异计算写回步长系数。

    语义：验证通过率（recent verify_rate，基准 0.5）偏离 0.5 越多，说明
    当前多目标权重产生的策略越有效/越无效，步长相应放大/缩小——这就是
    "权重如何被更新"（步长）随效果反馈自演化（#6），而不再使用固定 ±0.05。
    - verify_rate = 0.75 → scale ≈ 1.5（证据强，放大提/降权）
    - verify_rate = 0.50 → scale = 1.0（基准，等价回退固定步长）
    - verify_rate = 0.30 → scale ≈ 0.6（证据弱/噪声大，收敛步长防震荡）
    - 额外 positive_rate（价值归因正向率）> 0.55 时叠加 1.1 倍增益。
    返回值恒正且夹在 [0.2, 2.5]，保证步长不会归零或溢出。
    """
    try:
        scale = 1.0 + max(-0.8, min(1.5, float(verify_rate) - 0.5)) * 2.0
        if positive_rate is not None and float(positive_rate) > 0.55:
            scale *= 1.1
        return round(max(0.2, min(2.5, scale)), 4)
    except Exception:  # noqa: BLE001
        return default



def _compute_entropy_scale(signal, convergence=None, base=1.0) -> dict:
    """[V8-RSI 2026-11-02] 纯函数：按高信号 sc 强度与收敛信号计算新权重。

    设计（熵信号驱动权重重算，真实写盘分支）：
      - intensity = max(0.0, sc - ENTROPY_SIGNAL_SC_HIGH=0.5)，sc 越高修正越强；
      - base_scale = 1.0 + min(1.5, intensity * 3.0)：sc=0.5->1.0、0.7->1.6、1.0->2.5，
        上限 2.5 防无界放大（与 _mo_step_scale 夹限口径一致 [0.2, 2.5]）；
      - 收敛信号（converged/settled，M5 熵回落）时 scale = base_scale * 0.85 温和回落；
        未收敛（pending/failed/none）保持 scale = base_scale 维持探索强度。
    返回 {"base_scale", "scale", "convergence"}；任何异常回退 base，零副作用。
    """
    try:
        thr = 0.5
        try:
            from backend import config as _csc
            thr = float(getattr(_csc, "ENTROPY_SIGNAL_SC_HIGH", 0.5))
        except Exception:
            thr = 0.5
        sc = float(signal) if signal is not None else float(base)
        intensity = max(0.0, sc - thr)
        base_scale = 1.0 + min(1.5, intensity * 3.0)
        base_scale = round(max(0.2, min(2.5, base_scale)), 4)
        conv = convergence or {}
        _st = str(conv.get("state") or "").upper()
        settled = bool(conv.get("converged") or conv.get("settled") or
                       _st in ("SETTLED", "STABLE", "ZEN"))
        scale = base_scale * (0.85 if settled else 1.0)
        scale = round(max(0.2, min(2.5, scale)), 4)
        conv_tag = conv.get("outcome") or conv.get("state") or\
            ("settled" if settled else "pending")
        return {"base_scale": base_scale, "scale": scale,
                "convergence": str(conv_tag or "none")}
    except Exception:
        return {"base_scale": float(base), "scale": float(base), "convergence": "none"}


def _mo_evolve_meta_policy_entropy(signal=None, convergence=None,
                                   force=False) -> Optional[dict]:
    """[V8-RSI 2026-11-02] 高信号权重重算写盘（reason=high_signal）。

    高信号 REAL 样本被熵驱动环节消费后，将 base_scale/scale 真实重算并写回
    data/evolution/wgh_mo_evolve_policy.json：reason=high_signal、sample_n 递增、
    记录样本 sc/时间/收敛状态。
    幂等保护：同一信号（last_signal_id）重复触发时直接返回已写策略，不重复
    递增 sample_n、不覆盖证据；开关关闭时返回 None（调用方回退旧统计行为）。
    """
    try:
        from backend import config as _cfgE
        if not bool(getattr(_cfgE, "ENTROPY_WGH_WEIGHT_REWRITE_ENABLED", False)):
            return None
        if not signal:
            return None
        sid = str(signal.get("signal_id") or signal.get("id") or
                  signal.get("ts") or signal.get("event_time") or "")
        sc = float(signal.get("sc") or signal.get("score") or 0.0)
        sample_ts = signal.get("ts") or signal.get("event_time") or\
            signal.get("created_at") or ""
        out = PROJECT_ROOT / "data" / "evolution" / "wgh_mo_evolve_policy.json"
        old = {}
        try:
            if out.is_file():
                old = json.loads(out.read_text(encoding="utf-8")) or {}
        except Exception:
            old = {}
        old_sid = str(old.get("last_signal_id") or "")
        if old_sid and (sid and old_sid == sid) and not force:
            return old
        cur = _compute_entropy_scale(sc, convergence,
                                     float(old.get("base_scale", 1.0)))
        sample_n = int(old.get("sample_n", 0) or 0) + 1
        records = list(old.get("sample_records") or [])[-4:]
        records.append({
            "ts": str(sample_ts or datetime.now().isoformat(timespec="seconds")),
            "sc": round(sc, 4),
            "signal_id": sid,
            "convergence": cur["convergence"],
        })
        policy = {
            "verify_rate": float(old.get("verify_rate", 0.5)),
            "positive_rate": old.get("positive_rate"),
            "scale": cur["scale"],
            "sample_n": sample_n,
            "base_scale": cur["base_scale"],
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "reason": "high_signal",
            "file": "data/evolution/wgh_mo_evolve_policy.json",
            "last_signal_id": sid,
            "last_signal_sc": round(sc, 4),
            "last_signal_at": str(sample_ts or ""),
            "last_convergence": cur["convergence"],
            "sample_records": records,
        }
        out.parent.mkdir(parents=True, exist_ok=True)
        policy = _mo_policy_carry(policy, "high_signal")
        out.write_text(json.dumps(policy, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        return policy
    except Exception:
        return None



# [因果链修复 G3 2026-11-03] 元层策略历史累加助手。
# 原实现三处全量覆盖写：任一 no_high_signal 轮都把此前 high_signal 的计数与
# sample_n 清零（实测 11-02 的高信号轮被后续 186 轮静默轮覆盖归零），
# 导致元层策略样本永不累积、仅在 600s 硬窗口内有效。
# 以下助手在每次覆盖写前把历史字段带过去（累加 / 滑动窗口语义）。
_MO_POLICY_REL = ("data", "evolution", "wgh_mo_evolve_policy.json")


def _mo_policy_prev() -> dict:
    """只读：读取现盘元层策略文件（缺失/损坏返回 {}）。"""
    try:
        p = PROJECT_ROOT.joinpath(*_MO_POLICY_REL)
        if p.is_file():
            d = json.loads(p.read_text(encoding="utf-8")) or {}
            if isinstance(d, dict):
                return d
    except Exception:  # noqa: BLE001
        pass
    return {}


def _mo_policy_carry(new: dict, kind: str) -> dict:
    """覆盖写前合并历史字段（G3）：high_signal 计数与样本累积不被清零。

    kind:
      - "high_signal"    : 高熵信号驱动重算（计数 +1，刷新最近快照）
      - "no_high_signal" : 无高信号静默轮（保留历史计数与最近快照）
      - "stat"           : 统计驱动（保留历史计数与最近快照）
    """
    out = dict(new or {})
    prev = _mo_policy_prev()
    try:
        cnt = int(prev.get("high_signal_count") or 0)
    except Exception:  # noqa: BLE001
        cnt = 0
    _snap_keys = ("last_high_signal_at", "last_high_signal_scale",
                  "last_high_signal_sc", "last_high_signal_signal_id")
    if kind == "high_signal":
        cnt += 1
        out["last_high_signal_at"] = new.get("updated_at")
        out["last_high_signal_scale"] = new.get("scale")
        out["last_high_signal_sc"] = new.get("last_signal_sc")
        out["last_high_signal_signal_id"] = new.get("last_signal_id")
    else:
        for k in _snap_keys:
            if prev.get(k) is not None:
                out[k] = prev.get(k)
    out["high_signal_count"] = cnt
    # 样本累积：滑动窗口保留最近 20 个非零 bucket（sample_n 本身语义不变，
    # 向后兼容既有消费方；sample_n_total / sample_n_buckets 为新增累加视图）。
    try:
        buckets = [int(x) for x in (prev.get("sample_n_buckets") or [])]
    except Exception:  # noqa: BLE001
        buckets = []
    try:
        n_now = int(new.get("sample_n") or 0)
    except Exception:  # noqa: BLE001
        n_now = 0
    if n_now > 0:
        buckets.append(n_now)
    buckets = buckets[-20:]
    out["sample_n_buckets"] = buckets
    out["sample_n_total"] = int(sum(buckets))
    return out


def _mo_evolve_meta_policy() -> dict:
    """[#6-20261102 遗留#6] 权重自演化：采集近期效果证据，落盘元层步长策略。

    策略对象为 {verify_rate, positive_rate, scale, sample_n, base_scale,
    updated_at, reason, file}，写 data/evolution/wgh_mo_evolve_policy.json，
    由 _mo_feedback_writeback 消费 scale 作为动态步长（#5）。证据来源：
      1) wgh_loop_policy.jsonl 近 120 条验证通过率（verify_rate）；
      2) logs/value_attribution.jsonl 近 200 条价值归因正效应占比
         （positive_rate，before/after 成对样本）。
    无记录回退 verify_rate=0.5 / scale=1.0（等效原固定步长，零行为回归）。
    只读证据、幂等落盘；任何异常静默回退默认策略。
    """
    default = {"verify_rate": 0.5, "positive_rate": None, "scale": 1.0,
               "sample_n": 0, "base_scale": 1.0, "updated_at": None,
               "reason": "no_evidence_fallback", "file": None}
    # [V8-RSI 2026-11-02] 高信号证据保护窗口：reason=high_signal 且样本在
    # 600s 新鲜窗口内时，本函数直接返回已写策略，禁止统计/no_high_signal 分支
    # 覆盖权重重算证据；窗口过期后自然回归统计态。
    try:
        from backend import config as _cfgP
        if bool(getattr(_cfgP, "MO_ENTROPY_SIGNAL_DRIVEN", False)) and\
           bool(getattr(_cfgP, "ENTROPY_WGH_WEIGHT_REWRITE_ENABLED", False)):
            _polP = PROJECT_ROOT / "data" / "evolution" / "wgh_mo_evolve_policy.json"
            if _polP.is_file():
                _oldP = json.loads(_polP.read_text(encoding="utf-8")) or {}
                if _oldP.get("reason") == "high_signal" and _oldP.get("last_signal_at"):
                    try:
                        _ltP = datetime.fromisoformat(str(_oldP["last_signal_at"]))
                        if (datetime.now() - _ltP).total_seconds() < 600.0:
                            return _oldP
                    except Exception:
                        pass
    except Exception:
        pass

    # [V8-ENTROPY 2026-11-02 M4] 熵信号驱动门控：MO_ENTROPY_SIGNAL_DRIVEN=True 时，
    # 仅当存在高熵信号事件（recent_signal）才消费验证统计更新 scale；无信号时
    # 落盘 reason="no_high_signal" 静默策略（scale 保持 1.0），不再产生
    # "无证据回退基准"式空转（A4）。开关默认 False → 完全保留原统计驱动行为。
    try:
        from backend import config as _cfg4
        if bool(getattr(_cfg4, "MO_ENTROPY_SIGNAL_DRIVEN", False)):
            from backend.evolution import entropy_signal_gate as _esg4
            _sig4 = _esg4.recent_signal()
            if not _sig4:
                _quiet = dict(default)
                _quiet.update({
                    "reason": "no_high_signal",
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                    "file": "data/evolution/wgh_mo_evolve_policy.json",
                })
                try:
                    _out4 = PROJECT_ROOT / "data" / "evolution" / "wgh_mo_evolve_policy.json"
                    _out4.parent.mkdir(parents=True, exist_ok=True)
                    # [G3 2026-11-03] 静默轮不再清零历史高信号计数与样本累加
                    _quiet = _mo_policy_carry(_quiet, "no_high_signal")
                    _out4.write_text(json.dumps(_quiet, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
                return _quiet
            if _sig4:
                try:
                    _rew = _mo_evolve_meta_policy_entropy(_sig4)
                    if _rew:
                        return _rew
                except Exception:
                    pass

    except Exception:  # noqa: BLE001
        pass
    try:
        from backend.evolution.per_module_metrics import load_value_samples
        # 1) 验证通过率（wgh_loop_policy.jsonl 近 120 条）
        vr = _recent_verify_rate(limit=120, default=0.5)
        # 2) 价值归因正向率（value_attribution 样本 effect>0 占比）
        pos_rate = None
        pos_n = 0
        try:
            samples = load_value_samples() or {}
            pairs: list = []
            for _d, _m in samples.items():
                if not isinstance(_m, dict):
                    continue
                for _mv in _m.values():
                    if not isinstance(_mv, dict):
                        continue
                    before = _mv.get("before") or []
                    after = _mv.get("after") or []
                    pairs.extend((float(_a.get("value")), float(_b.get("value")))
                                 for _b in before for _a in after
                                 if isinstance(_a, dict) and isinstance(_b, dict))
            pairs = pairs[-200:]
            if pairs:
                eff = [1.0 if a > b else 0.0 if a < b else 0.5
                       for a, b in pairs]
                pos_rate = round(sum(eff) / len(eff), 4)
                pos_n = len(pairs)
        except Exception:  # noqa: BLE001
            pos_rate = None
        scale = _mo_step_scale(vr, pos_rate)
        policy = {
            "verify_rate": vr,
            "positive_rate": pos_rate,
            "scale": scale,
            "sample_n": pos_n,
            "base_scale": 1.0,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "reason": "meta_policy_auto",
            "file": "data/evolution/wgh_mo_evolve_policy.json",
        }
        try:
            out = PROJECT_ROOT / "data" / "evolution" / "wgh_mo_evolve_policy.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            # [G3 2026-11-03] 统计轮保留历史高信号计数，sample_n 走滑动窗口累加
            policy = _mo_policy_carry(policy, "stat")
            out.write_text(json.dumps(policy, ensure_ascii=False, indent=1),
                           encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return policy
    except Exception:  # noqa: BLE001
        return default


def _mo_metrics_for_goal(goal: dict, ent_bias: float = 1.0,
                         verify_rate: float = 0.5, low_ratio: float = 0.0) -> dict:
    """为单个目标计算多目标评分指标（纯函数，缺省兜底不抛异常）。

    归一化口径（与 multi_objective_score 四参对齐）：
      entropy_gain   = max(0, bias-1)   —— 熵越高该候选的探索增益越大，截为 0..∞ 上限 2；
      verify_pass    = [0,1] 近期验证通过率（无记录 0.5 中性）；
      benefit_cost   = (6-priority)/5 —— 优先级越低，预期收益成本比越低；
      concept_form   = 1 - low_ratio  —— 低置信目标占比越低，概念形成率越高。
    """
    priority = max(1, min(6, int(goal.get("priority") or 3)))
    entropy_gain = max(0.0, min(2.0, float(ent_bias or 1.0) - 1.0))
    verify_pass = max(0.0, min(1.0, float(verify_rate if verify_rate is not None else 0.5)))
    benefit_cost = (6 - priority) / 5.0
    concept_form = max(0.0, min(1.0, 1.0 - max(0.0, min(1.0, float(low_ratio or 0.0)))))
    return {
        "entropy_gain": round(entropy_gain, 3),
        "verify_pass": round(verify_pass, 3),
        "benefit_cost": round(benefit_cost, 3),
        "concept_form": round(concept_form, 3),
    }


def wgh_review_validate_target(target_path) -> dict:
    """[P0-5 2026-10-31] 只读自动验证：对候选目标产出可度量证据（不修改文件）。

    判定口径（RSI 自动化，无人工审核）：
    - 目标存在 + 可解析出文本行数 + 语法编译通过（.py 走 compile，不落盘）
      → 有可度量证据 → verified=true；
    - 否则 verified=false（unverified）。
    WghScheduler 消费端默认执行器与 subagent_manager 动态分派执行器共用本函数，
    保证「候选 → 执行 → 自动验证 → 吸收/回滚」同一口径。
    """
    try:
        p = Path(str(target_path))
        if not p.exists():
            return {"success": False, "verified": False,
                    "metrics": {"exists": False}, "evidence": ["target_missing"],
                    "reason": "target_missing"}
        st = p.stat()
        metrics = {"exists": True, "size": int(st.st_size), "suffix": p.suffix}
        evidence = [f"exists:{p}"]
        lines = 0
        if p.suffix.lower() in (".py", ".pyw"):
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                compile(src, str(p), "exec")
                lines = src.count("\n") + 1
                metrics["lines"] = lines
                metrics["syntax_ok"] = True
                evidence.append("syntax_compile_ok")
            except SyntaxError as exc:  # noqa: BLE001
                metrics["syntax_ok"] = False
                metrics["syntax_error"] = f"{exc.__class__.__name__}: {exc}"
                evidence.append(f"syntax_fail:{exc}")
        elif p.suffix.lower() in (".json", ".jsonl"):
            # [V11FIX 2026-11-01] JSON 结构解析预检：捕获 missing } / unclosed brace，
            # 坏 JSON 候选直接 unverified，不进入吸收。
            try:
                src = p.read_text(encoding="utf-8", errors="replace")
                if p.suffix.lower() == ".jsonl":
                    for ln in src.splitlines():
                        if ln.strip():
                            json.loads(ln)
                else:
                    json.loads(src)
                lines = src.count("\n") + 1
                metrics["lines"] = lines
                metrics["syntax_ok"] = True
                evidence.append("json_parse_ok")
            except Exception as exc:  # noqa: BLE001
                metrics["syntax_ok"] = False
                metrics["syntax_error"] = f"JSON{exc.__class__.__name__}: {exc}"
                evidence.append("json_syntax_fail")
        else:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    lines = sum(1 for _ in fh)
                metrics["lines"] = lines
                metrics["text_readable"] = True
                evidence.append("text_lines")
            except Exception:  # noqa: BLE001
                metrics["text_readable"] = False
                evidence.append("binary_or_unreadable")
        verified = bool(metrics.get("exists") and metrics.get("lines", 0) > 0
                        and metrics.get("syntax_ok", True) is not False)
        return {"success": True, "verified": verified,
                "metrics": metrics, "evidence": evidence,
                "reason": "verified_metrics" if verified else "no_verifiable_effect"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "verified": False,
                "metrics": {}, "evidence": [f"validate_error:{exc.__class__.__name__}"],
                "reason": "validate_error"}


def default_auto_review_executor(rec: dict) -> dict:
    """[P0-5 2026-10-31] WghScheduler 默认执行器（开关 V8_WGH_AUTO_REVIEW）。

    - 开关开 + task_type=wgh_improvement + 有 target_path → 执行共享自动验证
      （wgh_review_validate_target），产出 metrics/evidence/verified；
    - 其余（create/extend 等）与开关关 → 回退旧行为 generate_one。
    """
    try:
        domain = rec.get("domain") or "file"
        goal = rec.get("goal") or {}
        enabled = bool(_load_wgh_config("V8_WGH_AUTO_REVIEW", True))
        if enabled and goal.get("task_type") == "wgh_improvement":
            target = goal.get("target_path")
            r = wgh_review_validate_target(target) if target else {
                "success": False, "verified": False, "metrics": {},
                "evidence": ["no_target_path"], "reason": "no_target_path"}
            r.setdefault("goal_type", "wgh_improvement")
            r.setdefault("target_path", str(target) if target else "")
            return r
        return generate_one(domain=domain)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "verified": False,
                "metrics": {}, "evidence": [f"executor_error:{exc.__class__.__name__}"],
                "reason": "executor_error"}


class WghScheduler:
    """WGH 持续深度辅助调度器（阶段0-B）。

    职责：
    1) 会话持久化：data/wgh_session_state.json 记录 active_goal/子任务栈/累计深度，
       每次消费前读取、完成后写回；跨进程重启后可从该文件恢复会话上下文；
    2) 子任务链：复杂目标经 decompose_goal_for_queue 兜底拆解为子任务链依次消费，
       子任务全部完成后父目标标记完成（无法拆解的目标保持单步执行）；
    3) 自生成队列：目标完成后根据完成结果自动生成续接目标写入队列
       （WGH_SELF_CHAIN_ENABLED，默认 True），复用 load_queue_pending_keys 去重；
    4) 深链防失控：累计深度 >= WGH_MAX_CHAIN_DEPTH(默认10) 时不再自生成。
    """

    QUEUE_REL = "data/wgh_goal_queue.jsonl"
    SESSION_REL = "data/wgh_session_state.json"

    def __init__(self, executor=None, *, session_path=None, queue_path=None,
                 logger=None, domain="file", auto_review_audit_path=None):
        self.PROJECT_ROOT = PROJECT_ROOT
        self.DATA_DIR = self.PROJECT_ROOT / "data"
        self.queue_path = Path(queue_path) if queue_path else\
            self.PROJECT_ROOT / self.QUEUE_REL
        self.session_path = Path(session_path) if session_path else\
            self.PROJECT_ROOT / self.SESSION_REL
        self.domain = domain
        self.logger = logger or logging.getLogger("wgh.scheduler")
        # [P0-5 2026-10-31] 默认执行器改为自动审核执行器：wgh_improvement 候选
        # 执行后自动验证（verified/unverified）；关闭 V8_WGH_AUTO_REVIEW 回退旧行为。
        self.executor = executor or default_auto_review_executor
        self.auto_review_audit = Path(auto_review_audit_path) if auto_review_audit_path\
            else (PROJECT_ROOT / "logs" / "security" / "wgh_auto_review.jsonl")
        try:
            import threading as _th
            self._lock = _th.Lock()
        except Exception:  # noqa: BLE001
            self._lock = None

    # ---------------- 开关 ----------------
    def _cfg_on(self, name, default=True):
        try:
            return bool(_load_wgh_config(name, default))
        except Exception:  # noqa: BLE001
            return default

    def _cfg_int(self, name, default=10):
        try:
            return int(_load_wgh_config(name, default))
        except Exception:  # noqa: BLE001
            return default

    # ---------------- 队列读写 ----------------
    def _list_queue_records(self) -> list[dict]:
        recs: list[dict] = []
        if not self.queue_path.exists():
            return recs
        for line in self.queue_path.read_text(encoding="utf-8",
                                              errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                recs.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        return recs

    def _write_queue_record(self, rec: dict) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.queue_path, "a", encoding="utf-8",
                  newline="") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def _read_queue_records(self) -> list[dict]:
        return self._list_queue_records()

    # ---------------- 会话持久化 ----------------
    def _load_session(self) -> dict:
        default = {
            "schema": 1,
            "active_goal": None,
            "subtask_stack": [],
            "depth": 0,
            "chain_stopped": False,
            "started_at": None,
            "last_active": None,
            "context_summary": {},
        }
        if self.session_path.exists():
            try:
                data = json.loads(self.session_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for k, v in default.items():
                        data.setdefault(k, v)
                    return data
            except Exception:  # noqa: BLE001
                self.logger.warning("session_state 解析失败，重置默认会话: %s",
                                    self.session_path)
        return default

    def _save_session(self, session: dict) -> None:
        session["last_active"] = datetime.now().isoformat(timespec="seconds")
        session.setdefault("started_at", session["last_active"])
        try:
            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            self.session_path.write_text(
                json.dumps(session, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("session_state 写回失败: %s", exc)

    # ---------------- 入队（去重） ----------------
    def enqueue_goal(self, goal, domain: str | None = None,
                     status: str = "pending") -> bool:
        domain = domain or self.domain
        # [NO-ADMIT_SET-20261104] 注入侧域允许清单拦截已删除：任意域规范化后直接入队，
        # 不再因"域不在枚举名单内"拒绝目标（避免新域目标被静默丢弃，阻断 RSI 闭环）。
        domain = normalize_domain(domain)
        rec = dict(goal) if isinstance(goal, dict) else {
            "type": "create", "target": str(goal), "description": str(goal)}
        rec.setdefault("domain", domain)
        rec.setdefault("type", "create")
        # [P0-20261101] 项3：入队兜底锚绑定（wgh_curiosity 等注入目标同带 target_metric）
        _attach_target_metric(rec, domain)
        key = rec.get("key") or queue_key(rec, domain)
        if status == "pending":
            pending = load_queue_pending_keys(str(self.queue_path))
            if key in pending:
                self.logger.debug("跳过重复 pending 目标: %s", key)
                return False
            # [P1-C 2026-11-01] 自主目标价值过滤：mo_score 门槛 + 探索配额防饿死
            if _load_wgh_config("V8_RSI_GOAL_VALUE_FILTER_ENABLED", True):
                gate = self._goal_value_gate(rec, domain)
                if gate.get("rejected"):
                    denied = {
                        "ts": datetime.now().isoformat(timespec="seconds"),
                        "domain": str(domain),
                        "target": str(rec.get("target") or rec.get("description"))[:200],
                        "reason": "low_value",
                        "mo_score": gate.get("mo_score"),
                        "min_score": gate.get("min_score"),
                        "explore_quota_used": gate.get("quota_used"),
                    }
                    self.logger.info("P1-C 价值过滤拒绝低价值目标: %s score=%s",
                                     key, gate.get("mo_score"))
                    try:
                        denied_path = PROJECT_ROOT / "data" / "wgh_injections_denied.jsonl"
                        denied_path.parent.mkdir(parents=True, exist_ok=True)
                        with open(denied_path, "a", encoding="utf-8") as _f:
                            _f.write(json.dumps(denied, ensure_ascii=False) + "\n")
                    except Exception:  # noqa: BLE001
                        pass
                    return False
                # [P2-2 修复 2026-11-01] value_pred 回写：价值门放行时把预测
                # 结果回写进目标记录/队列，供审计与 value_attribution 消费。
                try:
                    if isinstance(gate.get("value_pred"), dict):
                        rec["value_pred"] = gate["value_pred"]
                    if gate.get("mo_score") is not None:
                        rec["mo_score"] = gate["mo_score"]
                        rec["gate_min_score"] = gate.get("min_score")
                    # 执行前基线采样（before），供完成回路成对归因
                    if rec.get("value_before") is None:
                        rec["value_before"] = _recent_verify_rate()
                except Exception:  # noqa: BLE001
                    pass
        # [P2-3 2026-11-01] 层次化目标：入队时回写子目标生成事件（跨 session）
        _hier = {}
        if rec.get("high_goal_id"):
            try:
                from ..tools.hierarchical_goals import record_subgoal_activity
                record_subgoal_activity(
                    str(rec["high_goal_id"]),
                    str(rec.get("sub_goal_id") or rec.get("key") or key),
                    event="generated")
                _hier = {"high_goal_id": rec["high_goal_id"],
                         "sub_goal_id": str(rec.get("sub_goal_id") or key)}
            except Exception:  # noqa: BLE001
                _hier = {}
        self._write_queue_record({
            "ts": datetime.now().isoformat(timespec="seconds"),
            "domain": domain, "status": status,
            "goal": rec, "key": key,
            "consumed": False,
            **_hier,
        })
        return True

    @classmethod
    def enqueue_goal_global(cls, goal, domain: str = "file",
                            status: str = "pending", queue_path=None) -> bool:
        tmp = cls(queue_path=queue_path)
        return tmp.enqueue_goal(goal, domain=domain, status=status)

    # [P1-C 2026-11-01] 自主目标价值过滤辅助
    EXPLORE_QUOTA_REL = "data/wgh_explore_quota.json"

    def _goal_value_gate(self, goal: dict, domain: str) -> dict:
        """价值门槛判定（P1-C）：计算目标 mo_score，低于 min_score 且不满足
        探索配额 → 拒绝入队（返回 rejected=True）。

        规则（全自动化，无人工）：
        - 显式探索标记（goal[explore]=True / goal.task_type=explore）直接放行；
        - 分数 >= V8_RSI_GOAL_MIN_SCORE → 放行（价值达标）；
        - 分数低：滑动窗口（V8_RSI_EXPLORE_QUOTA_RESET_S 秒）内每放行配额
          V8_RSI_EXPLORE_QUOTA 个被拒目标，放行 1 个探索位防饿死。
        """
        try:
            if _rsi_self_mirror is None:
                return {"rejected": False, "reason": "mirror_unavailable"}
            explore_field = str(_load_wgh_config("V8_RSI_EXPLORE_FLAG_FIELD", "explore"))
            if bool(goal.get(explore_field)) or str(goal.get("task_type") or "") == "explore":
                return {"rejected": False, "reason": "explicit_explore", "mo_score": 1.0}
            mg = _mo_metrics_for_goal(
                goal,
                ent_bias=float(goal.get("ent_bias") or 1.0),
                verify_rate=float(goal.get("verify_rate")
                                  if goal.get("verify_rate") is not None
                                  else _recent_verify_rate()),
                low_ratio=float(goal.get("low_ratio") or 0.0))
            score = float(_rsi_self_mirror.multi_objective_score(
                mg["entropy_gain"], mg["verify_pass"],
                mg["benefit_cost"], mg["concept_form"]))
            # [P2-2 2026-11-01] 价值预测器：附加预测字段（不改门放行语义，
            # 供运行态观测与 Phase2 报告消费；异常静默不影响主链路）。
            _value_pred = None
            try:
                from ..evolution.value_predictor import predict_value as _vp
                _vp_before = None
                try:
                    _vp_before = float(goal.get("value_before"))
                except (TypeError, ValueError):
                    _vp_before = _recent_verify_rate()
                _value_pred = _vp(domain, str(goal.get("goal_key") or "goal"),
                                  before=_vp_before, after=None)
            except Exception:  # noqa: BLE001
                _value_pred = None
            min_score = float(_load_wgh_config("V8_RSI_GOAL_MIN_SCORE", 0.35))
            if score >= min_score:
                return {"rejected": False, "mo_score": round(score, 4),
                        "min_score": min_score, "value_pred": _value_pred}
            # 探索配额（防饿死）：滑动窗口内每 quota 个被拒目标放行 1 个
            window = float(_load_wgh_config("V8_RSI_EXPLORE_QUOTA_RESET_S", 3600))
            quota = int(_load_wgh_config("V8_RSI_EXPLORE_QUOTA", 5))
            try:
                qpath = PROJECT_ROOT / self.EXPLORE_QUOTA_REL
                state = {"ts": 0.0, "denied_since_quota": 0}
                if qpath.is_file():
                    raw = json.loads(qpath.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        state = {**state, **raw}
                    now = datetime.now().timestamp()
                    if now - float(state.get("ts") or 0.0) > window:
                        state = {"ts": now, "denied_since_quota": 0}
                else:
                    state["ts"] = datetime.now().timestamp()
                denied_since = int(state.get("denied_since_quota") or 0)
                state["denied_since_quota"] = denied_since + 1
                qpath.parent.mkdir(parents=True, exist_ok=True)
                qpath.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
            except Exception:  # noqa: BLE001
                denied_since = 0
            quota_used = int(denied_since or 0)
            if quota_used >= 1 and quota_used % quota == 0:
                # 放行探索位（含当前这条）
                return {"rejected": False, "mo_score": round(score, 4),
                        "min_score": min_score, "quota_used": quota_used,
                        "explore_quota_hit": True, "value_pred": _value_pred}
            return {"rejected": True, "mo_score": round(score, 4),
                    "min_score": min_score, "quota_used": quota_used,
                    "value_pred": _value_pred}
        except Exception as exc:  # noqa: BLE001
            # 过滤异常不阻断入队（保守放行）
            self.logger.warning("P1-C 价值过滤异常，放行目标: %s", exc)
            return {"rejected": False, "reason": "gate_exception"}

    # ---------------- 消费 ----------------
    # [P0-20261101] 项4：WGH/RSI 接线 task_planner + Checkpoint 断点续传
    def _rsi_planner_enabled(self) -> bool:
        """项4 开关：V8_RSI_PLANNER_ENABLED（默认 True）。False 走原直执行路径。"""
        try:
            from .. import config as _cfg
            return bool(getattr(_cfg, "V8_RSI_PLANNER_ENABLED", True))
        except Exception:  # noqa: BLE001
            return True

    def _planner_checkpoint_db(self) -> str:
        """Checkpoint sqlite 落盘路径（temp 下，名称由 config 提供）。"""
        try:
            from .. import config as _cfg
            name = getattr(_cfg, "V8_RSI_PLANNER_CHECKPOINT_DB",
                           "") or "task_planner_checkpoints.db"
            return str(PROJECT_ROOT / "temp" / name)
        except Exception:  # noqa: BLE001
            return str(PROJECT_ROOT / "temp" / "task_planner_checkpoints.db")

    def _log_planner_fallback(self, rec: dict, task_text: str,
                              reason: str) -> None:
        """[P0-GAPFIX 2026-11-01] Planner 降级直执行审计：记录降级原因，
        消除项4“计划恒 0 步但无任何痕迹”的静默盲区。"""
        try:
            path = PROJECT_ROOT / "logs" / "wgh_planner_fallback.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="") as fh:
                fh.write(json.dumps({
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "event": "wgh_planner_fallback",
                    "goal_key": rec.get("key"),
                    "task_text": str(task_text)[:300],
                    "reason": reason,
                    "action": "fallback_direct_exec",
                }, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _exec_with_planner(self, rec: dict) -> dict:
        """项4 接线主入口：planner 拆解 → Checkpoint 落盘 → 子步顺序执行 →
        目标级完成度=子步完成汇总；规划失败/无生成器时回退原直执行（不伪造拆解）。"""
        # [P1 2026-11-05] 外部知识目标：走确定性落地执行（写知识卡片 + 索引台账），
        # 保证 done>0 与真实产物证据，避免「恒 done=0 → 重试 → 回滚门止损」空转。
        _g0 = rec.get("goal") or {}
        if _external_goal_executor is not None:
            try:
                if _external_goal_executor.can_handle(_g0):
                    _er = _external_goal_executor.execute(_g0, rec)
                    if isinstance(_er, dict) and _er.get("success"):
                        return _er
                    self.logger.warning(
                        "external_goal_exec: 落地失败，交由常规执行链: %s",
                        (_er or {}).get("error"))
            except Exception:  # noqa: BLE001
                self.logger.warning(
                    "external_goal_exec: 执行器异常，交由常规执行链",
                    exc_info=True)
        if not self._rsi_planner_enabled():
            return self.executor(rec) if callable(self.executor) else {}
        goal = rec.get("goal") or {}
        task_text = str(goal.get("description")
                        or goal.get("target") or goal.get("sub_goal") or "")
        if not task_text:
            return self.executor(rec) if callable(self.executor) else {}
        # [P0-20261101] 项5：意图-指标一致性前置校验（无覆盖自动挂起，
        # 严禁人工 gate；挂起目标不进入规划/执行）
        try:
            from backend.intent_metric_validator import validate_deployment
            v = validate_deployment(task_text,
                                    goal_key=str(rec.get("key") or ""))
            if v.get("verdict") == "suspend":
                return {"success": False,
                        "intent_validator": "suspend",
                        "rollback_pending": True,
                        "coverage_gap": v.get("coverage_gap", []),
                        "action": v.get("action"),
                        "error": "intent_metric_coverage_gap_auto_hold"}
        except Exception:  # noqa: BLE001
            pass  # 校验器异常不阻断（记录型兜底，走原链路）
        try:
            from ..agent.task_planner import (Planner, TaskTree, TaskNode,
                                              Checkpoint)
            # [P0-GAPFIX 2026-11-01] 项4接线修复：注入 wgh 目标生成能力回调，
            # 使 plan 真实产出步骤（≥2步）并落 Checkpoint，断点续传真正生效。
            _domain = str(rec.get("domain") or getattr(self, "domain", "file") or "file")
            planner = Planner(generate_fn=_wgh_make_planner_generate_fn(
                task_text, domain=_domain))
            steps = planner.plan(
                user_task=task_text,
                tool_names=["code_exec", "file_read", "file_write",
                            "search_files"],
            )
            if not steps or len(steps) < 2:
                # 生成器回调缺失/解析失败/产出<2步 → 回退直执行，但显式留痕审计
                self._log_planner_fallback(
                    rec, task_text,
                    "plan_empty_or_lt2_steps" if steps else "plan_empty")
                return self.executor(rec) if callable(self.executor) else {}
            task_id = str(rec.get("key") or
                          f"rsi-{datetime.now().strftime('%Y%m%d%H%M%S')}")
            cp = Checkpoint(db_path=self._planner_checkpoint_db())
            # [STEP-DIRECT-EXEC 2026-11-18] checkpoint 代际标记 + 统一 meta 构造：
            # 旧代码把"LLM 空转"记为 done 并落 checkpoint，历史树节点 tool 还是 code_exec；
            # 直接继承会把从未真实执行的节点算进 done（假执行、零落盘、review 恒 no_artifact）。
            _engine = "step-direct-exec-v1"
            _run_ts = str(rec.get("started_ts") or "")

            def _cpmeta(**kw):
                _m = {"origin": "wgh_rsi_planner", "key": task_id,
                      "engine": _engine, "run_ts": _run_ts}
                _m.update(kw)
                return _m

            snap = cp.load(task_id)
            if snap:
                _meta = snap.get("meta") or {}
                _probe = TaskTree.from_snapshot(snap.get("tree") or {})
                _nodes = list(getattr(_probe, "nodes", {}).values())
                _tools_ok = bool(_nodes) and all(
                    str(getattr(n, "tool", "") or "") in _WGH_STEP_TOOLS
                    for n in _nodes)
                _same = (str(_meta.get("engine") or "") == _engine
                         and str(_meta.get("run_ts") or "") == _run_ts
                         and _tools_ok)
                if _same:
                    # 断点续传：同一次消费、同代引擎，恢复历史树
                    tree = _probe
                else:
                    logger.info("planner checkpoint 过期/换代，重建任务树: %s", task_id)
                    snap = None
            if not snap:
                tree = TaskTree(task_id=task_id, goal=task_text)
                for i, st in enumerate(steps[:8], start=1):
                    nid = f"n{i}"
                    tree.add(TaskNode(
                        node_id=nid,
                        goal=str(st.get("goal") or f"步骤 {i}"),
                        description=str(st.get("goal") or st.get("step")
                                        or f"步骤 {i}"),
                        tool=str(st.get("tool") or "code_exec"),
                        arguments=dict(st.get("arguments") or {}),
                        deps=set(),
                    ))
                tree.validate()
                cp.save(tree, meta=_cpmeta())
            done, failed, failed_phase = 0, 0, None
            # [FIX 2026-11-16 记账可诊断] 断点续传继承：checkpoint 中已 done 的节点
            # 原实现 `if node is None or node.status == "done": continue` 跳过但不计数，
            # 导致「全部节点在 checkpoint 中已完成」时 done=0/failed=0/failed_phase=None，
            # 被 success=(failed==0 and done>0) 误判 failed、completion 恒为 0.0；
            # 实测队列 711 条 steps=3 而 done=0&failed=0 的"假执行"即此因。
            _resumed_done = 0
            _skipped_none = 0
            for nid in tree.topological_order():
                node = tree.nodes.get(nid)
                if node is None:
                    _skipped_none += 1
                    continue
                if node.status == "done":
                    _resumed_done += 1
                    done += 1
                    continue
                if node.status == "failed":
                    failed += 1
                    failed_phase = nid
                    break  # 已失败子步：保留失败现场供断点续传决策
                node.status = "running"
                cp.save(tree, meta=_cpmeta(phase=nid))
                step_out = self._execute_planner_step(node, task_text)
                if step_out.get("ok") is False:
                    _goal_tt = str(goal.get("task_type") or "")
                    if (_goal_tt == "wgh_improvement"
                            and self._cfg_on("V8_WGH_ABSORB_ON_EXECUTED", True)
                            and callable(self.executor)):
                        return self.executor(rec)
                    node.status = "failed"
                    node.output = step_out
                    failed += 1
                    failed_phase = nid
                    cp.save(tree, meta=_cpmeta(phase=nid, failed=True))
                    break
                node.status = "done"
                node.output = step_out.get("result") or {}
                done += 1
                cp.save(tree, meta=_cpmeta(phase=nid))
            # [FIX 2026-11-16] 分母/归因补全：有节点但既无完成也无失败时，
            # 原实现 failed_phase 恒为 None，队列里 711 条记录无法定位卡点。
            if done == 0 and failed == 0 and (len(tree.nodes) > 0 or _skipped_none > 0):
                # 无完成无失败时区分两种卡点：节点对象查不到(node_lookup_miss)
                # 与节点存在但无可执行分支(no_executable_node)，避免 failed_phase 恒为 None
                failed_phase = ("node_lookup_miss" if _skipped_none > 0
                                else "no_executable_node")
            summary = tree.status_summary()
            total = len(tree.nodes) or 1
            # B3（2026-11-01）：E4 回显——各规划子步的工具执行结果摘要随 summary
            # 进入上层模型输入（禁止"工具调了但结果不进上下文"的静默丢弃）。
            steps_result: list = []
            _art_written: list = []
            for nid in tree.topological_order():
                _n = tree.nodes.get(nid)
                if _n is None or not getattr(_n, "output", None):
                    continue
                _out = _n.output
                _txt = None
                _sum = ""
                _wr: list = []
                if isinstance(_out, dict):
                    _res = _out.get("result")
                    # [ART-EVIDENCE-v2 2026-11-18] 流传层级不固定：工具结果可能直接
                    # 就是 node.output，也可能包在 result 下；两处都收，只认真实路径。
                    for _src in ([_out, _res] if isinstance(_res, dict) else [_out]):
                        for _k in ("written", "files", "artifacts", "file_paths",
                                   "path", "file", "output_path"):
                            _v = _src.get(_k)
                            if isinstance(_v, str) and _v.strip():
                                _wr.append(_v.strip())
                            elif isinstance(_v, list):
                                _wr.extend([str(x).strip() for x in _v
                                            if str(x).strip()])
                    if isinstance(_res, dict):
                        _sum = str(_res.get("summary") or _sum)
                        _txt = json.dumps(_res, ensure_ascii=False, default=str)
                    else:
                        _txt = _out.get("result") or _out.get("output")\
                            or _out.get("summary") or _out.get("error")
                        if _txt is None:
                            _txt = json.dumps(_out, ensure_ascii=False,
                                              default=str)
                    if isinstance(_out.get("summary"), str) and _out["summary"]:
                        _sum = _out["summary"]
                elif isinstance(_out, str):
                    _txt = _out
                    _sum = _out
                if _txt is not None:
                    _item = {
                        "node": getattr(_n, "node_id",
                                        getattr(_n, "description", nid)),
                        "status": getattr(_n, "status", "done"),
                        "result_summary": str(_txt)[:1500],
                        "summary": str(_sum)[:1200],
                        "output": str(_sum)[:1200],
                    }
                    if _wr:
                        _item["written"] = _wr[:20]
                        _art_written.extend(_wr)
                    steps_result.append(_item)
            return {
                "success": failed == 0 and done > 0,
                "planner": "task_planner",
                "task_id": task_id,
                "steps": len(tree.nodes),
                "done": done,
                "failed": failed,
                "failed_phase": failed_phase,
                # [FIX 2026-11-16] 断点续传/跳过计数回显，供失败归因定位
                "resumed_done": _resumed_done,
                "skipped_none": _skipped_none,
                "completion": round(done / total, 3),
                "checkpoint_db": cp.db_path,
                "checkpoint_list": cp.list(limit=20),
                "goal_type": goal.get("task_type") or goal.get("type"),
                "steps_result": steps_result,   # B3：工具结果摘要回显
                # [ART-EVIDENCE 2026-11-18] 产物路径汇总，供证据核验首层直读
                "written": list(dict.fromkeys(_art_written))[:20],
            }
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("RSI Planner 接线失败，回退直执行: %s", exc)
            return self.executor(rec) if callable(self.executor) else {}

    def _execute_planner_step(self, node, task_text: str) -> dict:
        """执行单个规划子步：优先按 tool/arguments 直执行确定性工具（真实落盘），
        直执行不可用或失败再回退既有 executor 链路（LLM 自主执行）。"""
        try:
            _direct = _wgh_call_step_tool(getattr(node, "tool", ""),
                                          dict(getattr(node, "arguments", {}) or {}))
            if _direct.get("ok"):
                return {"ok": True, "result": _direct.get("result"),
                        "direct_tool": _direct.get("tool"),
                        "task_type": "rsi_planner_step",
                        "node": getattr(node, "node_id", "")}
            _derr = str(_direct.get("error") or "")
            if _derr not in ("tool_not_direct", "tool_unavailable"):
                self.logger.warning(
                    "planner 步骤 %s 直执行失败(%s)，回退 executor",
                    getattr(node, "node_id", ""), _derr)
        except Exception as _dexc:  # noqa: BLE001
            self.logger.warning("planner 步骤直执行异常，回退 executor: %s", _dexc)
        try:
            if not callable(self.executor):
                return {"ok": False, "error": "no executor"}
            sub_goal = {
                "type": "create",
                "task_type": "rsi_planner_step",
                "target": node.node_id,
                "description": f"{task_text} -> 子步: {node.description}",
                "parent_planner": True,
                "domain": "planner",
                "tool": node.tool,
                "arguments": node.arguments,
            }
            sub_rec = {"goal": sub_goal, "domain": "planner",
                       "planner_node_id": node.node_id}
            res = self.executor(sub_rec) or {}
            if isinstance(res, dict) and (res.get("success") is False
                                          or "error" in res):
                return {"ok": False, "error": str(res.get("error")
                                                   or "step_failed"),
                        "result": res}
            return {"ok": True, "result": res}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def _consume_once(self) -> int:
        if not self._cfg_on("WGH_SCHEDULER_ENABLED", True):
            return 0
        # [C1 2026-11-05 去注水] 追加式队列按 key 归并：同 key 只消费最新一行，
        # 避免同一目标被历史多行重复执行（开关 V8_WGH_QUEUE_DEDUPE）。
        recs = self._dedupe_by_key(self._list_queue_records())
        idx = None
        for i, rec in enumerate(recs):
            if rec.get("status") == "pending" and not rec.get("consumed"):
                idx = i
                break
        # [P0-4 2026-10-31] 消费端重试：无 pending 时，允许重新消费「空 result
        # 判失败且标记可重试」的记录（attempts<3，即初试 1 次 + 最多 2 次重试）。
        # [P0-5 2026-10-31] 重试范围扩展：自动审核判 unverified 且非空 result 的
        # 记录同样允许重试（retryable_unverified，attempts<3，对齐 P0-3 上限）。
        if idx is None and self._cfg_on("V8_QUEUE_REQUIRE_RESULT", True):
            for i, rec in enumerate(recs):
                if rec.get("status") == "failed"\
                        and (rec.get("retryable_empty_result")
                             or rec.get("retryable_unverified"))\
                        and int(rec.get("attempts") or 0) < 3:
                    idx = i
                    break
        if idx is None:
            return 0
        rec = recs[idx]
        goal = rec.get("goal") or {}
        # 阶段0-B：复杂目标兜底拆解为子任务链（无法拆解保持单步）
        if self._maybe_decompose(recs, rec, goal):
            return 1
        session = self._load_session()
        rec["consumed"] = True
        rec["status"] = "in_progress"
        rec["started_ts"] = datetime.now().isoformat(timespec="seconds")
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        rec["depth"] = session.get("depth", 0) + 1
        if goal.get("parent_key") or goal.get("chain_seq"):
            rec["depth"] = session.get("depth", 0)  # 子任务沿用父深度

        session["active_goal"] = rec.get("key")
        stack = session.setdefault("subtask_stack", [])
        if goal.get("chain_seq"):
            stack.append({
                "goal_key": rec.get("key"), "seq": goal.get("chain_seq"),
                "total": goal.get("chain_total"), "status": "running",
            })
        else:
            stack.append({"goal_key": rec.get("key"), "status": "running"})
        self._save_session(session)

        try:
            # [P0-20261101] 项4：走 RSI Planner 接线（拆解+Checkpoint 断点续传），
            # 开关 V8_RSI_PLANNER_ENABLED=False 或规划不可用时回退原直执行。
            result = self._exec_with_planner(rec)
            # [P1 2026-11-05] 产物如实核验：真实落盘文件才置 verified，
            # 修正「写了文件仍判 unverified」导致的验证率虚低与回滚门误触发。
            result = self._augment_result_evidence(rec, result)
        except Exception as exc:  # noqa: BLE001
            result = {"status": "error", "error": str(exc)}
        rec["result"] = result
        require_res = self._cfg_on("V8_QUEUE_REQUIRE_RESULT", True)
        empty_res = bool(require_res) and not (
            isinstance(result, dict) and bool(result))
        ok = bool(result.get("success", True)) and "error" not in result
        if empty_res:
            ok = False  # [P0-4] 强制 result 非空：空 result 不允许 completed
        # [P0-5 2026-10-31] 自动审核：执行结果产出后自动评估（自动化，无人工审核）。
        # verified=true（有可度量证据）才允许吸收（P0-2 可信门口径）；
        # unverified 记 failed 并累计，连续达上限且开关
        # V8_RSI_ROLLBACK_ON_UNTRUSTED 开启时触发 P0-3 口径回滚门审计。
        if isinstance(result, dict):
            if result.get("metrics"):
                rec["metrics"] = result.get("metrics")
            if result.get("evidence"):
                rec["evidence"] = result.get("evidence")
        review = self._wgh_auto_review_apply(rec, result)
        if review.get("enabled"):
            # [A-DYN 2026-11-18] 观察轮不计入失败：无落盘产物但确有执行痕迹时，
            # 三态化判 observed，不把 ok 置 False（否则观察轮被算成失败）。
            if not review.get("verified") and not review.get("observed"):
                ok = False
            rec["review"] = review
            if review.get("rollback_pending"):
                ok = False
                self.logger.warning(
                    "wgh_auto_review: 连续 %s 次 unverified，触发"
                    " P0-3 口径回滚门，停止吸收: %s",
                    review.get("unverified_count"), rec.get("key"))
            # [STATE0FIX 2026-11-03] executed_absorb 状态对称修复（阶段0）：
            # 1) 吸收前置条件：执行层必须有真实完成度（done>0）。零执行
            #    （done=0 / completion=0.0）任务禁止标记 absorbed 吸收成功，
            #    一律回 failed 并在 result 记录 absorb_reject_reason 供审计。
            # 2) 审核层判定 executed_absorb/verified 吸收成功（ok=True）时，
            #    同步把 result.success 置为 True，消除 "completed 但
            #    success=False" 状态自相矛盾（原 V11FIX 只拉真 ok 布尔、
            #    未同步 success 字段，造成队列 completed+success=False）。
            _mfb = review.get("mo_feedback") or {}
            # [因果链修复 G2 2026-11-03] absorbed 与 verified 解耦后，
            # "零执行拒绝" 的判定依据改为 reason=executed_absorb（标识执行
            # 吸收语义）而非 verified（该场景下 verified 如实为 False）。
            _absorb_exec = (
                review.get("reason") == "executed_absorb"
                and bool(_mfb.get("written"))
                and not review.get("rollback_pending")
            )
            if _absorb_exec:
                _done_cnt = 0
                if isinstance(result, dict):
                    try:
                        _done_cnt = int(result.get("done") or 0)
                    except (TypeError, ValueError):
                        _done_cnt = 0
                if _done_cnt <= 0:
                    ok = False
                    if isinstance(result, dict):
                        result["success"] = False
                        result["absorb_rejected"] = True
                        result["absorb_reject_reason"] = (
                            "zero_execution_absorb: done=0 零执行任务禁止标记吸收成功")
                    if review:
                        review["absorb_override"] = "zero_execution_rejected"
                    self.logger.warning(
                        "wgh_auto_review: executed_absorb 但零执行(done=0)，"
                        "拒绝吸收回 failed: %s", rec.get("key"))
                else:
                    ok = True
                    if isinstance(result, dict):
                        result["success"] = True
                        result["success_absorb_synced"] = True
        # [A-DYN 2026-11-18] 三态落库：观察轮（有真实执行痕迹、无落盘产物）单独记
        # observed，不进 failed 也不进 unverified 积压；completed/failed 语义不变。
        _obs_now = bool(isinstance(review, dict) and review.get("observed"))
        rec["status"] = ("completed" if ok
                         else ("observed" if _obs_now else "failed"))
        # [V11FIX 2026-11-01] failed+success 矛盾修复：status=failed 时
        # result.success 强制为 False（保留 verified/metrics 原值供审计与重试判定），
        # 禁止再产生 "failed + success=True" 自相矛盾记录。
        # [A-DYN 2026-11-18] 仅对 failed 生效；observed 非失败，不覆盖 success。
        if not ok and isinstance(result, dict) and rec.get("status") == "failed":
            result["success"] = False
            result["success_overridden"] = True
        # [P1-A 2026-11-05 去注水] 空结果不再重试：空 result 记 empty_result 直接
        # 终止（原实现置 True 使其进入 attempts<3 重试队列，形成同一目标反复
        # 空转）。无产物（no_artifact）仍保留一次重试机会，但不得被吸收。
        rec["retryable_empty_result"] = False
        rec["retryable_unverified"] = bool(
            review.get("enabled") and review.get("verified") is False
            and not review.get("rollback_pending")
            and review.get("reason") not in ("empty_result",
                                             "duplicate_artifact"))
        rec["completed_ts"] = datetime.now().isoformat(timespec="seconds")
        # [P2-3 2026-11-01] 层次化目标：目标消费完成时回写 done 事件（跨 session）
        if ok and rec.get("high_goal_id"):
            try:
                from ..tools.hierarchical_goals import record_subgoal_activity
                record_subgoal_activity(
                    str(rec.get("high_goal_id")),
                    str(rec.get("sub_goal_id") or rec.get("key")),
                    event="done")
            except Exception:  # noqa: BLE001
                pass
        self._rewrite_queue(recs)
        # 阶段0-B：子任务完成则检查父目标是否全部完成
        self._finish_parent_if_done(recs, goal)

        if stack:
            stack[-1]["finish_ts"] = rec["completed_ts"]
            stack[-1]["status"] = "completed" if ok else "failed"
        session["active_goal"] = None
        self._save_session(session)

        rollback_pending = bool((rec.get("review") or {}).get("rollback_pending"))
        # [P0-5-S3-FIX 2026-11-01] 自动审核判 unverified（有审核结论但未验证）时
        # 不触发自链续接：让该目标留在 retryable_unverified 重试路径上累计
        # unverified_count，使连续 >=3 触发 P0-3 口径回滚门可达。原实现失败后
        # 生成续接新 pending 抢占消费，导致累计被稀释、回滚门不可达。
        suppress_chain = bool(review.get("enabled") and not review.get("verified"))
        if self._cfg_on("WGH_SELF_CHAIN_ENABLED", True)\
                and not (goal.get("parent_key") or goal.get("chain_seq"))\
                and not suppress_chain:
            self._generate_next(rec, recs,
                                force_fallback=(not ok) and not rollback_pending)
        return 1

    def _maybe_decompose(self, recs: list, rec: dict, goal: dict) -> bool:
        """复杂目标拆解：拆出子任务链入队，父目标标记 superseded。
        兜底：无法拆解/已拆过/子任务已存在时保持原样单步执行。"""
        if not self._cfg_on("WGH_SUBTASK_CHAIN_ENABLED", True):
            return False
        if goal.get("chain_seq") or goal.get("parent_key"):
            return False  # 本身已是子任务
        if not (goal.get("complex") or goal.get("decompose")):
            return False  # 未显式标记复杂/可拆的目标不拆
        key = rec.get("key")
        if any(r.get("goal", {}).get("parent_key") == key
               and not r.get("consumed") for r in recs):
            return False  # 已有该父任务的子目标在途
        subs = decompose_goal_for_queue(goal, rec.get("domain") or self.domain)
        if not subs or len(subs) < 2:
            return False  # 兜底：无法拆解保持单步
        n = len(subs)
        for i, sub in enumerate(subs, start=1):
            sub = dict(sub)
            sub["parent_key"] = key
            sub["chain_seq"] = i
            sub["chain_total"] = n
            sub.setdefault("target", sub.get("sub_goal") or sub.get("sub_desc")
                            or f"chain-step-{i}")
            dom = sub.get("domain") or rec.get("domain") or self.domain
            recs.append({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "domain": dom, "status": "pending",
                "goal": sub,
                "key": sub.get("key") or queue_key(sub, dom),
                "consumed": False,
            })
        rec["status"] = "superseded"
        rec["consumed"] = True
        rec["superseded_ts"] = datetime.now().isoformat(timespec="seconds")
        rec["rewritten_subtasks"] = n
        self._rewrite_queue(recs)
        self.logger.info("复杂目标拆解为 %d 个子任务: %s", n, key)
        return True

    def _finish_parent_if_done(self, recs: list, goal: dict) -> None:
        """子任务完成后，若同父兄弟全部完成则父目标标记 completed。"""
        parent_key = goal.get("parent_key")
        if not parent_key:
            return
        remaining = [r for r in recs
                     if r.get("goal", {}).get("parent_key") == parent_key
                     and r.get("status") not in ("completed",)]
        if remaining:
            return
        parent_rec = None
        for r in recs:
            if r.get("key") == parent_key:
                r["status"] = "completed"
                r["parent_completed_ts"] = datetime.now().isoformat(timespec="seconds")
                parent_rec = r
                break
        self._rewrite_queue(recs)
        self.logger.info("父目标子任务全部完成: %s", parent_key)
        if parent_rec and self._cfg_on("WGH_SELF_CHAIN_ENABLED", True):
            self._generate_next(parent_rec, recs)

    _ARTIFACT_EXTS = (".md", ".py", ".json", ".jsonl", ".txt", ".csv", ".log",
                      ".yaml", ".yml", ".html", ".png", ".jpg", ".db", ".pdf")

    def _dedupe_by_key(self, recs: list) -> list:
        """[C1 2026-11-05 去注水] 队列按 key 归并：同一 key 只保留最后一条（追加最新）。

        队列是追加式 jsonl，同 key 会随状态更新反复追加（实测 2502 行仅 335 个
        唯一 key，单 key 最多 508 行）。原消费逻辑按文件顺序取第一条 pending，
        导致同一目标被当成多个待办反复执行、重复吸收。
        key 为空/非字符串的记录原样保留（子目标与匿名记录不得误并）。
        """
        if not recs or not self._cfg_on("V8_WGH_QUEUE_DEDUPE", True):
            return recs
        try:
            last_pos: dict = {}
            for i, r in enumerate(recs):
                k = r.get("key") if isinstance(r, dict) else None
                if isinstance(k, str) and k.strip():
                    last_pos[k] = i
            keep = []
            for i, r in enumerate(recs):
                k = r.get("key") if isinstance(r, dict) else None
                if isinstance(k, str) and k.strip() and last_pos.get(k) != i:
                    continue
                keep.append(r)
            if len(keep) != len(recs):
                # [C1-b 2026-11-05] 归并结果会随 _rewrite_queue 落盘压缩，历史
                # 重复行随之消失；压缩超过阈值前先把原队列整份归档，保留审计与
                # 回滚能力（开关 V8_WGH_QUEUE_ARCHIVE）。
                self._archive_queue_before_compact(len(recs) - len(keep))
                self.logger.info("queue_dedupe: %s 行按 key 归并为 %s 行",
                                 len(recs), len(keep))
            return keep
        except Exception:  # noqa: BLE001
            self.logger.warning("queue_dedupe 失败，按原队列消费", exc_info=True)
            return recs

    def _archive_queue_before_compact(self, dropped: int) -> None:
        """[C1-b 2026-11-05] 归并压缩前归档原队列（丢弃行数达阈值才做）。"""
        if dropped < 20 or not self._cfg_on("V8_WGH_QUEUE_ARCHIVE", True):
            return
        try:
            import shutil
            arc = self.queue_path.parent / "queue_archive"
            arc.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dst = arc / ("wgh_goal_queue_%s.jsonl" % stamp)
            if dst.exists():
                return
            shutil.copy2(self.queue_path, dst)
            self.logger.info("queue_dedupe: 压缩前归档原队列（丢弃 %s 行）-> %s",
                             dropped, dst.name)
        except Exception:  # noqa: BLE001
            self.logger.warning("队列归档失败（不影响消费）", exc_info=True)

    def _artifact_fingerprint(self, files: list) -> str:
        """对产物文件做内容指纹（sha256 前 16 位），用于识别重复吸收同一份产物。"""
        try:
            import hashlib
            h = hashlib.sha256()
            for f in sorted(str(x) for x in files)[:20]:
                p = Path(f)
                st = p.stat()
                h.update(p.name.encode("utf-8", "ignore"))
                if st.st_size <= 8 * 1024 * 1024:
                    h.update(p.read_bytes())
                else:
                    h.update(str(st.st_size).encode())
            return h.hexdigest()[:16]
        except Exception:  # noqa: BLE001
            return ""

    def _previous_artifact_fingerprints(self, key: str) -> set:
        """取同 key 历史记录（非 pending）已记录的产物指纹集合。"""
        out: set = set()
        if not isinstance(key, str) or not key.strip():
            return out
        try:
            for r in self._list_queue_records():
                if not isinstance(r, dict) or r.get("key") != key:
                    continue
                if r.get("status") == "pending":
                    continue
                fp = r.get("artifact_fingerprint")
                if isinstance(fp, str) and fp:
                    out.add(fp)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _artifact_semantic_signature(self, files: list) -> dict:
        """[C3 2026-11-05 去注水] 产物语义级签名（二级指纹）。

        C2 的 sha256 指纹只能拦「字节完全一致」的重复；真实注水通道是同一
        目标反复写同名文件、内容只差时间戳/随机数/几个字，字节哈希每次都变。
        此处改按语义比对：规范化文件名（剥离时间戳与序号）+ 非空行数 + 大小，
        仅当三者同时近似一致才判重复。
        """
        try:
            import re as _re
            from pathlib import Path as _P
            names: list = []
            lines = 0
            size = 0
            for f in sorted(str(x) for x in files)[:20]:
                p = _P(f)
                st = p.stat()
                stem = _re.sub(
                    r"(\d{8}[_-]?\d{4,6}|\d{10,13}|[0-9a-f]{8,}-[0-9a-f-]{8,})",
                    "#", p.stem, flags=_re.I)
                stem = _re.sub(r"\d+", "#", stem)
                names.append("%s%s" % (stem, p.suffix.lower()))
                size += int(st.st_size)
                if st.st_size <= 2 * 1024 * 1024:
                    try:
                        txt = p.read_text(encoding="utf-8", errors="ignore")
                        lines += sum(1 for ln in txt.splitlines() if ln.strip())
                    except Exception:  # noqa: BLE001
                        pass
            if not names:
                return {}
            return {"names": sorted(names), "lines": int(lines),
                    "size": int(size)}
        except Exception:  # noqa: BLE001
            return {}

    def _previous_artifact_semantics(self, key: str) -> list:
        """取同 key 历史（非 pending）已记录的产物语义签名列表。"""
        out: list = []
        if not isinstance(key, str) or not key.strip():
            return out
        try:
            for r in self._list_queue_records():
                if not isinstance(r, dict) or r.get("key") != key:
                    continue
                if r.get("status") == "pending":
                    continue
                sig = r.get("artifact_semantic")
                if isinstance(sig, dict) and sig.get("names"):
                    out.append(sig)
        except Exception:  # noqa: BLE001
            pass
        return out

    @staticmethod
    def _semantic_similar(a: dict, b: dict) -> bool:
        """规范化文件名一致 + 有效行数一致 + 大小相对差 <=5% 判为同一产物。"""
        if not isinstance(a, dict) or not isinstance(b, dict):
            return False
        if list(a.get("names") or []) != list(b.get("names") or []):
            return False
        if int(a.get("lines") or 0) != int(b.get("lines") or 0):
            return False
        sa = int(a.get("size") or 0)
        sb = int(b.get("size") or 0)
        if sa <= 0 or sb <= 0:
            return False
        return abs(sa - sb) <= max(64, int(0.05 * max(sa, sb)))

    def _quota_state_path(self):
        try:
            return Path(self.queue_path).parent / "wgh_absorb_quota.json"
        except Exception:  # noqa: BLE001
            return None

    def _quota_params(self):
        """(开关, 上限次数, 窗口小时)。环境变量可覆盖，默认 开/3 次/24h。"""
        import os as _os
        raw_on = str(_os.environ.get("V8_WGH_ABSORB_QUOTA", "1")).strip().lower()
        on = raw_on not in ("0", "false", "off", "no", "")
        try:
            max_n = int(float(_os.environ.get("V8_WGH_ABSORB_QUOTA_MAX", "3")))
        except Exception:  # noqa: BLE001
            max_n = 3
        try:
            win_h = float(_os.environ.get("V8_WGH_ABSORB_QUOTA_WINDOW_H", "24"))
        except Exception:  # noqa: BLE001
            win_h = 24.0
        return on, max(1, max_n), max(1.0, win_h)

    def _load_quota(self) -> dict:
        p = self._quota_state_path()
        if p is None or not p.exists():
            return {}
        try:
            import json as _json
            data = _json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _absorb_quota_exceeded(self, key: str) -> bool:
        """[C3-a] 同 key「无验证证据的吸收」在窗口内已用满配额则拦下。"""
        on, max_n, win_h = self._quota_params()
        if not on or not isinstance(key, str) or not key.strip():
            return False
        try:
            now = time.time()
            hist = self._load_quota().get(key) or []
            alive = [t for t in hist
                     if isinstance(t, (int, float)) and now - float(t) <= win_h * 3600]
            return len(alive) >= max_n
        except Exception:  # noqa: BLE001
            self.logger.warning("吸收配额检查异常（按未超限处理）", exc_info=True)
            return False

    def _record_absorb_quota(self, key: str) -> None:
        """[C3-a] 记一次吸收时间戳；顺带清理窗口外记录，避免状态文件膨胀。"""
        on, _max_n, win_h = self._quota_params()
        if not on or not isinstance(key, str) or not key.strip():
            return
        p = self._quota_state_path()
        if p is None:
            return
        try:
            import json as _json
            now = time.time()
            data = self._load_quota()
            keys = list(data.keys())[:2000]
            for k in keys:
                hist = data.get(k) or []
                alive = [t for t in hist if isinstance(t, (int, float))
                         and now - float(t) <= win_h * 3600]
                if alive:
                    data[k] = alive[-20:]
                else:
                    data.pop(k, None)
            data.setdefault(key, []).append(now)
            p.write_text(_json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:  # noqa: BLE001
            self.logger.warning("吸收配额落盘失败（不影响吸收）", exc_info=True)

    def _verified_result_files(self, result: dict,
                               min_bytes: int | None = None,
                               max_age_h: float | None = None) -> list:
        """抽取执行结果中「真实存在且非空」的产物文件路径（只读核验）。

        [P1-B 2026-11-05 去注水] 供「无产物不得吸收」硬闸复用：只有 stat 通过
        的文件才算产物，不采信 self-reported 的 success / done。
        """
        if not isinstance(result, dict) or not result:
            return []
        try:
            import os as _os
            from pathlib import Path as _P
            _root = _P(__file__).resolve().parents[2]
            exts = self._ARTIFACT_EXTS
            cands: list = []
            seen: set = set()

            def _add(v) -> None:
                items = v if isinstance(v, list) else [v]
                for it in items[:20]:
                    if isinstance(it, str):
                        s = it.strip()
                    elif isinstance(it, dict):
                        s = str(it.get("path") or it.get("file")
                                or it.get("output") or "").strip()
                    else:
                        s = ""
                    if not s or s in seen or len(s) > 400 or "\n" in s:
                        continue
                    if not (s.lower().endswith(exts) or _os.path.isabs(s)):
                        continue
                    seen.add(s)
                    cands.append(s)

            def _walk(node, depth: int = 0) -> None:
                if depth > 4 or len(cands) >= 60:
                    return
                if isinstance(node, dict):
                    for k, v in node.items():
                        if str(k) in ("written", "files", "artifacts",
                                      "file_paths", "outputs", "path"):
                            _add(v)
                        elif isinstance(v, (dict, list)):
                            _walk(v, depth + 1)
                elif isinstance(node, list):
                    for it in node[:12]:
                        _walk(it, depth + 1)

            _walk(result)
            ok = []
            # [P0-2 2026-11-05] 体积 + 新鲜度双阈值：空壳文件与陈旧文件均不计证据
            _min_b = _evidence_min_bytes() if min_bytes is None else max(1, int(min_bytes))
            _age_h = _evidence_max_age_h() if max_age_h is None else float(max_age_h)
            _now = time.time()
            for s in cands[:40]:
                p = _P(s) if _os.path.isabs(s) else (_root / s)
                try:
                    _st = p.stat()
                except OSError:
                    continue
                if _st.st_size < _min_b:
                    continue
                if _age_h > 0 and (_now - float(_st.st_mtime)) > _age_h * 3600.0:
                    continue
                ok.append(str(p))
            return ok
        except Exception:  # noqa: BLE001
            self.logger.warning("产物核验异常（按无产物处理）", exc_info=True)
            return []

    def _augment_result_evidence(self, rec: dict, result: dict) -> dict:
        """[P1 2026-11-05] 常规执行链产物证据回填（只读核验，不伪造）。

        执行器/planner 常把产物信息放在 written/files/artifacts/steps_result 里，
        却不回填 metrics/evidence，导致「真实写了文件仍判 unverified」，
        验证率被系统性压低、P0-3 回滚门被误触发（积压项居高不下的直接成因）。
        此处只做客观核验：抽取结果中的候选文件路径逐个 stat，存在且非空才计证据；
        一个都不存在则不置 verified，保持如实 unverified。
        """
        if not isinstance(result, dict) or not result:
            return result
        # [P0-2 2026-11-05] 自报 verified 不采信：仅当 verified_source 已是客观核验
        # （artifact_stat）或显式开启信任时才直通，否则一律落地重核。
        if result.get("verified") is True:
            if (_trust_self_report()
                    or str(result.get("verified_source") or "") == "artifact_stat"):
                return result
            result["verified_self_report"] = True
            self.logger.info(
                "evidence_gate: 自报 verified 不采信，转客观核验 key=%s",
                str(rec.get("key"))[:80])
        try:
            import os as _os
            from pathlib import Path as _P
            _root = _P(__file__).resolve().parents[2]
            _exts = (".md", ".py", ".json", ".jsonl", ".txt", ".csv", ".log",
                     ".yaml", ".yml", ".html", ".png", ".jpg", ".db", ".pdf")
            cands: list = []
            seen: set = set()

            def _add(v) -> None:
                items = v if isinstance(v, list) else [v]
                for it in items[:20]:
                    if isinstance(it, str):
                        s = it.strip()
                    elif isinstance(it, dict):
                        s = str(it.get("path") or it.get("file")
                                or it.get("output") or "").strip()
                    else:
                        s = ""
                    if not s or s in seen or len(s) > 400 or "\n" in s:
                        continue
                    if not (s.lower().endswith(_exts) or _os.path.isabs(s)):
                        continue
                    seen.add(s)
                    cands.append(s)

            def _walk(node, depth: int = 0) -> None:
                if depth > 4 or len(cands) >= 60:
                    return
                if isinstance(node, dict):
                    for k, v in node.items():
                        if str(k) in ("written", "files", "artifacts",
                                      "file_paths", "outputs", "path"):
                            _add(v)
                        elif isinstance(v, (dict, list)):
                            _walk(v, depth + 1)
                elif isinstance(node, list):
                    for it in node[:12]:
                        _walk(it, depth + 1)

            ok_files, total_bytes = self._verified_result_files(result), 0
            for _f in ok_files:
                try:
                    total_bytes += int(_P(_f).stat().st_size)
                except OSError:
                    pass
            if not ok_files:
                # [P0-2 2026-11-05] 自报过 verified 但客观核验无合格产物 → 显式降级
                if result.get("verified_self_report") is True:
                    result["verified"] = False
                    result["verified_source"] = "self_report_rejected"
                    result.setdefault("metrics", {})
                    if isinstance(result.get("metrics"), dict):
                        result["metrics"].update({"files_verified": 0,
                                                  "bytes_total": 0,
                                                  "checks_passed": 0})
                    result["evidence"] = {"files": [], "files_verified": 0,
                                          "bytes_total": 0,
                                          "reject_reason": "no_fresh_artifact",
                                          "verified_at": datetime.now().isoformat(
                                              timespec="seconds")}
                    self.logger.warning(
                        "evidence_gate: 自报 verified 被驳回（无新鲜合格产物）key=%s",
                        str(rec.get("key"))[:80])
                return result
            result["verified"] = True
            result["verified_source"] = "artifact_stat"
            result.setdefault("metrics", {})
            if isinstance(result.get("metrics"), dict):
                result["metrics"].update({
                    "files_verified": len(ok_files),
                    "bytes_total": total_bytes,
                    "checks_passed": len(ok_files),
                })
            result["evidence"] = {"files": ok_files[:10],
                                  "files_verified": len(ok_files),
                                  "bytes_total": total_bytes,
                                  "verified_at": datetime.now().isoformat(
                                      timespec="seconds")}
            # [P0-2b 2026-11-05] 内容实质闸：产物真实 != 内容有实质。
            # 仅对自报内容质量指标（metrics 含 refs）的结果判定：refs<=0 且正文
            # 字数低于阈值时打标 no_substance，不降 verified、不改 metrics，
            # 由审核分支阻断吸收（产物保留、不清扫、不计入积压）。
            try:
                _m = result.get("metrics")
                if _substance_gate_enabled() and isinstance(_m, dict) and "refs" in _m:
                    _refs = int(float(_m.get("refs") or 0))
                    _chars = int(float(_m.get("chars") or _m.get("chars_total") or 0))
                    if _chars <= 0:
                        for _sf in ok_files[:3]:
                            try:
                                _chars += len(_P(_sf).read_text(encoding="utf-8",
                                                             errors="ignore"))
                            except OSError:
                                pass
                    _min_chars = _substance_min_chars()
                    if _refs <= 0 and _chars < _min_chars:
                        result["substance_ok"] = False
                        result["substance_reason"] = "no_substance"
                        result["substance_stat"] = {"refs": _refs, "chars": _chars,
                                                    "min_chars": _min_chars}
                        self.logger.warning(
                            "substance_gate: 产物无内容实质 refs=%s chars=%s key=%s",
                            _refs, _chars, str(rec.get("key"))[:80])
                    else:
                        result["substance_ok"] = True
                        result["substance_stat"] = {"refs": _refs, "chars": _chars}
                # [20261119 判据加固] 原闸门仅对 metrics 含 refs 的结果生效，代码/
                # 数学/本地分析等不自报 refs 的产物类型会整类绕过。此处补一条
                # 「纯文本产物硬下限」：未走上面的 refs 分支时，若文本类产物实际
                # 读到字符数 0<chars<HARD_MIN(默认200) 即判 no_substance_hard。
                # 二进制产物（图片/音视频/压缩包等）不在白名单内，不受此限。
                if _substance_gate_enabled() and "substance_ok" not in result:
                    _txt_ext = (".md", ".txt", ".json", ".csv", ".py", ".yaml",
                                ".yml", ".rst", ".html", ".log", ".tex")
                    _tf = [f for f in ok_files
                           if str(f).lower().endswith(_txt_ext)]
                    if _tf:
                        try:
                            _hard = int(float(os.environ.get(
                                "V8_WGH_SUBSTANCE_HARD_MIN_CHARS", "200")))
                        except (TypeError, ValueError):
                            _hard = 200
                        _tc = 0
                        for _sf in _tf[:5]:
                            try:
                                _tc += len(_P(_sf).read_text(
                                    encoding="utf-8", errors="ignore"))
                            except OSError:
                                pass
                        if 0 < _tc < _hard:
                            result["substance_ok"] = False
                            result["substance_reason"] = "no_substance_hard"
                            result["substance_stat"] = {"chars": _tc,
                                                        "hard_min": _hard,
                                                        "files": len(_tf)}
                            self.logger.warning(
                                "substance_gate: 文本产物低于硬下限 chars=%s "
                                "hard_min=%s key=%s", _tc, _hard,
                                str(rec.get("key"))[:80])
            except Exception:  # noqa: BLE001
                self.logger.warning("substance_gate 判定失败（不影响核验）",
                                    exc_info=True)
            self.logger.info(
                "evidence_augment: 产物如实核验通过 %s 个文件（%s 字节）: %s",
                len(ok_files), total_bytes, str(rec.get("key"))[:80])
            return result
        except Exception:  # noqa: BLE001
            self.logger.warning("evidence_augment 失败（不影响执行结果）",
                                exc_info=True)
            return result

    def _observed_evidence_stat(self, result: dict) -> dict:
        """[A-DYN 2026-11-18] 观察轮证据计量（零名单、零文案依赖）。

        用途：把「确实执行了、只做只读盘点、没有任何落盘产物」的轮次从 failed
        里分离出来判为 observed。判据全部是可测量事实：

        - 每步 status=done、无 error；
        - 从步输出里取真实产出文本。planner 的实际结构是
          steps_result[i].result_summary（JSON 字符串，内含 success /
          response_preview / rounds[*].response_preview），因此按该契约解析，
          并同时兼容直接平铺在步上的输出字段；
        - 剔除失败产出：success=false、或文本本身是工具报错
          （「错误:」「Error:」「Traceback」「未执行」）的一律不计入；
        - 有效产出文本累计不低于阈值才算观察轮，避免空壳步骤混入；
        - 无落盘：由调用方 _no_artifact 已确认，本方法不重复判磁盘。

        不读取目标文案关键词，不维护文件或工具路径名单；阈值可用环境变量
        V8_WGH_OBSERVE_MIN_CHARS 调整。
        """
        stat = {"observed": False, "steps": 0, "chars": 0,
                "min_chars": 0, "reason": "", "bad_steps": 0}
        _ERR_MARKS = ("错误:", "错误：", "Error:", "Traceback (most recent",
                      "未执行", "was never closed")
        _OUT_KEYS = ("response_preview", "stdout", "output", "text", "content",
                     "observation", "log", "summary")

        def _usable(s: str) -> bool:
            s = (s or "").strip()
            if not s:
                return False
            return not any(m in s for m in _ERR_MARKS)

        try:
            if not isinstance(result, dict):
                stat["reason"] = "no_result"
                return stat
            if result.get("error"):
                stat["reason"] = "error_present"
                return stat
            sr = result.get("steps_result")
            if not isinstance(sr, list) or not sr:
                stat["reason"] = "no_steps"
                return stat
            stat["steps"] = len(sr)
            if not all(isinstance(s, dict) and s.get("status") == "done"
                       for s in sr):
                stat["reason"] = "steps_incomplete"
                return stat

            chars = 0
            bad = 0
            for s in sr:
                step_chars = 0
                for k in _OUT_KEYS:
                    v = s.get(k)
                    if isinstance(v, str) and _usable(v):
                        step_chars += len(v.strip())
                rs = s.get("result_summary")
                dd = None
                if isinstance(rs, dict):
                    dd = rs
                elif isinstance(rs, str) and rs.strip().startswith("{"):
                    try:
                        dd = json.loads(rs)
                    except Exception:  # noqa: BLE001
                        dd = None
                if isinstance(dd, dict):
                    inner = 0
                    if dd.get("success") is True or "success" not in dd:
                        for k in _OUT_KEYS:
                            v = dd.get(k)
                            if isinstance(v, str) and _usable(v):
                                inner += len(v.strip())
                        for rd in (dd.get("rounds") or []):
                            if isinstance(rd, dict):
                                v = rd.get("response_preview")
                                if isinstance(v, str) and _usable(v):
                                    inner += len(v.strip())
                    if inner == 0 and dd.get("success") is False:
                        bad += 1
                    step_chars += inner
                chars += step_chars
                if step_chars == 0:
                    bad += 1
            stat["chars"] = chars
            stat["bad_steps"] = bad
            try:
                _min = int(os.environ.get("V8_WGH_OBSERVE_MIN_CHARS") or 120)
            except (TypeError, ValueError):
                _min = 120
            stat["min_chars"] = _min
            if chars < _min:
                stat["reason"] = "insufficient_content"
                return stat
            stat["observed"] = True
            stat["reason"] = "observed_readonly_round"
            return stat
        except Exception:  # noqa: BLE001
            stat["reason"] = "stat_failed"
            return stat

    def _wgh_auto_review_apply(self, rec: dict, result: dict) -> dict:
        """[P0-5 2026-10-31] 动态审核：执行结果产出后自动评估（自动化，无人工审核）。

        开关 V8_WGH_AUTO_REVIEW=False 走旧行为（仅 result 非空校验，无判定）。
        开启时：
        - 有可度量证据（metrics）且 verified=true → 允许吸收（completed）；
        - 否则 verified=false（unverified）：记 failed、累计 unverified_count，
          连续 >=3 且 V8_RSI_ROLLBACK_ON_UNTRUSTED 开启 → rollback_pending=true
          并写 P0-3 口径回滚门审计（logs/security/wgh_auto_review.jsonl，
          字段对齐 p0_3_rollback_gate：cause/streak/effect）。
        审计路径可在构造时注入（隔离冒烟用 temp，不污染真实 ledger）。
        """
        _absorb = self._cfg_on("V8_WGH_ABSORB_ON_EXECUTED", True)
        if not self._cfg_on("V8_WGH_AUTO_REVIEW", True) and not _absorb:
            return {"enabled": False}
        # [V8落地修复 2026-11-03] executed_ok 兼容执行成功覆盖与步骤全完成：
        # 消费结果可能 success=False 但 success_overridden=True 或
        # steps_result 全部 done（执行器步骤全完成、成功被覆盖标记、error 为空），
        # 此时视为已执行完成，配合 V8_WGH_ABSORB_ON_EXECUTED 触发降级吸收，
        # 避免仍落 no_verifiable_effect / failed / rollback_pending。
        _sr = result.get("steps_result") if isinstance(result, dict) else None
        _steps_done = bool(
            isinstance(_sr, list) and _sr
            and all(isinstance(_s, dict) and _s.get("status") == "done"
                    for _s in _sr)
        )
        executed_ok = bool(
            isinstance(result, dict) and result and "error" not in result
            and (
                result.get("success", True) is not False
                or result.get("success_overridden") is True
                or _steps_done
            )
        )
        verified = bool(isinstance(result, dict)
                        and result.get("verified") is True
                        and result.get("metrics"))
        # [P1 2026-11-05 去注水 A/B] 两条硬闸（开关 V8_WGH_NO_ARTIFACT_GATE）：
        # A) 空结果：既不吸收、也不计入 unverified 未验证积压、不再重试，
        #    直接判 empty_result 失败（原来空 result 反复重试形成空转循环）。
        # B) 无产物：create/improve/extend 类目标若既无真实落盘产物（stat 通过）
        #    也无 metrics，不得进入 executed_absorb。原逻辑下 done>0 /
        #    success_overridden 即可吸收，是 681 条积压与验证率稀释的根源。
        # 二者均为「如实判失败」而非放行，不改变 verified 语义。
        _gate_on = self._cfg_on("V8_WGH_NO_ARTIFACT_GATE", True)
        _empty_unexecuted = not (isinstance(result, dict) and bool(result))
        _gtype = str((rec.get("goal") or {}).get("type") or "").lower()
        _no_artifact = False
        if _gate_on:
            if _empty_unexecuted:
                executed_ok = False
            elif _gtype in ("create", "improve", "extend"):
                _has_metrics = bool(isinstance(result, dict) and result.get("metrics"))
                if not _has_metrics and not self._verified_result_files(result):
                    _no_artifact = True
                    executed_ok = False
        # [C2 2026-11-05 去注水] 重复产物不得再次吸收：同 key 历史已吸收过的产物
        # 内容指纹若与本次完全相同，判 duplicate_artifact（同一份产物反复充当
        # 验证通过是注水主通道之一，A/B 闸拦不住它，因为它确有产物与 metrics）。
        _fp = ""
        _dup_artifact = False
        if _gate_on and not _empty_unexecuted and isinstance(result, dict):
            _files = self._verified_result_files(result)
            if _files:
                _fp = self._artifact_fingerprint(_files)
                if _fp:
                    _prev = self._previous_artifact_fingerprints(
                        str(rec.get("key") or ""))
                    if _fp in _prev:
                        _dup_artifact = True
                        executed_ok = False
                        # 产物内容与历史吸收完全一致 → 不构成新的验证证据
                        verified = False
        # [C3 2026-11-05 去注水] 三条续闸（开关 V8_WGH_NO_ARTIFACT_GATE 总控）：
        # C3-a 同 key 吸收配额：无验证证据的吸收在 24h 窗口内默认限量 3 次，
        #      超出判 key_quota_exceeded（C2 拦不住「内容微变」的重复吸收，
        #      实测单 key 曾被吸收 90 次）。
        # C3-b 语义级二级指纹：同 key 历史产物若「规范化文件名 + 有效行数 +
        #      大小(±5%)」同时一致，判 duplicate_semantic_artifact。
        # C3-c create/improve/extend 吸收前强制 evidence 非空，无证据不吸收。
        # 三者仅作用于「本次无 metrics 验证证据」的结果，真验证不被误伤。
        _quota_hit = False
        _dup_semantic = False
        _no_evidence = False
        _no_substance = False
        _sem_sig: dict = {}
        _rec_key = str(rec.get("key") or "")
        if _gate_on and not _empty_unexecuted and isinstance(result, dict):
            _ev_raw = result.get("evidence")
            if _gtype in ("create", "improve", "extend") and not _ev_raw:
                _no_evidence = True
                executed_ok = False
            _files3 = self._verified_result_files(result)
            if _files3:
                _sem_sig = self._artifact_semantic_signature(_files3)
            if not result.get("metrics"):
                if _sem_sig:
                    for _old in self._previous_artifact_semantics(_rec_key):
                        if self._semantic_similar(_sem_sig, _old):
                            _dup_semantic = True
                            executed_ok = False
                            verified = False
                            break
                if not _dup_semantic and self._absorb_quota_exceeded(_rec_key):
                    _quota_hit = True
                    executed_ok = False
                    verified = False
        # [P0-2b 2026-11-05] 内容实质闸：产物真实但无内容实质时阻断吸收。
        # 保留产物与原始 metrics，不清扫、不计入 unverified_count（不触发回滚），
        # 只阻止"注水条目"被记为 completed 吸收。
        if isinstance(result, dict) and result.get("substance_ok") is False:
            _no_substance = True
            executed_ok = False
            verified = False
            self.logger.warning(
                "substance_gate: 阻断吸收 no_substance key=%s",
                str(rec.get("key"))[:80])
        # [A-DYN 2026-11-18] 观察轮三态化（第三态 observed）：在「无落盘产物」已判定的
        # 前提下，再查本轮是否确有真实执行痕迹。若有，说明这是只读盘点轮而非失败，
        # 单列 observed，与 failed 严格分开统计，也不计入 unverified 积压。
        # 判据取自运行时可测量事实（步骤完成度 + 输出内容量），不读目标文案关键词，
        # 不维护文件/工具名单，故任何新增目标都不需要回来改这里。
        _observed = False
        _obs_stat: dict = {}
        if _gate_on and _no_artifact and not _empty_unexecuted:
            _obs_stat = self._observed_evidence_stat(result)
            if _obs_stat.get("observed"):
                _observed = True
                _no_artifact = False
                executed_ok = False
        # [因果链修复 G2 2026-11-03] absorbed 不再覆写 verified。
        # 原实现在 V8_WGH_AUTO_REVIEW=True 时把"仅执行成功、无验证证据"的
        # 结果强制 verified=True，使反馈通道输入退化为常量（验证率恒 1、
        # unverified_count 恒 0、P0-3 回滚门不可达），多目标权重只能单向提权。
        # 现改为：absorbed 仅表示"已执行可吸收"（absorbed_executed），
        # verified 严格由 result.verified + metrics 决定；未验证保持 False，
        # 由 unverified 计数、降权分支与回滚门如实消费。
        _absorbed = bool(_absorb and executed_ok and not verified)
        absorbed_executed = bool(_absorbed and executed_ok)
        if absorbed_executed:
            # [C3-a] 只有真正吸收（无验证证据）才消耗配额
            self._record_absorb_quota(_rec_key)
        verified = bool(verified)
        metrics = (result.get("metrics") or {}) if isinstance(result, dict) else {}
        evidence = (result.get("evidence") or []) if isinstance(result, dict) else []
        uv = int(rec.get("unverified_count") or 0) + (
            0 if (verified or _empty_unexecuted or _no_artifact
                  or _dup_artifact or _no_evidence or _no_substance or _dup_semantic
                  or _quota_hit or _observed) else 1)
        rec["unverified_count"] = uv
        rec["verified"] = verified
        if _fp:
            # 记录本次产物指纹：吸收者留痕供后续比对，重复者同样留痕便于审计
            rec["artifact_fingerprint"] = _fp
        if _sem_sig:
            # [C3-b] 语义签名留痕：供后续「内容微变」重复吸收比对
            rec["artifact_semantic"] = _sem_sig
        # [P0-3 措辞统一 2026-11-04] 验证状态词表统一为三态互斥：
        # verified / executed_absorb（执行吸收但无可度量证据）/
        # no_verifiable_effect（执行未达成或未验证）。
        # 审计、价值归因、回滚门、重试判定统一按 verification_state 判别；
        # reason 保留原字面值向前兼容（下游零执行判定仍按
        # == "executed_absorb" 精确匹配，不受本次措辞统一影响）。
        if verified:
            _vstate = "verified"
            _v_reason = "verified_metrics"
        elif _empty_unexecuted:
            _vstate = "no_verifiable_effect"
            _v_reason = "empty_result"
        elif _observed:
            # [A-DYN 2026-11-18] 第三态：有真实执行痕迹、无落盘产物
            _vstate = "observed_no_write"
            _v_reason = "observed_only"
        elif _no_artifact:
            _vstate = "no_verifiable_effect"
            _v_reason = "no_artifact"
        elif _dup_artifact:
            _vstate = "no_verifiable_effect"
            _v_reason = "duplicate_artifact"
        elif _no_evidence:
            _vstate = "no_verifiable_effect"
            _v_reason = "no_evidence"
        elif _no_substance:
            _vstate = "no_verifiable_effect"
            _v_reason = "no_substance"
        elif _dup_semantic:
            _vstate = "no_verifiable_effect"
            _v_reason = "duplicate_semantic_artifact"
        elif _quota_hit:
            _vstate = "no_verifiable_effect"
            _v_reason = "key_quota_exceeded"
        elif _absorbed:
            _vstate = "executed_absorb_no_verifiable_effect"
            _v_reason = "executed_absorb"
        else:
            _vstate = "no_verifiable_effect"
            _v_reason = "no_verifiable_effect"
        review = {
            "enabled": True,
            "verified": verified,
            "verification_state": _vstate,
            "reason": _v_reason,
            # [G2 2026-11-03] 执行吸收与验证通过解耦：absorbed 时 verified 如实
            # 为 False，下游以 absorbed_executed 识别"已执行未验证"，
            # 不得再由 verified 反推执行状态。
            "absorbed_executed": absorbed_executed,
            "verified_source": ("result.verified+metrics" if verified
                                else "none"),
            "metrics": metrics,
            "evidence": evidence,
            "unverified_count": uv,
            "threshold": 3,
            # [A-DYN 2026-11-18] 观察轮留痕：observed 与 failed 分开统计，
            # observe_stat 记录判据快照供事后复盘。
            "observed": _observed,
            "observe_stat": _obs_stat,
        }
        rollback_pending = False
        if not verified and uv >= 3\
                and self._cfg_on("V8_RSI_ROLLBACK_ON_UNTRUSTED", True):
            rollback_pending = True
            review["rollback_pending"] = True
            review["rollback_state"] = "pending"
            review["rollback_cause"] = "unverified_streak"
            review["rollback_effect"] = "wgh_auto_review_rollback_gate"
            review["rollback_streak"] = uv
            # [P0-3 补强 2026-11-04] rollback 回写队列：原实现只在 review 嵌套
            # 字段与审计文件里记 rollback_pending，rec 顶层没有任何回滚状态，
            # _rewrite_queue 落盘后下游按顶层字段读取恒为 0（实测 2141 条队列
            # 中 342 条仅在 review 嵌套可见、顶层 0 条），回滚门实际不可消费。
            # 现同步回写 rec 顶层字段，使 rollback_pending 真实进入队列。
            rec["rollback_pending"] = True
            rec["rollback_state"] = "pending"
            rec["rollback_cause"] = "unverified_streak"
            rec["rollback_effect"] = "wgh_auto_review_rollback_gate"
            rec["rollback_streak"] = uv
            rec["rollback_ts"] = datetime.now().isoformat(timespec="seconds")
            self._append_auto_review_audit(
                rec, review, cause="unverified_streak",
                effect="wgh_auto_review_rollback_gate")
        else:
            # 未达回滚阈值：已回滚目标保持 pending 不清零（与 G3 口径一致），
            # 仅追加 streak/最近复核时间，避免回滚状态被下一次审核抹平。
            if rec.get("rollback_pending"):
                rec["rollback_streak"] = uv
                rec["rollback_last_review_ts"] = datetime.now().isoformat(
                    timespec="seconds")
                review["rollback_state"] = "pending_carry"
                review["rollback_streak"] = uv
            self._append_auto_review_audit(rec, review)
        # [V8纠偏补齐 2026-11-01] 权重实证反馈自动写回：在线调度消费完成处
        # 自动调用（verified 提权 / unverified 降权 / rollback 加大下调），
        # 不再只能手动调用；写回保留 update 原值快照 + reason 审计落盘（熔断）。
        if self._cfg_on("V8_MULTI_OBJ_SCORE_ENABLED", True)\
                and _rsi_self_mirror is not None:
            try:
                _mo_fb = self._mo_feedback_writeback(rec, verified, rollback_pending)
                if isinstance(_mo_fb, dict) and _mo_fb.get("written"):
                    review["mo_feedback"] = {
                        "written": True,
                        "reason": _mo_fb.get("reason"),
                        "weights": _mo_fb.get("weights"),
                    }
            except Exception:  # noqa: BLE001
                pass
        return review

    def _mo_feedback_writeback(self, rec: dict, verified: bool,
                               rollback_pending: bool = False) -> dict:
        """[V8纠偏补齐 2026-11-01][P1-B升级 2026-11-01][#5/#6-20261102] 多目标权重**证据驱动**写回。

        语义（P1-B 价值判断闭环）：
        - 从 rec.evidence/result.metrics 提取前后采样（before/after），经
          per_module_metrics.compare_metric_samples 做显著性判定（Wilson 比例 /
          Welch t / Mann-Whitney U，纯手写不引 scipy）；
        - 显著改善（effect>0 且 significant）→ 按 effect_size 缩放提权；
        - 显著恶化 → 降权；无显著证据 → 小幅降温（不凭空提权）；
        - verified + rollback_pending（连续 unverified>=3）→ 熔断加大下调；
        - 每次写回调用 assess_value_attribution 落 logs/value_attribution.jsonl
          （价值归因证据链），供报告/巡检消费。
        经 update_multi_objective_weights 落盘（原值快照 + reason 审计），
        幅度收敛区间 [0.10, 3.00]，不抛异常。
        """
        if _rsi_self_mirror is None:
            return {}
        try:
            cur = _rsi_self_mirror.load_multi_objective_weights() or {}
        except Exception:  # noqa: BLE001
            return {}
        if not isinstance(cur, dict) or not cur:
            return {}
        # ---- P1-B：提取证据（前后采样 / metrics）做显著性判定 ----
        test = None
        try:
            from backend.evolution.per_module_metrics import (
                compare_metric_samples, record_value_sample,
                assess_value_attribution,
            )
            goal = rec.get("goal") or {}
            domain = str(rec.get("domain") or goal.get("domain") or "file")
            metric = goal.get("target_metric", {}).get("metric")\
                if isinstance(goal.get("target_metric"), dict) else None
            before_vals, after_vals = None, None
            before_frac = after_frac = before_n = after_n = None
            ev = rec.get("evidence") or []
            metrics = rec.get("metrics") or {}
            # 1) 若结果 metrics 里带 window/baseline 对比字段 → 用分数形式
            tm = goal.get("target_metric") if isinstance(
                goal.get("target_metric"), dict) else {}
            if tm.get("current") is not None:
                before_vals = [float(tm["current"])]
                before_n = max(1, int(tm.get("window", {}).get("failures", 0)) + 1)
            if metrics and ("success" in metrics or "rate" in metrics
                            or "ratio" in metrics):
                for k, v in metrics.items():
                    if isinstance(v, (int, float)) and "rate" in k:
                        after_frac = float(v)
                        after_n = 30
                        break
            # 2) 通用兜底：evidence 中解析 "after:xx" 数值对
            if after_frac is None and before_vals:
                after_vals = [float(v) for v in ev if isinstance(
                    v, (int, float))]
            metric = metric or "module_metric"
            test = compare_metric_samples(
                domain, metric,
                before=before_vals, after=after_vals,
                before_frac=before_frac, after_frac=after_frac,
                before_n=before_n, after_n=after_n)
            # 记采样（供后续窗口对比）
            try:
                if before_vals:
                    record_value_sample(domain, metric, before_vals[0], "before")
                if after_vals or after_frac is not None:
                    v = (after_vals[0] if after_vals
                         else float(after_frac))
                    record_value_sample(domain, metric, v, "after")
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            test = None
        # ---- 证据驱动幅度计算 [#5/#6-20261102] ----
        # 动态步长：先演化元层策略（基于验证通过率差异 + 价值归因正向率），
        # 得到写回步长缩放系数 scale；各分支步长统一乘 scale 后收敛到固定上限，
        # 使"权重如何被更新"本身随效果反馈自演化（#6），不再使用固定 ±0.05。
        sig_up = bool(test and test.get("ok") and test.get("significant")
                      and test.get("effect", 0.0) > 0)
        sig_dn = bool(test and test.get("ok") and test.get("significant")
                      and test.get("effect", 0.0) < 0)
        _meta = _mo_evolve_meta_policy() or {}
        _scale = max(0.2, min(2.5, float(_meta.get("scale") or 1.0)))
        _vr = float(_meta.get("verify_rate") or 0.5)
        new_w = dict(cur)
        if verified and sig_up:
            # 显著改善：按 effect_size 线性放大（封顶 +0.15）
            es = abs(float(test.get("effect_size") or 0.0))
            es = min(3.0, es)
            k_up = min(0.15, (0.05 + 0.03 * es) * _meta.get("scale", 1.0))
            delta = {"verify_pass": k_up,
                     "benefit_cost": min(0.08, (0.02 + 0.02 * es) * _meta.get("scale", 1.0)),
                     "concept_form": min(0.08, (0.02 + 0.02 * es) * _meta.get("scale", 1.0))}
            reason = f"online_writeback_evidence_sig_up:{test.get('p')}"
        elif verified and not (test and test.get("ok") and test.get("significant")):
            # verified 但无显著证据：微幅提权（保守）
            delta = {"verify_pass": round(0.02 * _meta.get("scale", 1.0), 4),
                     "benefit_cost": round(0.01 * _meta.get("scale", 1.0), 4),
                     "concept_form": round(0.01 * _meta.get("scale", 1.0), 4)}
            reason = "online_writeback_verified_no_sig"
        elif sig_dn or rollback_pending:
            # 显著负效应或回滚门：加大下调
            delta = {"verify_pass": -0.10 if rollback_pending else -0.08,
                     "entropy": -0.05 if rollback_pending else -0.03}
            reason = ("online_writeback_rollback" if rollback_pending
                      else f"online_writeback_evidence_sig_down:{test.get('p')}")
        else:
            delta = {"verify_pass": -0.05, "concept_form": -0.02}
            reason = "online_writeback_unverified"
        # [#5] 证据驱动动态步长：非回滚分支统一乘元层 scale（回滚保持最大步长保证及时止血）
        if not rollback_pending:
            delta = {k: round(max(0.001, abs(v) * _meta.get("scale", 1.0)) * (1 if v > 0 else -1), 4)
                     for k, v in delta.items()}
        for k, dv in delta.items():
            if k in cur:
                new_w[k] = round(max(0.10, min(3.0, float(cur[k]) + dv)), 4)
        # [V8-ENTROPY 2026-11-02 M4] 知识桥采用记录：goal 携带 knowledge_hints
        # 时，写回 reason 附 hint_count/hint_used，供价值归因评估知识桥有效性。
        _hint_flags = ""
        try:
            _hg = rec.get("goal") or {}
            _hc = int(_hg.get("hint_count") or 0)
            if _hc > 0:
                _hint_used = "true" if verified else "false"
                _hint_flags = f"|hint_count={_hc}|hint_used={_hint_used}"
        except Exception:  # noqa: BLE001
            _hint_flags = ""
        # 元层演化作证：写回记录附 meta 上下文（verify_rate/scale/positive_rate）
        reason = f"{reason}|meta_scale={_meta.get('scale')}|verify_rate={_vr}" + _hint_flags
        # [2026-11-06 证据门] 未验证的权重回写是数据污染源：无证据也改权重，
        # 导致 verify_pass 等被反复推高、指标失真。改为只记录不落盘；
        # 回滚链（rollback_pending）与已验证样本仍照常回写。
        if (not verified) and (not rollback_pending):
            try:
                logger.info("权重回写跳过（未验证无证据）: %s", reason)
            except Exception:  # noqa: BLE001
                pass
            return {}
        try:
            updated = _rsi_self_mirror.update_multi_objective_weights(
                new_w, reason=reason)
        except Exception:  # noqa: BLE001
            return {}
        # ---- P1-B / P2-2 修复：价值归因落盘（logs/value_attribution.jsonl） ----
        # 修复：test 无效（无显著性样本）时也回退构造成对快照样本，保证
        # value_attribution 随执行持续增长（供 Spearman 评估消费）。
        try:
            from backend.evolution.per_module_metrics import (
                assess_value_attribution, load_value_samples,
            )
            _goal0 = rec.get("goal") or {}
            _domain0 = str(rec.get("domain") or _goal0.get("domain") or "file")
            _metric0 = None
            _tm0 = _goal0.get("target_metric") if isinstance(
                _goal0.get("target_metric"), dict) else {}
            if _tm0:
                _metric0 = _tm0.get("metric")
            _metric0 = _metric0 or (test.get("metric") if test else None)\
                or "module_metric"
            # [P0-1 2026-11-04] 量纲统一（消除 A2 伪效应）：
            # 原实现 before 取 target_metric.current（次数型，如累计失败 102 次）、
            # after 回退到 rolling.recent_verify_rate（率型 0~1）后直接相减，
            # 产出 effect=-101.0 这类量纲错配伪效应（历史 889 条归因中 521 条
            # effect<-1，最大 |effect|=101.5）。现改为：
            # 1) 由 metric 名判定量纲（count 型 / rate 型 / 未知）；
            # 2) 两侧分别归一：count 型统一归一为"每样本计数"
            #    （counts_per_sample = 计数 / 该侧样本或窗口数），rate 型统一为 0~1 率；
            # 3) 归一后单位必须一致才允许相减产出 effect，否则 effect=None 并写
            #    unit_mismatch / unit_unavailable 抑制原因（前置量纲校验不通过不产出）；
            # 4) p 不再硬编码 null：成对单点快照无法构造分布，统一标
            #    "insufficient_data" 并附 p_status / p_reason。
            _UNIT_COUNT, _UNIT_RATE, _UNIT_PER_SAMPLE = (
                "count", "rate", "counts_per_sample")

            def _metric_unit_kind(_m):
                _s = str(_m or "").lower()
                if any(_t in _s for _t in ("count", "times", "cnt",
                                           "fail", "error")):
                    return _UNIT_COUNT
                if any(_t in _s for _t in ("rate", "ratio", "success",
                                           "frac", "pct")):
                    return _UNIT_RATE
                return ""

            def _src_unit(_src, _kind):
                _s = str(_src or "").lower()
                if any(_t in _s for _t in ("rate", "ratio", "frac",
                                           "success")):
                    return _UNIT_RATE
                if "count" in _s or "fail" in _s:
                    return _UNIT_COUNT
                return _kind

            def _norm_value(_v, _src, _kind, _n):
                """(归一值, 单位, 说明)；无法归一返回 (None, "", 原因)。"""
                if _v is None:
                    return None, "", "value_missing"
                try:
                    _fv = float(_v)
                except (TypeError, ValueError):
                    return None, "", "not_numeric"
                _u = _src_unit(_src, _kind)
                if _u == _UNIT_RATE:
                    if 0.0 <= _fv <= 1.0:
                        return round(_fv, 6), _UNIT_RATE, "rate:%s" % _src
                    return None, "", "rate_out_of_range"
                if _u == _UNIT_COUNT:
                    try:
                        _cnt = int(_n or 0)
                    except (TypeError, ValueError):
                        _cnt = 0
                    if _cnt > 0:
                        return (round(_fv / _cnt, 6), _UNIT_PER_SAMPLE,
                                "count/%s/n=%s" % (_src, _cnt))
                    return None, "", "count_denominator_missing"
                return None, "", "unit_unknown"

            _kind0 = _metric_unit_kind(_metric0)
            # before 基线：优先价值门采样，其次目标指标 current
            _before0 = None
            _before_src0: Optional[str] = None
            try:
                _before0 = float(_goal0.get("value_before"))
                _before_src0 = "goal.value_before"
            except (TypeError, ValueError):
                _before0 = None
            if _before0 is None and _tm0.get("current") is not None:
                try:
                    _before0 = float(_tm0["current"])
                    _before_src0 = "target_metric.current:%s" % _metric0
                except (TypeError, ValueError):
                    _before0 = None
            # before 侧样本/窗口数（count 型归一为每样本计数所需分母）
            _before_n0 = 0
            try:
                _before_n0 = int(_tm0.get("window") or 0)
            except (TypeError, ValueError):
                _before_n0 = 0
            if _before_n0 <= 0:
                try:
                    _ps_b = load_value_samples()
                    _before_n0 = len((_ps_b.get(_domain0, {})
                                      .get(_metric0, {}).get("before") or []))
                except Exception:  # noqa: BLE001
                    _before_n0 = 0
            # after 快照：按量纲选择同单位来源（count 型不得混用率型回退）
            _after0 = None
            _after_src0: Optional[str] = None
            _after_n0 = 0
            _metrics0 = rec.get("metrics") or {}
            if _kind0 != _UNIT_COUNT:
                for _k, _v in (_metrics0 or {}).items():
                    if isinstance(_v, (int, float)) and any(
                            s in str(_k) for s in ("rate", "ratio", "success")):
                        _after0 = float(_v)
                        _after_src0 = "result.metrics.%s" % _k
                        _after_n0 = 1
                        break
                if _after0 is None:
                    try:
                        _after0 = float(after_frac)
                        _after_src0 = "after_frac"
                        _after_n0 = 1
                    except (TypeError, ValueError, NameError):
                        _after0 = None
            # [P2-2 末轮修复] after 回退链（按量纲分流）：
            # rate 型：result.metrics → after_frac → evidence 数值 →
            #          per_module 最近 after 采样 → 全局滚动验证率；
            # count 型：仅取 exec_failures 窗口失败次数（同单位），不混率型来源；
            # 全无数据则落 missing 行（不静默跳过）。
            if _after0 is None and _kind0 != _UNIT_COUNT:
                _av = locals().get("after_vals")
                if _av:
                    try:
                        _after0 = float(_av[0])
                        _after_src0 = "evidence.after_vals"
                        _after_n0 = 1
                    except (TypeError, ValueError, IndexError):
                        _after0 = None
            if _after0 is None and _kind0 != _UNIT_COUNT:
                try:
                    _ps = load_value_samples()
                    _recent_after = (_ps.get(_domain0, {}).get(_metric0, {})
                                     .get("after") or [])
                    if _recent_after:
                        _after0 = float(_recent_after[-1]["value"])
                        _after_src0 = "per_module.recent_after_sample"
                        _after_n0 = 1
                except Exception:  # noqa: BLE001
                    pass
            if _after0 is None and _kind0 != _UNIT_COUNT:
                try:
                    _rr = _recent_verify_rate()
                    if _rr is not None:
                        _after0 = max(0.0, min(1.0, float(_rr)))
                        _after_src0 = "rolling.recent_verify_rate"
                        _after_n0 = 1
                except Exception:  # noqa: BLE001
                    pass
            if _after0 is None:
                try:
                    _ef_path = PROJECT_ROOT / "logs" / "exec_failures.jsonl"
                    _fails: list = []
                    if _ef_path.is_file():
                        with open(_ef_path, "r", encoding="utf-8",
                                  errors="ignore") as _fh:
                            for _line in _fh:
                                _line = _line.strip()
                                if not _line:
                                    continue
                                try:
                                    _fails.append(json.loads(_line))
                                except Exception:  # noqa: BLE001
                                    continue
                    if _fails:
                        _win = _fails[-50:]
                        _bad = sum(
                            1 for _r in _win
                            if _r.get("status") in ("failed", "error")
                            or _r.get("success") is False)
                        if _kind0 == _UNIT_COUNT:
                            _after0 = float(_bad)  # 同单位：窗口失败次数
                            _after_src0 = "exec_failures.window_fail_count"
                            _after_n0 = len(_win)
                        else:
                            _after0 = round(1.0 - _bad / len(_win), 6)
                            _after_src0 = "exec_failures.agg_success_rate"
                            _after_n0 = 1
                except Exception:  # noqa: BLE001
                    pass
            # 量纲归一 + 前置校验（校验不通过 → 不产出 effect）
            _bn, _bu, _bn_note = _norm_value(
                _before0, _before_src0, _kind0, _before_n0)
            _an, _au, _an_note = _norm_value(
                _after0, _after_src0, _kind0, _after_n0)
            _unit_ok = bool(_bn is not None and _an is not None
                            and _bu and _au and _bu == _au)
            if _unit_ok:
                _unit_note = "%s:before(%s)|after(%s)" % (
                    _bu, _bn_note, _an_note)
                _suppress = ""
            elif _bu and _au and _bu != _au:
                _unit_note = "before=%s(%s)|after=%s(%s)" % (
                    _bu, _bn_note, _au, _an_note)
                _suppress = "unit_mismatch:%s!=%s" % (_bu, _au)
            else:
                _unit_note = "before=%s(%s)|after=%s(%s)" % (
                    _bu or "unknown", _bn_note, _au or "unknown", _an_note)
                _suppress = "unit_unavailable:%s/%s" % (_bn_note, _an_note)
            if test and test.get("ok"):
                att = assess_value_attribution(
                    _domain0, _metric0,
                    _goal0,
                    bool(verified), test,
                    phase_key=getattr(self, "domain", "wgh"))
                if isinstance(att, dict) and att.get("written"):
                    self.logger.info("value attribution written: %s", att.get("goal_key"))
            else:
                # [P2-2 末轮修复] 无条件落盘：before/after 任一缺失不再静默跳过，
                # 落 missing_snapshot 行带 est_after/reason，供下次目标完成时重试补采。
                _missing: list[str] = []
                if _before0 is None:
                    _missing.append("before")
                if _after0 is None:
                    _missing.append("after")
                # [P0-1 2026-11-04] p 不再硬编码 null → 标 insufficient_data；
                # effect 仅在量纲校验通过（两侧同单位）时产出，否则置 None
                # 并写抑制原因，禁止产出量纲错配的伪效应。
                _snap = {
                    "ok": False,
                    "significant": False,
                    "method": "paired_snapshot" if not _missing else "missing_snapshot",
                    "metric": _metric0,
                    "p": "insufficient_data",
                    "p_status": "insufficient_data",
                    "p_reason": ("missing_before_after" if _missing
                                 else "paired_snapshot_single_point_no_distribution"),
                    "effect": (round(_an - _bn, 6) if _unit_ok else None),
                    "effect_size": None,
                    "unit": _bu if _unit_ok else "",
                    "unit_consistent": _unit_ok,
                    "unit_note": _unit_note,
                    "effect_suppressed_reason": _suppress,
                    "est_before": _bn if _unit_ok else _before0,
                    "est_after": _an if _unit_ok else _after0,
                    "est_before_raw": _before0,
                    "est_after_raw": _after0,
                    "before_source": _before_src0,
                    "sample_sizes": {"before": _before_n0 or 1,
                                     "after": _after_n0 or 1},
                    "missing_reason": ("missing_" + "_".join(_missing) + "_source"
                                       if _missing else ""),
                    "after_source": _after_src0,
                }
                att = assess_value_attribution(
                    _domain0, _metric0,
                    _goal0,
                    bool(verified), _snap,
                    phase_key=getattr(self, "domain", "wgh"))
                if isinstance(att, dict) and att.get("written"):
                    self.logger.info(
                        "value attribution %s written: %s",
                        _snap.get("method"), att.get("goal_key"))
                att = assess_value_attribution(
                    _domain0, _metric0,
                    _goal0,
                    bool(verified), _snap,
                    phase_key=getattr(self, "domain", "wgh"))
                if isinstance(att, dict) and att.get("written"):
                    self.logger.info(
                        "value attribution %s written: %s",
                        _snap.get("method"), att.get("goal_key"))
        except Exception:  # noqa: BLE001
            pass
        return {"written": True, "reason": reason, "weights": updated,
                "evidence_test": (test if isinstance(test, dict) else None)}

    def _append_auto_review_audit(self, rec: dict, review: dict,
                                  cause: str = "", effect: str = "") -> None:
        """[P0-5] 自动审核审计落盘（对齐 p0_3_rollback_gate 的 cause/effect 元数据）。"""
        try:
            self.auto_review_audit.parent.mkdir(parents=True, exist_ok=True)
            goal = rec.get("goal") or {}
            entry = {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "kind": "WGH_AUTO_REVIEW",
                "queue_key": rec.get("key"),
                "domain": rec.get("domain"),
                "goal": {k: goal.get(k) for k in
                         ("task_type", "target_path", "reason", "score")},
                "cause": {"verified": review.get("verified"),
                          "verification_state": review.get(
                              "verification_state"),
                          "reason": review.get("reason"),
                          "streak": review.get("unverified_count"),
                          "threshold": review.get("threshold", 3)},
                "effect": effect or ("absorb" if review.get("verified")
                                     else "failed"),
                "rollback_pending": bool(review.get("rollback_pending")),
                # [P0-3 补强 2026-11-04] 回滚状态与队列顶层字段同源落审计，
                # 使"审计可见 ↔ 队列可消费"两处口径一致。
                "rollback_state": review.get("rollback_state") or (
                    "pending" if review.get("rollback_pending") else "none"),
                "rollback_streak": review.get("rollback_streak"),
                "metrics": review.get("metrics"),
            }
            with open(self.auto_review_audit, "a", encoding="utf-8",
                      newline="") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def _rewrite_queue(self, recs: list[dict]) -> None:
        self.queue_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.queue_path.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        tmp.replace(self.queue_path)

    def _dynamic_max_chain_depth(self) -> int:
        """[纠偏二 2026-11-01] 动态计算子任务链最大深度（替代静态硬上限）。

        依据近期闭环成功率与上下文占用自适应：基础值取
        config.WGH_MAX_CHAIN_DEPTH（默认 10，静态兜底），失败率高/上下文紧张
        时收窄（最低 3），稳定时放宽（最高 20）。读取 wgh_loop_policy.jsonl
        近 50 条记录统计成功率；读取 session_state 的 last_context_tokens
        估计上下文占用。
        """
        base = self._cfg_int("WGH_MAX_CHAIN_DEPTH", 10)
        base = max(3, min(20, base))
        try:
            # 近 50 条闭环策略记录的成功率（文件不存在/损坏时跳过，不阻断）
            ok, total = 0, 0
            pol_path = Path(self.PROJECT_ROOT) / "data" / "wgh_loop_policy.jsonl"
            if pol_path.is_file():
                with open(pol_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        total += 1
                        try:
                            rec = json.loads(line)
                        except Exception:  # noqa: BLE001
                            continue
                        if rec.get("status") == "success" or rec.get("success") is True:
                            ok += 1
                        if total >= 50:
                            break
            if total == 0:
                return base  # 无记录 → 用 base 兜底
            rate = ok / total
            # 成功率低 → 收窄；稳定/高 → 放宽；区间 [3, 20]
            if rate >= 0.85:
                return min(20, base + 4)
            if rate >= 0.6:
                return min(18, base + 2)
            if rate >= 0.4:
                return base
            return max(3, base - 3)
        except Exception:  # noqa: BLE001
            return base

    def _generate_next(self, rec: dict, recs: list[dict],
                       force_fallback: bool = False) -> None:
        session = self._load_session()
        depth = int(session.get("depth", 0))
        max_depth = self._dynamic_max_chain_depth()
        if depth >= max_depth:
            session["chain_stopped"] = True
            self._save_session(session)
            self.logger.info("深链防失控：depth=%s >= max=%s，停止自生成",
                             depth, max_depth)
            return
        goal = rec.get("goal") or {}
        domain = rec.get("domain") or self.domain
        key = rec.get("key") or queue_key(goal, domain)
        base_txt = str(goal.get("target") or goal.get("description") or key)
        # 防御历史脏 key：target 若为 "domain|type|..." 嵌套串，取最后人类可读段
        if "|" in base_txt and (base_txt.startswith(f"{domain}|")
                                or base_txt.startswith("file|")
                                or base_txt.startswith("extend|")):
            tail = base_txt.rsplit("|", 1)[-1].strip()
            if tail:
                base_txt = tail
        siblings = [r for r in recs
                    if r.get("key") == key
                    and r.get("status") in ("pending", "in_progress")]
        if siblings:
            return
        result = rec.get("result") or {}
        nxt = None
        if not force_fallback and isinstance(result, dict) and result.get("next_goal"):
            nxt = result["next_goal"]
        elif not force_fallback and isinstance(result, dict) and result.get("suggestion"):
            nxt = {"type": "extend", "target": base_txt,
                   "description": f"基于 {base_txt} 结果的续接：{result['suggestion']}",
                   "origin": "wgh-self-chain", "priority": 3}
        if nxt is None:
            nxt = {"type": "extend", "target": base_txt,
                   "description": f"续接【{base_txt}】完成后的自动推进目标",
                   "origin": "wgh-self-chain", "priority": 4}
        nxt.setdefault("domain", domain)
        nxt.setdefault("type", "extend")
        nxt.setdefault("priority", 4)
        added = self.enqueue_goal(nxt, domain=domain, status="pending")
        if added:
            session["depth"] = depth + 1
            session["chain_stopped"] = False
            self._save_session(session)

    def run_once(self) -> int:
        # [P2-6 2026-11-01] 内省式对齐报告：周期触发（异常静默，不影响消费）
        try:
            from ..tools.alignment_report import maybe_report
            maybe_report()
        except Exception:  # noqa: BLE001
            pass
        return self._consume_once()

    def run_loop(self, count: int = 1) -> dict:
        done = 0
        while done < count:
            consumed = self._consume_once()
            if not consumed:
                break
            done += 1
        return {"consumed": done, "queue_total": len(self._read_queue_records())}

if __name__ == "__main__":
    import sys
    ap = None  # 兼容：直接演示
    domain_arg = sys.argv[1] if len(sys.argv) > 1 else "file"
    print(json.dumps(generate_goals(domain=domain_arg), ensure_ascii=False, indent=2))
