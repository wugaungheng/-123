#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""源码完整性「只留痕不裁决」轻量监视器（建议 B，2026-09-21）

定位与边界
----------
本模块与 backend/security/integrity_guard.py 完全独立、互不调用、互不共享清单：
  * 只读被监视目录，做 SHA256 变更留痕 + 改动前自动快照；
  * 不阻塞、不还原、不弹窗、不裁决——任何变更一律只写日志与快照；
  * 绝不读写 backend/security 目录，也绝不修改任何受保护清单文件；
  * 所有落盘内容只写入 <项目根>/source_watch/ 自身目录。

监视面（P1-3，2026-09-21 扩展；以 watch_rels()/watch_files() 为准）
  backend/theory、backend/evolution（内置，WATCH_RELS）
  + config.SOURCE_WATCH_EXTRA_RELS：backend/core、backend/agents、backend/tools、
    backend/api、backend/multimodal
  + config.SOURCE_WATCH_EXTRA_FILES：desktop_gui.py
  准入集合：source_watch/permit_set.txt（每行一个相对路径或 glob，命中者不监视）

职责边界（与 backend/security/integrity_guard.py）
  本模块：只读 + 只留痕（日志/快照/mirror），永不阻塞、永不还原、永不弹窗、
          永不裁决；绝不读写 backend/security 目录及其任何受保护清单文件。
  守卫模块：负责受保护清单与裁决（可拦截/还原），归属 backend/security。
  两者互不调用、互不共享清单文件，任何一侧改动都不影响另一侧。

留痕产物（均在 <项目根>/source_watch/ 下）
  baseline.json      最近一次扫描的 {相对路径: sha256}，即"上次一致状态"记录
  mirror/<rel>       "最近一致版本"副本；变更发生时它就是"改动前"的内容
  snapshots/<ts>/    变更前快照（按时间戳分目录，保留旧版本原文，可回溯）
  changes.jsonl      结构化变更流水（每次变更一行 JSON）
  watch.log          人类可读日志

用法
  python -m backend.tools.source_watch init                  建立基线 + mirror
  python -m backend.tools.source_watch once                  单轮扫描比对（供外部调度调用）
  python -m backend.tools.source_watch watch --interval 60   前台周期监视
  python -m backend.tools.source_watch status                查看统计与最近变更
  python -m backend.tools.source_watch diff                  只看当前差异、不落盘

退出码：0 无变更 / 2 检测到变更 / 1 出错
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional
__all__ = ["watch_rels", "watch_files", "permit_set_path", "load_permit_set", "project_root", "sha256_file", "iter_watch_files", "scan", "compare", "SourceWatch", "main"]

DEFAULT_INTERVAL = 60.0
# 内置监视面（只留痕）；扩展面由 backend.config 追加（见 watch_rels/watch_files）
WATCH_RELS = ("backend/theory", "backend/evolution")
WATCH_FILES = ()
DEFAULT_EXTRA_RELS = ("backend/core", "backend/agents", "backend/tools",
                      "backend/api", "backend/multimodal")
DEFAULT_EXTRA_FILES = ("desktop_gui.py",)
PERMIT_SET_REL = "source_watch/permit_set.txt"
FORBIDDEN_PREFIX = "backend/security"      # 硬约束：绝不触碰守卫本体所在目录
STORE_DIRNAME = "source_watch"

# 与 integrity_guard 的职责边界（说明性常量，不参与任何判定）
BOUNDARY = {
    "scope": "只留痕不裁决（observe-only）",
    "never": ("block", "restore", "prompt", "read_security_dir",
              "write_protected_manifests"),
    "forbidden_prefix": FORBIDDEN_PREFIX,
    "counterpart": "backend/security/integrity_guard.py",
}


def _cfg_value(name: str, default):
    """读 backend.config 配置项（导入失败/缺失时回退默认，不影响独立 CLI 运行）。"""
    try:
        from backend import config as _cfg  # type: ignore
        return getattr(_cfg, name, default)
    except Exception:  # noqa: BLE001
        try:
            from .. import config as _cfg2  # type: ignore
            return getattr(_cfg2, name, default)
        except Exception:  # noqa: BLE001
            return default


