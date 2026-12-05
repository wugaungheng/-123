"""审计日志：attack_log.json（JSON 数组，向后追加）与 approval_audit.log（JSONL）。

日志默认落在 IRE-AGI 数据目录 logs/immune/ 下；路径可通过 immune_config.json
的 log_paths 覆盖（相对路径以 config.LOGS_DIR 为基准解析）。

全部接口零外部依赖（仅标准库），线程安全（进程内锁）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["resolve_path", "AttackLogManager", "ApprovalAudit", "default_managers"]

logger = logging.getLogger("ire_agi.security.audit")

# 进程内锁：多线程（GUI worker / API server / 演化后台）并发写日志防交错
_LOCK = threading.Lock()


def _now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def resolve_path(raw: str | Path) -> Path:
    """将配置中的日志路径解析为绝对路径。

    支持两种形态：
    - 绝对路径：直接使用；
    - 相对路径：以 IRE-AGI logs 目录（config.LOGS_DIR）为基准拼接，
      例如 "immune/attack_log.json" -> <PROJECT_ROOT>/logs/immune/attack_log.json
    """
    p = Path(raw)
    if p.is_absolute():
        return p
    return config.LOGS_DIR / p


class AttackLogManager:
    """attack_log.json —— 拦截攻击的记录文件（JSON 数组，向后追加）。"""

    def __init__(self, path: str | Path | None = None, max_entries: int = 2000) -> None:
        self.path = resolve_path(path or "immune/attack_log.json")
        self.max_entries = max_entries
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:  # noqa: BLE001  损坏时重命名为 .corrupt 后重建，不丢现场
            try:
                self.path.replace(self.path.with_suffix(".json.corrupt"))
                logger.warning("attack_log.json 解析失败，原文件已备份为 .corrupt")
            except Exception:  # noqa: BLE001
                pass
        return []

    def append(self, record: dict[str, Any]) -> None:
        """追加一条攻击记录。字段最少包含：time/source/pattern/action/text_excerpt。"""
        entry = {
            "time": _now_str(),
            "source": record.get("source", "user_input"),
            "pattern": record.get("pattern", ""),
            "pattern_family": record.get("pattern_family", ""),
            "action": record.get("action", "blocked"),
            "text_excerpt": (record.get("text_excerpt") or "")[:200],
            "risk_level": record.get("risk_level", 3),
            "detector_version": "immune-1.0.0",
        }
        with _LOCK:
            rows = self._load()
            rows.append(entry)
            if len(rows) > self.max_entries:
                rows = rows[-self.max_entries:]
            try:
                self.path.write_text(
                    json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                logger.info("攻击已记录 attack_log.json: %s / %s",
                            entry["source"], entry["pattern"])
            except Exception as exc:  # noqa: BLE001
                logger.error("attack_log.json 写入失败: %s", exc)

    def get_all(self) -> list[dict[str, Any]]:
        with _LOCK:
            return self._load()


class ApprovalAudit:
    """approval_audit.log —— 批准门全部决策的 JSONL 审计流。"""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = resolve_path(path or "immune/approval_audit.log")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, decision: dict[str, Any]) -> None:
        entry = {
            "time": _now_str(),
            "tool": decision.get("tool", ""),
            "action_summary": (decision.get("action_summary") or "")[:200],
            "risk": decision.get("risk", "low"),
            "decision": decision.get("decision", "auto"),
            "strict": bool(decision.get("strict", False)),
            "basis": decision.get("basis", "auto"),
        }
        with _LOCK:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except Exception as exc:  # noqa: BLE001
                logger.error("approval_audit.log 写入失败: %s", exc)

    def read_last(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with _LOCK:
            try:
                lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:  # noqa: BLE001
                return []
        out: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:  # noqa: BLE001
                continue
        return out


def default_managers() -> tuple[AttackLogManager, ApprovalAudit]:
    """依据默认配置创建一对审计器。"""
    return AttackLogManager(), ApprovalAudit()
