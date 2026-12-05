# -*- coding: utf-8 -*-
"""wgh_deploy.py —— WGH 子系统 approved 产物自动部署合入（阶段二 · 增量模块）

对应《IRE-AGI_V8_WGH子系统独立训练演化闭环方案》§4.5 / §7：
  读取 approved 产物 → 按类型部署合入：
    - skill  ：走 merge_skills 受控合并（去重不覆盖 + 原子写 + 来源标注，替代人工 --apply）
    - plugin ：复制到 backend/plugins/ 与 backend/tools/plugins/（plugin_loader 自动发现目录）
    - patch  ：走 self_iteration.deploy_patch 备份 + 原子落盘 + 写后复核 + 回滚预案
    - weights：登记权重路径 memory/wgh_weights_registry.json 供主系统按需加载
  部署后：
    - 接入 WGH-Artifact 版本树（data/wgh_artifacts_registry.json）：
      version + parent_artifact_id 记录；相同 artifact_type+artifact_id 冲突时以
      generated_by 最早者（created_at 更早）胜出，其余标记 conflict 进入人工仲裁；
    - 触发 integrity_guard 基线吸收（mark_self_write + _absorb basis=wgh_deploy），
      并写审计 logs/wgh_deploy_audit.jsonl；
    - 产物副本归档 backup/wgh_deploy_<ts>/（archive_deployed）。

兼容性：纯增量模块；合入全部走既有 deploy_patch / merge_skills / integrity_guard
通道，不新建破坏性通道；新增能力经 dynamic_registry 底座注册，不改核心代码。
回滚 = 删除本文件（已合入文件按 deploy 审计中的备份恢复）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys

from datetime import datetime
from pathlib import Path
__all__ = ["load_version_tree", "save_version_tree", "record_deployment", "mark_manifest_conflict", "deploy_skill", "deploy_plugin", "deploy_patch", "deploy_weights", "absorb_baseline", "write_audit", "deploy_artifact", "main"]

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

PROJECT_ROOT = Path(__file__).resolve().parents[2]   # backend/training → 工程根
BACKEND = PROJECT_ROOT / "backend"
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(BACKEND))

try:
    from backend.training import wgh_artifact as WA
except Exception:  # noqa: BLE001
    import wgh_artifact as WA

try:
    from backend import config
except Exception:  # noqa: BLE001
    config = None


def _cfg(name: str, default):
    try:
        return getattr(config, name, default)
    except Exception:  # noqa: BLE001
        return default


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts_compact() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


# ----------------------------------------------------------------------
# 路径常量
# ----------------------------------------------------------------------
def _skills_dir() -> Path:
    try:
        return PROJECT_ROOT / str(config.SKILLS_DIR)
    except Exception:  # noqa: BLE001
        return PROJECT_ROOT / "skills"


def _main_library() -> Path:
    return PROJECT_ROOT / "memory" / "skills_library.json"


def _plugin_dirs() -> list[Path]:
    dirs = []
    for attr in ("DYNAMIC_PLUGIN_DIR", "PLUGIN_DIR"):
        try:
            v = getattr(config, attr, "")
            if v:
                p = Path(v)
                if not p.is_absolute():
                    p = PROJECT_ROOT / p
                dirs.append(p)
        except Exception:  # noqa: BLE001
            pass
    seen = set()
    out = []
    for p in dirs:
        k = str(p).lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out or [PROJECT_ROOT / "backend" / "tools" / "plugins",
                   PROJECT_ROOT / "backend" / "plugins"]


def _version_tree() -> Path:
    return PROJECT_ROOT / "data" / "wgh_artifacts_registry.json"


def _weights_registry() -> Path:
    return PROJECT_ROOT / "memory" / "wgh_weights_registry.json"


def _audit_log() -> Path:
    return PROJECT_ROOT / "logs" / "wgh_deploy_audit.jsonl"


# [FIX-20261113-BACKUP] 备份统一落 D 盘，不再堆在 C 盘系统盘项目内。
_BACKUP_HOME = Path(os.environ.get("V8_BACKUP_ROOT", r"D:\IRE-AGI_V8_Backup"))

def _backup_root() -> Path:
    return _BACKUP_HOME / "deploy"


# ----------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------
def _read_json(path: Path, default):
    try:
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")


# ----------------------------------------------------------------------
# 版本树 + 冲突仲裁
# ----------------------------------------------------------------------
def load_version_tree() -> dict:
    vt = _read_json(_version_tree(), {"schema_version": 1, "nodes": []})
    if not isinstance(vt, dict) or "nodes" not in vt:
        vt = {"schema_version": 1, "nodes": []}
    return vt


def save_version_tree(vt: dict) -> None:
    _write_json(_version_tree(), vt)


def record_deployment(art: dict, *, status: str = "deployed", archive_dir: str = "",
                      dry_run: bool = False) -> dict:
    """记录版本树节点；冲突仲裁返回 dict。dry_run=True 只预览不落库。"""
    vt = load_version_tree()
    nodes = vt["nodes"]
    atype = art.get("artifact_type")
    aid = art.get("artifact_id")
    created_at = art.get("created_at") or art.get("updated_at") or _now_iso()
    gen_by = str(art.get("generated_by") or "")
    cur = next((n for n in nodes
                if n.get("artifact_type") == atype and n.get("artifact_id") == aid),
               None)
    if cur is None:
        new_node = {
            "artifact_id": aid, "artifact_type": atype,
            "version": art.get("version", 1),
            "parent_artifact_id": art.get("parent_artifact_id"),
            "generated_by": gen_by, "created_at": created_at,
            "status": status, "deployed_at": _now_iso(),
            "archive_dir": archive_dir,
        }
        if not dry_run:
            nodes.append(new_node)
            save_version_tree(vt)
        return {"arbitrated": "new", "status": status, "node": new_node}
    # 冲突：相同 artifact_type + artifact_id 已存在
    if cur.get("status") in ("conflict", "pending"):
        # 已有记录本身处于 conflict（未合入）或 pending（dry-run 预览残留）→
        # 新产物视为再次提交 → 允许部署
        cur.update({"version": art.get("version", cur.get("version", 1)),
                    "parent_artifact_id": art.get("parent_artifact_id"),
                    "generated_by": gen_by, "created_at": created_at,
                    "status": status, "deployed_at": _now_iso(),
                    "archive_dir": archive_dir})
        if not dry_run:
            save_version_tree(vt)
        return {"arbitrated": "retry_after_conflict", "status": status, "node": cur}
    # 时间最早者胜出（created_at 更早 = generated_by 更早的迭代产物）
    cur_ts = cur.get("created_at") or ""
    new_ts = created_at
    if new_ts < cur_ts:
        cur["status"] = "conflict"
        cur["conflict_at"] = _now_iso()
        new_node = {
            "artifact_id": aid, "artifact_type": atype,
            "version": art.get("version", 1),
            "parent_artifact_id": art.get("parent_artifact_id"),
            "generated_by": gen_by, "created_at": created_at,
            "status": status, "deployed_at": _now_iso(),
            "archive_dir": archive_dir,
        }
        if not dry_run:
            nodes.append(new_node)
            save_version_tree(vt)
        return {"arbitrated": "newer_wins", "status": status,
                "demoted": cur, "node": new_node}
    # 已有记录更早 → 新产物打回 conflict，进入人工仲裁（落库保留仲裁记录）
    new_node = {
        "artifact_id": aid, "artifact_type": atype,
        "version": art.get("version", 1),
        "parent_artifact_id": art.get("parent_artifact_id"),
        "generated_by": gen_by, "created_at": created_at,
        "status": "conflict", "conflict_at": _now_iso(),
        "conflict_reason": f"相同 {atype}/{aid} 已有 {cur.get('generated_by')} 更早产出",
    }
    if not dry_run:
        nodes.append(new_node)
        save_version_tree(vt)
    return {"arbitrated": "conflict_manual", "status": "conflict",
            "winner": cur, "loser": aid, "node": new_node,
            "note": f"相同 {atype}/{aid} 已有 {cur.get('generated_by')} 更早产出，"
                    "按'generated_by 最早者胜出'规则新产物标记 conflict，待人工仲裁"}


def mark_manifest_conflict(art: dict) -> None:
    art["conflict"] = True
    art["updated_at"] = _now_iso()
    try:
        WA.save_artifact(art, overwrite=True)
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------------
# 部署器：skill / plugin / patch / weights
# ----------------------------------------------------------------------
def deploy_skill(art: dict, dry_run: bool = False) -> dict:
    """skill：走 merge_skills 受控合并（去重不覆盖 + 原子写 + 来源标注）。"""
    sys.path.insert(0, str(PROJECT_ROOT / "sandbox" / "recursive_evolution"))
    from merge_skills import _load_existing_names, _atomic_write_json, _safe_filename

    content = art.get("content") or {}
    name = str(content.get("name") or art.get("artifact_id") or "")
    desc = str(content.get("description") or "")
    prompt = str(content.get("prompt") or (f"{name}: {desc}" if desc else name))
    skill = {"name": name, "description": desc, "prompt": prompt,
             "score": 1.0, "updated_at": _now_iso(),
             "source": "wgh_subsystem", "artifact_id": art.get("artifact_id")}

    skills_dir = _skills_dir()
    library_path = _main_library()
    existing = _load_existing_names(skills_dir, library_path)
    if name in existing:
        return {"status": "preserved_duplicate",
                "detail": f"技能 '{name}' 已存在于主库，受控合并跳过（绝不覆盖）",
                "skill_name": name}
    if dry_run:
        return {"status": "dry_run", "skill_name": name, "skill_file": str(skills_dir / f"{_safe_filename(name)}.json")}
    target = skills_dir / f"{_safe_filename(name)}.json"
    _atomic_write_json(target, skill)
    # 追加 skills_library.json（name 去重）
    lib = _read_json(library_path, [])
    if isinstance(lib, list):
        names = {str(it.get("name", "")) for it in lib if isinstance(it, dict)}
        if name not in names:
            lib.append({"name": name, "description": desc,
                        "source": "wgh_subsystem",
                        "experience_source": art.get("artifact_id")})
            _atomic_write_json(library_path, lib)
    return {"status": "deployed", "skill_name": name, "skill_file": str(target),
            "merged_via": "merge_skills 受控合并"}


def deploy_plugin(art: dict, dry_run: bool = False) -> dict:
    """plugin：复制到 plugin_loader 自动发现目录（backend/plugins/ + backend/tools/plugins/）。"""
    content = art.get("content") or {}
    files = list(content.get("files") or [])
    if not files:
        return {"status": "failed", "detail": "插件产物缺少 content.files"}
    deployed_to = []
    for dst in _plugin_dirs():
        dst.mkdir(parents=True, exist_ok=True)
        for f in files:
            src = Path(f)
            if not src.exists():
                return {"status": "failed", "detail": f"插件源文件缺失: {src}"}
            if not dry_run:
                shutil.copy2(src, dst / src.name)
            deployed_to.append(str(dst / src.name))
    return {"status": "dry_run" if dry_run else "deployed",
            "detail": "复制到 plugin_loader 自动发现目录",
            "deployed_files": deployed_to}


def _deploy_patch_fallback(art: dict, dry_run: bool = False) -> dict:
    """兜底安全落盘通道：备份 → 原子写 → py_compile 复核 → 失败回滚预案。"""
    content = art.get("content") or {}
    target = Path(str(content.get("target") or ""))
    new_text = str(content.get("new_text") or "")
    if not new_text and content.get("files"):
        f0 = Path(str(content["files"][0]))
        if f0.exists():
            new_text = f0.read_text(encoding="utf-8", errors="replace")
    if not target or not new_text:
        return {"status": "failed", "detail": "补丁缺少 target/new_text"}
    if dry_run:
        return {"status": "dry_run", "detail": f"目标: {target}"}
    backup_file = ""
    if target.exists():
        backup_file = str(PROJECT_ROOT / "backup" / f"wgh_patch_{_ts_compact()}_{target.name}.bak")
        Path(backup_file).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, backup_file)
    try:
        tmp = target.with_name(f".{target.name}.wgh_tmp_{_ts_compact()}")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, target)
        # 写后复核
        try:
            compile(target.read_text(encoding="utf-8", errors="replace"), str(target), "exec")
        except SyntaxError as exc:
            if backup_file:
                shutil.copy2(backup_file, target)
            return {"status": "failed", "detail": f"写后编译复核失败，已回滚: {exc}",
                    "backup_file": backup_file, "rolled_back": True}
        return {"status": "deployed", "detail": f"目标: {target}（fallback 安全通道）",
                "backup_file": backup_file, "rolled_back": False}
    except Exception as exc:  # noqa: BLE001
        if backup_file:
            try:
                shutil.copy2(backup_file, target)
            except Exception:  # noqa: BLE001
                pass
        return {"status": "failed", "detail": f"落盘异常并尝试回滚: {exc}",
                "backup_file": backup_file}


def deploy_patch(art: dict, dry_run: bool = False) -> dict:
    """patch：复用 self_iteration.SelfIterationEngine.deploy_patch（备份+落盘+回滚预案）。"""
    content = art.get("content") or {}
    target = str(content.get("target") or "")
    new_text = str(content.get("new_text") or "")
    if not new_text and content.get("files"):
        f0 = Path(str(content["files"][0]))
        if f0.exists():
            new_text = f0.read_text(encoding="utf-8", errors="replace")
    if not target or not new_text:
        return {"status": "failed", "detail": "补丁缺少 target/new_text"}
    if dry_run:
        return {"status": "dry_run", "detail": f"目标: {target}"}
    try:
        from backend.evolution.self_iteration import SelfIterationEngine
        engine = SelfIterationEngine(project_root=str(PROJECT_ROOT),
                                     sandbox_root=str(PROJECT_ROOT / "sandbox"),
                                     verbose=False)
        rel = str(Path(target).relative_to(PROJECT_ROOT)) if Path(target).is_absolute() else target
        _before_sha = str((art.get("rollback") or {}).get("sha256_before") or "")
        # [WGH 2026-10-11 闭环修复] SelfIterationEngine._file_sha256 只取
        # sha256 hex 前 16 位作为比对口径，传完整 64 位会导致恒 checksum_mismatch。
        _before_sha16 = _before_sha[:16]
        patch = {
            "patch_id": art.get("artifact_id"),
            "type": "self_code",
            "target": target,
            "proposed": {
                "new_text": new_text,
                "base_sha256": _before_sha16,
                "meta": {"target_rel": rel, "trigger_reason": "wgh_deploy",
                         "artifact_id": art.get("artifact_id")},
            },
            "deployable": True,
            "_validation": {"gate": "wgh_test_gate",
                            "artifact_id": art.get("artifact_id"),
                            "verdict": "approved"},
        }
        r = engine.deploy_patch(patch)
        if r.get("deployed") is False:
            return {"status": "failed", "detail": f"deploy_patch 拒绝: {r.get('reason')}",
                    "raw": r}
        r["status"] = "deployed"
        r["via"] = "SelfIterationEngine.deploy_patch"
        return r
    except Exception as exc:  # noqa: BLE001
        return _deploy_patch_fallback(art, dry_run=False)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return bool(default)
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


def deploy_weights(art: dict, dry_run: bool = False) -> dict:
    """weights：登记权重路径供主系统按需加载。"""
    content = art.get("content") or {}
    model_path = str(content.get("model_path") or "")
    if not model_path:
        return {"status": "failed", "detail": "权重产物缺少 content.model_path"}
    reg = _read_json(_weights_registry(), {"schema_version": 1, "weights": []})
    if not isinstance(reg, dict) or "weights" not in reg:
        reg = {"schema_version": 1, "weights": []}
    entry = {"artifact_id": art.get("artifact_id"), "model_path": model_path,
             "meta": {k: v for k, v in content.items() if k != "model_path"},
             "registered_at": _now_iso()}
    if dry_run:
        return {"status": "dry_run", "entry": entry}
    reg["weights"] = [w for w in reg["weights"]
                      if w.get("artifact_id") != art.get("artifact_id")]
    reg["weights"].append(entry)
    _write_json(_weights_registry(), reg)
    # [FIX-20261113] 写后回读校验。此前该路径不在数据区、也不在自写窗口内，
    # 写入后下一 tick 即被守卫从 immune 基线副本还原，而 deploy 仍返回
    # deployed（假成功），manifest/版本树误记已合入。改为以回读结果作为
    # 唯一落地判据，未落地直接 failed，交上层仲裁。
    _back = _read_json(_weights_registry(), None)
    _hit = isinstance(_back, dict) and any(
        isinstance(w, dict) and w.get("artifact_id") == art.get("artifact_id")
        for w in (_back.get("weights") or []))
    if not _hit:
        return {"status": "failed",
                "detail": ("注册表写入未落地（疑似被完整性守卫还原）: "
                           + str(_weights_registry()))}
    # [DEPLOY 2026-11-13] 最后一公里：登记成功 ≠ 模型可用。若指向的是合并后的
    # GGUF（≥1GB，适配器/占位文件不算），真实执行 ollama create + 基线评测 +
    # 质量闸 + 切换 + 回填 record_effect，让闭环真正落到推理端。
    ollama: dict = {}
    if _env_flag("V8_DEPLOY_WEIGHTS_AUTO", True):
        try:
            _lp = Path(model_path)
            _size = _lp.stat().st_size if _lp.is_file() else 0
            _is_gguf = _lp.suffix.lower() == ".gguf" and _size >= (1 << 30)
            if _is_gguf:
                from backend.training import deploy_ollama as _dep
                ollama = _dep.deploy_and_record(
                    str(art.get("artifact_id") or _lp.stem), model_path)
            else:
                ollama = {"status": "skipped",
                          "reason": f"非合并 GGUF（{_lp.suffix or 'no-ext'}, {_size} B），不进入 ollama 部署"}
        except Exception as exc:  # noqa: BLE001
            ollama = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    # [P0-A G3 2026-11-16] 本层只保证「注册表已写且回读命中」；基线吸收由编排层
    # deploy_artifact → absorb_baseline 负责。显式回传 baseline_synced=False，
    # 避免上游把「登记成功」误读为「守卫基线已对齐」。
    return {"status": "deployed", "detail": f"已登记权重路径: {model_path}",
            "registry": str(_weights_registry()), "verified_on_disk": True,
            "baseline_synced": False,
            "baseline_note": "deploy_weights 层不做基线吸收，由 deploy_artifact 编排层补齐",
            "ollama": ollama}


_DEPLOYERS = {
    "skill": deploy_skill,
    "plugin": deploy_plugin,
    "patch": deploy_patch,
    "weights": deploy_weights,
}


# ----------------------------------------------------------------------
# integrity_guard 基线吸收 + 审计
# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
# [FIX-20261113] 守卫写窗口预登记：消除"先写盘、后登记"的 tick 竞态
# ----------------------------------------------------------------------
# 根因（2026-11-13 实证）：原实现只在部署成功后按产物类型收集 rels 再调
# mark_self_write，而 weights 类型压根不在 rels 收集分支内，导致
# memory/wgh_weights_registry.json 是非执行产物，但当时既未命中数据区判定，
# 也从未进入自写窗口 → 落进步骤 3 的 watchdog_rollback，被 immune 基线副本
# 还原。修复原则：不设任何路径名单（_DATA_PREFIXES 已于 2026-11-13 清空，
# 判据改为是否参与导入/执行），改为部署前把精确 rel 预登记进守卫写窗口，
# 跨进程场景则降级写 lineage 自写意图台账，由守卫按 TTL 消费。
def _expected_write_rels(art: dict) -> list[str]:
    """部署前即可预知的落盘路径（相对 PROJECT_ROOT 的 posix 形式）。"""
    atype = art.get("artifact_type")
    out: list[str] = []
    try:
        if atype == "weights":
            r = _weights_registry().relative_to(PROJECT_ROOT).as_posix()
            out.append(r)
            # _write_json 采用"临时文件 + os.replace"原子写，临时文件同样
            # 会被守卫扫到并判为 added，一并登记避免瞬时误隔离。
            out.append(r + ".tmp")
        elif atype == "patch":
            _tgt = str((art.get("content") or {}).get("target") or "")
            if _tgt:
                out.append(Path(_tgt).relative_to(PROJECT_ROOT).as_posix())
    except Exception:  # noqa: BLE001
        pass
    return out


def _mark_rels(guard, rels: list[str], ttl: float) -> list[str]:
    """把 rel 同时以相对/绝对两种表示登记进守卫写窗口。

    _in_self_window 走"精确相等 或 前缀+斜杠"匹配，两侧 rel 表示法
    （相对 vs 绝对、反斜杠 vs 斜杠）不一致时窗口会静默落空，故双登记。
    """
    keys: list[str] = []
    for r in rels:
        if not r:
            continue
        keys.append(str(r))
        p = Path(r)
        keys.append(str(p) if p.is_absolute() else str(PROJECT_ROOT / p))
    guard.mark_self_write(keys, ttl=float(ttl))
    return keys


def premark_self_write(rels: list[str], ttl: float = 180.0) -> dict:
    """部署前向守卫预登记写窗口（只登记自身写入路径，不触碰任何名单）。"""
    rels = [r for r in rels if r]
    if not rels:
        return {"premarked": False, "note": "无预知落盘路径"}
    try:
        from backend.security import integrity_guard as IG
        guard = IG.get_active_guard()
    except Exception as exc:  # noqa: BLE001
        return {"premarked": False, "note": f"integrity_guard 不可用: {exc}"}
    if guard is None:
        # [FIX-20261113-XPROC] 跨进程降级：守卫实例只活在 GUI 进程内
        # （_ACTIVE_GUARD 为进程内全局），独立进程取不到实例时改登记 lineage
        # 自写意图台账，由守卫 _intent_rels() 按 TTL 消费。同样只登记精确
        # rel，不写任何名单、不放宽判定口径。
        try:
            from backend.evolution import lineage as _LN
            _r = _LN.mark_skills_self_write(rels)
            return {"premarked": True, "rels": rels, "ttl": ttl,
                    "via": "intent_ledger", "guard": _r.get("guard")}
        except Exception as exc:  # noqa: BLE001
            return {"premarked": False,
                    "note": f"守卫实例未运行且意图台账登记失败: {exc}"}
    try:
        _mark_rels(guard, rels, ttl)
        return {"premarked": True, "rels": rels, "ttl": ttl}
    except Exception as exc:  # noqa: BLE001
        return {"premarked": False, "note": f"预登记异常: {exc}"}


def absorb_baseline(rels: list[str]) -> dict:
    """触发 integrity_guard 基线吸收（basis=wgh_deploy），并写审计。"""
    rels = [r for r in rels if r]
    if not rels:
        return {"absorbed": False, "note": "无落盘 rel 需要吸收"}
    try:
        from backend.security import integrity_guard as IG
        guard = IG.get_active_guard()
    except Exception as exc:  # noqa: BLE001
        return {"absorbed": False, "note": f"integrity_guard 不可用: {exc}", "rels": rels}
    if guard is None:
        # [P0-A G1 2026-11-16] 与 premark_self_write 对称化：守卫实例只活在 GUI
        # 进程内（_ACTIVE_GUARD 为进程内全局），独立进程吸收时同样取不到实例 →
        # 也登记 lineage 自写意图台账（via=intent_ledger），由 GUI 侧守卫
        # _intent_rels() 按 TTL 消费并在此后 tick 对齐基线，消除「写窗口靠台账、
        # 基线同步无着落」的单边状态。只登记精确 rel，不设任何名单、不放宽判定。
        # absorbed 仍为 False：基线未真正同步，不得报成功。
        try:
            from backend.evolution import lineage as _LN
            _r = _LN.mark_skills_self_write(rels)
            return {"absorbed": False, "via": "intent_ledger",
                    "guard": _r.get("guard"), "rels": rels,
                    "note": ("守卫实例未运行，已登记自写意图台账（via=intent_ledger），"
                             "由 GUI 侧守卫首 tick 吸收并对齐 immune 基线；"
                             "需人工确认基线副本一致性")}
        except Exception as exc:  # noqa: BLE001
            return {"absorbed": False, "rels": rels,
                    "note": f"守卫实例未运行且意图台账登记失败: {exc}"}
    try:
        _mark_rels(guard, rels, 60.0)
    except Exception as exc:  # noqa: BLE001
        pass
    changes = []
    for rel in rels:
        p = Path(rel)
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        changes.append({"kind": "added" if not p.exists() else "modified",
                        "rel": rel.replace("\\", "/")})
    try:
        guard._absorb(changes, basis="wgh_deploy")
        return {"absorbed": True, "basis": "wgh_deploy", "rels": rels}
    except Exception as exc:  # noqa: BLE001
        return {"absorbed": False, "note": f"吸收调用异常: {exc}", "rels": rels}


def write_audit(art: dict, deploy_result: dict, absorb_result: dict,
                archive_dir: str = "", dry_run: bool = False) -> None:
    """写部署审计（jsonl 追加）。

    [OBS 2026-11-17] 新增 dry_run 形参并落 `"dry_run"` 字段：此前演练
    （dry_run=True）与真实部署写进同一条 jsonl 且无任何区分标记，审计侧
    无法判断某条记录是否真的动过磁盘；另修复既有调用点已传 dry_run=None
    关键字但签名未声明的 TypeError。不改变写入目标与既有字段。
    """
    _append_jsonl(_audit_log(), {
        "ts": _now_iso(), "event": "wgh_deploy",
        "dry_run": bool(dry_run),
        "artifact_id": art.get("artifact_id"),
        "artifact_type": art.get("artifact_type"),
        "version": art.get("version", 1),
        "parent_artifact_id": art.get("parent_artifact_id"),
        "status_after": art.get("status"),
        "deploy": {k: v for k, v in (deploy_result or {}).items()
                   if k in ("status", "detail", "skill_file", "deployed_files",
                            "backup_file", "via", "registry", "reason")},
        "absorb": absorb_result,
        "archive_dir": archive_dir,
    })


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------
def _quality_gate_block(art: dict) -> str:
    """[P0-EVOLVE 2026-11-05] 判定产物是否必须阻断部署。

    返回阻断原因（空串=放行）：
      · standin_weight_blocked    —— content.is_standin=True（占位/演练权重）
      · quality_verdict_<v>       —— 顶层或 content 内 quality.verdict != PASS
    开关：config.WGH_DEPLOY_REQUIRE_PASS（False 时完全退回原行为）。
    """
    try:
        import config as _cfg  # type: ignore
    except Exception:  # noqa: BLE001
        try:
            from backend import config as _cfg  # type: ignore
        except Exception:  # noqa: BLE001
            _cfg = None
    if not bool(getattr(_cfg, "WGH_DEPLOY_REQUIRE_PASS", True)):
        return ""
    content = art.get("content") if isinstance(art.get("content"), dict) else {}
    if bool(content.get("is_standin")):
        return "standin_weight_blocked"
    q = art.get("quality") or content.get("quality") or {}
    if isinstance(q, dict):
        verdict = str(q.get("verdict") or "").strip().upper()
        if verdict and verdict != "PASS":
            return f"quality_verdict_{verdict.lower()}"
    return ""


def deploy_artifact(artifact_id: str, *, dry_run: bool = False,
                    allow_conflict: bool = False) -> dict:
    """部署单个 approved 产物。返回完整报告。"""
    art = WA.load_artifact(artifact_id)
    if art is None:
        return {"ok": False, "detail": f"产物不存在: {artifact_id}"}
    if art.get("status") != "approved" and not allow_conflict:
        return {"ok": False, "detail": f"产物状态 {art.get('status')} 非 approved，"
                                       "须先通过 wgh_test_gate（冲突重试可加 --allow-conflict）"}

    # [P0-EVOLVE 2026-11-05] 质量硬闸：LOW_QUALITY / 占位权重一律不得进入 deployed。
    # 病根：overall_quality=0.5631、val_acc=0.1852、verdict=LOW_QUALITY 的权重
    # 此前仍被部署，「越练越强」不可能成立。开关 WGH_DEPLOY_REQUIRE_PASS。
    _blk = _quality_gate_block(art)
    if _blk:
        try:
            write_audit(art, {"status": "blocked", "detail": _blk},
                        {"absorbed": False}, archive_dir="", dry_run=dry_run)
        except Exception as _exc:  # noqa: BLE001
            logger.debug("质量闸审计写入失败: %s", _exc)
        return {"ok": False, "artifact_id": artifact_id,
                "arbitration": "blocked",
                "detail": f"质量闸拦截：{_blk}（WGH_DEPLOY_REQUIRE_PASS=True）"}

    atype = art.get("artifact_type")
    deployer = _DEPLOYERS.get(atype)
    if deployer is None:
        return {"ok": False, "detail": f"不支持的产物类型: {atype}"}

    report = {"artifact_id": artifact_id, "artifact_type": atype,
              "dry_run": dry_run, "steps": {}}

    # 1) 版本树冲突仲裁（部署前；真实落盘成功前节点先记 pending，
    #    避免部署失败时版本树出现假 deployed 状态——WGH 闭环修复 2026-10-11）
    arb = record_deployment(art, status="pending", archive_dir="", dry_run=dry_run)
    report["arbitration"] = arb
    if arb.get("arbitrated") == "conflict_manual" and not allow_conflict:
        mark_manifest_conflict(art)
        report["ok"] = False
        report["detail"] = arb.get("note", "版本树冲突，进入人工仲裁")
        write_audit(art, {"status": "conflict", "detail": report["detail"]},
                    {"absorbed": False}, archive_dir="", dry_run=dry_run)
        return report

    # 2) 执行部署
    # 1.5) 部署前预登记守卫写窗口（修复"先写盘、后登记"的 tick 竞态）
    pre = (premark_self_write(_expected_write_rels(art))
           if not dry_run else {"premarked": False, "note": "dry_run 不登记"})
    report["premark"] = pre
    result = deployer(art, dry_run=dry_run)
    report["deploy"] = result
    if result.get("status") not in ("deployed", "dry_run", "preserved_duplicate"):
        report["ok"] = False
        report["detail"] = result.get("detail", "部署失败")
        write_audit(art, result, {"absorbed": False}, archive_dir="",
                    dry_run=dry_run)
        return report

    # 3) 归档 + 标记 deployed
    archive_dir = ""
    if not dry_run and result.get("status") == "deployed":
        try:
            archive_dir = WA.archive_deployed(artifact_id)
        except Exception as exc:  # noqa: BLE001
            archive_dir = f"archive_failed:{exc}"
        art["status"] = "deployed"
        art["deployed_at"] = _now_iso()
        if archive_dir and not archive_dir.startswith("archive_failed"):
            art["archive_dir"] = archive_dir
        try:
            WA.save_artifact(art, overwrite=True)
        except Exception as exc:  # noqa: BLE001
            report["manifest_updated"] = f"失败: {exc}"
        # [WGH 2026-10-11 闭环修复] 部署真实成功后，将版本树节点从
        # pending 升级为 deployed（含 deployed_at），保证状态流转准确性。
        try:
            vt2 = load_version_tree()
            for nd in vt2.get("nodes") or []:
                if nd.get("artifact_id") == artifact_id:
                    nd["status"] = "deployed"
                    nd["deployed_at"] = _now_iso()
                    nd["archive_dir"] = archive_dir if not str(archive_dir).startswith("archive_failed") else ""
                    break
            save_version_tree(vt2)
        except Exception as exc:  # noqa: BLE001
            report["version_tree_updated"] = f"失败: {exc}"

    # 4) 基线吸收（只针对真实落盘）
    absorb = {"absorbed": False, "note": "dry_run 未落盘"}
    if not dry_run and result.get("status") == "deployed":
        rels = []
        if atype == "skill" and result.get("skill_file"):
            rels.append(str(Path(result["skill_file"]).relative_to(PROJECT_ROOT)))
        elif atype == "plugin":
            for f in result.get("deployed_files") or []:
                try:
                    rels.append(str(Path(f).relative_to(PROJECT_ROOT)))
                except Exception:  # noqa: BLE001
                    rels.append(f)
        elif atype == "weights":
            # [FIX-20261113] weights 此前无 rels 分支 → absorb_baseline([])
            # 直接返回"无落盘 rel 需要吸收"，mark_self_write 从未被调用，
            # 注册表于是每轮被回滚。此处补齐。
            # [P0-A G2 2026-11-16] rels 改取 _expected_write_rels(art)：主文件与
            # 原子写 .tmp 一并吸收，消除「只吸收主 rel、.tmp 靠扩展名侥幸落 silent」
            # 的耦合脆弱点（注册表一旦改为无扩展名/执行类扩展即回归回滚风险）。
            _wrels = [r for r in (_expected_write_rels(art) or []) if r]
            if _wrels:
                rels.extend(_wrels)
            else:
                try:
                    rels.append(_weights_registry().relative_to(PROJECT_ROOT).as_posix())
                except Exception:  # noqa: BLE001
                    rels.append(str(_weights_registry()))
        elif atype == "patch" and result.get("deployed") is not False:
            try:
                # [WGH 2026-10-11 闭环修复] patch 部署返回无 target 字段，
                # 基线吸收的落盘目标改从产物 content.target 取，避免漏吸收。
                _tgt = str((art.get("content") or {}).get("target") or
                           result.get("target") or "")
                rels.append(str(Path(_tgt).relative_to(PROJECT_ROOT)))
            except Exception:  # noqa: BLE001
                pass
        if rels:
            absorb = absorb_baseline(rels)
        # 新增能力经 dynamic_registry 底座注册（免改核心代码）
        try:
            from backend.tools.dynamic_registry import DynamicCapabilityRegistry
            cap_name = str((art.get("content") or {}).get("name") or artifact_id)
            ok_cap, msg_cap = DynamicCapabilityRegistry().register(
                cap_name, {"artifact_id": artifact_id, "artifact_type": atype,
                           "wgh": True, "gate_verdict": "approved"},
                owner=f"wgh:{artifact_id}")
            report["dynamic_registry"] = {"ok": ok_cap, "msg": msg_cap}
        except Exception as exc:  # noqa: BLE001
            report["dynamic_registry"] = {"ok": False, "msg": str(exc)}
    report["absorb"] = absorb
    # [P0-A G3 2026-11-16] 消除部署侧语义假成功：基线未同步（absorbed=False，典型为
    # 独立进程无守卫实例、已降级登记意图台账）时不再只写「未执行/待守卫」，而是显式
    # 置 baseline_synced=False + baseline_state=deployed_baseline_pending，让上游可判
    # 「注册表已写、守卫基线未对齐」的中间态。ok 口径不变（部署已过回读校验），
    # 不新增阻断、不放宽任何判定。
    _abs_ok = bool(absorb.get("absorbed"))
    report["baseline_synced"] = _abs_ok
    if _abs_ok:
        abs_state = "synced"
        abs_note = "已执行"
    elif str(absorb.get("via") or "") == "intent_ledger":
        abs_state = "deployed_baseline_pending"
        abs_note = "未同步（已登记意图台账 via=intent_ledger，待守卫首 tick 吸收）"
    else:
        abs_state = "deployed_baseline_pending"
        abs_note = "未执行/待守卫"
    report["baseline_state"] = abs_state
    write_audit(art, result, absorb, archive_dir=archive_dir,
                dry_run=dry_run)
    report["ok"] = True
    report["detail"] = (f"{atype} 部署完成（{result.get('status')}），"
                        f"基线吸收 {abs_note}；baseline_state={abs_state}")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="WGH approved 产物自动部署合入")
    ap.add_argument("--artifact", required=True, help="产物 artifact_id")
    ap.add_argument("--dry-run", action="store_true", help="只演练不落盘")
    ap.add_argument("--allow-conflict", action="store_true",
                    help="版本树冲突时仍尝试部署（人工仲裁后重试）")
    args = ap.parse_args()
    report = deploy_artifact(args.artifact, dry_run=args.dry_run,
                             allow_conflict=args.allow_conflict)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
