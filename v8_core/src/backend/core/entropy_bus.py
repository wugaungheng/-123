# -*- coding: utf-8 -*-
"""熵事件总线（Entropy Event Bus）—— P1 全链路埋点 L1 感知层。

设计约束（对齐《IRE-AGI V8 全域熵嵌入_可行性分析与实施方案》§3.1 / §7.1）：

1. **异步非阻塞**：调用方只做 O(1) 的 ``emit`` 入队，落盘由独立守护线程完成，
   主生成循环不做任何 IO 与熵计算，避免拖慢 31B 生成吞吐。
2. **线程安全**：环形缓冲 + 队列 + 计数器全部在 ``threading.RLock/Condition``
   保护下读写；GUI 主线程、生成线程、子代理线程可并发 emit。
3. **环形缓冲**：内存保留最近 N 条事件供 GUI 只读展示，不无限增长。
4. **异步落盘 + 轮转**：写 ``memory/evolution/entropy_events.jsonl``，单文件超过
   ``ENTROPY_EVENTS_MAX_BYTES`` 即轮转为 ``.1/.2/...``，最多保留 K 份。
5. **不落用户原文**：文本类字段（text/content/prompt/reply/...）只记录长度，
   其余字段截断；埋点只承载统计特征与结构化摘要。
6. **埋点安全**：对外函数（含模块级 ``emit_event``）一律吞异常 —— 埋点失败
   绝不能影响业务链路。

执行侧熵（原 embodied_entropy 方案 A）：总线内置 ``ExecutionEntropyTracker``，
以工具调用序列 / 时延抖动 / 重试 / 降级 / 资源占用为信号源实时给出 E_b，
并自动附加到工具类事件与插件事件的 metrics 上。
"""

from __future__ import annotations

import atexit
import json
import math

import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any, Dict, List, Optional

# V8 优化第 4 项：熵计算逻辑抽离至纯函数模块 entropy_calculator.py，
# 本总线只保留事件路由 / 派生注册 / 线程与落盘，不再内嵌计算公式。
from .entropy_calculator import (EB_DEFAULT_WEIGHTS, calc_derived_entropy, calc_embodied_entropy)
__all__ = ["set_turn_meta", "get_turn_meta", "clear_turn_meta", "ExecutionEntropyTracker", "EntropyEvent", "EntropyBus", "get_entropy_bus", "recent_api_calls", "emit_event", "set_session", "execution_entropy"]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# ---------------------------------------------------------------------------
# 节点 / 事件类型常量（summary 与 GUI 均按此枚举展示）
# ---------------------------------------------------------------------------
NODE_LLM_REQUEST = "llm.request"      # LLM 请求前后（prompt token / 耗时 / tok-s）
NODE_LLM_CHUNK = "llm.chunk"          # 流式分块（节流后）
NODE_OLLAMA = "ollama.call"           # Ollama 后端调用（含降级）
NODE_TOOL = "tool.call"               # 工具调用前 / 返回后
NODE_PLUGIN = "plugin.exec"           # 插件注册 / 执行
NODE_SUBAGENT = "subagent.call"       # 子代理派发 / 回收
NODE_SESSION = "session.turn"         # GUI / 会话轮次（仅统计特征）
NODE_EMBODIED = "embodied.exec"       # 执行侧熵（具身熵方案 A）
NODE_ANOMALY = "anomaly.detect"       # P1.5 可信性异常（范围越界/夹取/离群/伪造）
NODE_API = "api.call"                 # P4_FIX 2026-10-12 远程 API 调用（start/end/error）

KIND_START = "start"
KIND_END = "end"
KIND_GENERATE = "generate"
KIND_TOOL_IN = "tool_in"
KIND_TOOL_OUT = "tool_out"
KIND_REGISTER = "register"
KIND_DISPATCH = "dispatch"
KIND_RECOVER = "recover"
KIND_RETRY = "retry"
KIND_DEGRADE = "degrade"
KIND_ERROR = "error"
KIND_ALERT = "alert"                  # P1.5 可信性异常告警（范围/夹取/离群/伪造）

