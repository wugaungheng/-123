"""阶段1.5 · Stirrup 独立环境轻量加载器（backend/gh_standalone_loader.py）。

背景：backend/evolution/__init__.py 会连带导入 evolution.model（依赖 torch），
而 Stirrup 运行在独立 Python 3.12 venv（venv_stirrup）中，不安装 torch。
若在 venv_stirrup 中直接 `from backend.evolution import gh_upload` 会因
ModuleNotFoundError(torch) 失败。

方案：本加载器按文件路径用 importlib 加载 gh_upload/gh_private_task/
gh_push_pr_tool/stirrup_runner，仅依赖 `import backend`（backend/__init__
不依赖 torch），使这些模块在 venv_stirrup 与主环境双轨可用。

约束：加载后的模块以 sys.modules 唯一名缓存，保证同一进程内单例；
严禁用于依赖 torch 的演化模型模块。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any
__all__ = ["load_gh_upload", "load_gh_private_task", "load_gh_push_pr_tool", "load_stirrup_runner"]

_EVOL_DIR = Path(__file__).resolve().parent / "evolution"


def load_gh_upload() -> Any:
    return _load("gh_upload", "gh_upload.py")


def load_gh_private_task() -> Any:
    return _load("gh_private_task", "gh_private_task.py")


def load_gh_push_pr_tool() -> Any:
    return _load("gh_push_pr_tool", "gh_push_pr_tool.py")


def load_stirrup_runner() -> Any:
    return _load("stirrup_runner", "stirrup_runner.py")


def _load(key: str, filename: str) -> Any:
    module_name = "_ire_standalone_{}".format(key)
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    target = _EVOL_DIR / filename
    if not target.is_file():
        raise FileNotFoundError("加载目标不存在: {}".format(target))
    spec = importlib.util.spec_from_file_location(module_name, target)
    if spec is None or spec.loader is None:
        raise ImportError("无法构造 spec: {}".format(target))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


if __name__ == "__main__":
    print("loader ok")