def watch_rels() -> tuple:
    """当前监视目录面（内置 + config 追加，去重保序，剔除禁用前缀）。"""
    rels = [r.replace("\\", "/").strip("/") for r in WATCH_RELS]
    extra = _cfg_value("SOURCE_WATCH_EXTRA_RELS", DEFAULT_EXTRA_RELS) or ()
    for r in (extra or ()):
        r = str(r).replace("\\", "/").strip("/")
        if not r or r in rels:
            continue
        if r == FORBIDDEN_PREFIX or r.startswith(FORBIDDEN_PREFIX + "/"):
            continue
        rels.append(r)
    return tuple(rels)


def watch_files() -> tuple:
    """当前监视的单文件面（内置 WATCH_FILES + config.SOURCE_WATCH_EXTRA_FILES）。"""
    out = [f.replace("\\", "/").strip("/") for f in WATCH_FILES]
    extra = _cfg_value("SOURCE_WATCH_EXTRA_FILES", DEFAULT_EXTRA_FILES) or ()
    for f in (extra or ()):
        f = str(f).replace("\\", "/").strip("/")
        if f and f not in out and not f.startswith(FORBIDDEN_PREFIX):
            out.append(f)
    return tuple(out)


def permit_set_path(root: Path) -> Path:
    """准入集合文件路径（本模块自有清单，与 integrity_guard 清单互不共享）。"""
    rel = str(_cfg_value("SOURCE_WATCH_PERMIT_SET_FILE", PERMIT_SET_REL)
              or PERMIT_SET_REL).replace("\\", "/").strip("/")
    return root / rel


def load_permit_set(root: Path) -> List[str]:
    """读准入集合：每行一个相对路径或 glob（"#" 注释、空行忽略）。

    命中准入集合的文件不监视、不留痕（用于屏蔽生成物/大文件）；文件不存在或读取
    失败时返回空列表（等价于"不启用准入集合"，行为与扩展前一致）。
    """
    out: List[str] = []
    try:
        path = permit_set_path(root)
        if not path.is_file():
            return out
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            out.append(s.replace("\\", "/").lstrip("./"))
    except Exception:  # noqa: BLE001
        return out
    return out


def _in_permit_set(rel: str, patterns: List[str]) -> bool:
    """相对路径是否命中准入集合（前缀目录 + fnmatch glob + dir/** 形式）。"""
    if not patterns:
        return False
    import fnmatch
    for pat in patterns:
        if not pat:
            continue
        if pat.endswith("/") and rel.startswith(pat):
            return True
        if rel == pat or fnmatch.fnmatch(rel, pat):
            return True
        if pat.endswith("/**") and rel.startswith(pat[:-3] + "/"):
            return True
    return False

SKIP_DIR_NAMES = {
    "__pycache__", ".git", ".svn", ".hg", ".trash", "_trash",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode",
}
SKIP_SUFFIXES = {".pyc", ".pyo", ".pyd", ".tmp", ".swp", ".log"}
SKIP_NAME_MARKERS = (".bak", ".orig", ".rej", "~")


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def project_root() -> Path:
    """backend/tools/source_watch.py -> 项目根。"""
    return Path(__file__).resolve().parents[2]


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for blk in iter(lambda: fh.read(chunk), b""):
            h.update(blk)
    return h.hexdigest()


def _short(sha: Optional[str]) -> str:
    return sha[:12] if sha else "-"


def _is_skipped(path: Path, root: Path) -> bool:
    rel_parts = path.relative_to(root).parts
    if any(part in SKIP_DIR_NAMES for part in rel_parts):
        return True
    if path.suffix.lower() in SKIP_SUFFIXES:
        return True
    name = path.name.lower()
    return any(m in name for m in SKIP_NAME_MARKERS)


def iter_watch_files(root: Path):
    """产出 (绝对路径, 相对项目根的 posix 路径)；已排除 security / 准入集合 / 噪音文件。

    P1-3（2026-09-21 扩展）：监视面 = watch_rels() 目录面 + watch_files() 单文件面，
    并应用 permit_set（命中者不监视）。
    """
    allow = load_permit_set(root)
    seen = set()
    for rel in watch_rels():
        if rel == FORBIDDEN_PREFIX or rel.startswith(FORBIDDEN_PREFIX + "/"):
            continue
        base = root / rel
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rp = p.relative_to(root).as_posix()
            if rp.startswith(FORBIDDEN_PREFIX):
                continue
            if _is_skipped(p, root) or _in_permit_set(rp, allow):
                continue
            if rp in seen:
                continue
            seen.add(rp)
            yield p, rp
    for rel in watch_files():
        if rel.startswith(FORBIDDEN_PREFIX):
            continue
        p = root / rel
        if not p.is_file():
            continue
        if _is_skipped(p, root) or _in_permit_set(rel, allow):
            continue
        if rel in seen:
            continue
        seen.add(rel)
        yield p, rel


