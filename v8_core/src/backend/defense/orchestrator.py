"""defense/orchestrator.py —— 防御编排：生命周期 / 事件总线 / T_d 聚合 / strict 旁路。

P0 编排职责：
  1. 随宿主（GUI/API server）启动/停止，进程内单例幂等；
  2. 订阅 B/C 防御事件 → 持久化（events.jsonl / incidents.jsonl）→ 日志审计；
  3. 事件聚合出对抗紧张度 T_d（具身熵 + 事件活跃度）；
  4. T_d 达到 high/critical 门限时经 immune.set_strict_override(True) 旁路
     调制 S_c/严格模式；事件平息 recover_seconds 后恢复 None（不破坏原判定）。

P0 红线：不修改任何既有源码语义（entropy.py / cognitive.py 零改动），
strict 旁路只写入 immune 已存在的 override 接口，且全程记录 actions_audit.log。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

from .. import config
from . import rules as R
from .b_sensor import IntrusionSensorHub
from .c_assessor import ExposureAssessor
from .events import DefenseEvent, EventBus, LEVEL_CODES, HMAX_BITS
__all__ = ["DefenseOrchestrator"]

logger = logging.getLogger("ire_agi.defense")


def _discrete_entropy_bits(codes: list[int], max_bin: int = 6) -> float:
    """离散档位 Shannon 熵（0..5），与具身熵工具离散模式同语义。"""
    if not codes:
        return 0.0
    counts = [0.0] * max_bin
    for c in codes:
        counts[min(max(c, 0), max_bin - 1)] += 1.0
    n = float(len(codes))
    ent = 0.0
    for cnt in counts:
        if cnt <= 0:
            continue
        p = cnt / n
        ent -= p * math.log2(p)
    return ent


class DefenseOrchestrator:
    """防御编排器（进程内单例）。"""

    _instance: Optional["DefenseOrchestrator"] = None
    _instance_lock = threading.Lock()

    @classmethod
    def get_instance(cls, core: Any | None = None) -> "DefenseOrchestrator":
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = DefenseOrchestrator(core=core)
            else:
                if core is not None and cls._instance.core is None:
                    cls._instance.bind_core(core)
            return cls._instance

    # ------------------------------------------------------------ 构造
    def __init__(self, core: Any | None = None) -> None:
        self.core = core
        self.cfg = R.load_rules_config()
        self._root = config.PROJECT_ROOT
        self._data_dir = Path(config.DATA_DIR) / "defense"
        self._log_dir = Path(config.LOGS_DIR) / "defense"
        for d in ("baseline", "incidents", "events", "assess_reports"):
            (self._data_dir / d).mkdir(parents=True, exist_ok=True)
        self._log_dir.mkdir(parents=True, exist_ok=True)

        self.bus = EventBus()
        self.hub: Optional[IntrusionSensorHub] = None
        self.assessor = ExposureAssessor(bus=self.bus, cfg=self.cfg)

        # 状态锁与聚合状态
        self._lock = threading.Lock()
        self._started = False
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._event_win: deque[tuple[float, int, str]] = deque(maxlen=int(self.cfg.get("td", {}).get("window", 30)))
        self._td = 0.0
        self._td_history: deque[float] = deque(maxlen=60)
        self._strict_active = False
        self._last_high_ts = 0.0
        self._last_assess_at = 0.0
        self._last_report: dict | None = None
        self._events_file = self._log_dir / (self.cfg.get("logs", {}).get("events", "events.jsonl"))
        self._incidents_file = self._data_dir / "incidents" / (self.cfg.get("logs", {}).get("incidents", "incidents.jsonl"))
        self._audit_file = self._log_dir / (self.cfg.get("logs", {}).get("actions_audit", "actions_audit.log"))

    def bind_core(self, core: Any) -> None:
        self.core = core
        self._try_initial_strict_reset()

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        with self._lock:
            if self._started:
                return False
            self._started = True
            self._stop.clear()
        try:
            self.hub = IntrusionSensorHub(bus=self.bus, cfg=self.cfg)
            self.hub.start()
        except Exception as exc:
            logger.warning("defense hub start failed: %r", exc)
        self.bus.subscribe(self._on_event)
        self._thread = threading.Thread(target=self._tick_loop, daemon=True,
                                        name="defense-orchestrator")
        self._thread.start()
        self._audit("orchestrator", "start", "防御感知编排器启动（P0）")
        return True

    def stop(self) -> None:
        self._stop.set()
        if self.hub:
            try:
                self.hub.stop()
            except Exception:
                pass
        with self._lock:
            self._started = False
        self._audit("orchestrator", "stop", "防御感知编排器停止")

    def is_running(self) -> bool:
        return self._started

    # ------------------------------------------------------------ 事件处理
    def _on_event(self, ev: DefenseEvent) -> None:
        try:
            self._append_jsonl(self._events_file, ev.to_dict())
        except Exception:
            pass
        code = ev.code
        level = ev.level
        now = time.time()
        with self._lock:
            self._event_win.append((now, code, level))
            if code >= LEVEL_CODES.get("high", 4):
                self._last_high_ts = now
            if code >= LEVEL_CODES.get("medium", 3):
                try:
                    self._append_jsonl(self._incidents_file, ev.to_dict())
                except Exception:
                    pass

    def _tick_loop(self) -> None:
        poll = 5
        while not self._stop.is_set():
            try:
                self._update_td()
                self._sync_strict_override()
                self._maybe_daily_assess()
            except Exception:
                pass
            self._stop.wait(poll)

    # ------------------------------------------------------------ T_d 聚合
    def _update_td(self) -> None:
        cfg = self.cfg.get("td", {})
        active_win = int(cfg.get("active_window_seconds", 600))
        fresh_win = int(cfg.get("fresh_seconds", 180))
        now = time.time()
        with self._lock:
            events = [(ts, code, lv) for ts, code, lv in self._event_win if now - ts <= active_win]
            fresh = [(ts, code, lv) for ts, code, lv in events if now - ts <= fresh_win]
        # 熵维度：活动事件离散档位（无事件补 0），归一化到 HMAX
        codes = [c for _ts, c, _lv in events]
        ent_norm = 0.0
        if codes:
            ent_norm = min(1.0, _discrete_entropy_bits(codes) / HMAX_BITS)
        # 严重度维度：fresh 窗口内最高事件码
        sev_peak = max([c for _ts, c, _lv in fresh], default=0) / float(max(LEVEL_CODES.values()))
        td = round(min(1.0, 0.5 * ent_norm + 0.5 * sev_peak), 4)
        with self._lock:
            self._td = td
            self._td_history.append(td)

    def get_td(self) -> float:
        with self._lock:
            return self._td

    # ------------------------------------------------------------ strict 旁路
    def _sync_strict_override(self) -> None:
        cfg = self.cfg.get("td", {})
        recover = int(cfg.get("recover_seconds", 300))
        strict_states = set(cfg.get("strict_states", ["high", "critical"]))
        now = time.time()
        with self._lock:
            active_events = [(ts, lv) for ts, _c, lv in self._event_win if now - ts <= recover]
        trigger = any(lv in strict_states for _ts, lv in active_events)
        if not trigger and self._last_high_ts and now - self._last_high_ts > recover:
            trigger = False
        elif self._last_high_ts and now - self._last_high_ts <= recover:
            trigger = any(lv in strict_states for _ts, lv in
                          [(ts, lv) for ts, _c, lv in self._event_win if now - ts <= recover])
        self._apply_override(True if trigger else None)

    def _apply_override(self, value: Optional[bool]) -> None:
        if not self.core:
            return
        immune = getattr(self.core, "immune", None)
        if immune is None:
            return
        setter = getattr(immune, "set_strict_override", None)
        if setter is None:
            return
        try:
            before = bool((immune.get_status() or {}).get("strict_mode", False))
        except Exception:
            before = None
        if value is True and not self._strict_active:
            setter(True)
            self._strict_active = True
            self._audit("strict_override", "ON",
                        f"T_d={self._td:.3f} 触发 strict_override=True（旁路调制 S_c/严格模式）")
        elif value is None and self._strict_active:
            setter(None)
            self._strict_active = False
            self._audit("strict_override", "OFF", "威胁平息，strict_override 恢复 None（交还原判定）")

    def reset_strict(self) -> None:
        self._apply_override(None)

    def force_refresh_strict(self) -> None:
        self._sync_strict_override()

    def _try_initial_strict_reset(self) -> None:
        # 绑定 core 时确保我们不残留错误 override；仅当本编排器未激活 strict 时重置
        if not self._strict_active:
            self._apply_override(None)

    # ------------------------------------------------------------ 自评估
    def run_assessment(self) -> dict:
        tools = []
        if self.core is not None:
            try:
                tools = self.core.tools.list_tools() if getattr(self.core, "tools", None) else []
            except Exception:
                tools = []
        try:
            report = self.assessor.run(registry_tools=tools, write_reports=True)
        except Exception as exc:  # 兜底保证报告返回
            report = {"scanned_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                      "error": repr(exc), "summary": {"total": 0}, "findings": []}
        with self._lock:
            self._last_assess_at = time.time()
            self._last_report = report
        return report

    def get_last_report(self) -> dict | None:
        with self._lock:
            return self._last_report

    def _maybe_daily_assess(self) -> None:
        if not self.cfg.get("assess", {}).get("auto_daily", False):
            return
        run_hour = int(self.cfg.get("assess", {}).get("run_hour", 3))
        now = time.localtime()
        if now.tm_hour != run_hour:
            return
        with self._lock:
            last = self._last_assess_at
        if time.time() - last > 23 * 3600:
            self.run_assessment()

    # ------------------------------------------------------------ 状态/审计
    def get_status(self) -> dict[str, Any]:
        baseline = self.hub.get_baseline_status() if self.hub else {"learning": True}
        events = self.bus.recent(30)
        with self._lock:
            incidents = sum(1 for _ts, c, _lv in self._event_win
                            if c >= LEVEL_CODES.get("medium", 3))
            last_high = self._last_high_ts
        immune_state = {}
        if self.core is not None:
            try:
                immune_state = self.core.immune.get_status() if getattr(self.core, "immune", None) else {}
            except Exception:
                immune_state = {}
        return {
            "running": self._started,
            "td": self.get_td(),
            "strict_override_active": self._strict_active,
            "immune_strict_mode": bool(immune_state.get("strict_mode", False)),
            "strict_source": immune_state.get("strict_source", "none"),
            "baseline": baseline,
            "last_report": self.get_last_report(),
            "last_high_at": time.strftime("%H:%M:%S", time.localtime(last_high)) if last_high else None,
            "events": events,
        }

    def _audit(self, actor: str, action: str, message: str) -> None:
        try:
            line = json.dumps({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "actor": actor, "action": action, "message": message,
            }, ensure_ascii=False)
            with open(self._audit_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception:
            pass

    @staticmethod
    def _append_jsonl(path: Path, obj: dict) -> None:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
