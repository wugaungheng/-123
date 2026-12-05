"""系统信息工具：返回主机与运行环境信息。"""

from __future__ import annotations

import platform
import time
from typing import Any

from .registry import BaseTool
__all__ = ["SystemInfoTool"]


class SystemInfoTool(BaseTool):
    """查询系统基本信息。"""

    name = "system_info"
    description = "获取系统信息（OS、Python、CPU、内存、GPU、运行时长等）。"
    parameters = {
        "type": "object",
        "properties": {},
    }

    def run(self, **kwargs: Any) -> Any:
        flags: dict[str, str] = {}
        errors: list[str] = []
        info = {
            "os": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor(),
            "python": platform.python_version(),
            "uptime_s": round(time.time() - _BOOT_TS, 1),
        }
        flags["base"] = "ok"
        # CPU 核心（P1-2：异常不再静默吞掉，记录到 flags/errors）
        try:
            import os
            info["cpu_count"] = os.cpu_count()
            flags["cpu"] = "ok" if info["cpu_count"] is not None else "error"
            if info["cpu_count"] is None:
                errors.append("cpu: 无法获取核心数（os.cpu_count() 返回 None）")
        except Exception as exc:  # noqa: BLE001
            flags["cpu"] = "error"
            errors.append(f"cpu: {exc}")
        # GPU（通过 nvidia-smi）
        try:
            import subprocess
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=name,memory.total,memory.used",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode == 0 and proc.stdout.strip():
                parts = proc.stdout.strip().split(",")
                info["gpu"] = {
                    "name": parts[0].strip(),
                    "memory_total_mb": parts[1].strip(),
                    "memory_used_mb": parts[2].strip(),
                }
                flags["gpu"] = "ok"
            else:
                flags["gpu"] = "error"
                errors.append(f"gpu: nvidia-smi 返回非零或空输出 (rc={proc.returncode}, "
                              f"stderr={proc.stderr.strip()[:120]})")
        except Exception as exc:  # noqa: BLE001
            flags["gpu"] = "error"
            errors.append(f"gpu: {exc}")
        info["flags"] = flags
        if errors:
            info["errors"] = errors
        # 部分成功标记：全部子探测 ok -> ok；存在 error 项（但仍有基础信息）-> partial
        info["status"] = "ok" if all(v == "ok" for v in flags.values()) else "partial"
        return info


_BOOT_TS = time.time()
