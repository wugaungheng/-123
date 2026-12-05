"""LocalLLM：框架核心语言模型的本地推理引擎封装（V8.0 高级意识熵 2.0 双后端版）。

职责：
- 双后端推理：
  * Ollama 后端（默认）：接入大参数模型（gemma4:31b / batiai/gemma4-31b:iq4），幻觉显著低于 7B；
  * llama.cpp 后端（降级）：加载本地 GGUF（ire-agi-v8-core-f16.gguf / q4_k_m）。
- 提供 generate() / generate_stream() 接口，返回附带 logprobs 的结果。
  P0.1：Ollama 0.33+ 原生支持 token 级 logprobs，非流式路径已接通（此前硬编码
  logprobs=None 导致 S_c 困惑度分量长期失效）；后端不返回时仍降级为 None。
- 自动降级：Ollama 主模型不可用/请求失败时依次尝试备用模型，最终回退 llama.cpp。
"""

from __future__ import annotations

import errno
import json
import logging
import os
import select
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

from . import config
__all__ = ["note_usage", "last_usage", "ApiAccountError", "classify_llm_error", "heal_actions_for", "GenerationResult", "register_provider", "create_provider", "LLMProvider", "OllamaProvider", "LlamaCppProvider", "ApiProvider", "LocalLLM"]

logger = logging.getLogger("ire_agi.llm")

# ---------------------------------------------------------------------------
# [SC_TOKEN_EMBED 2026-10-21] token 级意识熵嵌入：懒加载 + 热插拔旁路
#   算子/调制层任何异常不得影响 LLM 主链路；模块导入失败时静默降级为零动作。
#   接入点：generate()（非流式，前置采样调制 + 后置 per-token 熵算子落盘）、
#   generate_stream()（流式，前置调制 + 收尾 logprobs 熵采集）。
# ---------------------------------------------------------------------------
_SC_TOKEN_EMBED_API = None


def _sc_token_embed_api():
    """惰性导入 backend.core.sc_token_entropy（失败返回 None，主链路零影响）。"""
    global _SC_TOKEN_EMBED_API
    if _SC_TOKEN_EMBED_API is None:
        try:
            import backend.core.sc_token_entropy as _m
            _SC_TOKEN_EMBED_API = _m
        except Exception:  # noqa: BLE001
            logger.debug("sc_token_entropy 导入失败，熵嵌入降级为零动作",
                         exc_info=True)
            _SC_TOKEN_EMBED_API = False
    return _SC_TOKEN_EMBED_API if _SC_TOKEN_EMBED_API else None

# ---------------------------------------------------------------------------
# [P1FIX_20261005] 最近一次真实 Ollama token 计数快照（缺陷⑤：token 恒 0）
#   生成侧（_generate_ollama / _stream_ollama）收尾时记录 prompt_eval_count /
#   eval_count；API 侧（backend/api/server.py::_backfill_usage）在响应里发现
#   恒 0 的 usage 字段时回填。仅保留最近一次，带时间戳供过期判定。
# ---------------------------------------------------------------------------
_LAST_USAGE: dict = {}
_LAST_USAGE_TS: float = 0.0


def note_usage(prompt_tokens: int = 0, completion_tokens: int = 0,
               tokens_per_second: float = 0.0) -> None:
    """记录最近一次真实 token 计数（供 API 侧回填）。"""
    global _LAST_USAGE_TS
    try:
        _LAST_USAGE.clear()
        _LAST_USAGE.update({
            "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0),
            "tokens_per_second": round(float(tokens_per_second or 0.0), 3),
            "ts": time.time(),
        })
        _LAST_USAGE_TS = _LAST_USAGE["ts"]
    except Exception:  # noqa: BLE001 —— 计数记录失败绝不影响生成
        logger.debug("note_usage 记录失败", exc_info=True)


def last_usage(max_age_s: float = 120.0) -> dict:
    """返回最近一次 token 计数快照；无记录或超过 max_age_s 时返回 {}。"""
    if not _LAST_USAGE:
        return {}
    if max_age_s > 0 and (time.time() - float(_LAST_USAGE_TS or 0.0)) > max_age_s:
        return {}
    return dict(_LAST_USAGE)

# ---------------------------------------------------------------------------
# [CTX-STAGE2 2026-09-29] 上下文窗口·五段配额档位表与结构标记
# 档位由 config.CONTEXT_WINDOW_QUOTA_PROFILE 选择，权重可由
# config.CONTEXT_WINDOW_QUOTA_PROFILE_WEIGHTS(dict) 运行期整表覆盖（接口动态优先）。
# 权重含义：各段占"可用 prompt 预算"的比例；current_turn 为本轮用户输入的保底段。
# 兼容：CONTEXT_WINDOW_QUOTA_ENABLED=False（默认）时本表不参与任何计算。
# ---------------------------------------------------------------------------
_CONTEXT_WINDOW_QUOTA_PROFILES: dict = {
    "balanced": {"system_prompt": 0.26, "tool_descriptions": 0.16, "skills": 0.20,
                 "history": 0.28, "current_turn": 0.10},
    "system_heavy": {"system_prompt": 0.38, "tool_descriptions": 0.18, "skills": 0.22,
                     "history": 0.12, "current_turn": 0.10},
    "history_heavy": {"system_prompt": 0.18, "tool_descriptions": 0.12, "skills": 0.16,
                      "history": 0.44, "current_turn": 0.10},
    "compact": {"system_prompt": 0.30, "tool_descriptions": 0.22, "skills": 0.24,
                "history": 0.14, "current_turn": 0.10},
}
_CONTEXT_WINDOW_QUOTA_SEGMENTS = ("system_prompt", "tool_descriptions", "skills",
                                  "history", "current_turn")
# 结构标记：用于把单条 system 提示切成 system_prompt / tool_descriptions / skills / tail；
# 任一标记缺失即把对应内容整体归入 system_prompt 段（优雅降级，不猜内容、不丢内容）。
_CONTEXT_WINDOW_TOOL_SECTION_MARKERS = ("可用工具：", "可用工具:")
_CONTEXT_WINDOW_TOOL_SECTION_END = "子代理工具说明"
_CONTEXT_WINDOW_SKILL_SECTION_MARKERS = ("已匹配技能（按任务召回，可参考执行）：",
                                         "已固化技能（可参考）：")
_CONTEXT_WINDOW_TAIL_SECTION_MARKERS = ("【行为自评", "【外部受限会话",
                                       "【自我状态感知", "【自我可观测状态",
                                       "【自我状态遥测", "【系统遥测")

# [CTX-STAGE2] 裁剪即摘要所用的自愈管理器（惰性、复用单例；不可用时回退本地摘要）
_context_healer_singleton: Any = None


def _get_context_healer() -> Any:
    """获取"裁剪即摘要"用的 SelfHealingManager（惰性导入 + 单例 + 失败返回 None）。

    优先复用外部绑定到 LLM 实例的 healer（llm.healer，如桌面端已注入）；否则在
    backend.core.self_healing 中创建并复用一个本模块级实例。异常一律返回 None，
    由调用方回退到确定性本地摘要，保证主链路不因摘要不可用而中断。
    """
    global _context_healer_singleton
    if _context_healer_singleton is not None:
        return _context_healer_singleton
    try:
        from .core.self_healing import SelfHealingManager
        _context_healer_singleton = SelfHealingManager()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[CTX-STAGE2] 自愈管理器不可用，裁剪摘要回退本地实现: %s", exc)
        return None
    return _context_healer_singleton


# ---------------------------------------------------------------------------
# API 读取轮询参数（2026-09-15 修复 "cannot read from timed out object"）
# ---------------------------------------------------------------------------
_API_POLL_TIMEOUT_FALLBACK = 2.5


def _api_poll_timeout() -> float:
    """API 取消检查轮询粒度（秒）：`config.API_POLL_TIMEOUT` 覆盖，非法值用兜底值。

    2026-09-15 修订：该值不再用于压低 socket 读超时（那样会让 io.BufferedReader
    每次读超时都 reset 内部缓冲、丢弃已读分片），而是作为取消 watcher 的检查间隔
    （_api_cancel_watcher 中再 clamp 到 ≤0.5s），保证停止键秒级生效。
    """
    try:
        v = float(getattr(config, "API_POLL_TIMEOUT", 0) or 0)
    except Exception:  # noqa: BLE001
        v = 0.0
    return v if v > 0 else _API_POLL_TIMEOUT_FALLBACK


def _api_cancel_poll() -> float:
    """取消检查等待粒度（秒）：clamp 到 [0.05, 0.5]，保证停止键秒级生效。"""
    return max(0.05, min(_api_poll_timeout(), 0.5))


def _api_stall_limit() -> float:
    """单次请求「累计无数据」容忍上限（秒），默认沿用 API_TIMEOUT（300s）。

    轮询重读并非无限容忍：超过该时长仍无任何字节返回，按真超时上抛，
    避免服务端断流后读取循环空转。
    """
    try:
        v = float(getattr(config, "API_TIMEOUT", 300) or 300)
    except Exception:  # noqa: BLE001
        v = 300.0
    return v if v > 0 else 300.0


def _p1_emit(node: str, kind: str, metrics=None, summary=None) -> None:
    """P1 全链路熵埋点入口（失败静默：埋点异常绝不打断生成链路）。

    node / kind 取值与 backend/core/entropy_bus.py 中的 NODE_* / KIND_* 常量
    一致；埋点只记统计特征与结构化摘要，不落任何用户原文。
    """
    try:
        from .core.entropy_bus import emit_event
        emit_event(node, kind, metrics, summary)
    except Exception:  # noqa: BLE001
        pass

# 官方 llama.cpp b10595 DLL 采用"显式加载 backend"机制；
# llama-cpp-python 0.3.35 绑定不主动调用 ggml_backend_load_all，
# 需手动加载一次 CPU/CUDA backend，否则报 "no backends are loaded"。
_BACKENDS_LOADED = False


def _sac_enforcing() -> bool:
    """Smart App Control 是否处于强制拦截状态（1=On / 0=Off / 2=Evaluation）。"""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\\CurrentControlSet\\Control\\CI\\Policy",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "VerifiedAndReputablePolicyState")
        return int(value) == 1
    except Exception:  # noqa: BLE001
        return False


def _ensure_backends_loaded() -> None:
    """确保 llama.cpp 的 CPU/CUDA backend 已注册（幂等）。"""
    global _BACKENDS_LOADED
    if _BACKENDS_LOADED:
        return
    try:
        import ctypes
        import llama_cpp

        lib_dir = os.path.join(os.path.dirname(llama_cpp.__file__), "lib")
        os.add_dll_directory(lib_dir)
        # [SAC-FIX 2026-11-13] Smart App Control 强制开启时，lib 下未签名的
        # ggml-cpu-*.dll 会被 WDAC 策略逐个拒绝，每次拒绝都弹一次「损坏的影像」。
        # 实测 ggml_backend_load_all_from_path 返回 count=0（一个都没加载成功），
        # 预加载纯属无效动作，故检测到 SAC 强制开启时直接跳过，消除启动期弹窗。
        if _sac_enforcing():
            logger.warning(
                "Smart App Control 强制开启，跳过 llama.cpp backend 预加载"
                "（未签名 DLL 会被拦截并弹窗）"
            )
            _BACKENDS_LOADED = True
            return
        ggml = ctypes.CDLL(os.path.join(lib_dir, "ggml.dll"))
        loader = ggml.ggml_backend_load_all_from_path
        loader.argtypes = [ctypes.c_char_p]
        loader.restype = ctypes.c_int
        count = loader(lib_dir.encode("utf-8"))
        logger.info("llama.cpp backends loaded (count=%s)", count)
        _BACKENDS_LOADED = True
    except Exception as exc:  # noqa: BLE001
        logger.warning("backend 预加载跳过: %s", exc)


class ApiAccountError(RuntimeError):
    """API 账户级错误（HTTP 402 余额不足 / 401 / 403 认证失败等）。

    CHAT_API_FIX（2026-10-13）：此类错误与模型能力、网络瞬时故障无关，
    重试与自愈均无效，必须停止无效重试并向用户给出清晰提示（充值或切换
    本地后端）。消息体只含用户可读文案，禁止携带原始 JSON 错误堆栈。
    """


# ======================================================================
# [LLM-UNIFY 2026-10-21] LLM 后端通用化：统一错误分类与自愈动作表
# 两后端（Ollama / API / llama.cpp）的生成层异常统一归类为错误族（family），
# 上层（cognitive_chat._generate_with_healing）按错误族查统一动作表决策，
# 不再按"是否 API / 是否 Ollama"写死分支。本地与 API 同一套规则。
# ======================================================================
LLM_ERROR_FAMILIES = {
    "timeout": "timeout",          # 请求/读超时
    "network": "network",          # 连接失败 / DNS / socket
    "truncated": "truncated",      # 输出截断（finish_reason=length 类）
    "blocked": "blocked",          # 请求被拦截 / 内容审查 / 安全拒绝
    "missing_param": "missing_param",  # 参数缺失 / 请求格式错误
    "not_found": "not_found",      # 模型 / 端点 / 资源不存在
    "account": "account",          # 账户级错误（402/401/403）
    "unknown": "unknown",
}
_LLM_ERR_ACCOUNT = ("402", "401", "403", "余额", "insufficient",
                    "authentication", "unauthorized", "invalid api key")
_LLM_ERR_BLOCKED = ("blocked", "拦截", "content filter", "审查",
                    "safety", "inappropriate", "policy")
_LLM_ERR_MISSING = ("missing", "参数缺失", "invalid request", "格式错误",
                    "param", "argument", " 400 ")
_LLM_ERR_NOTFOUND = ("not found", " 404 ", "model_not_found", "不存在",
                     "没有找到", "unknown model", "unknown endpoint")
_LLM_ERR_TIMEOUT = ("timeout", "timed out", "读超时", "超时",
                    "connection timed out", "read timed out")
_LLM_ERR_NETWORK = ("connection", "connect", "network", "dns", "socket",
                    "无法连接", "10061", "10054", "winerror", "refused")


def classify_llm_error(exc: BaseException, backend: str = "") -> str:
    """把生成层异常归类为统一错误族（LLM_ERROR_FAMILIES 之一）。

    匹配顺序：account -> blocked -> missing_param -> not_found ->
    timeout -> network -> unknown。backend 仅作日志上下文，分类不依赖
    后端——两后端同一套规则（[LLM-UNIFY] 核心约束）。
    """
    text = str(exc).lower()
    for _mk in _LLM_ERR_ACCOUNT:
        if _mk in text:
            return "account"
    for _mk in _LLM_ERR_BLOCKED:
        if _mk in text:
            return "blocked"
    for _mk in _LLM_ERR_MISSING:
        if _mk in text:
            return "missing_param"
    for _mk in _LLM_ERR_NOTFOUND:
        if _mk in text:
            return "not_found"
    for _mk in _LLM_ERR_TIMEOUT:
        if _mk in text:
            return "timeout"
    for _mk in _LLM_ERR_NETWORK:
        if _mk in text:
            return "network"
    return "unknown"


# 统一自愈动作表：family -> 动作序列（两后端共用）。
#   retry        ：同参数重试（受 HEAL_MAX_RETRIES 上限约束）
#   raise_budget ：token_boost 提预算重生成（截断自愈）
#   switch_model ：切换同后端备用模型
#   degrade      ：降级本地备选后端（Ollama -> llama.cpp）
#   fallback_api ：API 账户级错误按开关降级本地（API_402_FALLBACK_OLLAMA）
#   wgh          ：注入 WGH 修复辅助提示（与工具层 fail_sig/WGH 闭环同源）
#   stop         ：硬停止，不再重试
UNIFIED_HEAL_ACTIONS: dict[str, tuple[str, ...]] = {
    "timeout":       ("retry", "wgh", "switch_model"),
    "network":       ("retry", "wgh", "switch_model"),
    "truncated":     ("raise_budget", "wgh", "retry"),
    "blocked":       ("wgh", "retry", "stop"),
    "missing_param": ("wgh", "retry", "stop"),
    "not_found":     ("switch_model", "degrade", "stop"),
    "account":       ("fallback_api", "stop"),
    "unknown":       ("retry", "stop"),
}


def heal_actions_for(family: str) -> tuple[str, ...]:
    """按错误族返回统一动作序列（未知族回落 unknown）。"""
    return UNIFIED_HEAL_ACTIONS.get(family, UNIFIED_HEAL_ACTIONS["unknown"])


# ---------------------------------------------------------------------------
# LLM_AUTO_FAILOVER（2026-10-22）：本地后端连续失败自动熔断/降级 API
#   - 失败计数/切换时间戳留痕 data/llm_retry_guard.json（等效文件：data/
#     retry_guard.json 已被 P1-4 指纹策略占用，不复用同一文件避免语义冲突）
#   - 达到 fail_threshold 后自动接入 API 云端后端；冷却期内不重复触发
#   - 通用路由约束：目标后端一律走 create_provider 工厂查表，不绑定单一厂商
# ---------------------------------------------------------------------------
_LOCAL_BACKENDS = ("ollama", "llamacpp")


def _is_local_backend_name(backend: str) -> bool:
    """判断后端是否为本地后端（ollama / llamacpp）。"""
    return str(backend).strip().lower() in _LOCAL_BACKENDS


def _retry_guard_path() -> Path:
    try:
        cfg_path = getattr(config, "LLM_RETRY_GUARD_FILE", None)
        if cfg_path is not None:
            return Path(cfg_path)
        return Path(getattr(config, "DATA_DIR", Path("data"))) / "llm_retry_guard.json"
    except Exception:  # noqa: BLE001 —— 路径解析失败兜底到相对路径，不阻断
        return Path("data/llm_retry_guard.json")


def _load_retry_guard() -> dict[str, Any]:
    """读取熔断留痕文件；缺失/损坏返回空 dict（不抛异常）。"""
    try:
        p = _retry_guard_path()
        if p.is_file():
            with open(p, "r", encoding="utf-8") as _f:
                _data = json.load(_f)
                if isinstance(_data, dict):
                    return _data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_retry_guard(state: dict[str, Any]) -> None:
    """原子写熔断留痕文件；失败仅记 debug 日志，不阻断主链路。"""
    try:
        p = _retry_guard_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        _tmp = p.with_suffix(".json.tmp")
        with open(_tmp, "w", encoding="utf-8") as _f:
            json.dump(state, _f, ensure_ascii=False, indent=2)
        _tmp.replace(p)
    except Exception as _exc:  # noqa: BLE001 —— 留痕失败不阻断主链路
        logger.debug("retry_guard 留痕失败: %s", _exc)


def _is_user_cancel_exc(exc: BaseException) -> bool:
    """用户主动取消类异常不参与熔断计数（停止键等人工中断）。"""
    _text = f"{type(exc).__name__}: {exc}".lower()
    return any(k in _text for k in ("cancel", "用户停止", "已由用户停止", "stopped by user"))


@dataclass
class GenerationResult:
    """一次生成的完整结果。"""

    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_s: float = 0.0
    tokens_per_second: float = 0.0
    # 每个 token 的 logprobs（用于熵计算），可能为 None
    logprobs: Optional[list[dict[str, Any]]] = None
    # 生成过程中触发的工具调用（JSON 字符串列表）
    tool_calls: list[str] = field(default_factory=list)
    # 实际使用的后端与模型（供状态面板与自愈决策）
    backend: str = ""
    model_name: str = ""
    # 上下文窗口容量（供 S_c 3.0 ctx_util = prompt_tokens / ctx_capacity 使用；
    # <=0 表示未知/不记录）
    ctx_capacity: int = 0
    # 输出完整性硬信号（2026-09-11 回合完整性链路）：finish_reason 为上游原始
    # 停止原因（"length"=触顶截断 / "stop"=自然收尾 / ""=后端未提供），
    # token_limit 为本次请求的输出 token 上限。认知层据此判定"是否被截断"，
    # 不再依赖 _looks_truncated 的文本形貌猜测。
    finish_reason: str = ""
    token_limit: int = 0
    # 思维链（思考过程）文本（P1 思维模式显示 2026-10-12）：llamacpp 降级路径
    # 旁路收集的 <|channel>thought...<channel|> 思考块拼接结果；默认空串，
    # 其余后端（api / ollama / 非流式）不采集时保持为空，行为与改造前完全兼容。
    thinking: str = ""
    # 推理 token 统计（P4_FIX 2026-10-12）：DeepSeek 深度思考等 API 端点返回的
    # reasoning_tokens（usage.reasoning_tokens）。原 _generate_api 已传该参数但
    # 字段缺失导致 API 模式构造 TypeError 并降级本地 —— 补字段以恢复 API 主链路。
    reasoning_tokens: int = 0


# ---------------------------------------------------------------------------
# P5-STAGE1（2026-10-12）：LLM Provider 抽象 —— 注册表 + 工厂
#   统一 Provider 协议：list_models / generate / generate_stream / embed。
#   LocalLLM.generate / generate_stream 改为「查表创建 Provider」优先，未注册
#   后端走旧 if/elif 兜底（行为与改造前一致）。新增后端只需实现 LLMProvider
#   并 register_provider(name, cls)，无需再改分发函数。
#   配置外置：后端/模型/URL/Key/fallback 均由 data/llm_providers.json 提供
#   （config.provider_cfg 读取），config 常量仅作兜底。
# ---------------------------------------------------------------------------
_PROVIDER_REGISTRY: dict[str, type["LLMProvider"]] = {}


def register_provider(name: str, provider_cls: type["LLMProvider"]) -> None:
    """注册后端 Provider 工厂（类）。name 大小写不敏感。"""
    _PROVIDER_REGISTRY[str(name).strip().lower()] = provider_cls




