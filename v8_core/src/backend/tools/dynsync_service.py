# -*- coding: utf-8 -*-
"""
[P1-DYNSYNC 2026-10-24] 全功能动态同步服务
=====================================================================
d) scripts_manifest 双向同步 + b/c 统一事件驱动 watcher
- push_sandbox_to_main():  沙箱 scripts_manifest.json -> 主系统 data/scripts_manifest.json
- push_main_to_sandbox():  主清单 source=main 条目（backend/tools 脚本）回写沙箱 scripts/ 与沙箱清单
- sync_manifests():        双向一次同步（带版本时间戳与 sha256）
- watch_once():            统一单轮轮询（skill 热加载/卸载 + agent state 热同步 + manifest 双向同步）
- GUI 刷新事件:            任一侧变更 publish "capability.refresh" + 落盘 capability_refresh.jsonl

约束：只做登记/同步，不删除沙箱既有条目；主系统侧脚本以主清单 source=main 为准。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime
from typing import Any, Dict, Optional
__all__ = ["last_run_at", "last_report", "run_count", "push_sandbox_to_main", "push_main_to_sandbox", "sync_manifests", "watch_once", "main"]

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_THIS_DIR, "..", ".."))

SANDBOX_MANIFEST = os.path.join(_PROJECT_ROOT, "sandbox", "v8_code_sandbox",
                                "scripts_manifest.json")
SANDBOX_SCRIPTS_DIR = os.path.join(_PROJECT_ROOT, "sandbox", "v8_code_sandbox",
                                   "scripts")
MAIN_MANIFEST = os.path.join(_PROJECT_ROOT, "data", "scripts_manifest.json")
MAIN_SCRIPTS_DIR = os.path.join(_PROJECT_ROOT, "backend", "tools")
EVENT_LOG = os.path.join(_PROJECT_ROOT, "data", "events", "capability_refresh.jsonl")

# [P0-DYNSYNC 2026-10-25] 常驻守护运行状态（watch_once 每次执行后更新；
# server.py /api/mobile_status 读取展示，供手机端感知动态同步活体状态）。
_LAST_RUN_AT: str = ""
_LAST_REPORT: Dict[str, Any] = {}
_RUN_COUNT: int = 0


def last_run_at() -> str:
    """最近一次 watch_once 成功执行时间（ISO；未执行过返回空串）。"""
    return _LAST_RUN_AT


def last_report() -> dict:
    """最近一次 watch_once 完整报告（skill/agent/manifest/changed）。"""
    return dict(_LAST_REPORT)


def run_count() -> int:
    """watch_once 累计执行次数（常驻守护心跳计数）。"""
    return _RUN_COUNT


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _sha256(fp: str) -> str:
    try:
        h = hashlib.sha256()
        with open(fp, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:16]
    except OSError:
        return ""


def _load_manifest(fp: str) -> dict:
    if not os.path.exists(fp):
        return {"scripts": [], "file": "", "meta": {}, "updated_at": "", "updated_by": ""}
    try:
        with open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:  # noqa: BLE001
        return {"scripts": [], "file": "", "meta": {}, "updated_at": "", "updated_by": ""}
    if not isinstance(data, dict) or not isinstance(data.get("scripts"), list):
        data = {"scripts": [], "file": "", "meta": {}, "updated_at": "", "updated_by": ""}
    data.setdefault("file", fp)
    data.setdefault("meta", {})
    return data


def _save_manifest(fp: str, data: dict, updated_by: str) -> None:
    data["file"] = fp
    data["meta"] = {"updated_at": _now_iso(), "updated_by": updated_by}
    os.makedirs(os.path.dirname(fp), exist_ok=True)
    with open(fp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _emit_refresh(etype: str, name: str, ctype: str = "script",
                  detail: Optional[dict] = None) -> None:
    """统一走全局 domain_bus 发布能力/同步事件（与 dynamic_registry 同渠道）。

    [P2-DYNSYNC 2026-10-24] capability.refresh 供 GUI 刷新（签名不变），
    dynsync.<etype> 供同步域审计；按 topic 持久化由总线统一完成，替代原
    手写 EVENT_LOG 分散直发（fail-safe）。
    """
    ev = {"seq": int(time.time() * 1000) % 1000000, "type": etype, "name": name,
          "capability_type": ctype, "at": _now_iso(), "meta": detail or {}}
    try:
        from backend.tools.dynamic_registry import get_refresh_bus
        get_refresh_bus().publish("capability.refresh", ev)
        get_refresh_bus().publish("dynsync." + str(etype), ev)
    except Exception as exc:  # noqa: BLE001
        print(f"[dynsync] refresh event publish failed (fail-safe): {exc}")


def push_sandbox_to_main() -> dict:
    """沙箱清单 -> 主清单（信息同步；不搬文件）。返回变更统计。"""
    sb = _load_manifest(SANDBOX_MANIFEST)
    main = _load_manifest(MAIN_MANIFEST)
    by_name = {s.get("name"): s for s in main.get("scripts", [])}
    added = updated = unchanged = 0
    for s in sb.get("scripts", []):
        name = s.get("name", "")
        if not name:
            continue
        merged = dict(s)
        merged["source"] = "sandbox"
        merged["synced_at"] = _now_iso()
        prev = by_name.get(name)
        if prev is None:
            by_name[name] = merged
            added += 1
        elif prev.get("sha256") != merged.get("sha256") or prev.get("source") != "sandbox":
            by_name[name] = merged
            updated += 1
        else:
            unchanged += 1
    main["scripts"] = list(by_name.values())
    main["updated_at"] = _now_iso()
    main["updated_by"] = "dynsync_service"
    _save_manifest(MAIN_MANIFEST, main, "dynsync_service")
    return {"direction": "sandbox->main", "added": added, "updated": updated,
            "unchanged": unchanged, "total": len(main["scripts"])}


def push_main_to_sandbox() -> dict:
    """主清单 source=main 条目回写沙箱：backend/tools 脚本 -> 沙箱 scripts/ + 沙箱清单。"""
    main = _load_manifest(MAIN_MANIFEST)
    sb = _load_manifest(SANDBOX_MANIFEST)
    by_name = {s.get("name"): s for s in sb.get("scripts", [])}
    pushed = updated = unchanged = skipped = 0
    for m in main.get("scripts", []):
        if m.get("source") != "main":
            continue
        name = m.get("name", "")
        if not name:
            continue
        src = m.get("path") or os.path.join(MAIN_SCRIPTS_DIR, name)
        if not os.path.isfile(src):
            skipped += 1
            continue
        dst = os.path.join(SANDBOX_SCRIPTS_DIR, name)
        os.makedirs(SANDBOX_SCRIPTS_DIR, exist_ok=True)
        src_h = _sha256(src)
        prev = by_name.get(name)
        if prev and prev.get("sha256") == src_h and os.path.exists(dst):
            unchanged += 1
            continue
        shutil.copy2(src, dst)
        dst_h = _sha256(dst)
        entry = {
            "name": name,
            "path": os.path.join("sandbox", "v8_code_sandbox", "scripts", name)
                    .replace("\\", "/"),
            "description": m.get("description", ""),
            "added_at": prev.get("added_at", _now_iso()) if prev else _now_iso(),
            "added_by": m.get("added_by", "dynsync_service"),
            "sha256": dst_h,
            "size": os.path.getsize(dst),
            "updated_at": _now_iso(),
            "updated_by": m.get("updated_by", "dynsync_service"),
            "source": "main",
        }
        by_name[name] = entry
        pushed += 1 if prev is None else 0
        updated += 1 if prev is not None else 0
    sb["scripts"] = list(by_name.values())
    sb["updated_at"] = _now_iso()
    sb["updated_by"] = "dynsync_service"
    _save_manifest(SANDBOX_MANIFEST, sb, "dynsync_service")
    return {"direction": "main->sandbox", "pushed": pushed, "updated": updated,
            "unchanged": unchanged, "skipped": skipped,
            "total": len(sb["scripts"])}


def sync_manifests(direction: str = "both") -> dict:
    """双向同步入口。direction: both / sandbox_to_main / main_to_sandbox。"""
    changed = False
    results: Dict[str, Any] = {}
    if direction in ("both", "sandbox_to_main"):
        r1 = push_sandbox_to_main()
        results["sandbox_to_main"] = r1
        if r1.get("added") or r1.get("updated"):
            changed = True
    if direction in ("both", "main_to_sandbox"):
        r2 = push_main_to_sandbox()
        results["main_to_sandbox"] = r2
        if r2.get("pushed") or r2.get("updated"):
            changed = True
    if changed:
        _emit_refresh("sync", "scripts_manifest", "script", results)
    return {"changed": changed, "results": results}


def watch_once(root_dir: Optional[str] = None) -> dict:
    """[P1-DYNSYNC] 统一事件驱动单轮轮询：
    b) skill 热加载/热卸载 -> c) agent state 热同步 -> d) manifest 双向同步。
    任一子项发生变更时统一发一次 capability.refresh。
    """
    base = os.path.abspath(root_dir or _PROJECT_ROOT)
    report: Dict[str, Any] = {"at": _now_iso()}
    changed = False
    try:
        from backend.agents import skill_hotloader
        r = skill_hotloader.watch_once()
        report["skill"] = r
        changed = changed or bool(r.get("loaded") or r.get("unloaded"))
    except Exception as exc:  # noqa: BLE001
        report["skill"] = {"error": str(exc)}
    try:
        from backend.agents import subagent_manager
        r = subagent_manager.watch_agent_state_once(base)
        report["agent"] = r
        changed = changed or bool(r.get("changed"))
    except Exception as exc:  # noqa: BLE001
        report["agent"] = {"error": str(exc)}
    try:
        r = sync_manifests("both")
        report["manifest"] = r
        changed = changed or bool(r.get("changed"))
    except Exception as exc:  # noqa: BLE001
        report["manifest"] = {"error": str(exc)}
    report["changed"] = changed
    if changed:
        _emit_refresh("refresh", "dynsync_watch", "plugin", report)
    # [P0-DYNSYNC 2026-10-25] 更新常驻守护状态（供 /api/mobile_status 观测）
    global _LAST_RUN_AT, _LAST_REPORT, _RUN_COUNT
    _LAST_RUN_AT = report.get("at") or _now_iso()
    _LAST_REPORT = report
    _RUN_COUNT += 1
    return report


def main(argv: Optional[list] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--sync-once" in argv:
        print(json.dumps(sync_manifests("both"), ensure_ascii=False))
        return 0
    if "--watch-once" in argv:
        print(json.dumps(watch_once(), ensure_ascii=False))
        return 0
    interval = 5
    if "--interval" in argv:
        try:
            interval = int(argv[argv.index("--interval") + 1])
        except (ValueError, IndexError):
            interval = 5
    print(f"[dynsync] watching every {interval}s (Ctrl+C to stop)")
    while True:
        try:
            print(json.dumps(watch_once(), ensure_ascii=False), flush=True)
            time.sleep(interval)
        except KeyboardInterrupt:
            print("[dynsync] watcher stopped")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
