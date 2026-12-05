"""进程看门狗与自愈工具：基于 psutil 监控并自动重启。

从 v7 WatchdogTool 完整迁移，适配 V8 BaseTool 接口。
"""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any, Optional

import psutil

from backend.tools.registry import BaseTool
__all__ = ["WatchdogTool"]


class WatchdogTool(BaseTool):
    """进程看门狗：监控进程存活，异常时自动重启。"""

    name = "watchdog"
    description = "进程看门狗与自愈工具。监控指定进程，异常退出时自动重启。用法: watchdog action=start name=进程名 [command=启动命令]"
    parameters = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "description": "start / stop / status / heal / config"},
            "name": {"type": "string", "description": "进程名（如 python.exe）"},
            "command": {"type": "string", "description": "进程不在时的启动命令（heal 使用）"},
        },
        "required": ["action"],
    }

    def __init__(self, app=None):
        super().__init__()
        self.monitored: dict[str, dict] = {}
        self._thread = None
        self._stop = threading.Event()

    def run(self, action: str = "status", name: str = "", command: str = "", **kwargs: Any):
        action = action.lower()
        if action == "start":
            if not name:
                return {"error": "缺少进程名 name"}
            self.monitored[name] = {"command": command or name, "restarts": 0,
                                    "last_check": time.time()}
            if not self._thread or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._watch_loop, daemon=True,
                                                name="WatchdogTool")
                self._thread.start()
            return {"success": True, "monitored": list(self.monitored.keys())}
        if action == "stop":
            self.monitored.pop(name, None)
            return {"success": True, "stopped": name or "all-cleanup"}
        if action == "status":
            statuses = {}
            for n, info in self.monitored.items():
                statuses[n] = {"alive": self._is_alive(n), "restarts": info["restarts"]}
            return {"monitored": statuses, "count": len(statuses)}
        if action == "heal":
            if not name:
                return {"error": "缺少进程名 name"}
            info = self.monitored.get(name)
            if not info:
                return {"error": f"进程 {name} 未被监控"}
            alive = self._is_alive(name)
            if not alive:
                return self._restart(name, info)
            return {"success": True, "alive": True}
        if action == "config":
            if name and name in self.monitored:
                self.monitored[name]["command"] = command or self.monitored[name]["command"]
            return {"monitored": self.monitored}
        return {"error": f"未知 action: {action}"}

    def _is_alive(self, name: str) -> bool:
        for p in psutil.process_iter(['name']):
            try:
                if p.info['name'] and p.info['name'].lower() == name.lower():
                    return True
            except Exception:
                pass
        return False

    def _restart(self, name: str, info: dict) -> dict:
        cmd = info.get("command", name)
        try:
            subprocess.Popen(cmd, shell=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            info["restarts"] += 1
            return {"success": True, "restarted": name, "command": cmd,
                    "restart_count": info["restarts"]}
        except Exception as e:  # noqa: BLE001
            return {"error": f"重启失败: {e}"}

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            for name, info in list(self.monitored.items()):
                if not self._is_alive(name):
                    self._restart(name, info)
                    info["last_check"] = time.time()
            self._stop.wait(3)

    def cleanup(self) -> None:
        self._stop.set()
