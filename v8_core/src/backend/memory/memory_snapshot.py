"""P4-a 记忆快照底座（Base only，未挂任何调用点）。

职责（仅底座，不含演化逻辑）：
  1. 生成快照：把活库 memory\\knowledge_graph.db 用 SQLite 在线备份 API 复制为
     memory\\snapshots\\kg_<时间戳>.db（只读源库、不锁写、不改源库一个字节），
     并登记条目（manifest.json）。
  2. 列举快照：读 manifest.json（缺失时回退扫目录），按时间倒序返回。
  3. 保留份数：prune_snapshots() 只保留最新 N 份（默认 config.MEMORY_P4_SNAPSHOT_KEEP
     = 10），多余的本模块产物才清理；清理范围严格限定在 memory\\snapshots 目录内
     且文件名形如 kg_*.db 的文件，绝不触碰源库、既有表数据与其他任何文件。

开关与安全约定：
  * 总闸 config.MEMORY_P4_SNAPSHOT_ENABLED 默认 False 时，create_snapshot()
    直接返回 skipped，不落任何文件（force=True 仅供自检/手工操作）。
  * 本模块为纯底座：模块内无任何 import 反向依赖，且当前工程无任何调用点。
  * 回滚：置开关为 False 并删除本文件即可；已落快照在 memory\\snapshots 下，
    由用户自行决定是否保留。

对应开关（backend/config.py，P4 区块）：
  MEMORY_P4_ENABLED / MEMORY_P4_SNAPSHOT_ENABLED / MEMORY_P4_SNAPSHOT_KEEP
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Optional
__all__ = ["snapshot_enabled", "keep_count", "create_snapshot", "list_snapshots", "latest_snapshot", "prune_snapshots", "verify_snapshot"]

try:  # 包内相对导入优先，兜底绝对导入（独立脚本/自测场景）
    from .. import config
except Exception:  # noqa: BLE001
    import backend.config as config

logger = logging.getLogger(__name__)

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "memory", "knowledge_graph.db")
SNAPSHOT_DIR = os.path.join(BASE_DIR, "memory", "snapshots")
MANIFEST_NAME = "manifest.json"
_SNAPSHOT_RE = re.compile(r"^kg_[A-Za-z0-9_\-]+\.db$")
_SIDECAR_RE = re.compile(r"^kg_[A-Za-z0-9_\-]+\.db(-wal|-shm)$")
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _flag(name: str, default: Any = False) -> Any:
    """读取 config 开关；缺键时返回 default（旧配置兼容，不报错）。"""
    return getattr(config, name, default)


def snapshot_enabled() -> bool:
    """快照总闸状态（默认 False = 不落任何文件）。"""
    return bool(_flag("MEMORY_P4_SNAPSHOT_ENABLED", False))


def keep_count() -> int:
    """保留份数（默认 10，最小 1，防误配为 0/负数导致清空）。"""
    try:
        n = int(_flag("MEMORY_P4_SNAPSHOT_KEEP", 10))
    except Exception:  # noqa: BLE001
        n = 10
    return max(1, n)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _stamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S", time.localtime())


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _manifest_path() -> str:
    return os.path.join(SNAPSHOT_DIR, MANIFEST_NAME)


def _load_manifest() -> list:
    path = _manifest_path()
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("快照底座：manifest 解析失败（按空处理）: %s", exc)
        return []


def _save_manifest(entries: list) -> None:
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    tmp = _manifest_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _manifest_path())


def _in_snapshot_dir(path: str) -> bool:
    """路径必须落在 SNAPSHOT_DIR 内，且是本模块产物命名（kg_*.db / 其 -wal、-shm）。"""
    try:
        real_dir = os.path.abspath(SNAPSHOT_DIR)
        real = os.path.abspath(path)
        if os.path.commonpath([real_dir, real]) != real_dir:
            return False
    except Exception:  # noqa: BLE001
        return False
    name = os.path.basename(real)
    return bool(_SNAPSHOT_RE.match(name) or _SIDECAR_RE.match(name))


def _counts(db_file: str) -> dict:
    """只读统计（表缺失一律记 0，不抛错）。"""
    out = {"entry_count": 0, "entity_count": 0, "relation_count": 0}
    targets = {"memory_entries": "entry_count", "entities": "entity_count",
               "relations": "relation_count"}
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % db_file.replace("\\", "/"),
                               uri=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("快照底座：统计连接失败: %s", exc)
        return out
    try:
        for table, key in targets.items():
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM %s" % table).fetchone()
                out[key] = int(row[0]) if row else 0
            except Exception:  # noqa: BLE001
                out[key] = 0
    finally:
        conn.close()
    return out


def _open_source(db_file: str) -> sqlite3.Connection:
    """以只读优先方式打开源库；只读失败时回落常规连接（仍不写数据）。"""
    try:
        return sqlite3.connect(
            "file:%s?mode=ro" % db_file.replace("\\", "/"), uri=True)
    except Exception:  # noqa: BLE001
        return sqlite3.connect(db_file)


# ---------------------------------------------------------------------------
# 1) 生成快照
# ---------------------------------------------------------------------------
def create_snapshot(reason: str = "manual", note: str = "",
                    db_path: Optional[str] = None,
                    keep: Optional[int] = None,
                    force: bool = False) -> dict:
    """生成一份活库快照，并（可选）按保留份数清理旧快照。

    * 开关关闭（MEMORY_P4_SNAPSHOT_ENABLED=False）且 force=False → 直接跳过，
      返回 {"created": False, "skipped": True, ...}，不落任何文件。
    * force=True 仅供自检/手工操作使用（本轮 P4-a 自检即用此路径）。
    * 生成方式：SQLite backup API（在线一致快照），先写 .tmp 再 os.replace
      原子落盘；源库全程只读，不修改源库任何数据。
    返回 dict：created / skipped / snapshot_id / path / sha256 / file_size / counts。
    """
    if not force and not snapshot_enabled():
        return {"created": False, "skipped": True,
                "reason": "MEMORY_P4_SNAPSHOT_ENABLED=False"}
    src = db_path or DEFAULT_DB_PATH
    if not os.path.isfile(src):
        return {"created": False, "skipped": False, "error": "源库不存在: %s" % src}
    with _LOCK:
        try:
            os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        except Exception as exc:  # noqa: BLE001
            return {"created": False, "skipped": False,
                    "error": "快照目录创建失败: %s" % exc}
        snap_id = "kg_%s" % _stamp()
        final_path = os.path.join(SNAPSHOT_DIR, snap_id + ".db")
        seq = 1
        while os.path.exists(final_path):
            seq += 1
            snap_id = "kg_%s_%d" % (_stamp(), seq)
            final_path = os.path.join(SNAPSHOT_DIR, snap_id + ".db")
        tmp_path = final_path + ".tmp"
        try:
            conn_src = _open_source(src)
            try:
                conn_dst = sqlite3.connect(tmp_path)
                try:
                    conn_src.backup(conn_dst)
                    # 快照落地后脱离 WAL 模式：否则会带出空的 -wal / -shm 伴生
                    # 文件，且只读打开时需要额外的共享内存，冻结件不便迁移。
                    try:
                        conn_dst.execute("PRAGMA journal_mode=DELETE")
                    except Exception:  # noqa: BLE001
                        pass
                finally:
                    conn_dst.close()
            finally:
                conn_src.close()
            os.replace(tmp_path, final_path)
        except Exception as exc:  # noqa: BLE001
            for p in (tmp_path, tmp_path + "-wal", tmp_path + "-shm"):
                try:
                    if os.path.isfile(p):
                        os.remove(p)
                except Exception:  # noqa: BLE001
                    pass
            logger.warning("快照底座：生成失败: %s", exc)
            return {"created": False, "skipped": False, "error": str(exc)}
        info = {"snapshot_id": snap_id, "created_at": _now(), "reason": reason,
                "note": note, "path": final_path,
                "file_size": os.path.getsize(final_path),
                "sha256": _sha256(final_path), "source_db": src,
                "status": "active"}
        info.update(_counts(final_path))
        entries = _load_manifest()
        entries.append(info)
        try:
            _save_manifest(entries)
        except Exception as exc:  # noqa: BLE001
            logger.warning("快照底座：manifest 写入失败（快照文件已生成）: %s", exc)
        pruned = prune_snapshots(keep=keep) if keep is None or keep > 0 else {
            "removed": [], "kept": len(entries)}
        out = dict(info)
        out.update({"created": True, "skipped": False, "pruned": pruned})
        return out


# ---------------------------------------------------------------------------
# 2) 列举快照
# ---------------------------------------------------------------------------
def list_snapshots(verify: bool = False) -> list:
    """按时间倒序列出快照（manifest 优先，缺失/为空时回退扫目录）。

    verify=True 时对每份快照补 integrity_check 与 sha256 是否一致。
    """
    entries = _load_manifest()
    if not entries:
        entries = []
        if os.path.isdir(SNAPSHOT_DIR):
            for name in os.listdir(SNAPSHOT_DIR):
                if not _SNAPSHOT_RE.match(name):
                    continue
                path = os.path.join(SNAPSHOT_DIR, name)
                item = {"snapshot_id": name[:-3], "path": path,
                        "created_at": time.strftime(
                            "%Y-%m-%d %H:%M:%S",
                            time.localtime(os.path.getmtime(path))),
                        "file_size": os.path.getsize(path), "reason": "scan",
                        "note": ""}
                item.update(_counts(path))
                entries.append(item)
    out = []
    for item in entries:
        row = dict(item)
        row["exists"] = os.path.isfile(str(row.get("path", "")))
        if verify and row["exists"]:
            row["verify"] = verify_snapshot(str(row["path"]),
                                            expect_sha256=row.get("sha256"))
        out.append(row)
    out.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return out


def latest_snapshot() -> Optional[dict]:
    """最新一份快照信息；无快照返回 None。"""
    rows = list_snapshots()
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# 3) 保留份数（清理旧快照）
# ---------------------------------------------------------------------------
def prune_snapshots(keep: Optional[int] = None, dry_run: bool = False) -> dict:
    """只保留最新 keep 份快照（默认 config.MEMORY_P4_SNAPSHOT_KEEP=10）。

    安全边界：仅清理 memory\\snapshots 内、文件名匹配 kg_*.db 的本模块产物；
    源库、其他文件、目录外路径一律不碰。keep 最小 1（防误配清空）。
    dry_run=True 只报告将删除的清单，不动文件。
    """
    n = keep_count() if keep is None else max(1, int(keep))
    rows = list_snapshots()
    rows.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    removed, skipped, survivors = [], [], []
    for idx, row in enumerate(rows):
        path = str(row.get("path", ""))
        if idx < n:
            survivors.append(path)
            continue
        if not _in_snapshot_dir(path):
            skipped.append({"path": path, "why": "不在快照目录准入集合内"})
            continue
        if not os.path.isfile(path):
            skipped.append({"path": path, "why": "文件不存在"})
            continue
        if dry_run:
            removed.append(path)
            continue
        try:
            os.remove(path)
            removed.append(path)
            for p in (path + "-wal", path + "-shm"):
                try:
                    if os.path.isfile(p) and _in_snapshot_dir(p):
                        os.remove(p)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            skipped.append({"path": path, "why": "删除失败: %s" % exc})
    if removed and not dry_run:
        kept_paths = set(survivors) | {str(s.get("path", ""))
                                       for s in skipped if s.get("path")}
        entries = [e for e in _load_manifest()
                   if str(e.get("path", "")) in kept_paths]
        try:
            _save_manifest(entries)
        except Exception as exc:  # noqa: BLE001
            logger.warning("快照底座：manifest 清理失败: %s", exc)
    return {"keep": n, "dry_run": bool(dry_run), "total": len(rows),
            "removed": removed, "skipped": skipped,
            "kept": survivors}


# ---------------------------------------------------------------------------
# 4) 校验（自检/人工核对用）
# ---------------------------------------------------------------------------
def verify_snapshot(path: str, expect_sha256: Optional[str] = None) -> dict:
    """校验快照文件：存在性 / integrity_check / sha256 / 三表计数。"""
    out: dict = {"path": path, "exists": os.path.isfile(path)}
    if not out["exists"]:
        return out
    out.update(_counts(path))
    out["file_size"] = os.path.getsize(path)
    try:
        out["sha256"] = _sha256(path)
    except Exception as exc:  # noqa: BLE001
        out["sha256"] = ""
        out["error"] = "sha256 计算失败: %s" % exc
    if expect_sha256:
        out["sha256_match"] = (out.get("sha256") == expect_sha256)
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path.replace("\\", "/"),
                               uri=True)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            out["integrity_check"] = str(row[0]) if row else "unknown"
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        out["integrity_check"] = "error: %s" % exc
    return out
