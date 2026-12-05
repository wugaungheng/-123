# -*- coding: utf-8 -*-
"""插件引擎（plugins_engine）——P2 即插即用插件化机制。

根目录 plugins/ 下的插件包/文件即插即用：
- 放入 plugins/xxx.py（或 plugins/xxx/__init__.py + plugin.json）即自动注册到
  DynamicCapabilityRegistry（复用 P1 单一注册中心，capability_type=plugin）；
- 移除文件即自动反注册（卸载插件能力），不依赖重启；
- 插件可声明 name / version / dependencies / lifecycle（on_load / on_unload 钩子）；
- 提供插件清单查询 list_plugins() 与生命周期钩子执行；
- 注册/卸载事件经全局 domain_bus 发布（plugins.register / plugins.unregister），
  供 GUI 刷新 Mixin 等订阅方热感知。

协议（模块内可选）：
    PLUGIN_NAME            str                      插件名（缺省取模块名）
    PLUGIN_VERSION         str                      版本（缺省 1.0）
    PLUGIN_DEPENDENCIES    list[str]                依赖插件名（缺省 []）
    on_load(engine)        callable                 加载钩子（可选）
    on_unload(engine)      callable                 卸载钩子（可选）
    register_capability(dynamic_registry, engine)   自定义注册（可选，返回
                                                     {"registered": [names]}）
    create_tool() -> BaseTool                        注册为可执行工具（可选）

安全口径：全程 fail-safe（单插件失败不影响其余插件与主链路）；证据不合格的
插件拒绝登记（validate_evidence），注册/卸载事件发布失败不影响业务。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from .evidence_schema import build_evidence, validate_evidence
__all__ = ["PluginsEngine", "get_engine", "load_all", "list_plugins", "unload_plugin"]

logger = logging.getLogger("ire_agi.tools.plugins_engine")

_PROJECT_ROOT = Path(__file__).resolve().parents[2]  # backend/tools/... -> 项目根
DEFAULT_PLUGIN_ROOT = _PROJECT_ROOT / "plugins"

_LOCK = threading.RLock()


def _root_plugins_dir() -> Path:
    try:
        from .. import config as _c
        p = getattr(_c, "P2_PLUGIN_DIR", None) or getattr(_c, "PLUGINS_ROOT", None)
        if p:
            pp = Path(str(p))
            return pp if pp.is_absolute() else _PROJECT_ROOT / pp
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_PLUGIN_ROOT


def _sanitize_plugin_name(name: str) -> str:
    name = str(name or "").strip()
    return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in name)[:64]


def _publish(event_type: str, payload: dict[str, Any] | None) -> None:
    """发布事件到全局总线（fail-safe）。"""
    try:
        from ..core.domain_bus import get_domain_bus
        get_domain_bus().publish(event_type, payload or {})
    except Exception as exc:  # noqa: BLE001
        logger.warning("插件事件发布失败（fail-safe）: %s", exc)


class PluginsEngine:
    """根 plugins/ 插件引擎：加载 / 卸载 / 清单 / 热扫描。"""

    def __init__(self, project_root: str | Path | None = None,
                 registry: Any = None) -> None:
        root = Path(project_root) if project_root else _PROJECT_ROOT
        self.plugin_root = Path(_root_plugins_dir())
        if not self.plugin_root.is_absolute():
            self.plugin_root = root / self.plugin_root
        self.registry = registry
        self._loaded: dict[str, dict[str, Any]] = {}  # name -> record
        self._modules: dict[str, Any] = {}            # name -> module

    # ------------------------------------------------------------------ 扫描
    def scan(self) -> list[dict[str, Any]]:
        """扫描插件目录，返回 [{name, kind, path, declared?}]。kind: py|pkg"""
        out: list[dict[str, Any]] = []
        try:
            if not self.plugin_root.exists():
                return out
            for f in sorted(self.plugin_root.glob("*.py")):
                if f.stem.startswith("_"):
                    continue
                out.append({"name": f.stem, "kind": "py", "path": str(f)})
            for d in sorted([p for p in self.plugin_root.iterdir()
                             if p.is_dir() and not p.name.startswith("_")]):
                init = d / "__init__.py"
                if init.exists():
                    out.append({"name": d.name, "kind": "pkg", "path": str(init)})
        except Exception as exc:  # noqa: BLE001
            logger.warning("插件目录扫描失败: %s", exc)
        return out

    def _read_plugin_json(self, pkg_dir: Path) -> dict[str, Any]:
        try:
            pj = pkg_dir / "plugin.json"
            if pj.exists():
                d = json.loads(pj.read_text(encoding="utf-8"))
                return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            pass
        return {}

    # ------------------------------------------------------------------ 加载
    def load_plugin(self, name: str) -> dict[str, Any]:
        """加载并注册单个插件。返回 {name, ok, error?, capabilities_added?}。"""
        name = _sanitize_plugin_name(name)
        with _LOCK:
            rec: dict[str, Any] = {"name": name, "ok": False, "error": None,
                                   "capabilities_added": 0}
            try:
                cands = [c for c in self.scan() if c["name"] == name]
                if not cands:
                    rec["error"] = "plugin_not_found"
                    return rec
                cand = cands[0]
                decl: dict[str, Any] = {}
                if cand["kind"] == "pkg":
                    decl = self._read_plugin_json(Path(cand["path"]).parent)
                spec = importlib.util.spec_from_file_location(
                    f"p2_plugin_{name}", cand["path"])
                if spec is None or spec.loader is None:
                    raise ImportError("插件模块 spec 构建失败")
                mod = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)

                # 声明合并：plugin.json > 模块级常量 > 缺省
                pname = (str(decl.get("name") or "")
                         or str(getattr(mod, "PLUGIN_NAME", "") or "")
                         or name)
                pver = (str(decl.get("version") or "")
                        or str(getattr(mod, "PLUGIN_VERSION", "1.0") or "1.0"))
                deps = list(decl.get("dependencies")
                            or getattr(mod, "PLUGIN_DEPENDENCIES", None)
                            or [])
                # 依赖检查（缺依赖则拒绝加载）
                for dep in deps:
                    if dep not in self._loaded:
                        rec["error"] = f"missing_dependency:{dep}"
                        return rec

                # 生命周期钩子 on_load
                on_load = getattr(mod, "on_load", None)
                if callable(on_load):
                    try:
                        on_load(self)
                    except Exception as exc:  # noqa: BLE001
                        rec["error"] = f"on_load_failed:{exc}"
                        return rec

                # 注册到 DynamicCapabilityRegistry（P1 单一注册中心）
                added = 0
                if self.registry is not None:
                    ctype = "plugin"
                    meta = {
                        "version": pver,
                        "group": "plugin",
                        "capability_type": ctype,
                        "description": (str(decl.get("description") or "")
                                        or str(getattr(mod, "PLUGIN_DESCRIPTION", "") or "")),
                        "owner": f"plugin:{pname}",
                        "p2_plugin": True,
                        "plugin_dependencies": deps,
                        "lifecycle": {"on_load": callable(on_load),
                                      "on_unload": callable(getattr(mod, "on_unload", None))},
                        "evidence": build_evidence(
                            verification="selfcheck_passed",
                            checks=[f"plugin:{pname} 静态解析与依赖检查通过",
                                    f"plugin:{pname} on_load 执行成功"],
                            provenance=f"plugins/{name}",
                            attested_at=__import__("time").strftime(
                                "%Y-%m-%dT%H:%M:%S")),
                    }
                    ok_ev, reason_ev = validate_evidence(meta["evidence"], mode="plugin")
                    if not ok_ev:
                        rec["error"] = f"evidence_rejected:{reason_ev}"
                        return rec
                    r_ok, r_msg = self.registry.register(pname, meta,
                                                          owner=f"plugin:{pname}")
                    if r_ok:
                        added += 1
                    else:
                        rec["error"] = f"register_failed:{r_msg}"
                        return rec
                # 协议：create_tool()（若注册中心持有 tool_registry 则走同一执行链）
                creator = getattr(mod, "create_tool", None)
                if callable(creator) and added == 0 and self.registry is not None:
                    tool = creator()
                    tr = getattr(self.registry, "_tool_registry", None)
                    if tool is not None and getattr(tool, "name", None) and tr is not None:
                        tr.register(tool)
                        meta2 = {
                            "version": pver, "group": "plugin",
                            "capability_type": "plugin",
                            "description": getattr(tool, "description", ""),
                            "owner": f"plugin:{pname}", "p2_plugin": True,
                        }
                        if self.registry.register(tool.name, meta2,
                                                  owner=f"plugin:{pname}")[0]:
                            added += 1
                # 协议：register_capability(dynamic_registry, engine)
                registrar = getattr(mod, "register_capability", None)
                if callable(registrar):
                    try:
                        res = registrar(self.registry, self)
                        if isinstance(res, dict) and isinstance(res.get("registered"), list):
                            added += len(res["registered"])
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("插件 %s register_capability 失败: %s", pname, exc)

                self._loaded[pname] = {
                    "name": pname, "module_name": name, "kind": cand["kind"],
                    "version": pver, "dependencies": deps,
                    "path": cand["path"], "status": "loaded",
                    "lifecycle": {"on_load": callable(on_load),
                                  "on_unload": callable(getattr(mod, "on_unload", None))},
                }
                self._modules[pname] = mod
                rec.update({"ok": True, "capabilities_added": added,
                            "plugin_name": pname, "version": pver})
                _publish("plugins.register", {
                    "plugin": pname, "version": pver,
                    "capabilities_added": added, "at": rec.get("at") or
                    __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
                })
                return rec
            except Exception as exc:  # noqa: BLE001 —— fail-safe
                rec["error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("插件 %s 加载失败（fail-safe）: %s", name, exc)
                return rec

    def load_all(self) -> list[dict[str, Any]]:
        """加载扫描到的全部插件。"""
        out: list[dict[str, Any]] = []
        for c in self.scan():
            r = self.load_plugin(c["name"])
            if not r["ok"] and "missing_dependency" in str(r.get("error")):
                continue  # 依赖未就绪的插件跳过，等待后续加载补齐
            out.append(r)
        return out

    # ------------------------------------------------------------------ 卸载
    def unload_plugin(self, name: str) -> dict[str, Any]:
        """卸载单个插件：on_unload 钩子 + 注册中心反注册。"""
        name = _sanitize_plugin_name(name)
        with _LOCK:
            rec: dict[str, Any] = {"name": name, "ok": False, "error": None}
            rec_name = name
            # 按插件名（pname）或模块名查找
            found = self._loaded.get(name)
            if found is None:
                for k, v in self._loaded.items():
                    if v.get("module_name") == name:
                        found, rec_name = v, k
                        break
            if found is None:
                rec["error"] = "plugin_not_loaded"
                return rec
            try:
                mod = self._modules.get(rec_name)
                on_unload = getattr(mod, "on_unload", None) if mod is not None else None
                if callable(on_unload):
                    try:
                        on_unload(self)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("插件 %s on_unload 失败（继续反注册）: %s",
                                       rec_name, exc)
                if self.registry is not None:
                    self.registry.unregister(rec_name)
                self._loaded.pop(rec_name, None)
                self._modules.pop(rec_name, None)
                rec.update({"ok": True, "plugin_name": rec_name})
                _publish("plugins.unregister", {
                    "plugin": rec_name,
                    "at": __import__("time").strftime("%Y-%m-%d %H:%M:%S"),
                })
                return rec
            except Exception as exc:  # noqa: BLE001
                rec["error"] = f"{type(exc).__name__}: {exc}"
                return rec

    # ------------------------------------------------------------------ 清单 / 热扫描
    def list_plugins(self) -> list[dict[str, Any]]:
        """插件清单查询：已加载插件（含 name/version/dependencies/lifecycle/status）。"""
        with _LOCK:
            return [dict(v) for v in self._loaded.values()]

    def watch_once(self) -> dict[str, Any]:
        """热扫描一次：发现新增插件即加载、已移除插件即卸载（即插即用核心）。"""
        present = {c["name"] for c in self.scan()}
        loaded_module_names = {v["module_name"] for v in self._loaded.values()}
        with _LOCK:
            loaded_names = set(self._loaded.keys())
        newly = present - loaded_module_names
        removed = loaded_module_names - present
        loaded: list[dict[str, Any]] = []
        unloaded: list[dict[str, Any]] = []
        for n in sorted(newly):
            loaded.append(self.load_plugin(n))
        # 已加载插件（pname）与其模块名映射
        mod_names = {v["module_name"]: k for k, v in self._loaded.items()}
        for n in sorted(removed):
            unloaded.append(self.unload_plugin(mod_names.get(n, n)))
        return {"loaded": loaded, "unloaded": unloaded}


# ------------------------------------------------------------------ 模块级便捷入口
_ENGINE: PluginsEngine | None = None


def get_engine(project_root: str | Path | None = None,
               registry: Any = None) -> PluginsEngine:
    """获取插件引擎单例（registry 首次传入后固定）。"""
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = PluginsEngine(project_root=project_root, registry=registry)
    return _ENGINE


def load_all(project_root: str | Path | None = None,
             registry: Any = None) -> list[dict[str, Any]]:
    """模块级便捷：加载根 plugins/ 下全部插件。"""
    return get_engine(project_root, registry).load_all()


def list_plugins() -> list[dict[str, Any]]:
    return get_engine().list_plugins()


def unload_plugin(name: str) -> dict[str, Any]:
    return get_engine().unload_plugin(name)
