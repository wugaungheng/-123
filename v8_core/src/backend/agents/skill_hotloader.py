"""技能目录热加载（OpenWorkBuddy 整合，2026-10-21）。

将任意"新技能定义目录"映射进技能注册表：放入 .json（或 .md 兼容）技能定义
文件即自动识别加载，幂等、增量、只增不删；与既有 load_builtin_domains /
memory/skills_library.json 整库加载机制完全兼容并存。

设计原则（对齐已取消允许清单决策）：
- 本模块不引入任何允许清单 / 黑名单 / 只减不增限制；任何目录、任何可解析的技能
  定义文件都会被登记，未归类领域沿用 skill_registry 的 domain 推断兜底。
- 热加载只"增"与"更新"登记项，默认不因文件删除而摘除登记（避免误删既有登记）。
- 所有入口受 config.SC_SKILL_HOTLOAD_ENABLED 总控（默认 True，观察/增强语义）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, List, Optional

from .skill_registry import register_skill

# ── [V8-VARIANT e29912447_probe_60] 沙箱内自动改写（只增不减，可回滚）───────
try:
    import atexit as _v8_atexit_e29912447_probe_60
    import time as _v8_time_e29912447_probe_60
    _V8_T0_e29912447_probe_60 = _v8_time_e29912447_probe_60.monotonic()
    _V8_BUDGET_e29912447_probe_60 = 60.0

    def _v8_report_e29912447_probe_60():
        """观测埋点：退出时报告本变体实测耗时与预算（不改变业务行为）。"""
        try:
            _used = _v8_time_e29912447_probe_60.monotonic() - _V8_T0_e29912447_probe_60
        except Exception:  # noqa: BLE001
            return
        _over = bool(_V8_BUDGET_e29912447_probe_60) and _used > _V8_BUDGET_e29912447_probe_60
        print("[V8-VARIANT e29912447_probe_60] elapsed=%.3fs budget=%s over=%s"
              % (_used, _V8_BUDGET_e29912447_probe_60, _over), flush=True)

    _v8_atexit_e29912447_probe_60.register(_v8_report_e29912447_probe_60)
except Exception:  # noqa: BLE001
    pass

__all__ = ["register_skill_dir", "unregister_skill_dir", "mapped_dirs", "list_indexed_files", "scan_skills_dir", "watch_once", "ensure_hotload"]

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 目录映射表
# ---------------------------------------------------------------------------

# alias -> 绝对路径（技能定义目录）。register_skill_dir 登记，scan_skills_dir 遍历。
SKILL_DIR_MAP: Dict[str, str] = {}

# 文件索引：abs_path -> {"name", "mtime", "size", "loaded_at"}（增量判据）
SKILL_FILE_INDEX: Dict[str, dict] = {}


def register_skill_dir(alias: str, dir_path: str) -> bool:
    """把目录映射为技能定义目录（alias 可覆盖；目录不存在返回 False）。"""
    if not alias or not dir_path or not os.path.isdir(dir_path):
        return False
    SKILL_DIR_MAP[alias] = os.path.abspath(dir_path)
    return True


def unregister_skill_dir(alias: str) -> bool:
    """移除目录映射（仅解除映射，不触碰登记表与磁盘）。"""
    return SKILL_DIR_MAP.pop(alias, None) is not None


def mapped_dirs() -> Dict[str, str]:
    """返回当前技能定义目录映射（alias -> abs path）。"""
    return dict(SKILL_DIR_MAP)


def list_indexed_files() -> List[str]:
    """返回已索引的技能定义文件路径列表（文件系统物理路径）。"""
    return list(SKILL_FILE_INDEX.keys())


# ---------------------------------------------------------------------------
# 单文件解析
# ---------------------------------------------------------------------------

def _parse_md_skill(fp: str) -> Optional[dict]:
    """解析 markdown 技能定义（front-matter 或 # 标题 + 正文），兼容既有
    SKILL_LOAD_MD_COMPAT_ENABLED 语义。解析不到 name 返回 None。"""
    try:
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except OSError:
        return None
    lines = txt.splitlines()
    name = desc = None
    body: List[str] = []
    in_fm = bool(lines) and lines[0].strip() == "---"
    start = 1 if in_fm else 0
    for ln in lines[start:]:
        s = ln.strip()
        if in_fm and s == "---":
            in_fm = False
            continue
        if in_fm:
            if ":" in s:
                k, v = s.split(":", 1)
                k = k.strip().lower()
                v = v.strip().strip('"').strip("'")
                if k == "name":
                    name = v
                elif k in ("description", "desc"):
                    desc = v
            continue
        body.append(ln)
    if not name:
        for ln in body:
            if ln.strip().startswith("#"):
                name = ln.strip().lstrip("#").strip()
                break
    if not name:
        return None
    prompt = "\n".join(body).strip()
    return {"name": name, "description": desc or "",
            "prompt": prompt or desc or ""}


def _load_skill_file(fp: str, *, md_compat: bool) -> Optional[dict]:
    """解析单文件技能定义，返回可登记条目（dict）或 None。"""
    try:
        if fp.lower().endswith(".json"):
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        elif md_compat and fp.lower().endswith(".md"):
            data = _parse_md_skill(fp)
        else:
            return None
    except Exception:  # noqa: BLE001 解析失败的文件跳过，不阻塞其它文件
        return None
    if not isinstance(data, dict) or not data.get("name"):
        return None
    entry = dict(data)
    entry.setdefault("description", "")
    entry.setdefault("prompt", entry.get("description", ""))
    entry["source"] = f"file:{os.path.abspath(fp)}"
    return entry


# ---------------------------------------------------------------------------
# 目录扫描与热加载
# ---------------------------------------------------------------------------

def _enabled() -> bool:
    """热加载总开关（默认 True，避免引入额外限制）。"""
    try:
        from backend import config as _cfg
        return bool(getattr(_cfg, "SC_SKILL_HOTLOAD_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def scan_skills_dir(dir_path: Optional[str] = None,
                    *, recursive: Optional[bool] = None) -> Dict[str, Any]:
    """扫描技能定义目录并热加载新增/变更文件。

    参数：
      dir_path: 指定目录；None 时扫描全部已映射目录（SKILL_DIR_MAP）。
      recursive: 是否递归子目录；None 时取 config.SC_SKILL_HOTLOAD_RECURSIVE。

    返回统计：{"enabled", "loaded", "scanned"}。增量判据为 mtime+size，
    未变更文件跳过；同名技能由 register_skill 幂等覆盖更新。
    """
    if not _enabled():
        return {"enabled": False, "loaded": 0, "scanned": 0, "unloaded": 0}

    from backend import config as _cfg
    rec = bool(getattr(_cfg, "SC_SKILL_HOTLOAD_RECURSIVE", True))
    if recursive is not None:
        rec = bool(recursive)
    md_compat = bool(getattr(_cfg, "SKILL_LOAD_MD_COMPAT_ENABLED", True))
    unload_enabled = bool(getattr(_cfg, "SC_SKILL_HOTLOAD_UNLOAD_ENABLED", True))

    dirs = [dir_path] if dir_path else list(SKILL_DIR_MAP.values())
    loaded = scanned = 0
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        fps: List[str] = []
        if rec:
            for base, _dirs, files in os.walk(d):
                if any(seg in base for seg in (".trash", "__pycache__", ".git")):
                    continue
                for f in files:
                    if f.lower().endswith((".json", ".md")):
                        fps.append(os.path.join(base, f))
        else:
            for f in os.listdir(d):
                if f.lower().endswith((".json", ".md")):
                    fps.append(os.path.join(d, f))
        for fp in fps:
            scanned += 1
            try:
                st = os.stat(fp)
            except OSError:
                continue
            cur = SKILL_FILE_INDEX.get(fp)
            if cur and cur["mtime"] == st.st_mtime and cur["size"] == st.st_size:
                continue  # 未变更，跳过
            entry = _load_skill_file(fp, md_compat=md_compat)
            if not entry:
                continue
            register_skill(entry)
            SKILL_FILE_INDEX[fp] = {
                "name": entry.get("name"),
                "mtime": st.st_mtime,
                "size": st.st_size,
                "loaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            loaded += 1
            # [P2-DYNSYNC 2026-10-24] 热加载事件走全局 domain_bus（fail-safe）
            try:
                from ..core.domain_bus import get_domain_bus
                get_domain_bus().publish("agents.skill_hotload", {
                    "skill": entry.get("name"), "path": fp,
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
            except Exception as exc:  # noqa: BLE001
                logger.warning("技能热加载事件发布失败（fail-safe）: %s", exc)

    # [P1-DYNSYNC 2026-10-24] 事件驱动卸载：曾索引而当前已不存在的技能定义文件，
    # 按 skill_registry.unregister_skill 摘除登记（默认开关开启；只动登记表不删磁盘）。
    unloaded = 0
    if unload_enabled:
        for fp in list(SKILL_FILE_INDEX.keys()):
            if not os.path.exists(fp):
                entry = SKILL_FILE_INDEX.pop(fp, None)
                if entry and entry.get("name"):
                    from .skill_registry import unregister_skill as _unreg
                    if _unreg(entry["name"]):
                        unloaded += 1
                        # [P2-DYNSYNC 2026-10-24] 热卸载事件走全局 domain_bus（fail-safe）
                        try:
                            from ..core.domain_bus import get_domain_bus
                            get_domain_bus().publish("agents.skill_hotunload", {
                                "skill": entry.get("name"), "path": fp,
                                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                            })
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("技能热卸载事件发布失败（fail-safe）: %s", exc)
    return {"enabled": True, "loaded": loaded, "scanned": scanned,
            "unloaded": unloaded}


def watch_once() -> Dict[str, Any]:
    """[P1-DYNSYNC 2026-10-24] 事件驱动热加载/热卸载单轮轮询入口。

    对全部已映射目录执行一次扫描（含新增/修改热加载、删除热卸载），
    返回 {"enabled","loaded","scanned","unloaded"}。供 watcher 循环与 CLI 调用。
    """
    return scan_skills_dir(None)


def ensure_hotload(root: Optional[str] = None) -> Dict[str, Any]:
    """幂等热加载入口：把工程 skills 目录（含子目录）映射并扫描。

    root: 项目根；缺省取 config.SKILLS_DIR 或自动推断 backend/agents/../../skills。
    与 load_builtin_domains 兼容并存：只增不重置，可被初始化链路重复调用。
    """
    try:
        from backend import config as _cfg
        cfg_base = str(getattr(_cfg, "SKILLS_DIR", ""))
    except Exception:  # noqa: BLE001
        cfg_base = ""
    if root:
        cand = os.path.join(str(root), "skills")
        if os.path.isdir(cand):
            base = cand
        else:
            base = str(root)
    elif cfg_base:
        base = cfg_base
    else:
        base = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "skills"))
    if not os.path.isdir(base):
        return {"enabled": True, "loaded": 0, "scanned": 0, "dir": str(base), "mapped": False}
    register_skill_dir("project_skills", base)
    # [P1-DYNSYNC 2026-10-24] 事件驱动监控扩展目录：desktop_gui_parts 与 backend/skills
    # 存在则一并映射（其 .json/.md 技能定义参与热加载/热卸载；.py 不识别即跳过）。
    for alias, rel in (("desktop_gui_parts", "desktop_gui_parts"),
                       ("backend_skills", os.path.join("backend", "skills"))):
        cand = os.path.join(os.path.dirname(base), rel) if alias == "backend_skills" \
            else os.path.join(str(root or os.path.dirname(base)), rel)
        if os.path.isdir(cand):
            register_skill_dir(alias, cand)
    res = scan_skills_dir(None)
    res["dir"] = str(base)
    res["mapped"] = True
    return res
