"""P0-① 输出预算策略：解除 2048 硬编码腰斩（外置可配 + 与后端 ctx 容量匹配）。

背景（方案 P0-1 取证定位）：
- backend/core/cognitive.py:3649 `max_tokens=min(settings.max_tokens, 2048)`
- backend/agents/subagent_manager.py:425 `max_tokens=2048`
两处硬编码把输出预算钉死在 2048；叠加 self_healing 高熵态压缩后，表现为
"长文被砍半 / 工具调用 JSON 在 2k 处截断成畸形参数"。

落地方式（旁路，不改 A 类文件）：
- 策略外置 data/runtime_policy.json -> output_budget；
- 运行时包装真实客户端类（LocalLLM，兼容 LLMClient 别名）的
  generate / generate_stream：当入参 max_tokens 落在
  [min_source_tokens, floor) 区间时抬升到 floor（上限 hard_cap_tokens），
  local 后端与 API 后端分别取 floor_tokens / api_floor_tokens；
- 抬升只抬"被腰斩的中间档"，不动 max_tokens<=0（走后端默认）与刻意压小的
  极小额度（< min_source_tokens，如 64/512 的分类/摘要调用）；
- 抬升后仍由 llm 自身的 ctx 预算守卫（_budgeted_num_predict /
  _fit_messages_to_ctx）二次兜底，不会因为抬升而超窗截断历史；
- 一键回滚：config.OUTPUT_BUDGET_POLICY_ENABLED=False 或策略文件 enabled=false。
"""

from __future__ import annotations

import functools
import inspect
import json
import logging
import os
import threading
import time
from typing import Any

from . import config
from . import policy_loader
__all__ = ["resolve_output_tokens", "is_enabled", "resolve_client_class", "install_llm_hook", "install", "status"]

logger = logging.getLogger("ire_agi.runtime.output_budget")

_LOCK = threading.RLock()
_INSTALLED = False
_INSTALL_INFO: dict[str, Any] = {}
_STATS = {"calls": 0, "lifted": 0, "last_lift": None}

_DEFAULT: dict[str, Any] = {
    "enabled": True,
    "floor_tokens": 8192,      # 本地后端（ollama / llamacpp）
    "api_floor_tokens": 8192,  # API 后端（deepseek-chat 等）
    "hard_cap_tokens": 16384,
    "min_source_tokens": 2048,  # 仅当请求值 >= 该值才抬升（保护刻意压小的调用）
    "audit_log": "logs/output_budget_audit.jsonl",
}


def _policy() -> dict:
    raw = policy_loader.policy("runtime_policy.json")
    section = raw.get("output_budget") if isinstance(raw, dict) else None
    merged = dict(_DEFAULT)
    if isinstance(section, dict):
        merged.update({k: v for k, v in section.items()})
    return merged


def _as_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except Exception:  # noqa: BLE001
        return fallback


