"""IRE-AGI V8 远程分级放开 · 一次性访问令牌管理器（Access Token Manager）。

用途
----
Web / 手机端（非本机回环来源）访问 1985 API 时，除静态页面与“基础状态”
接口外，一律要求携带短期访问令牌（Bearer，默认 30 分钟、可配置、可撤销）。
令牌只保存 SHA-256 哈希落盘，明文仅在创建时返回一次；到期自动失效，
撤销后立即失效（列表同步删除），满足“一次性令牌 + 可审计”约束。

设计约束
--------
- 不新建绕过通道：令牌只决定“能否进入远程 HTTP 会话”，不绕过 remote_guard
  工具允许清单 / 免疫层 preflight；危险工具仍由 remote_guard 链式闸拒绝。
- 与 remote_guard 共享审计文件 data/remote_usage.jsonl（事件含 token_id）。
- 单例 + 文件持久化：GUI（desktop_gui.py）与 Flask（backend/api/server.py）
  同进程内共享内存单例；二者以独立进程部署时（本工程实际形态），各入口按
  存储文件签名 (mtime_ns, size) 检测变化并热加载，实现跨进程同步
  （2026-09-19 修复「桌面端生成的令牌手机端始终无效」）。
  开关：config.ACCESS_TOKEN_HOT_RELOAD_ENABLED（环境变量 IRE_TOKEN_HOT_RELOAD
  可临时覆盖），关闭后退回改造前行为（仅启动时读盘一次）。
- 令牌默认“会话级单次”：30 分钟内手机端可复用同一令牌完成一次远程会话；
  撤销 / 到期后立即失效。提供 ttl_seconds 参数可配置时长（最小 5 秒）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from .. import config
__all__ = ["AccessTokenManager", "generate"]

_logger = logging.getLogger("ire_agi.security.access_token")

# 默认有效期（秒）：30 分钟
DEFAULT_TTL_SECONDS = 30 * 60
# 最短允许有效期（秒）：防止误配 0 秒
MIN_TTL_SECONDS = 5
# 令牌明文前缀（便于识别）
TOKEN_PREFIX = "ire8_"


def _now() -> float:
    return time.time()


def _hash(token: str) -> str:
    """只保存令牌哈希，明文不落盘。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _parse_tokens(raw: Any) -> dict[str, dict[str, Any]]:
    """解析令牌存储文件内容（仅保留带 id 与哈希的完整条目）。"""
    out: dict[str, dict[str, Any]] = {}
    for item in ((raw or {}).get("tokens") or []):
        tok_id = str(item.get("id", ""))
        if tok_id and item.get("token_hash"):
            out[tok_id] = {
                "id": tok_id,
                "token_hash": str(item["token_hash"]),
                "label": str(item.get("label", "web")),
                "created": float(item.get("created", 0.0)),
                "expires_at": float(item.get("expires_at", 0.0)),
                "revoked": bool(item.get("revoked", False)),
                "last_used": item.get("last_used"),
            }
    return out


def _hot_reload_enabled() -> bool:
    """跨进程热加载开关判定：config 常量优先，环境变量兜底，默认开启。"""
    val = getattr(config, "ACCESS_TOKEN_HOT_RELOAD_ENABLED", None)
    if val is None:
        val = os.environ.get("IRE_TOKEN_HOT_RELOAD", "1")
    return str(val).strip().lower() not in ("0", "false", "off", "no", "disabled")


