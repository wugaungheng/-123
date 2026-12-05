"""kg↔bit 量化转换常数：基于 Landauer 原理的最小可实现版本"""

import time
import os
import json
from typing import Optional
__all__ = ["energy_per_bit", "mass_per_bit", "bit_per_mass", "convert", "project_root", "conversion_log_path", "record_conversion"]

# Landauer 原理：1 bit 信息的最小能量代价 = k_B * T * ln(2)
# 其中 k_B = 1.380649e-23 J/K, T = 300K (室温)
# 对应质量 E = mc^2, 即 m = E / c^2

BOLTZMANN = 1.380649e-23  # J/K
LIGHT_SPEED = 299792458.0  # m/s
ROOM_TEMPERATURE = 300.0  # K

def energy_per_bit() -> float:
    """1 bit 信息的最小能量代价（J），基于 Landauer 原理"""
    import math
    return BOLTZMANN * ROOM_TEMPERATURE * math.log(2)

def mass_per_bit() -> float:
    """1 bit 信息对应的最小质量（kg），基于 E=mc^2"""
    return energy_per_bit() / (LIGHT_SPEED ** 2)

def bit_per_mass(kg: float) -> float:
    """给定质量（kg），求可编码的最大信息量（bit）"""
    return (kg * LIGHT_SPEED ** 2) / energy_per_bit()

def convert(kg: float = 1.0, direction: str = "to_bit") -> float:
    """统一转换函数
    :param kg: 质量（kg），默认 1 kg
    :param direction: "to_bit" 或 "to_kg"
    :return: 转换结果（bit 或 kg）
    """
    if direction == "to_bit":
        return bit_per_mass(kg)
    elif direction == "to_kg":
        return kg * mass_per_bit()
    else:
        raise ValueError(f"Unknown direction: {direction}")

def project_root() -> str:
    """工程根目录（backend/core/quantum_convert.py -> 上溯三级）。"""
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def conversion_log_path() -> str:
    """转换常数落盘路径（默认工程内 memory/evolution/quantum_conversion_constants.jsonl）。

    修正（2026-09-29，P5_SC_FIX2）：原实现 os.path.dirname 嵌套**四级**，实际解析到
    工程根**之外**（...\\Desktop\\memory\\evolution），导致常数文件从未落到工程内；
    现改为上溯三级，并支持 config.QUANTUM_CONVERSION_LOG 覆盖（相对路径按工程根解析）。
    """
    rel = "memory/evolution/quantum_conversion_constants.jsonl"
    try:
        from backend import config as _cfg
        rel = str(getattr(_cfg, "QUANTUM_CONVERSION_LOG", rel) or rel)
    except Exception:  # noqa: BLE001 —— 配置缺失不影响默认路径
        pass
    return rel if os.path.isabs(rel) else os.path.join(project_root(), rel)


def record_conversion(output_dir: Optional[str] = None):
    """记录当前转换常数到 memory/evolution

    :param output_dir: 可选；显式指定输出目录（兼容旧调用）。缺省时写入
        conversion_log_path()（工程内 memory/evolution/quantum_conversion_constants.jsonl）。
    """
    if output_dir:
        log_path = os.path.join(str(output_dir),
                                "quantum_conversion_constants.jsonl")
    else:
        log_path = conversion_log_path()
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    entry = {
        "ts": time.time(),
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kg": 1.0,
        "bit": bit_per_mass(1.0),
        "method": "landauer_room_temp_300K",
        "energy_per_bit_J": energy_per_bit(),
        "mass_per_bit_kg": mass_per_bit(),
        "path": log_path
    }
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    return entry