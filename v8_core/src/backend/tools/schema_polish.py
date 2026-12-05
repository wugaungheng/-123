"""工具 schema 后处理：[TOOL-SLIM 2026-11-05]

只作用于 list_tools() 输出的 schema（模型可见面），不改变工具实现、不改变
注册表内部的 get()/call() 行为，可整体删除回滚。

三件事：
1. enum 注入：把 action/scope/category 这类"自由文本但取值有限"的字段补成
   枚举，减少模型写出非法值（实测 v2 模型 43/138 条参数不精确即源于此）。
2. verify_artifact 参数收敛：17 个可见参数压到 6 个核心参数，其余保留在实现里
   （调用仍可用），只从模型可见面移除，降低 schema 噪声与误填。
3. required 引导：date_calculator.base 标为必填（仅 schema 层提示，运行时
   _check_required_params 读工具自身声明，不受影响，不会误伤内部调用）。
"""
from __future__ import annotations

import copy
from typing import Any
__all__ = ["polish_schema", "polish_all"]

# 工具名 -> {参数名: 允许取值}
_ENUM_TABLE: dict[str, dict[str, list[str]]] = {
    "desktop_control": {
        "action": ["click", "double_click", "right_click", "move", "type",
                   "hotkey", "screenshot", "locate", "scroll", "drag",
                   "get_screen_size", "open_path"],
    },
    "browser_use": {
        "action": ["status", "open", "ask_deepseek", "read_page", "screenshot"],
    },
    "wsl_executor": {"action": ["check", "execute"]},
    "wgh_script": {"action": ["add", "remove", "list"]},
    "env_probe": {"scope": ["all", "browser", "ollama", "ports", "deps", "runtime"]},
    "memory_search_v2": {
        "category": ["general", "evolution", "failure_lesson", "merged"],
    },
    "ocr": {"language": ["chi_sim+eng", "chi_sim", "eng"]},
}

# 工具名 -> 允许出现在模型可见面的参数准入集合
_PARAM_CONTRACT: dict[str, list[str]] = {
    "verify_artifact": ["type", "path", "code", "min_size", "contains",
                        "require_nonblank"],
}

# 工具名 -> 追加的 required（仅 schema 层）
_EXTRA_REQUIRED: dict[str, list[str]] = {
    "date_calculator": ["base"],
}

# 描述瘦身上限（字符）；超长描述是 prompt token 的主要来源
_DESC_MAX = 200


def _trim_desc(obj: dict[str, Any]) -> None:
    d = obj.get("description")
    if isinstance(d, str) and len(d) > _DESC_MAX:
        obj["description"] = d[:_DESC_MAX].rstrip() + "…"


def polish_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """对单个工具 schema 应用全部后处理规则（输入不被修改）。"""
    try:
        out = copy.deepcopy(schema)
    except Exception:  # noqa: BLE001  fail-safe：原样返回
        return schema
    fn = out.get("function", out)
    name = str(fn.get("name") or "")
    params = fn.get("parameters")
    if not isinstance(params, dict):
        return out
    props = params.get("properties")
    if isinstance(props, dict):
        # 1) 参数准入集合收敛
        allow = _PARAM_CONTRACT.get(name)
        if allow:
            params["properties"] = {k: v for k, v in props.items() if k in allow}
            props = params["properties"]
        # 2) enum 注入
        for pname, values in (_ENUM_TABLE.get(name) or {}).items():
            p = props.get(pname)
            if isinstance(p, dict):
                p["enum"] = list(values)
        # 3) 描述瘦身
        _trim_desc(fn)
        for p in props.values():
            if isinstance(p, dict):
                _trim_desc(p)
    # 4) required 追加
    extra = _EXTRA_REQUIRED.get(name)
    if extra:
        req = list(params.get("required") or [])
        for k in extra:
            if k not in req:
                req.append(k)
        params["required"] = req
    return out


def polish_all(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [polish_schema(t) for t in tools]
