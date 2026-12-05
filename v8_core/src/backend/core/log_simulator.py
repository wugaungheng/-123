"""日志模拟器：生成混合正常/异常的认知日志流。

从 v7 modules/log_simulator.py 完整迁移。
"""

from __future__ import annotations

import os
import random
import time
__all__ = ["simulate_logs"]

NORMAL_MSGS = [
    "System heartbeat OK",
    "Memory usage stable at 20%",
    "Network latency within parameters",
    "User session authenticated successfully",
]

ANOMALY_MSGS = [
    "ERR_0x999: UNKNOWN_EXCEPTION_VOID",
    "!!!!!!!!!! CRITICAL FAILURE !!!!!!!!!!",
    "zxcvbnm 123456789 @#$%^&*()",
    "NaN NaN NaN Null Pointer Reference",
]


def simulate_logs(filename: str = "system_cognitive.log", rounds: int = 20,
                  anomaly_ratio: float = 0.2) -> dict:
    """写入 20 条日志（默认 80% 正常 / 20% 异常），返回统计。"""
    normal_count = 0
    anomaly_count = 0
    os.makedirs(os.path.dirname(os.path.abspath(filename)) or ".", exist_ok=True)
    with open(filename, "a", encoding="utf-8") as f:
        for _ in range(rounds):
            if random.random() > anomaly_ratio:
                msg = random.choice(NORMAL_MSGS)
                normal_count += 1
            else:
                msg = random.choice(ANOMALY_MSGS)
                anomaly_count += 1
            f.write(f"{msg}\n")
            f.flush()
            time.sleep(0.02)
    return {"file": filename, "total": rounds, "normal": normal_count, "anomaly": anomaly_count}


if __name__ == "__main__":
    simulate_logs()
