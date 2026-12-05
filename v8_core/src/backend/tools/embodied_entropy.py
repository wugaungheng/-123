"""具身熵监测工具（Embodied Entropy Monitor）——V8 具身智能插件接入层。

**P1 改造（具身熵方案 A）**：本工具从"孤立计算器"升级为**执行侧熵 E_b 取数器**。
两种模式：

1. ``source="signal"``（原语义，保留兼容）：输入一段感知信号序列
   （传感器离散档位 0-9 或概率分布），输出全序列 Shannon 熵（bits）与滑窗均值。
   由 ``EmbodiedEntropyMonitorV2_1`` 内核实现（纯 numpy：Shannon 熵 + 滑动窗口
   + NaN 恢复），无外部依赖、无 IO。

2. ``source="execution"``（方案 A 新增，缺省自动判定）：不传 values 时自动走此模式，
   直接从熵事件总线 ``backend/core/entropy_bus.py`` 的 ``ExecutionEntropyTracker``
   拉取**执行侧熵 E_b**——信号源 = 工具调用序列熵 / 时延抖动 / 重试率 / 降级率 /
   资源占用，输出各分量与加权 E_b，并把该次取数作为 ``embodied.exec`` 事件回写总线。

无网络、无系统调用，headless 与 GUI 均可用；埋点失败静默，不影响业务链路。
"""

from __future__ import annotations

from collections import deque
from typing import Any

import numpy as np

# V8 优化第 4 项：感知信号熵计算复用纯函数模块 entropy_calculator（语义对齐原 numpy 实现：
# 香农熵 bits / 归一化熵 / 滑窗均值），本工具只保留信号校验与结果组装。
from ..core.entropy_calculator import calc_entropy

from .registry import BaseTool, ToolError
__all__ = ["EmbodiedEntropyMonitorV2_1", "EmbodiedEntropyTool"]

# 离散档位熵计算的上限（避免超大 bincount）
_MAX_DISCRETE_BINS = 64


class EmbodiedEntropyMonitorV2_1:
    """具身感知熵监测核心（原脚本逻辑原样保留，作为插件内核）。"""

    def __init__(self, window_size: int = 10, epsilon: float = 1e-9) -> None:
        self.window_size = window_size
        self.epsilon = epsilon
        self.entropy_history: deque[float] = deque(maxlen=window_size)

    def calculate_shannon_entropy(self, probabilities) -> float:
        probs = np.array(probabilities, dtype=np.float64) + self.epsilon
        probs /= np.sum(probs)
        return float(-np.sum(probs * np.log2(probs)))

    def process_signal(self, signal_vector) -> float:
        arr = np.asarray(signal_vector, dtype=np.float64)
        if np.isnan(arr).any():
            return float(np.mean(self.entropy_history)) if self.entropy_history else 0.0
        counts = np.bincount(arr.astype(int), minlength=10)
        probs = counts / (np.sum(counts) + self.epsilon)
        raw_entropy = self.calculate_shannon_entropy(probs)
        self.entropy_history.append(raw_entropy)
        return float(np.mean(self.entropy_history))


def _infer_mode(values: list) -> str:
    """自动判定信号语义：全部为非负整数 -> discrete；否则按 probability。"""
    if not values:
        return "discrete"
    if all(isinstance(v, (int, np.integer)) and v >= 0 for v in values):
        return "discrete"
    if all(isinstance(v, (int, float, np.floating)) and 0 <= v <= 1 for v in values):
        return "probability"
    return "discrete"