def create_provider(backend: str, llm: "LocalLLM") -> Optional["LLMProvider"]:
    """按 backend 名查表创建 Provider 实例；未注册后端返回 None（走旧兜底）。"""
    cls = _PROVIDER_REGISTRY.get(str(backend).strip().lower())
    if cls is None:
        return None
    try:
        return cls(llm)
    except Exception:  # noqa: BLE001 —— 实例化失败不阻断主链路，回退旧分发
        return None




class LLMProvider:
    """Provider 统一协议（P5-STAGE1）。

    子类需实现 generate / generate_stream；list_models / embed 提供默认实现。
    所有方法均以 LocalLLM 实例为上下文（self.llm），可直接复用其内部能力。
    """

    name = "base"

    def __init__(self, llm: "LocalLLM") -> None:
        self.llm = llm

    def list_models(self) -> list[str]:
        """枚举本后端可用模型；失败返回空列表。"""
        try:
            return self.llm.available_models()
        except Exception:  # noqa: BLE001
            return []

    def generate(self, messages, temperature, max_tokens, top_p, **kwargs) -> "GenerationResult":
        raise NotImplementedError

    def generate_stream(self, messages, temperature, max_tokens, collector, **kwargs):
        raise NotImplementedError

    def embed(self, texts: list[str]) -> list[list[float]]:
        """文本嵌入（可选能力）；不支持时返回空列表。"""
        return []


class OllamaProvider(LLMProvider):
    """Ollama 后端 Provider：非流式/流式生成委托 LocalLLM._generate_ollama/_stream_ollama。"""

    name = "ollama"

    def generate(self, messages, temperature, max_tokens, top_p, **kwargs) -> "GenerationResult":
        return self.llm._generate_ollama(
            messages, temperature, max_tokens, top_p,
            kwargs.get("top_k"), kwargs.get("repeat_penalty"),
            kwargs.get("get_logprobs", True))

    def generate_stream(self, messages, temperature, max_tokens, collector, **kwargs):
        # STREAM_PARAM_FIX-20261026：关键字传参，避免 collector 错位进 top_p（流式回退根因）
        return self.llm._stream_ollama(
            messages, temperature, max_tokens,
            top_p=kwargs.get("top_p"),
            top_k=kwargs.get("top_k"),
            repeat_penalty=kwargs.get("repeat_penalty"),
            collector=collector,
        )


class LlamaCppProvider(LLMProvider):
    """llama.cpp 本地 GGUF 后端 Provider。"""

    name = "llamacpp"

    def generate(self, messages, temperature, max_tokens, top_p, **kwargs) -> "GenerationResult":
        return self.llm._generate_llamacpp(
            messages, temperature, max_tokens, top_p,
            kwargs.get("top_k"), kwargs.get("repeat_penalty"),
            kwargs.get("get_logprobs", True))

    def generate_stream(self, messages, temperature, max_tokens, collector, **kwargs):
        # STREAM_PARAM_FIX-20261026：关键字传参，避免 collector 错位进 top_p（流式回退根因）
        return self.llm._stream_llamacpp(
            messages, temperature, max_tokens,
            top_p=kwargs.get("top_p"),
            top_k=kwargs.get("top_k"),
            repeat_penalty=kwargs.get("repeat_penalty"),
            collector=collector,
        )


class ApiProvider(LLMProvider):
    """OpenAI 兼容 API 后端 Provider（DeepSeek 等）。"""

    name = "api"

    def generate(self, messages, temperature, max_tokens, top_p, **kwargs) -> "GenerationResult":
        return self.llm._generate_api(messages, temperature, max_tokens, top_p)

    def generate_stream(self, messages, temperature, max_tokens, collector, **kwargs):
        # STREAM_PARAM_FIX-20261026：关键字传参（collector→collector、top_p→top_p），
        # 修复 collector 错位进 top_p 导致 float(dict) 流式回退的根因
        return self.llm._stream_api(
            messages, temperature, max_tokens,
            top_p=kwargs.get("top_p"),
            collector=collector,
        )


# 种子注册：内置三后端（ollama / llamacpp / api）
register_provider("ollama", OllamaProvider)
register_provider("llamacpp", LlamaCppProvider)
register_provider("api", ApiProvider)


