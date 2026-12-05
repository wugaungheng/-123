# -*- coding: utf-8 -*-
"""IRE-AGI V8.0 记忆系统：对话记忆持久化"""
import os
import json
__all__ = ["load_memory", "save_memory", "get_memory_stats"]

MEMORY_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "memory")
MEMORY_FILE = os.path.join(MEMORY_DIR, "ire_agi_memory.json")

def load_memory():
    """
    Load conversation memory from disk.
    Returns a dictionary with 'history', 'experiences', 'skills', and 'last_session'.
    """
    memory_path = MEMORY_FILE
    if os.path.exists(memory_path):
        try:
            with open(memory_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                # Ensure all keys exist
                if "history" not in data:
                    data["history"] = []
                if "experiences" not in data:
                    data["experiences"] = []
                if "skills" not in data:
                    data["skills"] = []
                if "last_session" not in data:
                    data["last_session"] = None
                return data
        except Exception as e:
            print(f"[Memory] Warning: Failed to load memory: {e}")
            return {"history": [], "experiences": [], "skills": [], "last_session": None}
    return {"history": [], "experiences": [], "skills": [], "last_session": None}

# P1.5：落盘前脱敏 —— 仅对自由文本字段生效，短枚举/role 等结构字段保持原样。
# 全程深拷贝式改写，绝不改动传入的内存对象。
_REDACT_KEYS = {
    "content", "text", "reply", "response", "answer", "prompt",
    "task", "task_description", "description", "tool_result", "reflection",
}


def _redact_text(value, source="theory.memory"):
    try:
        try:
            from backend.core.trust_guard import redact_text as _rt
        except Exception:  # noqa: BLE001
            from ..core.trust_guard import redact_text as _rt  # type: ignore
        return _rt(value, source=source)
    except Exception:  # noqa: BLE001
        return value


def _redact_deep(obj):
    """递归脱敏（返回新对象，不改动入参）。"""
    try:
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                if isinstance(v, str) and k in _REDACT_KEYS:
                    out[k] = _redact_text(v)
                else:
                    out[k] = _redact_deep(v)
            return out
        if isinstance(obj, list):
            return [_redact_deep(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(_redact_deep(v) for v in obj)
        return obj
    except Exception:  # noqa: BLE001
        return obj


def save_memory(data):
    """
    Save conversation memory to disk.
    """
    memory_path = MEMORY_FILE
    try:
        # Ensure directory exists
        os.makedirs(os.path.dirname(memory_path), exist_ok=True)
        with open(memory_path, 'w', encoding='utf-8') as f:
            json.dump(_redact_deep(data), f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Memory] Warning: Failed to save memory: {e}")

def get_memory_stats(data):
    """
    Get statistics about the memory.
    """
    history_count = len(data.get("history", []))
    experiences_count = len(data.get("experiences", []))
    skills_count = len(data.get("skills", []))
    last_session = data.get("last_session", None)
    
    return {
        "history_count": history_count,
        "experiences_count": experiences_count,
        "skills_count": skills_count,
        "last_session": last_session
    }

# =============================================================================
# Part 1: Advanced Consciousness Entropy 2.0 - Math Framework
# =============================================================================

