# -*- coding: utf-8 -*-
"""wgh_artifact.py —— WGH-Artifact 产物协议操作库（阶段一 · 增量模块）

对应方案 §4.1 统一产物协议 WGH-Artifact：
  schema_version + artifact_type(四类) + artifact_id + version + parent_artifact_id
  + origin + generated_by + content + tests + rollback + status。

存放：sandbox/wgh_artifacts/<artifact_id>/；合入后归档 backup/wgh_deploy_<ts>/。
本模块为子系统独立协议层，不依赖主系统在线；新增技能/插件/补丁免改核心代码，
合入动作由阶段二 wgh_deploy.py 走 dynamic_registry 底座。

兼容性：纯增量模块，不改任何既有接口；回滚 = 删除本文件 + 删除 sandbox/wgh_artifacts。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil

from datetime import datetime
from pathlib import Path
__all__ = ["now_str", "ts_compact", "load_schema", "sha256_of", "build_artifact", "validate_artifact", "artifact_dir", "save_artifact", "load_artifact", "list_artifacts", "next_version", "archive_deployed"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]          # backend/training → 工程根
ARTIFACTS_ROOT = PROJECT_ROOT / "sandbox" / "wgh_artifacts"
SCHEMA_DIR = ARTIFACTS_ROOT / "schema"
# [FIX-20261113-BACKUP] 备份统一落 D 盘；可用 V8_BACKUP_ROOT 覆盖。
_BACKUP_HOME = Path(os.environ.get("V8_BACKUP_ROOT", r"D:\IRE-AGI_V8_Backup"))
BACKUP_ROOT = _BACKUP_HOME / "artifacts"
SCHEMA_FILE = SCHEMA_DIR / "wgh_artifact_schema_v1.json"

ARTIFACT_TYPES = ("skill", "plugin", "patch", "weights")
STATUS_FLOW = ("draft", "testing", "approved", "deployed")
ORIGIN_PATTERN = re.compile(r"^wgh-sub-(file|system|app|browser|search|main|system_ops|code_dev|data_eng|network_sec|knowledge_mgmt|auto_test)$")
ID_PATTERN = re.compile(r"^wgh_(skill|plugin|patch|weights)_\d{8}_[a-z0-9_]+$")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ts_compact() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def load_schema() -> dict:
    """读取协议 schema（缺失时返回内置最小骨架）。"""
    if SCHEMA_FILE.exists():
        try:
            return json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {"schema_version": 1, "artifact_type": list(ARTIFACT_TYPES)}


def sha256_of(path: str | Path) -> str:
    """计算文件 SHA256（用于 rollback.sha256_before）。"""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return ""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_artifact(artifact_type: str, artifact_id: str, origin: str,
                   generated_by: str, content: dict, tests: list | None = None,
                   version: int = 1, parent_artifact_id: str | None = None,
                   status: str = "draft", rollback: dict | None = None,
                   quality: dict | None = None) -> dict:
    """构造一个符合协议的 WGH-Artifact 字典（不落盘）。"""
    if artifact_type not in ARTIFACT_TYPES:
        raise ValueError(f"非法 artifact_type: {artifact_type}，允许 {ARTIFACT_TYPES}")
    if not ID_PATTERN.match(artifact_id):
        raise ValueError(f"非法 artifact_id: {artifact_id}，须匹配 {ID_PATTERN.pattern}")
    if not ORIGIN_PATTERN.match(origin):
        raise ValueError(f"非法 origin: {origin}，须为 wgh-sub-<domain>")
    if status not in STATUS_FLOW:
        raise ValueError(f"非法 status: {status}，允许 {STATUS_FLOW}")
    return {
        "schema_version": 1,
        "artifact_type": artifact_type,
        "artifact_id": artifact_id,
        "version": int(version),
        "parent_artifact_id": parent_artifact_id,
        "origin": origin,
        "generated_by": generated_by,
        "content": content or {},
        "tests": tests or [],
        "rollback": rollback or {"backup_path": "", "sha256_before": ""},
        "status": status,
        "quality": quality,
        "created_at": now_str(),
        "updated_at": now_str(),
    }


def validate_artifact(art: dict) -> tuple[bool, list[str]]:
    """校验产物协议字段，返回 (是否通过, 问题列表)。"""
    problems: list[str] = []
    required = ("schema_version", "artifact_type", "artifact_id", "version",
                "parent_artifact_id", "origin", "generated_by", "content",
                "tests", "rollback", "status")
    for key in required:
        if key not in art:
            problems.append(f"缺少必填字段: {key}")
    if art.get("artifact_type") not in ARTIFACT_TYPES:
        problems.append(f"artifact_type 非法: {art.get('artifact_type')}")
    if not ID_PATTERN.match(str(art.get("artifact_id", ""))):
        problems.append(f"artifact_id 非法: {art.get('artifact_id')}")
    if art.get("status") not in STATUS_FLOW:
        problems.append(f"status 非法: {art.get('status')}")
    return (len(problems) == 0, problems)


def artifact_dir(artifact_id: str) -> Path:
    """产物存放目录 sandbox/wgh_artifacts/<artifact_id>/。"""
    return ARTIFACTS_ROOT / artifact_id


def save_artifact(art: dict, overwrite: bool = False) -> Path:
    """产物落盘 sandbox/wgh_artifacts/<artifact_id>/manifest.json。"""
    ok, problems = validate_artifact(art)
    if not ok:
        raise ValueError("产物协议校验失败: " + "; ".join(problems))
    d = artifact_dir(art["artifact_id"])
    d.mkdir(parents=True, exist_ok=True)
    manifest = d / "manifest.json"
    if manifest.exists() and not overwrite:
        raise FileExistsError(f"产物已存在: {manifest}（请使用 version 迭代或 overwrite=True）")
    manifest.write_text(json.dumps(art, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def load_artifact(artifact_id: str) -> dict | None:
    """读取产物 manifest；不存在返回 None。"""
    manifest = artifact_dir(artifact_id) / "manifest.json"
    if not manifest.exists():
        return None
    try:
        return json.loads(manifest.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None


def list_artifacts(status: str | None = None, artifact_type: str | None = None) -> list[dict]:
    """列出全部产物（可按 status / artifact_type 过滤）。"""
    out: list[dict] = []
    if not ARTIFACTS_ROOT.exists():
        return out
    for d in sorted(ARTIFACTS_ROOT.iterdir()):
        if not d.is_dir():
            continue
        manifest = d / "manifest.json"
        if not manifest.exists():
            continue
        try:
            art = json.loads(manifest.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if status and art.get("status") != status:
            continue
        if artifact_type and art.get("artifact_type") != artifact_type:
            continue
        out.append(art)
    out.sort(key=lambda a: (a.get("status", ""), a.get("artifact_id", "")))
    return out


def next_version(artifact_id: str, parent_artifact_id: str | None = None) -> int:
    """计算下一版本号：同一 artifact_id 已存在则 +1，否则 1。"""
    arts = [a for a in list_artifacts() if a.get("artifact_id") == artifact_id]
    if not arts:
        return 1
    return max(int(a.get("version", 1) or 1) for a in arts) + 1


def archive_deployed(artifact_id: str) -> str:
    """合入归档：将产物副本复制到 backup/wgh_deploy_<ts>/<artifact_id>/，返回归档目录。"""
    src = artifact_dir(artifact_id)
    if not src.exists():
        raise FileNotFoundError(f"产物目录不存在: {src}")
    ts = ts_compact()
    dst = BACKUP_ROOT / f"wgh_deploy_{ts}" / artifact_id
    if dst.exists():
        dst = BACKUP_ROOT / f"wgh_deploy_{ts}_{artifact_id}"
    shutil.copytree(src, dst)
    return str(dst)


if __name__ == "__main__":
    # 独立自检：构造最小合法产物并校验
    demo = build_artifact(
        artifact_type="skill",
        artifact_id="wgh_skill_20261011_demo_check",
        origin="wgh-sub-file",
        generated_by="wgh_artifact_selftest",
        content={"name": "demo_skill", "description": "协议自检"},
        tests=["selftest_demo.py"],
    )
    ok, problems = validate_artifact(demo)
    print(json.dumps({"validate_ok": ok, "problems": problems,
                      "schema_file": str(SCHEMA_FILE)}, ensure_ascii=False))