class EmbodiedEntropyTool(BaseTool):
    """具身/执行侧熵监测工具：执行侧熵 E_b 取数（方案 A）+ 感知信号 Shannon 熵（兼容）。"""

    name = "embodied_entropy"
    description = (
        "具身/执行侧熵监测。source=execution（缺省）时无需传 values，直接从熵事件总线"
        "读取执行侧熵 E_b（工具序列熵 / 时延抖动 / 重试率 / 降级率 / 资源占用）；"
        "source=signal 时输入感知信号序列（离散档位 0-9 或概率分布）计算 Shannon 熵（bits）。"
        "例：{} 或 {values:[1,3,3,2,0,4,1,5,2,3], window:10}"
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "enum": ["auto", "execution", "signal"],
                "description": "数据源：auto 自动判定（有 values 走 signal，否则 execution）/ execution 执行侧熵 / signal 感知信号熵",
            },
            "values": {
                "type": "array",
                "items": {"type": "number"},
                "description": "感知信号序列（仅 source=signal/auto 使用；离散档位非负整数或 [0,1] 概率值）",
            },
            "window": {
                "type": "integer",
                "description": "滑动窗口大小（signal 模式默认 10；execution 模式仅作展示参考）",
            },
            "mode": {
                "type": "string",
                "enum": ["auto", "discrete", "probability"],
                "description": "信号语义：auto 自动判定（默认），discrete 按档位计数，probability 按概率分布",
            },
        },
        "required": [],
    }

    def run(
        self,
        values: list | None = None,
        window: int = 10,
        mode: str = "auto",
        source: str = "auto",
    ) -> dict[str, Any]:
        src = str(source or "auto").lower()
        # 方案 A：执行侧熵路径（显式指定，或 auto 且未提供信号序列）
        if src == "execution" or (src == "auto" and not values):
            return self._run_execution(window=window)
        if not values:
            raise ToolError("缺少 values 参数（source=signal 时感知信号序列不能为空）")
        try:
            arr = np.asarray(values, dtype=np.float64)
        except (TypeError, ValueError) as exc:
            raise ToolError(f"values 无法解析为数值序列: {exc}") from exc
        if arr.ndim != 1:
            raise ToolError("values 必须是一维信号序列")
        window = int(window)
        if window < 1:
            window = 10

        mode_used = _infer_mode(values) if mode == "auto" else mode
        nan_count = int(np.isnan(arr).sum())
        clean = arr[~np.isnan(arr)]

        if clean.size == 0:
            raise ToolError("信号序列全部为 NaN，无法计算熵")

        if mode_used == "probability":
            # 复用计算器纯函数：概率分布 Shannon 熵（epsilon 加性平滑对齐旧语义）
            clean_list = [float(x) for x in clean.tolist()]
            calc_res = calc_entropy(clean_list, mode="probability", epsilon=1e-9)
            entropy_bits = calc_res["entropy_bits"]
            window_avg = entropy_bits
            last_window_entropy = entropy_bits
            windowed: list[float] = [entropy_bits]
        else:
            # 离散档位：合法性检查（0..9 常规，放宽到 _MAX_DISCRETE_BINS）
            ints = clean.astype(int)
            if ints.min() < 0 or ints.max() >= _MAX_DISCRETE_BINS:
                raise ToolError(
                    f"离散档位越界: [{ints.min()}, {ints.max()}]，"
                    f"仅支持 0..{_MAX_DISCRETE_BINS - 1}，或改用 mode=probability")
            # 复用计算器纯函数：离散档位 Shannon 熵（0 概率档不贡献，数值与原
            # np.bincount(minlength=10) 等价）
            ints_list = [int(x) for x in ints.tolist()]
            calc_res = calc_entropy(ints_list, mode="discrete")
            entropy_bits = calc_res["entropy_bits"]
            # 滑窗连续 feed（对齐原脚本 v2.1 语义）
            monitor = EmbodiedEntropyMonitorV2_1(window_size=window)
            if clean.size > window:
                # 按窗口滑动：对每个窗口段调用 process_signal
                windowed = []
                for i in range(0, clean.size - window + 1):
                    windowed.append(monitor.process_signal(clean[i:i + window]))
                last_window_entropy = float(windowed[-1])
                window_avg = float(np.mean(windowed))
            else:
                windowed = [monitor.process_signal(clean)]
                last_window_entropy = float(windowed[-1])
                window_avg = float(windowed[-1])

        return {
            "entropy_bits": round(entropy_bits, 6),
            "window_avg_bits": round(window_avg, 6),
            "last_window_entropy_bits": round(last_window_entropy, 6),
            "window": window,
            "n_samples": int(clean.size),
            "nan_removed": nan_count,
            "mode_used": mode_used,
            "note": (
                f"Shannon 熵 {entropy_bits:.3f} bits；窗口均值 {window_avg:.3f} bits。"
                "熵越高表示感知/行为不确定性越大（0=完全确定）。"
            ),
        }

    # ------------------------------------------------------------------
    # 方案 A：执行侧熵 E_b（数据源 = 熵事件总线的 ExecutionEntropyTracker）
    # ------------------------------------------------------------------
    def _run_execution(self, window: int = 10) -> dict[str, Any]:
        """读取执行侧熵 E_b 快照，并把本次取数作为 embodied.exec 事件回写总线。

        信号源（见《方案》§3.3 方案 A）：工具调用序列熵 / 时延抖动 / 重试率 /
        降级率 / 资源占用。零 IO、零 LLM 调用，取数失败静默降级。
        """
        snap: dict[str, Any] = {}
        bus_stats: dict[str, Any] = {}
        try:
            from ..core.entropy_bus import (execution_entropy, emit_event,
                                            get_entropy_bus, NODE_EMBODIED,
                                            KIND_END)
        except Exception as exc:  # noqa: BLE001
            return {
                "mode": "execution",
                "available": False,
                "eb": 0.0,
                "components": {},
                "note": f"执行侧熵不可用（熵总线未就绪）: {type(exc).__name__}",
            }

        try:
            snap = execution_entropy() or {}
            try:
                bus_stats = get_entropy_bus().stats()
            except Exception:  # noqa: BLE001
                bus_stats = {}
        except Exception as exc:  # noqa: BLE001
            return {
                "mode": "execution",
                "available": False,
                "eb": 0.0,
                "components": {},
                "note": f"执行侧熵取数失败: {type(exc).__name__}",
            }

        eb = float(snap.get("eb", 0.0) or 0.0)
        comps = snap.get("components", {}) or {}
        # 回写总线：让"执行侧熵被读取"本身也进入事件流（可观测）
        try:
            emit_event(
                NODE_EMBODIED, KIND_END,
                metrics={"eb": round(eb, 4), "ok": True, "latency_ms": 0.0,
                         "window": int(window),
                         "n_calls": int(snap.get("n_calls", 0) or 0),
                         "n_latency": int(snap.get("n_latency", 0) or 0)},
                summary={"source": "execution", "components": comps,
                         "available": bool(snap.get("available"))},
            )
        except Exception:  # noqa: BLE001
            pass

        return {
            "mode": "execution",
            "source": "entropy_bus.ExecutionEntropyTracker",
            "eb": round(eb, 6),
            "available": bool(snap.get("available")),
            "components": comps,
            "n_calls": int(snap.get("n_calls", 0) or 0),
            "n_latency": int(snap.get("n_latency", 0) or 0),
            "resources": snap.get("resources", {}),
            "bus": {"ring": bus_stats.get("ring", 0),
                    "written": bus_stats.get("written", 0),
                    "node_types": bus_stats.get("node_types", 0)},
            "note": (
                f"执行侧熵 E_b={eb:.3f}（分量 {comps}）；"
                "信号源=工具调用序列/时延抖动/重试/降级/资源占用。"
            ),
        }