def _audit(record: dict) -> None:
    try:
        pol = _policy()
        rel = str(pol.get("audit_log") or "").replace("\\", "/")
        if not rel:
            return
        path = os.path.join(policy_loader.project_root(), rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def resolve_output_tokens(requested: Any, *, backend: str = "", source: str = "") -> int:
    """把被腰斩的输出预算抬到策略下限；不满足条件时原样返回。"""
    try:
        n = int(requested)
    except Exception:  # noqa: BLE001
        try:
            return int(requested or 0)
        except Exception:  # noqa: BLE001
            return 0
    if n <= 0:
        return n  # 0 / -1 = 交给后端默认，不动
    if os.environ.get("IRE_OUTPUT_BUDGET_OFF") == "1":
        return n
    pol = _policy()
    if not bool(getattr(config, "OUTPUT_BUDGET_POLICY_ENABLED", True)) or not bool(
            pol.get("enabled", True)):
        return n
    floor = _as_int(pol.get("api_floor_tokens") if str(backend).lower() == "api"
                    else pol.get("floor_tokens"), 8192)
    min_source = _as_int(pol.get("min_source_tokens"), 2048)
    hard_cap = _as_int(pol.get("hard_cap_tokens"), 16384)
    if floor <= 0 or n >= floor or n < min_source:
        return n
    lifted = min(max(n, floor), max(hard_cap, floor))
    with _LOCK:
        _STATS["lifted"] += 1
        _STATS["last_lift"] = {"from": n, "to": lifted, "source": source,
                               "backend": backend, "ts": time.time()}
    if lifted != n:
        logger.info("输出预算抬升：%s -> %s（source=%s backend=%s，策略 data/runtime_policy.json）",
                    n, lifted, source or "?", backend or "?")
        _audit({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "output_budget_lift",
                "from": n, "to": lifted, "source": source, "backend": backend,
                "policy": {"floor_tokens": floor, "hard_cap_tokens": hard_cap,
                           "min_source_tokens": min_source}})
    return lifted




def is_enabled() -> bool:
    pol = _policy()
    return bool(getattr(config, "OUTPUT_BUDGET_POLICY_ENABLED", True)) and bool(
        pol.get("enabled", True))


def _wrap_method(orig, method_name: str):
    try:
        params = list(inspect.signature(orig).parameters.keys())
    except (TypeError, ValueError):
        params = []
    pos = params.index("max_tokens") if "max_tokens" in params else None

    @functools.wraps(orig)
    def wrapper(self, *args, **kwargs):
        try:
            backend = str(getattr(self, "backend", "") or "")
            if "max_tokens" in kwargs:
                kwargs["max_tokens"] = resolve_output_tokens(
                    kwargs.get("max_tokens"), backend=backend, source=method_name)
            elif pos is not None and pos >= 1 and len(args) >= pos:
                new_args = list(args)
                new_args[pos - 1] = resolve_output_tokens(
                    new_args[pos - 1], backend=backend, source=method_name)
                args = tuple(new_args)
        except Exception as exc:  # noqa: BLE001
            logger.debug("输出预算策略异常，按原值下发：%s", exc)
        return orig(self, *args, **kwargs)

    wrapper._ire_output_budget_wrapper = True  # type: ignore[attr-defined]
    return wrapper


_CLIENT_CLASS_CANDIDATES = ("LLMClient", "LocalLLM")
_GENERATE_METHODS = ("generate", "generate_stream", "stream")


def resolve_client_class(llm_module: Any):
    """定位真实 LLM 客户端类，返回 (cls, name)；定位不到返回 (None, "")。

    顺序：候选名（LLMClient -> LocalLLM）-> 兜底扫描模块内具备
    generate / generate_stream 的类。避免因类名变更导致挂载静默失效。
    """
    for name in _CLIENT_CLASS_CANDIDATES:
        cls = getattr(llm_module, name, None)
        if isinstance(cls, type):
            return cls, name
    for name, obj in vars(llm_module).items():
        if isinstance(obj, type) and (
                callable(getattr(obj, "generate", None))
                or callable(getattr(obj, "generate_stream", None))):
            return obj, name
    return None, ""


def install_llm_hook(llm_module: Any = None, force: bool = False) -> dict:
    """挂载输出预算策略（幂等）。

    P0-① 修复（2026-09-23，核查发现原实现恒失败）：
    原实现硬取 `LLMClient`，但 backend/llm.py 中真实类名为 `LocalLLM`，
    getattr 抛 AttributeError 后被总线异常屏障吞掉，导致该层等同未挂载；
    同时只包装了 `generate`/`stream`（后者在 LocalLLM 上不存在），漏掉 GUI
    主链路所用的 `generate_stream`。现改为：候选类名顺序回退 + 方法名按存在性挂载。
    """
    global _INSTALLED, _INSTALL_INFO
    with _LOCK:
        if _INSTALLED and not force:
            return dict(_INSTALL_INFO)
        if not bool(getattr(config, "OUTPUT_BUDGET_POLICY_ENABLED", True)):
            return {"installed": False, "reason": "config.OUTPUT_BUDGET_POLICY_ENABLED=False"}
        if llm_module is None:
            try:
                from . import llm as llm_module  # type: ignore
            except Exception as exc:  # noqa: BLE001
                return {"installed": False, "reason": f"llm 导入失败：{exc}"}
        client_cls, cls_name = resolve_client_class(llm_module)
        if client_cls is None:
            return {"installed": False,
                    "reason": f"未定位到 LLM 客户端类（候选名 {list(_CLIENT_CLASS_CANDIDATES)}）"}

        patched = []
        for name in _GENERATE_METHODS:
            orig = getattr(client_cls, name, None)
            if not callable(orig) or getattr(orig, "_ire_output_budget_wrapper", False):
                continue
            try:
                setattr(client_cls, name, _wrap_method(orig, name))
                patched.append(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("包装 %s.%s 失败：%s", cls_name, name, exc)
        _INSTALLED = True
        _INSTALL_INFO = {"installed": bool(patched), "client_class": cls_name,
                         "patched_methods": patched,
                         "policy_file": os.path.join(policy_loader.project_root(),
                                                     "data", "runtime_policy.json")}
        logger.info("输出预算策略已挂载：%s", _INSTALL_INFO)
        return dict(_INSTALL_INFO)


def install() -> dict:
    """延迟安装入口（由 runtime_patch 在 backend.llm 就绪后调用）。"""
    return install_llm_hook()


def status() -> dict:
    with _LOCK:
        return {"installed": _INSTALLED, "info": dict(_INSTALL_INFO),
                "stats": dict(_STATS), "policy": _policy()}