# 文本类字段一律不落盘（只留长度）
_NO_TEXT_KEYS = ("text", "content", "prompt", "reply", "message", "input",
                 "output", "raw", "arguments", "args", "query", "user")


# ---------------------------------------------------------------------------
# 轮次元数据透传（P1.5 修复 session.turn 双源重复）
# ---------------------------------------------------------------------------
# 背景：改造前 GUI（desktop_gui._on_send / _chat_worker）与 core
# （cognitive.chat）各自 emit 一对 session.turn start/end，同一轮对话被计两次。
# 修复策略：**单一发射源** —— 只由 core.chat 发 session.turn；GUI 仅调用
# set_turn_meta() 写入本轮来源与特征（source=gui / has_attach / input_len），
# 由 core 在 emit 时合并，从而既保持"一轮一对事件"，又不丢失 GUI 侧信息。
# 元数据存放于模块级 threading.local：GUI 主线程写、core 同线程读。
# ---------------------------------------------------------------------------
_TURN_LOCAL = threading.local()


def set_turn_meta(**meta: Any) -> None:
    """写入当前线程的轮次元数据（供 session.turn 事件合并）。失败静默。"""
    try:
        cur = getattr(_TURN_LOCAL, "meta", None)
        if not isinstance(cur, dict):
            cur = {}
            _TURN_LOCAL.meta = cur
        for k, v in (meta or {}).items():
            cur[str(k)[:32]] = v
    except Exception:  # noqa: BLE001
        pass


