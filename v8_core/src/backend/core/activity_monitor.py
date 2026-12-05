# -*- coding: utf-8 -*-
"""activity_monitor.py —— WGH 子代理 5 分钟无活动保险机制（阶段一 · 武光衡 2026-10-11 新增）

对应方案 §4.3 / §11.2：在 heartbeat（意识熵心跳）与子代理执行之间增加轻量监测层。

职责：
- 监控每个子代理最近一次活动 timestamp（last_activity_ts，由 run_loop 每轮迭代结束更新）；
- 阈值 300 秒（可配 config.ACTIVITY_HALT_TIMEOUT）；
- 子代理 status=waiting（等待用户输入阻塞态）不计入超时；
- 意识熵 S_c 处于 AGITATED/CRITICAL 时触发**更高级别自愈**（模型降级/切换备用模型）；
  否则走常规自愈（上下文压缩建议 + 参数重调 + 唤醒提示）；
- 触发后调用 self_healing.SelfHealingManager 完成自愈动作，并写 logs/activity_halt.jsonl；
- 提供线程化轮询入口（可与意识熵心跳线程复用同一调度器）。

兼容性：纯增量模块，不改 CognitiveCore 主链接口；默认开启不影响主系统侧
（主系统侧 run_loop 闸门默认关闭，activity_monitor 只监控子系统内 agent）。
回滚 = 删除本文件 + logs/activity_halt.jsonl。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
__all__ = ["now_iso", "get_config_timeout", "load_subagent_state", "get_agent_activity", "evaluate_agent", "trigger_self_healing", "log_halt", "check_and_heal", "scan_all", "ActivityMonitorThread", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
STATE_FILE = PROJECT_ROOT / "data" / "subagent_state.json"
HALT_LOG = PROJECT_ROOT / "logs" / "activity_halt.jsonl"

logger = logging.getLogger("wgh.activity_monitor")

ENTROPY_STATES = ("ZEN", "STABLE", "AGITATED", "CRITICAL")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def get_config_timeout() -> float:
    """读取阈值，默认 300 秒；环境变量优先（运维/测试覆盖），否则 config.py。"""
    env = os.environ.get("ACTIVITY_HALT_TIMEOUT")
    if env is not None:
        try:
            val = float(env)
            if val > 0:
                return val
        except ValueError:
            pass
    cfg_timeout = getattr(sys.modules.get("config"), "ACTIVITY_HALT_TIMEOUT", 300.0)
    if isinstance(cfg_timeout, (int, float)) and cfg_timeout > 0:
        return float(cfg_timeout)
    return 300.0


def load_subagent_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def get_agent_activity(state: dict, agent_name: str) -> dict:
    """提取单个子代理的活动记录：{last_activity_ts, status, entropy_state}。"""
    agents = state.get("agents") or {}
    agent = agents.get(agent_name) or {}
    ts = agent.get("last_activity_ts") or agent.get("last_activity") or 0
    status = agent.get("status") or "idle"
    entropy = agent.get("entropy_state") or agent.get("awareness_entropy_state") or "ZEN"
    if entropy not in ENTROPY_STATES:
        entropy = "ZEN"
    return {"last_activity_ts": float(ts) if ts else 0.0, "status": status,
            "entropy_state": entropy}


def evaluate_agent(agent_name: str, state: dict | None = None) -> dict:
    """评估单个子代理是否需要触发保险。

    返回:
      {"agent": name, "halted": bool, "reason": str, "entropy_state": str,
       "status": str, "idle_seconds": float}
    """
    st = state if state is not None else load_subagent_state()
    info = get_agent_activity(st, agent_name)
    timeout = get_config_timeout()

    # 阻塞态不计入超时
    if info["status"] == "waiting":
        return {"agent": agent_name, "halted": False, "reason": "waiting(阻塞态，不计超时)",
                "entropy_state": info["entropy_state"], "status": info["status"],
                "idle_seconds": 0.0}

    now = time.time()
    if info["last_activity_ts"] <= 0:
        # 从未记录活动：视为刚启动，不计超时
        return {"agent": agent_name, "halted": False, "reason": "no-activity-record",
                "entropy_state": info["entropy_state"], "status": info["status"],
                "idle_seconds": 0.0}

    last_activity_ts = info.get("last_activity_ts", 0)
    idle = now - last_activity_ts
    if idle >= timeout:
        # 意识熵 AGITATED/CRITICAL → 更高一级自愈（模型降级/切换备用）
        if info["entropy_state"] in ("AGITATED", "CRITICAL"):
            reason = f"无活动 {idle:.0f}s ≥ {timeout:.0f}s，且意识熵 {info['entropy_state']}（高级自愈：模型降级/切换备用）"
        else:
            reason = f"无活动 {idle:.0f}s ≥ {timeout:.0f}s（常规自愈：上下文压缩/参数重调/唤醒）"
        return {"agent": agent_name, "halted": True, "reason": reason,
                "entropy_state": info["entropy_state"], "status": info["status"],
                "idle_seconds": round(idle, 1)}
    return {"agent": agent_name, "halted": False,
            "reason": f"活动正常（idle {idle:.0f}s < {timeout:.0f}s）",
            "entropy_state": info["entropy_state"], "status": info["status"],
            "idle_seconds": round(idle, 1)}


def trigger_self_healing(agent_name: str, entropy_state: str = "ZEN") -> dict:
    """触发 self_healing 自愈流程并返回动作记录。

    - AGITATED/CRITICAL：更高级别自愈 → 模型降级/切换备用模型（配置建议 + 降级计数）。
    - 常规：上下文压缩建议 + 参数重调 + 唤醒提示。
    """
    healing = None
    try:
        from .self_healing import SelfHealingManager  # noqa: E402
        healing = SelfHealingManager()
    except Exception as exc:  # noqa: BLE001
        logger.warning("SelfHealingManager 加载失败: %s", exc)

    if healing is not None:
        try:
            healing.record_tool(ok=False)
        except Exception:  # noqa: BLE001
            pass
        try:
            healing.report_action(f"activity_halt_wake:{agent_name}")
        except Exception:  # noqa: BLE001
            pass

    if entropy_state in ("AGITATED", "CRITICAL"):
        # 高级自愈：模型降级/切换备用模型（自适应参数重调至保守档）
        action = "MODEL_DEGRADE"
        detail = f"意识熵 {entropy_state}，切换备用模型/降级推理配置"
        if healing is not None:
            try:
                healing.adaptive_settings(stress_high=True)
            except Exception:  # noqa: BLE001
                pass
            try:
                healing.record_degradation()
            except Exception:  # noqa: BLE001
                pass
    else:
        action = "SOFT_RECOVER"
        detail = "上下文压缩建议 + 模型参数重调 + 唤醒子代理继续任务"
        if healing is not None:
            try:
                healing.adaptive_settings(stress_high=False)
            except Exception:  # noqa: BLE001
                pass

    return {"agent": agent_name, "action": action, "detail": detail,
            "entropy_state": entropy_state, "at": now_iso()}


def log_halt(record: dict) -> None:
    HALT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(HALT_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def check_and_heal(agent_name: str, state: dict | None = None,
                   write_log: bool = True, trigger: bool = True) -> dict:
    """对单个子代理执行：评估 → 若需自愈则触发 → 记日志。返回评估结果。"""
    ev = evaluate_agent(agent_name, state)
    if ev["halted"] and trigger:
        heal_rec = trigger_self_healing(agent_name, ev["entropy_state"])
        ev["healing"] = heal_rec
        ev["wakeup"] = True
        ev["wakeup_at"] = now_iso()
        if write_log:
            log_halt({
                "type": "activity_halt",
                **{k: ev.get(k) for k in ("agent", "reason", "entropy_state", "status",
                                          "idle_seconds", "wakeup", "wakeup_at")},
                "healing_action": heal_rec.get("action"),
                "healing_detail": heal_rec.get("detail"),
            })
    return ev


def scan_all(write_log: bool = True) -> list[dict]:
    """扫描全部子代理，返回每个代理的评估结果。"""
    st = load_subagent_state()
    agents = (st.get("agents") or {})
    results = []
    for name in agents:
        results.append(check_and_heal(name, st, write_log=write_log))
    return results


class ActivityMonitorThread:
    """后台轮询线程：复用意识熵心跳调度（每 30s 轮询一次）。"""

    def __init__(self, interval: float = 30.0, auto_start: bool = False):
        self._interval = float(interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_scan_results: list[dict] = []
        if auto_start:
            self.start()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="activity_monitor")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.last_scan_results = scan_all(write_log=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("activity_monitor 轮询失败: %s", exc)
            self._stop.wait(self._interval)


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="WGH 子代理 5 分钟无活动保险机制")
    ap.add_argument("--agent", default="", help="仅检查指定代理；缺省扫描全部")
    ap.add_argument("--once", action="store_true", help="单次检查并触发（不启动线程）")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.once:
        if args.agent:
            result = check_and_heal(args.agent)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        results = scan_all()
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    mon = ActivityMonitorThread(interval=30.0, auto_start=True)
    logger.info("activity_monitor 已启动（轮询间隔 30s，阈值 %s s）", get_config_timeout())
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        mon.stop()
        logger.info("activity_monitor 已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