class LocalLLM:
    """本地大模型封装（双后端）。"""

    def __init__(
        self,
        model_path: Optional[str] = None,
        backend: Optional[str] = None,
        ollama_model: Optional[str] = None,
    ) -> None:
        self.model_path = model_path or str(config.get_model_path() or "")
        # backend: "ollama" / "llamacpp"
        self.backend = backend or getattr(config, "LLM_BACKEND", "ollama")
        self.ollama_base_url = getattr(config, "OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        self.ollama_model = ollama_model or getattr(config, "OLLAMA_MODEL", "gemma4:26b")
        self.ollama_fallbacks = list(getattr(config, "OLLAMA_FALLBACK_MODELS", []))
        # 上下文窗口基数；31B 系模型会在此基础上自动压低，避免 24GB 显存 OOM
        self._num_ctx_base = int(getattr(config, "OLLAMA_NUM_CTX", 12288) or 12288)
        self.ollama_available = False
        self._ollama_tried_models: list[str] = []
        # ---- 远程 API 后端（OpenAI 兼容：DeepSeek 等）----
        self.api_enabled = bool(getattr(config, "API_ENABLED", False))
        self.api_base_url = str(getattr(config, "API_BASE_URL", "") or "").rstrip("/")
        self.api_model = str(getattr(config, "API_MODEL", "deepseek-chat"))
        self.api_available = False
        # 构造时显式指定后端 -> 不被持久化选择覆盖
        self._explicit_backend = bool(backend)
        self.backend_choice = "local"
        self._llm = None
        self._loaded = False
        self._load_error: Optional[str] = None
        self.load_duration_s = 0.0
        self._degraded = False
        # [OPT-2026-10-02 ④] 降级可见：远程 API 不可用而回退本地模型时，置一次性用户可见
        # 提示，由 cognitive 在回复尾部追加（消费即清，避免刷屏）。
        # 见 consume_local_fallback_notice()。
        self._local_fallback_notice: Optional[str] = None
        # 应用 GUI 持久化的后端选择（local / api）
        self._restore_backend_choice()
        # 修复停止键（API 后端）：取消事件（与 GUI/HTTP 共用 _TASK_CANCEL_EVT），
        # 由 set_cancel_event 挂载；_stream_api / _generate_api 读取循环据此中断。
        self.cancel_event = None
        # ---- P0-1（2026-09-21）prompt 预算估算校准状态 ----
        # 保存"最近一次真实 prompt_eval_count"与其对应的本地加权估算值，供下一次
        # _estimate_prompt_tokens 做系数校准；无有效样本时退回纯本地 CJK 估算。
        # 相关开关见 config：OLLAMA_PROMPT_ESTIMATE_MODE / OLLAMA_PROMPT_CALIB_ENABLED。
        self._prompt_calib_units = 0.0    # 上次真实采样对应的本地加权单位
        self._prompt_calib_tokens = 0     # 上次回填的真实 prompt_eval_count
        self._prompt_calib_ratio = 0.0    # 校准系数（0 表示暂无样本，退回本地估算）
        self._prompt_calib_samples = 0    # 已累积的有效样本数

    def set_cancel_event(self, evt) -> None:
        """挂载取消事件（GUI/HTTP 共用），供 API 流式/分块读取循环中断检查。

        接入方式与 core.cancel_event 一致：desktop_gui 启动时注入
        _api_server._TASK_CANCEL_EVT；置位后下一次读取迭代即抛
        RuntimeError("生成已由用户停止")，保证停止键秒级生效。
        """
        self.cancel_event = evt

    def _raise_if_cancelled(self) -> None:
        """取消事件置位即抛异常；未挂载事件时无副作用（保持旧行为）。"""
        evt = getattr(self, "cancel_event", None)
        if evt is not None and evt.is_set():
            raise RuntimeError("生成已由用户停止")

    @staticmethod
    def _set_api_socket_timeout(resp, timeout: float = 1.0) -> None:
        """把 urllib 响应底层 socket 超时设为 `timeout`，并清 timed-out 标志。

        2026-09-15 修订：读取路径已改为「长超时（_api_stall_limit）+ 取消 watcher
        shutdown 唤醒」（见 _arm_api_cancel_watcher），不再需要把超时压低到 1-2.5s
        轮询——周期性读超时会让 io.BufferedReader reset 缓冲、静默丢弃已读分片。
        本方法保留为通用工具：用于显式恢复/调整底层 socket 超时与清除
        http.client 的 timed-out 标志。
        """
        try:
            fp = getattr(resp, "fp", None)
            if fp is not None:
                raw = getattr(fp, "raw", None)
                if raw is not None:
                    if hasattr(raw, "_timeout_occurred"):
                        raw._timeout_occurred = False
                    sock = getattr(raw, "_sock", None)
                    if sock is not None:
                        sock.settimeout(timeout)
        except Exception:  # noqa: BLE001  底层结构差异时放弃覆写，仅降级为长超时
            pass

    @staticmethod
    def _api_raw_socket_io(resp):
        """取出响应底层的 http.client SocketIO 对象（取不到返回 None）。"""
        try:
            fp = getattr(resp, "fp", None)
            raw = getattr(fp, "raw", None) if fp is not None else None
            return raw
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _is_timeout_oserror(exc: BaseException) -> bool:
        """判定 OSError 是否属于「socket 读超时」族（而非真实 I/O 故障）。

        Python 3.11 首次读超时后，同一 socket 的重读不再抛 socket.timeout，
        而是抛 OSError("cannot read from timed out object")；errno 形态
        （EAGAIN/EWOULDBLOCK/ETIMEDOUT）一并纳入，其余 OSError 照旧上抛。
        """
        msg = str(exc).lower()
        if "timed out" in msg or "timeout" in msg:
            return True
        return getattr(exc, "errno", None) in (errno.EAGAIN, errno.EWOULDBLOCK,
                                               errno.ETIMEDOUT)

    @staticmethod
    def _api_socket_probe(sock, timeout: float = 0.05) -> str:
        """用 MSG_PEEK 探测底层 socket 状态：'data' / 'eof' / 'wait' / 'unknown'。

        MSG_PEEK 不消费数据。返回 b"" 表示对端已关闭且无剩余数据（真 EOF）；
        抛读超时表示当前无数据但连接仍可用（'wait'）。探测用短超时（默认 50ms），
        结束后恢复原超时，避免把响应 socket 的长超时（卡死兜底）拖进探测。
        """
        try:
            prev = sock.gettimeout()
        except Exception:  # noqa: BLE001
            prev = None
        try:
            sock.settimeout(timeout)
            if sock.recv(1, socket.MSG_PEEK) == b"":
                return "eof"
            return "data"
        except (socket.timeout, TimeoutError):
            return "wait"
        except OSError:  # noqa: PERF203
            return "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"
        finally:
            try:
                sock.settimeout(prev)
            except Exception:  # noqa: BLE001
                pass

    def _recover_api_socket(self, resp, timeout: Optional[float] = None) -> bool:
        """读超时后恢复可读状态：清 timed-out 标志 + 重设 socket 超时。

        Python 3.11 的 http.client.SocketIO 在首次读超时后置位
        `_timeout_occurred=True`，此后同一连接上任何 read/readline 都直接抛
        OSError("cannot read from timed out object")——连接被一次性报废，即使
        服务器只是慢了一拍。故捕获该异常后必须先清标志 + 重设超时才可重读。
        返回 True 表示已完成恢复（False = 底层结构不可识别，调用方应上抛）。
        """
        to = _api_poll_timeout() if timeout is None else float(timeout)
        raw = self._api_raw_socket_io(resp)
        if raw is None:
            return False
        try:
            if hasattr(raw, "_timeout_occurred"):
                raw._timeout_occurred = False
        except Exception:  # noqa: BLE001
            pass
        try:
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                sock.settimeout(to)
        except Exception:  # noqa: BLE001
            pass
        return True

    # ------------------------------------------------------------------
    # 取消 watcher：用「长超时 + shutdown 唤醒」替代短超时轮询
    # ------------------------------------------------------------------
    def _api_cancel_watcher(self, sock, evt, stop) -> None:  # noqa: ANN001
        """取消事件置位即 shutdown 底层 socket，立即唤醒阻塞中的 recv/read。

        这是停止键「秒级生效」的实现方式：不再把 socket 超时压低到 1-2.5s 轮询，
        而是在取消时主动打断阻塞读。好处是不引入任何周期性读超时——
        io.BufferedReader 一旦底层读超时就会 reset 内部缓冲丢弃已读分片。
        """
        interval = _api_cancel_poll()
        while not stop.wait(interval):
            if not evt.is_set():
                continue
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            except Exception:  # noqa: BLE001
                pass
            return

    def _arm_api_cancel_watcher(self, resp) -> None:
        """为本次响应挂载取消 watcher，并把 socket 超时放回长超时。

        同一 socket 复用已有 watcher（读取循环每行都会调用本方法，不能每行起线程）。
        未挂载取消事件（cancel_event=None）时只设长超时，保持旧行为。
        """
        raw = self._api_raw_socket_io(resp)
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is None:
            return
        try:
            sock.settimeout(_api_stall_limit())
        except Exception:  # noqa: BLE001
            pass
        evt = getattr(self, "cancel_event", None)
        if evt is None:
            return
        thread = getattr(self, "_api_watch_thread", None)
        if (getattr(self, "_api_watch_sock", None) is sock
                and thread is not None and thread.is_alive()):
            return
        self._disarm_api_cancel_watcher()
        stop = threading.Event()
        thread = threading.Thread(
            target=self._api_cancel_watcher, args=(sock, evt, stop),
            daemon=True, name="api-cancel-watcher")
        self._api_watch_sock = sock
        self._api_watch_stop = stop
        self._api_watch_thread = thread
        try:
            thread.start()
        except Exception:  # noqa: BLE001  线程起不来不影响读取（退化为长超时）
            self._disarm_api_cancel_watcher()

    def _disarm_api_cancel_watcher(self) -> None:
        """停止并清理取消 watcher（请求结束/异常/生成器关闭时调用）。"""
        stop = getattr(self, "_api_watch_stop", None)
        if stop is not None:
            try:
                stop.set()
            except Exception:  # noqa: BLE001
                pass
        self._api_watch_stop = None
        self._api_watch_thread = None
        self._api_watch_sock = None

    def _api_is_eof(self, resp) -> bool:
        """判定响应流是否真的结束（对端关闭且无残余数据）。

        只认底层 socket MSG_PEEK 返回 0（真 EOF）。探测为 wait/data/unknown
        （服务器只是慢、结构不可识别）一律返回 False —— 宁可继续等待并最终由
        _api_stall_limit 兜底上抛，也不把「慢」当「完」（旧实现静默截断的风险点）。
        """
        raw = self._api_raw_socket_io(resp)
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is None:
            return True  # 结构不可识别：保持旧行为（空块即视为结束）
        return self._api_socket_probe(sock) == "eof"

    def _api_wait_readable(self, resp, timeout: float) -> Optional[bool]:
        """等待响应底层 socket 可读。True=可读 / False=等待超时 / None=无法探测。

        为什么不直接用「短超时 + readline 轮询」：io.BufferedReader 一旦底层读
        超时就会 reset 内部缓冲，把已读入但未凑齐一行的分片静默丢弃（Windows 实测
        会丢掉前半行）。select 只等待可读性、不消费数据，可在**不触发任何 socket
        读超时**的前提下做到「秒级取消检查 + 零丢包」。
        """
        raw = self._api_raw_socket_io(resp)
        sock = getattr(raw, "_sock", None) if raw is not None else None
        if sock is None:
            return None
        try:
            ready, _, _ = select.select([sock], [], [], timeout)
            return bool(ready)
        except (OSError, ValueError):  # 非 socket / 已关闭：交回调用方直接读
            return None

    def _api_readline_interruptible(self, resp) -> Optional[bytes]:
        """可中断的 readline：读超时/取消均不报废连接、不丢已读分片。

        2026-09-15 修复（两层）：
        1) 旧实现只捕获 (socket.timeout, TimeoutError)，而 Python 3.11 首次读
           超时后 SocketIO 置位 `_timeout_occurred`，重读抛
           OSError("cannot read from timed out object") 直接冒泡 → 整条连接作废
           （"API 生成失败: cannot read from timed out object"）。现补捕该超时族
           OSError，清标志重设超时后继续重读。
        2) 更隐蔽：io.BufferedReader 在底层读超时后会 reset 内部缓冲，已读入但
           未凑齐一行的分片数据被静默丢弃（SSE 行被 TCP 分片且分片间隔超过轮询
           超时即触发，实测会丢前半行）。故不再用 1s 短超时轮询：socket 保持长超时
           （_api_stall_limit，仅作卡死兜底），取消改由 _arm_api_cancel_watcher 的
           watcher 线程 shutdown socket 立即唤醒阻塞读——停止键仍秒级生效，且不再
           因频繁读超时丢数据。
        """
        self._arm_api_cancel_watcher(resp)
        stall = _api_stall_limit()
        deadline = time.time() + stall
        while True:
            self._raise_if_cancelled()
            # 取消检查粒度：先 select 等可读（只等待、不消费、不触发读超时），
            # 等待超时即回到顶部检查取消事件 → 停止键秒级生效，且不因轮询丢分片。
            if self._api_wait_readable(resp, _api_cancel_poll()) is False:
                if time.time() > deadline:
                    raise socket.timeout("api read stalled (no data)")
                continue
            try:
                line = resp.readline()
            except (socket.timeout, TimeoutError):
                # 长超时兜底：服务器长时间无数据（真卡死）。先查取消，再恢复重读
                self._raise_if_cancelled()
                if not self._recover_api_socket(resp, stall):
                    raise
            except OSError as exc:
                if not self._is_timeout_oserror(exc):
                    # 取消 watcher 的 shutdown 会打断阻塞读，可能抛出非超时族
                    # OSError（连接被本地关闭）：已置位取消时归为「用户停止」，
                    # 避免停止键被误报成「API 生成失败」。
                    self._raise_if_cancelled()
                    raise
                self._raise_if_cancelled()
                if not self._recover_api_socket(resp, stall):
                    raise socket.timeout(str(exc)) from exc
            else:
                if line:
                    return line
                # 空行 ≠ 一定是 EOF：先判取消（watcher shutdown 唤醒会走到这里，
                # 停止键秒级生效），再用底层 socket MSG_PEEK 判真 EOF。
                # wait / unknown 一律继续等待，绝不把「服务器慢」当结束（防静默截断）。
                self._raise_if_cancelled()
                if self._api_is_eof(resp):
                    return b""
            if time.time() > deadline:
                raise socket.timeout("api read stalled (no data)")

    def _api_read_interruptible(self, resp, chunk_size: int = 8192) -> bytes:
        """可中断的分块读取：块间检查取消事件，消除一次性 read() 不可中断窗口。

        2026-09-15 修复同 _api_readline_interruptible：
        1) 补捕「socket 读超时」族 OSError（"cannot read from timed out object"），
           清标志后继续重读，避免一次读超时把连接判死（旧行为：流式失败 → 回退
           非流式也失败）；
        2) 长超时 + watcher shutdown 替代短超时轮询，避免 io.BufferedReader 读超时
           reset 缓冲丢弃已读分片；空块一律先判取消、再用 MSG_PEEK 判真 EOF。
        """
        self._arm_api_cancel_watcher(resp)
        stall = _api_stall_limit()
        chunks: list[bytes] = []
        deadline = time.time() + stall
        while True:
            self._raise_if_cancelled()
            # 同 _api_readline_interruptible：select 等可读后再读，取消检查秒级生效
            if self._api_wait_readable(resp, _api_cancel_poll()) is False:
                if time.time() > deadline:
                    raise socket.timeout("api read stalled (no data)")
                continue
            try:
                chunk = resp.read(chunk_size)
            except (socket.timeout, TimeoutError):
                self._raise_if_cancelled()
                if not self._recover_api_socket(resp, stall):
                    raise
            except OSError as exc:
                if not self._is_timeout_oserror(exc):
                    # 取消 watcher 的 shutdown 会打断阻塞读，可能抛出非超时族
                    # OSError（连接被本地关闭）：已置位取消时归为「用户停止」，
                    # 避免停止键被误报成「API 生成失败」。
                    self._raise_if_cancelled()
                    raise
                self._raise_if_cancelled()
                if not self._recover_api_socket(resp, stall):
                    raise socket.timeout(str(exc)) from exc
            else:
                if chunk:
                    deadline = time.time() + stall
                    chunks.append(chunk)
                else:
                    # 空块 ≠ 一定是 EOF：先判取消，再用底层 socket MSG_PEEK 判真 EOF。
                    # 绝不绕过缓冲层直读底层 socket —— 对 chunked 响应那会读到
                    # chunk 长度行污染正文（旧实现此处按 data 直读 raw，属错误路径）。
                    self._raise_if_cancelled()
                    if self._api_is_eof(resp):
                        break
            if time.time() > deadline:
                raise socket.timeout("api read stalled (no data)")
        return b"".join(chunks)

    # ------------------------------------------------------------------
    # 后端选择：本地模型 / 远程 API（GUI 开关驱动）
    # ------------------------------------------------------------------
    def _read_saved_backend_choice(self) -> str:
        """读取 GUI 持久化的后端选择；文件缺失/异常一律按 local。"""
        try:
            f = getattr(config, "BACKEND_CHOICE_FILE", None)
            if f is None:
                return "local"
            fp = Path(f)
            if not fp.exists():
                return "local"
            data = json.loads(fp.read_text(encoding="utf-8") or "{}")
            choice = str((data or {}).get("backend", "")).lower()
            return choice if choice in ("api", "local") else "local"
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取后端选择失败（按本地模型处理）: %s", exc)
            return "local"

    def _restore_backend_choice(self) -> None:
        """启动时应用持久化选择（构造参数显式指定 backend 时不覆盖）。
        2026-11-03 修复：choice=local 时显式落回本地后端，避免
        llm_providers.json backend.name="api" 把 config.LLM_BACKEND 默认为 api，
        导致「文件写 local 但运行期仍走 API」的双配置冲突。
        """
        self.backend_choice = self._read_saved_backend_choice()
        if self._explicit_backend:
            return
        if self.backend_choice == "api" and self.api_enabled:
            self.backend = "api"
        elif self.backend_choice == "local":
            # 持久化选择为本地时，覆盖 providers 默认值，真正落到本地后端
            self.backend = "ollama"

    def save_backend_choice(self, choice: str) -> None:
        """把后端选择写回 data/llm_backend_choice.json（失败仅告警，不阻断切换）。"""
        choice = "api" if str(choice).lower() == "api" else "local"
        self.backend_choice = choice
        try:
            f = getattr(config, "BACKEND_CHOICE_FILE", None)
            if f is None:
                return
            fp = Path(f)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(json.dumps(
                {"backend": choice, "api_model": self.api_model,
                 "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存后端选择失败（忽略）: %s", exc)

    # ------------------------------------------------------------------
    # 远程 API 后端（OpenAI 兼容协议）
    # ------------------------------------------------------------------
    def _api_key(self) -> str:
        """密钥读取顺序：环境变量 API_KEY_ENV -> 本地密钥文件 API_KEY_FILE。"""
        env = str(getattr(config, "API_KEY_ENV", "") or "")
        if env:
            v = (os.environ.get(env) or "").strip()
            if v:
                return v
        try:
            f = getattr(config, "API_KEY_FILE", None)
            if f is not None:
                fp = Path(f)
                if fp.exists():
                    return fp.read_text(encoding="utf-8").strip()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 API 密钥失败: %s", exc)
        return ""

    def has_api_key(self) -> bool:
        """是否已配置可用密钥（GUI 状态标签用）。"""
        return bool(self._api_key())

    def set_api_key(self, key: str) -> bool:
        """把密钥写入 data/llm_api_key.txt；传空串表示清空。"""
        try:
            f = getattr(config, "API_KEY_FILE", None)
            if f is None:
                return False
            fp = Path(f)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text((key or "").strip(), encoding="utf-8")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("写入 API 密钥失败: %s", exc)
            return False

    def _api_headers(self) -> dict[str, str]:
        return {
            "Content-Type": "application/json",
            "Authorization": "Bearer " + self._api_key(),
            "Accept": "application/json",
        }

    def _api_request(self, path: str, payload: Optional[dict[str, Any]] = None,
                     timeout: Optional[float] = None):
        """向 OpenAI 兼容端点发起 POST 请求，返回响应对象（流式时为流）。

        修复停止键（API 后端）：原 urlopen(timeout=300) 在 TCP 建连 / TLS 握手 /
        等待响应头阶段阻塞时无法感知 cancel_event，停止键最长需等 300s。
        改为可中断建连：预建 socket 以短超时轮询取消事件，再复用该连接完成请求。
        """
        url = self.api_base_url + path
        data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._api_headers(),
                                     method="POST")
        to = float(timeout or getattr(config, "API_TIMEOUT", 300) or 300)
        try:
            return self._api_open_interruptible(url, data, req.headers, to)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "ignore")[:300]
            except Exception:  # noqa: BLE001
                pass
            logger.warning("API 请求失败 HTTP %s: %s", exc.code, detail)
            # CHAT_API_FIX（2026-10-13）：HTTP 402 余额不足 / 401 / 403 认证失败
            # 属账户级错误，识别后抛出 ApiAccountError（清晰文案，不携带原始
            # JSON 堆栈）；上层据此停止无效重试并提示充值或切换本地后端。
            _low = (detail or "").lower()
            _balance = ("insufficient balance" in _low
                        or ("insufficient" in _low and "balance" in _low))
            if exc.code == 402 or _balance:
                raise ApiAccountError(
                    "API 余额不足（HTTP 402 Insufficient Balance）。"
                    "请前往服务商控制台充值，或切换本地后端（Ollama / llama.cpp）继续对话。"
                ) from exc
            if exc.code in (401, 403):
                raise ApiAccountError(
                    f"API 认证失败（HTTP {exc.code}）。"
                    "请检查 API Key 是否正确，或切换本地后端（Ollama / llama.cpp）继续对话。"
                ) from exc
            raise RuntimeError(f"API 返回 HTTP {exc.code}: {detail}") from exc
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                raise
            logger.warning("API 请求异常: %s", exc)
            raise RuntimeError(f"API 请求异常: {exc}") from exc

    def _api_open_interruptible(self, url: str, data: bytes,
                                headers: dict, timeout: float):
        """可中断的 API 请求：TCP 建连 / TLS 握手 / 等待响应头全程轮询取消事件。

        返回 http.client.HTTPResponse（支持 with / read / readline，兼容现有
        _api_read_interruptible / _api_readline_interruptible 读取循环；其底层
        socket 已设为 1s 短超时，取消事件置位即抛 RuntimeError("生成已由用户停止")，
        不会阻塞至 300s）。无新依赖（仅标准库）。
        """
        import http.client
        import io
        import ssl
        from urllib.parse import urlparse

        parsed = urlparse(url)
        is_https = parsed.scheme == "https"
        host = parsed.hostname
        port = parsed.port or (443 if is_https else 80)
        deadline = time.time() + max(1.0, float(timeout))
        # 阶段1：TCP 建连 —— 短超时（<=1s）轮询取消事件
        sock = None
        while True:
            self._raise_if_cancelled()
            if time.time() > deadline:
                raise socket.timeout("connect timed out")
            remain = min(1.0, max(0.05, deadline - time.time()))
            try:
                sock = socket.create_connection((host, port), timeout=remain)
                break
            except socket.timeout:
                continue
        sock.settimeout(1.0)
        # 阶段2：TLS 握手（https 时）——同样可取消
        if is_https:
            try:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host,
                                       do_handshake_on_connect=False)
                while True:
                    self._raise_if_cancelled()
                    if time.time() > deadline:
                        raise socket.timeout("tls handshake timed out")
                    try:
                        sock.do_handshake()
                        break
                    except socket.timeout:
                        continue
            except Exception:
                sock.close()
                raise
        # 阶段3：发送请求 + 等待响应头 —— 响应头等待以短超时轮询取消
        conn_cls = (http.client.HTTPSConnection if is_https
                    else http.client.HTTPConnection)
        conn = conn_cls(host, port, timeout=1.0)
        conn.sock = sock  # 复用已建 socket，connect() 检测到 sock 非空即跳过建连
        try:
            conn.putrequest("POST", parsed.path or "/")
            for k, v in (headers or {}).items():
                conn.putheader(k, v)
            # 修复：endheaders(data) 传入 bytes 时 http.client 不会自动设置
            # Content-Length，导致 API 返回 400 "EOF while parsing a value"。
            # 此处显式补充（若调用方已传则跳过，避免重复头）。
            if data is not None and not any(
                    (k or "").lower() == "content-length"
                    for k in (headers or {})):
                conn.putheader("Content-Length", str(len(data)))
            conn.endheaders(data)
            resp = None
            while True:
                self._raise_if_cancelled()
                if time.time() > deadline:
                    raise socket.timeout("response headers timed out")
                try:
                    resp = conn.getresponse()
                    break
                except socket.timeout:
                    continue
        except Exception:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        # 兼容 urllib 语义：>=400 抛 HTTPError（附可读 body）
        if 400 <= resp.status < 600:
            detail_bytes = b""
            try:
                detail_bytes = resp.read(300)
            except Exception:  # noqa: BLE001
                pass
            resp.close()
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            raise urllib.error.HTTPError(
                url, resp.status, f"HTTP {resp.status}", None,
                io.BytesIO(detail_bytes))
        return resp

    def _api_ping(self) -> bool:
        """最小可用性探测：GET /models；鉴权/网络失败返回 False 并记录原因。"""
        try:
            req = urllib.request.Request(self.api_base_url + "/models",
                                         headers=self._api_headers(), method="GET")
            with urllib.request.urlopen(req, timeout=20) as resp:
                return int(getattr(resp, "status", 200) or 200) < 400
        except Exception as exc:  # noqa: BLE001
            self._load_error = f"API 不可用: {exc}"
            logger.warning(self._load_error)
            return False

    def _load_api(self) -> bool:
        """接入远程 API 后端（校验开关/地址/密钥并探测端点）。"""
        if not self.api_enabled:
            self._load_error = "API 后端已在 config 中关闭（API_ENABLED=False）"
            return False
        if not self.api_base_url:
            self._load_error = "API_BASE_URL 未配置"
            return False
        if not self.has_api_key():
            self._load_error = "未配置 API 密钥（请在 GUI「LLM 引擎」填入并保存）"
            return False
        if not self._api_ping():
            return False
        self.api_available = True
        self._loaded = True
        self._degraded = False
        self._load_error = None
        self.backend = "api"
        logger.info("已接入远程 API 后端: %s @ %s", self.api_model, self.api_base_url)
        return True

    def switch_to_api(self) -> bool:
        """GUI 开关：切到远程 API（并持久化选择）。失败返回 False 并保留可读原因。"""
        if self.backend == "api" and self.api_available:
            self.save_backend_choice("api")
            self._on_backend_changed()
            return True
        # 释放本地模型显存，避免切到云端后本地权重仍常驻
        try:
            if self.ollama_available and self.ollama_model:
                self._ollama_stop(self.ollama_model)
        except Exception:  # noqa: BLE001
            pass
        self._llm = None
        self.ollama_available = False
        self._loaded = False
        self.api_available = False
        ok = self._load_api()
        if ok:
            self.save_backend_choice("api")
            self._on_backend_changed()
        return ok

    def switch_to_local(self, model: Optional[str] = None) -> bool:
        """GUI 开关：切回本地模型（Ollama 优先，失败降级 llama.cpp）。"""
        self.api_available = False
        self._loaded = False
        self.backend_choice = "local"
        if model and model != self.ollama_model:
            return self.switch_ollama_model(model)
        self.backend = "ollama"
        ok = self._load_ollama()
        if not ok:
            logger.warning("切回本地模型失败，降级 llama.cpp: %s", self._load_error)
            self._degraded = True
            self.backend = "llamacpp"
            ok = self._load_llamacpp()
        if ok:
            self.save_backend_choice("local")
            self._on_backend_changed()
        return ok

    def _on_backend_changed(self) -> None:
        """改造1：后端切换成功后的钩子（默认空实现，可被 GUI/外部注入覆盖）。"""
        pass

    # ------------------------------------------------------------------
    # Ollama HTTP 客户端
    # ------------------------------------------------------------------
    def _ollama_request(
        self,
        path: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """向 Ollama 发起 HTTP 请求；失败返回 None。"""
        url = self.ollama_base_url + path
        data = None
        headers = {"Content-Type": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout or getattr(config, "OLLAMA_TIMEOUT", 300)) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ollama 请求失败 %s: %s", path, exc)
            return None

    def _ollama_list_models(self) -> list[str]:
        """返回 Ollama 已安装模型名列表。"""
        resp = self._ollama_request("/api/tags", timeout=10)
        if not resp:
            return []
        return [m.get("name", "") for m in resp.get("models", []) if m.get("name")]

    def _ollama_ping(self) -> bool:
        """检测 Ollama 服务是否可用。

        CONNECT_TIMEOUT_FIX-20261019：失败时记录具体原因（WinError 10061 拒绝
        连接 / 10054 连接被重置），供 GUI「一直连接/连接不上」场景快速定位。
        """
        try:
            if self._ollama_request("/api/tags", timeout=10) is not None:
                return True
            logger.warning("Ollama 服务探测返回空响应（%s）", self.ollama_base_url)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ollama 服务不可达（%s）: %s", self.ollama_base_url, exc)
            return False

    def _pick_ollama_model(self) -> Optional[str]:
        """从可用模型中选择第一个存在的（主模型优先，随后备用）。"""
        installed = self._ollama_list_models()
        if not installed:
            return None
        candidates = [self.ollama_model] + self.ollama_fallbacks
        for cand in candidates:
            # 兼容 "gemma4:31b" 与 "gemma4:31b:latest"
            if cand in installed:
                return cand
            if cand + ":latest" in installed:
                return cand + ":latest"
            # 前缀匹配（如模型名带 tag 变体）
            base = cand.split(":")[0]
            for name in installed:
                if name.split(":")[0] == base:
                    return name
        return None

    def available_models(self) -> list[str]:
        """合并返回可手动加载的候选模型（Ollama 已安装 + config 候选，保序去重）。"""
        installed: list[str] = []
        try:
            installed = self._ollama_list_models()
        except Exception as exc:  # noqa: BLE001
            logger.warning("获取 Ollama 模型列表失败: %s", exc)
        merged: list[str] = []
        for name in installed + list(getattr(config, "OLLAMA_MODEL_CANDIDATES", [])):
            if name and name not in merged:
                merged.append(name)
        return merged

    def _effective_num_ctx(self) -> int:
        """按后端决定上下文窗口：API 用云端窗口；31B 系本地模型需压低，
        否则与 19GB 权重叠加会 OOM。"""
        if self.backend == "api":
            return int(getattr(config, "API_NUM_CTX", 131072) or 131072)
        model = (self.ollama_model or "").lower()
        if "31b" in model:
            # P0-2（2026-09-19）：上限由 config 常量控制（默认与 N_CTX 对齐 12288）。
            # 关闭 OLLAMA_31B_CTX_CAP_ENABLED 即回退旧的硬编码 8192。
            cap = 8192
            if bool(getattr(config, "OLLAMA_31B_CTX_CAP_ENABLED", True)):
                try:
                    cap = int(getattr(config, "OLLAMA_31B_NUM_CTX_CAP", 12288) or 12288)
                except Exception:  # noqa: BLE001
                    cap = 12288
            return min(self._num_ctx_base, cap)
        return self._num_ctx_base

    def _count_prompt_chars(self, messages: Any) -> int:
        """统计待下发 messages 的原始字符数（P0-2 预算分配用，零外部依赖）。

        P0-1（2026-09-21）：本方法保留原语义（原始字符数，含每条 +8 的旧式开销），
        仅用于日志/统计与 legacy 回滚口径；token 预算折算改由
        _estimate_prompt_tokens() 负责（CJK 感知 + 真实值校准）。
        """
        total = 0
        try:
            for m in (messages or []):
                if isinstance(m, dict):
                    total += len(str(m.get("content") or "")) + 8
                else:
                    total += len(str(m)) + 8
        except Exception:  # noqa: BLE001
            return 0
        return total

    @staticmethod
    def _cjk_char_count(text: str) -> int:
        """统计文本中的 CJK（中日韩）字符数（P0-1 估算加权用）。

        覆盖：CJK 统一表意文字及扩展 A/B+、兼容表意、CJK 标点、全角字符、
        日文假名、韩文音节。纯码点区间判断，无需正则依赖。
        """
        n = 0
        for ch in text:
            o = ord(ch)
            if (0x3000 <= o <= 0x303F        # CJK 标点
                    or 0x3040 <= o <= 0x30FF  # 日文假名
                    or 0x3400 <= o <= 0x4DBF  # CJK 扩展 A
                    or 0x4E00 <= o <= 0x9FFF  # CJK 统一表意文字
                    or 0xAC00 <= o <= 0xD7AF  # 韩文音节
                    or 0xF900 <= o <= 0xFAFF  # CJK 兼容表意
                    or 0xFF00 <= o <= 0xFFEF  # 全角字符
                    or 0x20000 <= o <= 0x2FA1F):  # CJK 扩展 B 及以上
                n += 1
        return n

    def _prompt_weighted_units(self, messages: Any) -> float:
        """CJK 感知的 prompt 规模估算（单位≈token，P0-1 新口径基础量）。

        规则：CJK 字符按 OLLAMA_PROMPT_CJK_TOKEN_RATIO（默认 1.0 token/字）计权；
        非 CJK 字符按 OLLAMA_PROMPT_ASCII_CHARS_PER_TOKEN（默认 4 字符/token）折算；
        每条 message 追加 OLLAMA_PROMPT_MSG_OVERHEAD_TOKENS 固定开销。
        说明：返回的是"未校准"的本地估算量，实际下发预算另经受校准的
        _estimate_prompt_tokens() 处理。
        """
        try:
            cjk_ratio = float(getattr(config, "OLLAMA_PROMPT_CJK_TOKEN_RATIO", 1.0) or 1.0)
        except Exception:  # noqa: BLE001
            cjk_ratio = 1.0
        try:
            ascii_per_tok = float(
                getattr(config, "OLLAMA_PROMPT_ASCII_CHARS_PER_TOKEN", 4.0) or 4.0)
        except Exception:  # noqa: BLE001
            ascii_per_tok = 4.0
        if ascii_per_tok <= 0:
            ascii_per_tok = 4.0
        try:
            overhead = float(getattr(config, "OLLAMA_PROMPT_MSG_OVERHEAD_TOKENS", 4) or 0)
        except Exception:  # noqa: BLE001
            overhead = 4.0
        if overhead < 0:
            overhead = 0.0
        total = 0.0
        try:
            for m in (messages or []):
                text = str(m.get("content") or "") if isinstance(m, dict) else str(m)
                cjk = self._cjk_char_count(text)
                ascii_n = max(0, len(text) - cjk)
                total += cjk * cjk_ratio + ascii_n / ascii_per_tok + overhead
        except Exception:  # noqa: BLE001
            return 0.0
        return total

    def _estimate_prompt_tokens(self, messages: Any) -> int:
        """估算本次 prompt 的实际 token 规模（P0-1 统一口径）。

        - "cjk" 模式：本地 CJK 感知估算；若已有真实 prompt_eval_count 校准样本，
          再乘校准系数（限幅）后返回。
        - "legacy" 模式：完全复刻旧口径 int(字符数 / 2.2) + 8（一键回滚用）。
        返回值供 _budgeted_num_predict 直接参与 num_ctx 预算计算。
        """
        mode = str(getattr(config, "OLLAMA_PROMPT_ESTIMATE_MODE", "cjk") or "cjk").lower()
        if mode == "legacy":
            try:
                divisor = float(getattr(config, "OLLAMA_PROMPT_LEGACY_DIVISOR", 2.2) or 2.2)
            except Exception:  # noqa: BLE001
                divisor = 2.2
            if divisor <= 0:
                divisor = 2.2
            return int(max(0, self._count_prompt_chars(messages)) / divisor) + 8
        units = self._prompt_weighted_units(messages)
        ratio = 0.0
        if bool(getattr(config, "OLLAMA_PROMPT_CALIB_ENABLED", True)):
            try:
                ratio = float(self._prompt_calib_ratio or 0.0)
            except Exception:  # noqa: BLE001
                ratio = 0.0
        if ratio > 0:
            try:
                lo = float(getattr(config, "OLLAMA_PROMPT_CALIB_RATIO_MIN", 0.35) or 0.35)
                hi = float(getattr(config, "OLLAMA_PROMPT_CALIB_RATIO_MAX", 3.0) or 3.0)
            except Exception:  # noqa: BLE001
                lo, hi = 0.35, 3.0
            if hi < lo:
                lo, hi = hi, lo
            ratio = min(max(ratio, lo), hi)
            return int(max(0.0, units * ratio)) + 8
        return int(max(0.0, units)) + 8

    def _update_prompt_calibration(self, units: float, real_tokens: Any) -> None:
        """用最近一次真实 prompt_eval_count 校准本地估算系数（P0-1）。

        仅在真实样本有效（>0）、本地量有效（>0）、且未处于 prompt 截断状态时更新；
        系数采用 EMA（历史 0.5 + 新样本 0.5）平滑，并对离群样本直接丢弃，
        避免单次异常把估算带飞。关闭 OLLAMA_PROMPT_CALIB_ENABLED 后本方法不写入。
        """
        if not bool(getattr(config, "OLLAMA_PROMPT_CALIB_ENABLED", True)):
            return
        try:
            real = int(real_tokens or 0)
            u = float(units or 0.0)
        except Exception:  # noqa: BLE001
            return
        if real <= 0 or u <= 0:
            return
        try:
            lo = float(getattr(config, "OLLAMA_PROMPT_CALIB_RATIO_MIN", 0.35) or 0.35)
            hi = float(getattr(config, "OLLAMA_PROMPT_CALIB_RATIO_MAX", 3.0) or 3.0)
        except Exception:  # noqa: BLE001
            lo, hi = 0.35, 3.0
        if hi < lo:
            lo, hi = hi, lo
        ratio = real / u
        # 离群样本（明显超出限幅区间）直接丢弃，不参与校准
        if ratio < lo * 0.5 or ratio > hi * 1.5:
            return
        prev = 0.0
        try:
            prev = float(self._prompt_calib_ratio or 0.0)
        except Exception:  # noqa: BLE001
            prev = 0.0
        self._prompt_calib_ratio = ratio if prev <= 0 else (prev * 0.5 + ratio * 0.5)
        self._prompt_calib_units = u
        self._prompt_calib_tokens = real
        self._prompt_calib_samples = int(self._prompt_calib_samples or 0) + 1

    def _budgeted_num_predict(self, max_tokens: Any, prompt_tokens: int) -> int:
        """P0-2（2026-09-19）：在 num_ctx 预算内自适应下调 num_predict。

        背景：31B 系本地模型 num_ctx 被压到 8192，而单轮 max_tokens 默认 4096，
        二者相加超窗时 Ollama 会静默截断 prompt 头部，表现为"忘了刚聊的"。
        规则：prompt 估算 + 预留 + num_predict <= num_ctx，超出则下调 num_predict
        （下限 OLLAMA_MIN_PREDICT_TOKENS = 1024，超窗仍可继续降级），保证历史不被截断。
        兼容：开关 OLLAMA_CTX_BUDGET_GUARD_ENABLED=False 或 API 后端时原样下发。
        P0-1（2026-09-21）：第二个入参语义由"原始字符数"改为"已折算的 prompt token
        估算值"（由 _estimate_prompt_tokens 计算，CJK 感知 + 真实值校准），
        内部不再做 /2.2 折算，消除原口径 7~8 倍虚高。
        """
        try:
            n = int(max_tokens or 0)
        except Exception:  # noqa: BLE001
            n = 0
        if n <= 0:
            return n
        if not bool(getattr(config, "OLLAMA_CTX_BUDGET_GUARD_ENABLED", True)):
            return n
        if self.backend == "api":
            return n
        try:
            ctx = int(self._effective_num_ctx())
        except Exception:  # noqa: BLE001
            # 2026-09-22 缺陷②修复：不再因 ctx 解析失败而静默放弃预算压缩，
            # 回退 config.OLLAMA_NUM_CTX 并留痕（如实降级）。
            # [CTX-STAGE1 2026-09-29] 兜底默认值 8192 -> 12288，与 config.OLLAMA_NUM_CTX 口径同步；
            # 仅在 _effective_num_ctx() 抛异常时才会走到本行，正常路径仍以 config 动态值为准。
            try:
                ctx = int(getattr(config, "OLLAMA_NUM_CTX", 12288) or 12288)
            except Exception:  # noqa: BLE001
                return n
            logger.warning("上下文预算守卫：_effective_num_ctx() 解析失败，"
                           "回退 OLLAMA_NUM_CTX=%d", ctx)
        reserve = int(getattr(config, "OLLAMA_CTX_RESERVE_TOKENS", 512) or 512)
        floor = int(getattr(config, "OLLAMA_MIN_PREDICT_TOKENS", 1024) or 1024)
        try:
            prompt_tokens = int(max(0, prompt_tokens))  # P0-1：已是 token 估算，不再折算
        except Exception:  # noqa: BLE001
            prompt_tokens = 0
        allowed = ctx - reserve - prompt_tokens
        if allowed >= n:
            return n
        if allowed < floor:
            logger.warning("上下文预算紧张：num_ctx=%d prompt≈%d tokens，num_predict 压至下限 %d",
                           ctx, prompt_tokens, floor)
            return max(1, min(n, floor))
        logger.info("上下文预算守卫生效：num_predict %d -> %d（num_ctx=%d prompt≈%d tokens）",
                    n, allowed, ctx, prompt_tokens)
        return int(allowed)

    # ------------------------------------------------------------------
    # [P0-2026-10-19] 思考型模型（gemma4-31b）num_predict 提额
    # ------------------------------------------------------------------
    def _is_thinking_model(self) -> bool:
        """判断当前 Ollama 模型是否思考型（gemma4:31b / batiai/gemma4-31b:iq4）。

        think=true 时模型把思考写入 thinking 字段，正文（content）在思考结束后
        才出现；思考可达数千 token（实测 1-4 tok/s）。think=false 实测可直出正文
        （2026-10-19 探针：0.31s 首块、16.8s 完成），但部分模板/旧版 Ollama
        对 think 参数不生效仍只回 thinking——两类场景都需按思考型预算对待。

        [FIX_V8_20261021] OLLAMA_31B_THINK_OFF 默认 True：本地 31B 关闭思考链后
        正文直出、无需 8192 提额（34 tok/s 下 8192 tokens 需等待约 4 分钟，即
        "基本卡死"感），此处对 31B 且关闭思考时返回 False，回归普通预算上限；
        非 31B / 用户显式保留思考时行为与改造前一致。
        """
        if (bool(getattr(config, "OLLAMA_31B_THINK_OFF", True))
                and "31b" in str(self.ollama_model or "").lower()):
            return False
        if bool(getattr(config, "OLLAMA_THINK", False)):
            return True
        return "31b" in str(self.ollama_model or "").lower()

    def _ollama_num_predict(self, messages: list[dict[str, str]], max_tokens: Any) -> int:
        """思考型模型的 num_predict 预算：在普通预算守卫基础上提额。

        普通链路 _budgeted_num_predict 按 num_ctx - reserve - prompt 自适应
        压缩；思考型模型思考可达数千 token，压缩后思考未结束即被截断
        （done_reason=length、content 恒空、端到端 0 chunk）。这里对思考型
        模型把 num_predict 提升到窗口余量（上限 OLLAMA_THINK_NUM_PREDICT，
        仍不突破 num_ctx 与历史保护语义）；非思考模型行为与改造前完全一致。
        """
        n = self._budgeted_num_predict(max_tokens, self._estimate_prompt_tokens(messages))
        if n <= 0 or not self._is_thinking_model():
            return n
        try:
            ctx = int(self._effective_num_ctx())
            reserve = int(getattr(config, "OLLAMA_CTX_RESERVE_TOKENS", 512) or 512)
            prompt_tokens = int(max(0, self._estimate_prompt_tokens(messages)))
        except Exception:  # noqa: BLE001
            return n
        allowed = ctx - reserve - prompt_tokens
        ceil = int(getattr(config, "OLLAMA_THINK_NUM_PREDICT", 8192) or 8192)
        boosted = max(n, min(allowed, ceil))
        if boosted != n:
            logger.info("思考模型 num_predict 提额: %d -> %d（model=%s）",
                        n, boosted, self.ollama_model)
        return boosted

    # ------------------------------------------------------------------
    # 2026-09-22 缺陷②修复（记忆链路）：下发前主动裁剪 prompt，杜绝后端静默截断
    # ------------------------------------------------------------------
    def _ctx_guard_reserve(self) -> int:
        """上下文预算预留（复用既有配置，不新增配置面）。"""
        try:
            return int(getattr(config, "OLLAMA_CTX_RESERVE_TOKENS", 512) or 512)
        except Exception:  # noqa: BLE001
            return 512

    # ==================================================================
    # [CTX-STAGE2 2026-09-29] 上下文窗口·配额与摘要层
    # 五段配额：system_prompt / tool_descriptions / skills / history / current_turn
    #   各段独立分配预算、互不抢占；历史裁剪前先压成带轮次标记的摘要。
    # 全部阈值经 getattr(config, ...) 动态读取；开关默认关闭时本组方法不参与链路。
    # ==================================================================
    def _ctx_quota_weights(self) -> dict:
        """返回五段配额权重：优先 config 覆盖（dict），否则内置档位表。"""
        override = getattr(config, "CONTEXT_WINDOW_QUOTA_PROFILE_WEIGHTS", None)
        if isinstance(override, dict) and override:
            weights = {k: float(override.get(k, 0.0) or 0.0)
                       for k in _CONTEXT_WINDOW_QUOTA_SEGMENTS}
            if sum(weights.values()) > 0:
                return weights
            logger.warning("[CTX-STAGE2] 配额权重覆盖非法（全为 0），改用内置档位表")
        profile = str(getattr(config, "CONTEXT_WINDOW_QUOTA_PROFILE", "balanced")
                      or "balanced").strip().lower()
        table = _CONTEXT_WINDOW_QUOTA_PROFILES.get(profile)
        if table is None:
            logger.warning("[CTX-STAGE2] 未知配额档位 %r，回退 balanced", profile)
            table = _CONTEXT_WINDOW_QUOTA_PROFILES["balanced"]
        return dict(table)

    @staticmethod
    def _ctx_split_system_segments(text: str) -> dict:
        """把单条 system 提示按结构标记切成 system/tools/skills/tail 四块。

        标记缺失时对应内容整体归入 system_prompt 段（优雅降级：不猜内容、不丢内容）。
        返回顺序即拼装顺序：system_prompt + tool_descriptions + skills + tail。
        """
        seg = {"system_prompt": text or "", "tool_descriptions": "",
               "skills": "", "tail": ""}
        if not text:
            return seg
        t_start, t_marker = -1, ""
        for mk in _CONTEXT_WINDOW_TOOL_SECTION_MARKERS:
            pos = text.find(mk)
            if pos >= 0 and (t_start < 0 or pos < t_start):
                t_start, t_marker = pos, mk
        if t_start < 0:
            return seg
        pos_end = text.find(_CONTEXT_WINDOW_TOOL_SECTION_END, t_start + len(t_marker))
        tools_block = text[t_start:pos_end] if pos_end > 0 else text[t_start:]
        rest = text[pos_end:] if pos_end > 0 else ""
        s_start = -1
        for mk in _CONTEXT_WINDOW_SKILL_SECTION_MARKERS:
            pos = rest.find(mk)
            if pos >= 0 and (s_start < 0 or pos < s_start):
                s_start = pos
        skills_block, tail = "", rest
        if s_start >= 0:
            s_end = -1
            for mk in _CONTEXT_WINDOW_TAIL_SECTION_MARKERS:
                pos = rest.find(mk, s_start)
                if pos > s_start and (s_end < 0 or pos < s_end):
                    s_end = pos
            if s_end > 0:
                skills_block, tail = rest[s_start:s_end], rest[s_end:]
            else:
                skills_block, tail = rest[s_start:], ""
        return {"system_prompt": text[:t_start], "tool_descriptions": tools_block,
                "skills": skills_block, "tail": tail}

    def _ctx_est_tokens(self, text: str) -> int:
        """段内文本 token 估算（优先复用自愈管理器口径，保证与压缩器一致）。"""
        txt = text or ""
        if not txt:
            return 0
        healer = getattr(self, "healer", None) or _get_context_healer()
        if healer is not None:
            try:
                return int(healer.estimate_tokens(txt))
            except Exception:  # noqa: BLE001
                pass
        cjk = self._cjk_char_count(txt)
        return int(cjk + (len(txt) - cjk + 3) // 4)

    def _ctx_trim_text_to_tokens(self, text: str, keep_tokens: int,
                                 marker: str) -> str:
        """段内文本按自身配额做"中段省略"（保留头部 + 尾部，不整段丢弃）。"""
        txt = text or ""
        if not txt or keep_tokens <= 0:
            return ""
        try:
            head_ratio = float(getattr(config, "CONTEXT_WINDOW_QUOTA_ELLIPSIS_HEAD_RATIO", 0.7) or 0.7)
        except Exception:  # noqa: BLE001
            head_ratio = 0.7
        head_ratio = min(max(head_ratio, 0.1), 0.95)
        try:
            min_chars = int(getattr(config, "CONTEXT_WINDOW_QUOTA_ELLIPSIS_MIN_CHARS", 400) or 0)
        except Exception:  # noqa: BLE001
            min_chars = 400
        if self._ctx_est_tokens(txt) <= keep_tokens or len(txt) <= max(0, min_chars):
            return txt

        def _cut(n_chars: int) -> str:
            n = max(0, min(int(n_chars), len(txt)))
            if n <= 0:
                return ""
            head_n = int(n * head_ratio)
            tail_n = n - head_n
            return txt[:head_n] + marker + (txt[len(txt) - tail_n:] if tail_n > 0 else "")

        lo, hi, best = 0, len(txt), ""
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = _cut(mid)
            if self._ctx_est_tokens(cand) <= keep_tokens:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    @staticmethod
    def _ctx_round_marks(history: list) -> list:
        """给历史逐条标轮次号（以 user 消息计轮；首个 user 之前记第 1 轮）。"""
        marks, c = [], 0
        for m in history:
            if str((m or {}).get("role")) == "user":
                c += 1
            marks.append(max(1, c))
        return marks

    @staticmethod
    def _ctx_retain_start(history: list, retain_rounds: int) -> int:
        """返回"最近 retain_rounds 轮原文保留区"的起始下标（0 表示全量保留）。"""
        if retain_rounds <= 0 or not history:
            return 0
        cnt, idx = 0, 0
        for i in range(len(history) - 1, -1, -1):
            if str((history[i] or {}).get("role")) == "user":
                cnt += 1
                if cnt >= retain_rounds:
                    idx = i
                    break
        return idx

    def _ctx_local_summary(self, dropped: list) -> str:
        """确定性本地摘要兜底（零模型调用，口径与 self_healing.summarize_dropped 一致）。"""
        try:
            cap = int(getattr(config, "HEAL_COMPRESS_SUMMARY_CHARS", 500) or 500)
        except Exception:  # noqa: BLE001
            cap = 500
        lines, used = [], 0
        for msg in dropped:
            text = " ".join(str((msg or {}).get("content") or "").split())
            if not text:
                continue
            role = "用户" if str((msg or {}).get("role")) == "user" else "助手"
            piece = f"{role}: {text[:120]}"
            if used + len(piece) > cap:
                lines.append(f"…（更早的 {len(dropped) - len(lines)} 条已省略）")
                break
            lines.append(piece)
            used += len(piece)
        return "\n".join(lines)

    def _ctx_build_cut_summary(self, pre: list, pre_marks: list,
                               post: list, post_marks: list) -> dict:
        """构造"裁剪即摘要"消息（带轮次标记 #compressed round=a-b）。

        pre  ：早于"最近 R 轮"的被裁消息 → 经 self_healing.compress_history 压成摘要；
        post ：仍在最近 R 轮内却因预算被丢弃的消息 → 如实标注（不伪装成已摘要）。
        """
        use_compress = bool(getattr(config, "CONTEXT_WINDOW_COMPRESS_ON_CUT", True))
        summary_text, kept_verbatim = "", 0
        if pre and use_compress:
            healer = getattr(self, "healer", None) or _get_context_healer()
            if healer is not None:
                try:
                    compressed = healer.compress_history(list(pre))
                    if isinstance(compressed, list):
                        if compressed and str(compressed[0].get("role")) == "system":
                            summary_text = str(compressed[0].get("content") or "")
                            kept_verbatim = max(0, len(compressed) - 1)
                        else:
                            kept_verbatim = len(compressed)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[CTX-STAGE2] compress_history 调用失败，回退本地摘要: %s", exc)
            if not summary_text:
                summary_text = self._ctx_local_summary(pre)
        a = pre_marks[0] if pre_marks else (post_marks[0] if post_marks else 1)
        b = pre_marks[-1] if pre_marks else (post_marks[-1] if post_marks else a)
        tag = f"round={a}" if a == b else f"round={a}-{b}"
        if summary_text:
            parts = [f"#compressed {tag} 【上下文压缩摘要·系统自动，非用户新指令，仅供参考】"]
        else:
            parts = [f"#ctx_cut {tag} 【上下文裁剪通知·系统自动，非用户新指令】"]
        if summary_text:
            parts.append(summary_text)
        if pre:
            if use_compress:
                if kept_verbatim:
                    parts.append(f"（压缩器保留了其中 {kept_verbatim} 条原文未入摘要，已按预算省略）")
            else:
                parts.append(f"（裁剪即摘要开关关闭：{len(pre)} 条较早消息已丢弃，未生成摘要）")
        if post:
            pa = post_marks[0] if post_marks else 1
            pb = post_marks[-1] if post_marks else pa
            ptag = f"round={pa}" if pa == pb else f"round={pa}-{pb}"
            parts.append(f"（另有 {len(post)} 条较近消息因预算不足被丢弃，位于 {ptag}，"
                         "可能含工具结果；如需追溯请调用记忆检索工具）")
        return {"role": "system", "content": "\n".join(parts)}

    def _ctx_quota_final_fallback(self, msgs: list, budget: int,
                                  tag: str = "") -> list:
        """配额裁剪后仍超预算时的兜底：对最长的非 system 消息做中段省略（不整条丢弃）。"""
        out = list(msgs)
        try:
            head_ratio = float(getattr(config, "CONTEXT_WINDOW_QUOTA_ELLIPSIS_HEAD_RATIO", 0.7) or 0.7)
        except Exception:  # noqa: BLE001
            head_ratio = 0.7
        head_ratio = min(max(head_ratio, 0.1), 0.95)
        try:
            min_chars = int(getattr(config, "CONTEXT_WINDOW_QUOTA_ELLIPSIS_MIN_CHARS", 400) or 0)
        except Exception:  # noqa: BLE001
            min_chars = 400
        min_chars = max(0, min_chars)
        floor = max(80, min_chars)
        for _ in range(6):
            est = self._estimate_prompt_tokens(out)
            if est <= budget:
                break
            over = est - budget
            ci, cl = -1, 0
            for i, m in enumerate(out):
                if i == 0 and str(m.get("role")) == "system":
                    continue  # 首条 system 是身份/规则载体，兜底不压缩
                length = len(str(m.get("content") or ""))
                if length > cl:
                    ci, cl = i, length
            if ci < 0 or cl <= floor:
                if floor > 120:  # 全部已到省字下限仍超预算：放宽一档再试一轮
                    floor = max(120, floor // 2)
                    continue
                break
            keep_n = max(floor, cl - int(over * 2.2) - 200)
            txt = str(out[ci].get("content") or "")
            hh = int(keep_n * head_ratio)
            tt = keep_n - hh
            out[ci] = dict(out[ci])
            out[ci]["content"] = (txt[:hh]
                                  + "\n…[该条历史/工具结果因上下文配额已被省略中部]…\n"
                                  + (txt[-tt:] if tt > 0 else ""))
            logger.warning("[CTX-STAGE2] 配额兜底：单条消息过长，已中段省略（%d 字 → %d 字，%s）",
                           cl, keep_n, tag or "-")
        if self._estimate_prompt_tokens(out) > budget:
            logger.warning("[CTX-STAGE2] 配额兜底后仍超预算（%s）：est=%d > budget=%d，"
                           "已按最小保留粒度截断（如实留痕，不静默）",
                           tag or "-", self._estimate_prompt_tokens(out), budget)
        return out

    def _ctx_trim_system_segments(self, system: dict, quota: dict, scale: float,
                                  cjk_ratio: float, sys_cap_chars: int):
        """按配额裁剪系统提示的三段（system_prompt / tool_descriptions / skills）。

        返回 (new_system, seg, sp_txt, tools_txt, skills_txt, tail_txt, tail_tokens, surplus)；
        surplus 为三段未用满的配额之和（由调用方回流给历史段）。system 为 None 时全空返回。
        """
        if system is None:
            return None, None, "", "", "", "", 0, 0
        scale = max(0.1, min(float(scale), 1.0))
        q = {k: max(1, int(quota.get(k, 0) * scale))
             for k in ("system_prompt", "tool_descriptions", "skills")}
        # 极端压力下的段级下限：按比例收紧时不把某一段压到空（工具/技能段被清空会导致
        # 调用能力直接失效），下限仍受外层预算复测约束。
        try:
            floor_chars = max(0, int(getattr(config, "CONTEXT_WINDOW_QUOTA_ELLIPSIS_MIN_CHARS", 400) or 0))
        except Exception:  # noqa: BLE001
            floor_chars = 400
        floor_tokens = self._ctx_est_tokens("字" * floor_chars) if floor_chars > 0 else 0
        for _k in q:
            q[_k] = max(q[_k], floor_tokens)
        seg = self._ctx_split_system_segments(str(system.get("content") or ""))
        tail_txt = seg.get("tail") or ""
        tail_tokens = self._ctx_est_tokens(tail_txt)
        sp_tokens = max(0, q["system_prompt"] - tail_tokens)
        if sys_cap_chars > 0:
            sp_tokens = min(sp_tokens, max(1, int(sys_cap_chars * cjk_ratio)))
        sp_txt = self._ctx_trim_text_to_tokens(
            seg.get("system_prompt") or "", sp_tokens,
            "\n…[系统提示因上下文配额已被省略中部]…\n")
        tools_txt = self._ctx_trim_text_to_tokens(
            seg.get("tool_descriptions") or "", q["tool_descriptions"],
            "\n…[工具描述因上下文配额已被省略中部]…\n")
        skills_txt = self._ctx_trim_text_to_tokens(
            seg.get("skills") or "", q["skills"],
            "\n…[技能上下文因上下文配额已被省略中部]…\n")
        new_system = dict(system)
        new_system["content"] = sp_txt + tools_txt + skills_txt + tail_txt
        surplus = max(0, q["system_prompt"] - (self._ctx_est_tokens(sp_txt) + tail_tokens)) \
            + max(0, q["tool_descriptions"] - self._ctx_est_tokens(tools_txt)) \
            + max(0, q["skills"] - self._ctx_est_tokens(skills_txt))
        return new_system, seg, sp_txt, tools_txt, skills_txt, tail_txt, tail_tokens, surplus

    def _ctx_keep_from(self, history: list, hist_budget: float, min_keep: int) -> int:
        """历史段裁剪：从最旧开始丢，按预算保留尾部，且不低于 min_keep 条。"""
        if not history:
            return 0
        used, keep_from = 0.0, len(history)
        for i in range(len(history) - 1, -1, -1):
            cost = self._ctx_est_tokens(str((history[i] or {}).get("content") or "")) + 4
            if (len(history) - i) > min_keep and (used + cost) > hist_budget:
                break
            used += cost
            keep_from = i
        return keep_from

    def _fit_messages_to_ctx_quota(self, msgs: list, budget: int, ctx: int,
                                   tag: str = "") -> list:
        """五段配额 + 裁剪即摘要（仅在 CONTEXT_WINDOW_QUOTA_ENABLED=True 时被调用）。"""
        weights = self._ctx_quota_weights()
        try:
            min_keep = max(0, int(getattr(config, "CONTEXT_WINDOW_QUOTA_HISTORY_MIN_KEEP", 4) or 0))
        except Exception:  # noqa: BLE001
            min_keep = 4
        try:
            retain_rounds = int(getattr(config, "CONTEXT_WINDOW_COMPRESS_RETAIN_ROUNDS", 2) or 0)
        except Exception:  # noqa: BLE001
            retain_rounds = 2
        try:
            sys_cap_chars = int(getattr(config, "CONTEXT_WINDOW_QUOTA_SYSTEM_PROMPT_CHARS", 12000) or 0)
        except Exception:  # noqa: BLE001
            sys_cap_chars = 12000
        try:
            cjk_ratio = float(getattr(config, "OLLAMA_PROMPT_CJK_TOKEN_RATIO", 1.0) or 1.0)
        except Exception:  # noqa: BLE001
            cjk_ratio = 1.0

        out = list(msgs)
        system = out[0] if out and str(out[0].get("role")) == "system" else None
        body = list(out[1:]) if system is not None else list(out)
        if not body:
            return out
        current_turn = body[-1]
        history = body[:-1]
        quota = {k: max(0, int(weights.get(k, 0.0) * budget))
                 for k in _CONTEXT_WINDOW_QUOTA_SEGMENTS}

        # ---- 迭代收紧（最多 6 轮，有效预算单调不增）：先按配额切段，再用最终口径复测；
        #      不足则先收紧历史段，历史已到 min_keep 下限后再按比例收紧系统侧三段 ----
        hist_budget = float(quota["history"])
        hist_cap = None
        sys_scale = 1.0
        new_system, seg = system, None
        sp_txt, tools_txt, skills_txt, tail_txt = "", "", "", ""
        tail_tokens, surplus = 0, 0
        keep_from, dropped, summary_msg = 0, [], None
        assembled = out
        for _round in range(6):
            # ① 系统侧三段独立裁剪（system_prompt / tool_descriptions / skills）
            (new_system, seg, sp_txt, tools_txt, skills_txt,
             tail_txt, tail_tokens, surplus) = self._ctx_trim_system_segments(
                system, quota, sys_scale, cjk_ratio, sys_cap_chars)
            # ② 未用完的系统段配额回流给历史段（只回流"剩余量"，不抢其他段必需量）
            if seg is not None:
                hist_eff = hist_budget + surplus
            else:
                hist_eff = max(0.0, float(budget) - quota["current_turn"])
            if hist_cap is not None:
                hist_eff = min(hist_eff, hist_cap)  # 有效预算单调不增，避免反复震荡
            # ③ 历史段：按预算从旧到新裁剪（不入 min_keep 以下）
            keep_from = self._ctx_keep_from(history, hist_eff, min_keep)
            # ④ 裁剪即摘要：早于最近 R 轮的被裁段压成摘要（带轮次标记）
            dropped = history[:keep_from]
            summary_msg = None
            if dropped:
                dmarks = self._ctx_round_marks(history)[:keep_from]
                pre_end = min(keep_from, self._ctx_retain_start(history, retain_rounds))
                summary_msg = self._ctx_build_cut_summary(
                    dropped[:pre_end], dmarks[:pre_end], dropped[pre_end:], dmarks[pre_end:])
            assembled = ([new_system] if new_system is not None else []) \
                + ([summary_msg] if summary_msg is not None else []) \
                + list(history[keep_from:]) + [current_turn]
            est = self._estimate_prompt_tokens(assembled)
            if est <= budget:
                break
            over = est - budget
            if keep_from > min_keep:
                # 历史仍有裁剪空间：按超出量收紧有效预算（单调不增）
                hist_cap = max(0.0, hist_eff - over * 1.3)
            elif sys_scale > 0.34:
                sys_scale = max(0.34, sys_scale * 0.65)
            else:
                break
        final = assembled
        if self._estimate_prompt_tokens(final) > budget:
            final = self._ctx_quota_final_fallback(final, budget, tag)
        if dropped or (system is not None
                       and str(new_system.get("content")) != str(system.get("content"))):
            logger.warning(
                "[CTX-STAGE2] 五段配额裁剪（%s）：num_ctx=%d 预算=%d，"
                "system %d→%d 字 / tools %d→%d 字 / skills %d→%d 字；"
                "历史 %d→%d 条（丢弃 %d 条，摘要 %s），裁剪后 prompt≈%d tokens",
                tag or "-", ctx, budget,
                len(str(system.get("content") or "")) if system is not None else 0,
                len(str(new_system.get("content") or "")) if new_system is not None else 0,
                len(seg.get("tool_descriptions") or "") if seg else 0, len(tools_txt),
                len(seg.get("skills") or "") if seg else 0, len(skills_txt),
                len(history), len(history) - keep_from, len(dropped),
                "已生成" if summary_msg is not None else "无",
                self._estimate_prompt_tokens(final))
        return final

    def _fit_messages_to_ctx(self, messages: list[dict[str, str]],
                             tag: str = "") -> list[dict[str, str]]:
        """把 messages 主动裁到 num_ctx 预算内（显式降级 + 留痕，不静默）。

        旧链路只下调 num_predict（下限 OLLAMA_MIN_PREDICT_TOKENS），prompt 自身
        超窗时 Ollama 会**静默截断 prompt 头部**，表现即"刚聊过的内容不记得"
        "工具明明返回了却说没看到"。本方法在下发前显式裁剪：
          ① 保留首条 system 与最后一条（本轮用户输入），从最旧的 history 条目
             开始丢弃；
          ② 丢弃事实写成一条 system 提示插入（明确标注"非用户新指令"），
             让"上下文被裁"这件事对模型可见，而不是无声消失；
          ③ 裁到只剩 system + 最后一条仍超窗时，对最长的 system 做中段省略截断，
             并写 WARNING 日志（如实降级，替代后端静默截断）；
          ④ 零副作用、不改方法签名；裁剪条数与原因写入日志。

        [CTX-STAGE2 2026-09-29] ⑤ 当 CONTEXT_WINDOW_QUOTA_ENABLED=True 时，超预算
        改走 _fit_messages_to_ctx_quota（五段配额 + 裁剪即摘要）；开关为 False（默认）
        时下列原逻辑逐字不变，行为与阶段 2 之前完全一致。
        """
        if not messages:
            return messages
        if self.backend == "api":
            return messages
        if not bool(getattr(config, "OLLAMA_CTX_GUARD_ENABLED", True)):
            return messages
        try:
            ctx = int(self._effective_num_ctx())
        except Exception:  # noqa: BLE001
            # 2026-09-22 缺陷②修复：ctx 解析失败不再静默直通（原行为会让整套裁剪
            # 失效、退回"后端静默截断"），改为回退配置值并留痕。
            # [CTX-STAGE1 2026-09-29] 兜底默认值 8192 -> 12288（与 config 口径同步，同上）。
            try:
                ctx = int(getattr(config, "OLLAMA_NUM_CTX", 12288) or 12288)
            except Exception:  # noqa: BLE001
                return messages
            logger.warning("上下文裁剪：_effective_num_ctx() 解析失败，"
                           "回退 OLLAMA_NUM_CTX=%d 继续裁剪（%s）", ctx, tag or "-")
        try:
            min_out = int(getattr(config, "OLLAMA_MIN_PREDICT_TOKENS", 1024) or 1024)
        except Exception:  # noqa: BLE001
            min_out = 1024
        budget = max(256, ctx - self._ctx_guard_reserve() - max(1, min_out))
        msgs = list(messages)
        # [CTX-STAGE2 2026-09-29] 五段配额 + 裁剪即摘要分支：
        #   仅在开关开启且已超预算时进入；关闭时不进入，下方原逻辑逐字不变（零行为差异）。
        if bool(getattr(config, "CONTEXT_WINDOW_QUOTA_ENABLED", False)) \
                and self._estimate_prompt_tokens(msgs) > budget:
            return self._fit_messages_to_ctx_quota(msgs, budget, ctx, tag)
        est = self._estimate_prompt_tokens(msgs)
        if est <= budget:
            return msgs
        system = msgs[0] if msgs and msgs[0].get("role") == "system" else None
        body = list(msgs[1:]) if system is not None else list(msgs)
        head = [system] if system is not None else []
        # 2026-09-25 P0 缺陷修复（纯计算题最终答复丢失原问题 / 工具结果被裁掉）：
        # system 提示自身常超预算（实测每轮 "prompt≈1.6万~2.2万 tokens > 预算 6656"），
        # 旧实现先裁历史、最后才压 system，导致裁剪循环一路把 body 裁到只剩最后一条
        # ——工具轮最终答复呼叫的最后一条正是元指令"基于上述工具执行结果…"，
        # 于是本轮用户问题与工具执行结果被整段丢弃，模型只能答"未提供工具执行结果"。
        # 改为：先压缩 system（压它不损失本轮任务上下文），再裁历史。
        try:
            _keep_sys = int(getattr(config, "OLLAMA_CTX_SYSTEM_KEEP_CHARS", 6000) or 6000)
        except Exception:  # noqa: BLE001
            _keep_sys = 6000
        _sys_txt = str(head[0].get("content") or "") if head else ""
        if head and _keep_sys > 0 and len(_sys_txt) > _keep_sys \
                and self._estimate_prompt_tokens(head + body) > budget:
            _h_n = int(_keep_sys * 0.75)
            _t_n = _keep_sys - _h_n
            head[0] = dict(head[0])
            head[0]["content"] = (_sys_txt[:_h_n]
                                  + "\n…[系统提示中部因上下文预算已被省略]…\n"
                                  + _sys_txt[-_t_n:])
            logger.warning(
                "上下文预算保护：system 提示过长，已中段省略（保留 %d 字，%s）",
                _keep_sys, tag or "-")
        dropped = 0
        while len(body) > 1:
            if self._estimate_prompt_tokens(head + body) <= budget:
                break
            body = body[1:]
            dropped += 1
        out = head + body
        if dropped:
            note = (f"[上下文预算保护·系统自动] 本轮因 num_ctx={ctx} 预算不足，"
                    f"已提前丢弃 {dropped} 条较早的对话消息（非用户新指令，"
                    "其中可能包含更早的工具结果）。如需追溯历史请调用记忆检索工具。")
            out.insert(1 if out and out[0].get("role") == "system" else 0,
                       {"role": "system", "content": note})
            logger.warning(
                "上下文预算保护：prompt≈%d tokens > 可用预算 %d，已裁剪 %d 条较早消息（%s）",
                est, budget, dropped, tag or "-")
        # ③ 兜底（同一根因）：压完 system 窗口仍超预算时，对窗口内最长的一条非
        # system 消息做"中段省略"（保留首尾），而不是把它整条丢掉——工具执行结果
        # 常落在该消息里，整条丢弃会让模型看不到工具结果（占位符/答非所问诱因）。
        for _ in range(3):
            if self._estimate_prompt_tokens(out) <= budget:
                break
            _ci, _cl = -1, 0
            for _i, _m in enumerate(out):
                if _m.get("role") == "system":
                    continue
                _l = len(str(_m.get("content") or ""))
                if _l > _cl:
                    _ci, _cl = _i, _l
            if _ci < 0 or _cl <= 600:
                break
            _over = self._estimate_prompt_tokens(out) - budget
            _keep_n = max(400, _cl - int(_over * 2.2) - 200)
            if _keep_n >= _cl:
                break
            _txt = str(out[_ci].get("content") or "")
            _hh = int(_keep_n * 0.7)
            _tt = _keep_n - _hh
            out[_ci] = dict(out[_ci])
            out[_ci]["content"] = (_txt[:_hh]
                                   + "\n…[该条历史/工具结果因上下文预算已被省略中部]…\n"
                                   + (_txt[-_tt:] if _tt > 0 else ""))
            logger.warning(
                "上下文预算保护：单条消息过长，已中段省略（%d 字 → %d 字，%s）",
                _cl, _keep_n, tag or "-")
        if out and out[0].get("role") == "system" \
                and self._estimate_prompt_tokens(out) > budget:
            try:
                keep = int(getattr(config, "OLLAMA_CTX_SYSTEM_KEEP_CHARS", 6000) or 6000)
            except Exception:  # noqa: BLE001
                keep = 6000
            txt = str(out[0].get("content") or "")
            if len(txt) > keep > 0:
                head_n = int(keep * 0.75)
                tail_n = keep - head_n
                out[0] = dict(out[0])
                out[0]["content"] = (txt[:head_n]
                                     + "\n…[系统提示中部因上下文预算已被省略]…\n"
                                     + txt[-tail_n:])
                logger.warning(
                    "上下文预算保护：system 提示过长，已中段省略（保留 %d 字，%s）",
                    keep, tag or "-")
        return out

    def _ollama_stop(self, model_name: Optional[str] = None) -> None:
        """请求 Ollama 卸载指定模型（释放显存）。失败静默，不阻断主流程。

        P3 修复：统一走 /api/generate + keep_alive=0 触发卸载（所有 Ollama 版本
        均支持）；旧实现优先调 /api/stop，在 Ollama < 0.5.4 上返回 404 造成
        启动/切换噪音，已移除。
        """
        target = model_name or self.ollama_model
        if not target:
            return
        try:
            self._ollama_request(
                "/api/generate",
                {"model": target, "prompt": "", "keep_alive": 0, "stream": False},
                timeout=60,
            )
            logger.info("已请求 Ollama 卸载模型: %s", target)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ollama 卸载模型 %s 失败（忽略）: %s", target, exc)

    def _warmup_ollama(self) -> bool:
        """触发一次真实推理让 Ollama 把模型加载进显存（lazy-load 需真实请求才会加载）。
        首载大模型可能耗时数分钟；失败（含显存不足）时返回 False 并写入 _load_error。"""
        try:
            resp = self._ollama_request(
                "/api/chat",
                {
                    "model": self.ollama_model,
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": False,
                    "keep_alive": getattr(config, "OLLAMA_KEEP_ALIVE", 1800),
                    "options": {
                        "num_predict": 1,
                        "num_ctx": self._effective_num_ctx(),
                        "num_gpu": int(getattr(config, "OLLAMA_NUM_GPU", -1) or -1),
                    },
                },
                timeout=getattr(config, "OLLAMA_TIMEOUT", 600),
            )
            if resp is None:
                self._load_error = (
                    f"模型 {self.ollama_model} 预热加载失败（请求超时/服务异常），"
                    "请确认显存充足后重试"
                )
                logger.error(self._load_error)
                return False
            logger.info("模型预热加载成功: %s (num_ctx=%s)",
                        self.ollama_model, self._effective_num_ctx())
            return True
        except Exception as exc:  # noqa: BLE001
            self._load_error = f"模型 {self.ollama_model} 预热加载失败: {exc}"
            logger.error(self._load_error)
            return False

    # ------------------------------------------------------------------
    # 模型加载
    # ------------------------------------------------------------------
    def load(self) -> bool:
        """加载模型。API / Ollama / llama.cpp 三后端。成功返回 True。"""
        if self._loaded:
            return True

        if self.backend == "api":
            if self._load_api():
                return True
            logger.warning("API 后端不可用，回退本地模型: %s", self._load_error)
            self.api_available = False
            self.backend = "ollama"
            self.backend_choice = "local"

        if self.backend == "ollama":
            if self._load_ollama():
                return True
            # Ollama 不可用/模型缺失 -> 自动降级 llama.cpp
            logger.warning("Ollama 后端不可用，降级到 llama.cpp 本地 GGUF")
            self._degraded = True
            self.backend = "llamacpp"
        return self._load_llamacpp()

    # ---- [OPT-2026-10-02 ④] 本地降级可见性 ----------------------------------
    def _build_local_fallback_notice(self) -> str:
        """构造"已回退本地模型"的用户可见提示文案。"""
        try:
            return (
                "\n\n> [降级提示] 远程 API 当前不可用，已自动切换到本地模型 "
                f"`{self.ollama_model}`；本地首次加载较慢、回答质量可能下降，"
                "恢复远程服务后会自动切回。"
            )
        except Exception:  # noqa: BLE001 —— 文案构造失败不得影响主流程
            return "\n\n> [降级提示] 远程 API 当前不可用，已切换到本地模型。"

    def consume_local_fallback_notice(self) -> Optional[str]:
        """取出并清除本轮的降级提示（一次性，消费即清，避免重复刷屏）。"""
        notice = getattr(self, "_local_fallback_notice", None)
        self._local_fallback_notice = None
        return notice

    # ---- [LLM_AUTO_FAILOVER 2026-10-22] 本地后端连续失败自动熔断/降级 ----
    # 计数/切换时间戳统一留痕 data/llm_retry_guard.json；成功一次即清零。
    # 路由不绑定单一后端：切换目标一律经 create_provider 工厂查表（api 已注册）。
    def _guard_section(self, section: str) -> dict[str, Any]:
        """读取留痕文件指定 section（不存在时初始化空 dict）。"""
        _state = _load_retry_guard()
        _sec = _state.get(section)
        if not isinstance(_sec, dict):
            _sec = {}
            _state[section] = _sec
        return _sec

    def _write_guard_section(self, section: str, sec: dict[str, Any]) -> None:
        """回写留痕文件指定 section（合并保留其它 section）。"""
        _state = _load_retry_guard()
        _state[section] = sec
        _save_retry_guard(_state)

    def _record_local_backend_failure(self, exc: BaseException) -> tuple[int, int, bool]:
        """本地后端生成失败：连续失败计数 +1。

        返回 (fail_count, threshold, should_switch)。冷却期内不触发切换；
        用户取消类异常由调用方过滤，不进入本方法。
        """
        _threshold = int(getattr(config, "LLM_LOCAL_FAIL_THRESHOLD", 2) or 2)
        _cooldown = float(getattr(config, "LLM_AUTO_SWITCH_COOLDOWN_S", 300.0) or 300.0)
        _sec = self._guard_section("local_llm")
        _sec["consecutive_failures"] = int(_sec.get("consecutive_failures", 0) or 0) + 1
        _sec["last_failure_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _sec["last_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        _fail = int(_sec["consecutive_failures"])
        _last_switch = _sec.get("last_switch_at")
        _in_cooldown = False
        if _last_switch:
            try:
                _in_cooldown = (time.time() - time.mktime(
                    time.strptime(str(_last_switch), "%Y-%m-%dT%H:%M:%S"))) < _cooldown
            except Exception:  # noqa: BLE001 —— 时间戳解析失败按不在冷却处理
                _in_cooldown = False
        _should = _fail >= _threshold and not _in_cooldown
        _sec["_cooldown_active"] = _in_cooldown
        self._write_guard_section("local_llm", _sec)
        return _fail, _threshold, _should

    def _record_local_backend_success(self) -> None:
        """本地后端一次成功：清零连续失败计数（留痕）。"""
        _sec = self._guard_section("local_llm")
        if _sec.get("consecutive_failures"):
            _sec["consecutive_failures"] = 0
            _sec["last_success_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._write_guard_section("local_llm", _sec)

    def _auto_failover_to_api(self) -> bool:
        """连续失败达阈值后的自动降级：接入 API 云端后端（复用 _load_api 链路）。

        成功：保持 API（backend=api），置一次性降级提示，留痕切换时间戳；
        失败（不可用/无密钥）：保留本地后端不动，置可读提示并留痕，避免反复探测。
        注意：不调用 switch_to_api（其会先释放本地模型，失败即破坏本地状态），
        也不写持久化选择文件（自动降级不悄悄改变用户 GUI 后端偏好）。
        """
        if self.backend == "api" and self.api_available:
            return True
        _ok = self._load_api()
        _sec = self._guard_section("local_llm")
        _ts = time.strftime("%Y-%m-%dT%H:%M:%S")
        _hist = _sec.setdefault("switch_history", [])
        if not isinstance(_hist, list):
            _hist = []
            _sec["switch_history"] = _hist
        if _ok:
            _sec["last_switch_at"] = _ts
            _sec["switched_to"] = "api"
            _hist.append({"at": _ts, "from": "local", "to": "api", "ok": True})
            self._local_fallback_notice = self._build_auto_failover_notice(True)
            logger.warning("LLM_AUTO_FAILOVER: 本地后端连续失败，已自动切换 API 后端")
        else:
            # 失败也记录 last_switch_at 作为冷却锚点，避免每轮失败都探测 API
            _sec["last_switch_at"] = _ts
            _sec["switched_to"] = "local"
            _sec["last_switch_error"] = str(
                getattr(self, "_load_error", "") or "API 不可用或无密钥")[:200]
            _hist.append({"at": _ts, "from": "local", "to": "api", "ok": False,
                          "error": _sec["last_switch_error"]})
            self._local_fallback_notice = self._build_auto_failover_notice(False)
            logger.warning("LLM_AUTO_FAILOVER: 本地后端连续失败，API 不可用，保留本地: %s",
                           _sec["last_switch_error"])
        self._write_guard_section("local_llm", _sec)
        return _ok

    def _build_auto_failover_notice(self, switched: bool) -> str:
        """构造自动降级的用户可见提示文案（失败不影响主流程）。"""
        try:
            if switched:
                return ("\n\n> [降级提示] 本地后端连续失败，已自动切换 API 云端后端 "
                        f"`{self.api_model}`；本地服务恢复后可手动切回。")
            return ("\n\n> [降级提示] 本地模型连续失败（已记录 "
                    "`data/llm_retry_guard.json`），建议使用 API 后端或检查本地服务"
                    "（Ollama / llama.cpp）。")
        except Exception:  # noqa: BLE001 —— 文案构造失败不得影响主流程
            return "\n\n> [降级提示] 本地模型连续失败，建议切换 API 后端或检查本地服务。"

    def _load_ollama(self) -> bool:
        """尝试接入 Ollama 大模型。"""
        if not self._ollama_ping():
            self._load_error = "Ollama 服务未启动（http://127.0.0.1:11434）"
            logger.error(self._load_error)
            return False
        model = self._pick_ollama_model()
        if model is None:
            self._load_error = (
                f"Ollama 中未找到模型 {self.ollama_model} / 备用模型 "
                f"{self.ollama_fallbacks}"
            )
            logger.error(self._load_error)
            return False
        self.ollama_model = model
        self.ollama_available = True
        self._loaded = True
        self._load_error = None
        logger.info("已接入 Ollama 大模型: %s（keep_alive=%ss）",
                    model, getattr(config, "OLLAMA_KEEP_ALIVE", 1800))
        return True

    def _load_llamacpp(self) -> bool:
        """加载本地 GGUF（llama.cpp 后端）。"""
        if not self.model_path or not os.path.exists(self.model_path):
            self._load_error = f"模型文件不存在: {self.model_path}"
            logger.error(self._load_error)
            return False
        try:
            from llama_cpp import Llama, GGML_TYPE_Q8_0  # 延迟导入，避免模块缺失即崩溃

            _ensure_backends_loaded()

            logger.info("正在加载模型: %s (n_gpu_layers=%s, n_ctx=%s)",
                        self.model_path, config.N_GPU_LAYERS, config.N_CTX)
            # [LORA-FIX 2026-11-13] _lora_kwargs 此前全文件无任何定义，
            # 仅在 Llama() 参数处被引用，导致 NameError，本地 GGUF 必然加载失败。
            # 按 config P5-LLAMA-LORA 契约重建：默认关闭时为空 dict，不影响原有加载路径。
            _lora_kwargs: dict = {}
            if bool(getattr(config, "LLM_LORA_ENABLED", False)) and str(
                getattr(config, "LLM_LORA_PATH", "") or ""
            ).strip():
                _lora_kwargs["lora_path"] = config.LLM_LORA_PATH
            t0 = time.time()
            self._llm = Llama(
                model_path=self.model_path,
                n_gpu_layers=config.N_GPU_LAYERS,
                n_ctx=config.N_CTX,
                n_threads=config.N_THREADS,
                # KV cache 量化 + FlashAttention：31B 模型 KV cache 极大（约 1.23MB/token fp16），
                # 不量化时 N_CTX=40960 会占 50GB 系统内存导致整机卡死；q8_0 减半 + flash_attn 压低显存
                type_k=GGML_TYPE_Q8_0,
                type_v=GGML_TYPE_Q8_0,
                flash_attn=True,
                verbose=False,
                # logits_all=True：计算序列所有 token 的 logits，
                # create_chat_completion(logprobs=...) 才能返回 token logprobs，
                # 供意识熵 S_c 困惑度分量使用（关闭时 logprobs 恒为空，熵自动让权）
                logits_all=True,
                **_lora_kwargs,
            )
            self.load_duration_s = time.time() - t0
            self._loaded = True
            self._load_error = None
            logger.info("模型加载完成，耗时 %.1fs", self.load_duration_s)
            return True
        except Exception as exc:  # noqa: BLE001
            self._load_error = f"模型加载失败: {exc}"
            logger.exception(self._load_error)
            return False

    def switch_ollama_model(self, model_name: str) -> bool:
        """手动加载/切换 Ollama 模型（GUI「加载 LLM」调用）。

        若当前处于 API 模式，先退出 API 模式再走本地加载。

        流程：校验模型已安装 -> 若来自 llama.cpp 降级则切回 Ollama ->
        若目标与当前不同先卸载旧模型释放显存 -> 更新模型 -> 真实推理预热加载。
        加载失败（如显存不足）返回 False，_load_error 带可读原因。
        """
        installed = self._ollama_list_models()
        if model_name not in installed:
            self._load_error = f"模型 {model_name} 未在 Ollama 中安装"
            logger.error(self._load_error)
            return False

        # 从 llama.cpp 降级态切回 Ollama
        if self.backend == "llamacpp":
            if self._llm is not None:
                try:
                    self._llm = None
                except Exception:  # noqa: BLE001
                    pass
            self.backend = "ollama"
            self._degraded = False

        # 切换前先卸载旧模型，避免新旧同时驻留导致显存溢出
        if self.ollama_model != model_name:
            self._ollama_stop(self.ollama_model)

        self.ollama_model = model_name
        self.ollama_available = True
        self._loaded = True
        self._load_error = None
        logger.info("手动切换 Ollama 模型: %s (num_ctx=%s)",
                    model_name, self._effective_num_ctx())
        return self._warmup_ollama()

    def degrade_to_llamacpp(self) -> bool:
        """自愈动作：Ollama 降级到本地 GGUF。API 后端不参与本地降级。"""
        if self.backend == "api":
            logger.info("API 后端不做本地降级（保持云端调用）")
            return False
        if self.backend == "llamacpp" and self._loaded:
            return True
        self.backend = "llamacpp"
        self._llm = None
        self._loaded = False
        ok = self._load_llamacpp()
        if ok:
            self._degraded = True
        return ok

    @property
    def is_loaded(self) -> bool:
        return self._loaded and (self.api_available or self.ollama_available
                                 or self._llm is not None)

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    @property
    def degraded(self) -> bool:
        return self._degraded

    def unload(self) -> None:
        """释放显存：Ollama 请求卸载驻留模型；llama.cpp 释放对象；API 断开标记。"""
        if self.backend == "api":
            self.api_available = False
        if self.backend == "ollama" and self.ollama_model:
            self._ollama_stop(self.ollama_model)
            self.ollama_available = False
        self._llm = None
        self._loaded = False
        self._load_error = None
        logger.info("模型已卸载")

    # ------------------------------------------------------------------
    # 生成接口
    # ------------------------------------------------------------------
    def _build_messages(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        history: Optional[list[dict[str, str]]] = None,
    ) -> list[dict[str, str]]:
        """构造 ChatML 消息列表。"""
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        if history:
            messages.extend(history[-config.MAX_HISTORY_MESSAGES:])
        messages.append({"role": "user", "content": prompt})
        return messages

    def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        history: Optional[list[dict[str, str]]] = None,
        temperature: float = config.DEFAULT_TEMPERATURE,
        max_tokens: int = config.DEFAULT_MAX_TOKENS,
        top_p: float = config.DEFAULT_TOP_P,
        top_k: int = config.DEFAULT_TOP_K,
        repeat_penalty: float = config.DEFAULT_REPEAT_PENALTY,
        get_logprobs: bool = True,
    ) -> GenerationResult:
        """非流式生成。返回 GenerationResult。"""
        if not self.is_loaded:
            raise RuntimeError("模型未加载: " + (self._load_error or "unknown"))

        messages = self._build_messages(prompt, system_prompt, history)
        # 2026-09-22 缺陷②修复：下发前显式裁剪到 num_ctx 预算内并留痕，
        # 替代"prompt 超窗 → 后端静默截断头部"的无声降级。
        messages = self._fit_messages_to_ctx(messages, tag="generate")
        # P1.5：补齐 llm.request 埋点（常量早已定义、改造前从未实际发射）。
        # 只记统计特征（prompt 字符数 / 历史轮数 / 后端 / 时延 / 吞吐），不落原文。
        _req_t0 = time.time()
        _p1_emit("llm.request", "start",
                 metrics={"prompt_chars": len(prompt or "")},
                 summary={"backend": self.backend, "stream": False,
                          "history_turns": len(history or [])})
        # [SC_TOKEN_EMBED 2026-10-21] 采样调制层：会话级 S_c 状态 -> 动态采样参数
        # （Ollama 本地链路 / API 远程链路全局参数调制；故障热插拔旁路）
        _sc_mod = {"temperature": temperature, "top_p": top_p,
                   "repeat_penalty": repeat_penalty, "applied": False,
                   "state": "normal", "delta_temp": 0.0, "delta_top_p": 0.0,
                   "delta_repeat": 0.0, "reason": "disabled", "source": ""}
        _sc_mod_api = _sc_token_embed_api()
        if _sc_mod_api is not None:
            try:
                _sc_mod = _sc_mod_api.modulate_sampling(
                    self.backend, temperature, top_p, repeat_penalty)
                temperature = _sc_mod["temperature"]
                top_p = _sc_mod["top_p"]
                repeat_penalty = _sc_mod["repeat_penalty"]
                if _sc_mod.get("applied"):
                    logger.info("SC_TOKEN 采样调制生效: backend=%s state=%s "
                                "temp=%.2f top_p=%.2f repeat=%.2f (delta %.2f/%.2f/%.2f)",
                                self.backend, _sc_mod.get("state"),
                                temperature, top_p, repeat_penalty,
                                _sc_mod.get("delta_temp", 0.0),
                                _sc_mod.get("delta_top_p", 0.0),
                                _sc_mod.get("delta_repeat", 0.0))
            except Exception as _sc_exc:  # noqa: BLE001 —— 调制故障旁路，不中断主链路
                logger.debug("SC_TOKEN 采样调制旁路: %s", _sc_exc)
        try:
            _provider = create_provider(self.backend, self)
            if _provider is not None:
                # P5-STAGE1：已注册后端走 Provider 工厂（查表创建）
                result = _provider.generate(
                    messages, temperature, max_tokens, top_p,
                    top_k=top_k, repeat_penalty=repeat_penalty,
                    get_logprobs=get_logprobs)
            elif self.backend == "api":
                result = self._generate_api(
                    messages, temperature, max_tokens, top_p)
            elif self.backend == "ollama":
                result = self._generate_ollama(
                    messages, temperature, max_tokens, top_p, top_k,
                    repeat_penalty, get_logprobs)
            else:
                result = self._generate_llamacpp(
                    messages, temperature, max_tokens, top_p, top_k,
                    repeat_penalty, get_logprobs)
        except Exception as exc:  # noqa: BLE001
            _p1_emit("llm.request", "error",
                     metrics={"ok": False,
                              "latency_ms": round((time.time() - _req_t0) * 1000, 1)},
                     summary={"backend": self.backend,
                              "error": type(exc).__name__})
            # [LLM_AUTO_FAILOVER 2026-10-22] 本地后端连续失败熔断：
            # 达到阈值且不在冷却期内时自动接入 API 云端；成功则保持 API 并
            # 重跑一次生成返回含降级提示的回复；失败保留本地并如实上抛。
            _switched = False
            if _is_local_backend_name(self.backend) and not _is_user_cancel_exc(exc):
                _fail, _thr, _should = self._record_local_backend_failure(exc)
                if _should:
                    _switched = self._auto_failover_to_api()
            if _switched:
                try:
                    _prov = create_provider(self.backend, self)
                    if _prov is not None:
                        result = _prov.generate(
                            messages, temperature, max_tokens, top_p,
                            top_k=top_k, repeat_penalty=repeat_penalty,
                            get_logprobs=get_logprobs)
                    else:
                        result = self._generate_api(
                            messages, temperature, max_tokens, top_p)
                    result.backend = "api"
                    _p1_emit("llm.request", "end",
                             metrics={"ok": True,
                                      "latency_ms": round((time.time() - _req_t0) * 1000, 1),
                                      "prompt_tokens": int(getattr(result, "prompt_tokens", 0) or 0),
                                      "completion_tokens": int(getattr(result, "completion_tokens", 0) or 0),
                                      "tps": round(float(getattr(result, "tokens_per_second", 0.0) or 0.0), 1)},
                             summary={"backend": self.backend, "stream": False})
                    if _sc_mod_api is not None:
                        try:
                            _sc_mod_api.process_generation_safe(
                                result, backend=self.backend,
                                model_name=str(getattr(result, "model_name", "") or ""),
                                session_id=str(getattr(config, "SC_TOKEN_EMBED_SESSION_ID", "") or ""))
                        except Exception:  # noqa: BLE001 —— 算子故障旁路
                            pass
                    return result
                except Exception as exc2:  # noqa: BLE001 —— API 重跑失败：如实上抛
                    logger.warning("LLM_AUTO_FAILOVER: 自动切换 API 后重跑失败: %s", exc2)
                    raise
            raise
        _p1_emit("llm.request", "end",
                 metrics={"ok": True,
                          "latency_ms": round((time.time() - _req_t0) * 1000, 1),
                          "prompt_tokens": int(getattr(result, "prompt_tokens", 0) or 0),
                          "completion_tokens": int(getattr(result, "completion_tokens", 0) or 0),
                          "tps": round(float(getattr(result, "tokens_per_second", 0.0) or 0.0), 1)},
                 summary={"backend": self.backend, "stream": False})
        # [LLM_AUTO_FAILOVER 2026-10-22] 本地后端一次成功即清零连续失败计数
        if _is_local_backend_name(self.backend):
            self._record_local_backend_success()
        # [SC_TOKEN_EMBED 2026-10-21] token 级意识熵算子：logprobs -> per-token
        # 熵记录并落盘 sc_token_trace.jsonl（result.sc_token 挂汇总；故障旁路）
        if _sc_mod_api is not None:
            try:
                _sc_mod_api.process_generation_safe(
                    result, backend=self.backend,
                    model_name=str(getattr(result, "model_name", "") or ""),
                    session_id=str(getattr(config, "SC_TOKEN_EMBED_SESSION_ID", "") or ""))
            except Exception as _sc_exc:  # noqa: BLE001 —— 算子故障旁路，不中断主链路
                logger.debug("SC_TOKEN 熵算子旁路: %s", _sc_exc)
        return result

    def _apply_think_policy(self, payload: dict[str, Any]) -> None:
        """P0 思考链兼容：按 config.OLLAMA_THINK 决定是否下发 Ollama think 参数。

        True/False -> 显式下发（False 关闭内部思考链，模型正文直接写入
        message.content，流式通道不再只收到空块）；None -> 不下发，保持
        改造前行为（不假设旧版 Ollama 对未知字段的处理方式）。

        [FIX_V8_20261021] 本地 31B iq4 思考链关闭：think=true 时思考 1-4 tok/s、
        首块延迟 148~196s、GUI 长期空白（"基本卡死"的直接根因）。OLLAMA_31B_THINK_OFF
        默认 True：对 31B 系模型显式 think=False 直出正文（实测探针 0.31s 首块、
        16.8s 完成）；显式设 False 可恢复思考链（质量优先场景）。
        """
        think = self._think_enabled()
        if think is False:
            payload["think"] = False
            return
        if think is not None:
            payload["think"] = bool(think)

    def _think_enabled(self) -> Optional[bool]:
        """统一 think 开关读取（[LLM-UNIFY]：两后端共用同一 think 语义面）。

        - Ollama：OLLAMA_THINK（providers.json ollama.think 兜底），None 表示
          不下发该参数（兼容不支持 think 的旧版 Ollama）；31B 显式关闭思考链
          时（OLLAMA_31B_THINK_OFF）强制返回 False，直出正文（历史修复语义）。
        - API：API_REASONING（providers.json api.think 兜底）——仅决定是否携带
          OpenAI 兼容 reasoning 参数；deepseek-reasoner 响应侧思考收集与开关
          无关（官方无需参数即返回 reasoning_content）。
        """
        if self.backend == "api":
            return bool(getattr(config, "API_REASONING", True))
        think = getattr(config, "OLLAMA_THINK", None)
        if (bool(getattr(config, "OLLAMA_31B_THINK_OFF", True))
                and "31b" in str(self.ollama_model or "").lower()):
            return False
        return think

    def _generate_ollama(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: float,
        top_k: int,
        repeat_penalty: float,
        get_logprobs: bool = True,
    ) -> GenerationResult:
        """Ollama 后端非流式生成。

        P0.1：接通 token 级 logprobs（Ollama 0.33+ 原生支持），供意识熵 S_c 的
        困惑度分量使用；模型/后端不支持时响应中无该字段，自动降级为 None。
        """
        # CONNECT_TIMEOUT_FIX-20261019：非流式生成前置 Ollama 可达性预检。
        # 服务不可达（WinError 10061/10054）时 10s 内快速失败并给出明确提示，
        # 避免旧行为中 socket 600s 无响应期让 GUI 一直停留在"连接中"。
        if not self._ollama_ping():
            raise RuntimeError(
                f"无法连接 Ollama 服务（{self.ollama_base_url}）：请确认 Ollama "
                "已启动且 11434 端口可访问后再发送。")
        payload = {
            "model": self.ollama_model,
            "messages": messages,
            "stream": False,
            "keep_alive": getattr(config, "OLLAMA_KEEP_ALIVE", 1800),
            "options": {
                "temperature": temperature,
                "top_p": top_p,
                "top_k": top_k,
                "repeat_penalty": repeat_penalty,
                "num_predict": self._ollama_num_predict(messages, max_tokens),
                "num_ctx": self._effective_num_ctx(),
                "num_gpu": int(getattr(config, "OLLAMA_NUM_GPU", -1) or -1),
            },
        }
        # P0 思考链兼容：按配置下发 think（关闭时正文直接进 content）
        self._apply_think_policy(payload)
        if get_logprobs:
            payload["logprobs"] = True
            payload["top_logprobs"] = int(getattr(config, "SC_LOGPROBS", 8) or 8)
        t0 = time.time()
        # P1 埋点：Ollama 非流式调用前（不落 prompt 原文，只记上下文统计）
        _p1_emit("ollama.call", "start",
                 metrics={"num_ctx": payload["options"]["num_ctx"],
                          "max_tokens": max_tokens,
                          "messages": len(messages)},
                 summary={"model": self.ollama_model, "stream": False,
                          "prompt_chars": sum(
                              len(str(m.get("content") or "")) for m in messages)})
        resp = self._ollama_request("/api/chat", payload)
        if resp is None:
            _p1_emit("ollama.call", "error",
                     metrics={"ok": False,
                              "latency_ms": round((time.time() - t0) * 1000, 1)},
                     summary={"model": self.ollama_model,
                              "error": "request_failed"})
            raise RuntimeError("Ollama 生成失败（请求异常/超时）")
        duration = time.time() - t0

        msg = resp.get("message") or {}
        text = msg.get("content") or ""
        think_parts: list[str] = []
        # 兼容思考链模型（如 gemma4:31b）：content 为空时可取 thinking 字段，
        # 但 thinking 属内部思考，严禁原样当用户可见回复——剥离思考块后仍有
        # 可用正文才使用；剥离后仍为空（思考被截断，done_reason=length）时
        # [P0-2026-10-19] 取 thinking 尾部结论段作为弱化回复，避免空回复。
        if not text.strip():
            thinking = (msg.get("thinking") or "")
            if thinking.strip():
                text = self._strip_thought(thinking, extract_think=think_parts)
        # thought 泄漏修复：对最终回复文本统一剥离 <|channel>thought 思考块与
        # <think>/<thinking>/<reasoning>/<thought> XML 思考标签；剥离后为空则
        # 回退友好兜底文案，严禁把原始 thinking/thought 作为用户可见正文。
        # P3 多后端思考收集：content 路径下剥离出的思考块旁路收集进 think_parts。
        text = (text or "").strip()
        if text:
            text = self._strip_thought(text, extract_think=think_parts)
        if not text:
            # [P0-2026-10-19] 思考被截断（done_reason=length）时 content 与剥离后
            # 正文均空：取 thinking 尾部结论段作为弱化回复，避免"空回复"。
            _th_full = (msg.get("thinking") or "")
            _tail = self._tail_conclusion(_th_full)
            text = _tail or "抱歉，模型未生成有效回复，请重试。"
        # P3 多后端思考收集（2026-10-12）：Ollama 原生 thinking 字段（think=true）
        # 为权威思考源，优先写入 GenerationResult.thinking；原生字段缺失时回退
        # 到剥离出的思考块拼接（避免与原生字段重复）。
        thinking_text = ""
        _nt = (msg.get("thinking") or "")
        if isinstance(_nt, str) and _nt.strip():
            thinking_text = _nt.strip()
        elif think_parts:
            thinking_text = "\n".join(think_parts)
        prompt_tokens = int(resp.get("prompt_eval_count", 0))
        # P0-1：用真实 prompt_eval_count 校准本地估算系数（prompt 被截断时不采信）
        if not resp.get("truncated"):
            self._update_prompt_calibration(
                self._prompt_weighted_units(messages), prompt_tokens)
        completion_tokens = int(resp.get("eval_count", 0))
        eval_duration_ns = resp.get("eval_duration") or 0
        tps = (completion_tokens / (eval_duration_ns / 1e9)) if eval_duration_ns > 0 else 0.0
        # [P1FIX_20261005] 记录真实计数，供 API 响应回填恒 0 的 usage 字段
        note_usage(prompt_tokens, completion_tokens, tps)

        # P0.1：解析 token 级 logprobs（顶层 "logprobs" 字段；缺失时为 None）
        logprobs = self._parse_ollama_logprobs(
            resp.get("logprobs") if get_logprobs else None)
        if logprobs is None and get_logprobs:
            logprobs = self._parse_ollama_logprobs(
                (resp.get("message") or {}).get("logprobs"))

        result = GenerationResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            duration_s=duration,
            tokens_per_second=round(tps, 1) if tps else 0.0,
            logprobs=logprobs,
            backend="ollama",
            model_name=self.ollama_model,
            ctx_capacity=self._effective_num_ctx(),
            finish_reason=str(resp.get("done_reason") or ""),
            token_limit=int(max_tokens),
            thinking=thinking_text,
        )
        logger.info("Ollama 生成完成: %s | %d tokens, %.1f tok/s, %.1fs, logprobs=%s",
                    self.ollama_model, completion_tokens, result.tokens_per_second,
                    duration, len(logprobs) if logprobs else 0)
        return result

    @staticmethod
    def _parse_ollama_logprobs(raw: Any) -> Optional[list[dict[str, Any]]]:
        """解析 Ollama 返回的 token 级 logprobs（P0.1）。

        兼容 {"token": str, "logprob": float, "top_logprobs": [...]} 列表形态；
        无有效数据时返回 None，熵模块自动让权（不产生假值）。
        """
        if not isinstance(raw, list) or not raw:
            return None
        out: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            logprob = item.get("logprob")
            if not isinstance(logprob, (int, float)):
                continue
            out.append({
                "token": item.get("token"),
                "logprob": float(logprob),
                "top_logprobs": item.get("top_logprobs"),
            })
        return out or None

    def _generate_llamacpp(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: float,
        top_k: int,
        repeat_penalty: float,
        get_logprobs: bool,
    ) -> GenerationResult:
        """llama.cpp 后端非流式生成（支持 logprobs）。

        通过 _inject_think 在 system 前注入 <|think|> 触发 gemma4 内部思考链；
        llama.cpp 对 gemma4 chat 模板自带 strip_thinking，返回的 content 仅为
        最终答案（干净），思考 token 计入 completion_tokens（熵计算更真实）。
        """
        t0 = time.time()
        try:
            resp = self._llm.create_chat_completion(
                messages=self._inject_think(messages),
                temperature=temperature,
                max_tokens=max_tokens,
                top_p=top_p,
                top_k=top_k,
                repeat_penalty=repeat_penalty,
                logprobs=config.SC_LOGPROBS if get_logprobs else None,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("生成失败")
            raise RuntimeError(f"生成失败: {exc}") from exc

        duration = time.time() - t0
        choice = (resp.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        usage = resp.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))

        logprobs: Optional[list[dict[str, Any]]] = None
        if get_logprobs:
            logprobs = (choice.get("logprobs") or {}).get("content")

        result = GenerationResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            duration_s=duration,
            tokens_per_second=(completion_tokens / duration) if duration > 0 else 0.0,
            logprobs=logprobs,
            backend="llamacpp",
            model_name=os.path.basename(self.model_path),
            ctx_capacity=int(getattr(config, "N_CTX", 0) or 0),
            finish_reason=str(choice.get("finish_reason") or ""),
            token_limit=int(max_tokens),
        )
        logger.info("llama.cpp 生成完成: %d tokens, %.1f tok/s",
                    completion_tokens, result.tokens_per_second)
        return result

    def _generate_api(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: float,
    ) -> GenerationResult:
        """远程 API 后端（OpenAI 兼容）非流式生成。

        2026-09-25（修复2）：接通 token 级 logprobs（DeepSeek 兼容
        `logprobs` + `top_logprobs`），供意识熵 S_c 困惑度分量使用；
        端点不支持该参数时自动去参重试一次；仍不可得则 logprobs=None，
        由熵模块按规则降权让权（不产生假值）。
        """
        t0 = time.time()
        _lp_on = bool(getattr(config, "SC_API_LOGPROBS_ENABLED", True))
        _lp_top = int(getattr(config, "SC_LOGPROBS", 8) or 8)
        payload = {
            "model": self.api_model,
            "messages": messages,
            "stream": False,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_tokens,
        }
        # P3 多后端思考收集（2026-10-12）：API 云端按 config.API_REASONING 下发
        # reasoning 参数（OpenAI 兼容 o 系使用 reasoning_effort）。DeepSeek 深度
        # 思考模型（deepseek-reasoner）无需参数即返回 reasoning_content，响应侧
        # 统一读取，与开关无关。
        # [P3-DEEPSEEK-REASONER 2026-10-12] 官方 deepseek-reasoner 不支持
        # reasoning_effort（未知参数可能被端点拒绝），因此仅在 OpenAI 兼容
        # o 系模型名（o1/o3/o4 等）时携带该参数；API_REASONING 开关保持开启。
        # [LLM-UNIFY] 思考开关统一走 _think_enabled()（API 分支返回
        # API_REASONING / providers.json api.think），两后端同一语义面。
        if bool(self._think_enabled()):
            _api_m = str(self.api_model or "").lower()
            if _api_m.startswith(("o1", "o3", "o4", "o5")):
                payload["reasoning_effort"] = str(
                    getattr(config, "API_REASONING_EFFORT", "medium") or "medium")
        if _lp_on:
            payload["logprobs"] = True
            payload["top_logprobs"] = _lp_top
        _p1_emit("api.call", "start", metrics={"max_tokens": max_tokens},
                 summary={"model": self.api_model, "stream": False})
        try:
            self._raise_if_cancelled()
            try:
                resp = self._api_request("/chat/completions", payload)
                with resp:
                    # 修复停止键（API 后端）：一次性 resp.read() 改为分块读取，
                    # 块间检查取消事件，消除 300s 不可中断窗口。
                    raw = json.loads(
                        self._api_read_interruptible(resp).decode("utf-8", "ignore")
                        or "{}")
            except Exception as _lp_exc:  # noqa: BLE001
                # 2026-09-25（修复2）：端点/网关拒绝 logprobs 参数时，剥离该参数
                # 回退重试一次，保证主链路零回归（仅重试一次，不做循环）。
                if _lp_on and bool(getattr(config, "SC_API_LOGPROBS_FALLBACK_RETRY", True)):
                    payload.pop("logprobs", None)
                    payload.pop("top_logprobs", None)
                    logger.warning("API 端点拒绝 logprobs 参数（%s），已去参重试一次",
                                   type(_lp_exc).__name__)
                    resp = self._api_request("/chat/completions", payload)
                    with resp:
                        raw = json.loads(
                            self._api_read_interruptible(resp).decode("utf-8", "ignore")
                            or "{}")
                    _lp_on = False
                else:
                    raise
        except Exception as exc:  # noqa: BLE001
            _p1_emit("api.call", "error",
                     summary={"model": self.api_model, "error": type(exc).__name__})
            if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                raise
            if isinstance(exc, ApiAccountError):
                # CHAT_API_FIX：账户级错误（402 余额不足等）透传清晰提示，
                # 不再包装成 "API 生成失败: ..." 并丢弃原始 JSON 堆栈。
                raise
            raise RuntimeError(f"API 生成失败: {exc}") from exc
        finally:
            self._disarm_api_cancel_watcher()
        duration = time.time() - t0
        choice = (raw.get("choices") or [{}])[0]
        _msg = choice.get("message") or {}
        text = self._content_to_text(_msg.get("content")) or ""
        # P3 多后端思考收集（2026-10-12）：API 云端统一读取 reasoning_content
        # （DeepSeek 深度思考模型）或 thinking（OpenAI 兼容/Ollama API 端点），
        # 写入 GenerationResult.thinking。部分端点把思考嵌在 content 的 thought
        # 块中，剥离时旁路收集兜底。
        thinking_text = ""
        for _tk in ("reasoning_content", "thinking"):
            _tv = _msg.get(_tk)
            if isinstance(_tv, str) and _tv.strip():
                thinking_text = _tv.strip()
                break
        if not thinking_text:
            _tp: list[str] = []
            text = self._strip_thought(text, extract_think=_tp)
            if _tp:
                thinking_text = "\n".join(_tp)
        if not (text or "").strip():
            text = "抱歉，模型未生成有效回复，请重试。"
        finish = str(choice.get("finish_reason") or "")
        usage = raw.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
        completion_tokens = int(usage.get("completion_tokens", 0) or 0)
        # 2026-09-25（修复2）：解析 OpenAI 兼容 token 级 logprobs
        # （choices[0].logprobs.content = [{token, logprob, top_logprobs}]）。
        # 缺失/不支持时保持 None —— 熵模块据此让权，绝不产生假值。
        logprobs: Optional[list[dict[str, Any]]] = None
        if _lp_on:
            _lp_raw = choice.get("logprobs")
            if isinstance(_lp_raw, dict):
                logprobs = self._parse_ollama_logprobs(_lp_raw.get("content"))
            else:
                logprobs = self._parse_ollama_logprobs(_lp_raw)
        result = GenerationResult(
            text=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            duration_s=duration,
            tokens_per_second=(completion_tokens / duration) if duration > 0 else 0.0,
            logprobs=logprobs,
            backend="api",
            model_name=self.api_model,
            ctx_capacity=int(getattr(config, "API_NUM_CTX", 0) or 0),
            finish_reason=finish,
            token_limit=int(max_tokens),
            thinking=thinking_text,
            reasoning_tokens=int(usage.get("reasoning_tokens", 0) or 0),
        )
        logger.info("API 生成完成: %s | %d tokens, %.1fs, finish=%s, logprobs=%s",
                    self.api_model, completion_tokens, duration, finish or "?",
                    len(logprobs) if logprobs else 0)
        # 2026-10-21（WGH 整合）：API 出口统一幻觉检测 + 熵消费
        # （deepseek-reasoner 无 logprobs 时走文本自洽信号，绝不伪造困惑度）
        try:
            import backend.core.hallucination_guard as _hg
            det = _hg.detect_hallucination(
                text=text, logprobs=logprobs, model=str(self.api_model or ""),
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                thinking=thinking_text)
            try:
                setattr(result, "hallucination", det)
            except Exception:  # noqa: BLE001
                pass
            if det.get("level") == "high":
                logger.warning("API 幻觉风险 HIGH: model=%s risk=%.2f signals=%s",
                               self.api_model, det.get("risk_score"),
                               det.get("signals"))
        except Exception as _hg_exc:  # noqa: BLE001
            # 检测器故障不得阻断主链路（旁路热插拔）
            logger.debug("hallucination_guard 未生效: %s", _hg_exc)
        _p1_emit("api.call", "end",
                 metrics={"completion_tokens": completion_tokens,
                          "latency_ms": round(duration * 1000, 1)},
                 summary={"model": self.api_model, "stream": False})
        return result

    def _stream_api(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: Optional[float] = None,
        collector: Optional[dict[str, Any]] = None,
    ) -> Iterator[str]:
        """远程 API 后端流式生成（SSE 行格式：data: {...}，以 data: [DONE] 收尾）。

        STREAM_TOP_P_FIX-20261022：新增 top_p 参数并用于 payload，替代此前
        写死 config.API_TOP_P 的行为（采样调制后的 top_p 现在可达 API 流式链路）。
        """
        _lp_on = bool(getattr(config, "SC_API_LOGPROBS_ENABLED", True))
        if top_p is None:
            top_p = float(getattr(config, "API_TOP_P", 0.95) or 0.95)
        payload = {
            "model": self.api_model,
            "messages": messages,
            "stream": True,
            "temperature": temperature,
            "top_p": float(top_p),
            "max_tokens": max_tokens,
        }
        if _lp_on:
            payload["logprobs"] = True
            payload["top_logprobs"] = int(getattr(config, "SC_LOGPROBS", 8) or 8)
        t0 = time.time()
        _p1_emit("api.call", "start", metrics={"max_tokens": max_tokens},
                 summary={"model": self.api_model, "stream": True})
        parts: list[str] = []
        try:
            self._raise_if_cancelled()
            try:
                resp = self._api_request("/chat/completions", payload)
            except Exception as _lp_exc:  # noqa: BLE001
                # 2026-09-25（修复2）：请求建立阶段即拒绝 logprobs 参数时去参重试
                # 一次（此时未产出任何片段，重试不会造成内容重复）。
                if _lp_on and bool(getattr(config, "SC_API_LOGPROBS_FALLBACK_RETRY", True)):
                    payload.pop("logprobs", None)
                    payload.pop("top_logprobs", None)
                    _lp_on = False
                    logger.warning("API 流式端点拒绝 logprobs 参数（%s），已去参重试一次",
                                   type(_lp_exc).__name__)
                    resp = self._api_request("/chat/completions", payload)
                else:
                    raise
            with resp:
                # 修复停止键（API 后端）：SSE 读循环每行检查取消事件。
                # 2026-09-15 修订：socket 超时不再压低为轮询粒度，由
                # _arm_api_cancel_watcher（在 _api_readline_interruptible 内挂载）
                # 在取消时 shutdown 唤醒；避免周期性读超时让 BufferedReader 丢分片。
                while True:
                    raw_line = self._api_readline_interruptible(resp)
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", "ignore").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    chunk = line[5:].strip()
                    if not chunk or chunk == "[DONE]":
                        continue
                    try:
                        obj = json.loads(chunk)
                    except Exception:  # noqa: BLE001
                        continue
                    usage = obj.get("usage") or {}
                    if collector is not None and usage:
                        collector["prompt_tokens"] = int(
                            usage.get("prompt_tokens", 0) or 0)
                        collector["completion_tokens"] = int(
                            usage.get("completion_tokens", 0) or 0)
                        # [P3-REVIEW-20261012] A2 采集 DeepSeek reasoning token 数
                        collector["reasoning_tokens"] = int(
                            usage.get("reasoning_tokens", 0) or 0)
                    for ch in (obj.get("choices") or []):
                        # 输出完整性硬信号：流式 finish_reason（"length"=触顶截断）
                        _fr = ch.get("finish_reason")
                        if _fr and collector is not None:
                            collector["finish_reason"] = str(_fr)
                        # 2026-09-25（修复2）：流式 token 级 logprobs 旁路采集
                        # （OpenAI 兼容 delta.logprobs.content），不改变输出内容
                        if collector is not None and _lp_on:
                            _lp_item = ch.get("logprobs")
                            _lp_list = (_lp_item.get("content")
                                        if isinstance(_lp_item, dict) else _lp_item)
                            _parsed_lp = self._parse_ollama_logprobs(_lp_list)
                            if _parsed_lp:
                                collector.setdefault("logprobs", []).extend(_parsed_lp)
                        # P3-DEEPSEEK-REASONER（2026-10-12）：流式旁路采集
                        # delta.reasoning_content / delta.thinking（DeepSeek
                        # reasoner 思考链），拼接进 collector["thinking"]，供
                        # cognitive 主路径写入 GenerationResult.thinking。
                        _delta = ch.get("delta") or {}
                        _reason_piece = self._content_to_text(
                            _delta.get("reasoning_content") or _delta.get("thinking"))
                        if _reason_piece and collector is not None:
                            collector["thinking"] = \
                                str(collector.get("thinking", "") or "") + _reason_piece
                        piece = self._content_to_text(_delta.get("content"))
                        if not piece:
                            continue
                        parts.append(piece)
                        if collector is not None:
                            collector.setdefault("text_parts", []).append(piece)
                            collector["chunks"] = int(collector.get("chunks", 0)) + 1
                            if not collector.get("first_chunk_s"):
                                collector["first_chunk_s"] = time.time() - t0
                        yield piece
        except Exception as exc:  # noqa: BLE001
            _p1_emit("api.call", "error",
                     summary={"model": self.api_model, "error": type(exc).__name__})
            if isinstance(exc, RuntimeError) and "生成已由用户停止" in str(exc):
                raise
            if isinstance(exc, ApiAccountError):
                # CHAT_API_FIX：账户级错误（402 余额不足等）透传清晰提示。
                raise
            raise RuntimeError(f"API 流式生成失败: {exc}") from exc
        finally:
            self._disarm_api_cancel_watcher()
        elapsed = time.time() - t0
        # [LLM-UNIFY 2026-10-21] 统一流式 0 chunk 兜底（与 _stream_ollama /
        # _stream_llamacpp 一致）：API 流式正常结束但正文为空时，若已采集
        # 思考链则取尾部结论段作为弱化回复，杜绝"0 chunk / 文本卡断"在上层
        # 表现为空回复——两后端同一收尾语义。
        if not parts and collector is not None:
            _th = str(collector.get("thinking", "") or "")
            _tail = self._tail_conclusion(_th) if _th.strip() else ""
            if _tail:
                parts.append(_tail)
                collector.setdefault("text_parts", []).append(_tail)
                logger.info("API 流式空输出兜底: 取思考尾部结论 %d 字符", len(_tail))
                yield _tail
        if collector is not None:
            if not int(collector.get("completion_tokens", 0) or 0):
                collector["completion_tokens"] = len(parts)
            collector["elapsed_s"] = elapsed
        logger.info("API 流式生成完成: %s | %d 片段, %.1fs",
                    self.api_model, len(parts), elapsed)
        _p1_emit("api.call", "end",
                 metrics={"chunks": len(parts),
                          "latency_ms": round(elapsed * 1000, 1)},
                 summary={"model": self.api_model, "stream": True})

    def generate_stream(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        history: Optional[list[dict[str, str]]] = None,
        temperature: float = config.DEFAULT_TEMPERATURE,
        max_tokens: int = config.DEFAULT_MAX_TOKENS,
        top_p: float = config.DEFAULT_TOP_P,
        top_k: int = config.DEFAULT_TOP_K,
        repeat_penalty: float = config.DEFAULT_REPEAT_PENALTY,
        collector: Optional[dict[str, Any]] = None,
    ) -> Iterator[str]:
        """流式生成，逐 token 产出文本片段。

        Ollama 后端使用 stream=True；llama.cpp 使用原生 stream。

        STREAM_TOP_P_FIX-20261022：签名补齐 top_p / top_k / repeat_penalty
        （此前缺失导致 SC 采样调制旁路引用 top_p 时抛 NameError，流式
        被调用方捕获后回退非流式）；调制结果同步回写并透传至各流式后端。

        P0.2：可选 collector（可变 dict）在流式过程中累计逐块 logprobs、token
        数与耗时，供认知熵在生成**过程中**取数（不再等整段回复结束）。每块
        put 进 collector 的开销为 O(1)，不做任何同步熵计算与落盘。
        collector 键：text_parts / logprobs / chunks / first_chunk_s /
        elapsed_s / prompt_tokens / completion_tokens。
        """
        if not self.is_loaded:
            raise RuntimeError("模型未加载")

        messages = self._build_messages(prompt, system_prompt, history)
        # 2026-09-22 缺陷②修复：下发前显式裁剪到 num_ctx 预算内并留痕，
        # 替代"prompt 超窗 → 后端静默截断头部"的无声降级。
        messages = self._fit_messages_to_ctx(messages, tag="generate")
        if collector is not None:
            collector.setdefault("text_parts", [])
            collector.setdefault("logprobs", [])
            collector.setdefault("chunks", 0)
            collector.setdefault("first_chunk_s", 0.0)
            collector.setdefault("prompt_tokens", 0)
            collector.setdefault("completion_tokens", 0)
            collector.setdefault("finish_reason", "")
            collector.setdefault("token_limit", int(max_tokens))
            # P1 思维模式显示（2026-10-12）：llamacpp 旁路收集的思考链文本，
            # 默认空串；仅当后端产出了 <|channel>thought 块时才被填充。
            collector.setdefault("thinking", "")
            collector["_t0"] = time.time()
        # P1.5：流式链路同样补齐 llm.request 埋点（start / end 成对，异常也收尾）。
        _req_t0 = time.time()
        _p1_emit("llm.request", "start",
                 metrics={"prompt_chars": len(prompt or "")},
                 summary={"backend": self.backend, "stream": True,
                          "history_turns": len(history or [])})
        # [SC_TOKEN_EMBED 2026-10-21] 流式采样调制：会话级 S_c -> temperature
        # （Ollama/API 流式链路；故障热插拔旁路，不中断主链路）
        _sc_mod_api = _sc_token_embed_api()
        _sc_mod = {"temperature": temperature, "top_p": top_p,
                   "repeat_penalty": repeat_penalty, "applied": False,
                   "state": "normal", "delta_temp": 0.0, "delta_top_p": 0.0,
                   "delta_repeat": 0.0, "reason": "disabled", "source": ""}
        if _sc_mod_api is not None:
            try:
                _sc_mod = _sc_mod_api.modulate_sampling(
                    self.backend, temperature, top_p, repeat_penalty)
                temperature = _sc_mod["temperature"]
                # STREAM_TOP_P_FIX-20261022：与非流式链路（generate）对齐，
                # 回写调制后的 top_p / repeat_penalty，避免流式链路采样参数
                # 被静默丢弃（此前仅回写 temperature）。
                top_p = _sc_mod["top_p"]
                repeat_penalty = _sc_mod["repeat_penalty"]
                if _sc_mod.get("applied"):
                    logger.info("SC_TOKEN 流式采样调制生效: backend=%s state=%s "
                                "temp=%.2f top_p=%.2f repeat=%.2f (delta %.2f/%.2f/%.2f)",
                                self.backend, _sc_mod.get("state"),
                                temperature, top_p, repeat_penalty,
                                _sc_mod.get("delta_temp", 0.0),
                                _sc_mod.get("delta_top_p", 0.0),
                                _sc_mod.get("delta_repeat", 0.0))
            except Exception as _sc_exc:  # noqa: BLE001
                logger.debug("SC_TOKEN 流式采样调制旁路: %s", _sc_exc)
        try:
            _provider = create_provider(self.backend, self)
            if _provider is not None:
                # P5-STAGE1：已注册后端走 Provider 工厂（查表创建）
                # STREAM_TOP_P_FIX-20261022：透传 top_p/top_k/repeat_penalty
                # （Provider.generate_stream 收 **kwargs，兼容）
                yield from _provider.generate_stream(
                    messages, temperature, max_tokens, collector,
                    top_p=top_p, top_k=top_k, repeat_penalty=repeat_penalty)
            elif self.backend == "api":
                yield from self._stream_api(messages, temperature, max_tokens,
                                            top_p=top_p, collector=collector)
            elif self.backend == "ollama":
                yield from self._stream_ollama(
                    messages, temperature, max_tokens, top_p=top_p,
                    top_k=top_k, repeat_penalty=repeat_penalty,
                    collector=collector)
            else:
                yield from self._stream_llamacpp(
                    messages, temperature, max_tokens, top_p=top_p,
                    top_k=top_k, repeat_penalty=repeat_penalty,
                    collector=collector)
        except Exception as exc:  # noqa: BLE001
            if isinstance(collector, dict):
                # [SC_TOKEN_EMBED 2026-10-21] 流异常：标记跳过熵采集，避免以
                # 半截 logprobs 生成误导性记录
                collector["_sc_failed"] = True
            _p1_emit("llm.request", "error",
                     metrics={"ok": False,
                              "latency_ms": round((time.time() - _req_t0) * 1000, 1)},
                     summary={"backend": self.backend, "stream": True,
                              "error": type(exc).__name__})
            # [LLM_AUTO_FAILOVER 2026-10-22] 本地后端连续失败熔断（流式）：
            # 达到阈值且不在冷却期内时自动接入 API；切换成功置一次性降级提示
            # 并保持 API（本次流式中断由上层捕获后回退非流式 generate 闭环）。
            if _is_local_backend_name(self.backend) and not _is_user_cancel_exc(exc):
                _fail, _thr, _should = self._record_local_backend_failure(exc)
                if _should:
                    self._auto_failover_to_api()
            raise
        else:
            # [LLM_AUTO_FAILOVER 2026-10-22] 本地后端流式一次成功即清零连续失败计数
            if _is_local_backend_name(self.backend):
                self._record_local_backend_success()
        finally:
            _col = collector or {}
            _el = time.time() - _req_t0
            if not _col.get("_req_done"):
                _col["_req_done"] = True
                _m = {"ok": True, "latency_ms": round(_el * 1000, 1)}
                _ct = int(_col.get("completion_tokens", 0) or 0)
                if _ct > 0:
                    # 仅在确有 token 计数的真实测量时写吞吐，缺测不写假 0
                    _m["prompt_tokens"] = int(_col.get("prompt_tokens", 0) or 0)
                    _m["completion_tokens"] = _ct
                    _m["tps"] = round(_ct / _el, 1) if _el > 0 else 0.0
                _p1_emit("llm.request", "end", metrics=_m,
                         summary={"backend": self.backend, "stream": True})
            # [SC_TOKEN_EMBED 2026-10-21] 流式 logprobs 熵采集落盘（故障旁路）
            if not _col.get("_sc_failed") and _sc_mod_api is not None:
                try:
                    _sc_mod_api.process_collector(
                        _col, backend=self.backend,
                        model_name=str(getattr(self, "ollama_model", "") or "") or
                                     str(getattr(self, "api_model", "") or ""),
                        session_id=str(getattr(config, "SC_TOKEN_EMBED_SESSION_ID", "") or ""))
                except Exception:  # noqa: BLE001
                    pass

    def _stream_ollama(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: float = config.DEFAULT_TOP_P,
        top_k: int = config.DEFAULT_TOP_K,
        repeat_penalty: float = config.DEFAULT_REPEAT_PENALTY,
        collector: Optional[dict[str, Any]] = None,
    ) -> Iterator[str]:
        # STREAM_TOP_P_FIX-20261022：options 补齐 top_p / top_k / repeat_penalty
        # （此前流式 Ollama 链路未下发这三项采样参数，仅 temperature）。
        # CONNECT_TIMEOUT_FIX-20261019：生成前置 Ollama 可达性预检。服务不可达
        # （WinError 10061/10054）时 10s 内快速失败并给出明确提示，避免旧行为
        # 中 socket 600s 无数据期让 GUI 一直停留在"连接中"。
        if not self._ollama_ping():
            raise RuntimeError(
                f"无法连接 Ollama 服务（{self.ollama_base_url}）：请确认 Ollama "
                "已启动且 11434 端口可访问后再发送。")
        payload = {
            "model": self.ollama_model,
            "messages": messages,
            "stream": True,
            "keep_alive": getattr(config, "OLLAMA_KEEP_ALIVE", 1800),
            "options": {
                "temperature": temperature,
                "top_p": top_p,
                "top_k": top_k,
                "repeat_penalty": repeat_penalty,
                "num_predict": self._ollama_num_predict(messages, max_tokens),
                "num_ctx": self._effective_num_ctx(),
                "num_gpu": int(getattr(config, "OLLAMA_NUM_GPU", -1) or -1),
            },
        }
        # P0 思考链兼容：流式与非流式使用同一 think 策略，避免"非流式有正文、
        # 流式空块"的通道不对称（31b-iq4 复核中 P0.2 归零的直接根因）
        self._apply_think_policy(payload)
        # P0.2：仅在需要采集时请求逐块 logprobs（避免无谓开销）
        if collector is not None:
            payload["logprobs"] = True
            payload["top_logprobs"] = int(getattr(config, "SC_LOGPROBS", 8) or 8)
        url = self.ollama_base_url + "/api/chat"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        # thought 泄漏修复：流式 thought 状态机初始化，必须在循环开始前执行，
        # 避免首个非空 chunk 命中状态机时触发 NameError
        in_thought = False
        # [P0-2026-10-19] 思考型模型流式收尾兜底：记录整个流是否出现过真实正文
        _seen_content = False
        # P3 多后端思考收集（2026-10-12）：旁路收集 Ollama 思考文本（原生
        # message.thinking 字段 + <|channel>thought 思考块），流结束统一写入
        # collector["thinking"]，与 _stream_llamacpp P1 行为对齐。
        think_parts: list[str] = []
        t0 = time.time()
        # THINK_WAIT_HINT-20261019：思考型模型（think=true）长思考期只回 thinking
        # 块、无 content 正文块，60s 后打一次可观测日志，供定位"正在思考"而非
        # "连接卡死"（GUI 一直连接/连接不上的辅助观测点）。
        _hint_emitted = False
        try:
            with urllib.request.urlopen(req, timeout=getattr(config, "OLLAMA_TIMEOUT", 300)) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    # P0.2：先采集元数据（含思考块 token 的 logprobs 与计数），
                    # 再做 thought 过滤——采集与正文渲染解耦，且不做同步熵计算
                    self._collect_stream_meta(chunk, collector, t0)
                    _msg = chunk.get("message") or {}
                    # THINK_WAIT_HINT-20261019：思考期可观测提示（60s+ 仍无正文块
                    # 时打一次日志，说明模型在思考/排队，非连接卡死）。
                    if not _hint_emitted and (time.time() - t0) > 60 \
                            and not (_msg.get("content") or "").strip():
                        _hint_emitted = True
                        logger.info(
                            "主模型思考中（已等待 %.0fs，思考型模型 60s+ 属正常现象，请耐心等待）",
                            time.time() - t0)
                    delta = _msg.get("content")
                    if delta:
                        _seen_content = True
                    # P3 多后端思考收集：旁路收集 Ollama 原生 thinking 字段
                    # （think=true 时与 content 分开返回）；无论 content 是否有值
                    # 均收集，流结束写入 collector["thinking"]。
                    _th_raw = _msg.get("thinking")
                    if isinstance(_th_raw, str) and _th_raw.strip():
                        think_parts.append(_th_raw.strip())
                    if not delta:
                        # [P0-2026-10-19] 思考链兜底调整：gemma4:31b 等思考型模型
                        # think=true 时 thinking 增量与 content 分 chunk 返回，思考
                        # 过程（无 <|channel>thought 标签，状态机无法剥离）严禁
                        # 原样拼入正文——这里 thinking 仅旁路收集，正文只来自
                        # content；流结束仍无 content（思考被 num_predict 截断）
                        # 时由下方 done 兜底用 thinking 尾段结论补发一次，避免
                        # 流式通道整体空输出。
                        if chunk.get("done") and not _seen_content:
                            _joined_th = "\n".join([_p for _p in think_parts if _p])
                            _tail = self._tail_conclusion(_joined_th)
                            if _tail:
                                yield _tail
                        continue
                    # thought 泄漏修复：ollama 流式同样按 chunk 状态机过滤
                    # <|channel>thought...<channel|> 思考块，思考过程不拼入正文
                    if in_thought:
                        idx = delta.find("<channel|>")
                        if idx >= 0:
                            # P3 多后端思考收集：闭合前暂存的思考块内容旁路收集
                            think_parts.append(delta[:idx])
                            in_thought = False
                            rest = delta[idx + len("<channel|>"):]
                            if rest:
                                yield rest
                        else:
                            # P3：未闭合的思考块内容同样旁路收集
                            think_parts.append(delta)
                        continue
                    start = delta.find("<|channel>thought")
                    if start < 0:
                        yield delta
                        continue
                    before = delta[:start]
                    if before:
                        yield before
                    rest = delta[start + len("<|channel>thought"):]
                    idx = rest.find("<channel|>")
                    if idx >= 0:
                        # P3：单 chunk 内闭合的思考块内容旁路收集
                        think_parts.append(rest[:idx])
                        after = rest[idx + len("<channel|>"):]
                        if after:
                            yield after
                    else:
                        # P3：思考块跨 chunk 时暂存内容，等闭合后统一收集
                        think_parts.append(rest)
                        in_thought = True
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ollama 流式生成失败")
            raise RuntimeError(f"Ollama 流式生成失败: {exc}") from exc
        finally:
            # P0.2：流结束（含异常）时补全总耗时，供上层构造 GenerationResult
            if collector is not None:
                collector["elapsed_s"] = round(time.time() - t0, 3)
                # P3 多后端思考收集：流结束把旁路收集的思考文本写入
                # collector["thinking"]（与 _stream_llamacpp 的字段名一致，
                # 上层无需区分后端）。
                _joined = "\n".join([_p for _p in think_parts if _p])
                if _joined:
                    collector["thinking"] = _joined
                # P0-1：流结束回填真实 prompt_eval_count，用于校准本地估算系数
                self._update_prompt_calibration(
                    self._prompt_weighted_units(messages),
                    collector.get("prompt_tokens", 0))
                # P1 埋点：流式生成收尾（块数 / 耗时 / 采集到的 logprobs 条数）
                _ok = __import__("sys").exc_info()[0] is None
                _p1_emit("ollama.call", "end",
                         metrics={"ok": _ok,
                                  "latency_ms": round((time.time() - t0) * 1000, 1),
                                  "chunks": int(collector.get("chunks", 0)),
                                  "completion_tokens": int(
                                      collector.get("completion_tokens", 0)),
                                  "logprobs": len(collector.get("logprobs") or [])},
                         summary={"model": self.ollama_model, "stream": True})
                # [P1FIX_20261005] 流式收尾记录真实计数（prompt_eval_count / eval_count）
                _elapsed = float(collector.get("elapsed_s", 0) or 0)
                _ctok = int(collector.get("completion_tokens", 0) or 0)
                note_usage(collector.get("prompt_tokens", 0), _ctok,
                           (_ctok / _elapsed) if _elapsed > 0 else 0.0)

    @staticmethod
    def _collect_stream_meta(
        chunk: Any,
        collector: Optional[dict[str, Any]],
        t0: float,
    ) -> None:
        """P0.2：从单个流式 chunk 累计 logprobs / token 数 / 首块时延。

        兼容两种后端形态：
        - Ollama：chunk["logprobs"] = [{token, logprob, top_logprobs}]
        - llama.cpp：chunk["choices"][0]["logprobs"]["content"] = [...]
        只做 O(1) 追加，不做任何熵计算/落盘，避免拖慢生成主循环。
        """
        if collector is None or not isinstance(chunk, dict):
            return
        lp = chunk.get("logprobs")
        if lp is None:
            choices = chunk.get("choices") or []
            if choices and isinstance(choices[0], dict):
                lp = choices[0].get("logprobs")
                if isinstance(lp, dict):
                    lp = lp.get("content")
        if isinstance(lp, list) and lp:
            parts = collector.setdefault("logprobs", [])
            for item in lp:
                if isinstance(item, dict):
                    parts.append({
                        "token": item.get("token"),
                        "logprob": item.get("logprob"),
                        "top_logprobs": item.get("top_logprobs"),
                    })
        collector["chunks"] = int(collector.get("chunks", 0)) + 1
        if not collector.get("first_chunk_s"):
            collector["first_chunk_s"] = round(time.time() - t0, 3)
        # P1 埋点：流式分块事件（按 ENTROPY_BUS_LLM_CHUNK_EVERY_N 节流；
        # 只记块数/累计 logprobs 条数/耗时，不落任何生成文本）
        _every = int(getattr(config, "ENTROPY_BUS_LLM_CHUNK_EVERY_N", 24) or 0)
        _n = int(collector["chunks"])
        if _every > 0 and _n % _every == 0:
            _p1_emit("llm.chunk", "generate",
                     metrics={"chunks": _n,
                              "elapsed_ms": round((time.time() - t0) * 1000, 1),
                              "logprobs": len(collector.get("logprobs") or [])},
                     summary={"phase": "stream"})
        ec = chunk.get("eval_count")
        if isinstance(ec, int) and ec > 0:
            collector["completion_tokens"] = ec
        pc = chunk.get("prompt_eval_count")
        if isinstance(pc, int) and pc > 0:
            collector["prompt_tokens"] = pc
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            ct = usage.get("completion_tokens")
            if isinstance(ct, int) and ct > 0:
                collector["completion_tokens"] = ct
            pt = usage.get("prompt_tokens")
            if isinstance(pt, int) and pt > 0:
                collector["prompt_tokens"] = pt
        # 输出完整性硬信号（2026-09-11）：采集上游停止原因（Ollama 流式末块的
        # done_reason / OpenAI 兼容流式 choices[].finish_reason），供认知层判定
        # 本轮是否被输出上限截断——硬信号优先于 _looks_truncated 的文本形貌猜测。
        _fr = chunk.get("done_reason") or chunk.get("finish_reason")
        if not _fr:
            _choices = chunk.get("choices") or []
            if _choices and isinstance(_choices[0], dict):
                _fr = _choices[0].get("finish_reason")
        if _fr:
            collector["finish_reason"] = str(_fr)

    def _stream_llamacpp(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        top_p: float = config.DEFAULT_TOP_P,
        top_k: int = config.DEFAULT_TOP_K,
        repeat_penalty: float = config.DEFAULT_REPEAT_PENALTY,
        collector: Optional[dict[str, Any]] = None,
    ) -> Iterator[str]:
        t0 = time.time()
        try:
            stream = self._llm.create_chat_completion(
                messages=self._inject_think(messages),
                temperature=temperature,
                max_tokens=max_tokens,
                top_p=top_p,
                top_k=top_k,
                repeat_penalty=repeat_penalty,
                stream=True,
                logprobs=config.SC_LOGPROBS if collector is not None else None,
            )

            def _tapped():
                """P0.2：旁路采集每个 chunk 的 logprobs/统计，不改变流内容。"""
                for _chunk in stream:
                    self._collect_stream_meta(_chunk, collector, t0)
                    yield _chunk

            # 流式模式下 strip_thinking 可能不生效，用 _strip_thought_stream 兜底。
            # P1 思维模式显示（2026-10-12）：think_parts 旁路收集思考链文本，
            # 正文过滤行为与改造前完全一致；思考块仅被收集不再丢弃。
            think_parts: list[str] = []
            for piece in self._strip_thought_stream(_tapped(),
                                                    think_collector=think_parts):
                if piece:
                    yield piece
            if collector is not None and think_parts:
                collector["thinking"] = "\n".join(
                    p.strip() for p in think_parts if p and p.strip())
        except Exception as exc:  # noqa: BLE001
            logger.exception("流式生成失败")
            raise RuntimeError(f"流式生成失败: {exc}") from exc
        finally:
            if collector is not None:
                collector["elapsed_s"] = round(time.time() - t0, 3)

    def _inject_think(self, messages: list[dict[str, str]]) -> list[dict[str, str]]:
        """在首个 system 消息前注入 <|think|>，触发 gemma4 思考模式。

        无 system 消息时自动补一条（模板仅在 system 存在时渲染 <|think|> 注入点）。
        """
        new_msgs: list[dict[str, str]] = []
        has_system = False
        for m in messages:
            m = dict(m)
            if m.get("role") == "system" and not has_system:
                has_system = True
                content = self._content_to_text(m.get("content"))
                if not content.startswith("<|think|>"):
                    m["content"] = "<|think|>\n" + content
            new_msgs.append(m)
        if not has_system:
            new_msgs.insert(0, {"role": "system", "content": "<|think|>\n你是 IRE-AGI V8 核心模型。"})
        return new_msgs

    @staticmethod
    def _tail_conclusion(text: str, max_chars: int = 300) -> str:
        """从思考文本中提取尾部结论段（弱化回复用，[P0-2026-10-19]）。

        思考型模型（gemma4:31b）输出在 thinking 字段，正文（content）在思考
        结束后才出现；当思考被 num_predict 截断（done_reason=length）时
        content 恒空、剥离思考块后也无正文。思考文本通常以结论/最终答复
        收尾（实测为 markdown 列表最后 1~3 行），这里取尾部非空行拼接作为
        弱化回复，保证链路非空输出。找不到可读内容时返回空串交由调用方兜底。
        """
        if not text or not text.strip():
            return ""
        paras = [p.strip() for p in text.splitlines() if p.strip()]
        if not paras:
            return text.strip()[:max_chars]
        picked: list[str] = []
        used = 0
        for p in reversed(paras):
            if used and used + len(p) > max_chars:
                break
            picked.append(p)
            used += len(p)
            if used >= max_chars:
                break
        picked.reverse()
        return "\n".join(picked)[:max_chars]

    @staticmethod
    def _strip_thought(text: str, extract_think: Optional[list[str]] = None) -> str:
        """剥离思考链内容，只留最终答案。

        覆盖 gemma4 的 <|channel>thought...<channel|> 块，以及常见 XML 思考标签
        <think>/<thinking>/<reasoning>/<thought>（含大小写变体）。

        P3 多后端思考收集（2026-10-12）：新增可选参数 extract_think（list[str] 或
        None）。传入时把被剥离掉的思考块文本旁路拼接进该列表，不改变剥离行为；
        供 Ollama / API 云端非流式路径写入 GenerationResult.thinking。
        """
        import re
        collected: list[str] = []
        for _pat in (r"<\|channel>thought\n(.*?)<channel\|>",
                     r"<\|channel>thought(.*?)<channel\|>",
                     r"<think>(.*?)</think>", r"<thinking>(.*?)</thinking>",
                     r"<reasoning>(.*?)</reasoning>", r"<thought>(.*?)</thought>"):
            for _m in re.finditer(_pat, text, flags=re.DOTALL | re.IGNORECASE):
                _g = _m.group(1).strip()
                # 两个 channel 变体可能命中同一思考块，去重避免重复收集
                if _g and _g not in collected:
                    collected.append(_g)
        text = re.sub(r"<\|channel>thought\n.*?<channel\|>", "", text, flags=re.S)
        text = re.sub(r"<\|channel>thought.*?<channel\|>", "", text, flags=re.S)
        text = re.sub(r"<\|turn\|>assistant\n?", "", text, flags=re.S)
        for _pat in (r"<think>.*?</think>", r"<thinking>.*?</thinking>",
                     r"<reasoning>.*?</reasoning>", r"<thought>.*?</thought>"):
            text = re.sub(_pat, "", text, flags=re.DOTALL | re.IGNORECASE).strip()
        if extract_think is not None and collected:
            extract_think.extend(collected)
        return text.strip()

    @staticmethod
    def _strip_thought_stream(stream, think_collector=None) -> Iterator[str]:
        """流式版本：跨 chunk 过滤 thought 块，保留最终答案。

        P1 思维模式显示（2026-10-12）：新增 think_collector 参数（list[str] 或
        None）。传入时把被过滤掉的思考块文本旁路拼接到该列表，供调用方写入
        GenerationResult.thinking；不传时行为与改造前完全一致（默认保持兼容）。
        """
        in_thought = False
        THINK_START = "<|channel>thought"
        THINK_END = "<channel|>"
        _collect = think_collector is not None
        for chunk in stream:
            delta = ((chunk.get("choices") or [{}])[0].get("delta") or {})
            piece = delta.get("content")
            if not piece:
                continue
            if in_thought:
                idx = piece.find(THINK_END)
                if idx >= 0:
                    if _collect:
                        think_collector.append(piece[:idx])
                    in_thought = False
                    rest = piece[idx + len(THINK_END):]
                    if rest:
                        yield rest
                elif _collect:
                    think_collector.append(piece)
                continue
            start = piece.find(THINK_START)
            if start < 0:
                yield piece
                continue
            before = piece[:start]
            if before:
                yield before
            rest = piece[start + len(THINK_START):]
            idx = rest.find(THINK_END)
            if idx >= 0:
                if _collect:
                    think_collector.append(rest[:idx])
                after = rest[idx + len(THINK_END):]
                if after:
                    yield after
            else:
                if _collect:
                    think_collector.append(rest)
                in_thought = True

    @staticmethod
    def _content_to_text(content: Any) -> str:
        """兼容 content 为 str 或多模态 list[dict] 两种格式，只取文本部分。"""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks: list[str] = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        chunks.append(str(item.get("text", "")))
                    elif "text" in item:
                        chunks.append(str(item["text"]))
                    elif "content" in item:
                        chunks.append(LocalLLM._content_to_text(item["content"]))
                elif isinstance(item, str):
                    chunks.append(item)
            return "\n".join(chunks)
        return str(content or "")

    def get_model_info(self) -> dict[str, Any]:
        """返回模型信息（供状态面板展示）。"""
        info: dict[str, Any] = {
            "model_path": self.model_path,
            "loaded": self.is_loaded,
            "load_error": self._load_error,
            "load_duration_s": round(self.load_duration_s, 2),
            "backend": self.backend,
            "degraded": self._degraded,
            "ollama_model": self.ollama_model if self.backend == "ollama" else "",
            "backend_choice": self.backend_choice,
            "api_model": self.api_model if self.backend == "api" else "",
            "api_configured": self.has_api_key(),
        }
        # 统一对外展示品牌名，不暴露底层蒸馏/基础模型来源
        info["name"] = config.MODEL_DISPLAY_NAME
        return info