class AccessTokenManager:
    """远程访问一次性令牌管理器（进程内单例 + json 文件持久化）。"""

    _instance: "AccessTokenManager | None" = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> "AccessTokenManager":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = AccessTokenManager()
            return cls._instance

    def __init__(self, store_path: Path | None = None) -> None:
        data_dir = getattr(config, "DATA_DIR", None)
        if data_dir is None:
            data_dir = config.PROJECT_ROOT / "data"
        self._store_path = store_path or (data_dir / "security" / "access_tokens.json")
        self._lock = threading.Lock()
        self._tokens: dict[str, dict[str, Any]] = {}
        # 存储文件签名 (mtime_ns, size)：跨进程热加载的变更检测依据
        self._store_sig: tuple[int, int] | None = None
        self._load()

    # ---------------------------------------------------------------- 路径/IO
    def store_path(self) -> Path:
        return self._store_path

    def _store_signature(self) -> tuple[int, int] | None:
        """令牌存储文件的 (mtime_ns, size) 签名；文件缺失返回 None。"""
        try:
            st = self._store_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _sync_from_disk_if_changed(self) -> bool:
        """跨进程热加载：磁盘文件变化时以磁盘为权威重建内存缓存。

        desktop_gui.py（GUI 进程）与 server.py（Web 服务进程）各自持有本单例
        的独立内存副本，一方写盘后另一方内存不会自动更新。此处按
        (mtime_ns, size) 签名检测变化并重建，使「GUI 生成令牌 -> 服务进程
        validate 通过」立即生效；开关关闭时直接返回（行为回到改造前）。
        文件缺失或解析失败时保持内存现状，不因坏文件清空有效令牌。
        """
        if not _hot_reload_enabled():
            return False
        sig = self._store_signature()
        if sig is None or sig == self._store_sig:
            return False
        with self._lock:
            sig = self._store_signature()
            if sig is None or sig == self._store_sig:
                return False
            try:
                raw = json.loads(self._store_path.read_text(encoding="utf-8"))
                fresh = _parse_tokens(raw)
            except Exception as exc:  # noqa: BLE001  保持内存现状
                _logger.warning("access token store 热加载失败(保持现状): %s", exc)
                return False
            self._tokens.clear()
            self._tokens.update(fresh)
            self._store_sig = sig
        _logger.info("access token store 热加载完成: %d 项（跨进程同步）",
                     len(fresh))
        return True

    def _load(self) -> None:
        try:
            if not self._store_path.exists():
                self._store_sig = None
                return
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
            for tok_id, rec in _parse_tokens(raw).items():
                self._tokens[tok_id] = rec
            self._store_sig = self._store_signature()
        except Exception as exc:  # noqa: BLE001  损坏文件不致命
            _logger.warning("access token store 读取失败: %s", exc)

    def _save(self) -> None:
        try:
            self._store_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"version": 1, "tokens": list(self._tokens.values())}
            tmp = self._store_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(self._store_path)
            # 自身写盘后同步签名，避免下一次入口重复重建
            self._store_sig = self._store_signature()
        except Exception as exc:  # noqa: BLE001
            _logger.warning("access token store 写入失败: %s", exc)

    def _audit(self, event: dict[str, Any]) -> None:
        """与 remote_guard 共享审计（data/remote_usage.jsonl）。"""
        try:
            from ..security import remote_guard as _rg
            _rg.log_usage(event)
        except Exception:  # noqa: BLE001  审计为旁路
            pass

    # ---------------------------------------------------------------- 操作
    def create(self, label: str = "web", ttl_seconds: int | None = None) -> dict[str, Any]:
        """生成一个访问令牌，返回含一次性明文 token 的记录。

        ttl_seconds=None 使用默认 30 分钟；明文只在本次返回，不落盘。
        """
        # 跨进程：先并入他进程写入的令牌，避免随后的 _save 全量覆盖丢失
        self._sync_from_disk_if_changed()
        ttl = DEFAULT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        if ttl < MIN_TTL_SECONDS:
            ttl = MIN_TTL_SECONDS
        tok_id = "at_" + secrets.token_hex(8)
        now = _now()
        with self._lock:
            # 4 位数字简版令牌；循环重抽避免与已有令牌碰撞
            while True:
                raw = f"{secrets.randbelow(10000):04d}"
                rh = _hash(raw)
                if not any(r.get("token_hash") == rh for r in self._tokens.values()):
                    break
            rec: dict[str, Any] = {
                "id": tok_id,
                "token_hash": rh,
                "label": str(label or "web")[:40],
                "created": now,
                "expires_at": now + ttl,
                "revoked": False,
                "last_used": None,
            }
            self._tokens[tok_id] = rec
            self._save()
        self._audit({
            "event": "access_token_created",
            "token_id": tok_id,
            "label": rec["label"],
            "ttl": ttl,
        })
        _logger.info("access token created: %s ttl=%ss", tok_id, ttl)
        return {
            "ok": True,
            "id": tok_id,
            "token": raw,
            "label": rec["label"],
            "created": rec["created"],
            "expires_at": rec["expires_at"],
            "ttl_seconds": ttl,
        }

    def validate(self, token: str) -> dict[str, Any]:
        """校验令牌。成功返回 ok=True + 记录；失败返回原因，不影响其它令牌。"""
        token = (token or "").strip()
        if not token:
            return {"ok": False, "reason": "missing", "token_id": None}
        # 跨进程热加载：他进程（如桌面 GUI）刚写入的令牌在此立即可见
        self._sync_from_disk_if_changed()
        token_hash = _hash(token)
        with self._lock:
            hit = next((r for r in self._tokens.values()
                        if r.get("token_hash") == token_hash), None)
            if hit is None:
                self._audit({"event": "access_token_denied",
                             "reason": "not_found", "token_id": None})
                return {"ok": False, "reason": "not_found", "token_id": None}
            if hit.get("revoked"):
                self._audit({"event": "access_token_denied",
                             "reason": "revoked", "token_id": hit["id"]})
                return {"ok": False, "reason": "revoked", "token_id": hit["id"]}
            if float(hit.get("expires_at", 0.0)) <= _now():
                self._tokens.pop(hit["id"], None)
                self._save()
                self._audit({"event": "access_token_denied",
                             "reason": "expired", "token_id": hit["id"]})
                return {"ok": False, "reason": "expired", "token_id": hit["id"]}
            hit["last_used"] = _now()
            self._save()
        return {"ok": True, "reason": "ok", "token_id": hit["id"],
                "expires_at": hit.get("expires_at"),
                "label": hit.get("label", "")}

    def revoke(self, token_or_id: str) -> bool:
        """撤销指定令牌（支持明文或 id）。返回是否找到并撤销。"""
        key = (token_or_id or "").strip()
        if not key:
            return False
        # 跨进程热加载：他进程创建的令牌也能按 id/明文撤销
        self._sync_from_disk_if_changed()
        token_hash = _hash(key) if not key.startswith("at_") else None
        with self._lock:
            target_id: str | None = None
            if token_hash is not None:
                hit = next((r for r in self._tokens.values()
                            if r.get("token_hash") == token_hash), None)
                if hit is not None:
                    target_id = hit["id"]
            elif key in self._tokens:
                target_id = key
            if target_id is None:
                return False
            self._tokens.pop(target_id, None)
            self._save()
        self._audit({"event": "access_token_revoked", "token_id": target_id})
        _logger.info("access token revoked: %s", target_id)
        return True

    def revoke_all(self) -> int:
        """撤销全部令牌（清除内存与磁盘）。返回撤销数量。"""
        with self._lock:
            n = len(self._tokens)
            self._tokens.clear()
            self._save()
        self._audit({"event": "access_token_revoked_all", "count": n})
        _logger.info("access tokens revoked all: %d", n)
        return n

    def list_tokens(self, public: bool = True) -> list[dict[str, Any]]:
        """列出令牌（脱敏，不含哈希与明文）。expired/revoked 不返回。"""
        # 跨进程热加载：桌面端/服务端任一侧写盘后，列表与 active_count 均同步
        self._sync_from_disk_if_changed()
        now = _now()
        out: list[dict[str, Any]] = []
        with self._lock:
            for rec in self._tokens.values():
                if rec.get("revoked"):
                    continue
                if float(rec.get("expires_at", 0.0)) <= now:
                    continue
                out.append({
                    "id": rec["id"],
                    "label": rec.get("label", ""),
                    "created": rec.get("created"),
                    "expires_at": rec.get("expires_at"),
                    "last_used": rec.get("last_used"),
                })
        out.sort(key=lambda r: float(r.get("expires_at", 0.0)))
        return out

    def active_count(self) -> int:
        """当前有效令牌数量。"""
        return len(self.list_tokens())


def generate(label: str = "web", ttl_seconds: int | None = None) -> dict[str, Any]:
    """便捷函数：生成令牌。"""
    return AccessTokenManager.get_instance().create(label=label,
                                                    ttl_seconds=ttl_seconds)