def get_turn_meta() -> Dict[str, Any]:
    """读取当前线程的轮次元数据（副本，防止外部修改）。"""
    try:
        cur = getattr(_TURN_LOCAL, "meta", None)
        return dict(cur) if isinstance(cur, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def clear_turn_meta() -> None:
    """清除当前线程的轮次元数据（每轮结束后调用）。"""
    try:
        _TURN_LOCAL.meta = {}
    except Exception:  # noqa: BLE001
        pass


def _cfg(name: str, default: Any) -> Any:
    """读取 backend.config 配置项；缺失或异常时返回默认值。"""
    try:
        from .. import config as _c
        return getattr(_c, name, default)
    except Exception:  # noqa: BLE001
        return default


def _sanitize_metrics(metrics: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """metrics 只保留数值/布尔/短字符串（防大对象拖慢落盘）。"""
    out: Dict[str, Any] = {}
    if metrics is None:
        return out
    for k, v in (metrics or {}).items():
        str_v = str(v)
        if v is None:
            continue
        elif isinstance(v, bool) or isinstance(v, (int, float)):
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                continue
            out[str(k)] = v
        elif len(v) > 64 and isinstance(v, str):
            out[str(k)] = v[:64]
        else:
            if len(str_v) > 64:
                str_v = str_v[:64]
            out[str(k)] = str_v
    return out


def _sanitize_summary(summary: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """summary 结构化摘要：文本类字段降级为 *_len，禁止落用户原文。"""
    if not isinstance(summary, dict):
        return {}
    out: Dict[str, Any] = {}
    for k, v in summary.items():
        k_str = str(k)
        low = k_str.lower()
        if v is None:
            continue
        if any(t in low for t in _NO_TEXT_KEYS):
            out[k_str + "_len"] = len(v)
            continue
        if isinstance(v, bool) or isinstance(v, (int, float)):
            out[k_str] = v
        elif isinstance(v, str):
            out[k_str] = v[:64]
        elif isinstance(v, list):
            out[k_str] = [str(x)[:32] for x in v[:8] if x is not None]
        elif isinstance(v, tuple):
            out[k_str] = [str(x)[:32] for x in v[:8] if x is not None]
        elif isinstance(v, dict):
            out[k_str] = {str(kk)[:24]: str(vv)[:32] for kk, vv in v.items() if kk is not None and vv is not None}
        else:
            out[k_str] = str(v)[:64]
    return out


# ---------------------------------------------------------------------------
# 执行侧熵（方案 A）：工具序列 / 时延抖动 / 重试 / 降级 / 资源占用
# ---------------------------------------------------------------------------
class ExecutionEntropyTracker:
    """执行侧熵 E_b 实时估算器（滑窗，零 IO）。

    分量（各归一化到 0~1）：
    - seq       工具调用序列的 Shannon 熵（按去重工具数归一化）
    - jitter    时延抖动 = CV(min(1, cv/2))
    - retry     重试率
    - degrade   降级率
    - resource  CPU/显存占用均值（由上层喂入，缺省不计权）
    """

    # [纠偏二-6 2026-11-01] 权重双源统一：不再硬编码双份字面量。
    # 静态权威值收敛到 entropy_calculator.EB_DEFAULT_WEIGHTS（单一源），
    # 运行时若 data/entropy_weights_override.json 存在则覆盖（可演化，缺失回退默认）。
    _WEIGHTS = dict(EB_DEFAULT_WEIGHTS)

    def __init__(self, window: int = 40) -> None:
        self.window = max(4, int(window))
        self._lock = threading.Lock()
        self._tools: deque = deque(maxlen=self.window)
        self._latencies: deque = deque(maxlen=self.window)
        self._calls = 0
        self._retries = 0
        self._degrades = 0
        self._resource: Dict[str, float] = {}
        # [纠偏二-6 2026-11-01] 运行时权重覆盖（可演化参数，缺失回退 EB_DEFAULT_WEIGHTS）
        try:
            ovr = _PROJECT_ROOT / "data" / "entropy_weights_override.json"
            if ovr.is_file():
                import json as _json
                raw = _json.loads(ovr.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in self._WEIGHTS:
                        if isinstance(raw.get(k), (int, float)):
                            self._WEIGHTS[k] = float(raw[k])
        except Exception:  # noqa: BLE001
            pass

    def feed_tool(self, tool: str = "", latency_ms: float = 0.0,
                  ok: bool = True) -> None:
        with self._lock:
            self._tools.append(str(tool or "unknown"))
            self._calls += 1
            try:
                lat = float(latency_ms)
                if lat > 0:
                    self._latencies.append(lat)
            except (TypeError, ValueError):
                pass

    def feed_retry(self, n: int = 1) -> None:
        with self._lock:
            self._retries += max(0, int(n))

    def feed_degrade(self, n: int = 1) -> None:
        with self._lock:
            self._degrades += max(0, int(n))


    def snapshot(self) -> Dict[str, Any]:
        """当前执行侧熵 E_b 快照（V8 第 4 项：计算已委托 entropy_calculator 纯函数）。"""
        with self._lock:
            state = {
                "tools": list(self._tools),
                "latencies": list(self._latencies),
                "calls": self._calls,
                "retries": self._retries,
                "degrades": self._degrades,
                "resources": dict(self._resource),
                "weights": dict(self._WEIGHTS),
            }
        # 纯函数计算：无副作用，同一状态必得同一结果；对外返回结构保持不变（GUI 兼容）。
        return calc_embodied_entropy(state)


# ---------------------------------------------------------------------------
# 事件对象
# ---------------------------------------------------------------------------
class EntropyEvent:
    """单条熵事件（§7.1 结构）。"""

    __slots__ = ("ts", "session_id", "node", "kind", "metrics", "summary")

    def __init__(self, node: str, kind: str,
                 metrics: Optional[Dict[str, Any]] = None,
                 summary: Optional[Dict[str, Any]] = None,
                 session_id: Optional[str] = None,
                 ts: Optional[float] = None) -> None:
        self.ts = float(ts if ts is not None else time.time())
        self.session_id = session_id or ""
        self.node = str(node)
        self.kind = str(kind)
        self.metrics = _sanitize_metrics(metrics)
        self.summary = _sanitize_summary(summary)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts": round(self.ts, 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.ts)),
            "session_id": self.session_id,
            "node": self.node,
            "kind": self.kind,
            "metrics": self.metrics,
            "summary": self.summary,
        }

    def to_line(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


# ---------------------------------------------------------------------------
# 总线
# ---------------------------------------------------------------------------
class EntropyBus:
    """熵事件总线（单例由 ``get_entropy_bus()`` 提供）。"""

    def __init__(self,
                 enabled: bool = True,
                 path: Optional[str] = None,
                 max_bytes: Optional[int] = None,
                 keep_files: Optional[int] = None,
                 queue_max: Optional[int] = None,
                 flush_interval_s: Optional[float] = None,
                 ring_max: Optional[int] = None) -> None:
        self.enabled = bool(enabled if enabled is not None else
                            _cfg("ENTROPY_BUS_ENABLED", True))
        rel = path or str(_cfg("ENTROPY_EVENTS_LOG",
                               "memory/evolution/entropy_events.jsonl"))
        p = Path(rel)
        self.path = p if p.is_absolute() else (_PROJECT_ROOT / p)
        self.max_bytes = int(max_bytes if max_bytes is not None else
                             _cfg("ENTROPY_EVENTS_MAX_BYTES", 8 * 1024 * 1024))
        self.keep_files = int(keep_files if keep_files is not None else
                              _cfg("ENTROPY_EVENTS_KEEP_FILES", 3))
        self.queue_max = int(queue_max if queue_max is not None else
                             _cfg("ENTROPY_BUS_QUEUE_MAX", 8192))
        self.flush_interval_s = float(
            flush_interval_s if flush_interval_s is not None else
            _cfg("ENTROPY_BUS_FLUSH_INTERVAL_S", 1.0))
        ring = int(ring_max if ring_max is not None else
                   _cfg("ENTROPY_BUS_RING_MAX", 2000))

        self._ring: deque = deque(maxlen=max(64, ring))
        self._nodes = Counter()
        self._kinds = Counter()
        self._dropped = 0
        self._write_errors = 0
        self._written = 0
        self._queue: deque = deque()
        self._pending = 0
        self._cond = threading.Condition()
        self._state_lock = threading.RLock()
        self._closed = False
        self._exec = ExecutionEntropyTracker(
            window=int(_cfg("ENTROPY_TOOL_LATENCY_WINDOW", 40)))
        self._tls = threading.local()
        self._writer: Optional[threading.Thread] = None
        if self.enabled:
            self._start_writer()

    # ---------------- 会话上下文（线程局部） ----------------
    def set_session(self, session_id: str) -> None:
        self._tls.session_id = str(session_id or "")

    def get_session(self) -> str:
        return str(getattr(self._tls, "session_id", "") or "")

    # ---------------- 内部：writer ----------------
    def _start_writer(self) -> None:
        self._writer = threading.Thread(target=self._write_loop,
                                        name="entropy-bus-writer", daemon=True)
        self._writer.start()

    def _write_loop(self) -> None:
        while True:
            with self._cond:
                if not self._queue and not self._closed:
                    self._cond.wait(self.flush_interval_s)
                if not self._queue:
                    if self._closed:
                        return
                    continue
                batch = list(self._queue)
                self._queue.clear()
            if batch:
                self._write_batch(batch)
                with self._cond:
                    self._pending -= len(batch)
                    self._cond.notify_all()

    def _write_batch(self, batch: List[EntropyEvent]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._maybe_rotate()
            with self.path.open("a", encoding="utf-8") as f:
                for ev in batch:
                    f.write(ev.to_line() + "\n")
            self._written += len(batch)
        except Exception:  # noqa: BLE001 —— 落盘失败绝不上抛
            self._write_errors += 1

    def _maybe_rotate(self) -> None:
        try:
            if not self.path.exists() or self.path.stat().st_size < self.max_bytes:
                return
            keep = max(1, self.keep_files)
            oldest = self.path.with_name(self.path.name + f".{keep}")
            if oldest.exists():
                oldest.unlink()
            for i in range(keep - 1, 0, -1):
                src = self.path.with_name(self.path.name + f".{i}")
                if src.exists():
                    src.replace(self.path.with_name(self.path.name + f".{i + 1}"))
            self.path.replace(self.path.with_name(self.path.name + ".1"))
        except Exception:  # noqa: BLE001
            self._write_errors += 1

    # ---------------- 对外：emit ----------------
    def emit(self, node: str, kind: str,
             metrics: Optional[Dict[str, Any]] = None,
             summary: Optional[Dict[str, Any]] = None,
             session_id: Optional[str] = None) -> bool:
        """入队一条事件：O(1)，非阻塞，任何异常都被吞掉。"""
        if not self.enabled:
            return False
        try:
            m = dict(metrics or {})
            s = dict(summary or {})
            # P1.5：会话轮次事件合并调用线程的轮次元数据（source=gui 等），
            # 保证"GUI 发起的一轮"与"core 处理的一轮"是同一对 start/end 事件。
            if node == NODE_SESSION:
                _meta = get_turn_meta()
                if _meta:
                    for _k, _v in _meta.items():
                        s[_k] = _v
            # 执行侧熵自动派生（方案 A）：工具事件 / 重试 / 降级驱动 E_b
            try:
                # P4（2026-10-12）：API 调用接入执行侧熵派生——api.call 事件计入
                # E_b 的 seq/jitter 分量，使 R_c 真正感知自身云端 API 调用行为。
                # V8 第 4 项：计算逻辑全部委托 entropy_calculator 纯函数（calc_embodied_entropy
                # / calc_derived_entropy），本总线只保留事件路由与派生注册。
                if node in (NODE_TOOL, NODE_PLUGIN, NODE_SUBAGENT, NODE_API,
                            NODE_EMBODIED):
                    # P1（2026-10-25）：手机感知事件（NODE_EMBODIED）接入执行侧熵
                    # 派生，使 E_b 的 seq/jitter 随推帧频率/时延抖动变化可观测。
                    _tool = s.get("tool") or s.get("plugin") or s.get("agent")
                    if node == NODE_EMBODIED:
                        _tool = _tool or "phone_frame"
                    self._exec.feed_tool(
                        tool=_tool or ("api_call" if node == NODE_API else node),
                        latency_ms=float(m.get("latency_ms") or 0.0),
                        ok=bool(m.get("ok", True)))
                    if kind == KIND_RETRY:
                        self._exec.feed_retry()
                    if kind == KIND_DEGRADE:
                        self._exec.feed_degrade()
                    snap = self._exec.snapshot()  # 计算器路径（calc_embodied_entropy）
                    if snap.get("available"):
                        m.setdefault("eb", snap["eb"])
                        s.setdefault("eb_components", snap["components"])
                    # V8 第 4 项：API/工具节点派生熵（节点分布熵 + E_b 融合，纯函数）
                    try:
                        with self._state_lock:
                            _nodes = dict(self._nodes)
                        _derived = calc_derived_entropy(
                            {"nodes": _nodes, "eb_snapshot": snap})
                        if _derived:
                            s.setdefault("derived_entropy",
                                         _derived["derived_entropy"])
                    except Exception:  # noqa: BLE001
                        pass
                elif kind == KIND_DEGRADE:
                    self._exec.feed_degrade()
                elif kind == KIND_RETRY:
                    self._exec.feed_retry()
            except Exception:  # noqa: BLE001
                pass

            ev = EntropyEvent(node, kind, m, s,
                              session_id=session_id or self.get_session())
            with self._state_lock:
                self._ring.append(ev.to_dict())
                self._nodes[node] += 1
                self._kinds[kind] += 1
            with self._cond:
                if len(self._queue) >= self.queue_max:
                    with self._state_lock:
                        self._dropped += 1
                    return False
                self._queue.append(ev)
                self._pending += 1
                self._cond.notify()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ---------------- 对外：查询 / 生命周期 ----------------
    def drain(self, timeout: float = 3.0) -> bool:
        """等待队列落盘（供验收脚本使用，非生产链路调用）。"""
        if not self.enabled:
            return True
        deadline = time.time() + max(0.0, timeout)
        with self._cond:
            while self._pending > 0 and time.time() < deadline:
                self._cond.wait(0.1)
            return self._pending == 0

    def close(self) -> None:
        if not self.enabled or self._closed:
            return
        self._closed = True
        with self._cond:
            self._cond.notify_all()
        if self._writer and self._writer.is_alive():
            self._writer.join(timeout=3.0)

    def recent(self, node: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._state_lock:
            items = list(self._ring)
        if node:
            items = [e for e in items if e.get("node") == node]
        return items[-limit:]

    def stats(self) -> Dict[str, Any]:
        with self._state_lock:
            return {
                "enabled": self.enabled,
                "path": str(self.path),
                "ring": len(self._ring),
                "ring_max": self._ring.maxlen,
                "queued": len(self._queue),
                "pending": self._pending,
                "written": self._written,
                "dropped": self._dropped,
                "write_errors": self._write_errors,
                "nodes": dict(self._nodes),
                "kinds": dict(self._kinds),
                "node_types": len(self._nodes),
            }

    def execution_entropy(self) -> Dict[str, Any]:
        """当前执行侧熵 E_b 快照（方案 A）。"""
        return self._exec.snapshot()


# ---------------------------------------------------------------------------
# 单例 + 模块级便捷 API（埋点安全：全部吞异常）
# ---------------------------------------------------------------------------
_BUS: Optional[EntropyBus] = None
_BUS_LOCK = threading.Lock()


def get_entropy_bus() -> EntropyBus:
    """获取全局单例（首次调用时创建并注册 atexit 收尾）。"""
    global _BUS
    if _BUS is None:
        with _BUS_LOCK:
            if _BUS is None:
                _BUS = EntropyBus()
                try:
                    atexit.register(_BUS.close)
                except Exception:  # noqa: BLE001
                    pass
    return _BUS


def recent_api_calls(limit: int = 3) -> list[Dict[str, Any]]:
    """读取最近 limit 次 api.call 事件摘要（model / stream / ts），供认知层注入自我感知。

    P4（2026-10-12）：cognitive 每轮生成前调用，把真实发起的云端 API 调用
    写入 system_prompt，解决 V8 识别不了自身 API 调用的问题。
    """
    try:
        bus = get_entropy_bus()
        with bus._state_lock:
            ring = list(bus._ring)
        out: list[Dict[str, Any]] = []
        for ev in reversed(ring):
            if ev.get("node") == NODE_API and ev.get("kind") == KIND_END:
                summary = ev.get("summary") or {}
                model = summary.get("model")
                stream = summary.get("stream")
                ts = ev.get("iso")
                out.append({"model": model, "stream": stream, "ts": ts})
                if len(out) >= limit:
                    break
        return out
    except Exception:  # noqa: BLE001
        return []




def emit_event(node: str, kind: str,
               metrics: Optional[Dict[str, Any]] = None,
               summary: Optional[Dict[str, Any]] = None,
               session_id: Optional[str] = None) -> bool:
    """模块级埋点入口：任何异常都被吞掉，绝不影响业务链路。"""
    try:
        return get_entropy_bus().emit(node, kind, metrics, summary, session_id)
    except Exception:  # noqa: BLE001
        return False


def set_session(session_id: str) -> None:
    try:
        get_entropy_bus().set_session(session_id)
    except Exception:  # noqa: BLE001
        pass


def execution_entropy() -> Dict[str, Any]:
    try:
        return get_entropy_bus().execution_entropy()
    except Exception:  # noqa: BLE001
        return {}
