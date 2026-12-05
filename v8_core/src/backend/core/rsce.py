"""递归自愈执行器 RSCE：监测失败熵值，动态尝试修复策略。

从 v7 tools/rsce_engine.py 完整迁移。
"""

from __future__ import annotations

import functools
import random
import time
from typing import Any, Callable
__all__ = ["RSCEEngine"]


class RSCEEngine:
    """递归自愈执行器：通过监测失败熵值，动态尝试修复策略"""

    def __init__(self, max_attempts: int = 5):
        self.max_attempts = max_attempts
        self.entropy = 0.0  # 失败次数越多，熵值越高
        self.repair_history: list[dict] = []

    def _get_repair_strategy(self, error: Exception) -> str:
        if isinstance(error, TypeError):
            return "TYPE_CASTING"
        elif isinstance(error, ValueError):
            return "PARAMETER_ADJUSTMENT"
        elif "FileNotFound" in str(error):
            return "PATH_RECOVERY"
        else:
            return "GENERIC_BACKOFF"

    def __call__(self, func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            attempts = 0
            current_args = list(args)
            current_kwargs = kwargs.copy()

            while attempts < self.max_attempts:
                try:
                    return func(*current_args, **current_kwargs)
                except Exception as e:  # noqa: BLE001
                    attempts += 1
                    self.entropy += 0.2
                    strategy = self._get_repair_strategy(e)

                    print(f"[RSCE] Detection: Failure {attempts}/{self.max_attempts}")
                    print(f"[RSCE] Current Entropy: {self.entropy:.2f} | Error: {type(e).__name__}")
                    print(f"[RSCE] Applying Strategy: {strategy}...")

                    if strategy == "TYPE_CASTING":
                        current_args = [str(x) for x in current_args]
                    elif strategy == "PARAMETER_ADJUSTMENT":
                        if current_args:
                            current_args[0] = random.uniform(0, 1)
                    elif strategy == "GENERIC_BACKOFF":
                        time.sleep(0.1 * attempts)

                    self.repair_history.append({"attempt": attempts, "strategy": strategy})

            print("[RSCE] Critical: Max evolution depth reached. System collapse.")
            raise RuntimeError("Self-healing failed after max attempts.")

        return wrapper
