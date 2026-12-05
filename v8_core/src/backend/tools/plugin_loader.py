"""能力插件加载器（DYNAMIC-IFACE 2026-10-11 阶段一）。

扫描能力插件目录（config.DYNAMIC_PLUGIN_DIR，默认 backend/tools/plugins，
初始为空）中的 *.py 模块，importlib 动态加载。

安全边界：
- 总开关 config.DYNAMIC_REGISTRY_ENABLED（False = 零扫描零加载）；
- 自动加载开关 config.PLUGIN_AUTO_LOAD；
- 模块名准入集合前缀 config.DYNAMIC_REGISTRY_PLUGIN_PREFIX（默认 "plugin_"）；
- 单个插件失败仅记日志（fail-safe），不影响其余插件与主链启动；
- 插件工具注册进 ToolRegistry 后与内置 51 工具走同一条执行链
  （registry.call → preflight，免疫闸 / risk_guard 不绕过）。

插件协议（模块内可选函数）：
  def create_tool() -> BaseTool | None                 # 注册为可执行工具
  def register_capability(dynamic_registry, tool_registry) -> dict | None
                                                       # 自定义注册（可注册纯元数据能力）
模块级常量（可选）：
  PLUGIN_VERSION / PLUGIN_GROUP / PLUGIN_RISK_LEVEL /
  PLUGIN_READONLY / PLUGIN_TIMEOUT
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any
__all__ = ["load_plugins"]

logger = logging.getLogger("ire_agi.tools.plugin_loader")


def _plugin_dir() -> Path:
    override = globals().get("_plugin_dir_override")
    if override:
        return Path(override)
    try:
        from .. import config
        p = getattr(config, "DYNAMIC_PLUGIN_DIR", None) or getattr(config, "PLUGIN_DIR", None)
        if p:
            return Path(p)
    except Exception:  # noqa: BLE001
        pass
    return Path("backend/tools/plugins")


def _plugin_prefix() -> str:
    try:
        from .. import config
        return str(getattr(config, "DYNAMIC_REGISTRY_PLUGIN_PREFIX", "plugin_"))
    except Exception:  # noqa: BLE001
        return "plugin_"


def _enabled() -> bool:
    """总开关 + 自动加载开关（任一异常按默认 True 处理，零配置可用）。"""
    try:
        from .. import config
        if not bool(getattr(config, "DYNAMIC_REGISTRY_ENABLED", True)):
            return False
        return bool(getattr(config, "PLUGIN_AUTO_LOAD", True))
    except Exception:  # noqa: BLE001
        return True


def load_plugins(tool_registry: Any, dynamic_registry: Any) -> list[dict[str, Any]]:
    """扫描并加载能力插件。

    返回 [{module, ok, error?, capabilities_added?}]；无插件目录/总开关关闭时返回 []。
    """
    if not _enabled():
        logger.info("能力插件加载被开关禁用（DYNAMIC_REGISTRY_ENABLED / PLUGIN_AUTO_LOAD）")
        return []
    pdir = _plugin_dir()
    try:
        pdir.mkdir(parents=True, exist_ok=True)
        files = sorted(pdir.glob("*.py"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("能力插件目录不可用: %s", exc)
        return []
    prefix = _plugin_prefix()
    out: list[dict[str, Any]] = []
    for f in files:
        mod_name = f.stem
        if not mod_name.startswith(prefix):
            logger.info("跳过插件模块（清单前缀不匹配）: %s", mod_name)
            continue
        rec: dict[str, Any] = {"module": mod_name, "ok": False, "error": None}
        try:
            spec = importlib.util.spec_from_file_location(mod_name, f)
            if spec is None or spec.loader is None:
                raise ImportError("模块 spec 构建失败")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            added = 0
            # 协议 1：create_tool() -> BaseTool
            creator = getattr(mod, "create_tool", None)
            if callable(creator):
                tool = creator()
                if tool is not None and getattr(tool, "name", None):
                    tool_registry.register(tool)
                    meta = {
                        "version": str(getattr(mod, "PLUGIN_VERSION", "1.0")),
                        "group": str(getattr(mod, "PLUGIN_GROUP", "plugin")),
                        "risk_level": str(getattr(mod, "PLUGIN_RISK_LEVEL", "medium")),
                        "readonly": bool(getattr(mod, "PLUGIN_READONLY", False)),
                        "timeout": float(getattr(mod, "PLUGIN_TIMEOUT", 30.0) or 30.0),
                        "owner": f"plugin:{mod_name}",
                    }
                    r_ok, _r_msg = dynamic_registry.register(
                        tool.name, meta, owner=f"plugin:{mod_name}")
                    if r_ok:
                        added += 1
            # 协议 2：register_capability(dynamic_registry, tool_registry)
            registrar = getattr(mod, "register_capability", None)
            if callable(registrar):
                try:
                    res = registrar(dynamic_registry, tool_registry)
                    if isinstance(res, dict) and isinstance(res.get("registered"), list):
                        added += len(res["registered"])
                except Exception as exc:  # noqa: BLE001
                    logger.warning("插件 %s register_capability 失败: %s", mod_name, exc)
            rec.update({"ok": True, "capabilities_added": added})
        except Exception as exc:  # noqa: BLE001 —— fail-safe：单插件失败不阻断启动
            rec["error"] = f"{type(exc).__name__}: {exc}"
            logger.warning("能力插件 %s 加载失败（fail-safe 跳过）: %s", mod_name, exc)
        finally:
            out.append(rec)
    return out
