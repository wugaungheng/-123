"""defense/rules.py —— 分级告警规则（只判定，不执行任何修改）。

P0 规则刻意保守：倾向"宁可多报、只报不改"；高风险特征才给 high/critical，
避免普通开发/演化行为刷屏同时保证真实威胁不落空。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from .events import DefenseEvent
__all__ = ["load_rules_config", "location_risk", "judge_new_process", "judge_new_listener", "judge_new_file", "judge_file_modified", "judge_remote_conn", "scan_credential_line", "is_sensitive_credential_path"]

_CONFIG_PATH = Path(__file__).resolve().parent / "defense_config.json"


def load_rules_config() -> dict[str, Any]:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _norm(path: str | None) -> str:
    return (str(path or "").replace("/", "\\") + "\\")


def location_risk(exe_path: str | None, cfg: dict) -> int:
    """进程可执行文件落点风险：在受保护/临时位置返回 high(4) 级别修正。"""
    exe = _norm(exe_path)
    if not exe:
        return 0
    for loc in cfg.get("process", {}).get("risk_locations", []):
        if loc.lower() in exe.lower():
            return 4
    return 0


def judge_new_process(proc: dict, cfg: dict) -> DefenseEvent:
    """新增进程规则。

    返回事件（等级可能为 info 表示仅记录）。关键规则：
    - 风险进程名（mimikatz/nc/xmrig 等）-> critical
    - 可执行文件落点在 data/logs/uploads/temp 等受保护位置 -> high
    - 非 permit_set 进程 -> medium
    - permit_set 内新增 -> info（仅记录，不刷屏）
    """
    name = str(proc.get("name") or "")
    exe = str(proc.get("exe") or "")
    name_l = name.lower()
    risk_names = [r.lower() for r in cfg.get("process", {}).get("risk_names", [])]
    allow_names = [a.lower() for a in cfg.get("process", {}).get("allow_names", [])]

    if name_l in risk_names:
        return DefenseEvent(
            sensor="process", category="anomaly", level="critical",
            message=f"风险进程启动: {name} (pid={proc.get('pid')})",
            evidence={"pid": proc.get("pid"), "name": name, "exe": exe,
                      "create_time": proc.get("create_time")})
    loc = location_risk(exe, cfg)
    if loc >= 4:
        return DefenseEvent(
            sensor="process", category="anomaly", level="high",
            message=f"受保护目录出现新进程: {name} @ {exe}",
            evidence={"pid": proc.get("pid"), "name": name, "exe": exe})
    if name_l and name_l not in allow_names:
        return DefenseEvent(
            sensor="process", category="anomaly", level="medium",
            message=f"清单外新进程: {name} (pid={proc.get('pid')})",
            evidence={"pid": proc.get("pid"), "name": name, "exe": exe})
    return DefenseEvent(
        sensor="process", category="notice", level="info",
        message=f"清单内新进程(记录): {name} (pid={proc.get('pid')})",
        evidence={"pid": proc.get("pid"), "name": name, "exe": exe})


def judge_new_listener(conn: dict, proc: dict | None, cfg: dict) -> DefenseEvent:
    """新增监听端口规则：受保护位置进程 -> high；普通新监听 -> medium。"""
    loc = location_risk((proc or {}).get("exe"), cfg)
    name = str((proc or {}).get("name") or "")
    port = conn.get("port")
    addr = conn.get("addr") or ""
    if loc >= 4:
        return DefenseEvent(
            sensor="port", category="anomaly", level="high",
            message=f"受保护目录进程新增监听端口 {port} ({addr})",
            evidence={"port": port, "addr": addr, "pid": conn.get("pid"),
                      "proc": name, "exe": (proc or {}).get("exe")})
    return DefenseEvent(
        sensor="port", category="anomaly", level="medium",
        message=f"新增监听端口 {port} ({addr}) by {name or 'unknown'}",
        evidence={"port": port, "addr": addr, "pid": conn.get("pid"), "proc": name})


def _level_of_score(score: float) -> str:
    """[DYN 2026-11-07] 统一刻度：切点在 dynamic_mapping.RISK_EDGES，可 env 覆盖。"""
    from backend.core.dynamic_mapping import tier_label
    return tier_label(score, names={"critical": "high"})


_EXEC_EXT = (".exe", ".dll", ".bat", ".cmd", ".ps1", ".vbs", ".scr", ".com", ".msi")
_SENSITIVE_ZONES = ("data", "logs", "uploads", "memory", "immune", "config")


def _new_file_risk(rel_str: str, fs_path: Path) -> float:
    """连续风险度：位置敏感度 + 可执行性 + 体积 + 深度（不再按前缀二分档）。"""
    low = rel_str.lower()
    if low.startswith("backend"):
        zone = 0.45
    elif any(low.startswith(z) for z in _SENSITIVE_ZONES):
        zone = 1.0
    else:
        zone = 0.90
    ext_w = 0.12 if low.endswith(_EXEC_EXT) else 0.0
    try:
        size_w = 0.05 * min(float(fs_path.stat().st_size) / 1048576.0, 1.0)
    except Exception:  # noqa: BLE001
        size_w = 0.0
    depth_w = 0.03 * min(rel_str.count("/") / 5.0, 1.0)
    return round(min(1.0, 0.30 + 0.55 * zone + ext_w + size_w + depth_w), 4)


def judge_new_file(fs_path: Path, root: Path, cfg: dict) -> DefenseEvent:
    """新增可执行文件规则：由连续风险度决定等级（backend 区→medium；数据区→high）。"""
    try:
        rel = fs_path.resolve().relative_to(root.resolve())
    except Exception:
        rel = Path(str(fs_path).replace("\\", "/").split("/")[-1])
    rel_str = str(rel).replace("\\", "/")
    risk_score = _new_file_risk(rel_str, fs_path)
    level = _level_of_score(risk_score)
    return DefenseEvent(
        sensor="file", category="anomaly", level=level,
        message=f"新增可执行文件: {rel_str}",
        evidence={"path": str(fs_path), "rel": rel_str, "risk_score": risk_score})


def judge_file_modified(fs_path: Path, root: Path, cfg: dict) -> DefenseEvent:
    """既有可执行文件被修改 -> info（自动演化等正常写文件，仅记录趋势）。"""
    try:
        rel = fs_path.resolve().relative_to(root.resolve())
    except Exception:
        rel = Path(str(fs_path).split("/")[-1])
    return DefenseEvent(
        sensor="file", category="notice", level="info",
        message=f"可执行文件被修改(记录): {str(rel).replace(chr(92), '/')}",
        evidence={"path": str(fs_path)})


def judge_remote_conn(target: str, port: int, proc: dict | None) -> DefenseEvent:
    """新增远程外连目标（仅回环/私网外目标且首次出现才报，防刷屏）。"""
    return DefenseEvent(
        sensor="net", category="anomaly", level="medium",
        message=f"检测到远程外连目标 {target}:{port} by {(proc or {}).get('name') or 'unknown'}",
        evidence={"target": target, "port": port, "pid": (proc or {}).get("pid"),
                  "proc": (proc or {}).get("name")})


# ---------------------------------------------------------------- 静态自检规则
_CRED_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?key|secret|token|client[_-]?secret|"
    r"password|passwd|pwd|auth|credential)\b\s*[:=]\s*[\"'][^\"']{4,}[\"']"
)
_WEAK_PASSWORDS = {
    "123456", "password", "passw0rd", "admin", "admin123", "12345678",
    "qwerty", "abc123", "111111", "123456789", "iloveyou", "letmein",
    "654321", "000000", "root", "toor", "123123",
}


def _cred_weak_score(val: str) -> float:
    """连续弱度 ∈[0,1]（P0）：由长度×字符集熵给出，弱口令表命中顶格。

    不再用"命中表或长度<8 → high"的二值判定：熵越低分数越高，
    未知弱口令（不在表内但极短/极规整）同样会自然得到高分。
    """
    import math as _m
    s = val or ""
    n = len(s)
    alphabet = 0
    if any(c.islower() for c in s):
        alphabet += 26
    if any(c.isupper() for c in s):
        alphabet += 26
    if any(c.isdigit() for c in s):
        alphabet += 10
    if any(not c.isalnum() for c in s):
        alphabet += 33
    bits = n * _m.log2(max(alphabet, 1)) if n else 0.0
    weak = max(0.0, 1.0 - bits / 60.0)
    try:
        if s.lower() in _WEAK_PASSWORDS:
            weak = max(weak, 0.96)
    except Exception:  # noqa: BLE001
        pass
    if n < 8:
        weak = max(weak, 0.80 + 0.02 * (8 - n))
    return round(min(1.0, weak), 4)


# [P0-CONT 2026-11-06] 凭据风险连续刻度（唯一真源）：连续分 → 语义标签。
# 标签只用于展示，排序/裁决用 risk_score；未知分落入最近下界，无死角。
_CRED_STEPS: tuple[tuple[float, str], ...] = (
    (0.0, "low"), (0.42, "medium"), (0.78, "high"), (0.95, "critical"))


def _cred_label_of(score: float) -> str:
    label = _CRED_STEPS[0][1]
    try:
        v = float(score)
    except (TypeError, ValueError):
        return label
    for edge, name in _CRED_STEPS:
        if v >= edge:
            label = name
    return label


def scan_credential_line(line: str, line_no: int, rel: str) -> Optional[dict]:
    """对单行做明文密钥/弱口令检测；返回 finding dict（值脱敏）或 None。"""
    m = _CRED_RE.search(line)
    if not m:
        return None
    raw_val = m.group(0).split("=", 1)[-1].split(":", 1)[-1].strip().strip("\"'")
    if len(raw_val) < 4:
        return None
    masked = (raw_val[:2] + "*" * (len(raw_val) - 4) + raw_val[-2:]) if len(raw_val) > 4 else "****"
    key_name = m.group(1)
    weak = _cred_weak_score(raw_val)
    # [P0-CONT] 不再 "high if >=0.78 else medium" 二分：标签由连续分派生。
    # [P0-CONT 2026-11-06 修] 但"明文密钥/口令出现"本身是硬事实，
    # 不应被短串弱口令得分稀释成 low：对硬事实给连续下界 0.45（medium 带），
    # 强度仍然决定 medium↔critical 的连续位置。
    weak = max(0.45, min(1.0, float(weak)))
    risk = _cred_label_of(weak)
    return {
        "risk": risk,
        "risk_score": weak,
        "scan": "credential",
        "title": f"疑似明文密钥/弱口令: {key_name}",
        "evidence": {"file": rel, "line": line_no, "var": key_name,
                     "value_masked": masked,
                     "weak_score": weak},
        "recommendation": "改用环境变量或密钥管理（如 .env 应排除于代码库外并加密保管）；禁止明文入库。",
    }


def is_sensitive_credential_path(rel_lower: str) -> bool:
    """敏感凭据文件整体跳过读取内容（.ssh/.env/.pem/.key/.pfx/.p12 等）。"""
    for tag in (".ssh", ".env", "\.pem", "\.key", "\.pfx", "\.p12", "\.keystore",
                "credentials", "secrets", "secret.json"):
        if tag in rel_lower:
            return True
    return False
