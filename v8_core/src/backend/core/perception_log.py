"""感知事件单一事实源（欠项四 · 遗留项1：感知源覆盖扩面）。

缺口（改造前实测 2026-11-06）：
    data/perception_events.jsonl 全部事件仅由 backend/api/server.py 的
    POST /api/phone_frame（手机摄像头推帧）写入，末事件停在 2026-10-27，
    日常极稀疏且常态超过 V8_TRI_ENTROPY_MAX_AGE_S=600s，
    导致 PerceptionEntropyChannel.fresh 长期为 False，生产三熵协同退化为 eb+sc 双熵。

本模块职责：把「系统真实发生的感知调用」统一落成一条感知事件，
    供 PerceptionEntropyChannel 取熵。单一事实源，全部入口共用同一 schema。

事件 schema（字段均可缺省，缺省即不写，绝不补零、绝不编造）：
    ts          事件时间戳（秒，float）
    source      感知来源（phone_frame / vision_describe / ocr_tool / asr_voice /
                chat_attachment ...）
    stage       处理阶段（decode_save / static_filter / vl_infer / ocr / asr / error ...）
    ok          bool，真实成败
    skipped     bool，真实跳过（如静态帧过滤）
    elapsed_ms  端侧耗时（毫秒）
    ms          phone_frame 既有口径的耗时字段（兼容旧读取方）
    novelty / frame_diff / bright_delta / diff_score  新颖度（仅在有真实测量时写）
    width/height/text_len/size_bytes/engine/model/error 等真实附加信息

铁律：只有真实调用发生时才写；不得为凑样本伪造事件。
回滚：V8_PERCEPTION_LOG_ENABLED=False（所有入口埋点立即静默，退回仅手机推帧）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional
__all__ = ["enabled", "events_path", "log_event", "log_call", "count_by_source"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EVENTS_FILE = "data/perception_events.jsonl"

# 允许写入的数值/字符串字段统一走 _scalar 清洗，避免 json 序列化失败。
_MAX_DEPTH_FIELDS = 24


def _cfg(name: str, default: Any = None) -> Any:
    """配置真源优先（backend.config），环境变量可覆盖，最后回落默认值。"""
    env = os.environ.get(name)
    if env not in (None, ""):
        return env
    try:
        from backend import config as _config  # 延迟导入，避免包初始化环
        value = getattr(_config, name, None)
        if value is not None:
            return value
    except Exception:  # noqa: BLE001
        pass
    return default


def _cfg_bool(name: str, default: bool) -> bool:
    raw = _cfg(name, default)
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return bool(default)


def _cfg_int(name: str, default: int) -> int:
    try:
        return int(float(_cfg(name, default)))
    except (TypeError, ValueError):
        return int(default)


def enabled() -> bool:
    return _cfg_bool("V8_PERCEPTION_LOG_ENABLED", True)


def events_path(path: Optional[Any] = None) -> Path:
    """感知事件文件路径：显式 path > env/config > data/perception_events.jsonl。"""
    raw = path if path is not None else _cfg("V8_TRI_PE_EVENTS_FILE", DEFAULT_EVENTS_FILE)
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def _scalar(value: Any, cap: int) -> Any:
    """把值收敛成可 JSON 的标量；容器/不可序列化值直接丢弃（返回 None）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return text[:cap]
    return None


def log_event(source: str, stage: str, ok: Optional[bool] = None,
              skipped: Optional[bool] = None,
              elapsed_ms: Optional[float] = None,
              path: Optional[Any] = None,
              **fields: Any) -> bool:
    """写入一条真实感知事件。返回是否真正落盘；任何异常都被吞掉（不干扰主链路）。"""
    if not enabled():
        return False
    src = str(source or "").strip()
    if not src:
        return False
    cap = max(16, _cfg_int("V8_PERCEPTION_LOG_CAP_TEXT", 240))
    evt: Dict[str, Any] = {"ts": round(time.time(), 3), "source": src,
                           "stage": str(stage or "unknown")[:64]}
    if ok is not None:
        evt["ok"] = bool(ok)
    if skipped is not None:
        evt["skipped"] = bool(skipped)
    if elapsed_ms is not None:
        try:
            evt["elapsed_ms"] = round(float(elapsed_ms), 2)
        except (TypeError, ValueError):
            pass
    written = 0
    for key, value in fields.items():
        if written >= _MAX_DEPTH_FIELDS:
            break
        if key in evt:
            continue
        clean = _scalar(value, cap)
        if clean is None:
            continue
        evt[key] = clean
        written += 1
    try:
        target = events_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        return True
    except Exception:  # noqa: BLE001
        return False


def log_call(source: str, stage: str, ok: bool, t0: float,
             path: Optional[Any] = None, **fields: Any) -> bool:
    """便捷封装：传 perf_counter 起点，自动折算 elapsed_ms。"""
    try:
        elapsed = (time.perf_counter() - float(t0)) * 1000.0
    except (TypeError, ValueError):
        elapsed = None
    return log_event(source, stage, ok=ok, elapsed_ms=elapsed, path=path, **fields)


def count_by_source(path: Optional[Any] = None, max_lines: int = 5000) -> Dict[str, int]:
    """按 source 统计事件条数（观测覆盖度用；只读，不写盘）。"""
    target = events_path(path)
    stats: Dict[str, int] = {}
    if not target.is_file():
        return stats
    try:
        lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()[-max_lines:]
    except Exception:  # noqa: BLE001
        return stats
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(evt, dict):
            continue
        key = str(evt.get("source") or "unknown")
        stats[key] = stats.get(key, 0) + 1
    return stats
