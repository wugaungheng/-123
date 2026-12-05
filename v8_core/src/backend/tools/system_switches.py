# -*- coding: utf-8 -*-
"""V8 系统功能开关统一控制（WGH 通用化 A 部分，2026-10-23）。

统一「功能开关」持久化：data/system_switches.json
  - allow_recursion : 允许递归（self_iteration.run_recursive force 强驱动）
  - sandbox_scan    : 沙箱自我扫描（v8_code_sandbox self_scan 环节）

由 GUI 开关控件与 WGH 对话指令共同读写（单一事实源）：
  - GUI：演化监控页开关控件直接调 set_switch / get_switch；
  - WGH：wgh_closed_loop.run_closed_loop 的 switch 专用分支调本模块；
  - 沙箱：v8_sandbox_config.scan_enabled_dynamic() 运行时读取本开关，
    沙箱循环每轮刷新（热更新）；递归策略在 run_recursive 入口读取。

注意：allow_recursion / sandbox_scan 开关是「运行期策略开关」，不代表
环境变量已被修改。环境变量优先于开关文件（env 显式设置时以 env 为准），
开关文件修改对已在运行的实例按模块说明生效（递归=下次 run_recursive
调用即生效；扫描=沙箱循环下一轮 epoch 生效），无需重启 GUI；若希望
环境变量与开关文件长期一致，请同步修改启动脚本。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional
__all__ = ["switches_path", "load_switches", "get_switch", "set_switch", "status", "resolve_switch_name"]

_PROJECT_ROOT = Path(os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..")))
_SWITCHES_PATH = _PROJECT_ROOT / "data" / "system_switches.json"

DEFAULT_SWITCHES: Dict[str, bool] = {
    "allow_recursion": False,
    "sandbox_scan": False,
}
KNOWN_SWITCHES: tuple = tuple(DEFAULT_SWITCHES.keys())

# 中文别名 → 开关名（WGH 指令解析用）
SWITCH_ALIASES: Dict[str, str] = {
    "allow_recursion": "allow_recursion",
    "递归": "allow_recursion",
    "允许递归": "allow_recursion",
    "递归演化": "allow_recursion",
    "sandbox_scan": "sandbox_scan",
    "自我扫描": "sandbox_scan",
    "扫描": "sandbox_scan",
    "沙箱扫描": "sandbox_scan",
    "自我扫描功能": "sandbox_scan",
}


def switches_path() -> Path:
    return _SWITCHES_PATH


def load_switches() -> Dict[str, Any]:
    """读取开关文件；缺失/损坏时回退默认并尽量重建。"""
    data = dict(DEFAULT_SWITCHES)
    data.setdefault("meta", {})
    if _SWITCHES_PATH.exists():
        try:
            raw = json.loads(_SWITCHES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in DEFAULT_SWITCHES:
                        data[k] = bool(v)
                    elif k != "meta":
                        data[k] = v
                if isinstance(raw.get("meta"), dict):
                    data["meta"] = raw["meta"]
        except Exception:  # noqa: BLE001
            pass
    return data


def get_switch(name: str) -> bool:
    """读取单个开关；未知开关名返回默认 False。"""
    if name not in DEFAULT_SWITCHES:
        return False
    return bool(load_switches().get(name, DEFAULT_SWITCHES[name]))


def set_switch(name: str, value: bool, by: str = "gui",
               note: str = "") -> Dict[str, Any]:
    """写入单个开关并持久化。

    返回结构化结果：{name, value, persisted, file, updated_at,
    effective, note}。effective 说明生效方式（递归=下次递归调用生效；
    扫描=沙箱循环下一轮 epoch 生效），不改变环境变量。
    """
    if name not in DEFAULT_SWITCHES:
        return {"ok": False, "name": name, "error": f"未知开关: {name}，"
                f"可用: {', '.join(KNOWN_SWITCHES)}"}
    data = load_switches()
    data[name] = bool(value)
    meta = data.setdefault("meta", {})
    meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    meta["updated_by"] = by
    meta["last_change"] = name
    if note:
        meta["last_note"] = note
    try:
        _SWITCHES_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SWITCHES_PATH.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "ok": True, "name": name, "value": bool(value), "persisted": True,
            "file": str(_SWITCHES_PATH),
            "updated_at": meta["updated_at"], "updated_by": by,
            "effective": ("允许递归：下次 run_recursive 调用即生效（无需重启）"
                          if name == "allow_recursion" else
                          "自我扫描：沙箱循环下一轮 epoch 生效（无需重启，"
                          "已在运行的循环每轮自动刷新）"),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "name": name, "value": bool(value),
                "persisted": False, "error": f"{type(exc).__name__}: {exc}"}


def status() -> Dict[str, Any]:
    """全量状态（供 GUI / WGH 指令查询）。"""
    data = load_switches()
    return {
        "switches": {k: data.get(k, v) for k, v in DEFAULT_SWITCHES.items()},
        "file": str(_SWITCHES_PATH),
        "exists": _SWITCHES_PATH.exists(),
        "meta": data.get("meta", {}),
    }


def resolve_switch_name(text: str) -> Optional[str]:
    """把中文/英文别名解析为开关名（供 WGH 自然语言指令）。"""
    t = str(text or "").strip().lower()
    if t in SWITCH_ALIASES:
        return SWITCH_ALIASES[t]
    for alias, name in SWITCH_ALIASES.items():
        if alias and alias in str(text or ""):
            return name
    return None


def _cli() -> int:
    import sys
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print("用法: python system_switches.py status | get <name> | "
              "set <name> <true|false> [--by <who>]")
        return 0
    cmd = args[0]
    if cmd == "status":
        print(json.dumps(status(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "get" and len(args) >= 2:
        print(json.dumps({"name": args[1],
                          "value": get_switch(args[1])}, ensure_ascii=False))
        return 0
    if cmd == "set" and len(args) >= 3:
        by = "cli"
        if "--by" in args:
            i = args.index("--by")
            if i + 1 < len(args):
                by = args[i + 1]
        v = str(args[2]).lower() in ("1", "true", "on", "yes", "开", "开启")
        print(json.dumps(set_switch(args[1], v, by=by), ensure_ascii=False,
                         indent=2))
        return 0
    print("未知命令: " + cmd)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli())
