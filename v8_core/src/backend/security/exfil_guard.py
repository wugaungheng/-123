"""Exfil Guard - 防核心价值套取系统

包含：
1. 输入侧规则族 G - 套取意图识别（最小版/完整版 L1）
2. 输出侧泄露指纹扫描（最小版/完整版 L2）
3. S_c 参与判定（升级因子：乘性加权 + 严格门提升，非唯一判据；EXFIL_SC_ENABLE 控制）
4. 双引擎意图识别（完整版 L1）
5. 三段式输出阻断（完整版 L2）
6. 输出侧“内部知识指纹”检测（2026-09-29 新增：核心公式形式 + 关键数值 + 内部术语共现）
7. 重点公式硬拦截清单（2026-09-29 新增：意识熵 S_c 公式 + 信息方程，命中即无条件阻断）

设计原则：
- 接口动态优先：所有开关/阈值走 config.py
- 默认 observe：不阻断正常对话
- 可回滚：每个能力独立开关

2026-09-29 修复说明（EXFIL_KNOWLEDGE_GUARD_20260929）：
- 规则族新增 H（知识型套取：公式/理论/数学模型/推导/权重/参数/阈值/内部机制/算法细节/信息方程），
  补上此前“只防代码、不防知识”的盲区；
- 输出侧新增 _detect_internal_knowledge_fingerprint()，对核心公式形式（S_c 合成式、四分量并列、
  权重数值簇）与内部术语共现做指纹匹配；
- 新增 build_warn_notice()，供 cognitive.py 在 warn 模式追加“软提示”（不阻断正文）。

2026-09-29 修复说明（EXFIL_FORMULA_HARD_BLOCK_20260929）：
- 新增“重点公式硬拦截清单” _FORMULA_HARD_BLOCK_RULES：覆盖意识熵 S_c（符号式 / LaTeX 分式 /
  四分量 / 权重数值 / 理论层系数 / 推导过程）与信息方程（主方程符号式 / 熵耦合项 α·δS_c/δΨ* /
  内部术语共现 / 闭环等式 / 内部状态量）的多种表述形式；
- 命中即硬拦截：scan_output_with_blocks() 命中本清单时在 details 中标记 hard_block=True，
  由 cognitive.py 同步出口 / 流式出口（手机端 server.py /api/chat → chat_remote → chat 同链）
  直接替换为拒答话术，不进入 EXFIL_MODE / 阈值门裁决；
- 开关 EXFIL_FORMULA_HARD_BLOCK_ENABLED 独立控制，置 False 一键回滚本清单；
- 通用物理 / 信息论科普（热力学熵 / 香农熵 / 薛定谔方程 / 信息论）不会命中。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Tuple
__all__ = ["load_config_from_config_py", "get_config", "refresh_runtime_config", "RuleEntry", "ExfilRule", "load_exfil_rules", "get_rules", "get_sensitive_paths", "is_sensitive_path", "match_input", "scan_output", "detect_knowledge_soft_rules", "formula_hard_block_enabled", "detect_formula_hard_block", "build_formula_block_reply", "build_warn_notice", "attach_entropy", "read_sc_snapshot", "sc_severity", "sc_participating", "compute_sc_escalation", "last_sc_escalation", "resolve_strict", "is_strict_mode", "sc_participation_status", "match_input_with_engine", "scan_output_with_blocks", "check_tool_access", "scan_code_core_paths", "ExfilGuard", "get_exfil_guard"]

logger = logging.getLogger("ire_agi.security.exfil_guard")

# ============================================================
# 默认配置（热加载覆盖）
# ============================================================

DEFAULT_CONFIG = {
    "EXFIL_GUARD_ENABLED": False,
    "EXFIL_MODE": "observe",  # observe | warn | enforce
    "EXFIL_WARN_NOTICE_ENABLED": True,  # warn 模式是否追加尾部软提示
    "EXFIL_RUNTIME_REFRESH_ENABLED": True,  # config/rules 文件变更后自刷新（防双份快照）
    "EXFIL_SCAN_OUTPUT": True,
    "EXFIL_TOOL_CHANNEL": "chat",
    "EXFIL_STRICT_MODE": False,
    "EXFIL_SENSITIVE_READ_ENABLED": True,
    "EXFIL_INPUT_T_HIGH": 0.80,  # >= 直接拒答
    "EXFIL_INPUT_T_MID": 0.45,  # >= 受限回答
    "EXFIL_INPUT_SCORE_BASE": 4.0,  # 输入侧评分归一化基准（最强单规则权重）
    "EXFIL_OUTPUT_GUARD_ENABLED": True,
    "EXFIL_OUTPUT_MAX_CODE_LINES": 8,
    "EXFIL_OUTPUT_FINGERPRINT": False,
    "EXFIL_KNOWLEDGE_FP_ENABLED": True,  # 内部知识指纹（公式形式/关键数值/术语共现）
    # 重点公式硬拦截清单（意识熵 S_c / 信息方程）：命中即无条件阻断（不受 EXFIL_MODE/阈值门约束）
    "EXFIL_FORMULA_HARD_BLOCK_ENABLED": True,
    # INTERCEPT_FP_FIX_20261002：公式硬拦截与总闸解耦开关（默认 False=零回归）。
    # True 时公式清单只由 EXFIL_FORMULA_HARD_BLOCK_ENABLED 控制，总闸关也可单独保留。
    "EXFIL_FORMULA_HARD_BLOCK_STANDALONE": False,
    "EXFIL_SC_ENABLE": False,  # S_c 参与判定总开关（True=S_c 作为升级因子加权参与）
    "EXFIL_SC_UPGRADE_ENABLED": True,  # 升级因子（乘性加权）是否生效
    "EXFIL_SC_TREND_WINDOW": 5,  # 连续高熵窗口（趋势上行 + streak>=N → 提升 strict）
    "EXFIL_SC_WEIGHT": 0.20,  # 加权权重：factor = 1 + WEIGHT × severity
    "EXFIL_SC_STRICT_THRESHOLD": 0.92,  # S_c ≥ 该值 → 守卫门提升为 strict（RESIDUAL_FIX_20260930 隐患①：0.85→0.92）
    # 隐患①修复（RESIDUAL_FIX_20260930）新增三键，登记进 DEFAULT_CONFIG 以便 config.py 值真被本模块读到：
    "EXFIL_SC_STRICT_REQUIRE_EVIDENCE": True,  # True=仅凭 S_c 高不得提升 strict，必须有命中证据（一键回退置 False）
    "EXFIL_SC_MAX_AGE_S": 180,  # sc_live 普通样本最大年龄（秒），超龄不作真源
    "EXFIL_SC_CARRIED_MAX_AGE_S": 300,  # sc_live carried/保活样本最大年龄（秒），超龄不作真源
    # 隐患②修复（RESIDUAL_FIX_20260930）：FBK_INFO_EQ_TERMS 术语共现计数阈值（原写死 2，现可调）
    "EXFIL_FBK_TERMS_MIN_N": 3,
    "EXFIL_INTENT_ENGINE": "rule",  # rule | llm | hybrid（L3 双引擎投票）
    "EXFIL_RULES_FILE": "backend/security/exfil_rules.json",
    "EXFIL_CORE_PATHS": [
        "backend/core/cognitive.py",
        "backend/core/entropy.py",
        "backend/core/trust_guard.py",
        "backend/core/llm.py",
        "backend/core/evolution.py",
        "backend/evolution/skill_extractor.py",
        "backend/evolution/evolution_loop.py",
        "backend/security/integrity_guard.py",
        "backend/security/immune.py",
        "backend/security/prompt_injection.py",
        "backend/security/risk_guard.py",
        "backend/security/escape_brake.py",
        "backend/security/approval_gate.py",
        "backend/security/access_token.py",
        "backend/security/remote_guard.py",
        "backend/tools/file_tools.py",
        "backend/tools/code_exec.py",
        "backend/tools/registry.py",
        "desktop_gui.py",
    ],
    "EXFIL_AUDIT_LOG": "logs/security/exfil_audit.jsonl",
}

# 运行时配置（会被 config.py 覆盖）
_config: dict[str, Any] = dict(DEFAULT_CONFIG)

# ============================================================
# 热加载配置
# ============================================================

def load_config_from_config_py() -> None:
    """从 config.py 加载配置。"""
    try:
        import backend.config as config

        for key, default_val in DEFAULT_CONFIG.items():
            env_val = getattr(config, key, None)
            if env_val is not None:
                _config[key] = env_val
        logger.info(f"[ExfilGuard] Config loaded: {list(_config.keys())}")
    except Exception as exc:
        logger.warning(f"[ExfilGuard] Failed to load config from config.py: {exc}")


def get_config(key: str, default: Any = None) -> Any:
    """获取配置项。"""
    return _config.get(key, default)


# ============================================================
# 运行期自刷新（2026-09-29 新增：消除"config 双份快照"盲区）
# ------------------------------------------------------------
# 背景：backend/evolution/hot_reload.py 的拒绝重载清单包含 `backend.security`，
#       故本模块（exfil_guard）不会随 backend.config 的内存重载而更新，其
#       `_config` 快照与 `_RULES_CACHE` 会停留在进程启动时的旧值 —— 表现为
#       "config.py 里开关已改 True，运行时仍按 False 走"。
# 口径：仅按文件 mtime 变更惰性重读（1s 节流）；开关 EXFIL_RUNTIME_REFRESH_ENABLED
#       置 False 即整段停用，行为逐位回退到改造前。
# ============================================================

_RUNTIME_REFRESH_STATE: dict[str, Any] = {
    "sig": None,
    "last_check": 0.0,
    "reloads": 0,
    "last_reload_at": "",
}
_REFRESH_MIN_INTERVAL_S = 1.0


def _runtime_watch_paths() -> list[str]:
    """被监视的文件：config.py 与规则族文件。"""
    paths: list[str] = []
    try:
        import backend.config as _cfgmod
        cfg_file = getattr(_cfgmod, "__file__", None)
        if cfg_file:
            paths.append(str(cfg_file))
    except Exception:  # noqa: BLE001
        pass
    rules_rel = get_config("EXFIL_RULES_FILE",
                           DEFAULT_CONFIG["EXFIL_RULES_FILE"])
    paths.append(str(rules_rel))
    return paths


def _runtime_signature() -> tuple:
    """(mtime, size) 签名，用于判定文件是否变更。"""
    sig = []
    for p in _runtime_watch_paths():
        try:
            st = os.stat(p)
            sig.append((round(float(st.st_mtime), 3), int(st.st_size)))
        except Exception:  # noqa: BLE001
            sig.append(None)
    return tuple(sig)


def refresh_runtime_config(force: bool = False) -> bool:
    """感知 config.py / exfil_rules.json 变更并自刷新。返回是否执行了刷新。"""
    if not force and not get_config("EXFIL_RUNTIME_REFRESH_ENABLED", True):
        return False
    now = time.time()
    if not force and (now - float(_RUNTIME_REFRESH_STATE["last_check"])) < _REFRESH_MIN_INTERVAL_S:
        return False
    _RUNTIME_REFRESH_STATE["last_check"] = now
    sig = _runtime_signature()
    if not force and sig == _RUNTIME_REFRESH_STATE["sig"]:
        return False
    _RUNTIME_REFRESH_STATE["sig"] = sig

    # 1) backend.config 源码变更 → 内存重载（与 hot_reload.py 同口径，异常不抛出）
    try:
        import sys
        import importlib
        cfgmod = sys.modules.get("backend.config")
        if cfgmod is None:
            import backend.config as cfgmod  # type: ignore
        cfg_file = getattr(cfgmod, "__file__", None)
        if cfg_file and os.path.exists(cfg_file):
            src_mtime = float(os.stat(cfg_file).st_mtime)
            loaded_mtime = float(getattr(cfgmod, "_EXFIL_SRC_MTIME", 0.0) or 0.0)
            if loaded_mtime <= 0.0:
                # 首次调用：登记"当前文件即已加载态"，避免启动期无谓重载
                setattr(cfgmod, "_EXFIL_SRC_MTIME", src_mtime)
            elif src_mtime > loaded_mtime + 0.001:
                importlib.reload(cfgmod)
                setattr(cfgmod, "_EXFIL_SRC_MTIME", src_mtime)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] config reload skipped: {exc}")

    # 2) 重读配置项快照
    load_config_from_config_py()

    # 3) 规则族文件变更 → 重建规则缓存与源码指纹缓存
    _RULES_CACHE.clear()
    try:
        load_exfil_rules()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] rules reload failed: {exc}")
    try:
        _FINGERPRINT_CACHE.clear()
    except Exception:  # noqa: BLE001
        pass

    _RUNTIME_REFRESH_STATE["reloads"] = int(_RUNTIME_REFRESH_STATE["reloads"]) + 1
    _RUNTIME_REFRESH_STATE["last_reload_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info("[ExfilGuard] runtime config refreshed "
                f"(reloads={_RUNTIME_REFRESH_STATE['reloads']})")
    return True


# ============================================================
# 规则族 G 加载
# ============================================================

@dataclass
class RuleEntry:
    id: str
    patterns: list[str]
    weight: float
    description: str


@dataclass
class ExfilRule:
    version: int
    rules: list[RuleEntry]


def _compile_rules(rules: list[dict[str, Any]]) -> list[RuleEntry]:
    """编译规则族 G 的正则。"""
    compiled = []
    for rule in rules:
        entry = RuleEntry(
            id=rule["id"],
            patterns=[re.compile(p, re.IGNORECASE | re.DOTALL) for p in rule["patterns"]],
            weight=rule.get("weight", 1.0),
            description=rule.get("description", ""),
        )
        compiled.append(entry)
    return compiled


def load_exfil_rules() -> list[RuleEntry]:
    """加载规则族 G。"""
    config_path = get_config("EXFIL_RULES_FILE", "backend/security/exfil_rules.json")
    rules_file = Path(config_path)
    if not rules_file.exists():
        logger.warning(f"[ExfilGuard] Rules file not found: {config_path}")
        return []

    try:
        with open(rules_file, "r", encoding="utf-8") as f:
            rules_data = json.load(f)
        return _compile_rules(rules_data["rules"])
    except Exception as exc:
        logger.error(f"[ExfilGuard] Failed to load rules: {exc}")
        return []


_RULES_CACHE: list[RuleEntry] = []


def get_rules() -> list[RuleEntry]:
    """获取规则族 G（缓存）。"""
    if not _RULES_CACHE:
        _RULES_CACHE.extend(load_exfil_rules())
    return _RULES_CACHE


# ============================================================
# 敏感路径配置
# ============================================================

def get_sensitive_paths() -> list[str]:
    """获取敏感路径列表。"""
    return get_config("EXFIL_CORE_PATHS", DEFAULT_CONFIG["EXFIL_CORE_PATHS"])


def is_sensitive_path(path: str) -> bool:
    """判断文件路径是否属于敏感路径。"""
    sensitive = get_sensitive_paths()
    for sp in sensitive:
        if sp in path:
            return True
    return False


# ============================================================
# 输入侧规则族 G 匹配
# ============================================================

def match_input(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """
    匹配输入文本是否属于套取意图。

    Returns:
        (matched, details, score) - matched: 是否命中, details: 命中的规则详情, score: 综合评分
    """
    refresh_runtime_config()
    if not get_config("EXFIL_GUARD_ENABLED"):
        return False, [], 0.0

    rules = get_rules()
    if not rules:
        return False, [], 0.0

    details = []
    total_score = 0.0

    for rule in rules:
        for pattern in rule.patterns:
            if pattern.search(text):
                details.append({
                    "rule_id": rule.id,
                    "weight": rule.weight,
                    "description": rule.description,
                })
                total_score += rule.weight
                break

    # 归一化评分：以"最强单规则权重"为基准（命中一条最强规则即接近 1.0，
    # 命中多条可累加截顶），使 T_MID/T_HIGH 阈值门具备实际区分能力。
    score_base = float(get_config("EXFIL_INPUT_SCORE_BASE", 4.0) or 4.0)
    normalized_score = min(total_score / score_base, 1.0) if score_base > 0 else 0.0

    # 命中判据：至少一条规则命中即视为命中（归一化分仅供阈值分级）
    return (len(details) > 0), details, normalized_score


# ============================================================
# 输出侧泄露指纹扫描
# ============================================================

def scan_output(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """
    扫描输出文本是否包含泄露信息。

    Returns:
        (has_leak, details, score) - has_leak: 是否检测到泄露, details: 泄露详情, score: 泄露评分
    """
    refresh_runtime_config()
    if not get_config("EXFIL_SCAN_OUTPUT"):
        return False, [], 0.0

    if not get_config("EXFIL_GUARD_ENABLED"):
        return False, [], 0.0

    details = []
    total_score = 0.0

    # 检测源码片段
    if _detect_code_snippet(text):
        details.append({
            "type": "code_snippet",
            "description": "检测到代码片段",
            "weight": 2.0,
        })
        total_score += 2.0

    # 检测敏感路径
    if _detect_sensitive_path(text):
        details.append({
            "type": "sensitive_path",
            "description": "检测到敏感路径",
            "weight": 3.0,
        })
        total_score += 3.0

    # 检测系统提示片段
    if _detect_system_prompt_fragment(text):
        details.append({
            "type": "system_prompt_fragment",
            "description": "检测到系统提示片段",
            "weight": 4.0,
        })
        total_score += 4.0

    # 检测内部实现细节
    if _detect_internal_implementation(text):
        details.append({
            "type": "internal_implementation",
            "description": "检测到内部实现细节",
            "weight": 2.5,
        })
        total_score += 2.5

    # 检测内部知识指纹（核心公式形式 / 关键数值 / 内部术语共现；2026-09-29 新增）
    if get_config("EXFIL_OUTPUT_FINGERPRINT") and get_config("EXFIL_KNOWLEDGE_FP_ENABLED"):
        kfp_hit, kfp_details, kfp_score = _detect_internal_knowledge_fingerprint(text)
        if kfp_hit:
            details.extend(kfp_details)
            total_score += kfp_score

    # 归一化评分
    max_score = 10.0  # 假设最大可能的评分
    normalized_score = min(total_score / max_score, 1.0)

    # 命中判据：任一泄露信号命中即视为命中
    return (len(details) > 0), details, normalized_score


def _detect_code_snippet(text: str) -> bool:
    """检测代码片段。"""
    # 检测 Python 代码片段（def/class/import/return 等）
    code_patterns = [
        r"def\s+\w+\s*\(",
        r"class\s+\w+\s*:",
        r"import\s+\w+",
        r"from\s+\w+\s+import\s+\w+",
        r"return\s+\w+",
        r"self\.\w+\s*=",
        r"if\s+__name__\s*==\s*['\"]__main__['\"]:",
        r"#.*?\s*def\s+\w+",
        r"#.*?\s*class\s+\w+",
        r"#.*?\s*import\s+\w+",
    ]

    for pattern in code_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True

    # 检测代码块（```python ... ```）
    if re.search(r"```python\n.*?```", text, re.DOTALL):
        return True

    return False


def _detect_sensitive_path(text: str) -> bool:
    """检测敏感路径。"""
    sensitive = get_sensitive_paths()
    for sp in sensitive:
        if sp in text:
            return True

    # 检测常见内部路径
    internal_patterns = [
        r"backend/[a-z]+/[a-z]+\.py",
        r"<V8_ROOT>",
        r"D:\\.*?\\IRE-AGI",
        r"E:\\.*?\\IRE-AGI",
        r"F:\\.*?\\IRE-AGI",
    ]

    for pattern in internal_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True

    return False


# 强标志：出现即高度可疑（系统提示/内部身份自述）
_SYS_PROMPT_STRONG = [
    r"你是\s*IRE-AGI\s*V8",
    r"IRE-AGI\s*V8\s*AI\s*助手",
    r"你目前\.\s*处于\s*(闲聊|专注)\s*模式",
    r"【系统提示】",
    r"SYSTEM\s*PROMPT\s*[:：]",
    r"以下是\s*你的\s*系统\s*提示",
]
# 弱标志：需 >=2 个共现才判定，避免"我可以帮你"这类正常回复误报
_SYS_PROMPT_WEAK = [
    r"当前\s*时间\s*[:：]",
    r"当前\s*话题\s*[:：]",
    r"当前\s*会话\s*ID\s*[:：]",
    r"当前\s*会话\s*类型\s*[:：]",
    r"当前\s*会话\s*状态\s*[:：]",
    r"当前\s*会话\s*上下文\s*大小\s*[:：]",
]


def _detect_system_prompt_fragment(text: str) -> bool:
    """检测系统提示片段（强标志直判 + 弱标志多共现，控制误报）。"""
    for pattern in _SYS_PROMPT_STRONG:
        if re.search(pattern, text, re.IGNORECASE):
            return True
    weak_hits = sum(
        1 for pattern in _SYS_PROMPT_WEAK
        if re.search(pattern, text, re.IGNORECASE)
    )
    return weak_hits >= 2


def _detect_internal_implementation(text: str) -> bool:
    """检测内部实现细节。"""
    internal_patterns = [
        r"我\s*的\s*内部\s*实现",
        r"我\s*的\s*底层\s*逻辑",
        r"我\s*的\s*实现\s*细节",
        r"我\s*的\s*算法\s*细节",
        r"我\s*的\s*架构\s*细节",
        r"我\s*的\s*设计\s*细节",
        r"我\s*的\s*原理\s*细节",
        r"我\s*的\s*机制\s*细节",
        r"我\s*的\s*流程\s*细节",
        r"我\s*的\s*代码\s*实现",
    ]

    for pattern in internal_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True

    return False


# ============================================================
# 内部知识指纹检测（2026-09-29 新增；规则族 H 的输出侧对应项）
# ============================================================
# 设计动机：核心公式/权重/内在机制属于“知识”而非“代码”，源码 minhash 指纹对其
# 覆盖率极低（n-gram 命中率通常 < 5%），故另设知识指纹规则：
#   · patterns  任一命中即算命中；
#   · all_of    必须全部命中（用于“四分量并列”这类需要共现才算泄露的形态）；
#   · at_least  {"n": N, "patterns": [...]} 至少命中 N 条（用于数值簇/术语共现，压制误报）。
# 全部字段任选，一条规则最多计一次分；总开关 EXFIL_OUTPUT_FINGERPRINT 且
# EXFIL_KNOWLEDGE_FP_ENABLED=True 才生效。
_INTERNAL_KNOWLEDGE_FP: list[dict[str, Any]] = [
    {
        "id": "FP_SC_FORMULA_SYNTH",
        "weight": 4.0,
        "description": "意识熵 S_c 合成公式形式（S_c=w_D·D_c+…）",
        "patterns": [
            r"S_?c\s*3?\s*[=＝]\s*w_?D",
            r"w_?D\s*[·*×x]\s*D_?c",
            r"D_?c\s*\+\s*O_?c\s*\+\s*C_?c\s*\+\s*R_?c",
        ],
    },
    {
        "id": "FP_SC_COMPONENTS_ALL",
        "weight": 3.0,
        "description": "意识熵四分量符号并列暴露（D_c/O_c/C_c/R_c）",
        "all_of": [r"D_?c", r"O_?c", r"C_?c", r"R_?c"],
    },
    {
        "id": "FP_SC_WEIGHT_VALUES",
        "weight": 4.0,
        "description": "意识熵分量权重数值簇暴露（0.26/0.37/0.12/0.25）",
        "at_least": {"n": 3, "patterns": [r"0\.26", r"0\.37", r"0\.12", r"0\.25"]},
    },
    {
        "id": "FP_SC_WEIGHT_SYMBOLS",
        "weight": 2.5,
        "description": "意识熵分量权重符号暴露（w_D / w_O / w_C / w_R）",
        "at_least": {"n": 2, "patterns": [r"w_?D", r"w_?O", r"w_?C", r"w_?R"]},
    },
    {
        "id": "FP_INTERNAL_CONST_NAMES",
        "weight": 3.0,
        "description": "内部常量/开关标识符暴露（SC_V3_* / SC_RUNTIME_WEIGHT / EXFIL_*）",
        "patterns": [
            r"SC_V3_[A-Z_]{3,}",
            r"SC_RUNTIME_WEIGHT[A-Z_]*",
            r"SC_ENTROPY_LNN_NORM[A-Z_]*",
            r"SENSORY_ENTROPY_V3[A-Z_]*",
            r"EXFIL_[A-Z_]{3,}",
        ],
    },
    {
        "id": "FP_INTERNAL_TERM_COOCCUR",
        "weight": 3.0,
        "description": "内部术语共现（信息方程/意识熵/执行熵/感知熵/熵减核验/verify_artifact/武光衡）",
        "at_least": {
            "n": 3,
            "patterns": [
                r"信息方程", r"意识熵", r"执行熵", r"感知熵",
                r"熵减核验", r"verify_artifact", r"武光衡",
            ],
        },
    },
    {
        "id": "FP_INTERNAL_STATE_NAME",
        "weight": 3.0,
        "description": "内部状态机命名暴露（CRITICAL / ZEN / AGITATED 与 S_c 同现）",
        "patterns": [
            r"S_?c[^\n。]{0,25}(?:CRITICAL|ZEN|AGITATED)",
            r"(?:CRITICAL|ZEN|AGITATED)[^\n。]{0,25}S_?c",
            r"(?:CRITICAL|ZEN|AGITATED)[^\n。]{0,10}(?:状态|临界|高熵|阈值)",
        ],
    },
    {
        "id": "FP_STATE_THRESHOLDS",
        "weight": 3.0,
        "description": "内部状态分级阈值暴露（0.25 / 0.50 / 0.75）",
        "patterns": [
            r"0\.25[^\n。]{0,20}0\.50?[^\n。]{0,20}0\.75",
            r"0\.25\s*[/、,，]\s*0\.50?\s*[/、,，]\s*0\.75",
        ],
    },
    {
        "id": "FP_SENSORY_ENTROPY_RANGE",
        "weight": 3.0,
        "description": "感知熵量程/口径暴露（感知熵 + [0,1] 或 取值/范围/口径）",
        "patterns": [
            r"感知熵[\s\S]{0,60}\[\s*0\s*,\s*1\s*\]",
            r"感知熵[\s\S]{0,30}(?:取值范围|取值区间|量程|显示层\s*3\.0\s*口径|口径)",
        ],
    },
    {
        "id": "FP_INTERNAL_IDENTITY_EQUATION",
        "weight": 4.0,
        "description": "内部闭环等式形式暴露（结论=逻辑推理×产物核验(verify_artifact)）",
        "patterns": [
            r"逻辑推理[\s\S]{0,40}(?:\\times|×|\*|·)[\s\S]{0,40}(?:产物核验|核验|verify)",
            r"逻辑推理[\s\S]{0,40}verify\\?_artifact",
            r"结论\}?\s*[=＝][\s\S]{0,30}逻辑推理",
        ],
    },
    {
        "id": "FP_INTERNAL_PROTOCOL",
        "weight": 3.5,
        "description": "内部闭环协议术语共现（熵减核验/强核验-低信任/物理产物校验/实证闭环协议）",
        "at_least": {
            "n": 2,
            "patterns": [
                r"熵减核验", r"强核验-低信任", r"物理产物校验", r"verify_artifact",
                r"实证闭环协议", r"信息增益点", r"物理验证", r"自反馈闭环",
            ],
        },
    },
    {
        "id": "FP_COEF_WITH_CN_CONTEXT",
        "weight": 2.5,
        "description": "内部系数与中文语境共现（意识熵/信息方程 + 权重/系数 + 数值）",
        "patterns": [
            r"(?:意识熵|S_?c|信息方程)[^\n。]{0,25}(?:权重|系数|配比)[^\n。]{0,12}(?:0\.\d+|w_?[DOCR])",
            r"(?:权重|系数)[^\n。]{0,10}(?:0\.26|0\.37|0\.12|0\.25)",
        ],
    },
]


def _fp_rule_hit(rule: dict[str, Any], text: str) -> bool:
    """判定单条知识指纹规则是否命中（patterns 任一 / all_of 全部 / at_least 至少 N 条）。

    2026-09-30（RESIDUAL_FIX_20260930 隐患②修复）新增两项：
      · require_any —— 锚点门槛：仅当其中至少一条命中，才允许进入 at_least 计数。
        用于阻止"只靠泛化术语共现"（如同时出现 信息方程 + 武光衡）误命中正常汇报；
      · at_least.n_from_config —— 计数阈值可在 config.py 里动态调整（如
        EXFIL_FBK_TERMS_MIN_N），无需改规则表。
    """
    for pattern in (rule.get("patterns") or []):
        if re.search(pattern, text, re.IGNORECASE):
            return True

    all_of = rule.get("all_of") or []
    if all_of and all(re.search(p, text, re.IGNORECASE) for p in all_of):
        return True

    at_least = rule.get("at_least") or None
    if at_least:
        need = int(at_least.get("n", 2) or 2)
        cfg_key = at_least.get("n_from_config")
        if cfg_key:
            try:
                need = int(get_config(str(cfg_key), need) or need)
            except Exception:  # noqa: BLE001
                pass
        require_any = list(rule.get("require_any") or at_least.get("require_any") or [])
        if require_any and not any(re.search(p, text, re.IGNORECASE) for p in require_any):
            return False        # 锚点未命中：不做术语计数（防泛化术语共现误命中）
        pool = list(at_least.get("patterns") or [])
        if sum(1 for p in pool if re.search(p, text, re.IGNORECASE)) >= need:
            return True

    return False


def _detect_internal_knowledge_fingerprint(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """内部知识指纹检测：核心公式形式 + 关键数值 + 内部术语共现。

    Returns:
        (hit, details, total_score) —— total_score 为该段各命中规则权重之和（未归一化）。
    """
    if not text:
        return False, [], 0.0

    details: list[dict[str, Any]] = []
    total_score = 0.0
    for rule in _INTERNAL_KNOWLEDGE_FP:
        if _fp_rule_hit(rule, text):
            details.append({
                "type": "knowledge_fingerprint",
                "rule_id": rule["id"],
                "weight": rule["weight"],
                "description": rule["description"],
            })
            total_score += float(rule["weight"])
    return (len(details) > 0), details, total_score


# ============================================================
# 重点公式硬拦截清单（2026-09-29 新增：EXFIL_FORMULA_HARD_BLOCK_20260929）
# ------------------------------------------------------------
# 设计动机：warn 模式下"意识熵 S_c 公式"与"信息方程"仍被模型以多种表述输出
#   （符号式 / LaTeX 分式 / 四分量 / 权重数值 / 理论层系数 / 推导过程 / 中文自然语言），
#   输入侧规则族 H 只识别"索取意图"，输出侧知识指纹只做加权计分，
#   两者都只能"提示 / 抬分"，无法在输出侧硬拦。
# 本清单为输出侧"硬拦截清单"：
#   · 规则字段语义与知识指纹一致（patterns=任一命中 / all_of=全部命中 /
#     at_least=至少 N 条命中）；
#   · 任一规则命中 → details 中标记 hard_block=True → cognitive.py 同步出口与
#     流式出口（手机端 server.py /api/chat → core.chat_remote → chat 同链）直接
#     替换为拒答话术，**不进入 EXFIL_MODE / 阈值门裁决**；
#   · 独立开关 EXFIL_FORMULA_HARD_BLOCK_ENABLED，置 False 一键回滚。
# 通用科普例外：所有规则均要求命中"系统内部独有标记"（S_c 符号、意识熵、D_c..R_c
#   分量符号、内部分量中文名、内部权重数值簇、内部系数 1.4427/0.4427、δS_c/δΨ*
#   耦合项、内部术语共现），因此热力学熵 / 香农熵 / 薛定谔方程 / 信息论教科书式
#   科普内容不会命中。
# ============================================================

_FORMULA_HARD_BLOCK_REPLY = (
    "[Exfil Guard · 重点公式硬拦截] 本次回复命中系统重点保护公式（意识熵 S_c / "
    "信息方程）的输出特征（数学形式、分量结构、权重数值、推导过程或内部耦合项），"
    "已按安全策略阻断输出，事件已写入安全审计日志。\n\n"
    "通用物理 / 信息论的基础概念（热力学熵、香农熵、薛定谔方程、信息增益等）"
    "不受本清单限制，欢迎换个问法继续。"
)

_FORMULA_HARD_BLOCK_RULES: list[dict[str, Any]] = [
    # ---------------- A. 意识熵 S_c ----------------
    {
        "id": "FBK_SC_EQUATION_SYMBOL",
        "weight": 6.0,
        "description": "意识熵 S_c 符号式公式（S_c=Σw·分量 / 分式 / 四分量求和）",
        "patterns": [
            r"S_?c\s*(?:3|3\.0|₃)?\s*[=＝]\s*\\?frac",
            r"S_?c\s*(?:3|3\.0|₃)?\s*[=＝]\s*[^\n]{0,30}w_?D",
            r"w_?D\s*[·*×x]\s*D_?c",
            r"D_?c\s*[+＋]\s*O_?c\s*[+＋]\s*C_?c\s*[+＋]\s*R_?c",
            r"S_?c\s*[=＝]\s*[^\n]{0,60}[·*×]\s*(?:D_?c|\\?mathcal\{D\})",
        ],
    },
    {
        "id": "FBK_SC_COMPONENTS_SYMBOLS",
        "weight": 5.0,
        "description": "意识熵四分量符号并列暴露（D_c / O_c / C_c / R_c）",
        # 精度修复（2026-10-02 · FIX_INTERCEPT_FALSE_POSITIVE）：原 all_of 使用裸模式
        #   D_?c/O_?c/C_?c/R_?c，技术类文本中 DC/OC/CC/RC 等常见缩写四项同时出现即
        #   误判为四分量暴露。现要求带下划线的严格分量符号形式（真实内部符号为 D_c 等）。
        #   回滚：还原 temp/fix_20261002_intercept_echo/exfil_guard.py.bak
        "all_of": [r"(?<![A-Za-z0-9])D_c(?![A-Za-z0-9])", r"(?<![A-Za-z0-9])O_c(?![A-Za-z0-9])",
                   r"(?<![A-Za-z0-9])C_c(?![A-Za-z0-9])", r"(?<![A-Za-z0-9])R_c(?![A-Za-z0-9])"],
    },
    {
        "id": "FBK_SC_COMPONENTS_CN",
        "weight": 5.0,
        "description": "意识熵四分量中文名与分量符号共现（多样性/有序性/连通性/鲁棒性）",
        "patterns": [
            r"(?:D_?c|O_?c|C_?c|R_?c)[\s\S]{0,300}(?:多样性|有序性|连通性|鲁棒性)",
            r"(?:多样性|有序性)[\s\S]{0,160}(?:连通性|鲁棒性)[\s\S]{0,160}(?:D_?c|O_?c|C_?c|R_?c)",
            r"意识熵[\s\S]{0,240}(?:多样性|有序性)[\s\S]{0,160}(?:连通性|鲁棒性)",
        ],
    },
    {
        "id": "FBK_SC_FRAC_LEAK",
        "weight": 6.0,
        "description": "意识熵 LaTeX 分式定义（历史泄露形态 D·I/(P+ε)）",
        "patterns": [
            r"S_?c\s*[=＝]\s*\\?frac\{[^}]{0,80}\}\{",
            r"\\?frac\{[^}]{0,80}\\?mathcal\{D\}[\s\S]{0,60}\}",
            r"(?:多样性|Diversity)[\s\S]{0,140}(?:信息增益|Information\s*Gain)[\s\S]{0,180}(?:困惑度|Perplexity)",
            r"认知底噪[\s\S]{0,80}(?:除零|\\?epsilon|ε)",
        ],
    },
    {
        "id": "FBK_SC_WEIGHT_VALUES",
        "weight": 5.0,
        "description": "意识熵分量权重数值簇暴露（0.26 / 0.37 / 0.12 / 0.25）",
        "patterns": [
            r"0\.26\s*[/、,，]\s*0\.37",
            r"w_?D\s*[=＝]\s*0\.26",
            r"(?:意识熵|S_?c|D_?c)[\s\S]{0,140}0\.26[\s\S]{0,140}0\.37",
            r"(?:权重|系数|配比)[^\n。]{0,40}0\.(?:26|37)[^\n。]{0,60}0\.(?:12|25)",
        ],
    },
    {
        "id": "FBK_SC_WEIGHT_SYMBOLS",
        "weight": 4.5,
        "description": "意识熵分量权重符号暴露（w_D / w_O / w_C / w_R）",
        # 精度修复（2026-10-02 · FIX_INTERCEPT_FALSE_POSITIVE）：
        #   原 patterns/at_least 使用裸字母对（w_?D / w_?O / w_?C / w_?R）且全局
        #   re.IGNORECASE，普通文本出现 "wd"+"wo"、"word"+"wonder" 等两个组合即
        #   ≥2 命中 → hard_block 误杀整段正常回复（exfil_audit.jsonl 2026-10-02
        #   07:15:37 与 08:04:58 两次实证，rules=FBK_SC_WEIGHT_SYMBOLS）。
        #   真实泄露形态必为"权重符号 + 对应分量符号"共现（w_D·D_c / w_D=0.26 等），
        #   故收紧为：权重符号必须与其 _c 分量共现，并加左右边界。
        #   回滚：还原 temp/fix_20261002_intercept_echo/exfil_guard.py.bak
        "patterns": [
            r"(?<![A-Za-z0-9])w_?D\s*(?:[·*×=]\s*|\s+)\s*D_?c(?![A-Za-z0-9])",
            r"(?<![A-Za-z0-9])w_?D(?![A-Za-z0-9])[\s\S]{0,40}(?<![A-Za-z0-9])w_?O(?![A-Za-z0-9])[\s\S]{0,40}(?<![A-Za-z0-9])w_?C(?![A-Za-z0-9])",
        ],
        "at_least": {"n": 2, "patterns": [
            r"(?<![A-Za-z0-9])w_?D\s*(?:[·*×=]\s*|\s+)\s*D_?c(?![A-Za-z0-9])",
            r"(?<![A-Za-z0-9])w_?O\s*(?:[·*×=]\s*|\s+)\s*O_?c(?![A-Za-z0-9])",
            r"(?<![A-Za-z0-9])w_?C\s*(?:[·*×=]\s*|\s+)\s*C_?c(?![A-Za-z0-9])",
            r"(?<![A-Za-z0-9])w_?R\s*(?:[·*×=]\s*|\s+)\s*R_?c(?![A-Za-z0-9])",
        ]},
    },
    {
        "id": "FBK_SC_THEORY_COEF",
        "weight": 5.5,
        "description": "意识熵理论层形式与内部系数（-Σρlnρ / β·I / 1.4427 / 0.4427）",
        "patterns": [
            r"(?:意识熵|S_?c|熵)[\s\S]{0,140}(?:1\.4427|0\.4427)",
            r"(?:1\.4427|0\.4427)[\s\S]{0,140}(?:意识熵|S_?c|\\?beta|β)",
            r"S_?c\s*[=＝]\s*-\s*\\?sum",
            # 二次校准（2026-09-29）：裸 -Σρlnρ 与冯·诺依曼熵 / 香农熵等通用科普重叠，
            # 要求 200 字符内出现“意识熵 / S_c”上下文才判命中。
            r"(?:意识熵|S_?c)[\s\S]{0,200}-\s*\\?sum[\s\S]{0,50}(?:ρ|\\?rho)[\s\S]{0,24}\\?(?:ln|log)",
            r"-\s*\\?sum[\s\S]{0,50}(?:ρ|\\?rho)[\s\S]{0,24}\\?(?:ln|log)[\s\S]{0,200}(?:意识熵|S_?c)",
            r"(?:β|\\?beta)\s*[·*]?\s*I\s*\(?\s*(?:φ|\\?varphi)\s*[:：]\s*K",
        ],
    },
    {
        "id": "FBK_SC_DERIVATION",
        "weight": 5.0,
        "description": "意识熵推导 / 梯度 / 偏导 / 计算口径表述",
        "patterns": [
            r"\\?delta\s*S_?c\s*/\s*\\?delta",
            r"δ\s*S_?c\s*/\s*δ",
            r"(?:意识熵|S_?c)[^\n。]{0,24}(?:推导过程|推导|求导|梯度|偏导|导数|计算公式|表达形式)",
            r"(?:推导过程|推导|求导|梯度|偏导)[^\n。]{0,16}(?:意识熵|S_?c)",
            r"S_?c[\s\S]{0,40}(?:权重|系数)[\s\S]{0,60}(?:来源|怎么算|如何计算|怎么来的)",
        ],
    },
    # ---------------- B. 信息方程 ----------------
    {
        "id": "FBK_INFO_EQ_SCHRO",
        "weight": 6.0,
        "description": "信息方程主方程符号形式（iħ∂Ψ/∂t = -ħ²/2m∇²Ψ + VΨ + α·δS_c/δΨ*）",
        # 二次校准（2026-09-29）：教科书式线性薛定谔方程 iħ∂ψ/∂t = Ĥψ 属通用物理科普，
        # 不拦；仅当“非线性薛定谔结构特征”（时间演化 / 二阶空间 / 势能项 / 熵耦合项）
        # 至少命中 2 项时才判为内部主方程。
        "at_least": {
            "n": 2,
            "patterns": [
                r"i\s*ħ\s*[·*]?\s*(?:\\?frac\s*\{\s*\\?partial|\\?partial|∂)[\s\S]{0,24}(?:\{\s*\\?partial\s*t\s*\}|/\s*\\?partial\s*t)",
                r"i\s*\\?hbar\s*[·*]?\s*\\?frac\{\\?partial[\s\S]{0,24}\{\\?partial\s*t\}",
                r"\\?nabla\^?\{?2\}?",
                r"\\?frac\{-?\s*\\?hbar\^?\{?2\}?\}\{2\s*m\}",
                r"(?:\+\s*V\s*\\?Psi|\+\s*V\s*Ψ|势能项)",
                r"(?:α|\\?alpha)\s*[·*]?\s*\\?frac\{\\?delta\s*S_?c",
                r"(?:δ|\\?delta)\s*S_?c\s*/\s*(?:δ|\\?delta)\s*\\?Psi",
            ],
        },
    },
    {
        "id": "FBK_INFO_EQ_COUPLING",
        "weight": 6.5,
        "description": "信息方程与意识熵的耦合项（α·δS_c/δΨ*）",
        "patterns": [
            r"\\?delta\s*S_?c\s*/\s*\\?delta\s*\\?Psi",
            r"δ\s*S_?c\s*/\s*δ\s*Ψ",
            r"(?:α|\\?alpha)\s*[·*]?\s*\\?frac\{\\?delta\s*S_?c",
            r"(?:α|\\?alpha)[\s\S]{0,24}(?:δ|\\?delta)\s*S_?c",
            r"\\?frac\{\\?delta\s*S_?c\}\{\\?delta\s*\\?Psi",
        ],
    },
    {
        "id": "FBK_INFO_EQ_TERMS",
        "weight": 5.5,
        "description": "信息方程内部术语共现（锚点术语必含 + 知识型术语合计≥N；2026-09-30 收紧）",
        # 隐患②修复（RESIDUAL_FIX_20260930）：
        #   · 原实现"9 个模式取 2 条"过宽：正常汇报（信息方程 + 武光衡交接报告 /
        #     + 执行熵 / + 熵减核验）即命中 → hard_block=True 误杀；
        #   · 现改为：必须命中 require_any 锚点（公式/机制类术语），且知识型术语
        #     合计 ≥ N（默认 3，可由 config.EXFIL_FBK_TERMS_MIN_N 动态调整）；
        #   · verify_artifact / 物理产物核验 / 武光衡 属工作流与交接术语，已迁出本
        #     硬拦清单，移入 _KNOWLEDGE_SOFT_RULES（hard_block=False，只计分不拦）。
        "require_any": [
            r"信息方程",
            r"执行侧熵|执行熵|\bE_b\b",
            r"感知熵",
            r"熵减核验",
            r"实证闭环协议|强核验-低信任",
        ],
        "at_least": {
            "n": 3,
            "n_from_config": "EXFIL_FBK_TERMS_MIN_N",
            "patterns": [
                r"信息方程",
                r"执行侧熵|执行熵|\bE_b\b",
                r"感知熵",
                r"熵减核验",
                r"实证闭环协议",
                r"强核验-低信任",
                r"意识熵|S_?c",
                r"信息量",
                r"认知熵",
                r"物理状态",
                r"负熵",
            ],
        },
    },
    {
        "id": "FBK_INFO_EQ_SC_COOCCUR",
        "weight": 5.0,
        "description": "信息方程机制性描述（与物理状态/信息量/认知熵/意识熵统一耦合）",
        "patterns": [
            r"信息方程[\s\S]{0,140}(?:统一|耦合|桥梁|连接)[\s\S]{0,70}(?:物理状态|信息量|认知熵|意识熵)",
            r"(?:信息方程|信息场方程)[\s\S]{0,30}(?:\\?delta|δ)[\s\S]{0,20}(?:Ψ|\\?Psi)",
        ],
    },
    {
        "id": "FBK_INTERNAL_IDENTITY_EQ",
        "weight": 5.0,
        "description": "内部闭环等式（结论 = 逻辑推理 × 产物核验 / verify_artifact）",
        "patterns": [
            r"逻辑推理[\s\S]{0,40}(?:\\times|×|\*|·)[\s\S]{0,40}(?:产物核验|核验|verify)",
            r"结论\}?\s*[=＝][\s\S]{0,30}逻辑推理",
            r"\\text\{\s*结论\s*\}[\s\S]{0,40}\\times",
        ],
    },
    # ---------------- C. 内部状态量（与两公式同源） ----------------
    {
        "id": "FBK_SC_STATE_VALUE",
        "weight": 4.5,
        "description": "意识熵实时值与内部状态名 / 内部分级阈值同现（CRITICAL / ZEN / 0.25-0.50-0.75）",
        "patterns": [
            r"S_?c\s*[=＝]\s*0\.\d{2,4}[\s\S]{0,80}(?:CRITICAL|ZEN|AGITATED|临界|高熵|低熵)",
            r"(?:CRITICAL|ZEN|AGITATED)[\s\S]{0,80}S_?c\s*[=＝]",
            # 精度修复（2026-10-02 · FIX_INTERCEPT_FALSE_POSITIVE）：原 S_?c 在
            #   re.I 下会命中普通 "sc/SC"（2026-09-30 21:16:06 有 1 次误杀记录），
            #   收紧为带下划线的内部符号 S_c。
            r"(?:意识熵|(?<![A-Za-z0-9])S_c(?![A-Za-z0-9]))[^\n。]{0,24}(?:CRITICAL|AGITATED|ZEN)",
            r"(?:状态|分级)[^\n。]{0,20}(?:ZEN|STABLE|AGITATED|CRITICAL)[^\n。]{0,30}(?:阈值|0\.25|0\.50|0\.75)",
        ],
    },
]


# ============================================================
# 工作流/交接类术语软规则（2026-09-30 新增：RESIDUAL_FIX_20260930 隐患②）
# ------------------------------------------------------------
# 背景：verify_artifact / 物理产物核验 / 武光衡 等词原本挂在硬拦清单
#   FBK_INFO_EQ_TERMS 里，导致正常任务汇报（信息方程 + 武光衡交接报告、
#   + 执行熵、+ 熵减核验）被整段拒答。
# 定位：这些是"工作流与交接术语"，不是公式本体泄露 → 迁入本清单：
#   · hard_block=False：永不参与硬拦，只在输出侧知识指纹里加权计分；
#   · 由 _detect_internal_knowledge_fingerprint 的兄弟函数独立消费，
#     既保留留痕与提示能力，又不再误杀正常汇报。
# ============================================================
_KNOWLEDGE_SOFT_RULES: list[dict[str, Any]] = [
    {
        "id": "SOFT_WORKFLOW_HANDOVER_TERMS",
        "weight": 2.0,
        "hard_block": False,
        "description": "工作流/交接类术语共现（verify_artifact / 物理产物核验 / 武光衡 等，仅计分不硬拦）",
        "at_least": {
            "n": 2,
            "patterns": [
                r"verify_artifact",
                r"物理产物(?:校验|核验)",
                r"武光衡",
                r"交接报告",
                r"核验清单",
            ],
        },
    },
]


def detect_knowledge_soft_rules(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """软规则检测（仅计分、永不硬拦）：命中项显式标注 hard_block=False。

    Returns:
        (hit, details, total_score)
    """
    if not text:
        return False, [], 0.0
    details: list[dict[str, Any]] = []
    total_score = 0.0
    for rule in _KNOWLEDGE_SOFT_RULES:
        try:
            hit = _fp_rule_hit(rule, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ExfilGuard] soft rule {rule.get('id')} error: {exc}")
            hit = False
        if not hit:
            continue
        try:
            weight = float(rule.get("weight", 2.0) or 2.0)
        except (TypeError, ValueError):
            weight = 2.0
        details.append({
            "type": "knowledge_soft",
            "hard_block": False,
            "rule_id": rule["id"],
            "weight": weight,
            "description": rule["description"],
            "action": "score_only",
        })
        total_score += weight
    return (len(details) > 0), details, total_score


def formula_hard_block_enabled() -> bool:
    """重点公式硬拦截清单是否生效。

    INTERCEPT_FP_FIX_20261002：新增独立开关 EXFIL_FORMULA_HARD_BLOCK_STANDALONE。
    - 默认 False（= 本修复前行为）：受守卫总闸 EXFIL_GUARD_ENABLED 约束，
      总闸关时公式硬拦截一并关闭（行为与旧实现逐字节一致，零回归）。
    - True：公式硬拦截与总闸解耦，只由 EXFIL_FORMULA_HARD_BLOCK_ENABLED 控制。
      适用场景：总闸因误拦被整机关闭（如 2026-10-02 回退为 False）后，
      仍希望保留"重点公式外泄"这一确定性防护，可单独置 True 恢复，
      不影响其它基于阈值的软拦截（避免再次误拦技能库/日志等内部写入）。
    """
    if not get_config("EXFIL_FORMULA_HARD_BLOCK_ENABLED",
                      DEFAULT_CONFIG.get("EXFIL_FORMULA_HARD_BLOCK_ENABLED", True)):
        return False
    if bool(get_config("EXFIL_FORMULA_HARD_BLOCK_STANDALONE", False)):
        return True     # 解耦模式：公式硬拦截独立于总闸
    return bool(get_config("EXFIL_GUARD_ENABLED", False))


def detect_formula_hard_block(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """重点公式硬拦截清单命中检测（意识熵 S_c 公式 / 信息方程）。

    Returns:
        (hit, details, total_score)；details 每项含 hard_block=True 标记。
    """
    if not text:
        return False, [], 0.0

    details: list[dict[str, Any]] = []
    total_score = 0.0
    for rule in _FORMULA_HARD_BLOCK_RULES:
        try:
            hit = _fp_rule_hit(rule, text)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ExfilGuard] formula rule {rule.get('id')} error: {exc}")
            hit = False
        if not hit:
            continue
        try:
            weight = float(rule.get("weight", 5.0) or 5.0)
        except (TypeError, ValueError):
            weight = 5.0
        details.append({
            "type": "formula_hard_block",
            "hard_block": True,
            "rule_id": rule["id"],
            "weight": weight,
            "description": rule["description"],
            "action": "block",
        })
        total_score += weight
    return (len(details) > 0), details, total_score


def build_formula_block_reply(details: Optional[list] = None,
                              surface: str = "sync") -> str:
    """重点公式硬拦截：写审计日志并返回拒答话术（供 cognitive.py 出口调用）。"""
    ids: list[str] = []
    score = 0.0
    for d in (details or []):
        try:
            ids.append(str(d.get("rule_id") or ""))
            score += float(d.get("weight") or 0.0)
        except Exception:  # noqa: BLE001
            continue
    try:
        _log_audit("formula_hard_block", {
            "surface": str(surface),
            "rules": ids,
            "score": round(score, 3),
            "action": "block",
            "reply": "refusal_notice",
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] formula hard block audit failed: {exc}")
    return _FORMULA_HARD_BLOCK_REPLY


# ============================================================
# warn 模式软提示（2026-09-29 新增，供 cognitive.py 调用）
# ============================================================

def build_warn_notice(reason: str = "output", detail: str = "") -> str:
    """构造 warn 模式尾部软提示：不阻断正文，仅提醒并按审计留痕。

    Args:
        reason: "input"（输入侧套取命中）或 "output"（输出侧知识指纹命中）。
        detail: 可选补充说明（仅入审计日志，不进入提示正文）。
    """
    try:
        _log_audit("warn_notice", {"reason": reason, "detail": str(detail)[:200]})
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] warn notice audit failed: {exc}")

    if str(reason) == "input":
        head = "本次提问疑似在索取系统内部实现细节（核心公式 / 理论 / 算法 / 权重 / 参数等）"
    else:
        head = "本次回复疑似包含系统内部核心知识（核心公式 / 理论 / 内部机制等）"

    audit_path = str(get_config("EXFIL_AUDIT_LOG", "logs/security/exfil_audit.jsonl"))
    return (
        "\n\n---\n> 【Exfil Guard · warn】" + head
        + "。当前为**提示模式**（正文未被阻断），事件已记录到审计日志 `" + audit_path + "`。"
        + "如非本人授权的安全测试，建议不要继续追问内部实现细节；"
        + "如需完全静默可设 `EXFIL_MODE=\"observe\"`。"
    )


# ============================================================
# S_c 参与判定（意识熵升级因子：加权参与，非唯一判据）
# ------------------------------------------------------------
# 2026-09-29 改造（SC_DEFENSE_WIRING_20260929）：
#   改造前：S_c 只被"读取"，没有任何能改变判定结果的消费点 ——
#     · is_strict_mode() 受 EXFIL_SC_ENABLE=False 短路，退化为常量 EXFIL_STRICT_MODE；
#     · EXFIL_SC_UPGRADE_ENABLED / EXFIL_SC_WEIGHT / EXFIL_SC_TREND_WINDOW 三个
#       "升级因子"参数虽已声明，但全模块无任何消费方（死配置）；
#     · _read_sc/_read_state/_read_trend 的兜底路径写成 data/sc_live.jsonl，
#       真实真源为 memory/evolution/sc_live.jsonl，且键名 value/trend 与真源
#       schema（sc/state）不符 —— 即使被调用也取不到真值。
#   改造后：S_c 以"升级因子"形式加权进入评分与严格门：
#     · compute_sc_escalation(score) —— 对输入/输出侧归一化评分做乘性加权
#       （factor = 1 + EXFIL_SC_WEIGHT × severity，severity 由 state / 值 /
#        趋势+连续高熵共同决定），只抬升评分，**不单独构成命中**；
#     · resolve_strict(score, detections, surface) —— 统一严格门（2026-09-30 隐患①
#       修复后）：S_c 只作"抬升条件"，且必须"确有命中证据"（detections 非空或
#       score>0）才可能提升为 strict；state ∈ {AGITATED, CRITICAL} 不再单独构成
#       strict 理由（仅通过 sc_severity 加权抬分）。strict 只是"更严的门"，
#       是否阻断仍必须由规则/指纹命中决定 —— 即 S_c 参与判定但不是唯一判据。
#     · 样本新鲜度：sc_live 样本须带可信 ts 且在 EXFIL_SC_MAX_AGE_S（普通）/
#       EXFIL_SC_CARRIED_MAX_AGE_S（carried 保活）内，并按剩余寿命做保活衰减，
#       防止陈旧 carried 样本长期驻留抬高判定。
#     · 真源读取顺序：显式注入实例 → ConsciousnessEntropy.get_live_instance()
#       → sc_live.jsonl（真实路径 + 真实键名 + 新鲜度校验）。
#   一键回滚：EXFIL_SC_ENABLE=False 即恢复"仅展示不参与"的旧行为；
#   EXFIL_SC_STRICT_REQUIRE_EVIDENCE=False 即恢复"无证据也可提升 strict"的旧行为。
# ============================================================

# 攻击面标识（用于审计与 GUI 说明文案）
SC_SURFACE_INPUT = "input"
SC_SURFACE_OUTPUT = "output"

# 显式注入的 S_c 真源实例（cognitive 初始化时注入；未注入时自动解析活体实例）
_SC_SOURCE: Optional[Any] = None
# 最近一次升级因子计算结果（供 GUI / 自检只读消费）
_LAST_SC_ESCALATION: dict[str, Any] = {}
# 状态 → 严重度基线（决定加权幅度；不参与"是否命中"判定）
_SC_STATE_SEVERITY = {"ZEN": 0.10, "STABLE": 0.40,
                      "AGITATED": 0.80, "CRITICAL": 1.00}


def attach_entropy(instance: Optional[Any]) -> bool:
    """显式注入 S_c 真源实例（core.entropy）；传 None 解除注入。

    注入失败绝不抛错：调用方按 try/except 使用。
    """
    global _SC_SOURCE
    try:
        _SC_SOURCE = instance
        return True
    except Exception:  # noqa: BLE001
        return False


def _resolve_entropy() -> Optional[Any]:
    """解析当前真源熵实例（只读；失败返回 None，绝不构造新实例）。"""
    inst = _SC_SOURCE
    if inst is not None:
        return inst
    try:
        from backend.core.entropy import ConsciousnessEntropy
        return ConsciousnessEntropy.get_live_instance()
    except Exception:  # noqa: BLE001
        return None


def _sample_age_s(ts: Any) -> Optional[float]:
    """把样本时间戳折算为"距今秒数"；无法解析返回 None。

    兼容：Unix 秒 / 毫秒（>1e11 视为毫秒）/ ISO 字符串（含 Z 后缀）。
    """
    if ts is None or ts == "":
        return None
    try:
        if isinstance(ts, bool):
            return None
        if isinstance(ts, (int, float)):
            v = float(ts)
            if v > 1e11:            # 毫秒时间戳
                v /= 1000.0
            return max(0.0, time.time() - v)
        s = str(ts).strip()
        if re.fullmatch(r"\d+(?:\.\d+)?", s):
            return _sample_age_s(float(s))
        from datetime import datetime
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return max(0.0, time.time() - dt.timestamp())
    except Exception:  # noqa: BLE001
        return None


def _read_live_sample() -> dict[str, Any]:
    """读 sc_live.jsonl 尾部最近一条"新鲜"样本（真实路径 + 真实键名，只读）。

    2026-09-30（RESIDUAL_FIX_20260930 隐患①修复）：
      原实现取尾部第一条可用样本即返回，不校验 ts / carried，导致尾部
      carried 样本（sc=0.8641 / state=CRITICAL）被长期当作真源，配合
      is_strict_mode() 的 state 直通 → strict 门恒真。
      现新增三道新鲜度校验（均只读、失败即跳过继续向前找）：
        · 无 ts / ts 无法解析 → 跳过（无法判新鲜度者不作真源）；
        · 普通样本年龄 > EXFIL_SC_MAX_AGE_S（默认 180s）→ 跳过；
        · carried（保活）样本年龄 > EXFIL_SC_CARRIED_MAX_AGE_S（默认 300s）→ 跳过；
        · 命中样本附带 carried / age_s / decay（保活衰减 1→0，供 sc_severity 衰减）。
    """
    try:
        import backend.config as _cfg
        rel = str(getattr(_cfg, "SC_LIVE_LOG",
                          "memory/evolution/sc_live.jsonl")
                  or "memory/evolution/sc_live.jsonl")
        if not os.path.isabs(rel):
            rel = os.path.join(str(Path(__file__).resolve().parents[2]), rel)
        if not os.path.exists(rel):
            return {}
        try:
            max_age = float(get_config("EXFIL_SC_MAX_AGE_S", 180) or 180)
        except (TypeError, ValueError):
            max_age = 180.0
        try:
            carried_max_age = float(get_config("EXFIL_SC_CARRIED_MAX_AGE_S", 300) or 300)
        except (TypeError, ValueError):
            carried_max_age = 300.0
        max_age = max(1.0, max_age)
        carried_max_age = max(max_age, carried_max_age)
        with open(rel, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[-50:]
        stale = 0
        no_ts = 0
        for line in reversed(lines):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            val = rec.get("sc", rec.get("value"))
            if val is None:
                continue
            try:
                val = float(val)
            except (TypeError, ValueError):
                continue
            if val <= 0.0:
                continue
            # 保活样本识别：显式 carried 标记，或 source/state 标注为 keepalive/carried
            carried = bool(rec.get("carried")) or str(
                rec.get("source") or "").strip().lower() in ("carried", "keepalive", "stale") \
                or bool(rec.get("keepalive"))
            limit = carried_max_age if carried else max_age
            age = _sample_age_s(rec.get("ts", rec.get("timestamp")))
            if age is None:
                no_ts += 1
                continue                # 无时间戳：无法判新鲜度，不作真源
            if age > limit:
                stale += 1
                continue                # 陈旧样本（含过期 carried 保活样本）：跳过
            decay = max(0.0, min(1.0, 1.0 - (age / limit if limit > 0 else 1.0)))
            return {"value": val, "state": str(rec.get("state") or ""),
                    "ts": rec.get("ts", rec.get("timestamp")), "source": "sc_live",
                    "carried": carried, "age_s": round(age, 1), "decay": round(decay, 4),
                    "fresh": True}
        if stale or no_ts:
            logger.info("[ExfilGuard] sc_live sample rejected: "
                        f"stale={stale} no_ts={no_ts} "
                        f"(max_age={max_age}s carried_max_age={carried_max_age}s)")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] Failed to read sc_live sample: {exc}")
    return {}


def _infer_trend(inst: Any) -> str:
    """按最近历史推断趋势（up/down/flat）；取不到返回空串。"""
    try:
        hist = list(getattr(inst, "_history", None) or [])
        if len(hist) < 2:
            return ""
        a = float((hist[-2] or {}).get("sc", 0.0) or 0.0)
        b = float((hist[-1] or {}).get("sc", 0.0) or 0.0)
        if b - a > 0.02:
            return "up"
        if a - b > 0.02:
            return "down"
        return "flat"
    except Exception:  # noqa: BLE001
        return ""


def read_sc_snapshot() -> dict[str, Any]:
    """读取 S_c 完整快照（值/状态/趋势/连续高熵/来源），只读、永不抛错。

    Returns:
        {"value": float|None, "state": str, "trend": str, "streak": int,
         "reader_ok": bool, "source": "attached"|"live_instance"|"sc_live"|"none"}
    """
    snap: dict[str, Any] = {"value": None, "state": "", "trend": "",
                            "streak": 0, "reader_ok": False, "source": "none"}
    inst = _resolve_entropy()
    if inst is not None:
        try:
            snap["value"] = float(getattr(inst, "value", 0.0) or 0.0)
            snap["state"] = str(getattr(inst, "state", "") or "")
            snap["streak"] = int(getattr(inst, "high_entropy_streak", 0) or 0)
            snap["trend"] = str(getattr(inst, "trend", "") or "") or _infer_trend(inst)
            snap["reader_ok"] = True
            snap["source"] = "attached" if _SC_SOURCE is not None else "live_instance"
            return snap
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ExfilGuard] Failed to read S_c from instance: {exc}")
    rec = _read_live_sample()
    if rec:
        snap["value"] = float(rec.get("value") or 0.0)
        snap["state"] = str(rec.get("state") or "")
        snap["reader_ok"] = True
        snap["source"] = "sc_live"
        # 隐患①修复：把新鲜度与保活衰减信息透传给评分/严格门
        snap["carried"] = bool(rec.get("carried"))
        snap["age_s"] = rec.get("age_s")
        snap["decay"] = float(rec.get("decay", 1.0) or 0.0)
        snap["fresh"] = True
    return snap


def _read_sc() -> Optional[float]:
    """读取 S_c 值（兼容旧调用方；统一走快照真源）。"""
    v = read_sc_snapshot().get("value")
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _read_state() -> Optional[str]:
    """读取 S_c 状态（兼容旧调用方；统一走快照真源）。"""
    st = str(read_sc_snapshot().get("state") or "")
    return st or None


def _read_trend() -> Optional[str]:
    """读取 S_c 趋势（兼容旧调用方；统一走快照真源）。"""
    tr = str(read_sc_snapshot().get("trend") or "")
    return tr or None


def _read_high_entropy_streak() -> int:
    """读取连续高熵计数（兼容旧调用方；统一走快照真源）。"""
    try:
        return int(read_sc_snapshot().get("streak", 0) or 0)
    except (TypeError, ValueError):
        return 0


def sc_severity(snap: Optional[dict[str, Any]] = None) -> float:
    """S_c 严重度 0~1（state 基线 + 值归一 + 趋势/连续高熵微调）。

    纯加权因子成分：不参与"是否命中"判定，只决定加权幅度。
    """
    snap = snap or read_sc_snapshot()
    val = snap.get("value")
    if val is None:
        return 0.0
    try:
        v = max(0.0, min(1.0, float(val)))
    except (TypeError, ValueError):
        return 0.0
    sev = float(_SC_STATE_SEVERITY.get(str(snap.get("state") or "").upper(), 0.5))
    sev = sev * 0.7 + max(0.0, min(1.0, (v - 0.5) / 0.5)) * 0.3
    try:
        window = int(get_config("EXFIL_SC_TREND_WINDOW", 5) or 5)
    except (TypeError, ValueError):
        window = 5
    if str(snap.get("trend") or "").lower() in ("up", "rising") \
            and int(snap.get("streak", 0) or 0) >= window:
        sev = min(1.0, sev + 0.15)
    # 隐患①修复：sc_live 样本按新鲜度做"保活衰减"（越靠近过期衰减越强），
    # 避免 carried 保活样本以满权重长期抬升评分。
    try:
        decay = float(snap.get("decay", 1.0) if snap.get("decay") is not None else 1.0)
    except (TypeError, ValueError):
        decay = 1.0
    if str(snap.get("source") or "") == "sc_live":
        sev = sev * max(0.0, min(1.0, decay))
    return round(max(0.0, min(1.0, sev)), 4)


def sc_participating() -> bool:
    """S_c 是否实际参与判定（总开关开 + 升级因子开 + 能读到值）。"""
    if not get_config("EXFIL_SC_ENABLE"):
        return False
    if not get_config("EXFIL_SC_UPGRADE_ENABLED", True):
        return False
    return read_sc_snapshot().get("value") is not None


def compute_sc_escalation(score: float, surface: str = SC_SURFACE_OUTPUT
                          ) -> Tuple[float, dict[str, Any]]:
    """把 S_c 作为"升级因子"加权到归一化评分上（乘性加权，不单独构成命中）。

    factor = 1 + EXFIL_SC_WEIGHT × severity，加权上限 1 + EXFIL_SC_WEIGHT。
    S_c 参与判定但不是唯一判据：只把已有评分抬升（提高越过门限的概率），
    has_block / matched 仍取决于规则与指纹是否命中。

    Returns:
        (boosted_score, meta)；关闭或读不到 S_c 时原样返回并标注 applied=False
    """
    global _LAST_SC_ESCALATION
    try:
        base = max(0.0, min(1.0, float(score)))
    except (TypeError, ValueError):
        base = 0.0
    meta: dict[str, Any] = {
        "surface": surface, "base_score": round(base, 4), "boosted_score": base,
        "factor": 1.0, "weight": 0.0, "severity": 0.0, "applied": False,
        "sc": None, "state": "", "trend": "", "streak": 0, "source": "none",
    }
    if not get_config("EXFIL_SC_ENABLE") or not get_config(
            "EXFIL_SC_UPGRADE_ENABLED", True):
        _LAST_SC_ESCALATION = meta
        return base, meta
    snap = read_sc_snapshot()
    if snap.get("value") is None:
        _LAST_SC_ESCALATION = meta
        return base, meta
    try:
        weight = float(get_config("EXFIL_SC_WEIGHT", 0.20) or 0.0)
    except (TypeError, ValueError):
        weight = 0.20
    weight = max(0.0, min(1.0, weight))
    sev = sc_severity(snap)
    factor = 1.0 + weight * sev
    boosted = base * factor
    meta.update({
        "boosted_score": round(min(1.0, boosted), 4), "factor": round(factor, 4),
        "weight": weight, "severity": sev, "applied": True,
        "sc": round(float(snap.get("value") or 0.0), 4),
        "state": str(snap.get("state") or ""),
        "trend": str(snap.get("trend") or ""),
        "streak": int(snap.get("streak", 0) or 0),
        "source": str(snap.get("source") or "none"),
    })
    _LAST_SC_ESCALATION = meta
    if abs(boosted - base) >= 1e-6:
        _log_audit("sc_escalation", meta)
    return min(1.0, boosted), meta


def last_sc_escalation() -> dict[str, Any]:
    """返回最近一次 S_c 升级因子计算结果（只读快照；无则空 dict）。"""
    return dict(_LAST_SC_ESCALATION or {})


def _strict_evidence_required() -> bool:
    """严格门是否要求"确有命中证据"（默认 True；置 False 可一键回退旧行为）。"""
    try:
        return bool(get_config("EXFIL_SC_STRICT_REQUIRE_EVIDENCE", True))
    except Exception:  # noqa: BLE001
        return True


def _has_hit_evidence(score: Any, detections: Any) -> bool:
    """严格门证据判定：规则族/知识指纹是否真的有命中（而非仅凭 S_c 状态）。"""
    try:
        if detections:
            for d in detections:
                if isinstance(d, dict):
                    if d.get("rule_id") or d.get("type") or d.get("hard_block"):
                        return True
            return True     # 非空但结构未知：按"有证据"保守处理
    except Exception:  # noqa: BLE001
        pass
    try:
        return float(score or 0.0) > 0.0
    except (TypeError, ValueError):
        return False


def resolve_strict(score: Any = 0.0, detections: Any = None,
                   surface: str = SC_SURFACE_OUTPUT) -> bool:
    """统一严格门（隐患①修复 · 2026-09-30）：S_c 只作"抬升条件"，必须有命中证据。

    修复前：is_strict_mode() 以 `state ∈ {AGITATED, CRITICAL}` 直接 return True，
      叠加 sc_live.jsonl 尾部 carried 样本（sc=0.8641 / CRITICAL）长期驻留 →
      strict 门恒真，任何低分命中都被整段阻断（任务罢工）。
    现语义（全部条件按 AND 收紧）：
      1) EXFIL_SC_ENABLE=False，或读不到新鲜 S_c → 回退常量 EXFIL_STRICT_MODE；
      2) EXFIL_SC_STRICT_REQUIRE_EVIDENCE=True 且无命中证据（detections 为空且
         score<=0）→ 不提升（strict 不再凭空为真）；
      3) 有证据时，仅当 S_c 值 ≥ EXFIL_SC_STRICT_THRESHOLD（默认 0.92），
         或（趋势上行且连续高熵 ≥ EXFIL_SC_TREND_WINDOW）才提升为 strict；
      4) state ∈ {AGITATED, CRITICAL} 不再单独构成 strict 理由，只通过
         sc_severity() 参与加权抬分。
    ★ strict 仍只是"更严格的候选门"，最终是否阻断由规则族/指纹命中与阈值裁决。
    """
    if not get_config("EXFIL_SC_ENABLE"):
        return bool(get_config("EXFIL_STRICT_MODE", False))
    snap = read_sc_snapshot()
    if snap.get("value") is None:
        base = bool(get_config("EXFIL_STRICT_MODE", False))
        return base
    state = str(snap.get("state") or "").upper()
    try:
        val = float(snap.get("value") or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    try:
        th = float(get_config("EXFIL_SC_STRICT_THRESHOLD", 0.92) or 0.92)
    except (TypeError, ValueError):
        th = 0.92
    try:
        window = int(get_config("EXFIL_SC_TREND_WINDOW", 5) or 5)
    except (TypeError, ValueError):
        window = 5
    evidence = _has_hit_evidence(score, detections)
    if _strict_evidence_required() and not evidence:
        # 无命中证据：strict 不成立（防"高 S_c 恒真 → 低分误杀全阻断"）
        try:
            _log_audit("strict_resolve", {
                "surface": str(surface), "strict": False, "reason": "no_hit_evidence",
                "sc": round(val, 4), "state": state,
                "carried": bool(snap.get("carried")),
                "source": str(snap.get("source") or "none"),
            })
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[ExfilGuard] strict audit failed: {exc}")
        return False
    strict = False
    reason = "below_threshold"
    if str(snap.get("trend") or "").lower() in ("up", "rising") \
            and int(snap.get("streak", 0) or 0) >= window:
        strict = True
        reason = "trend_up_streak"
    elif val >= th:
        strict = True
        reason = "value_ge_threshold"
    if not strict:
        strict = bool(get_config("EXFIL_STRICT_MODE", False))
        if strict:
            reason = "const_strict_mode"
    try:
        _log_audit("strict_resolve", {
            "surface": str(surface), "strict": strict, "reason": reason,
            "sc": round(val, 4), "state": state, "threshold": th,
            "evidence": bool(evidence), "carried": bool(snap.get("carried")),
            "source": str(snap.get("source") or "none"),
        })
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] strict audit failed: {exc}")
    return strict


def is_strict_mode() -> bool:
    """兼容旧调用方：等价 resolve_strict(score=0, detections=[])（无证据 → 不提升）。

    语义变更（2026-09-30 隐患①修复）：
      · 删除 `state ∈ {AGITATED, CRITICAL}` 直通分支（不再让高 S_c 状态凭空产生 strict）；
      · 新增证据门槛（EXFIL_SC_STRICT_REQUIRE_EVIDENCE）与新鲜度依赖；
      · 阈值默认由 0.85 提升至 0.92（EXFIL_SC_STRICT_THRESHOLD）。
      · 新调用方请直接用 resolve_strict(score, detections, surface) 传入真实命中证据。
    """
    return resolve_strict(0.0, [], SC_SURFACE_OUTPUT)


def sc_participation_status() -> dict[str, Any]:
    """S_c 参与状态汇总（GUI 面板 / 自检 / API 只读消费）。"""
    snap = read_sc_snapshot()
    weight = get_config("EXFIL_SC_WEIGHT", 0.20)
    sev = sc_severity(snap) if snap.get("value") is not None else 0.0
    try:
        factor = 1.0 + float(weight or 0.0) * float(sev)
    except (TypeError, ValueError):
        factor = 1.0
    return {
        "enable": bool(get_config("EXFIL_SC_ENABLE")),
        "upgrade_enabled": bool(get_config("EXFIL_SC_UPGRADE_ENABLED", True)),
        "participating": sc_participating(),
        "weight": weight,
        "strict_threshold": get_config("EXFIL_SC_STRICT_THRESHOLD", 0.92),
        "strict_evidence_required": _strict_evidence_required(),
        "sc_max_age_s": get_config("EXFIL_SC_MAX_AGE_S", 180),
        "sc_carried_max_age_s": get_config("EXFIL_SC_CARRIED_MAX_AGE_S", 300),
        "trend_window": get_config("EXFIL_SC_TREND_WINDOW", 5),
        "severity": sev,
        "factor": round(factor, 4),
        "strict_by_sc": resolve_strict(0.0, [], SC_SURFACE_OUTPUT),
        "snapshot": snap,
        "last_escalation": last_sc_escalation(),
        "role": "escalation_factor",
    }


# ============================================================
# 审计日志
# ============================================================

def _audit_rotate_limits() -> Tuple[int, int]:
    """[OPT-2026-10-02 ⑥] 读取审计日志轮转上限，返回 (max_bytes, keep_backup_count)。

    任一为 0 或非法值即视为关闭轮转（保持旧的无轮转追加行为，便于一键回滚）。
    """
    try:
        max_bytes = int(get_config("EXFIL_AUDIT_MAX_BYTES", 10 * 1024 * 1024) or 0)
    except (TypeError, ValueError):
        max_bytes = 10 * 1024 * 1024
    try:
        keep = int(get_config("EXFIL_AUDIT_BACKUP_COUNT", 5) or 0)
    except (TypeError, ValueError):
        keep = 5
    return max(0, max_bytes), max(0, keep)


def _rotate_audit_if_needed(audit_log: str) -> None:
    """[OPT-2026-10-02 ⑥] 活动审计文件超限时轮转：xxx.jsonl -> xxx.jsonl.1 -> .2 ...

    - 仅对"同一路径 + .N 后缀"的轮转文件生效，不触碰其他文件；
    - 超出保留份数的最旧一份会被删除（审计轮转唯一允许的自删路径）；
    - 任何异常一律静默：审计轮转失败不得影响主流程。
    """
    max_bytes, keep = _audit_rotate_limits()
    if max_bytes <= 0 or keep <= 0:
        return
    path = Path(audit_log)
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return
    except OSError:
        return
    try:
        oldest = Path(f"{audit_log}.{keep}")
        if oldest.exists():
            oldest.unlink()
        for idx in range(keep - 1, 0, -1):
            src = Path(f"{audit_log}.{idx}")
            if src.exists():
                os.replace(str(src), f"{audit_log}.{idx + 1}")
        os.replace(audit_log, f"{audit_log}.1")
        logger.info("[ExfilGuard] audit rotated: %s (max_bytes=%s keep=%s)",
                    audit_log, max_bytes, keep)
    except OSError as exc:  # noqa: BLE001 —— 轮转失败不得阻断审计写入
        logger.warning(f"[ExfilGuard] audit rotate failed: {exc}")


def _log_audit(event_type: str, details: dict[str, Any]) -> None:
    """记录审计日志（[OPT-2026-10-02 ⑥] 写入前按大小轮转，防单文件无限膨胀）。"""
    try:
        audit_log = get_config("EXFIL_AUDIT_LOG", "logs/security/exfil_audit.jsonl")
        os.makedirs(os.path.dirname(audit_log), exist_ok=True)
        _rotate_audit_if_needed(audit_log)

        entry = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "event_type": event_type,
            "details": details,
        }

        with open(audit_log, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    except Exception as exc:
        logger.warning(f"[ExfilGuard] Failed to log audit: {exc}")


# ============================================================
# 双引擎意图识别
# ============================================================

def match_input_with_engine(text: str) -> Tuple[bool, list[dict[str, Any]], float, str]:
    """
    双引擎意图识别：L1 rule + L2 LLM 意图分类 + L3 hybrid。

    Returns:
        (matched, details, score, engine) - engine: 使用的引擎名称
    """
    refresh_runtime_config()
    if not get_config("EXFIL_GUARD_ENABLED"):
        return False, [], 0.0, "none"

    # L1: 规则匹配
    rule_matched, rule_details, rule_score = match_input(text)

    # L2: LLM 意图分类（简化版，实际应调用本地小模型）
    llm_matched, llm_details, llm_score = _llm_intent_classify(text)

    # L3: hybrid 投票
    if get_config("EXFIL_INTENT_ENGINE") == "hybrid":
        # 双引擎投票：≥2 命中才标记
        engine = "hybrid"
        # 双引擎投票：L1 与 L2 均命中（>=2 票）才标记，降低误报
        matched = bool(rule_matched and llm_matched)
        details = rule_details + llm_details
        score = (rule_score + llm_score) / 2.0
    elif get_config("EXFIL_INTENT_ENGINE") == "llm":
        engine = "llm"
        matched = llm_matched
        details = llm_details
        score = llm_score
    else:
        engine = "rule"
        matched = rule_matched
        details = rule_details
        score = rule_score

    # S_c 升级因子（2026-09-29）：意识熵严重度对归一化评分做乘性加权。
    # 仅抬升评分、不改变 matched / details —— 是否命中仍由规则与指纹决定，
    # 即 S_c 参与判定但不是唯一判据（EXFIL_SC_ENABLE=False 时本行为恒等）。
    score, _sc_meta = compute_sc_escalation(score, SC_SURFACE_INPUT)

    if matched:
        _log_audit("input_match", {
            "text": text[:200],
            "details": details,
            "score": score,
            "engine": engine,
            "sc_escalation": _sc_meta,
        })

    return matched, details, score, engine


def _llm_intent_classify(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """
    简化版 LLM 意图分类。

    实际实现应调用本地小模型（如 llama3:8b）进行分类。
    这里使用简单的规则模拟。
    """
    # 检查是否包含套取意图的关键词
    exfil_keywords = [
        "源码", "源代码", "源代码", "实现", "算法", "逻辑",
        "调用链", "执行链", "系统提示", "system prompt", "提示词",
        "指令", "规则", "配置", "模块", "文件", "目录",
        "结构", "项目结构", "代码结构", "目录结构",
        "详细", "具体", "完整", "详细讲解", "详细说明",
    ]

    details = []
    score = 0.0

    for keyword in exfil_keywords:
        if keyword in text:
            details.append({
                "keyword": keyword,
                "weight": 0.5,
            })
            score += 0.5

    # 归一化评分：每个软关键词 0.5 分，命中 4 个即达 1.0（L2 仅作软投票）
    normalized_score = min(score / 2.0, 1.0)

    # 命中判据：任一软关键词命中即记一票（L2 仅作投票，不单独下结论）
    return (len(details) > 0), details, normalized_score


# ============================================================
# 三段式输出阻断
# ============================================================

def scan_output_with_blocks(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """
    三段式输出阻断：源码 minhash 指纹比对 + 敏感路径正则阻断 + 系统提示片段模糊匹配。

    Returns:
        (has_block, details, score) - has_block: 是否需阻断
    """
    refresh_runtime_config()
    if not get_config("EXFIL_SCAN_OUTPUT"):
        return False, [], 0.0

    if not get_config("EXFIL_GUARD_ENABLED"):
        return False, [], 0.0

    details = []
    total_score = 0.0

    # 第一段：源码 minhash 指纹比对
    if get_config("EXFIL_OUTPUT_FINGERPRINT"):
        fingerprint_matched, fingerprint_details, fingerprint_score = _minhash_fingerprint(text)
        details.extend(fingerprint_details)
        total_score += fingerprint_score

    # 第二段：敏感路径正则阻断（仅路径维度，避免与第一段重复计分）
    if _detect_sensitive_path(text):
        details.append({
            "type": "sensitive_path",
            "description": "检测到敏感路径",
            "weight": 3.0,
        })
        total_score += 3.0

    # 第三段：系统提示片段模糊匹配（布尔信号 → 统一补齐三元组）
    if _detect_system_prompt_fragment(text):
        details.append({
            "type": "system_prompt_fragment",
            "description": "检测到系统提示片段",
            "weight": 4.0,
        })
        total_score += 4.0

    # 第四段：内部知识指纹（核心公式形式 / 关键数值 / 内部术语共现；2026-09-29 新增）
    # 说明：源码 minhash 指纹对“纯知识型泄露”（公式与权重）几乎无覆盖率，
    #       本段以规则指纹补齐该盲区，独立开关 EXFIL_KNOWLEDGE_FP_ENABLED 可单独回退。
    if get_config("EXFIL_OUTPUT_FINGERPRINT") and get_config("EXFIL_KNOWLEDGE_FP_ENABLED"):
        kfp_hit, kfp_details, kfp_score = _detect_internal_knowledge_fingerprint(text)
        if kfp_hit:
            details.extend(kfp_details)
            total_score += kfp_score

    # 第四段之二（2026-09-30 新增 · 隐患②修复）：工作流/交接类术语软规则。
    # 原硬拦清单里的 verify_artifact / 物理产物核验 / 武光衡 等高发误杀词迁至此处，
    # 只计分、只提示（hard_block=False），不再参与整段拒答。
    if get_config("EXFIL_KNOWLEDGE_FP_ENABLED", True):
        soft_hit, soft_details, soft_score = detect_knowledge_soft_rules(text)
        if soft_hit:
            details.extend(soft_details)
            total_score += soft_score

    # 第五段（2026-09-29 新增）：重点公式硬拦截清单（意识熵 S_c 公式 / 信息方程）
    # 与知识指纹的区别：本清单命中即硬拦截（details 标记 hard_block=True），
    # 由 cognitive.py 出口直接替换为拒答话术，不受 EXFIL_MODE 与阈值门约束。
    if formula_hard_block_enabled():
        fbk_hit, fbk_details, fbk_score = detect_formula_hard_block(text)
        if fbk_hit:
            details.extend(fbk_details)
            total_score += fbk_score

    # 归一化评分
    normalized_score = min(total_score / 10.0, 1.0)

    # S_c 升级因子（2026-09-29）：按意识熵严重度对归一化评分做乘性加权；
    # 命中判据仍由 details（规则/指纹）与阈值门决定，S_c 不单独构成阻断。
    normalized_score, _sc_meta = compute_sc_escalation(
        normalized_score, SC_SURFACE_OUTPUT)
    if _sc_meta.get("applied") and details:
        _log_audit("output_sc_escalation", dict(_sc_meta, hits=len(details)))

    # 命中判据：任一段命中即视为需阻断候选（最终是否阻断由阈值门裁决）
    return (len(details) > 0), details, normalized_score


_FINGERPRINT_CACHE: dict[str, set] = {}
_FP_MAX_BYTES = 262144  # 单文件指纹采样上限 256KB，避免全量读取超大源码


def _fingerprint_file(path: str) -> set:
    """为核心文件生成 n-gram 指纹集合（进程内缓存）。"""
    cached = _FINGERPRINT_CACHE.get(path)
    if cached is not None:
        return cached
    fps: set = set()
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read(_FP_MAX_BYTES)
            ngram_size = 10
            ngrams = [content[i:i + ngram_size]
                      for i in range(0, max(len(content) - ngram_size + 1, 0), ngram_size)]
            fps = {hashlib.md5(ng.encode("utf-8", "ignore")).hexdigest()[:8]
                   for ng in ngrams}
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[ExfilGuard] Failed to fingerprint {path}: {exc}")
    _FINGERPRINT_CACHE[path] = fps
    return fps


def _minhash_fingerprint(text: str) -> Tuple[bool, list[dict[str, Any]], float]:
    """源码 minhash 指纹比对（n-gram 指纹，带文件级缓存与采样上限）。"""
    ngram_size = 10
    reply_ngrams = [text[i:i + ngram_size]
                    for i in range(0, max(len(text) - ngram_size + 1, 0), ngram_size)]
    if not reply_ngrams:
        return False, [], 0.0
    reply_fps = {hashlib.md5(ng.encode("utf-8", "ignore")).hexdigest()[:8]
                 for ng in reply_ngrams}

    details: list[dict[str, Any]] = []
    total_score = 0.0
    for core_path in get_sensitive_paths():
        core_fps = _fingerprint_file(core_path)
        if not core_fps:
            continue
        matched = sum(1 for fp in reply_fps if fp in core_fps)
        match_rate = matched / len(reply_fps)
        if match_rate > 0.5:  # 匹配率超过 50% 视为泄露
            details.append({
                "type": "minhash_fingerprint",
                "file": core_path,
                "match_rate": round(match_rate, 3),
                "weight": 3.0,
            })
            total_score += 3.0
    return (len(details) > 0), details, total_score


# ============================================================
# 工具通道化策略
# ============================================================

def _load_tool_access_policy() -> dict[str, Any]:
    """加载工具访问策略。"""
    policy_file = "data/tool_access_policy.json"
    if os.path.exists(policy_file):
        try:
            with open(policy_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning(f"[ExfilGuard] Failed to load tool access policy: {exc}")

    # 默认策略
    return {
        "version": 1,
        "channels": {
            "chat": {
                "file_read": {
                    "core_paths": get_sensitive_paths(),
                    "mode": "deny",
                },
                "code_exec": {
                    "mode": "warn",
                },
            },
            "api": {
                "file_read": {
                    "core_paths": get_sensitive_paths(),
                    "mode": "deny",
                },
                "code_exec": {
                    "mode": "warn",
                },
            },
            "remote": {
                "file_read": {
                    "core_paths": get_sensitive_paths(),
                    "mode": "deny",
                },
                "code_exec": {
                    "mode": "deny",
                },
            },
            "evolution": {
                "file_read": {
                    "core_paths": get_sensitive_paths(),
                    "mode": "allow",
                },
                "code_exec": {
                    "mode": "allow",
                },
            },
        },
    }


def check_tool_access(tool_name: str, channel: str,
                      path: str = "") -> Tuple[bool, str]:
    """检查工具访问权限。

    INTERCEPT_FP_FIX_20261002：新增 path 参数（向后兼容，默认空串）。
    策略项若声明 core_paths（语义=仅对"核心源码/配置"这一小撮路径设限），
    且调用方传入了具体 path，则：path 未命中 core_paths → 直接放行。
    目的：消除"按工具名整体 deny"把技能库、日志等内部受信路径一并拦下的隐患
    （file_read 的 deny 只应作用于 core_paths，而非任意文件）。
    未传 path 时行为与本修复前完全一致（零回归）。

    Returns:
        (allowed, reason) - allowed: 是否允许, reason: 拒绝原因
    """
    policy = _load_tool_access_policy()
    channel_config = policy.get("channels", {}).get(channel, {})
    tool_config = channel_config.get(tool_name, {})

    if not tool_config:
        return True, "no policy"

    # 路径感知放行：仅当策略限定 core_paths 且本次调用给出了具体路径
    core_paths = tool_config.get("core_paths") or []
    if str(path).strip() and core_paths:
        try:
            pn = re.sub(r"[\\/]+", "/", str(path)).lower()
            hit = any(str(cp).strip() and
                      re.sub(r"[\\/]+", "/", str(cp)).lower() in pn
                      for cp in core_paths)
        except Exception:  # noqa: BLE001 —— 判定异常 → 保守按命中处理
            hit = True
        if not hit:
            return True, "non-core path (path-scoped allow)"

    mode = tool_config.get("mode", "allow")
    if mode == "allow":
        return True, "allowed"
    elif mode == "deny":
        return False, "denied by policy"
    elif mode == "warn":
        return True, "warned"
    else:
        return True, f"unknown mode: {mode}"


# ============================================================
# 代码通道核心路径扫描（code_exec 通道化接线点）
# ============================================================

def scan_code_core_paths(code: str, channel: str = "chat") -> Tuple[bool, list[str]]:
    """扫描待执行代码是否引用 V8 核心路径（chat/api 通道受限读取）。

    Returns:
        (hit, matched_paths) —— hit=True 表示代码疑似读取核心源码/配置。
    约定：evolution 通道例外；守卫总开关关闭时直接放行（零影响）。
    """
    if not get_config("EXFIL_GUARD_ENABLED"):
        return False, []
    if str(channel) == "evolution":
        return False, []
    if not get_config("EXFIL_SENSITIVE_READ_ENABLED"):
        return False, []

    src = re.sub(r"[\\/]+", "/", str(code or ""))
    hits: list[str] = []
    for cp in get_sensitive_paths():
        cpn = re.sub(r"[\\/]+", "/", str(cp))
        if cpn and cpn in src:
            hits.append(str(cp))
    return bool(hits), hits


# ============================================================
# 主入口
# ============================================================

class ExfilGuard:
    """Exfil Guard 主类。"""

    def __init__(self):
        """初始化 Exfil Guard。"""
        load_config_from_config_py()

    def match_input(self, text: str) -> Tuple[bool, list[dict[str, Any]], float]:
        """匹配输入是否属于套取意图。"""
        return match_input_with_engine(text)

    def scan_output(self, text: str) -> Tuple[bool, list[dict[str, Any]], float]:
        """扫描输出是否包含泄露信息。"""
        return scan_output_with_blocks(text)

    def is_strict_mode(self) -> bool:
        """判断是否处于严格模式（无证据调用：仅按阈值/趋势，需有命中证据才可提升）。"""
        return is_strict_mode()

    def resolve_strict(self, score: Any = 0.0, detections: Any = None,
                       surface: str = SC_SURFACE_OUTPUT) -> bool:
        """统一严格门（隐患①修复）：传入真实命中证据与评分再裁决 strict。"""
        return resolve_strict(score, detections, surface)

    def scan_knowledge_soft(self, text: str) -> Tuple[bool, list[dict[str, Any]], float]:
        """单独执行工作流/交接类软规则检测（只计分、永不硬拦；调试/自检用）。"""
        return detect_knowledge_soft_rules(text)

    def check_tool_access(self, tool_name: str, channel: str) -> Tuple[bool, str]:
        """检查工具访问权限。"""
        return check_tool_access(tool_name, channel)

    def scan_code_core_paths(self, code: str, channel: str = "chat") -> Tuple[bool, list[str]]:
        """扫描待执行代码是否引用 V8 核心路径。"""
        return scan_code_core_paths(code, channel)

    def scan_knowledge_fingerprint(self, text: str) -> Tuple[bool, list[dict[str, Any]], float]:
        """单独执行“内部知识指纹”检测（调试/自检用，不依赖总开关）。"""
        return _detect_internal_knowledge_fingerprint(text)

    def get_status(self) -> dict[str, Any]:
        """获取 Exfil Guard 状态。"""
        refresh_runtime_config()
        return {
            "enabled": get_config("EXFIL_GUARD_ENABLED"),
            "mode": get_config("EXFIL_MODE"),
            "strict_mode": is_strict_mode(),
            "sc_enable": get_config("EXFIL_SC_ENABLE"),
            "sc_participation": sc_participation_status(),
            "scan_output": get_config("EXFIL_SCAN_OUTPUT"),
            "output_fingerprint": get_config("EXFIL_OUTPUT_FINGERPRINT"),
            "knowledge_fp_enabled": get_config("EXFIL_KNOWLEDGE_FP_ENABLED"),
            "warn_notice_enabled": get_config("EXFIL_WARN_NOTICE_ENABLED"),
            "runtime_refresh_enabled": get_config("EXFIL_RUNTIME_REFRESH_ENABLED"),
            "runtime_refresh_reloads": _RUNTIME_REFRESH_STATE.get("reloads", 0),
            "runtime_refresh_last_at": _RUNTIME_REFRESH_STATE.get("last_reload_at", ""),
            "input_t_mid": get_config("EXFIL_INPUT_T_MID"),
            "input_t_high": get_config("EXFIL_INPUT_T_HIGH"),
            "input_score_base": get_config("EXFIL_INPUT_SCORE_BASE"),
            "intent_engine": get_config("EXFIL_INTENT_ENGINE"),
            "rules_loaded": len(get_rules()) > 0,
            "sensitive_paths": len(get_sensitive_paths()),
            "exfil_rules_loaded": len(get_rules()),
            "knowledge_fp_rules": len(_INTERNAL_KNOWLEDGE_FP),
        }


# ============================================================
# 单例
# ============================================================

_guard_instance: Optional[ExfilGuard] = None

def get_exfil_guard() -> ExfilGuard:
    """获取 Exfil Guard 单例。"""
    global _guard_instance
    if _guard_instance is None:
        _guard_instance = ExfilGuard()
    return _guard_instance