def scan(root: Path) -> Dict[str, dict]:
    """扫描被监视面，返回 {相对路径: {sha256,size,mtime}}。"""
    out: Dict[str, dict] = {}
    for p, rp in iter_watch_files(root):
        try:
            st = p.stat()
            out[rp] = {
                "sha256": sha256_file(p),
                "size": int(st.st_size),
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            }
        except OSError:
            continue
    return out


def compare(old: Dict[str, dict], new: Dict[str, dict]) -> List[dict]:
    """比对两次扫描结果，返回变更列表（added / modified / deleted）。"""
    changes: List[dict] = []
    for rp, meta in new.items():
        prev = old.get(rp)
        if prev is None:
            changes.append({"type": "added", "rel": rp,
                            "old_sha": None, "new_sha": meta.get("sha256")})
        elif prev.get("sha256") != meta.get("sha256"):
            changes.append({"type": "modified", "rel": rp,
                            "old_sha": prev.get("sha256"),
                            "new_sha": meta.get("sha256")})
    for rp, prev in old.items():
        if rp not in new:
            changes.append({"type": "deleted", "rel": rp,
                            "old_sha": prev.get("sha256"), "new_sha": None})
    changes.sort(key=lambda c: (c["rel"], c["type"]))
    return changes


def _append_text(path: Path, text: str, retries: int = 3) -> bool:
    """追加写文本（失败重试，绝不抛异常阻断调用方）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    for _ in range(max(1, retries)):
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(text)
            return True
        except OSError:
            time.sleep(0.2)
    return False


# --------------------------------------------------------------------------
# 监视器
# --------------------------------------------------------------------------
class SourceWatch:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root).resolve() if root else project_root()
        self.store = self.root / STORE_DIRNAME
        self.mirror = self.store / "mirror"
        self.snapshots = self.store / "snapshots"
        self.baseline_path = self.store / "baseline.json"
        self.changes_path = self.store / "changes.jsonl"
        self.log_path = self.store / "watch.log"

    # ---------------- IO ----------------
    def load_baseline(self) -> Dict[str, dict]:
        if not self.baseline_path.exists():
            return {}
        try:
            data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        files = data.get("files") if isinstance(data, dict) else None
        return files if isinstance(files, dict) else {}

    def save_baseline(self, files: Dict[str, dict], note: str = "") -> None:
        payload = {
            "updated": datetime.now().isoformat(timespec="seconds"),
            "watch": list(watch_rels()) + list(watch_files()),
            "note": note,
            "count": len(files),
            "files": files,
        }
        try:
            self.store.mkdir(parents=True, exist_ok=True)
            tmp = self.baseline_path.with_name("baseline.json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self.baseline_path)
        except OSError as exc:
            self.log(f"WARN 基线写入失败: {exc}")

    def log(self, msg: str) -> None:
        _append_text(self.log_path,
                     f"[{datetime.now().isoformat(timespec='seconds')}] {msg}\n")

    def record(self, change: dict) -> None:
        _append_text(self.changes_path,
                     json.dumps(change, ensure_ascii=False, sort_keys=True) + "\n")

    # ---------------- 操作 ----------------
    def init(self) -> dict:
        """建立/重建基线 + mirror（mirror 即"最近一致版本"）。"""
        files = scan(self.root)
        try:
            if self.mirror.exists():
                shutil.rmtree(self.mirror)
            for rp in files:
                src = self.root / rp
                dst = self.mirror / rp
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        except OSError as exc:
            self.log(f"WARN mirror 重建异常: {exc}")
        self.save_baseline(files, note="init")
        self.log(f"init: 监视 {len(files)} 个文件，mirror 已重建")
        return {"action": "init", "files": len(files),
                "store": self.store.as_posix()}

    def once(self) -> dict:
        """单轮扫描比对；有变更则先固化改动前快照，再更新 mirror 与基线。"""
        old = self.load_baseline()
        new = scan(self.root)
        changes = compare(old, new)
        if not changes:
            self.log(f"once: 无变更（{len(new)} 个文件）")
            return {"action": "once", "changed": 0, "files": len(new),
                    "snapshot_dir": None, "changes": []}

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        snap_dir = self.snapshots / ts
        recs: List[dict] = []
        for ch in changes:
            rp = ch["rel"]
            old_copy = self.mirror / rp
            snap_rel = None
            if ch["type"] in ("modified", "deleted") and old_copy.exists():
                dst = snap_dir / rp
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(old_copy, dst)
                    snap_rel = dst.relative_to(self.root).as_posix()
                except OSError as exc:
                    snap_rel = None
                    self.log(f"WARN 快照失败 {rp}: {exc}")
            # mirror 同步到"当前"状态
            if ch["type"] == "deleted":
                try:
                    if old_copy.exists():
                        old_copy.unlink()
                except OSError:
                    pass
            else:
                try:
                    dst = self.mirror / rp
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(self.root / rp, dst)
                except OSError as exc:
                    self.log(f"WARN mirror 同步失败 {rp}: {exc}")

            ch["snapshot"] = snap_rel
            ch["ts"] = ts
            self.record(ch)
            recs.append(ch)
            self.log(f"{ch['type']}: {rp} "
                     f"old={_short(ch['old_sha'])} new={_short(ch['new_sha'])} "
                     f"snap={snap_rel or '-'}")

        self.save_baseline(new, note=f"after-{ts}")
        return {"action": "once", "changed": len(changes), "files": len(new),
                "snapshot_dir": snap_dir.relative_to(self.root).as_posix(),
                "changes": recs}

    def watch(self, interval: float = DEFAULT_INTERVAL, rounds: int = 0) -> int:
        """前台周期监视。rounds<=0 表示无限循环。"""
        if not self.baseline_path.exists():
            self.init()
        self.log(f"watch: 启动，interval={interval}s，rounds={rounds or 'inf'}")
        n = 0
        last_changed = 0
        try:
            while True:
                n += 1
                res = self.once()
                last_changed += int(res["changed"])
                if res["changed"]:
                    print(json.dumps(res, ensure_ascii=False), flush=True)
                if rounds and n >= rounds:
                    break
                time.sleep(max(1.0, float(interval)))
        except KeyboardInterrupt:
            self.log("watch: 被中断退出")
        self.log(f"watch: 退出，共 {n} 轮，累计变更 {last_changed}")
        return 2 if last_changed else 0

    def status(self, tail: int = 20) -> dict:
        files = self.load_baseline()
        recs: List[dict] = []
        if self.changes_path.exists():
            try:
                lines = self.changes_path.read_text(
                    encoding="utf-8", errors="replace").splitlines()
                for ln in lines[-max(1, tail):]:
                    try:
                        recs.append(json.loads(ln))
                    except ValueError:
                        continue
                total = len(lines)
            except OSError:
                total = 0
        else:
            total = 0
        snaps = []
        if self.snapshots.is_dir():
            snaps = sorted([p.name for p in self.snapshots.iterdir() if p.is_dir()])
        return {"action": "status", "store": self.store.as_posix(),
                "watch": list(watch_rels()) + list(watch_files()),
                "boundary": dict(BOUNDARY),
                "permit_set_file": permit_set_path(self.root).as_posix(),
                "permit_set_count": len(load_permit_set(self.root)),
                "baseline_count": len(files),
                "baseline_updated": files.get("__meta__", None),
                "change_records": total, "snapshot_dirs": snaps[-10:],
                "recent": recs}

    def diff(self) -> dict:
        changes = compare(self.load_baseline(), scan(self.root))
        return {"action": "diff", "changed": len(changes), "changes": changes}


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="source_watch",
        description="源码完整性「只留痕不裁决」轻量监视器（独立于 backend/security 守卫）")
    ap.add_argument("--root", default="", help="项目根目录（默认自动定位）")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("init", help="建立基线 + mirror")
    sub.add_parser("once", help="单轮扫描比对")
    p_watch = sub.add_parser("watch", help="前台周期监视")
    p_watch.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    p_watch.add_argument("--rounds", type=int, default=0, help="0=无限")
    sub.add_parser("status", help="查看统计与最近变更")
    sub.add_parser("diff", help="只看当前差异（不落盘）")

    args = ap.parse_args(argv)
    w = SourceWatch(Path(args.root) if args.root else None)
    cmd = args.cmd or "status"

    if cmd == "init":
        print(json.dumps(w.init(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "once":
        res = w.once()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 2 if res["changed"] else 0
    if cmd == "watch":
        return w.watch(interval=args.interval, rounds=args.rounds)
    if cmd == "diff":
        res = w.diff()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 2 if res["changed"] else 0
    print(json.dumps(w.status(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
