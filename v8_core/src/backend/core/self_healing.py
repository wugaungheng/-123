"""自我调节与自愈管理器（Self-Healing Manager）。

职责：
1. 采集真实运行指标（CPU/内存/GPU/延迟/速度/工具成功率/超时失败）。
2. 依据意识熵 S_c 状态动态调节采样参数（温度/核采样/重复惩罚/最大 token），
   高熵（AGITATED/CRITICAL）自动收紧采样以降幻觉。
3. 自愈动作：
   - 生成失败 -> 参数化重试（限次）；
   - 连续失败/高熵 -> 触发模型降级（Ollama -> llama.cpp）或切换备用模型；
   - 历史上下文超限 -> 压缩旧消息；
4. 维护运行指标窗口，供意识熵 S_c 计算运行熵分量。
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from typing import Any, Optional

from .. import config
__all__ = ["SelfHealingManager"]

logger = logging.getLogger("ire_agi.healing")


def _safe_psutil() -> Optional[Any]:
    try:
        import psutil  # type: ignore
        return psutil
    except Exception:  # noqa: BLE001
        return None


class SelfHealingManager:
    """意识熵感知的自我调节与自愈管理器。"""

    def __init__(self) -> None:
        # 运行指标窗口
        self._samples: deque[dict[str, float]] = deque(maxlen=50)
        # 延迟（秒）与 token 速度窗口
        self._latencies: deque[float] = deque(maxlen=30)
        self._speeds: deque[float] = deque(maxlen=30)
        # 统计
        self._total_calls = 0
        self._failures = 0
        self._timeouts = 0
        self._tool_calls = 0
        self._tool_failures = 0
        self._retries = 0
        self._degradations = 0
        self._last_action = ""
        self._last_action_ts = 0.0
        # S_c 3.0 新增信号（V8 感知版升级）：
        # - 工具成败窗口化（1=失败/0=成功，用于 tool_fail_rate）
        self._tool_results: deque[float] = deque(maxlen=20)
        # - self-healing 事件时间戳（retry/degradation 用于 heal_stress 指数衰减）
        self._heal_events: list[dict[str, Any]] = []
        # - 上下文利用率窗口（prompt_tokens / ctx_capacity）
        self._ctx_utils: deque[float] = deque(maxlen=5)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------
    # 指标采集
    # ------------------------------------------------------------------
    def collect_runtime_metrics(self) -> dict[str, float]:
        """采集硬件与运行指标（0~1 归一化）。

        S_c 3.0 扩展：新增 speed(已有字段) 并入 + tool_fail_rate / heal_stress /
        ctx_util 三个新信号（修复设计文档 L2-L5 局限）。所有字段 0~1，越高压力越大。
        """
        cpu = mem = gpu = 0.0
        psutil = _safe_psutil()
        if psutil is not None:
            try:
                cpu = psutil.cpu_percent(interval=0.05) / 100.0
                mem = psutil.virtual_memory().percent / 100.0
            except Exception:  # noqa: BLE001
                pass
        try:
            import pynvml  # type: ignore
            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            util = pynvml.nvmlDeviceGetUtilizationRates(handle)
            gpu = util.gpu / 100.0
        except Exception:  # noqa: BLE001
            pass

        latency = 0.0
        if self._latencies:
            latency = min(1.0, sum(self._latencies) / len(self._latencies) / 120.0)

        speed = 0.0
        if self._speeds:
            avg_speed = sum(self._speeds) / len(self._speeds)
            # 速度越低熵越高（生成缓慢=状态差）：阈值 30 tok/s 视为 1.0
            speed = min(1.0, max(0.0, 1.0 - avg_speed / 30.0))

        failure = 0.0
        if self._total_calls > 0:
            failure = min(1.0, self._failures / max(1, self._total_calls))

        timeout_rate = 0.0
        if self._total_calls > 0:
            timeout_rate = min(1.0, self._timeouts / max(1, self._total_calls))

        # 工具成败：窗口化失败率（1=失败/0=成功）
        tool_fail_rate = 0.0
        if self._tool_results:
            tool_fail_rate = sum(self._tool_results) / len(self._tool_results)

        # self-healing 压力：retry/degradation 事件按指数衰减求和后折算
        heal_stress = self._compute_heal_stress()

        # 上下文利用率：最近一次窗口均值（prompt_tokens / ctx_capacity）
        ctx_util = 0.0
        if self._ctx_utils:
            ctx_util = min(1.0, sum(self._ctx_utils) / len(self._ctx_utils))

        return {
            "cpu": round(cpu, 4),
            "mem": round(mem, 4),
            "gpu": round(gpu, 4),
            "latency": round(latency, 4),
            "speed": round(speed, 4),
            "failure": round(failure, 4),
            "timeout_rate": round(timeout_rate, 4),
            "tool_fail_rate": round(tool_fail_rate, 4),
            "heal_stress": round(heal_stress, 4),
            "ctx_util": round(ctx_util, 4),
        }

    def _compute_heal_stress(self) -> float:
        """按事件指数衰减合成 self-healing 压力（0~1）。

        重试/降级事件各自半衰期衰减（默认 60s，见 config.SC_V3_HEAL_STRESS_HALF_LIFE），
        有效计数 = Σ exp(-Δt·ln2 / half_life)；再按设计公式折算：
        heal_stress = 0.35·min(1, retries_eff/10) + 0.65·min(1, degradations_eff/3)
        """
        now = time.time()
        half_life = float(getattr(config, "SC_V3_HEAL_STRESS_HALF_LIFE", 60.0))
        lam = math.log(2.0) / max(1e-6, half_life)
        retries_eff = 0.0
        deg_eff = 0.0
        for ev in self._heal_events:
            age = max(0.0, now - float(ev.get("ts", now)))
            w = math.exp(-age * lam)
            if ev.get("kind") == "retry":
                retries_eff += w
            elif ev.get("kind") == "degradation":
                deg_eff += w
        # 清理过老事件（>10 个半衰期），避免列表无限增长
        if len(self._heal_events) > 200:
            cutoff = now - 10.0 * half_life
            self._heal_events = [ev for ev in self._heal_events if ev.get("ts", 0) >= cutoff]
        # 2026-09-11 修复 BUG-2：原公式仅由 retry/degradation 事件合成，
        # 生成失败与工具失败完全不参与 → 无重试/降级的真实失败场景（如工具
        # 连续 17 次调用仍未命中目标）heal_stress 恒为 0，R_c 被架空。
        # 现按 0.25/0.45/0.20/0.10 拆给 retry / degradation / 生成失败率 /
        # 工具失败率，使 R_c 恢复对真实压力的灵敏度。
        fail_rate = (self._failures / self._total_calls) if self._total_calls > 0 else 0.0
        tool_fail = (sum(self._tool_results) / len(self._tool_results)) if self._tool_results else 0.0
        retry_part = 0.25 * min(1.0, retries_eff / 10.0)
        deg_part = 0.45 * min(1.0, deg_eff / 3.0)
        fail_part = 0.20 * min(1.0, fail_rate / 0.5)
        tool_part = 0.10 * min(1.0, tool_fail)
        return min(1.0, retry_part + deg_part + fail_part + tool_part)

    def record_generation(
        self,
        duration_s: float,
        tokens_per_second: float,
        ok: bool,
        timed_out: bool = False,
    ) -> None:
        """记录一次生成结果。"""
        with self._lock:
            self._total_calls += 1
            self._latencies.append(duration_s)
            if tokens_per_second > 0:
                self._speeds.append(tokens_per_second)
            if not ok:
                self._failures += 1
                if timed_out:
                    self._timeouts += 1

    def record_tool(self, ok: bool) -> None:
        """记录一次工具调用结果。"""
        with self._lock:
            self._tool_calls += 1
            self._tool_results.append(0.0 if ok else 1.0)
            if not ok:
                self._tool_failures += 1

    def ingest_tool_logs(self, logs: Optional[list[dict[str, Any]]]) -> int:
        """从一轮对话的工具日志批量回填工具成败（2026-09-11 新增，修复 BUG-3）。

        背景：cognitive.py 的 record_tool 只覆盖交互式工具执行路径，任务闭环
        （_exec_steps）与直连工具路径均未登记，导致 healer.tool_calls /
        _tool_results 长期为空、failures 恒 0 → R_c 恒 ≈0.055 → S_c 与真实
        压力脱钩、降级与严格模式永不触发。本方法由 server.py 在每轮响应出口
        统一调用，补齐该断点。

        判定从严：status ∈ {error,failed,fail,timeout}、显式 ok/success=False、
        exit_code 非 0、结果体 ok=False、被频控跳过，任一命中即计失败。
        返回本轮识别到的失败条数。
        """
        if not logs:
            return 0
        failed = 0
        for e in logs:
            if not isinstance(e, dict):
                continue
            ok = True
            status = str(e.get("status", "")).strip().lower()
            if status in ("error", "failed", "fail", "timeout"):
                ok = False
            if e.get("ok") is False or e.get("success") is False:
                ok = False
            ec = e.get("exit_code")
            if isinstance(ec, int) and ec != 0:
                ok = False
            res = e.get("result")
            if isinstance(res, dict) and res.get("ok") is False:
                ok = False
            if e.get("skipped_by_rate_limit") or e.get("skipped"):
                ok = False
            self.record_tool(ok=ok)
            if not ok:
                failed += 1
        return failed

    def record_retry(self) -> None:
        with self._lock:
            self._retries += 1
            self._heal_events.append({"kind": "retry", "ts": time.time()})

    def record_degradation(self) -> None:
        with self._lock:
            self._degradations += 1
            self._heal_events.append({"kind": "degradation", "ts": time.time()})

    def record_context_usage(self, prompt_tokens: int, ctx_capacity: int) -> None:
        """记录一次生成的上下文利用率（prompt_tokens / ctx_capacity，0~1）。

        ctx_capacity <= 0 时视为未知，不记录（避免除以 0 / 无意义样本）。
        """
        if ctx_capacity <= 0 or prompt_tokens < 0:
            return
        with self._lock:
            self._ctx_utils.append(min(1.0, prompt_tokens / float(ctx_capacity)))

    # ------------------------------------------------------------------
    # 自适应采样参数
    # ------------------------------------------------------------------
    def adaptive_settings(
        self,
        sc: float,
        base: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """根据 S_c 状态给出采样参数建议（自我调节核心）。

        - ZEN/STABLE：维持基准（低温度、收紧采样，防幻觉）
        - AGITATED：进一步降低温度、提高重复惩罚、收紧 top_p、限制 max_tokens
        - CRITICAL：激进收紧 + 提示自愈
        """
        base = base or {}
        temp = float(base.get("temperature", config.DEFAULT_TEMPERATURE))
        top_p = float(base.get("top_p", config.DEFAULT_TOP_P))
        top_k = int(base.get("top_k", config.DEFAULT_TOP_K))
        repeat = float(base.get("repeat_penalty", config.DEFAULT_REPEAT_PENALTY))
        max_tokens = int(base.get("max_tokens", config.DEFAULT_MAX_TOKENS))

        state = (
            "CRITICAL" if sc >= getattr(config, "SC_STATE_HIGH", 0.75)
            else "AGITATED" if sc >= getattr(config, "SC_STATE_STABLE", 0.5)
            else "STABLE" if sc >= getattr(config, "SC_STATE_ZEN", 0.25)
            else "ZEN"
        )
        factor = getattr(config, "HEAL_ENTROPY_TEMP_FACTOR", 0.6)
        if state in ("AGITATED", "CRITICAL"):
            temp = round(temp * factor, 3)
            top_p = round(top_p * 0.9, 3)
            top_k = max(10, int(top_k * 0.8))
            repeat = round(repeat * 1.05, 3)
            # 保底预算（P0-4，2026-09-23 修正）：
            # 旧实现把预算"硬压"到 2048/1024，会截断 tool_calls 的 arguments JSON
            # （app.log 2026-09-23 10:30 "2048 tokens, finish=length" 后紧跟畸形参数
            #  如 {"code": "import os", "base": ".", "hits": "["}），
            # 表现为 API 模式下自我迭代"工具参数构造错误 / 改不动源码"。
            # 开关开启时改为"抬高下限"（不再压到 2048 以下）；关闭即完全回退旧行为。
            _legacy_cap = 2048 if state == "AGITATED" else 1024
            if bool(getattr(config, "HEAL_TOOLCALL_BUDGET_PROTECT_ENABLED", False)):
                _floor = (int(getattr(config, "HEAL_AGITATED_MIN_OUTPUT_TOKENS", 8192))
                          if state == "AGITATED"
                          else int(getattr(config, "HEAL_CRITICAL_MIN_OUTPUT_TOKENS", 4096)))
                _upper = int(getattr(config, "API_MAX_TOKENS", 8192) or 8192)
                _floor = max(_legacy_cap, min(_floor, _upper))
                max_tokens = max(max_tokens, _floor)
            else:
                max_tokens = min(max_tokens, _legacy_cap)
        return {
            "temperature": temp,
            "top_p": top_p,
            "top_k": top_k,
            "repeat_penalty": repeat,
            "max_tokens": max_tokens,
            "state": state,
        }

    # ------------------------------------------------------------------
    # 自愈决策
    # ------------------------------------------------------------------
    def should_degrade(self, entropy_high_streak: int) -> bool:
        """判断是否触发模型降级。"""
        if entropy_high_streak >= getattr(config, "HEAL_DEGRADE_AFTER", 3):
            return True
        if self._total_calls >= 3 and self._failures / self._total_calls >= 0.6:
            return True
        return False

    def compress_history(self, history: list[dict[str, str]]) -> list[dict[str, str]]:
        """上下文自管理：历史过长时压缩旧消息（P0-1 升级为 token 预算裁剪）。

        2026-09-19（移动端记忆修复）：由"固定砍到最近 N 条"升级为
        "按 token 预算裁剪（保留最近多轮 + 早期摘要）"，修复"刚聊的话题被遗忘"。
        兼容性：方法签名与返回结构（list[dict{role, content}]）保持不变；
        config.HEAL_COMPRESS_TOKEN_BUDGET_ENABLED=False 时回退旧行为（仅按条数裁剪）。
        """
        if not history:
            return history
        target = int(getattr(config, "HEAL_COMPRESS_HISTORY_TO", 24) or 24)

        if not bool(getattr(config, "HEAL_COMPRESS_TOKEN_BUDGET_ENABLED", True)):
            # 旧行为（可一键回滚）：仅按条数裁剪
            if len(history) <= target:
                return history
            trimmed = list(history[-target:])
            while trimmed and trimmed[0].get("role") != "user":
                trimmed = trimmed[1:]
            self._note_compressed(history, trimmed, "旧策略·仅按条数")
            return trimmed

        budget = int(getattr(config, "HEAL_COMPRESS_TOKEN_BUDGET", 4500) or 4500)
        # 2026-09-22 缺陷②修复：同轮工具结果必须优先留在上下文里。
        # 根因：旧裁剪只看 token 预算，工具返回的大块结果最先被挤出窗口，
        #       表现即"工具 ok 但模型说没看到结果"。此处对最近 N 条工具/观察类
        #       消息做"保底不被裁"（受条数上限约束），并在日志中标注保留条数。
        keep_tool = int(getattr(config, "HEAL_COMPRESS_KEEP_TOOL_RESULTS", 2) or 0)
        must_keep: set[int] = set()
        if keep_tool > 0:
            for _i in range(len(history) - 1, -1, -1):
                if len(must_keep) >= keep_tool:
                    break
                if self._is_tool_result_message(history[_i]):
                    must_keep.add(_i)
        tail: list[dict[str, str]] = []
        used = 0
        # 从最新一条往回累计，直到超出 token 预算或达到条数上限
        for _idx in range(len(history) - 1, -1, -1):
            msg = history[_idx]
            cost = self.estimate_tokens(str(msg.get("content") or "")) + 8
            _keep = _idx in must_keep
            if tail and not _keep and (used + cost > budget or len(tail) >= target):
                break
            if _keep and len(tail) >= target + len(must_keep):
                break
            tail.append(msg)
            used += cost
            if used > budget and not _keep:
                break
        tail.reverse()
        if len(tail) >= len(history):
            return history
        # 裁剪窗口需以 user 消息开头，避免留下"孤儿 assistant"回答
        while tail and tail[0].get("role") != "user":
            tail = tail[1:]
        if not tail:
            tail = list(history[-1:])
        dropped = history[: len(history) - len(tail)]
        head: list[dict[str, str]] = []
        summary = self.summarize_dropped(dropped) if dropped else ""
        if summary:
            head = [{"role": "system", "content": summary}]
        merged = head + tail
        self._note_compressed(history, merged, f"token 预算 {budget}")
        return merged

    @staticmethod
    def _is_tool_result_message(msg: Any) -> bool:
        """判定是否"工具结果/观察"类消息（同轮工具结果优先留在上下文）。"""
        if not isinstance(msg, dict):
            return False
        if str(msg.get("role") or "").lower() in ("tool", "function"):
            return True
        text = str(msg.get("content") or "")
        return any(m in text for m in ("[工具结果]", "[工具返回]", "工具结果:",
                                      "tool_result"))

    @staticmethod
    def _norm_text(text: Any) -> str:
        """归一化文本（去空白与常见标点），用于"自指召回"同文判定。"""
        s = "".join(str(text or "").split())
        for ch in "，。！？；：、,.!?;:\"'`（）()【】[]{}<>「」《》—-·~":
            s = s.replace(ch, "")
        return s.lower()

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """轻量 token 估算（零依赖、可离线）：CJK 字符 1 字≈1 token，其余 4 字符≈1 token。"""
        if not text:
            return 0
        cjk = 0
        for ch in text:
            if ("\u4e00" <= ch <= "\u9fff") or ("\u3040" <= ch <= "\u30ff") \
                    or ("\uac00" <= ch <= "\ud7af"):
                cjk += 1
        return cjk + (len(text) - cjk + 3) // 4

    def summarize_dropped(self, dropped: list[dict[str, str]]) -> str:
        """把被裁掉的早期对话压成一段确定性摘要（不调用模型，保证离线可用）。"""
        if not bool(getattr(config, "HEAL_COMPRESS_SUMMARY_ENABLED", True)):
            return ""
        cap = int(getattr(config, "HEAL_COMPRESS_SUMMARY_CHARS", 500) or 500)
        lines: list[str] = []
        used = 0
        for msg in dropped:
            text = " ".join(str(msg.get("content") or "").split())
            if not text:
                continue
            role = "用户" if str(msg.get("role")) == "user" else "助手"
            piece = f"{role}: {text[:120]}"
            if used + len(piece) > cap:
                lines.append(f"…（更早的 {len(dropped) - len(lines)} 条已省略）")
                break
            lines.append(piece)
            used += len(piece)
        if not lines:
            return ""
        return "【早期对话摘要（系统自动压缩，非用户新指令，仅供参考）】\n" + "\n".join(lines)

    def _note_compressed(self, before: list, after: list, how: str) -> None:
        """记录压缩动作（内部复用；不改变对外接口）。"""
        self._last_action = f"上下文压缩({how}): {len(before)} -> {len(after)}"
        self._last_action_ts = time.time()
        logger.info("自愈动作：%s", self._last_action)

    def report_action(self, action: str) -> None:
        self._last_action = action
        self._last_action_ts = time.time()
        logger.info("自愈动作：%s", action)

    # ------------------------------------------------------------------
    # V8 整合升级·阶段4：统一自愈决策入口（主链/演化循环共用）
    # ------------------------------------------------------------------
    def maybe_self_heal(self, sc: float = 0.0,
                        history: Optional[list[dict[str, str]]] = None,
                        entropy_high_streak: Optional[int] = None) -> dict[str, Any]:
        """按意识熵 S_c 与失败率触发 retry / degrade / compress 三类自愈动作。

        决策口径与既有 S_c 四态一致（ZEN/STABLE/AGITATED/CRITICAL），只新增
        统一入口，不改变 record_*/compress_history/report_action 既有行为：
          · AGITATED/CRITICAL 且高熵连续达标  -> degrade（记录 + 上报日志）
          · AGITATED/CRITICAL 且历史可压缩     -> compress（返回裁剪结果）
          · 其余高熵/失败率场景                -> retry（记录 + 上报日志）
        compress 裁剪结果不写回调用方历史（保持主链行为不变），仅回执。

        返回：{action, reason, state, sc, retries, degradations}
        """
        try:
            sc = float(sc)
        except Exception:  # noqa: BLE001
            sc = 0.0
        if sc <= 0.0:
            try:
                _m = self.collect_runtime_metrics()
                sc = float(_m.get("sc", 0.0) or 0.0)
            except Exception:  # noqa: BLE001
                sc = 0.0
        # [DYN 2026-11-07] 本模块锚点显式登记，边界可由 V8_HEAL_STAGE_* 覆盖；
        # 不再散落 if-elif 硬切，新增阶段只需往表里加一条。
        from backend.core.dynamic_mapping import stage_of as _stage_of
        state = str(_stage_of(
            sc, stages={"ZEN": 0.35, "STABLE": 0.7, "AGITATED": 0.9, "CRITICAL": 1.0},
            env_prefix="V8_HEAL_STAGE_")["stage"])
        if entropy_high_streak is None:
            entropy_high_streak = 0
        action = "none"
        reason = ""
        try:
            if state in ("CRITICAL", "AGITATED"):
                if self.should_degrade(entropy_high_streak):
                    self.record_degradation()
                    self.report_action(
                        f"[self_heal] 高熵降级: state={state} sc={sc:.4f} "
                        f"streak={entropy_high_streak}")
                    action = "degrade"
                    reason = "high_entropy_degrade"
                elif history is not None:
                    trimmed = self.compress_history(history)
                    if len(trimmed) < len(history):
                        self.report_action(
                            f"[self_heal] 高熵压缩: {len(history)} -> {len(trimmed)} 条")
                        action = "compress"
                        reason = "high_entropy_compress"
                    else:
                        self.record_retry()
                        self.report_action(
                            f"[self_heal] 高熵重试: state={state} sc={sc:.4f}")
                        action = "retry"
                        reason = "high_entropy_retry"
                else:
                    self.record_retry()
                    self.report_action(
                        f"[self_heal] 高熵重试: state={state} sc={sc:.4f}")
                    action = "retry"
                    reason = "high_entropy_retry"
            elif self._total_calls >= 3 and self._failures / self._total_calls >= 0.6:
                self.record_retry()
                self.report_action(
                    f"[self_heal] 失败率高重试: fail={self._failures}/"
                    f"{self._total_calls}")
                action = "retry"
                reason = "high_failure_rate"
        except Exception:  # noqa: BLE001
            pass
        with self._lock:
            return {
                "action": action,
                "reason": reason,
                "state": state,
                "sc": round(sc, 4),
                "retries": self._retries,
                "degradations": self._degradations,
            }

    # ------------------------------------------------------------------
    # 状态输出
    # ------------------------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        """返回自愈管理器状态（供 GUI/API）。"""
        with self._lock:
            return {
                "total_calls": self._total_calls,
                "failures": self._failures,
                "timeouts": self._timeouts,
                "tool_calls": self._tool_calls,
                "tool_failures": self._tool_failures,
                "retries": self._retries,
                "degradations": self._degradations,
                "last_action": self._last_action,
                "last_action_ts": round(self._last_action_ts, 2),
                "metrics": self.collect_runtime_metrics(),
                "avg_latency_s": round(sum(self._latencies) / len(self._latencies), 2) if self._latencies else 0.0,
                "avg_speed_tps": round(sum(self._speeds) / len(self._speeds), 1) if self._speeds else 0.0,
            }

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()
            self._latencies.clear()
            self._speeds.clear()
            self._total_calls = 0
            self._failures = 0
            self._timeouts = 0
            self._tool_calls = 0
            self._tool_failures = 0
            self._retries = 0
            self._degradations = 0
            self._tool_results.clear()
            self._heal_events.clear()
            self._ctx_utils.clear()
            self._last_action = ""
