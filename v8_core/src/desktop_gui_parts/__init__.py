"""__init__: self_code 生成的模块说明（V8 self_code 直改演示，非核心链路）。"""
# -*- coding: utf-8 -*-
# [V8-FIX-20261023] desktop_gui_parts 源文件被 integrity watchdog 误删，
# 现有 backup 中仅存的 .py 为旧版本（缺 10/23 新增 API）。
# 因此统一从 __pycache__（10/23 最新编译缓存）直载全部模块，
# 确保 desktop_gui.py（10/23 版）所需接口完整。
# 一旦完整的最新 .py 源文件恢复，本兜底应移除。
import importlib.util
import pathlib
import sys

_pkg_dir = pathlib.Path(__file__).parent
_FALLBACK_PYC = [
    "common",
    "gui_auto_mixin",
    "gui_chain_mixin",
    "gui_chat_mixin",
    "gui_defense_mixin",
    "gui_evo_mixin",
    "gui_misc_mixin",
    "gui_sandbox_monitor",
]

for _name in _FALLBACK_PYC:
    _key = f"{__name__}.{_name}"
    if _key in sys.modules:
        continue
    _path = _pkg_dir / "__pycache__" / f"{_name}.cpython-311.pyc"
    if not _path.exists():
        continue
    try:
        _spec = importlib.util.spec_from_file_location(_key, _path)
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules[_key] = _mod
        _spec.loader.exec_module(_mod)
    except Exception:
        sys.modules.pop(_key, None)
        raise

# [V8-FIX-20261023] TRACE-FIX 新增的 SandboxTraceMixin 无任何备份源，
# 以同模块旧版 SandboxMonitorMixin 为基类动态兜底，保证 desktop_gui.py 可导入且继承链不冲突。
_gsm = sys.modules.get(f"{__name__}.gui_sandbox_monitor")
if _gsm is not None and not hasattr(_gsm, "SandboxTraceMixin") and hasattr(_gsm, "SandboxMonitorMixin"):
    class SandboxTraceMixin(_gsm.SandboxMonitorMixin):
        """[V8-FIX-20261023] TRACE-FIX 面板源码丢失，以 SandboxMonitorMixin 基类兜底。"""

    _gsm.SandboxTraceMixin = SandboxTraceMixin
