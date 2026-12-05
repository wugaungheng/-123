"""系统意识心跳：基于硬件负载实时计算意识熵 Sc 与状态机。

从 v7 sys_consciousness_heartbeat.py 完整迁移：Sc=(Avg*0.4)+(sqrt(Variance)*0.6)，
ZEN/STABLE/AGITATED/CRITICAL 四态映射，后台线程持续采样。
"""

from __future__ import annotations

import math
import os
import threading
import time
from datetime import datetime
from typing import Optional

import psutil
__all__ = ["SysConHeartbeat"]


class SysConHeartbeat:
    """系统意识心跳监测器"""

    def __init__(self):
        self.entropy_history: list[dict] = []
        self.state_map = {
            'ZEN': (0.0, 0.2),
            'STABLE': (0.2, 0.5),
            'AGITATED': (0.5, 0.8),
            'CRITICAL': (0.8, 1.0),
        }
        self._thread = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._latest_sc: Optional[float] = None
        self._latest_state: Optional[str] = None
        self._latest_metrics: Optional[dict] = None
        self._sample_count = 0

    def start_background_thread(self, interval: float = 5.0) -> None:
        """后台持续运行心跳监测，interval 为采样间隔（秒）。"""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._monitor_loop, args=(interval,), daemon=True, name="SysConHeartbeat")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    # [V8-3] 训练进程存活上报：写入 memory/evolution/training_alive.jsonl，
    # 供健康检查面板聚合（不改变心跳核心采样逻辑）。
    def report_training_alive(self, source: str = "wie_train_pipeline") -> Optional[dict]:
        try:
            import json
            p = os.path.join(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))),
                "memory", "evolution", "training_alive.jsonl")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            row = {
                "ts": datetime.now().isoformat(),
                "pid": os.getpid(),
                "source": source,
            }
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
            return row
        except Exception:
            return None

    def _monitor_loop(self, interval: float) -> None:
        while not self._stop_event.is_set():
            try:
                sc = self.calculate_system_entropy()
                state = self.get_state(sc)
                cpu = psutil.cpu_percent(interval=0.0) / 100.0
                mem = psutil.virtual_memory().percent / 100.0
                disk = psutil.disk_usage('C:\\' if os.name == 'nt' else '/').percent / 100.0
                with self._lock:
                    self._latest_sc = sc
                    self._latest_state = state
                    self._latest_metrics = {"cpu": cpu, "mem": mem, "disk": disk}
                    self.entropy_history.append({"ts": time.time(), "sc": sc, "state": state})
                    if len(self.entropy_history) > 1000:
                        self.entropy_history = self.entropy_history[-500:]
                    self._sample_count += 1
            except Exception:
                pass
            self._stop_event.wait(interval)

    def get_latest(self) -> Optional[dict]:
        """返回最新一次采样结果；未采样时返回 None。"""
        with self._lock:
            if self._latest_sc is None:
                return None
            return {
                "sc": self._latest_sc,
                "state": self._latest_state,
                "metrics": self._latest_metrics,
                "samples": self._sample_count,
            }

    def calculate_system_entropy(self) -> float:
        """采集 CPU/内存/磁盘负载，计算意识熵 Sc。"""
        cpu = psutil.cpu_percent(interval=0.1) / 100.0
        mem = psutil.virtual_memory().percent / 100.0
        disk = psutil.disk_usage('/').percent / 100.0

        metrics = [cpu, mem, disk]
        avg = sum(metrics) / len(metrics)
        variance = sum((x - avg) ** 2 for x in metrics) / len(metrics)

        # 公式: Sc = (Avg * 0.4) + (sqrt(Variance) * 0.6)
        sc = (avg * 0.4) + (math.sqrt(variance) * 0.6)
        return min(1.0, max(0.0, sc))

    def get_state(self, sc: float) -> str:
        for state, (low, high) in self.state_map.items():
            if low <= sc < high:
                return state
        return 'CRITICAL'

    def get_history(self, limit: int = 100) -> list[dict]:
        with self._lock:
            return self.entropy_history[-limit:]

    def get_status(self) -> dict:
        """返回结构化状态（供 GUI/API 使用）。"""
        latest = self.get_latest()
        if latest is None:
            sc = self.calculate_system_entropy()
            return {
                "sc": round(sc, 4),
                "state": self.get_state(sc),
                "metrics": {
                    "cpu": round(psutil.cpu_percent(interval=0.0) / 100.0, 4),
                    "mem": round(psutil.virtual_memory().percent / 100.0, 4),
                    "disk": round(psutil.disk_usage('/').percent / 100.0, 4),
                },
                "samples": self._sample_count,
            }
        return {
            "sc": round(latest["sc"], 4),
            "state": latest["state"],
            "metrics": latest["metrics"],
            "samples": latest["samples"],
        }
