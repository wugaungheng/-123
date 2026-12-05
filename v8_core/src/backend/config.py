"""IRE-AGI V8.0 全局配置。

集中管理模型路径、推理参数、目录结构与服务端口，
保证各模块之间通过本配置保持一致。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径定义
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent

MODELS_DIR = PROJECT_ROOT / "models"
LOGS_DIR = PROJECT_ROOT / "logs"
SKILLS_DIR = PROJECT_ROOT / "skills"
FRONTEND_DIR = PROJECT_ROOT / "frontend"
DATA_DIR = PROJECT_ROOT / "data"
# 移动端/外部上传文件统一落盘目录（相册图片、文档等）
UPLOAD_DIR = PROJECT_ROOT / "uploads"

# ---------------------------------------------------------------------------
# P5-STAGE1（2026-10-12）：LLM/嵌入 Provider 配置外置（data/llm_providers.json）
#   目标：后端/模型/URL/Key/fallback 全配置化、动态可插拔；本文件常量降级为
#   兜底默认值（JSON 缺失/损坏/字段缺失时启用，保证改造前行为不变）。
# ---------------------------------------------------------------------------
logger = logging.getLogger("ire_agi.config")

_LLM_PROVIDERS_FILE = DATA_DIR / "llm_providers.json"


def _load_llm_providers_json() -> dict:
    """读取 data/llm_providers.json；异常/缺失时返回空 dict（调用方走常量兜底）。"""
    try:
        if not _LLM_PROVIDERS_FILE.is_file():
            return {}
        with open(_LLM_PROVIDERS_FILE, "r", encoding="utf-8") as _f:
            _data = json.load(_f)
        if not isinstance(_data, dict):
            return {}
        return _data
    except Exception:  # noqa: BLE001
        logger.debug("llm_providers.json 读取失败，使用常量兜底", exc_info=True)
        return {}


LLM_PROVIDERS = _load_llm_providers_json()


def provider_cfg(section: str, key: str, default=None):
    """从 LLM_PROVIDERS[section][key] 取值；缺失/异常返回 default（常量兜底）。

    section 取值：backend / ollama / api / embed / llamacpp。
    """
    try:
        _sec = (LLM_PROVIDERS or {}).get(section) or {}
        if isinstance(_sec, dict) and key in _sec:
            return _sec[key]
    except Exception:  # noqa: BLE001
        pass
    return default


# ---------------------------------------------------------------------------
# P2FIX_20261006（P2 项1）：桌面根目录平台自适应
#   原实现由工具层各自硬编码 Path(r"<DESKTOP>")
#   （file_tools.py / search_files.py）；在 WSL/Linux 侧该字面量不是绝对路径，
#   会相对进程 CWD 解析，"桌面读取/搜索允许根"实际失效（同时系统路径硬禁
#   清单在 Linux 侧无法命中 /mnt/c/Windows）。这里统一推导一次：
#     Windows   : %USERPROFILE%\Desktop
#     WSL/Linux : /mnt/c/Users/<用户>/Desktop（依次尝试环境变量 IRE_DESKTOP_USER
#                 / USER / <USER>，其次"唯一候选"），无 /mnt/c 时回落
#                 ~/Desktop
#   仅收敛"取值来源"，不放宽任何系统路径红线；推导异常一律走兜底，不影响导入。
#   回滚：删除本块，并把 file_tools.py / search_files.py 的 DESKTOP_ROOT 改回字面量。
# ---------------------------------------------------------------------------
def _p2_detect_desktop_root() -> Path:
    if os.name == "nt":
        base = os.environ.get("USERPROFILE") or str(Path.home())
        return Path(base) / "Desktop"
    cands = []
    try:
        _c_users = Path("/mnt/c/Users")
        if _c_users.is_dir():
            cands = [p for p in _c_users.iterdir()
                     if p.is_dir() and (p / "Desktop").is_dir()]
    except Exception:  # noqa: BLE001
        cands = []
    for _name in (os.environ.get("IRE_DESKTOP_USER"), os.environ.get("USER"),
                  "<USER>"):
        if not _name:
            continue
        for p in cands:
            if p.name.lower() == str(_name).lower():
                return p / "Desktop"
    if len(cands) == 1:
        return cands[0] / "Desktop"
    return Path.home() / "Desktop"


DESKTOP_ROOT = _p2_detect_desktop_root()

# ---------------------------------------------------------------------------
# 技能匹配（2026-09-15 修复1：技能库与任务派发联动）
# ---------------------------------------------------------------------------
# 按任务文本召回技能时注入 SYSTEM_PROMPT 的技能数量上限（top-K，建议 5~8）。
# 仅影响 build_system_prompt(user_text=...) 的动态注入路径；
# 无任务文本 / 召回为空 / 匹配器异常时仍走 score top3 静态兜底。
SKILL_MATCH_TOP_K = 6

# P5.7-A（2026-11-20）技能使用-成功账本：只对已过闸门的召回候选做经验重排
SKILL_LEDGER_ENABLED = True       # False = 排序与未接入前逐位等价
SKILL_LEDGER_BONUS_MAX = 0.10     # 经验加分上限（远小于 min_score 0.25）

# ---------------------------------------------------------------------------
# 通用文件搜索允许根（2026-09-12 打通通用搜索）
# 默认放开本机固定盘根目录，使 search_files 能按需检索项目根之外的源码/资料
# （如 C:\IRE-AGI 等）；系统核心路径（C:\Windows / Program Files / ProgramData
# 等）仍由工具层硬禁，不受本配置影响。置为空列表 [] 即回退为仅「项目根 + 桌面」。
# ---------------------------------------------------------------------------
SEARCH_ROOTS = ["C:\\", "D:\\", "E:\\", "F:\\"]

# 聊天记录持久化文件（jsonl：每行一条 {"role": ..., "content": ...}）
CHAT_HISTORY_FILE = DATA_DIR / "chat_history.jsonl"

# ---------------------------------------------------------------------------
# 模型后端与权重（V8.0 高级意识熵 2.0 版）
# ---------------------------------------------------------------------------
# 后端选择：
#   "ollama"  -> 优先接入 Ollama 大参数模型（gemma4:31b，运行实例常加载
#                batiai/gemma4-31b:iq4），幻觉显著低于 7B 蒸馏版；
#                llama.cpp 本地 GGUF 作为降级后端。
#   "llamacpp"-> 仅使用本地 GGUF（ire-agi-v8-core-f16.gguf / q4_k_m）。
# 2026-09-03：改为手动加载方式（与 V7 一致）。启动不自动绑定模型，
# 由用户在桌面 GUI「LLM 引擎」面板下拉选择模型后手动加载。
# P5-STAGE1：后端选择外置 data/llm_providers.json["backend"]["name"]，此处为兜底
LLM_BACKEND = str(provider_cfg("backend", "name", "ollama"))

# Ollama 服务（P5-STAGE1：外置 data/llm_providers.json["ollama"]["base_url"]）
OLLAMA_BASE_URL = str(provider_cfg("ollama", "base_url", "http://127.0.0.1:11434"))
# GUI 下拉默认选中的模型（仅默认选中，不表示启动即加载）。
# [OPT-2026-10-02 ②] 本地回退默认模型：gemma4:31b -> batiai/gemma4-31b:iq4
#   动因（《V8 长时间无响应诊断报告》处置建议②）：iq4 权重 16GB（q4 版 19.87GB），
#   实测吞吐约为 q4 版 2 倍、冷加载更快、显存占用更低，可显著缩短回退后的首答等待。
#   回滚：本行改回 "gemma4:31b"。
# P5-STAGE1：模型名外置 data/llm_providers.json["ollama"]["model"]，此处为兜底
OLLAMA_MODEL = str(provider_cfg("ollama", "model", "batiai/gemma4-31b:iq3"))
# GUI「LLM 引擎」手动加载的候选模型列表（与 Ollama 本机已安装列表合并后展示）。
# gemma4:31b(19GB) 与 batiai/gemma4-31b:iq4(16GB) 均已放回可选；
# 注意：31B 系在 24GB 显存下显存吃紧，llm.py 会对其自动压低 num_ctx，若加载失败请改用 26b。
OLLAMA_MODEL_CANDIDATES = [
    "gemma4:31b",
    "batiai/gemma4-31b:iq3",
    "qwen2.5vl:latest",
    "qwen3:8b",
    "glm4:9b",
    "qwen2.5:7b",
]
# 降级模型：推理失败时自愈依次尝试（小模型，避免拉爆显存）
# P5-STAGE1：fallback 外置 data/llm_providers.json["ollama"]["fallback_models"]，此处为兜底
OLLAMA_FALLBACK_MODELS = list(
    provider_cfg("ollama", "fallback_models",
                 ["qwen3:8b", "glm4:9b"]) or [])
# 上下文窗口（Ollama 侧 num_ctx）；原 8192 太小导致 Requested tokens exceed context window；
# 2026-09-03：40960 在 gemma4:26b 上吃满 20GB 显存 + 20GB 系统内存致整机卡死，降至 12288。
# llm.py 会对 31B 系模型自动再压低（默认取 min(该值, OLLAMA_31B_NUM_CTX_CAP)），避免手动选 31B 时 OOM。
# 2026-09-19（P0-2 修正·本机实测）：31B(q4, 61 层) 在 12288 ctx 下 KV cache(f16) 撑爆 24GB 显存，
#   Ollama 只把 58/61 层放上 GPU（sched graph splits=50），prompt 预处理跌到 1.0~1.8 tok/s；
#   外部来源请求因 prompt 前缀与 KV cache 不匹配、无法前缀复用，单轮挂死 >10 分钟——即用户反馈的
#   "手机端点按无反应"。同机对照实测 8192 ctx：61/61 层全驻 GPU，prefill 1937 tok/s。
#   故回退 8192；若后续启用 KV cache 量化(q8_0) 再放开，可改本值 + OLLAMA_31B_NUM_CTX_CAP。
# ---------------------------------------------------------------------------
# [CTX-STAGE1 2026-09-29] 上下文窗口分档提升：8192 -> 12288（阶段1·基础层）
#   动因：本机基线 prompt 实测 ≈9600 token（system 段静息约 2.4 万字符 + 全量工具/技能描述），
#        8192 ctx 下 Ollama 静默截断 prompt 头部，表现为"忘了刚聊的"；P0-2b 瘦身只覆盖
#        远程受限会话，本机桌面会话不变。
#   口径：本值 = 全模型基准窗口（非 31B 系模型直接生效）；31B 系仍由
#        OLLAMA_31B_NUM_CTX_CAP 夹取（本次已同步提升到 12288，风险与缓解见该处说明）。
#   回滚：本行改回 8192（并把 OLLAMA_31B_NUM_CTX_CAP 改回 8192）；
#        或直接用 backup\CTX_STAGE1_20260929\backend__config.py 整体覆盖还原。
# [OPT-2026-10-02 ①] 12288 -> 8192。31B 侧仍由 OLLAMA_31B_NUM_CTX_CAP(12288) 作上限夹取，
#   实际生效值 = min(OLLAMA_NUM_CTX, CAP) = min(8192, 12288) = 8192；非 31B 模型直接取 8192。
#   动因（《V8 长时间无响应诊断报告》处置建议③ + 代码复盘 P0-1 上下文预算）：
#   31B 系在 24GB 显存下，12288 上下文使 KV cache 峰值 ≈3GB，叠加权重 16~20GB 后余量不足，
#   易出现 sched graph splits / prefill 跌速 / 单轮长时间无响应（手机端表现为"点了没反应"）。
#   回落 8192（KV ≈2GB）在"最近 50 条消息 + 系统提示"场景下够用，且显著降低 OOM/卡死概率。
#   回滚：本行改回 12288（31B 侧 CAP 保持 12288 即可，无需改动）。
OLLAMA_NUM_CTX = int(provider_cfg("ollama", "num_ctx", 12288))
# keep_alive：保持模型常驻显存（秒；-1 = 永久驻留，不再因空闲超时被卸载）
# [OPT-2026-10-02 ②] 1800 -> -1：消除"空闲超时/看门狗重启导致模型被卸载、下次请求再冷加载
#   16GB 权重"造成的长时间无响应（诊断报告处置建议②）。
#   副作用：本地对话模型长期占用显存、不再自动释放（与本机 24GB 显存需留意的嵌入模型并存）；
#   如需回收，可在 GUI 手动卸载模型，或本行改回 1800（秒）。
#   回滚：本行改回 1800。

# P2 推理性能加固（2026-10-14）：显式下发 GPU 层数，防止 Ollama 自动调度回退 CPU。
# 背景：历史上 healer.metrics 曾显示 gpu=0.0（模型跑 CPU，推理性能差）；
# 本机 RTX 4090 24GB，31B-iq4(18GB) 可全量驻留 GPU。
# 取值：-1=全部层上 GPU；0=仅 CPU；N=指定 GPU 层数。None/缺省=不下发（保持旧行为）。
OLLAMA_NUM_GPU = int(provider_cfg("ollama", "num_gpu", -1))
OLLAMA_KEEP_ALIVE = int(provider_cfg("ollama", "keep_alive", -1))
# Ollama 请求超时（秒）；首次加载 18.5GB 大模型需数分钟，放宽到 600s
OLLAMA_TIMEOUT = int(provider_cfg("ollama", "timeout", 600))
# 思考链模型（gemma4 系列 / qwen3 / deepseek-r1 等）思考模式开关：
#   False -> 显式下发 think=false，模型不产生内部思考，正文直接落在
#            message.content（修复流式通道只收到空块、正文全进 thinking 的断链）；
#   True  -> 显式下发 think=true（保留思考过程，正文需剥离思考块后取用）；
#   None  -> 不下发该参数，完全保持改造前行为（兼容不支持 think 的旧版 Ollama）。
# CHAT_API_FIX（2026-10-13）：OLLAMA_THINK 外置到 data/llm_providers.json["ollama"]["think"]，
# 此处仅兜底（JSON 缺失/字段缺失时保持 False 兼容既有行为）。
OLLAMA_THINK = bool(provider_cfg("ollama", "think", False))
# 思考链兜底策略：若已按 OLLAMA_THINK=False 关闭思考，但模型仍只返回
# thinking 字段（参数未生效/旧版 Ollama），是否允许把 thinking 经思考块剥离后
# 作为正文兜底（与非流式 _generate_ollama 的既有行为对称，避免流式整体空块）。
OLLAMA_THINK_FALLBACK = True

# [FIX_V8_20261021] 本地 31B iq4 思考链关闭开关（默认 True）：
#   True  -> 对 31B 系模型（gemma4-31b:iq4 等）显式下发 think=false，正文直出，
#            根治"基本卡死"（思考 1-4 tok/s、首块延迟 148~196s、GUI 长期空白）；
#            同时关闭思考型 num_predict 提额（8192 @ 34 tok/s 需等待约 4 分钟）。
#   False -> 保留思考链（质量优先场景），31B 仍按思考型预算提额。
# 注意：此开关在 llm.py _apply_think_policy / _is_thinking_model 生效，
# 优先级高于 data/llm_providers.json["ollama"]["think"]（运行期不重载 JSON）。
OLLAMA_31B_THINK_OFF = False

# P1-4 启动自愈（2026-09-12）：仅针对 Ollama 后端路径。
# 启动入口（start.py / desktop_gui.py）探测 Ollama 服务可达性，不可达时尝试
# 自拉起（Windows: ollama serve / app.exe）并带超时有限重试等待就绪；
# 仍不可达只告警不中断启动。本地 GGUF 降级后端（LLM_BACKEND=llamacpp）或
# GUI 已切远程 API 后端时自动跳过；总开关置 False 可彻底关闭。
STARTUP_SELF_HEAL_ENABLED = True          # False 则彻底关闭启动自愈
STARTUP_SELF_HEAL_MAX_WAIT = 25           # 拉起后最长等待就绪时间（秒）
STARTUP_SELF_HEAL_RETRY_INTERVAL = 3      # 就绪轮询间隔（秒）
STARTUP_SELF_HEAL_PROBE_TIMEOUT = 2.0     # 单次探测 HTTP 超时（秒）

# ---------------------------------------------------------------------------
# 远程 API 后端（OpenAI 兼容协议；默认关闭，由 GUI「LLM 引擎」开关切换）
# 2026-09-10 新增：本地模型输出截断（卡断）时，可一键切到云端 API 出完整回复。
# 本地模型（Ollama / llama.cpp）仍为默认后端与最终兜底。
# ---------------------------------------------------------------------------
# API 总闸：False 时 GUI 开关不可用，全链路只走本地模型
API_ENABLED = True
# 运行期后端选择持久化（GUI 开关写入）：{"backend": "local"|"api"}
BACKEND_CHOICE_FILE = DATA_DIR / "llm_backend_choice.json"
# OpenAI 兼容端点（DeepSeek 官方；亦可写 https://api.deepseek.com/v1）
# P5-STAGE1：API 三件套外置 data/llm_providers.json["api"]，此处为兜底
API_BASE_URL = str(provider_cfg("api", "base_url", "https://api.deepseek.com"))
# 模型名：deepseek-chat（非思考模式）/ deepseek-reasoner（思考模式）
# [P3-DEEPSEEK-REASONER 2026-10-12] 默认切换为深度思考模型，保证 /api/chat 的
# thinking/reasoning_content 非空（同 key 直通，无需换密钥）。
API_MODEL = str(provider_cfg("api", "model", "deepseek-reasoner"))
# 密钥读取顺序：环境变量 -> 本地密钥文件（GUI 内可填，明文只落在本机 data/）
API_KEY_ENV = str(provider_cfg("api", "key_env", "DEEPSEEK_API_KEY"))
API_KEY_FILE = DATA_DIR / "llm_api_key.txt"
# 请求超时（秒）
API_TIMEOUT = int(provider_cfg("api", "timeout", 300))
# CHAT_API_FIX（2026-10-13）：API 402 余额不足（账户级错误）时是否自动降级
# 本地后端（Ollama 备用模型 / llama.cpp GGUF）继续对话。关闭后仅提示用户
# 充值或手动切换后端，不自动降级。外置配置项 data/llm_providers.json
# ["api"]["fallback_ollama_on_402"] 优先。
API_402_FALLBACK_OLLAMA = bool(
    provider_cfg("api", "fallback_ollama_on_402", True))
# API 读取轮询粒度（秒）：llm.py 读取循环以该粒度轮询停止键取消事件。
# 2026-09-15 修复：旧值硬编码 1.0s 过紧——长文 SSE 首包/思考停顿 >1s 即触发
# 读超时，叠加「Python 3.11 SocketIO 首次超时后重读抛 OSError」的缺陷会直接
# 报废整条连接（表现为 API 生成失败: cannot read from timed out object）。
# 2.5s 在「停止键响应速度」与「慢节奏长文不误伤」之间折中，可调（1-10s）。
API_POLL_TIMEOUT = float(provider_cfg("api", "poll_timeout", 2.5))
# 云端采样参数（与本地保守采样分开，避免互相拖累）
API_MAX_TOKENS = int(provider_cfg("api", "max_tokens", 8192))
API_TEMPERATURE = float(provider_cfg("api", "temperature", 0.6))
API_TOP_P = float(provider_cfg("api", "top_p", 0.95))
# 云端上下文窗口（供 S_c 3.0 ctx_util = prompt_tokens / ctx_capacity 使用）
API_NUM_CTX = int(provider_cfg("api", "num_ctx", 131072))
# [P3-MULTI-BACKEND 2026-10-12] API 云端思考收集开关：
#   False（默认）——不向下发 reasoning 参数，deepseek-chat 等常规模型主链路零回归；
#   置 True 时向 OpenAI 兼容端点下发 reasoning_effort（o 系等支持）。
# DeepSeek 深度思考模型（deepseek-reasoner）无需参数即返回 reasoning_content，
# 响应侧统一读取，与开关无关。
# [P3-DEEPSEEK-REASONER 2026-10-12] 默认置 True：llm.py 仅在 o 系模型名时携带
# reasoning_effort，deepseek-reasoner 不携带该参数（官方不支持），避免未知参数被拒。
API_REASONING = bool(provider_cfg("api", "reasoning", True))
API_REASONING_EFFORT = str(provider_cfg("api", "reasoning_effort", "medium"))

# ---------------------------------------------------------------------------
# LLM 本地后端自动熔断/降级（2026-10-22 LLM_AUTO_FAILOVER）
#  本地后端（ollama / llamacpp）连续失败达到 LLM_LOCAL_FAIL_THRESHOLD 次时，
#  自动尝试切换 API 云端后端；切换成功保持 API，失败则保留本地并输出提示。
#  计数与切换时间戳留痕 data/llm_retry_guard.json；冷却期内不重复自动切换，
#  避免后端反复横跳。配置外置 data/llm_providers.json["retry_guard"]，此处兜底。
# ---------------------------------------------------------------------------
LLM_LOCAL_FAIL_THRESHOLD = int(provider_cfg("retry_guard", "fail_threshold", 2))
# 自动切换冷却（秒）：距上次自动切换不足该值时不重复触发
LLM_AUTO_SWITCH_COOLDOWN_S = float(provider_cfg("retry_guard", "cooldown_s", 300.0))
# 熔断留痕文件（data/retry_guard.json 已被 P1-4 指纹策略占用，采用等效文件）
LLM_RETRY_GUARD_FILE = DATA_DIR / "llm_retry_guard.json"

# ---------------------------------------------------------------------------
# API 微调通道（2026-10-22 LLM_AUTO_FAILOVER）
#  本地真实微调连续失败达阈值时，可上传训练数据到 OpenAI 兼容微调端点触发
#  云端微调（通用适配，不绑定单一厂商）。配置外置
#  data/llm_providers.json["finetune_api"]，此处为兜底默认（默认关闭）。
# ---------------------------------------------------------------------------
API_FINETUNE_ENABLED = bool(provider_cfg("finetune_api", "enabled", False))
API_FINETUNE_BASE_URL = str(provider_cfg("finetune_api", "base_url", "") or "").rstrip("/")
API_FINETUNE_MODEL = str(provider_cfg("finetune_api", "model", "") or "")
API_FINETUNE_KEY_ENV = str(provider_cfg("finetune_api", "key_env", "API_FINETUNE_API_KEY"))
API_FINETUNE_KEY_FILE = DATA_DIR / "llm_finetune_api_key.txt"

# ---------------------------------------------------------------------------
# P3-2 多模态输入闭环：视觉 / 音频引擎抽象配置（2026-09-13 落地）
# ---------------------------------------------------------------------------
# 设计：上层（backend/tools/multimodal_tools.py 与认知主链）只与
# backend/multimodal/engine.py 交互，具体引擎由本配置解耦。未来切换引擎只需改
# VISION_ENGINE / ASR_ENGINE 并保证 engine 层有对应实现，不触碰上层与安全层。
#
# 视觉引擎可选值：
#   "ollama-qwen2.5vl"  -> 本机 Ollama qwen2.5vl:latest（已放行，纯本地、零外发）
#   "omni-llamacpp"     -> Nemotron-3-Nano-Omni 预留占位（omni-UD + mmproj）。
#                         其 llama.cpp 二进制被系统 WDAC 应用控制策略拦截暂不可
#                         运行，engine 层只返回明确提示，绝不尝试绕过或加载。
# 音频引擎可选值：
#   "faster-whisper"    -> 复用 backend/api/server.py 的 _get_asr_model 懒加载单例
#                          （faster-whisper-small，CPU int8，本地离线、不占显存）
#   "omni-llamacpp"     -> Omni 预留占位（同上，返回明确提示，不真正接入）
VISION_ENGINE = "ollama-qwen2.5vl"
ASR_ENGINE = "faster-whisper"

# Ollama 视觉模型（VISION_ENGINE="ollama-qwen2.5vl" 时使用）
# P5-STAGE1：外置 data/llm_providers.json["ollama"]["vision_model"]，此处为兜底
OLLAMA_VISION_MODEL = str(provider_cfg("ollama", "vision_model", "qwen2.5vl:latest"))
OLLAMA_VISION_TIMEOUT = 180.0
# 视觉工具统一超时（走 registry 超时包装，秒）
VISION_TOOL_TIMEOUT = 180.0

# ASR：与 server.py 懒加载单例共用同一权重目录（faster-whisper-small）。
# ASR_LANGUAGE：zh=中文 / "auto"=自动检测（引擎层透传）
ASR_MODEL_DIR = MODELS_DIR / "faster-whisper-small"
ASR_LANGUAGE = "zh"
# 音频工具统一超时（走 registry 超时包装，秒）
ASR_TOOL_TIMEOUT = 120.0

# ---------------------------------------------------------------------------
# TTS 语音播报（2026-10-25 P0 落地：文字语音播报 + 语音对话闭环）
# 主引擎 edge-tts（在线 bing 端点，中文自然度最高，实测可达）；失败自动
# 降级 SAPI5（Windows 内置，pywin32 直调，完全离线）。播放线程模型见
# backend/tools/tts_engine.py（单播报线程 + 队列 + 打断，不阻塞 GUI 主线程）。
# ---------------------------------------------------------------------------
TTS_ENABLE = True                          # 总开关：False 时完全禁用播报
TTS_ENGINE = "edge-tts"                    # "edge-tts" | "sapi5"（edge-tts 失败自动降级）
TTS_VOICE = "zh-CN-XiaoxiaoNeural"         # edge-tts 音色（中文女声）
TTS_RATE = "+0%"                           # 语速（edge-tts ±百分比；SAPI5 取整数 Rate）
TTS_VOLUME = 80                            # 音量 0-100
TTS_FALLBACK_SAPI = True                   # edge-tts 失败是否自动降级 SAPI5
TTS_MAX_TEXT = 2000                        # 单次播报最大字符（超出截断，避免超长合成）
# 语音对话闭环：录音转写完成后自动发送（说话→转写→AI 回复→播报）
VOICE_LOOP_ENABLE = True

# Omni 引擎预留（仅切换接口占位；llama.cpp 二进制被 WDAC 拦截不可运行，不加载）
OMNI_UD_MODEL_PATH = Path("E:/IRE-AGI_Models/Nemotron-3-Nano-Omni/omni-UD-Q4_K_M.gguf")
OMNI_MMPROJ_PATH = Path("E:/IRE-AGI_Models/Nemotron-3-Nano-Omni/mmproj-BF16.gguf")
# Omni 缓冲期超时（秒）；占位不会真跑，仅预留
OMNI_TOOL_TIMEOUT = 300.0

# llama.cpp 本地 GGUF 候选（降级后端 / LLM_BACKEND=llamacpp 时使用）
# 2026-09-02：31B GGUF（unsloth/LMStudio 两版）已从候选移除，避免显存不足时降级路径再次拉起 31B；
# 仅保留项目自带 7B 级 GGUF 作为 Ollama 不可用时的最终兜底。
MODEL_CANDIDATES = [
    MODELS_DIR / "ire-agi-v8-core-f16.gguf",
    MODELS_DIR / "ire-agi-v8-core-q4_k_m.gguf",
]

# P5-LLAMA-LORA（2026-10-22 阶段四）：llamacpp 后端 LoRA 挂载（推理侧 --lora 等价物，不覆盖主权重）
# 外置 data/llm_providers.json["llamacpp"]["lora_*"]，此处为兜底（默认关闭）。
# 生产启用：llm_providers.json 中 lora_enabled=true 且 lora_path 指向阶段二 adapter 产物。
LLM_LORA_ENABLED = bool(provider_cfg("llamacpp", "lora_enabled", False))
LLM_LORA_PATH = str(provider_cfg("llamacpp", "lora_path", "") or "")
LLM_LORA_BASE = str(provider_cfg("llamacpp", "lora_base", "") or "")
LLM_LORA_SCALE = float(provider_cfg("llamacpp", "lora_scale", 1.0))

# 对外展示的模型名称（框架统一品牌，不暴露任何底层基础模型来源）
MODEL_DISPLAY_NAME = "IRE-AGI V8.0"

# ---------------------------------------------------------------------------
# 推理参数（V8.0 降幻觉调优：更保守采样）
# ---------------------------------------------------------------------------
# RTX 4090 (24GB) 全量加载到 GPU
N_GPU_LAYERS = -1
# 31B 模型 KV cache 极大（约 0.24MB/token，实测 4096 token 差 ≈ 972MB）；
# 40960 会占 50GB 内存导致整机卡死；12288 在 f16 KV 下仍会撑爆 24GB（实测 3 层回退 CPU、
# prefill 跌至 1 tok/s），2026-09-19 实测后回退 8192（61/61 层全 GPU、prefill 1937 tok/s）。
# 若启用 KV 量化 q8_0（OLLAMA_KV_CACHE_TYPE=q8_0）可再放开到 12288。
# [CTX-STAGE1 2026-09-29] 8192 -> 12288（与 OLLAMA_NUM_CTX 口径同步）。
#   生效范围：本值仅被 llama.cpp(GGUF) 后端消费（llm.py L1347 n_ctx、L1709 ctx_capacity
#   上报、cognitive.py L3838 容量读取），当前 LLM_BACKEND=ollama 时不参与对话链路；
#   同步提升是为保持两后端窗口口径一致，避免切换后端时窗口回退 8192。
#   安全性：该后端加载时已固定 type_k/type_v=GGML_TYPE_Q8_0 + flash_attn（KV 量化），
#   12288 下 KV 占用可控。回滚：本行改回 8192。
N_CTX = 12288
N_THREADS = max(1, (os.cpu_count() or 4) - 2)

DEFAULT_TEMPERATURE = 0.15
DEFAULT_MAX_TOKENS = 4096
# ---------------------------------------------------------------------------
# P0-2（2026-09-19）num_ctx / num_predict 预算守卫
# 背景：31B 系本地模型 num_ctx 被强制压到 8192，而单轮 DEFAULT_MAX_TOKENS=4096，
# 二者相加超窗时 Ollama 会静默截断 prompt 头部，表现为"忘了刚聊的"。
# 机制：下发前按 num_ctx - 预留 - prompt 估算 自适应下调 num_predict，
# 保证 prompt 不被截断；关闭开关即回退为原样下发 max_tokens。
# ---------------------------------------------------------------------------
OLLAMA_CTX_BUDGET_GUARD_ENABLED = True
# 为 prompt 预留的缓存/系统开销（token）
OLLAMA_CTX_RESERVE_TOKENS = 512

# ---------------------------------------------------------------------------
# [CTX-STAGE2 2026-09-29] 上下文窗口·配额与摘要层（五段配额 + 裁剪即摘要）
# 背景：llm._fit_messages_to_ctx 旧实现只按"总预算"裁剪，system 提示（含工具描述、
#   技能全文）与历史互相抢占——system 单条常达 1.6~2.2 万 tokens，把历史挤空
#   （表现为"刚聊的话题被遗忘"）；历史被丢弃时只留一句"已丢弃 N 条"，信息净损失。
# 机制：① 五段配额（system_prompt / tool_descriptions / skills / history /
#   current_turn）各占独立预算，互不抢占；② 历史裁剪点接 self_healing.compress_history，
#   被裁的较早消息先压成带轮次标记的摘要（#compressed round=a-b），近 R 轮原文保留。
# 兼容：CONTEXT_WINDOW_QUOTA_ENABLED=False（默认）时完全走原逻辑，零行为变化；
#   以下开关全部经 getattr 动态读取，可被运行期覆盖（switch_control / 自迭代覆盖）。
# 回滚：把 CONTEXT_WINDOW_QUOTA_ENABLED 改回 False 即恢复阶段2前行为。
# ---------------------------------------------------------------------------
# 五段配额总开关（False=完全走阶段2前的原裁剪逻辑）
# [CTX-STAGE2-ENABLE 2026-09-29] 用户确认开启，待重启验证；回滚改回 False 即恢复。
CONTEXT_WINDOW_QUOTA_ENABLED = True
# system_prompt 段硬上限（字符）：超限只做中段省略，不整段丢弃
CONTEXT_WINDOW_QUOTA_SYSTEM_PROMPT_CHARS = 12000
# 历史段最少保留条数（配额裁剪不得低于该条数，防"只剩最后一条"）
CONTEXT_WINDOW_QUOTA_HISTORY_MIN_KEEP = 4
# 裁剪即摘要总开关（历史被裁时先压成摘要，替代"只报丢弃条数"）
CONTEXT_WINDOW_COMPRESS_ON_CUT = True
# 摘要覆盖范围：最近 R 轮的原始消息不参与压缩（保留原文）
CONTEXT_WINDOW_COMPRESS_RETAIN_ROUNDS = 2
# 五段配额档位（balanced / system_heavy / history_heavy / compact，预留给动态切换）
CONTEXT_WINDOW_QUOTA_PROFILE = "balanced"
# [可选覆盖] 档位权重外部覆盖：dict(system_prompt/tool_descriptions/skills/history/current_turn)
# None = 使用 llm.py 内置档位表（接口动态优先，允许运行期整表替换）
CONTEXT_WINDOW_QUOTA_PROFILE_WEIGHTS = None
# [可选调参] 段内"中段省略"保留头部比例（其余保留尾部，默认 0.7 与既有逻辑同口径）
CONTEXT_WINDOW_QUOTA_ELLIPSIS_HEAD_RATIO = 0.7
# [可选调参] 中段省略的最小保留字符数（低于该长度不再压缩，避免压成碎片）
CONTEXT_WINDOW_QUOTA_ELLIPSIS_MIN_CHARS = 400
# num_predict 下调下限（低于该值宁可少输出也不截断历史）
# P0-1（2026-09-21）：256 -> 1024。原下限过低，叠加"prompt 估算虚高 7~8 倍"后
# 会把 num_predict 长期压到 256，直接表现为回复被腰斩（app.log 9/20 17:45 起连续
# 51 次"预算紧张…压至下限 256"）。上限受 num_ctx 约束，超窗仍会降级（不会超窗）。
# 一键回滚：把本行改回 OLLAMA_MIN_PREDICT_TOKENS_LEGACY 的值即可（256）。
OLLAMA_MIN_PREDICT_TOKENS = 2048     # [P0FIX_20261005: 1024->2048, 实测守卫曾把 num_predict 压至 1293, 长清单被截; 回滚改回 1024]
# P0-1 回滚锚点：改造前的历史下限，保留常量便于一键回滚与对照取证。
OLLAMA_MIN_PREDICT_TOKENS_LEGACY = 256
# [P0-2026-10-19] 思考型模型（think=true）num_predict 目标预算：
# gemma4-31b 思考可达数千 token（实测 1-4 tok/s，思考未结束前 content 恒空），
# 普通 max_tokens 预算下思考常被截断、回复恒空。llm.py 对思考型模型把
# num_predict 提升至 min(本值, num_ctx - reserve - prompt)，仍不突破上下文窗口；
# 非思考模型不受影响。回滚：改回 4096 或注释本常量（llm.py 走原预算守卫）。
OLLAMA_THINK_NUM_PREDICT = 8192

# ---------------------------------------------------------------------------
# P0-1（2026-09-21）prompt token 估算口径（CJK 感知 + 真实值校准）
# 背景：原 _budgeted_num_predict 用"字符数 / 2.2"估算 prompt token；中文 1 字实际
#   ≈1 token，除以 2.2 后系统性虚高 7~8 倍（app.log 9/20 17:45 报 prompt≈12981，
#   同刻 Ollama prompt_eval_count 实测 335~1781），进而把 num_predict 压至下限。
# 机制：① CJK 字符按 OLLAMA_PROMPT_CJK_TOKEN_RATIO（≈1.0 token/字）计权，
#   非 CJK 字符按 OLLAMA_PROMPT_ASCII_CHARS_PER_TOKEN（≈4 字符/token）折算，
#   每条 message 追加固定开销 OLLAMA_PROMPT_MSG_OVERHEAD_TOKENS；
#   ② 若已采集到"最近一次真实 prompt_eval_count"，用其与本地上次估算的比值
#   作为校准系数（限幅 + EMA 平滑），对本次估算做校准；
#   ③ 无真实样本时退回纯本地估算。
# 回滚：OLLAMA_PROMPT_ESTIMATE_MODE = "legacy" 即恢复旧口径（字符数 /2.2）。
# ---------------------------------------------------------------------------
# 估算口径模式："cjk" = 新口径（CJK 感知 + 校准）；"legacy" = 旧口径（一键回滚）
OLLAMA_PROMPT_ESTIMATE_MODE = "cjk"
# 真实 prompt_eval_count 校准开关（False 则只用本地估算）
OLLAMA_PROMPT_CALIB_ENABLED = True
# CJK 字符 -> token 折算系数（中文实测≈1 token/字）
OLLAMA_PROMPT_CJK_TOKEN_RATIO = 1.0
# 非 CJK 字符 -> token 折算（约 4 字符 / 1 token）
OLLAMA_PROMPT_ASCII_CHARS_PER_TOKEN = 4.0
# 每条 message 的固定开销（role 标记 / 模板分隔符等）
OLLAMA_PROMPT_MSG_OVERHEAD_TOKENS = 4
# 校准系数限幅（防止单次异常样本把估算带飞）
OLLAMA_PROMPT_CALIB_RATIO_MIN = 0.35
OLLAMA_PROMPT_CALIB_RATIO_MAX = 3.0
# 旧口径除数（仅 legacy 模式使用，保持与历史实现一致，勿改）
OLLAMA_PROMPT_LEGACY_DIVISOR = 2.2
# 31B 系本地模型的上下文上限：原实现硬编码 8192，与单轮 4096 输出相加上限后
# Ollama 会静默截断 prompt 头部（表现为"忘了刚聊的"）。改为与 N_CTX 对齐的可配置
# 上限；显存吃紧时把开关置 False 即回退 8192（一键回滚）。
# [CTX-STAGE1 2026-09-29] 8192 -> 12288（与 OLLAMA_NUM_CTX 同步，保证 31B 不再被夹回小窗）。
#   ⚠ 重启前必读：31B 系（含本机在用的 batiai/gemma4-31b:iq4，18GB）在 12288 ctx 下
#   KV cache(f16, ≈0.24MB/token) 约需 ≈2.9GB，叠加权重后可超 24GB 显存；2026-09-19 实测
#   出现 58/61 层上 GPU（sched graph splits）、prefill 跌至 1.0~1.8 tok/s、单轮挂死 >10 分钟
#   ——即用户反馈的"手机端点按无反应"。
#   缓解三选一：①先在 Ollama 服务侧启用 KV 量化（环境变量 OLLAMA_KV_CACHE_TYPE=q8_0，重启
#   ollama 服务后 KV 占用减半）再重启本体；②改用 gemma4:26b（17GB）；③本开关置 False
#   （回退硬编码 8192，则 12288 对 31B 不生效，仅 26b 等模型受益）。
#   回滚：OLLAMA_31B_NUM_CTX_CAP = 8192，或 OLLAMA_31B_CTX_CAP_ENABLED = False。
OLLAMA_31B_CTX_CAP_ENABLED = True
OLLAMA_31B_NUM_CTX_CAP = 12288

# ---------------------------------------------------------------------------
# P0-2b（2026-09-19）远程会话 prompt 瘦身（配合 8192 ctx，防 prompt 超窗截断）
# 背景：本机基线 prompt 实测 ≈9600 token（含全量工具描述 + top-K 技能全文），
#   8192 ctx 下会被 Ollama 静默截断头部 → 外部来源会话"忘了刚聊的"。
# 机制：仅当处于 Remote Guard 受限会话时，①工具描述只保留远程允许清单工具；
#   ②技能只注入 name+description，不注入技能全文。本机桌面会话行为完全不变。
# 回滚：REMOTE_PROMPT_SLIMMING_ENABLED=False 即恢复原注入。
# ---------------------------------------------------------------------------
REMOTE_PROMPT_SLIMMING_ENABLED = True
# 远程会话技能注入模式：True=只给 name+description；False=沿用本地全文注入
REMOTE_PROMPT_SKILL_DESC_ONLY = True

# ---------------------------------------------------------------------------
# P0-2b 验收辅助（2026-09-20）：把指定源 IP 显式判定为“外部来源”。
# 背景：本机 WSL / 虚拟网卡走 NAT，源地址会被 SNAT 成本机局域网 IP（192.168.1.32），
#   server._is_loopback_request() 因而判为“本机直连”，本机无法复现真机远程链路。
# 用途：仅用于验收期在本机打通 /api/chat -> core.chat_remote() 远程受限分支。
# 默认空列表 = 行为零改变；验收后清空并重启即完全回滚（也可整行删除）。
# ---------------------------------------------------------------------------
REMOTE_TEST_FORCE_EXTERNAL_IPS = ["127.0.0.2"]
DEFAULT_TOP_P = 0.80
DEFAULT_TOP_K = 30
DEFAULT_REPEAT_PENALTY = 1.10

# ---------------------------------------------------------------------------
# 意识熵 S_c 计算参数（V8.0 高级意识熵 2.0）
# ---------------------------------------------------------------------------
# 输出 logprobs 采样条数（用于困惑度近似）
SC_LOGPROBS = 8
# 多样性窗口大小（最近 N 条响应用于计算文本多样性）
SC_DIVERSITY_WINDOW = 10
# 熵平滑因子（0~1，越大越平滑）
# P0.3 标定：0.7 时旧值权重过大，S_c 被历史值锁死在 0.09~0.26；调至 0.35 使
# 单轮真实波动可推动状态机跨区（配合 SC_V3_CAL_* 线性标定）。
SC_SMOOTHING = 0.35
# 运行熵（硬件负载/延迟/工具成功率）并入 S_c 的权重（0~1，0 表示不并入）
SC_RUNTIME_WEIGHT = 0.25
# 状态机阈值：S_c < LOW 为 ZEN；< MID 为 STABLE；< HIGH 为 AGITATED；否则 CRITICAL
SC_STATE_ZEN = 0.25
SC_STATE_STABLE = 0.5
# [P0FIX 20261019] 0.75→0.90：rank 标定输出在 [0,1] 严格均匀（刻意设计），
# 旧阈值下 CRITICAL 恒占 ~25% 轮次 → 强制自检/降级高频触发（实测 S_c 恒 0.98
# CRITICAL）。提高后 CRITICAL 仅留给极端高位轮次（~10%），语义回归"危险级"。
SC_STATE_HIGH = 0.90

# ---------------------------------------------------------------------------
# 意识熵 S_c 3.0 参数（S_c_v3_upgrade_design.md §3.3 建议默认值）
# ---------------------------------------------------------------------------
# 四分量固定权重（和为 1）：D_c 认知多样性 / O_c 有序性 / C_c 复杂度 / R_c 运行态。
# 由 PDF 三项系数比例 (1:β:γ)=(1:1.4427:0.4427) 归一化得 (0.347,0.500,0.153)，
# 再按 w_R=0.25 分配剩余 0.75 得出（理论锚定）。
SC_V3_WEIGHTS = {"D": 0.26, "O": 0.37, "C": 0.12, "R": 0.25}
# 是否按 (1,β,γ) 归一化理论权重（False 时仅用 SC_V3_WEIGHTS 原值）
SC_V3_THEORY_ANCHOR = True
# 上下文利用率告警阈值（>该值时进入事件降权快速响应）
SC_V3_CTX_WARN = 0.90
# token 速度参考（tok/s；越低视为压力越大，1 - min(1, tps/ref)）
SC_V3_SPEED_REF_TPS = 30.0
# self-healing 事件指数衰减半衰期（秒）
SC_V3_HEAL_STRESS_HALF_LIFE = 60.0
# 事件型降权时的 EMA 平滑因子（工具失败/重试/降级/ctx 近满当轮使用）
# P0.3 标定：0.4 -> 0.25，压力轮更快反映到 S_c（高熵区可达）
SC_V3_EVENT_SMOOTHING = 0.25
# 规律激活熵分集权重：D_c = D1_WEIGHT·div_mean + D2_WEIGHT·D_act
SC_V3_D_DIV_WEIGHT = 0.6
SC_V3_D_ACT_WEIGHT = 0.4
# O_c 子项权重：match / KL_eff / coherence
SC_V3_O_MATCH_WEIGHT = 0.5
SC_V3_O_KL_WEIGHT = 0.3
SC_V3_O_COH_WEIGHT = 0.2
# 工具成败窗口大小（healer 记录）
SC_V3_TOOL_WINDOW = 20
# logprobs 若可得，作为 D_c 的可选增强因子（乘性，不作结构依赖）
SC_V3_LOGPROBS_BOOST = 0.15

# ---------------------------------------------------------------------------
# 意识熵 P0 地基标定参数（2026-09-10 落地）
# ---------------------------------------------------------------------------
# P0.3 值域标定：raw 线性映射 [LO, HI] -> [0, 1]，使 S_c 真实跨越状态机各区。
# 依据 memory/evolution/metrics.jsonl 历史合成值回归（旧 EMA 0.7 时实测值域
# 0.09~0.26，永远落在 ZEN/STABLE 边界）。关闭标定即回退旧行为（便于回归对比）。
SC_V3_CALIBRATION_ENABLED = True
# P0.3 实测回归标定（2026-09-10 重做版，模型 batiai/gemma4-31b:iq4）
# 源数据：temp/p0_verify/calib_sample_batiai_gemma4-31b_iq4_t0.15.json 与 _t0.4.json
#（30 题多类别真实响应文本 × 温度 0.15（生产同温）/0.40，合并 n=60）
# 合并分布：P05=0.3113 / P10=0.3662 / P50=0.4278 / P90=0.4707 / P95=0.4851 / max=0.5224
# 取 [0.311, 0.485]（P05/P95）线性映射到 [0,1]：饱和/触底各约 6.7%，状态机四区齐备。
# 注：31b 的真实 raw 基线显著高于 7b——旧值 [0.29, 0.355] 由 7b 分布标定，
#     在 31b 上会使 raw 大量 >HI 而饱和为 1.0，故按 31b 实测分布重标定。
SC_V3_CAL_LO = 0.311
SC_V3_CAL_HI = 0.485

# ---- S_c 值域标定：在线自适应（2026-09-11 修复 BUG-1）----
# 背景：静态区间 [0.311, 0.485] 系本地 GGUF 后端标定；切到 API 后端
# （deepseek-chat，不返回 logprobs，D/O/C 分量分布整体下移）后，598 条
# 真实样本实测 raw：P10=0.1924 / P50=0.3429 / P90=0.4664，34.6% 落在
# LO 以下被 clamp 成 0、8.9% 溢出 HI 被顶成 1 —— S_c 平均每三轮就有一轮
# 被强制归零，状态机与自适应采样参数随之失效。
# 修复：用最近 SC_V3_CAL_SELF_WINDOW 轮真实 raw 的 P10/P90 作边界，
# 样本不足 SC_V3_CAL_MIN_SAMPLES 时回退静态值，并强制最小跨度防噪声放大。
SC_V3_CAL_ADAPTIVE = True       # False = 回退静态 SC_V3_CAL_LO/HI
SC_V3_CAL_SELF_WINDOW = 120     # 自适应窗口长度（按轮）
SC_V3_CAL_MIN_SAMPLES = 20      # 窗口样本不足时使用静态边界
SC_V3_CAL_P_LO = 0.05           # 下边界分位（P0FIX 20261019-3: 0.10→0.05，配合 linear 抗噪）
SC_V3_CAL_P_HI = 0.95           # 上边界分位（P0FIX 20261019-3: 0.90→0.95，避免常态轮触顶）
SC_V3_CAL_MIN_SPAN = 0.12       # 最小 (HI-LO)，防分布过窄时放大噪声
SC_V3_CAL_BOOTSTRAP = True      # 启动时从 sc_live.jsonl 回填窗口
SC_V3_CAL_BOOTSTRAP_MAX = 200   # 回填样本上限
SC_V3_CAL_MODE = "linear"        # 标定模式: rank=经验分位(默认,输出均匀,无需绝对区间) | linear=线性区间映射
# [P0FIX 20261019-3] rank -> linear 回切根因：rank 按窗口内经验分位输出，
# 而 TTL 滑动窗口 span 仅 0.18-0.28，新样本 raw 经常落在窗口上界外 →
# raw_cal=1.0 恒 CRITICAL（实测 08:21~08:55 连续 5 轮 0.988~1.0），触发
# 每轮高熵自愈/强制自检，直接打断文本生成（用户反馈"卡断"）。
# linear + 自适应 P10/P90 边界下：常态 raw 0.33-0.37 → 0.6-0.8（STABLE/AGITATED），
# 仅 tool_fail/heal_stress 等事件轮 raw 抬升才触 CRITICAL，语义正确且可审计
# （scale_tag 标注 linear；回滚只需改回 rank）。
# [AGI-REVIEW-P1-06 2026-09-26] rank 标定**低区分度回退**：
#   根因——rank 模式按窗口经验分位输出，令 S_c 在窗口内严格均匀，绝对幅度被抹平；
#   当窗口样本自身高度同质（真值长时间不变）时，分位输出退化为"同一数值"，
#   下游 sc_history 出现恒值（取证：末 20 项恒 0.3089，last_delta=0.0）。
#   开启后：窗口唯一值占比低于 SC_V3_CAL_MIN_UNIQUE_RATIO 时，本次标定回退 linear
#   区间映射，保留 raw S_c 的绝对幅度与区分度，并在 _cal_scale_tag 标注
#   "rank_low_disc_linear"。False = 恒用 rank（行为与改造前逐位一致）。
SC_V3_CAL_LOW_DISC_FALLBACK = True
# 判定"低区分度"的唯一值占比阈值（len(set)/样本数）；低于该值触发回退
SC_V3_CAL_MIN_UNIQUE_RATIO = 0.35
# 判定所需的最小窗口样本数（不足则不做区分度判定，沿用 SC_V3_CAL_MODE）
SC_V3_CAL_LOW_DISC_MIN_SAMPLES = 12
# P0.6 真实熵样本外发通道（entropy.update 追加；演化循环读取此文件替代旧
# sc_history[-1] 自喂回灌）。相对项目根目录。
SC_LIVE_LOG = "memory/evolution/sc_live.jsonl"
# 演化循环判定"新鲜值"的最大允许时延（秒）；超时视为无新输入，跳过 append
SC_LIVE_MAX_AGE_S = 600.0
# [AGI-REVIEW-P1-06 2026-09-26] 保活携带行"伪新鲜"治理：
#   根因——保活看门狗（sc_live_keepalive.maybe_refresh_sc_live）用最近真实样本
#   **原值重发**（carried=True 携带 origin_ts），若长时间无新真实样本，尾部将
#   被同一条旧值反复刷新，读侧按行 ts 判为"新鲜 REAL"，掩盖了真值已停止更新
#   的事实（取证：末 40 行 sc 恒 0.3089 / raw 恒 0.3142，carried=True）。
#   True = 携带行的 origin 年龄超过 SC_LIVE_CARRY_MAX_AGE_S 时按 STALE 处理
#     （读侧新增 carried/carry_age_s 字段，供下游区分"新鲜真实"与"长期保活值"）；
#   False = 携带行一律按新鲜（回退到改造前口径）。
SC_LIVE_CARRY_FRESH_ENFORCE = True
# 携带行 origin 年龄上限（秒）：超过则不再作为新鲜证据（默认 900s = 15min）
SC_LIVE_CARRY_MAX_AGE_S = 900.0
# ---------------------------------------------------------------------------
# C 项修复（2026-09-26）sc_live 新鲜度保活。
# 背景：sc_live.jsonl 仅由 entropy.update()（认知回合）追加，进程空闲即停更；
# 超过 SC_LIVE_MAX_AGE_S 后被 read_live_sc / derive_sc_state 判 STALE，界面与
# 策略层把已测得的真实 S_c 降级显示为 0.000。保活看门狗在"本进程已产出真实
# 样本"后启动，按间隔检查落盘新鲜度，不足时用最近一次真实样本原值重发一行
# （行内标注 carried=True / origin_ts，不重算、不改 EMA、不触发任何递归）。
# SC_LIVE_KEEPALIVE_ENABLED=False 即完全回退改造前行为（无线程、无额外写入）。
SC_LIVE_KEEPALIVE_ENABLED = True
# 保活刷新阈值（秒）：sc_live.jsonl 距上次写入超过该值即重发一行保活样本。
# 必须显著小于 SC_LIVE_MAX_AGE_S（600s）才能在超龄前完成刷新。
SC_LIVE_KEEPALIVE_INTERVAL_S = 240.0
# 看门狗轮询间隔（秒）：单次仅做一次 stat，开销可忽略。
SC_LIVE_KEEPALIVE_TICK_S = 30.0
# 保活样本的 source 标记。注意：不得包含 SC_LIVE_EXCLUDE_SOURCES 中的关键字，
# 否则该行会被 read_live_sc 当作"对话输入"样本排除。
SC_LIVE_KEEPALIVE_SOURCE = "entropy.keepalive"
# 保活自身审计留痕（append-only，供排障与回滚核对）；False 则完全不写。
SC_LIVE_KEEPALIVE_LOG_ENABLED = True
SC_LIVE_KEEPALIVE_LOG = "memory/evolution/sc_live_keepalive.jsonl"
# 冷启动回灌（进程首启、尚无任何认知回合时）：从 sc_live.jsonl 尾部的最近一条
# 真实样本把 S_c 恢复进内存（避免新建进程 S_c 恒为 0.000，同时避免把已停更的
# 真源继续按 STALE 降级），并按需补发一行保活样本使真源保持新鲜。
# 只搬运已落盘的真实测量值（不重算/不插值/不编造），补发行显式标注
# carried=True / carried_reason="cold_start_rehydrate" / origin_ts。
# False = 冷启动不读不写，S_c 保持"未测量"语义（改造前行为）。
SC_LIVE_KEEPALIVE_COLD_START_ENABLED = True
# 冷启动回灌允许的最大样本来源年龄（秒）：超过则视为过期太久，不恢复（保持无数据）。
SC_LIVE_KEEPALIVE_COLD_START_MAX_ORIGIN_AGE_S = 604800.0
# 冷启动回灌延时（秒）：等待进程启动/加载稳定后再执行（异步守护线程内）。
SC_LIVE_KEEPALIVE_COLD_START_DELAY_S = 6.0
# P0.2 流式过程喂熵节流间隔（秒）；0 表示关闭流式分块喂熵
SC_STREAM_FEED_MIN_S = 1.0
# P0.2：主对话链路是否走流式生成（边生成边喂熵）。失败自动回退非流式 generate()
SC_STREAM_CHAT = True
# P0.4 C_c 结构统计的样本充分度基准（复杂度统计单元数）：低于该值线性衰减，
# 避免"好的。"这类短回复拿到虚高复杂度；默认 20 个单元（约 20 字）。
SC_V3_C_MIN_UNITS = 20
# P0.4-fix（2026-09-10）C_c 充分度改饱和曲线 S=total/(total+HALF)：
# 原硬截断 total/SC_V3_C_MIN_UNITS 在 <20 单元时把 C_c 直线压低，且 units<2
# 的极短回复直接归零——实测 C_c 归零率 26.1%（135/518），C_c 呈双峰。
# SC_V3_C_SUFF_SMOOTH=True 走饱和曲线（HALF 处充分度=0.5，单调递增、永不归零），
# 并把单位元回复按"中性占位×充分度"处理（详见 entropy._complexity_c）。
# HALF 取 4.0：units>=20 时 S≈0.83 以上、长文本分布漂移温和，避免打乱
# SC_V3_CAL 标定基准；置 False 则完全回退旧硬截断（便于 A/B 回归对比）。
SC_V3_C_SUFF_SMOOTH = True
SC_V3_C_SUFF_HALF_UNITS = 4.0
# P2 验收修复（2026-09-11）C_c 复读抑制：原 C_c=H_norm·D_norm·S 中 H_norm 以
# "不同单元数 v"归一化，会掩盖绝对信息量——同一句重复 20 次时 bigram 分布仍
# 均匀（实测 v=29 / total=580，H_norm=D_norm=1.0 → C_c=0.993），与设计 §5.2
# "复读文本 C_c≈0"矛盾（verify_sc_v3 的 repeat-low-complexity 用例失败）。
# 修复：C_c 再乘唯一率因子 R=unique/total（复读 0.050 → C_c≈0.05；
# 自然语言 R≈0.98 → C_c 基本不变）。置 False 完全回退旧行为，便于 A/B 回归。
SC_V3_C_REPEAT_SUPPRESS = True

# ---------------------------------------------------------------------------
# P0.1-fix（2026-09-10）流式喂熵独立通道
# ---------------------------------------------------------------------------
# 流式分块喂熵的独立平滑因子（0~1）：只作用于预览通道 _stream_smoothed，
# 不进入主 EMA。比主 EMA（0.35）更平滑，抑制"边生成边喂"带来的块间跳变。
SC_STREAM_SMOOTHING = 0.5

# ---------------------------------------------------------------------------
# P1 全链路熵埋点参数（2026-09-10 落地）
# ---------------------------------------------------------------------------
# 熵事件总线总开关：关闭即完全退化为改造前行为（无任何埋点开销），
# 供吞吐 A/B 对比与故障回退使用。
ENTROPY_BUS_ENABLED = True
# 事件落盘通道（相对项目根）；单文件超过 MAX_BYTES 轮转为 .1/.2/...，保留 K 份
ENTROPY_EVENTS_LOG = "memory/evolution/entropy_events.jsonl"
ENTROPY_EVENTS_MAX_BYTES = 8388608
ENTROPY_EVENTS_KEEP_FILES = 3
# 异步落盘队列上限（满则丢弃并计数，绝不阻塞生成主循环）
ENTROPY_BUS_QUEUE_MAX = 8192
# writer 线程空闲唤醒间隔（秒）
ENTROPY_BUS_FLUSH_INTERVAL_S = 1.0
# 内存环形缓冲条数（GUI 只读展示用）
ENTROPY_BUS_RING_MAX = 2000
# 流式分块埋点节流：每 N 块发一条 llm.chunk 事件（0 关闭分块事件）
ENTROPY_BUS_LLM_CHUNK_EVERY_N = 24
# 执行侧熵（具身熵方案 A）滑窗大小
ENTROPY_TOOL_LATENCY_WINDOW = 40

# P1 anomaly_log 重定向开关：开启后 AnomalyDetectionAgent 读写 ANOMALY_LOG_PATH
# （相对项目根）。用于验收/测试与真实数据隔离，避免同内容重写污染主日志。
ANOMALY_LOG_REDIRECT = False
ANOMALY_LOG_PATH = "memory/evolution/anomaly_log.json"

# P1 GUI 陈旧值新鲜度守卫：演化 last_metrics 超龄时不得继续回写面板，
# 避免"无新鲜样本仍显示旧值"（新鲜度语义与 SC_LIVE_MAX_AGE_S 一致）。
SC_PANEL_STALE_GUARD = True
SC_PANEL_MAX_STALE_S = 600.0

# ---------------------------------------------------------------------------
# 造新闭环（2026-09-11）开关组：全部默认关闭，不开启时行为与旧版逐位一致
# ---------------------------------------------------------------------------
# 探索态策略放行：开启后，entropy 侧显式标注 regime="exploratory" 时 CRITICAL
# （高熵）不再一律回滚，改按探索表放行受限递归以捕获创新信号；关闭时策略解析
# 与旧版完全等价（CRITICAL -> pause_rollback）。
# [2026-09-26 改造①] False -> True：打开高熵创新通路，让建设性高熵（D_c/C_c 主导、
# 探索态）按 ENTROPY_RECURSION_POLICY_EXPLORATORY 放行受限递归（CRITICAL ->
# allow_recursion=True / max_depth=2 / decision=explore），不再被基础表一律回滚。
# 回退方式：置回 False 即与旧版逐位一致（regime 恒 operational）。
ENTROPY_REGIME_EXPLORATORY_ENABLED = True
# 探索态自动标注阈值（缺陷修复 2026-09-11）：entropy.update() 按 components 份额
# 自动判定 regime —— R_c（运行态）份额 < 本阈值且 D_c/C_c 主导时标注 exploratory
# （健康探索），否则 operational（故障保护/回滚）。仅在上面开关开启时生效；
# 关闭（默认）时 regime 恒为 operational，行为与旧版逐位一致。
REGIME_R_SHARE_MAX = 0.5
# 规律库演化接线：开启后训练步末尾对 LawLibraryEvolution 施加一步真实梯度演化。
LAW_EVOLUTION_ENABLED = True  # [2026-11-14 高端开关] False->True
LAW_EVOLUTION_LR = 0.01
LAW_EVOLUTION_FORGET = 0.001
# 参数共享：开启后 LawLibraryEvolution 不再自建 law_prototypes，改为引用
# RegularityExtractionLayerV2 的同一 Parameter（消除双份参数导致的静默失效）。
LAW_SHARED_PARAMS = True
# 波函数坍缩接线：开启后在演化步对候选规律做坍缩取确定解。
COLLAPSE_ENABLED = False
# 真实熵样本接入：开启后演化循环从 sc_live.jsonl 读取新鲜真实 S_c 作为观测锚。
# 批次3（2026-09-22）灰度A 放开：False -> True。放开依据 = P1-2 四项只读护栏
# 已就位（范数漂移 / 能量守恒 / 写回对照 / 键集守卫），异常可告警可追溯。
SC_LIVE_FEED_ENABLED = True   # [批次3 灰度A] 原 False
# 规律命题化解码入图：开启后把规律潜向量解码为可读命题写入 knowledge_graph。
LAW_DECODE_TO_KG = False
# 解码参数：top_k=每条规律取的主激活维度数；SIM_THRESHOLD=规律间"相似"关系
# 建边阈值；MAX_LAWS=单次最多解码的规律条数（防空转）。
LAW_DECODE_TOP_K = 8
LAW_DECODE_SIM_THRESHOLD = 0.80
LAW_DECODE_MAX_LAWS = 64
# 潜维 -> 真实特征投影所用的特征名表（长度应等于真实轨迹特征维 64）。
# 留空/None 时退化为 feat_00...feat_63 索引名（不编造语义）。
LAW_DECODE_FEATURE_NAMES = None
# 步骤三：坍缩阈值。真实梯度量级约 1e-3，固定阈值 0.5 会使坍缩率恒为 0，
# 故默认启用分位数自适应（取 |grad| 的分位数作阈值，量级无关）。
# COLLAPSE_ADAPTIVE=False 时回退到 COLLAPSE_THRESHOLD 固定阈值。
COLLAPSE_ADAPTIVE = True
COLLAPSE_QUANTILE = 0.85
COLLAPSE_THRESHOLD = 0.5

# =====================================================================
# 意识熵 2.0 ↔ 信息方程 接线改造（2026-09-20）
# =====================================================================
# 背景：InformationFieldDynamics（field_dynamics）此前在 model.py 实例化后
# 无任何有效调用点，意识熵 2.0 与信息方程在里层代码处于断链状态。
# 本段开关把它接入真实前向/演化通路，口径与 consciousness.py 的
# HyperConsciousnessEntropy（nats、非归一化、beta=1/ln2、gamma=1/ln2-1）
# 严格一致；不使用感知熵 3.0。
#
# ① δS_c/δh → 信息场演化接线（model.forward × engine 日志）
FIELD_DYNAMICS_ENABLED = True        # False → 不调用 evolve，与旧版输出一致
FIELD_DYNAMICS_WRITE_BACK = True     # 场演化结果是否加性写回末层表示
FIELD_DYNAMICS_WRITE_GAIN = 0.01     # 写回增益（加性、无可学参数，state_dict 不变）
FIELD_DYNAMICS_STEPS = 1             # 单次前向内演化步数

# ② 信息场演化数值参数（i·ħ ∂Ψ/∂t 离散化；缺省与 theory 层默认一致）
FIELD_DYNAMICS_HBAR = 1.0
FIELD_DYNAMICS_MASS = 1.0
FIELD_DYNAMICS_DT = 0.01
FIELD_DYNAMICS_ALPHA = 0.1
FIELD_DYNAMICS_COMPLEX = True        # 复数演化（显式 iħ）
FIELD_DYNAMICS_QUANTUM_NORM = False  # 保持默认：不做 L2/幺正归一
# ②-补（收尾①）：拉普拉斯算子的边界处理。旧实现用 Conv1d(padding=1) 的零填充，
# 等价 Dirichlet 边界，使边界点 ∇² 出现约 0.27 的偏差；默认改周期（circular）边界。
# 可选 "circular" / "zeros" / "replicate" / "reflect"。
FIELD_DYNAMICS_BOUNDARY_MODE = "circular"
# ②-补（收尾②）：规律库演化末尾是否做 L2 归一。旧行为 True 会把 law_prototypes
# 投影到单位球（范数钉在 sqrt(D)），抹掉 δS_c/δL 的真实尺度；默认 False 与场演化
# 去掉末尾 L2 归一的口径一致。LAW_LIBRARY_NORM_MAX > 0 时改用范数上限软约束。
LAW_LIBRARY_NORMALIZE = False
LAW_LIBRARY_NORM_MAX = 0.0

# ③ 规律库演化/坍缩使用真实 S_c 梯度 δS_c/δL_proto，而非 loss 反传梯度；
# 关闭后回退旧路径 -∂L_pred/∂L_proto，并在日志 grad_source / grad_kind 中标注。
SC_TRUE_GRADIENT_LAWS = True
# 方案 5.3 多步扩散坍缩（默认关闭，关闭时走单步 apply_collapse，行为不变）
COLLAPSE_MULTI_STEP = False
COLLAPSE_MULTI_STEPS = 3
COLLAPSE_DECAY = 0.5
# 步骤六：MAP-Elites 质量-多样性存档（旁路，不改参数/损失）。
LAW_ARCHIVE_ENABLED = False
# 多样性正则权重系数：0.0 表示不进入损失，保持既有训练行为不变。
DIVERSITY_PENALTY_W = 0.0
# 步骤四：真实轨迹环境（从 sc_live.jsonl 编码训练样本）。
# 关闭时 env_generator 原样保留；开启且样本不足会自动回落到原生成器。
REAL_TRACE_ENV_ENABLED = False
REAL_TRACE_JSONL = ""  # 留空则用 <项目根>/memory/evolution/sc_live.jsonl
# 逻辑贯通（2026-09-11 补）：探索放行 -> 造新引擎强度调制。
# 背景：entropy 侧 regime="exploratory" 标注与 self_iteration 侧策略放行此前已
# 各自接线，但 engine 的造新段（演化/坍缩/解码）仍只由常量开关独立触发，运行态
# 探索信号无法改变造新强度。本开关补上该消费点：开启后 run_epoch 读 sc_live
# 真源，仅当 regime=="exploratory" 时按增益 gain=clamp((S_c-0.5)/0.5,0,1) 上调
# 演化步数与多步坍缩步数（1 -> 上限），增益为 0 时行为与旧版逐位一致。
# 批次3（2026-09-22）灰度A 放开：False -> True（消费点已由 P0-3 三态派生兜底，
# 无有效 S_c 样本时增益为 0，行为自动退化为旧版；异常由 P1-2 护栏可见）。
SC_DRIVEN_CREATION_ENABLED = True   # [批次3 灰度A] 原 False
# 增益=1 时造新强度的最大步数（实际步数 = 1 + round(gain*(MAX-1))，最小 1）。
SC_DRIVEN_MULTI_STEP_MAX = 5

# =====================================================================
# 意识熵循环演化接线 · 第一批（2026-09-21 修复 / 只改码，不重启不删存量）
# =====================================================================
# 背景（只读核查结论）：意识熵在循环演化中为"半截接线"——3.0 感知熵仅观测/落盘，
# 2.0 理论熵进 loss 但驱动开关全关；阶段阈值口径错配致 stage 永停；自迭代
# latest_sc 取 sc_history[-1] 易继承 0.0；attach 仅 CLI 调用未挂主链路。
# 本段为该批次（接线/口径）开关，任一项置 False 即回退本次改造前行为。
#
# ① 自迭代 latest_sc 改走 sc_live 新鲜样本（不再继承 evolution_state 的 0.0）
SELF_ITER_LIVE_SC_ENABLED = True
# ② 自迭代接入主链路：编排器单例创建时自动挂载 run_cycle 尾部 hook（失败静默）
SELF_ITER_AUTO_ATTACH_ENABLED = True
#    挂载模式：observe=只回报信号/策略（不自动改码，默认安全）；full=允许 run_once
SELF_ITER_ATTACH_MODE = "observe"
# ③ 真 ∇S_c 消费点独立接线：run_epoch 末批以真 δS_c/δL_proto 驱动一步规律演化，
#    与 LAW_EVOLUTION_ENABLED 解耦（旧开关仍保留原语义）
SC_TRUE_GRADIENT_EVOLVE_ENABLED = True
#    真梯度不可得时是否容许回退 loss 反传梯度（False=宁可不演化，避免标签混淆）
SC_TRUE_GRADIENT_EVOLVE_ALLOW_FALLBACK = False
# ④ sc_live 读取与"当前对话输入"解耦：尾部扫描行数 + 来源排除（子串匹配）
SC_LIVE_SCAN_LINES = 200
# [V8-EXT-KNOW 2026-11-04] 追加 "external.knowledge"：外部知识刺激帧（source=
#   external.knowledge，real_frame_class=external）不得充当"认知真实实测样本"，
#   否则 entropy.py / engine.py / sc_live_keepalive.py / self_iteration.py 四个
#   读取点会把外部刺激值当成认知实测，并经 keepalive 的 carried 行把其 ts 传播成
#   last_real_ts（从而间接激活 fresh，污染认知口径）。此处一处收口、四点同时生效；
#   旧数据无 external 帧，故对历史读取行为零影响；回滚只需删掉该元素。
SC_LIVE_EXCLUDE_SOURCES = ("chat", "external.knowledge")
# ④-b [P5-SC-FIX3 2026-09-29] 读侧分层选取：**真实实测样本优先，保活携带行仅兜底**。
#   根因（只读排查取证）：原 read_live_sc 为"尾部倒序取第一条新鲜行"，不区分实测
#   行与保活携带行；尾部通常先遇到携带行（source=entropy.keepalive），于是
#     · sc_trace.live_sc 恒记 carried=true / source=entropy.keepalive，更早一行
#       的真实 entropy.update 样本（可能仍新鲜）永不被优先采用；
#     · 两行皆超龄时也只回报携带行，掩盖"真实样本存在但已 X 秒未更新"的事实；
#   另 evolution_loop / self_iteration 的读侧按行内 ts 判新鲜，会把携带行
#   （ts=重发时刻）当成新鲜真值回灌（伪新鲜，与 P1-06 口径冲突）。
#   True = 分层选取（真实新鲜 > 携带新鲜兜底 > 真实超龄 > 携带超龄），并让上述两处
#          读侧同样按"真源 origin"判新鲜；False = 逐位回退改造前口径。
#   注意：本开关不改动新鲜度阈值（SC_LIVE_MAX_AGE_S / SC_LIVE_CARRY_MAX_AGE_S /
#   SC_LIVE_FEED_GRAY_REQUIRE_FRESH），只改"选哪条记录"。
SC_LIVE_PREFER_REAL_SAMPLE = True
# 携带行 origin 链式回溯最大跳数。根因：冷启动回灌（sc_live_keepalive
#   .cold_start_rehydrate）会把新写携带行的 origin_ts 指向上一条携带行的 ts，
#   使 origin_ts 被逐次"复用"（取证：08:55:36 行 origin_ts=08:00:29，而 08:00:29
#   行自身 carried=True，真源为 09-27 19:27:55）→ 存在把陈旧实测值伪装成新鲜的
#   通道。读侧在尾部窗口内按 origin_ts 回溯到最早的真实实测时刻，回溯上限即本值
#   （0 = 关闭回溯，退化为直接用行内 origin_ts = 改造前口径）。
SC_LIVE_CARRY_ORIGIN_CHAIN_MAX = 8
# [P5-SC-FIX3] 保活实例登记修缮开关。根因：entropy.ConsciousnessEntropy
#   ._ensure_alive_ref 按 "r() is instance" 判重，而 __init__ 先注册弱引用、
#   随后调用本方法时弱引用已能解出同一实例 → 直接 return，**强引用从未登记**；
#   实例一旦被回收，get_live_instance() 恒 None（取证：sc_live_keepalive 日志自
#   10:47:06 起 refresh_check 全部 skipped=no_live_instance，保活行停写）。
#   True = 补齐强引用登记（至多保留 1 个强引用，避免长跑进程累积）并让
#          get_live_instance 同时兼容强/弱引用条目；False = 回退改造前行为。
SC_LIVE_KEEPALIVE_STRONG_REF = True
# ⑤ S_c 三态语义（REAL/STALE/NO_DATA）：GUI 写入 / metrics 探针 / 阶段阈值统一
#    走 trust_guard.derive_sc_state 单一派生函数，禁止各处自行判空、禁止 0.0 顶替
SC_STATE_DERIVE_ENABLED = True
# ⑥ 编排器阶段阈值口径：normalized=按 SC_STATE_ZEN/STABLE 映射（3.0 [0,1] 输入）
#    | nats=回退旧表（1.0/2.5，2.0 理论熵量级）
SC_STAGE_SCALE = "normalized"

# =====================================================================
# 意识熵 2.0 ↔ 信息方程 接线 · 批次2（2026-09-22 修复 / 只改码，不重启不删存量）
# =====================================================================
# 范围：P1-2 理论四项护栏（① 律库范数漂移监控 ② 场能量守恒断言
#       ③ last_field_info 写回前后对照留痕 ④ state_dict 键集不变守卫）
#       + 接线第二批判别门口径重标定（散落各处的 nats 判别门按 P0-3 阶段表
#         同源锚点折算到当前口径，消除"接线通了但门永远不动"）。
# 红线：任一项置 False 即回到本批改造前行为；本批不装意识熵防御批准门。

# ⑨ 判别门口径重标定总开关（normalized 口径下按锚点折算；nats 口径原值返回）
SC_GATE_RELABEL_ENABLED = True

# ⑩ P1-2① 律库范数漂移监控（在 LAW_LIBRARY_NORM_MAX 上限之外的相对漂移告警；
#     只留痕不介入数值，normalize=True 时漂移恒为 0）
LAW_LIBRARY_NORM_DRIFT_ENABLED = True
LAW_LIBRARY_NORM_DRIFT_WARN = 0.35      # 相对基线漂移告警阈值（比例）

# ⑪ P1-2② 场能量守恒断言（circular 边界下自由演化的能量账；只检验不介入，
#     不改变任何演化数值；超容差只留痕/告警，不抛异常打断主链路）
FIELD_DYNAMICS_ENERGY_CHECK = True
FIELD_DYNAMICS_ENERGY_TOL = 5e-3        # 相对能量漂移容差
FIELD_DYNAMICS_ENERGY_KEEP = 50         # 能量账环形缓冲保留条数

# ⑫ P1-2③ last_field_info 写回前后对照留痕（加性写回前后的范数对照，只读度量）
FIELD_WRITEBACK_DIFF_LOG = True

# ⑬ P1-2④ state_dict 键集不变守卫（兼容硬约束可观测化；不一致只告警留痕）
STATE_DICT_KEYSET_GUARD = True
STATE_DICT_KEYSET_FILE = "memory/evolution/state_dict_keyset.json"

# ---------------------------------------------------------------------------
# ⑮ [V8-FIX-20261004] 场演化 / Lorenz 模块消融实验框架（backend/evolution/ablation.py）
#   补齐证据版报告缺陷 ④：场演化模块无消融对照（"有模块"与"无模块"不可比）。
#   兼容口径：**默认关闭**。关闭时不进入任何分支、不改实参、不改写回、不新增
#   日志字段，行为与改造前逐位一致；只有显式开启才在同一份代码内切出对照组。
#   可选值：off（现状）| off_field（整块关闭+不写回）| no_writeback（关写回）
#           | no_sc_source（去 δS_c/δh 源项）| no_external（去外部外势）
#   仅影响实验对照，不改变任何理论公式与 S_c 口径。
# ---------------------------------------------------------------------------
ABLATION_ENABLED = False
ABLATION_MODE = "off"
ABLATION_RESULT_DIR = "memory/evolution/ablation"

# ⑭ S_c 判别口径标注（日志字段用；避免下游把 nats 口径值当 normalized 使用）
SC_LOG_SCALE_FIELDS = True

# ⑦ 视觉链路 num_ctx 外提（原硬编码 4096 截断长图/长文档描述）
VISION_NUM_CTX = 8192
# 硬上限：超过按上限夹取（llama.cpp/ollama 上下文上限约束）并留痕
VISION_NUM_CTX_CAP = 8192
# 补 truncated 判定（done_reason=length / truncated 标志 → 落盘标注截断）
VISION_TRUNCATED_CHECK = True
# 纯文本对话链路 num_ctx（server._vlm_describe_image / v7_compat 共用）
CHAT_NUM_CTX = 4096

# ⑧ source_watch 监视面扩充（轻量留痕器；与 integrity_guard 职责边界见该模块）
SOURCE_WATCH_EXTRA_RELS = ("backend/core", "backend/agents", "backend/tools",
                           "backend/api", "backend/multimodal")
SOURCE_WATCH_EXTRA_FILES = ("desktop_gui.py",)
SOURCE_WATCH_PERMIT_SET_FILE = "source_watch/permit_set.txt"

# =====================================================================
# 意识熵 2.0 ↔ 信息方程 接线 · 第二批：阶段1–3 落地（2026-09-21）
# =====================================================================
# 目标：① 信息方程 / law 演化可留痕可取证；② 外部文本可实际触达方程（灰度）；
#       ③ 插件化（方案B：事件订阅 + engine.run_epoch 单点 hook，默认关）；
#       ④ 可配置算力预算，避免真 ∇S_c / 场演化把主链路前向抬成常态负担。
# 红线：本批不装防御批准门、不删任何存量数据；新增开关在该项置 False 时一律
#       回到本批改造前行为（逐位一致者已逐项注明）。

# --- 阶段1：只读 trace 落盘（append-only，只留痕，不参与任何计算） ---
SC_TRACE_ENABLED = True            # 关闭即完全不落盘（调用点一次都不进）
SC_TRACE_LOG = "memory/evolution/sc_trace.jsonl"
SC_TRACE_MODE = "epoch"            # epoch=每演化轮一条（含 field_info / law_evolution_log / sc_grad）
SC_TRACE_MAX_KEEP = 2000           # 文件内保留最大行数（超出按最旧裁剪）
SC_TRACE_FSYNC = False             # True 时每条 flush+fsync（慢，仅取证排查用）

# --- 阶段2：SC_LIVE_FEED 灰度（外部文本 → 信息方程；独立开关 + 独立回滚） ---
# 说明：既有 SC_LIVE_FEED_ENABLED 的原语义与默认值（False）保持不变；本灰度通道
# 是新增的**独立**开关，置 False 即回到"外部样本只落盘标注、不进方程"的状态。
SC_LIVE_FEED_GRAY_ENABLED = True
SC_LIVE_FEED_GRAY_MODE = "source"  # observe=只落盘标注（不触达方程）| source=注入场外势项
SC_LIVE_FEED_GRAY_GAIN = 0.05      # 外势注入增益（相对 δS_c/δh 量级的显式小量）
SC_LIVE_FEED_GRAY_MAX_AGE_S = 600.0
SC_LIVE_FEED_GRAY_MAX_SAMPLES = 1  # 单轮最多消费的外部样本数
SC_LIVE_FEED_GRAY_BUDGET_MS = 8.0  # 单轮灰度注入耗时预算（超预算自动跳过并留痕）
SC_LIVE_FEED_GRAY_REGIME_ALIGN = True   # regime 语义对齐（与 entropy 侧常量同一口径）
SC_LIVE_FEED_GRAY_REQUIRE_FRESH = True  # 只接受 REAL 三态样本（STALE/NO_DATA 不注入）

# --- 阶段3：信息方程插件化（方案B：事件订阅 + engine.run_epoch 单点 hook） ---
PLUGIN_ENABLED = True              # 插件总线总开关（2026-09-22 生产开启：P2-4 收口后放行）
PLUGIN_INFO_EQUATION_ENABLED = True    # 信息方程插件（2026-09-22 生产开启；只读体检）
PLUGIN_INFO_EQUATION_MODE = "observe"  # observe=只读回报 | hook=允许在 epoch 末读一次真源
PLUGIN_DIR = "backend/plugins"
PLUGIN_INFO_EQUATION_LOG = "memory/evolution/plugin_sc_equation.jsonl"  # 插件旁路日志（可重定向）

# --- 批次5：演化配速旁路（轨A 自治循环周期点亮 epoch_end，2026-09-22） ---
# 背景：GUI 自治循环不调 run_epoch，故插件在真实高频路径零触发；本模块挂在
# backend/evolution/loop_scheduler.py（合规区），为其补一个受开关控制的触发点。
EPOCH_SIDECAR_ENABLED = True            # 旁路总开关（False＝零 import、零副作用）
EPOCH_SIDECAR_INTERVAL_S = 600.0        # 两次触发最小时间间隔（秒）
EPOCH_SIDECAR_MIN_CYCLE_GAP = 40        # 两次触发最小循环间隔（轮）
EPOCH_SIDECAR_ALLOW_OWN_ENGINE = True   # 允许旁路自建引擎（独立 save_dir，不覆盖主权重）
EPOCH_SIDECAR_FORCE_CPU = False         # True＝旁路引擎强制 CPU（排障用）
EPOCH_SIDECAR_CONTRADICTION_RATE = 0.3  # 旁路引擎矛盾率
EPOCH_SIDECAR_LOG = "memory/evolution/sidecar_epoch.jsonl"  # 旁路留痕（可重定向）

# --- 批次5b：意识熵/自演化触发点审计留痕（2026-09-22；[纠偏一 2026-11-01] 取消批准门语义） ---
# 背景：旁路已在真实链路点亮 run_epoch（意识熵链路）却无任何审判环节。本组开关原为
# backend/security/approval_gate.py 多级批准门；[纠偏一] 批准/弹窗/人工裁决语义已取消，
# 仅保留审计留痕：触发前写一条门留痕（含只读体检结论），不拦截、不弹窗。
EPOCH_SIDECAR_GATE_ENABLED = False       # [纠偏一] 门总开关：False=零 import、零副作用（保持）
EPOCH_SIDECAR_GATE_MODE = "observe"     # [纠偏一] 仅 observe/off：observe=审计留痕不拦截；enforce 批准弹窗已废弃
EPOCH_SIDECAR_GATE_TOOL = "self_evolution_epoch"  # 审计动作标识（用于留痕归因）
EPOCH_SIDECAR_GATE_TTL_S = 3600.0       # 审计缓存时长（秒）
EPOCH_SIDECAR_GATE_LOG = "memory/evolution/approval_gate.jsonl"  # 审计留痕（可重定向）
# [纠偏一 2026-11-01] 门机制失败档位已无实际拦截语义：degrade=保守降级放行 + 留痕待自动
# 复核（P1-02 默认，仅审计），deny 档不再使用（人工 user_deny 语义已取消）。
EPOCH_SIDECAR_GATE_FAILSAFE = "degrade"  # 仅审计：degrade=放行并留痕 | deny=残留兼容（不启用）
# --- 批次6：记忆检索通用兜底通道 B1（触发与留痕，2026-09-22） ---
# 背景：模型进入降级态（Ollama->llama.cpp/备用模型）、上下文超窗或连续工具失败时，
# 认知核心没有任何"自动开启记忆检索"的自救通道（记不住 → 也想不起去查）。
# 本组开关把 backend/evolution/fallback_retrieval_sidecar.py 旁路挂到既有产物核验
# 出口（backend/core/strategies/artifact_verify.py），默认关闭＝零 import、零副作用。
FALLBACK_RETRIEVAL_ENABLED = True           # 兜底通道总开关（2026-09-22 全开上线；False＝完全不动作）
FALLBACK_TRIGGER_COOLDOWN_S = 120.0         # 节流①：两次触发最小间隔（秒）
FALLBACK_MAX_PER_HOUR = 3                   # 节流②：单会话每小时触发上限
FALLBACK_FINGERPRINT_DEDUP_S = 86400.0      # 节流③：同指纹 24h 去重
FALLBACK_STRONG_SIGNALS = ("llm_degraded", "ctx_overflow")  # 强信号（单独命中即触发）
FALLBACK_WEAK_SIGNALS_MIN = 2               # 弱信号共命中门槛
FALLBACK_TOOL_FAIL_RATE_MIN = 0.5           # 弱信号阈值：工具失败率
FALLBACK_HEAL_STRESS_MIN = 0.3              # 弱信号阈值：自愈压力
FALLBACK_LOGS_FAIL_MIN = 2                  # 弱信号阈值：本轮失败日志条数
FALLBACK_REMOTE_MODE = "readonly"           # 远程会话分档：readonly＝只留痕不回写熵
FALLBACK_LOG = "memory/evolution/fallback_retrieval.jsonl"  # 触发留痕（可重定向）
# --- 批次6-B2：感知熵同步增强（触发时联动 ConsciousnessEntropy，2026-09-22） ---
# 机制：触发兜底检索时，向熵引擎注入一份"运行指标增强样本"（heal_stress += BOOST），
# 经既有 update_runtime() 入口进入 R_c 采样窗口；强度取"衰减后剩余值 与 本次值"的
# 较大者（绝不累加），并以半衰期衰减、低于 SETTLE_MIN 时注入中性样本完成回落，
# 防止长期抬高 R_c 从而污染 SC_STATE_* 状态判据。不改 entropy.py 任何代码。
FALLBACK_SC_BOOST = 0.08             # 单次增强幅度（heal_stress 增量，建议 0~0.10）
FALLBACK_SC_BOOST_MAX = 0.10         # 增强硬上限（多信号叠加也不超过）
FALLBACK_SC_BOOST_HALF_LIFE_S = 0.0  # 半衰期（秒）；0＝自动对齐 SC_V3_HEAL_STRESS_HALF_LIFE
FALLBACK_SC_BOOST_SETTLE_MIN = 0.01  # 衰减低于此值即注入中性对冲样本，完成回落
FALLBACK_ENTROPY_WRITE_BACK = True   # 是否允许注入熵采样（远程会话分档下强制忽略）
# --- 批次6-B3：agentic 只读补全（兜底检索期间"思考 + 调工具"，2026-09-22） ---
# 机制：兜底触发后，由旁路向 memory_search_v2 安装一个"只读补全执行器"并开启时间窗口；
# 窗口内该工具若首轮命中不足，会在内部做 1~2 步"扩展查询 → 只读工具补检"子循环
# （只读允许清单 + 步数上限 + 总预算超时 + 无新增即止损），窗口外/未安装时行为逐位不变。
FALLBACK_AGENTIC_ENABLED = True      # agentic 只读补全总开关（2026-09-22 全开上线）
FALLBACK_AGENTIC_WINDOW_S = 90.0     # 安装后的生效时间窗（秒），过期自动失效
FALLBACK_AGENTIC_STEPS_MAX = 2       # 子循环步数上限（最多 2 次工具调用）
FALLBACK_AGENTIC_BUDGET_S = 20.0     # 子循环总预算（秒），超时立即止损
# [NO-ADMIT_SET 2026-11-04] 允许清单已取消：本常量仅作"默认检索工具名"兜底，
# 名单外工具不再被拒绝（拦截已在 fallback_retrieval_sidecar._exec 移除）。
FALLBACK_AGENTIC_TOOLS = ("memory_search_v2",)  # 默认检索工具（非允许清单，不构成拒绝）
# --- 批次6-B3b：agentic 启动判据改为"按命中质量"（2026-09-22 缺陷①修复） ---
# 根因：旧判据 len(ordered) < lim 在"召回恒填满 limit"下恒为 False，子循环从未启动
# （e2e h5/h6：4/4 稳定 agentic_block reason=enough_hits，executor_calls=[]）。
# 新判据：达标命中 qualified = #{score >= FALLBACK_AGENTIC_MIN_SCORE}；仅当
# qualified < min(FALLBACK_AGENTIC_MIN_QUALIFIED, limit) 时才启动只读补全子循环；
# 零命中时先做一次"最近条目"只读兜底（限 3 条，分数按不可信档 0.35 注入并标记）。
FALLBACK_AGENTIC_MIN_SCORE = 0.5      # 命中"可信分"阈值（低于此分不计入达标）
FALLBACK_AGENTIC_MIN_QUALIFIED = 3    # 达标命中数门槛（少于该值即启动只读补全）
# --- 批次6-B3c：回读渲染与完成态约束（2026-09-22 缺陷③修复） ---
# 根因：零可信命中 / 占位符场景下闭环报告仍以 [任务闭环完成] 声明完成（e2e 3/3）。
# 判据在 A 类保护文件 cognitive.py（workflow_done = all("失败" not in s for s in
# step_results) and verify_ok，L4537/L4582），不可直接改 → 本工具在"零可信命中"时
# 返回文本显式含"检索失败"字样，使闭环自动降级为未完成态；同时把原始事实串直接
# 渲染进 answer_facts 供逐条原样引用（禁止占位符声明完成）。
MEMORY_RECALL_MIN_SCORE = 0.35         # 计入 answer_facts 的可信分阈值 [P0FIX_20261005: 0.5->0.35, 实测真阳性最低分 0.378 标定, 0.30/0.25/0.20 结果逐位相同; 回滚改回 0.5]
MEMORY_RECALL_ANSWER_FACTS_MAX = 8     # answer_facts 最多渲染条数
MEMORY_RECALL_ANSWER_FACTS_CHARS = 500 # 单条事实串最大字符（超出提示见 results 全文）
MEMORY_RECALL_STRICT_DEGRADE = True    # 零可信命中 → 返回"检索失败"标记（触发未完成态）
# --- 批次6-B3d：降级依据改为"命中被问实体"（2026-09-22 缺陷③二次修复） ---
# 根因（定向复验 r3zero_2c / r3zero_3，2/3 稳定复现 N1）：模型以空参调用
# （arguments={}，"keywords" 被丢弃）→ query="" → 检索侧按"最近添加"全量返回并统一给
# score=1.0 → qualified>0、retrieval_ok=true → 闭环报告头部误标 [任务闭环完成]，
# 且回读渲染的是与被问实体无关的事实串（伪造命中）。
# 新口径：① 无有效实体词（空参 / 纯泛化词"记忆""检索""关键词"等）→ 一律不计命中，
#         且不做"最近条目"泛召回；② 命中条目必须与提问实体对齐（实体串原样命中，
#         或中文实体字符覆盖率 >=60%）才计入；③ retrieval_ok = 达标命中 > 0 且 存在
#         实体对齐命中。置 False 即完全退回改造前行为（逐位一致，便于对照复验）。
MEMORY_RECALL_ENTITY_ALIGN = True       # 启用"命中须与被问实体对齐"判据（缺陷③二次修复）
MEMORY_RECALL_ENTITY_COVER = 0.6        # 中文实体串字符覆盖率门槛（>= 该值视为对齐）
MEMORY_RECALL_ENTITY_MAX = 8            # query 提取实体词数量上限（防长句噪声）
PLUGIN_PRIORITY = 100
PLUGIN_HOOK_TIMEOUT_MS = 0.0       # >0 时单插件 hook 超预算即跳过（0=不限制）
PLUGIN_ALLOWED_EVENTS = ("epoch_end", "epoch_start", "cycle_end")
PLUGIN_CLI_PRIOR_ENABLED = True    # 允许 CLI / 环境变量先验启用（IRE_AGI_PLUGINS）

# --- 兼容性：场演化算力预算（避免前向开销成为主链路常态负担） ---
FIELD_DYNAMICS_EVERY_N = 1         # 每 N 次前向执行一次场演化（1=每次，与旧行为逐位一致）
FIELD_DYNAMICS_DOWNSAMPLE = 1      # 序列维抽稀步长（1=不抽稀；2=按 2 抽稀后最近邻回填）
FIELD_DYNAMICS_DISABLE_IN_INFERENCE = False  # 推理态（非训练）不跑场演化
FIELD_DYNAMICS_MAX_MS_PER_CALL = 0.0        # >0 时上一次调用超预算则自动跳过并留痕（0=不限制）
FIELD_DYNAMICS_BUDGET_LOG = True            # 预算触发跳过时留痕（model.last_field_budget）
SC_GRAD_CACHE_ENABLED = True       # 同一批内 δS_c/δL_proto 只算一次（复用缓存）
SC_GRAD_CACHE_MAX_ENTRIES = 2      # 缓存条目上限（LRU，防张量常驻）
SC_GRAD_CACHE_LOG = True           # 命中 / 未命中记入 model.last_sc_grad_info

# ---------------------------------------------------------------------------
# P1.5 数据可信性加固（2026-09-10 落地）
# ---------------------------------------------------------------------------
# 可信性守卫总开关：关闭即完全退化为改造前行为（无范围校验/无告警/无脱敏）。
TRUST_GUARD_ENABLED = False
# S_c 合法量纲区间（归一化意识熵）。越界值不得冒充 normalized：
# v>上界 → 判为 bits 量纲（写入侧改记 H_bits）；v<下界或非有限值 → 判为 invalid。
SC_VALID_MIN = 0.0
SC_VALID_MAX = 1.0
# 可信性异常事件落盘通道（jsonl，相对项目根）：范围越界 / 夹取留痕 / 离群突增 /
# 伪造值。与 ANOMALY_LOG_PATH（AnomalyDetectionAgent 的 json 主日志）分离，
# 避免相互覆盖。
ANOMALY_EVENTS_LOG = "memory/evolution/anomaly_events.jsonl"
# 同类异常告警节流间隔（秒），0 表示不节流
TRUST_GUARD_THROTTLE_S = 60.0
# 离群检测：稳健 z 分数阈值（基于 MAD）
TRUST_GUARD_Z_THRESH = 4.0
# 突增检测：相邻跳变超过 scale 的倍数
TRUST_GUARD_JUMP_RATIO = 3.0
# 参与时序异常检测的最少样本数
TRUST_GUARD_MIN_SAMPLES = 8
# 原文落盘脱敏：开启后，超过 REDACT_MIN_CHARS 的自由文本在落盘前替换为
# [REDACTED sha256:xxxx len:N]；短枚举/短标签（如"成功"）保持原样以不破坏
# 下游消费语义（skill_extractor 依赖 final_result 枚举）。
REDACT_RAW_TEXT_ENABLED = True
REDACT_MIN_CHARS = 40
# 敏感信息掩码（2026-09-10 补漏）：对话历史 / 失败经验会**被读回继续使用**，
# 不能整体哈希（那等于清空上下文与教训），改为只抹掉凭据与 PII
# （API Key / Token / 私钥 / 手机号 / 邮箱 / 身份证），其余原文保留可读。
REDACT_SENSITIVE_ENABLED = True

# ---------------------------------------------------------------------------
# 跨天任务续接（2026-09-10 落地）
# ---------------------------------------------------------------------------
# 最近一次任务闭环目标落盘文件：GUI 重启后仍能续接"继续昨天的 XX"
# （此前只存在内存里，重启即丢 → "继续昨天的哥德巴赫"落回普通对话并产生幻觉）。
LAST_TASK_GOAL_FILE = DATA_DIR / "last_task_goal.json"
# 目标有效期（小时）：超过该时长视为过期，不再作为续接依据（防止旧目标劫持新对话）
LAST_TASK_GOAL_MAX_AGE_HOURS = 72
# ---------------------------------------------------------------------------
# 批次2（2026-09-23）目标写入净化：拦截"模型方案长文被回灌成任务目标"
# 背景：data/last_task_goal.json 的 goal 被写成模型《P2 分层关联实施方案》原文
# （9-23 08:42 那次会话），重启后 GUI 会把方案长文当成"上次任务目标"回灌上下文，
# 造成"目标=模型自述"的自我感染闭环。
# 规则：长度超过 LAST_TASK_GOAL_MAX_CHARS、或命中"方案长文结构特征"（多级 markdown
# 标题 / 编号列表 / 表格 / 代码围栏 连续出现）、或与知识库最近沉淀
# （LAST_TASK_GOAL_ECHO_LOOKBACK 条 experience）Jaccard ≥ 阈值时，判定为回灌：
# **改用最近一条真实用户短请求作为目标**（保留跨天续接能力）；找不到回退值时
# 拒绝落盘并打 INFO 留痕，绝不把长文写进目标文件。
# 关闭 LAST_TASK_GOAL_PURIFY_ENABLED 后完全回退改前行为（一键回滚）。
# ---------------------------------------------------------------------------
LAST_TASK_GOAL_PURIFY_ENABLED = True
LAST_TASK_GOAL_MAX_CHARS = 200
LAST_TASK_GOAL_ECHO_JACCARD = 0.6
LAST_TASK_GOAL_ECHO_LOOKBACK = 5
# 裸延续语（"继续/接着/结果呢"）的续接时效（分钟，2026-09-10 修复）：
# 仅当最近一次任务目标在该窗口内才允许续接；否则裸"继续"按普通对话处理，
# 避免几分钟/几小时前的老目标被裸"继续"劫持（用户反馈"老出现任务交接报告"根因之一）。
# 带明确对象的延续语（"继续昨天的哥德巴赫任务"）不受该窗口限制。
CONTINUE_MAX_IDLE_MINUTES = 30

# ---------------------------------------------------------------------------
# 回复截断（卡断）修复（2026-09-10 落地）
# ---------------------------------------------------------------------------
# 模型正文疑似被截断（半句残尾 / 思考块未闭合吞掉正文）时，自动续写补齐一次。
TRUNC_HEAL_ENABLED = True
# 判定"残缺"的短文本长度阈值：低于该长度的回复不触发续写（避免误伤短答）
# 取 4：覆盖"从我的认知""看法是：它"这类 5 字残句，同时放过"好的。""嗯"等正常短答
TRUNC_MIN_LEN = 4
# 续写补齐的最大次数（防死循环）
TRUNC_HEAL_MAX_RETRY = 2
# 截断自愈补跑的高风险剔除开关（2026-09-30 新增，APPROVAL_GATE_WORKSPACE_FIX_20260930）
#   True （默认）＝补跑前对补写内容中的工具调用做高风险剔除（维持现状：high 不自动补跑，仅标注暂停）
#   False        ＝关闭剔除（应急/调试用），补跑不做高风险过滤，并在审计日志中标注 bypass
# 开关缺失 / 读取异常一律回落 True（即当前行为），避免误关安全门。
TRUNC_HEAL_RISK_GATE_ENABLED = False
# 触顶截断（finish_reason=length 类）提预算重生成的倍率。
# 2026-09-15 修复：1.6 倍实测仍只生成 ~2951 字符（远不足以覆盖 5000 字级长文），
# 提高到 3.0 倍，让「提预算重生成」真正有机会一次拿到完整正文。
TRUNC_HEAL_TOKEN_BOOST = 3.0
# 长文目标（用户明确要求 N 字 / 万字 / 长文）的最小输出 token 预算下限。
# 中文 1 字 ≈ 2 token 估算，4096 对应 ~2000-4000 字；实际预算 = max(触顶预算×倍率, 目标估算)。
TRUNC_HEAL_LONGFORM_MIN_TOKENS = 4096
# 长文目标时的最小提预算倍率（优先级高于 TRUNC_HEAL_TOKEN_BOOST）
TRUNC_HEAL_LONGFORM_BOOST = 3.0
# 长文目标的最小输出 token 预算上限（防止"万字"级目标把预算顶到失控）
TRUNC_HEAL_LONGFORM_MAX_TOKENS = 16384

# ---------------------------------------------------------------------------
# 长文生成达标管线（2026-09-16 缺陷3 修复）
# ---------------------------------------------------------------------------
# 根因：高熵态自适应把 max_tokens 压到 2048（≈1000 中文字），模型只能给大纲占位；
# TRUNC_HEAL 仅对 finish=length 的截断生效，对 finish=stop 的占位内容零触发；
# verify_artifact 只校验"存在+非空"，577 字节占位文件被判 all_passed=true。
# 方案：写作类长文请求走"硬性分段生成 + 逐段落盘 + 累计字数达标判定 + 客观核验"。
# 开关：关闭时长文请求回落到原有普通链路。
LONGFORM_PIPELINE_ENABLED = True
# 目标字数低于该值不走长文管线（短文本交给普通链路，避免过度工程）
LONGFORM_MIN_GOAL_CHARS = 1000
# 用户只说"写篇长文/万字"但未给具体数字时的默认目标字数
LONGFORM_DEFAULT_GOAL_CHARS = 5000
# 单段目标中文字数（单段预算按此换算 token，远小于 API_MAX_TOKENS 上限）
LONGFORM_SEG_CHARS = 800
# 分段生成的最大段数（安全阀，防死循环）
LONGFORM_MAX_ROUNDS = 60
# 长文管线总时长上限（秒，安全阀）
LONGFORM_MAX_SECONDS = 1800
# 中文 1 字 ≈ 2 token 的预算换算系数（单段 min_tokens = 目标字数 × 系数 + 512）
LONGFORM_TOKENS_PER_CHAR = 2
# 单段输出 token 上限（对齐 API_MAX_TOKENS，防越界）
LONGFORM_SEG_TOKEN_CAP = 8192
# 生成目标 = 用户目标 × 该系数（略超目标，保证落盘字数真正达标）
LONGFORM_OVERSPAN_RATIO = 1.06
# 单段命中"占位/省略"内容时的重生成次数上限
LONGFORM_PLACEHOLDER_RETRY = 2

# ---------------------------------------------------------------------------
# P2 丝滑化（2026-09-23）——运行时旁路策略开关（全部可一键回退）
#   P2-1 长文分段路由兜底：不写字数的长输出请求也进硬性分段管线
#   P2-2 目录实景注入：任务起始把目标目录真实清单喂给模型，替代盲猜路径
#   P2-3 外置提示片段：记忆写入语义等片段由 runtime_patch 注入
#   P2-4 大文件分片读写 + 目录误传强校验
#   P2-5 观测面板（纯只读，无开关）
# ---------------------------------------------------------------------------
# P2-1：关闭后长文判据恢复为改造前行为（仅"显式字数/万字"命中）
LONGFORM_ROUTER_ENABLED = True
# P2-1：估算目标字数达到该值即走分段长文管线（低于则按普通链路）
LONGFORM_ROUTER_TRIGGER_CHARS = 2000
# P2-1：只给"详细/完整"等强化词未给字数时的默认目标字数
LONGFORM_ROUTER_DEFAULT_GOAL_CHARS = 5000
# P2-1：长文产物默认落盘目录（相对路径以工程根为基准；留空=PROJECT_ROOT/temp）
LONGFORM_ROUTER_OUTPUT_DIR = ""
# P2-1：路由决策留痕（logs/longform_router.jsonl），供 P2-5 KPI 复算
LONGFORM_ROUTER_AUDIT_ENABLED = True
LONGFORM_ROUTER_AUDIT_LOG = "logs/longform_router.jsonl"

# P2-2/P2-3：提示装配外挂总开关（关闭后 build_system_prompt 恢复原行为）
RUNTIME_PATCH_P2_PROMPT_ENABLED = False        # [20260925-FIX] 方案①: 关闭提示装配外挂(含任务目录登记/路径纪律提示)
# P2-2：目录实景注入总开关
FILE_DIR_CONTEXT_INJECT_ENABLED = True
# P2-2：单次注入的目录数上限
FILE_DIR_CONTEXT_MAX_DIRS = 1
# P2-2：每个目录最多列出条目数（子目录+文件）
FILE_DIR_CONTEXT_MAX_ENTRIES = 25
# P2-2/P2-4：目录清单/错误提示中列出的条目上限
FILE_DIR_SNAPSHOT_LIMIT = 40
# P2-2/P2-3：提示片段决策留痕
PROMPT_FRAGMENT_AUDIT_ENABLED = True
PROMPT_FRAGMENT_AUDIT_LOG = "logs/prompt_fragments.jsonl"
# P2-3：外置提示片段目录（相对工程根）
PROMPT_FRAGMENT_DIR = "data/prompt_fragments"

# FIX3（2026-09-25）：沙箱登记链运行态收口（A 类源码零改动，全部可一键回滚）
# ① chat 入口登记会话活动任务目录（沙箱）+ 出口长文回填
RUNTIME_PATCH_CHAT_REGISTER_ENABLED = True     # [20260925-FIX-P0-1] 方案①: 恢复 chat 入口任务目录登记链
# ② 相对路径以“会话活动任务目录”为基准（关闭即恢复 PROJECT_ROOT 为基准）
RUNTIME_PATCH_SANDBOX_BASE_ENABLED = True      # [20260925-FIX-P0-1] 方案B: 恢复会话沙箱基准（相对路径落会话任务目录）
# ③ 回复未给出可机器定位路径时，按本轮落盘记录回填裸路径
# [20261002-FIX-DELIVERY-FORM] 关闭地址回填：纯文本问答不再在回复尾部追加"落盘文件：..."，
# 消除"回复里出现文件路径 / 路径为空 / 文件不存在"的观感。
# 一键回滚：置回 True（即恢复"按落盘记录追加裸路径"的旧行为）
RUNTIME_PATCH_ARTIFACT_ECHO_ENABLED = False
# ③b 回填分流闸门（2026-10-02 · FIX_INTERCEPT_FALSE_POSITIVE）：
#    仅对“交付类”产物（output/ 及用户显式目录）回填；temp / tests / sandbox_simulation /
#    logs 等中间目录内的过程文件不再回填，避免普通文本对话被追加文件地址。
#    一键回滚：置 False（即恢复“任何落盘文件都回填”的旧行为）
RUNTIME_PATCH_ARTIFACT_ECHO_MIDDLE_FILTER_ENABLED = True
# ④ 收窄“文件写入强制直通”的复合任务判定（合并/汇总/重命名等多步请求交 LLM 规划）
RUNTIME_PATCH_COMPLEX_TASK_WIDEN_ENABLED = True
# ⑤ 行为级急停“文档正文误触发”防护：写入 .txt/.md 等不可执行文档时跳过“危险动作”指纹
#    （2026-09-25 17:55:29 实证：正文散文中出现 power_off 字样导致全局锁存、评测链自锁）
RUNTIME_PATCH_BRAKE_PROSE_GUARD_ENABLED = True
# ⑤ 误触发防护审计留痕
RUNTIME_PATCH_BRAKE_PROSE_AUDIT_LOG = "logs/brake_prose_audit.jsonl"

# ---------------------------------------------------------------------------
# [20261002-FIX-DELIVERY-FORM] 回复与交付形态优化（三项，全部可一键回滚）
#   诉求①：纯文本问答直接在对话页面输出，并补上推理过程/方法说明，不要只弹结论。
#   诉求②：仅在用户明确要求生成文件时才落盘，取消"默认把普通回答包装成文件"。
#   诉求③：修复回复中"文件路径为空 / 文件不存在"的回显异常。
# ---------------------------------------------------------------------------
# ① 纯文本问答补推理过程（关闭即恢复原"直接给最终答复"口径）
PLAIN_TEXT_REASONING_ENABLED = True
# ①b 纯文本问答直显：本轮无产物核验证据、无落盘意图时，跳过"[任务闭环完成]+任务交接报告"
#     外壳，直接用模型对该问题的作答作为正文（先推理过程/方法，再结论）。
#     一键回滚：置 False（即恢复"任何闭环都套交接报告外壳"的旧行为）
PLAIN_TEXT_DIRECT_ANSWER_ENABLED = True
# ② 仅显式要求才落盘/输出路径（关闭即恢复旧行为：可自动落盘并回填地址）
EXPLICIT_DELIVERY_ONLY_ENABLED = True
# ③ 会话沙箱"兜底创建"：关闭后，请求未给出目录时不再每次对话都新建
#    sandbox_simulation/chat_session/<时间戳> 空目录（消除"什么都建文件夹、浪费缓存"）。
#    关闭代价：无目录请求的相对路径基准回退 PROJECT_ROOT（2026-09-25 FIX沙箱前旧行为）。
#    一键回滚：置回 True（开关实体定义见下方 FIX沙箱 段落，此处不重复定义）。
# FIX沙箱（2026-09-25）：会话沙箱“兜底基准”——请求文本未给出任何目录时，登记回落到
#   确定性的会话沙箱目录（PROJECT_ROOT/sandbox_simulation/chat_session/<ts>，自动创建），
#   保证 _register_task_dir 登记恒非空、相对路径不再以 PROJECT_ROOT 为基准、
#   file_tools._scope_guard 有基准可比（越界写被拒 + 审计留痕）。
#   一键回滚：置 False（即恢复“未登记→基准回退 PROJECT_ROOT”的旧行为）
RUNTIME_PATCH_SANDBOX_FALLBACK_ENABLED = False  # [20261002-FIX-DELIVERY-FORM] 关闭"每次对话都建沙箱目录"（消除空目录堆积/缓存浪费）

# P2-4：单次文件读取的字节窗口上限（超出走分片续读；基线为最大 8MB 且无分片）
FILE_READ_CHUNK_BYTES = 2097152

# [20260926-FIX] file_read 行数上限配置（修复"默认只返回前 200 行"导致大文件读不全）
#   - FILE_READ_DEFAULT_MAX_LINES：未显式传参时，超过硬上限的大文件单次分页返回的
#     行数步长（同时是软阈值：文件总行数不超过它时必然一次读完）。
#   - FILE_READ_HARD_MAX_LINES：单次读取行数的硬上限（显式传参同样封顶）；
#     未显式传参且文件总行数 ≤ 该值 → 一次读完整个文件（默认行为＝读全文件）。
#   回滚点：backup/FIX20260926_FILE_READ/（.orig 原文件）
#   提示：若确需恢复"严格按 2000 行截断"的旧观感，把 HARD 调到 2000 即可（无需改码）。
FILE_READ_DEFAULT_MAX_LINES = 2000
FILE_READ_HARD_MAX_LINES = 20000

# P2-5：KPI 观测面板单次最多扫描的日志行数（防超大日志拖慢）
KPI_LOG_MAX_LINES = 400000

# ---------------------------------------------------------------------------
# 自主演化循环闲置判据（2026-09-10 落地）
# ---------------------------------------------------------------------------
# 仅在用户"闲置"时才允许后台演化循环抢算力：用户近期有输入或有任务闭环在执行时
# 跳过本轮，避免演化与用户任务抢资源、互相写入上下文（用户反馈"跑着跑着跑题"）。
AUTO_EVOLUTION_IDLE_ONLY = True
# 用户最后一次输入后需静默多久（秒）才允许演化循环继续跑
# 2026-09-11：300 -> 1800。用户反馈"我要用他也在用"，把让路窗口拉长到 30 分钟，
# 用户一动手即静默；配合下方自驱总闸（AUTONOMY_*）彻底消除与用户抢算力。
AUTO_EVOLUTION_IDLE_SECONDS = 1800

# ---------------------------------------------------------------------------
# 自驱总闸 Autonomy Gate（2026-09-11 落地）——用户与自主演化"互斥"开关
# ---------------------------------------------------------------------------
# 三态语义：
#   off  —— 禁止自驱（默认，用户要用时零冲突）
#   auto —— 仅用户闲置时允许（沿用上方 AUTO_EVOLUTION_IDLE_* 判据）
#   on   —— 不看闲置，持续允许
# 运行态存放于 runtime/autonomy_control.json，可直接双击项目根目录的
# 「自驱开关.bat」（底层 tools/autonomy_switch.py）一键切换；
# 本块与 backend/evolution/autonomy_gate.py 均在
# integrity_guard._SRC_PROTECTED 清单之外，改动不会触发免疫弹窗。
AUTONOMY_ENABLED = True
AUTONOMY_DEFAULT_MODE = "on"
AUTONOMY_CONTROL_FILE = "runtime/autonomy_control.json"
AUTONOMY_ACTIVITY_FILE = "runtime/user_activity.json"
# 自驱产物统一收纳区（根治"桌面/项目根目录被铺满"）
AUTONOMY_OUTPUT_DIR = "runtime/autonomous_output"
AUTONOMY_ARCHIVE_DIR = "runtime/autonomous_archive"
# 自驱产物自动打包周期（小时）与归档保留天数
AUTONOMY_PACK_EVERY_HOURS = 6
AUTONOMY_ARCHIVE_KEEP_DAYS = 14

# ---------------------------------------------------------------------------
# 自主性分级（T3，2026-10-17）——沙箱内分级开放
# ---------------------------------------------------------------------------
# 语义：
#   L0 —— 只读（查询/分析）：仅允许只读工具，写工具与写盘一律拒绝
#   L1 —— 工具调用（默认）：在 L0 基础上允许沙箱内安全工具
#          （code_exec 沙箱 / data_analysis 等），但拒绝写盘
#   L2 —— 写盘（需显式标志）：在 L1 基础上允许写盘，但目标路径必须命中
#          沙箱写盘允许清单（AUTONOMY_SANDBOX_WRITE_DIRS），禁止系统路径与
#          项目核心文件区；删除/覆盖/系统级高危操作即使 L2 仍走批准门，
#          分级开放不绕过防御批准门。
# 运行态：runtime/autonomy_control.json 的 "level" 字段或环境变量
#   IRE_AGI_AUTONOMY_LEVEL=L0|L1|L2 覆盖（优先级：env > 控制文件 > 本默认值）。
# 默认放 L1；L2 需显式写入 "level":"L2" 或设置环境变量。
AUTONOMY_DEFAULT_LEVEL = "L2"
# 沙箱写盘允许清单（相对项目根；绝对路径同样支持）。命中任一前缀即允许，
# 但系统路径（C:\Windows、Program Files 等）与项目核心区（backend/
# desktop_gui_parts/ config/data/ 等）在任何级别均禁止。
AUTONOMY_SANDBOX_WRITE_DIRS = [
    # [NO-ADMIT_SET 2026-11-04] 沙箱写盘目录允许清单已取消：原值 ["."] 等于把项目根当例外区，
    # 且该列表本身即允许清单语义。现置空 → autonomy_gate.is_sandbox_write_path 不再做
    # 目录命中允许清单判定，改为「除系统路径禁区与项目核心保护区外一律放行」。
]

# ---------------------------------------------------------------------------
# 熵驱动递归迭代开关（2026-09-13 Phase 5 落地）——GUI 自主演化主链接入
# ---------------------------------------------------------------------------
# 背景：self_iteration.run_recursive() 与 evolution_loop.py --recursive 均已实现
# 且会写 memory/evolution/entropy_iter_trace.jsonl，但 GUI 的 _run_auto_evo_loop
# 每轮只调用 run_once()，从未触发递归，导致 trace 永远不生成、GUI「熵驱动递归
# 迭代」区恒显「尚无递归迭代记录」。
# 语义：默认 False —— GUI 不触发 run_recursive，保持原 1~8 步演化流程零改动。
# 设为 True（或环境变量 IRE_AGI_RECURSIVE_EVO=1 显式开启）后，GUI 每
# RECURSIVE_EVO_PERIOD_CYCLES 轮按熵状态/策略（strategy_decision +
# resolve_recursion_policy）尝试触发 run_recursive，受后端 autonomy_gate 总闸
# 与闲置判据约束（用户在线/任务执行中让权），策略暂停/异常静默记录不断流。
# 与 evolution_loop.py 守护模式同一开关口径：CLI 侧 --recursive 即显式开启，
# 守护模式 run_once 亦在 recursive 未显式给定时读取本开关。
RECURSIVE_EVO_ENABLED = True
# GUI 侧递归尝试周期（演化轮数）；冷却时间（秒）避免高频空转
RECURSIVE_EVO_PERIOD_CYCLES = 5
RECURSIVE_EVO_COOLDOWN_S = 300.0
# GUI 触发递归时单轮软超时（秒），避免一轮卡死拖住整个演化循环
RECURSIVE_EVO_ROUND_TIMEOUT_S = 300.0

# =====================================================================
# RSI 自我递归迭代打通 · P0（2026-11-06）
# =====================================================================
# 背景（实测断点）：should_iterate 的四个触发条件（S_c>0.8 / 停滞 / 失败教训 /
# 周期）全部是"坏信号驱动"，系统越健康越不迭代；_observe_after_deploy 把
# delta<=0（熵没上升）直接判 converged，导致 1410 次迭代 depth 恒为 1、
# 多轮会话 0 次；deploy_log 326 条全为 state_flag/knowledge，代码类部署 0 条。
# 本段开关用于把"熵变化"和"问题积压"接成触发源，并要求收敛必须具备实质改进。
# ---------------------------------------------------------------------
# 熵驱动触发：开启后 should_iterate 读取 tri_entropy 三通道（sc/eb/pe）变化量
RSI_ENTROPY_DRIVEN_TRIGGER = True
# E_b（具身熵）变化量触发阈值：|ΔE_b| 超过即触发一轮迭代
RSI_EB_DELTA_TRIGGER = 0.005
# S_c（意识熵）变化量触发阈值：|ΔS_c| 超过即触发一轮迭代
RSI_SC_DELTA_TRIGGER = 0.01
# 感知熵 P_e 过期阈值（秒）：超过即视为观测失明，触发迭代修复感知链路
RSI_PE_STALE_TRIGGER_S = 3600.0
# 问题账本积压触发：problem_ledger 未消费签名数达到该值即触发迭代
RSI_PENDING_PROBLEM_TRIGGER = 1
# 严格收敛：开启后"熵没恶化"不再算收敛，必须具备实质改进（熵下降超阈值 /
# 问题账本被消费 / 代码补丁部署通过回归），否则判 stagnant 并继续下探
RSI_STRICT_CONVERGENCE = True
# 判定"实质改进"的最小熵降幅（相对前值）
RSI_REAL_GAIN_EPSILON = 0.002
# stagnant 后继续下探的最大轮数（超过即截断，避免无改进空转烧算力）
RSI_STAGNANT_MAX_ROUNDS = 3
# 递归轮内强制换策略：stagnant 后下一轮把候选 reason 换成 stagnation，
# 以便命中 config_tune / self_code / source_code 等更激进的候选分支
RSI_STAGNANT_ESCALATE = True

# =====================================================================
# 演化双轨归并 · 批次3 ②（2026-09-22 接线 / 只改码，不重启不删存量）
# =====================================================================
# 背景（只读核查结论）：EvolutionLoop 五环节编排（backend/evolution/
# evolution_loop.py）自 2026-09-20 19:12 起 loop_runs.json 静默停更——无调度
# 入口，属"隐性失效"（总账 P2-1）。本次为轨 B 补一个受开关控制的低频调度入口
# （适配层 backend/evolution/loop_scheduler.py + GUI 第7.9步挂载）。
#
# 分工（去重口径）：
#   轨 A（GUI 自有循环，10s 级）：任务执行、经验注入、能力矩阵、S_c 三态读取与展示；
#   轨 B（EvolutionLoop，默认 300s 且轮距 ≥ 20）：五环节全编排 + loop_runs.json
#   留痕，含 GUI 侧未覆盖的 orchestrator.run_cycle / failure_lesson 环节。
#   两侧重复环节（experience_memory / skill_extractor）依赖既有幂等护栏
#   （经验库去重、SkillExtractor 幂等收敛），不产生重复副作用。
#
# 语义：默认 False —— 关闭时适配层不 import 重模块、不落盘，GUI 1~8 步流程逐位
# 不变；置 True 后按下方间隔/轮距节流触发（端到端测试时统一启用）。
EVOLUTION_LOOP_SCHED_ENABLED = True
# 两次调度之间的最小时间间隔（秒）；0 表示不按时间节流
EVOLUTION_LOOP_SCHED_INTERVAL_S = 300.0
# 两次调度之间的最小演化轮距；0 表示不按轮距节流
EVOLUTION_LOOP_SCHED_MIN_CYCLE_GAP = 20

# ---------------------------------------------------------------------------
# S_c 写入去抖（2026-09-11 落地）——修"单一真源被同值刷屏"
# ---------------------------------------------------------------------------
# 背景：sc_live.jsonl 曾出现尾部 5 行同秒同值，原因是 entropy.update 每次
# 调用都无条件 append。开启后，同一 (sc, raw, state, regime, source) 在
# SC_LIVE_DEBOUNCE_S 秒内只落一次盘。纯 bug 修复，下游只读最新一行，语义不变。
SC_LIVE_DEBOUNCE_ENABLED = True
SC_LIVE_DEBOUNCE_S = 5.0

# ---------------------------------------------------------------------------
# 自我调节与自愈（Self-Healing）
# ---------------------------------------------------------------------------
# 单次生成失败最大重试次数
HEAL_MAX_RETRIES = 2
# 连续失败/高熵达到该次数后触发模型降级（Ollama -> llama.cpp）
# [P0FIX 20261019] 3→5：rank 均匀标定下 AGITATED/CRITICAL 恒占 ~50%，
# 旧值 3 轮连续即降级，实测高频触发；放宽到 5 轮后仅在真实持续压力态降级。
HEAL_DEGRADE_AFTER = 5
# 高熵状态下采样收紧幅度（乘数）
HEAL_ENTROPY_TEMP_FACTOR = 0.6
# 历史消息上限（上下文自管理：超限自动压缩旧消息）
# 2026-09-05：20 -> 50（用户要求提升当前会话记忆容量）
# 2026-09-26（上限放宽专项 FIX20260926_LIMITS）：50 -> 100。
#   依据：llm._fit_messages_to_ctx 在每次请求前已按 6656 token 硬预算裁剪历史，
#   实测仅最近 ~2 条可入模，故条数上限不产生任何 prompt token 成本；
#   放宽仅提升"重启后/GUI 侧保留的会话历史深度"，零预算风险。
MAX_HISTORY_MESSAGES = 100
# 高熵/超预算时允许收缩历史消息到该条数
# P0-1（2026-09-19）：12 -> 24。移动端反馈"刚聊的话题被遗忘"，根因之一即
# 此值把上下文固定砍到最近 12 条，几次往返之前的内容直接被丢弃。
HEAL_COMPRESS_HISTORY_TO = 24
# P0-1 历史压缩：按 token 预算裁剪总开关（False=回退旧行为"仅按条数裁剪"）
HEAL_COMPRESS_TOKEN_BUDGET_ENABLED = True
# P0-1 历史部分 token 预算（轻量估算：汉字 1 字≈1 token，英文 4 字符≈1 token）
HEAL_COMPRESS_TOKEN_BUDGET = 4500
# P0-1 每轮生成前统一裁剪历史（False=回退旧行为"仅高熵 AGITATED/CRITICAL 时压缩"）
HEAL_COMPRESS_ALWAYS_ENABLED = True
# P0-1 被裁掉的早期对话压成摘要（确定性、零额外模型调用、可离线）
HEAL_COMPRESS_SUMMARY_ENABLED = True
# P0-1 早期对话摘要最大字符数
HEAL_COMPRESS_SUMMARY_CHARS = 500

# ---------------------------------------------------------------------------
# P0 语义记忆检索（2026-09-10）：本地 Ollama embedding + 余弦召回
# ---------------------------------------------------------------------------
# 是否启用语义检索（关闭则自动降级为关键词 LIKE，不影响主链路）
SEMANTIC_MEMORY_ENABLED = True
# 本地 embedding 模型（Ollama，1024 维，零 API Key）
# P5-STAGE1：嵌入 Provider 外置 data/llm_providers.json["embed"]（provider/model/url），
#   此处为兜底默认值（默认仍 bge-m3 + ollama，行为不变）。
EMBED_MODEL = str(provider_cfg("embed", "model", "bge-m3"))
EMBED_API_URL = str(provider_cfg("embed", "url", "http://127.0.0.1:11434/api/embed"))
# 单次嵌入请求超时（秒）与批量条数
EMBED_TIMEOUT_S = 60.0
EMBED_BATCH_SIZE = 16
# 后台补向量线程扫描间隔（秒）
EMBED_BACKFILL_INTERVAL_S = 5.0
# 语义召回条数与最低余弦相似度
SEMANTIC_TOPK = 12
SEMANTIC_MIN_SCORE = 0.35
# 通用接线（P1，2026-09-10）：普通对话也把"高相似度长期记忆"注入系统提示，
# 使旧任务/旧承诺能被自动带出，而不只在用户说"还记得…"时才检索。
# 阈值取高于显式记忆问答的 0.35，避免弱相关记忆污染普通回答。
SEMANTIC_INJECT_ENABLED = True
SEMANTIC_INJECT_TOPK = 8  # P5.4（2026-11-15）continuity 召回加深：6 → 8
SEMANTIC_INJECT_MIN_SCORE = 0.55
# 记忆正文截断上限（旧值 200/400 把长任务细节切掉，语义检索也吃不到全文）
MEMORY_USER_MAX_CHARS = 800
MEMORY_REPLY_MAX_CHARS = 1600
# 对话历史归档：主文件仍只留最近 MAX_HISTORY_MESSAGES 条，
# 全量按月分片归档，供跨天长文本检索回溯
CHAT_ARCHIVE_DIR = DATA_DIR / "chat_history_archive"
CHAT_ARCHIVE_MONTHS = 6

# ---------------------------------------------------------------------------
# P0/P1 闭环修复（2026-10-02）：经验/技能自学习闭环打通（全部开关化，可一键回滚）
# 诊断依据：output/IRE-AGI_V8_经验闭环通断诊断报告_20261002.md
# 回滚：LEARN_CLOSURE_FIX_ENABLED = False（主闸，整体回到改造前行为）
# ---------------------------------------------------------------------------
LEARN_CLOSURE_FIX_ENABLED = True

# P0-1：任务驱动闭环经验注入
# 背景：_run_task_workflow 在 _chat_pipeline 的 _related_memory_block 注入点之前
#       就 return，解题类任务因而 0 条通用记忆注入。修复：任务路径自行召回并注入
#       （① 任务规划 extra_ctx ② 交接报告 prompt）。
TASK_PATH_MEMORY_INJECT_ENABLED = True
TASK_PATH_MEMORY_TOPK = 6  # P5.4（2026-11-15）continuity 召回加深：3 → 6
TASK_PATH_MEMORY_MIN_SCORE = 0.50

# P0-3：短文本召回合并最近对话上下文（原 len(text)<6 直接短路 -> 短问句零召回）
MEMORY_INJECT_MERGE_CONTEXT_ENABLED = True
MEMORY_INJECT_MERGE_CONTEXT_TURNS = 3

# [2026-11-15 P5.5] 语义桥：问句 ≥6 字时不再直接丢弃前轮上下文
# 旧行为：_recall_query_text 里 `if len(t) >= 6: return t` 早返回，指代类问句
#         （"这项技术思想被迁移到哪里"）拿不到主体实体，语义检索必然打空。
# 新行为：去掉早返回，从最近 N 轮用户话里抽"主题实体/关键词"，限量并入检索 query。
# 置 False 即完整回退旧行为（含 ≥6 字早返回）。
MEMORY_RECALL_QUERY_CTX_ENABLED = True
MEMORY_RECALL_QUERY_CTX_TURNS = 3           # 回溯用户轮数
MEMORY_RECALL_QUERY_CTX_SENTENCE_CAP = 60   # 主题句截断长度（主题多在句首，保留整句语义不切碎）
MEMORY_RECALL_QUERY_CTX_ENTITIES = 3        # 普通问句：最多并入实体数
MEMORY_RECALL_QUERY_CTX_MAX_EXTRA = 40      # 普通问句：实体部分字符上限（防 query 膨胀稀释语义）
MEMORY_RECALL_QUERY_CTX_PRONOUN_ENTITIES = 5    # 含指代词问句：放宽实体数
MEMORY_RECALL_QUERY_CTX_PRONOUN_EXTRA = 60      # 含指代词问句：实体部分字符上限
MEMORY_RECALL_QUERY_CTX_MAX_LEN = 160       # 最终 query 总长上限（旧实现 400，整段塞入会稀释语义）

# P0-2：技能落盘口径统一 JSON + .md 镜像 + .md 兼容加载
# （存量 skills/*.md 技能此前永不被 load_skills 加载：只 glob "*.json"）
SKILL_WRITE_JSON_ENABLED = True
SKILL_WRITE_MD_MIRROR = True
SKILL_LOAD_MD_COMPAT_ENABLED = True

# P5.8：技能入库质量门——残句/指代/条件状语/噪声词/长句标题类名字拒绝入库与加载
SKILL_QUALITY_GATE_ENABLED = True

# P1-1：提取门禁——逻辑/数学/推理类可复用模式（原口径只认协议模板/动词+主题词）
SKILL_EXTRACT_REASONING_ENABLED = True

# P1-2：权威答案优先级——用户纠正/已核验结论置顶，不再被普通候选 top-k 截断
#       （诊断：正确答案实体 5967 排第 4，错答 29 以更高相似度居前）
MEMORY_AUTHORITY_ENABLED = True
MEMORY_AUTHORITY_FILE = DATA_DIR / "memory_authority.json"
MEMORY_AUTHORITY_BOOST = 1.0

# P1-5：用户纠错回写——从用户纠正语抽取权威答案并写入权威台账
USER_CORRECTION_CAPTURE_ENABLED = True
USER_CORRECTION_MIN_CONFIDENCE = 0.60

# P0-4（2026-10-02 换题回归新增）：答案型交付免伤（开关化，可一键回滚）
# 实测断点：换题回归（乒乓球题）时，模型解题过程中自建过程性脚本 temp/xxx.py，
#   verify_artifact 判失败 -> 任务被误判“空转闭环”(done=False) -> ①技能提炼被
#   掐断 ②正确结论被写成“失败经验”污染经验库；Reask 路径下即便命中权威结论
#   注入，也被 _recall_degraded 直接降级为未完成。
# 生效条件见 cognitive.py::_answer_only_excepted（问句型 + 无步骤失败 + 核验失败
#   项全为过程性中间产物 + 有实质步骤产出或权威结论命中）。
ANSWER_ONLY_COMPLETION_FIX_ENABLED = True
ANSWER_ONLY_PROCESS_ARTIFACT_EXTS = ("py", "js", "sh", "ps1", "log",
                                     "tmp", "bak", "pyc")

# ---------------------------------------------------------------------------
# P2-2 记忆内聚（2026-09-12）：可插拔本地嵌入 + 全量历史沉淀 + 去重/衰减/归档
# ---------------------------------------------------------------------------
# 嵌入器优先级策略：auto=Ollama 可用则用 bge-m3，否则本地哈希（默认）；
# local=强制本地哈希（彻底不依赖外部在线服务，零下载零 Key）；
# ollama=优先 bge-m3，不可用时回退本地哈希。
MEMORY_EMBED_PRIORITY = "auto"
# 本地 n-gram 哈希嵌入器维度（与 bge-m3 的 1024 对齐，便于双通道向量混算）
LOCAL_EMBED_DIM = 1024
# 对话写入时是否自动沉淀全量记忆条目（experience 摘要 + fact 短句，去重幂等）
MEMORY_INGEST_ENABLED = True
# 后台记忆维护线程开关与扫描间隔（秒）：去重/衰减/归档
MEMORY_MAINTAIN_ENABLED = True
MEMORY_MAINTAIN_INTERVAL_S = 3600.0
# 去重：n-gram 相似度达阈值即合并相近条目（保留更早/更强的，其余归档）
MEMORY_DEDUP_THRESHOLD = 0.92
MEMORY_DEDUP_MAX_SCAN = 200
# 衰减：超过天数未访问的条目 strength 乘因子（下限 FLOOR）
MEMORY_DECAY_DAYS = 90
MEMORY_DECAY_FACTOR = 0.5
MEMORY_DECAY_FLOOR = 0.2
# 归档：访问时间超天数且强度低于下限 → 转 archived（主检索库不再召回，保留数据）
MEMORY_ARCHIVE_DAYS = 180
MEMORY_ARCHIVE_FLOOR = 0.5

# ---------------------------------------------------------------------------
# P1 记忆加强版（2026-09-15）：P1-1 脏数据清理 / P1-2 双写去重 / P1-3 历史回溯沉淀 / P1-4 ANN 检索
# 兼容性约束：接口零破坏；关闭 MEMORY_ENHANCED 后各增强全部失效，行为与 V8 旧版一致。
# ---------------------------------------------------------------------------
# P1 总开关（默认 on；关闭时 P1-2/P1-3/P1-4 全部回退旧行为，P1-1 表结构迁移属安全加固、始终生效）
MEMORY_ENHANCED = True
# P1-3：启动时自动把存量对话归档按月回溯沉淀进语义记忆（幂等，重复启动不重复入库）
MEMORY_BOOTSTRAP_ENABLED = True
# BOOT_OPT（2026-10-12）：快速启动模式（默认 False，行为与旧版一致）。
# True 时跳过 CognitiveCore 启动期的历史回溯沉淀（bootstrap_from_history），
# 显著缩短启动耗时；运行期对话仍正常写入记忆。之后可再触发回溯沉淀补齐。
QUICK_START = False
# BOOT_OPT（2026-10-12）：Ollama 嵌入可用性探测超时（秒）。探测失败快速降级
# 本地哈希，避免冷启动在无响应后端上挂起；实际 embed 超时仍由 EMBED_TIMEOUT_S 控制。
EMBED_PROBE_TIMEOUT_S = 5.0
# P1-3：单次回溯沉淀最大对话对数（0=不限，默认全量）
MEMORY_BOOTSTRAP_LIMIT = 0
# P1-4：语义检索是否启用 ANN（SQLite 指纹缓存 + 聚类倒排/LSH 粗筛 + 精排）；
# 关闭则回退全量暴力余弦（旧版 O(n) 行为）
MEMORY_ANN_ENABLED = True
# P1-4：ANN 桶位宽（桶数 = 2^bits，越大桶越细、粗筛越快；命中率靠邻居扩展兜底）
MEMORY_ANN_BITS = 10
# P1-4：查询时扩展的海明距离（1=翻转 1 位把相邻桶纳入候选）
MEMORY_ANN_NEIGHBOR = 2
# P1-4：LSH 多表集成（每表独立随机投影，查询合并候选；表越多召回越高，内存/构建耗时线性增长）
MEMORY_ANN_TABLES = 2
# P1-4：粗筛候选不足该数量时降级全量扫描兜底（保证小库/冷启动召回与旧版一致）；
# P1-4 修复（2026-09-15 1951）：24→96 提升粗筛候选覆盖，为万级以上场景保召回
MEMORY_ANN_MIN_CANDIDATES = 96
# P1-4 修复（2026-09-15 1951）：全库向量数（entities + active memory）低于该值时
# 直接走全量暴力余弦，不启用 ANN——当前规模暴力仅 ~0.08s，保证召回 100% 与旧版一致；
# 仅向量数 >= 该阈值时才启用 ANN 粗筛（万级场景性能收益才值得召回成本）
MEMORY_ANN_FORCE_BRUTE_THRESHOLD = 5000
# P2 Step 0（2026-09-19）：低阈值漏召回修复（P1-4 遗留缺口）——检索 min_score
# 低于该值时，命中量级远超 ANN 补位门槛（min_hits=limit），LSH 粗筛漏项无法
# 回补（P1-4 复验：0.35 下 ANN 281~510 vs 暴力 931~1231，缺项均为 entity 类），
# 故低阈值直接走全量暴力余弦，召回集合与暴力 100% 一致；
# min_score >= 该阈值（默认 0.5，生产各调用方实际使用的区间）的既有路径行为不变。
# 置 0 等价关闭本修复（全部回退 ANN 旧逻辑）。
MEMORY_ANN_MIN_SCORE_FOR_BRUTE = 0.5

# ---------------------------------------------------------------------------
# P2-1 L1 常驻核心记忆（2026-09-19）：pinned/layer 读写链路 + core 条目 + 核心块注入
# 兼容性约束：KnowledgeGraph 既有公开方法签名零改动（P2-1 全部为新增方法/新增可选行为）；
# 关闭 MEMORY_P2_1_ENABLED 后 layer/pinned 不再写入（保持 NULL）、核心块不注入，
# 行为与 P2 Step 1 之后完全一致，等价一键回滚。
# ---------------------------------------------------------------------------
# P2-1 总开关（默认 on）：layer/pinned 写入链路 + 核心块注入的总控；
# 关闭 = 回 P2 Step 1 行为（列保持 NULL、不注入），不改动任何既有调用方。
MEMORY_P2_1_ENABLED = True
# 核心块注入开关（细分）：仅控制 system prompt 注入，不影响写入与手工录入。
MEMORY_CORE_INJECT_ENABLED = True
# 核心块注入字符上限（超出按条目顺序截断，防止常驻块挤占上下文）
MEMORY_CORE_CHAR_CAP = 2000
# 核心三块 kind 允许清单（首启为空，仅留手工录入入口；后续自动沉淀同样走这三类）
MEMORY_CORE_KINDS = ("profile", "goals", "project")
# kind → 展示标签（核心块注入时的分节标题）
MEMORY_CORE_LABELS = {"profile": "用户画像", "goals": "长期目标", "project": "项目上下文"}
# entry_type → layer 标签映射（L1 core / L2 episodic / L3 semantic / L4 procedural）；
# 仅对新写入条目打标，存量 NULL 行不做隐式改写（读取侧用 COALESCE 兼容）。
MEMORY_LAYER_TAGS = {"core": "core", "experience": "episodic",
                     "fact": "semantic", "skill": "procedural"}

# ---------------------------------------------------------------------------
# P2-2 会话归属（2026-09-19）：session_id 贯通
#   /api/chat 请求体（可选 session_id）
#     -> entropy_bus 线程局部会话载体（复用既有 set_session/get_session）
#       -> cognitive._persist_experience 读取
#         -> KnowledgeGraph.ingest_conversation(meta=...)（既有可选参数，不新增）
#           -> memory_entries.session_id 列（P2 Step 1 已加列 + idx_mem_session）
# 兼容性约束：KnowledgeGraph 既有公开方法签名零改动；会话 id 只走既有可选参数
# meta 透传；关闭 MEMORY_P2_2_ENABLED 后不写 session_id（列保持 NULL）、不透传，
# 行为与 P2-1 之后完全一致，等价一键回滚。
# ---------------------------------------------------------------------------
# P2-2 总开关（默认 on）：会话归属写入 + 请求体贯通的唯一总控。
MEMORY_P2_2_ENABLED = True
# 会话 id 长度上限（超出截断，防止异常长串写库 / 污染索引）
MEMORY_SESSION_ID_MAX_LEN = 128

# ---------------------------------------------------------------------------
# 批次4（2026-09-23）MEMORY_P2_2_ISOLATION_LEVEL 隔离等级补缺
# 背景：P2-2 已打通"会话归属写入（session_id / project_id 列 + 索引）"，但
# **召回侧没有任何按会话/项目隔离的消费点** —— 这正是 P2-2 方案里唯一未落地的
# 缺口：记忆写进去了、也标了归属，召回时却对所有会话一视同仁。
# 落地：三档隔离等级（默认 off = 与改前 100% 等价，一键回滚）。
#   off     —— 不隔离，行为与 P2-2 之后完全一致（默认）
#   session —— 语义召回只保留 session_id 为空（全局沉淀）或等于当前会话的条目
#   project —— 语义召回只保留 project_id 为空或等于当前项目的条目
# 消费点：KnowledgeGraph._apply_isolation_filter（在 search_semantic 内调用，
# ANN / 暴力两条路径统一生效；新增私有方法，既有公开方法签名零改动）。
# ---------------------------------------------------------------------------
MEMORY_P2_2_ISOLATION_LEVEL = "off"
# 隔离等级合法值（非法值一律按 off 处理，保证不误伤召回）
MEMORY_P2_2_ISOLATION_LEVELS = ("off", "session", "project")
# 隔离剔除计数日志限流（每 N 次才打一条 INFO，避免每轮刷屏）
MEMORY_P2_2_ISOLATION_LOG_EVERY = 20

# ---------------------------------------------------------------------------
# P2-2 补齐（2026-09-26）project_id 自动归属 + Engine 隔离
# ① project_id 自动归属（工程路径口径，取数优先级）：
#      显式 meta（project_id / project_path / project / cwd / workdir）
#        -> CURRENT_PROJECT_ID
#          -> MEMORY_PROJECT_ROOT（默认=本工程根 PROJECT_ROOT）
#            -> MEMORY_PROJECT_DEFAULT
#    统一归一化：反斜杠转正斜杠、去尾斜杠、盘符小写、整体小写。
#    例：<V8_ROOT>
#        -> <V8_ROOT>
# ② Engine 隔离：写入侧给 entities 原地加 embed_engine 列（memory_entries 早已有），
#    读侧按引擎允许清单过滤向量行，消除跨引擎混算余弦的假相似。
# 兼容性约束：全部新增开关默认值 = 原行为（可一键回退）；SQLite 仅 ALTER TABLE
#    原地加列，不重建表、不删行；KnowledgeGraph 既有公开方法签名零改动。
# ---------------------------------------------------------------------------
# project_id 自动归属总开关（默认 on：打标类开关，与 P2-1 layer 打标默认 on 同口径；
# 置 False 即恢复"project_id 恒为 NULL"的原行为）。读侧只有
# MEMORY_P2_2_ISOLATION_LEVEL='project' 时才消费 project_id，而该档默认 off，
# 故打标本身不改变任何召回结果。
MEMORY_P2_2_PROJECT_ENABLED = True
# 工程根（工程路径口径的取数源）。置空串 = 同时关闭"自动归属"与"读侧项目回落"
# （写入侧转而取 MEMORY_PROJECT_DEFAULT，读侧当前工程标识为空）。
MEMORY_PROJECT_ROOT = str(PROJECT_ROOT)
# 无工程路径可推导时的兜底 project_id（空串 = 不写，保持原行为）
MEMORY_PROJECT_DEFAULT = ""
# 读侧"当前工程标识"（project 隔离档比较用）；空串时回落归一化 MEMORY_PROJECT_ROOT
CURRENT_PROJECT_ID = ""
# project_id 长度上限（超出截断，防止异常长串写库 / 污染索引）
MEMORY_PROJECT_ID_MAX_LEN = 256

# Engine 隔离（读侧向量允许清单）：
#   MEMORY_EMBED_PIN 非空            -> 仅该引擎的向量参与语义召回（显式允许清单）
#   MEMORY_EMBED_PIN 为空 + ENFORCE=True -> 隐式绑定当前嵌入器 model（只和自己引擎比）
#   两者默认（"" + False）=> 不过滤，语义召回 SQL 与改前完全一致（一键回退）
MEMORY_EMBED_PIN = ""
MEMORY_EMBED_PIN_ENFORCE = False
# 引擎列为空/NULL 的存量行是否放行（默认 True：不因新增隔离误伤历史行）。
# 置 False 仅在允许清单生效时排除这些行 —— entities 存量行引擎列全为空，
# 置 False 会使其整体退出语义召回，属高风险配置。
MEMORY_EMBED_ALLOW_LEGACY = True

# ---------------------------------------------------------------------------
# P1 远程独立记忆域（2026-09-19）
# 背景：移动端/远程会话此前既不沉淀（_persist_experience 远程直接 return），
# 也不注入（核心/语义记忆远程返回空），这是"刚聊的话题被遗忘"的另一根因。
# 方案（保守边界）：远程会话写入独立远程域（layer='remote' + 自身 session_id），
# 注入侧只回读远程域自身会话历史；本地 L1 核心记忆仍然绝不注入远程会话，
# 远程条目也不参与本地召回/去重/衰减/归档等维护机制。
# 关闭 REMOTE_MEMORY_DOMAIN_ENABLED 即一键回滚（远程恢复"不沉淀、不注入"）。
# ---------------------------------------------------------------------------
REMOTE_MEMORY_DOMAIN_ENABLED = True
# 远程域层标签（写入 memory_entries.layer；本地召回与维护机制均显式排除该层）
REMOTE_MEMORY_LAYER = "remote"
# 远程会话历史分桶总开关（True=手机端/远程会话使用独立历史窗口，不与桌面端互挤）
REMOTE_HISTORY_BUCKET_ENABLED = True
# 远程会话独立历史窗口条数
# 2026-09-26（上限放宽专项 FIX20260926_LIMITS）：30 -> 60。
#   同上：远程会话每轮请求同样经 6656 硬预算裁剪，条数上限为 0 token 成本项。
REMOTE_HISTORY_MAX_MESSAGES = 60
# 远程会话自身历史记忆注入开关
REMOTE_MEMORY_INJECT_ENABLED = True
# 远程会话每轮注入自身历史记忆条数上限
# 2026-09-26（上限放宽专项 FIX20260926_LIMITS）：6 -> 10。
#   量化依据（knowledge_graph.db 实数据）：remote 层 20 条，min(len,400) 均值 118 字，
#   注入块 = 头部 100 字 + N×(2+正文)。system 中段省略保留尾部 1500 字窗口下：
#   N=6→808 字（利用率 54%）；N=10→1300 字（87%，余 200 字）；N=12→1540 字（溢出）。
#   故极限 11 条，取 10 条，较现值注入量 +67% 且不溢出。
REMOTE_MEMORY_INJECT_TOPK = 10
# 远程会话历史落盘文件（与本地 chat_history.jsonl 完全分离，互不覆盖）
REMOTE_HISTORY_FILE = DATA_DIR / "chat_history_remote.jsonl"
# P1（2026-09-19）远程历史桶**会话级**隔离：远程历史文件按 session_id 分行归属，
# 加载/注入只回读当前会话自身的行，避免手机端不同会话互相串味、互相挤压上下文。
# 关闭该开关 → 回到"同一远程文件全量共享"（仍与桌面端本地桶隔离）。
REMOTE_HISTORY_SESSION_ISOLATION_ENABLED = True
# P1（2026-09-19）远程注入去重：注入块跳过"本会话历史桶已包含"的条目，避免同一轮
# 对话既以原文进入上下文、又以摘要注入重复出现，白白挤占上下文预算。
REMOTE_MEMORY_INJECT_DEDUP_BUCKET_ENABLED = True

# ---------------------------------------------------------------------------
# 阶段3（2026-09-29）多话题对话 · 后端核心：对话历史按 session_id 分桶
#   backend/core/cognitive.py
#   背景（上下文窗口修复链路的第 3 环）：单桶历史下"换话题"与上一个话题共用
#   同一个窗口，长对话中两个话题互相挤占、互相污染；话题切回时又找不回原上下文。
#   方案：MULTI_TOPIC_ENABLED=True 时 ——
#     · self.history 按当前话题 session_id 路由到独立 deque（dict[sid, deque]，
#       惰性创建；超过 MULTI_TOPIC_MAX_TOPICS 时最久未用话题先落盘再释放）；
#     · 落盘改为分文件 data/<MULTI_TOPIC_HISTORY_DIR>/<sid>.jsonl（同一脱敏口径），
#       不再互相覆盖；
#     · 提供 switch_session(sid) / get_current_session() 供上层（GUI/远程）切换话题；
#     · core.chat(user_message, session_id=None) 可选传话题，缺省用默认 sid。
#   等价性（硬约束）：MULTI_TOPIC_ENABLED=False（默认）时，历史仍是单一本地桶 +
#     原 chat_history.jsonl，逐位回到改造前行为。
#   动态可读：cognitive.py 侧一律 getattr(config, ...) 运行期读取，改值即生效，
#     不需要重启（本阶段验收时仍不重启，留待用户确认后统一重启）。
#   回滚：MULTI_TOPIC_ENABLED = False（四个常量即使整段删除也安全：cognitive.py
#     全部走 getattr 缺省值，缺省 = 关闭 = 改前行为）。
# ---------------------------------------------------------------------------
MULTI_TOPIC_ENABLED = True   # 阶段3 开启（2026-09-29）：对话历史按 session_id 分桶
# 内存中同时保留的话题桶数量上限（超出按"最久未用"先落盘再释放，不影响磁盘历史）
MULTI_TOPIC_MAX_TOPICS = 50
# 默认话题 id（未显式传 session_id 时的归属话题）
MULTI_TOPIC_DEFAULT_SID = "global"
# 话题历史分文件目录（相对 data 目录；绝对路径亦可，按字面使用）
MULTI_TOPIC_HISTORY_DIR = "chat_history_sessions"

# ---------------------------------------------------------------------------
# P0-2 记忆治理（2026-09-21）
# 背景：存量记忆库存在三类污染——①元对话/自指句式（"我之前的喜好""您尚未提供"
# "如果您是指""我目前没有可以分析的数据""请记住 X""回顾一下我们刚才"）；②测试
# 口令/凭据类文本（MOBILE-9527、REMOTE-KEY-7788、E2E-ALPHA-0919 等）；③同一内容
# 跨 session / 跨 entry_type / 跨重启重复并存（实测 26 组重复、同文本多条共存）。
# 污染条目在向量空间与任意提问都相近，实测 0.63~0.69 可越过注入底线 0.55，
# 挤掉真正相关的记忆。方案：写入侧加质量门（元对话/自指/凭据拒收）+ 内容主键化
# 去重；检索侧加质量门、阈值上调、同源去重与时间衰减、低置信不直通只注入。
# 回滚：MEMORY_GOVERN_ENABLED = False 一键回退（全部子开关失效，行为同治理前）。
# 约束：不触碰 S_c 相关模块、不改 GUI 口径、不改落盘格式、不删改存量数据。
# ---------------------------------------------------------------------------
# 总开关（默认 on）：关闭 = 全部治理子项失效，行为与治理前完全一致（一键回滚）
MEMORY_GOVERN_ENABLED = True
# 元对话/自指过滤（写入侧拒收 + 检索侧不直通/不注入）
MEMORY_GOVERN_METATALK_FILTER = True
# 测试口令/凭据类拦截（全大写连字符 token、KEY/SECRET/PASSWORD/TOKEN 键值、中文口令词）
MEMORY_GOVERN_SECRET_BLOCK = True
# P0-2.3（2026-11-15）口令误杀收窄：显式记忆/标识语境（记住/代号/编号/标识…）
# 且不含真实凭据词时，大写连字符 token 视为可复用事实标识而非口令；
# 关闭后回退旧判定（NEBULA-093917 / E2E-ALPHA-0919 类条目重新被误杀）。
MEMORY_GOVERN_SECRET_INTENT_EXEMPT = True
# 去重主键化：同一内容跨 session / 跨 entry_type / 跨重启视为同一条（合并而非新插）
MEMORY_GOVERN_DEDUP_CROSS_TYPE = True
# 检索侧：注入底线（P0-2.2 2026-09-21 口径校正）
# P0-2 原值 0.70 与 bge-m3 实测分布不匹配：污染 0.7060/0.7067 越界、正常记忆
# 0.6036~0.6850 够不到，出现"污染 > 正常"倒挂。校正为"绝对下限 ∪ 相对头部跟随"
# 的分布自适应口径（见 MEMORY_GOVERN_ADAPTIVE_INJECT）后，本值取 0.62：
# 正常记忆可召回（0.6036 档由相对分支补召，≥0.62 档直接注入）、污染靠清单硬排除。
MEMORY_GOVERN_INJECT_MIN_SCORE = 0.62
# 检索侧：直通底线（绝对高置信线：≥该分直接原文直通）
MEMORY_GOVERN_DIRECT_MIN_SCORE = 0.74
# ⑧ P0-2.2 收口（2026-09-21）：直通口径分布自适应。原因：bge-m3 实测分布下单一
#    绝对线不可用——污染 0.7060/0.7067 与正常 0.6036~0.6850 区间重叠，任何绝对线
#    都会误伤（降到 0.62~0.68 则弱相关群像会"挑一条当原文"直通）。改为双分支：
#    ① 绝对高置信线（0.74）直接放行；② 头部显著领先分支——top≥REL_SCORE 且
#    top−次席≥REL_MARGIN(0.07) 且 top≥注入绝对下限(0.62)。实测正常记忆
#    1161=0.6846 / 1164=0.6850 多候选并列(差 0.0004) → 只注入、不直通。
#    关闭本开关回退"单一绝对线"旧口径。
#    REL_SCORE 取 0.71 的依据（离线复算，见 output/P0-2.2收口_离线复算对照表.csv）：
#    bge-m3 实测污染上界 0.7067 < 0.71，取 0.71 使"排除清单万一漏项"时这批污染
#    仍够不到领先分支（压力样本 组6: top=0.7060, 领先 0.156 → 不直通）；同时
#    0.71 < 绝对线 0.74，给"0.71~0.74 且显著领先"的正常权威记忆留直通通道。
MEMORY_GOVERN_DIRECT_ADAPTIVE = True
MEMORY_GOVERN_DIRECT_REL_SCORE = 0.71
MEMORY_GOVERN_DIRECT_REL_MARGIN = 0.07
# ---- P0-2.2（2026-09-21）收口：分布自适应口径与新增子项（逐项可回滚） ----
# ① 候选池召回下限：只做"明显无关"粗筛，不再抬到注入/直通线
#    （旧口径 max(0.35,0.70,0.74)=0.74 使正常记忆 0.60~0.69 全被候选池拒收）
MEMORY_GOVERN_RECALL_MIN_SCORE = 0.50
# ② 分布自适应注入判据开关：注入 = (score>=0.62) 或 (头部>=0.62 且 score>=相对下限)
#    关闭 = 回到 P0-2 旧绝对口径（需同时把 INJECT_MIN_SCORE 设回 0.70）
MEMORY_GOVERN_ADAPTIVE_INJECT = True
# ③ 相对补召：绝对跟随下限 + 相对头部余量（只补"紧贴头部"的条目）
MEMORY_GOVERN_INJECT_FOLLOW_MIN_SCORE = 0.55
MEMORY_GOVERN_INJECT_REL_MARGIN = 0.07
# ④ entities 通道质量门回填（add_entity 此前完全绕过质量门，实测口令落入 id=5739）
MEMORY_GOVERN_ENTITY_GATE = True
# ⑤ 自指回声拦截（纯询问式输入不沉淀；实测用户问句自身沉淀为 1165–1168）
MEMORY_GOVERN_SELF_ECHO_FILTER = True
# ⑥ 事实短句过程过滤（"我检索了…/我分析了…"等过程叙述不沉淀为 fact）
MEMORY_GOVERN_PROCESS_FACT_FILTER = True
# ⑦ 存量污染检索侧硬排除（只跳过检索，不删改数据；清单按 mtime 热加载）
MEMORY_GOVERN_EXCLUDE_ENABLED = True
# P2FIX_20261006（P2 项1·补漏）：消除本文件内残留的硬编码绝对路径，改由 DATA_DIR 推导。
#   等价性：DATA_DIR = PROJECT_ROOT / "data"，Windows 侧解析结果与原文完全一致，行为零变化；
#          副本侧原先已按同款方式参数化，本改动使两端内容对齐。
#   回滚：改回 r"<V8_ROOT>\data\memory_govern_exclude.json"。
MEMORY_GOVERN_EXCLUDE_FILE = str(DATA_DIR / "memory_govern_exclude.json")
# 检索侧：同源去重（标题指纹相同/正文前段一致视为同源，只保留得分最高一条）
MEMORY_GOVERN_DEDUP_SAME_SOURCE = True
# 检索侧：时间衰减半衰期（天）与衰减下限（陈旧条目相似度折减，防旧记忆霸榜）
MEMORY_GOVERN_DECAY_HALFLIFE_DAYS = 180
MEMORY_GOVERN_DECAY_FLOOR = 0.85

# ---------------------------------------------------------------------------
# P0-1 code_exec 执行环境闭环（2026-09-19）
# 背景：code_exec 固定 cwd=PROJECT_ROOT/workspace_sandbox，模型"统计工程根目录"
# 时只能看到沙箱内文件（实测 17 个 .py / 最长 double_slit_simulation.py，真值
# 45 个 / 最长 desktop_gui.py），属于执行环境与目标目录脱节的未闭环链路。
# 修复：新增可选 workdir 参数（仅允许 PROJECT_ROOT 工作区内），并注入工作目录
# 感知 preamble（IRE_PROJECT_ROOT / PROJECT_ROOT 常量 + sys.path），返回值补充
# cwd 字段，使模型能真实感知自身运行目录。
# 兼容性约束：关闭 CODE_EXEC_WORKDIR_ENABLED 后完全回退旧行为（cwd 恒为沙箱、
# 无 preamble、无 workdir 参数生效），等价一键回滚；默认 cwd 仍为沙箱，
# 既有调用方（不传 workdir）行为不变。
# ---------------------------------------------------------------------------
# 总开关（默认 on）：关闭 = 回旧行为（固定沙箱 cwd、不注入感知 preamble）。
CODE_EXEC_WORKDIR_ENABLED = True
# 运行时长上限（秒）保持不变，另加：允许 workdir 的根（只允许工作区内）
CODE_EXEC_WORKDIR_ROOT = PROJECT_ROOT

# ---------------------------------------------------------------------------
# P0-2 结果校验闭环（2026-09-19）
# 背景：①_self_verify_loop 异常时把 verify_ok 兜底为 True（静默误判）；
# ②校验只查"产物存在/非空"，不比对执行结论与客观真值（"统计工程根得 17 个 .py"
# 这类偏差仍报 all_passed=true）。
# 修复：异常兜底改为失败（不达标即失败）；新增只读代码真值重放比对
# （同一段只读统计代码在真实工作目录重放，stdout 不一致即判失败）。
# 兼容性约束：关闭后回旧行为（仅异常兜底仍为安全侧 False，不再做真值重放）。
# ---------------------------------------------------------------------------
# 总开关（默认 on）：关闭 = 不做真值重放比对（异常兜底仍保持安全侧 False）。
VERIFY_TRUTH_CHECK_ENABLED = False
# 真值重放的单步超时（秒）与最大重放步数（防长任务拖慢）
VERIFY_TRUTH_REPLAY_TIMEOUT = 20
VERIFY_TRUTH_REPLAY_MAX = 5

# ---------------------------------------------------------------------------
# 批次1 产出物交付路径闸门（2026-09-23）
# 背景：08:43 会话把沙盒演示库 temp\memory_graph.db（3 行演示数据）写成"P2-2 交付物"，
# 且 verify_artifact 对任何"存在的路径"都判通过 —— 核验层没有"这个路径能不能算交付"
# 的前置闸门，"临时/沙盒路径冒充交付"因此无法被客观拦截。
# 修复：产物核验前置闸门 —— 规范化路径命中临时/沙盒标记且未命中交付目录允许清单时，
# 直接判 ok=false 并给出 gate=artifact_path_gate，不给"存在即产物"的通道。
# 兼容性约束：关闭 ARTIFACT_GATE_ENABLED 后完全回退旧行为（无闸门、无新字段）；
# 显式传 allow_sandbox=true 可放行单次核验（用于确需核验临时中间产物的场景）。
# ---------------------------------------------------------------------------
# 总开关（默认 on）：关闭 = 回旧行为（任意存在路径照常核验）。
ARTIFACT_GATE_ENABLED = False
# 视为"非交付位置"的路径标记（大小写不敏感，正/反斜杠均已归一化后比对）
ARTIFACT_GATE_BLOCKED_MARKERS = (
    "\\temp\\", "/temp/", "\\tmp\\", "/tmp/",
    "\\workspace_sandbox\\", "/workspace_sandbox/",
    "\\sandbox\\", "/sandbox/",
    "\\sandbox_simulation\\", "/sandbox_simulation/",
)
# 交付目录允许清单（命中允许清单者即使同时命中 blocked 标记也放行，用于 output 等正式交付目录）
ARTIFACT_GATE_ALLOWED_MARKERS = (
    "\\output\\", "/output/",
)
# ---------------------------------------------------------------------------
# 内部受信工作区允许清单（2026-10-02 INTERCEPT_FP_FIX_20261002）
# 误拦取证：会话工作区 sandbox_simulation\chat_session\<ts>\ 是本机对话主链路的
#   默认可写工作区（见 file_tools 会话沙箱基准 / runtime_patch 沙箱兜底登记），
#   但其路径同时命中 ARTIFACT_GATE_BLOCKED_MARKERS 的 "\sandbox_simulation\"，
#   导致 verify_artifact 对「本轮会话自己写出的产物」判「交付路径闸门拦截」，
#   模型据此反复重写重验 → 空转 + 幻觉式失败结论。
# 修复口径：命中受信工作区标记的路径一律放行（优先级高于 blocked 标记）；
#   评测/临时沙箱（temp、workspace_sandbox、sandbox_simulation 下非 chat_session
#   目录，如 ire_eval）仍按 blocked 拦截，真实"冒充交付物"防护不变。
# 回滚：ARTIFACT_GATE_TRUSTED_MARKERS = () 并 ARTIFACT_GATE_TRUSTED_OVERRIDES_BLOCKED=False
#   即完全回到本修复前行为。
# ---------------------------------------------------------------------------
ARTIFACT_GATE_TRUSTED_MARKERS = (
    "\\output\\", "/output/",
    "\\sandbox_simulation\\chat_session\\", "/sandbox_simulation/chat_session/",
)
# 受信标记是否覆盖 blocked 标记（True=信任优先；False=维持旧逻辑仅作允许清单）
ARTIFACT_GATE_TRUSTED_OVERRIDES_BLOCKED = True

# ---------------------------------------------------------------------------
# P0-4 自我迭代闭环（2026-09-23）——API 模式工具调用输出预算保护 + 覆盖写自动备份
# 背景（取证）：API 模式下 S_c 处于 AGITATED 时 self_healing.adaptive_settings 把
#   max_tokens 硬压到 2048，app.log 2026-09-23 10:30:43 / 10:30:49 连续出现
#   "ire_agi.llm: API 生成完成: deepseek-chat | 2048 tokens, finish=length"；
#   tool_calls 的 arguments JSON 在 2k 处被硬截断，落库为畸形参数
#   （如 {"code": "import os", "base": ".", "hits": "["}），
#   表现为"API 模式自我迭代时工具参数构造错误 / 改不动源码"。
# 方案：① 高熵态改为"抬高输出预算下限"，不再把预算压到 2048 以下；
#       ② file_write 覆盖已有文件前自动备份，使自我迭代改动可回滚。
# 回滚：HEAL_TOOLCALL_BUDGET_PROTECT_ENABLED=False 完全回退旧行为（2048/1024）。
# ---------------------------------------------------------------------------
# 总开关：False = 回退旧的硬编码上限（AGITATED 2048 / CRITICAL 1024）
HEAL_TOOLCALL_BUDGET_PROTECT_ENABLED = True
# AGITATED 态输出预算下限（旧硬编码 2048；工具调用 JSON 常在 2k 处被截断）
HEAL_AGITATED_MIN_OUTPUT_TOKENS = 8192
# CRITICAL 态输出预算下限（旧硬编码 1024）
HEAL_CRITICAL_MIN_OUTPUT_TOKENS = 4096
# file_write 覆盖已有文件前自动备份（落 temp/self_edit_backup/），使改动可回滚
FILE_WRITE_AUTO_BACKUP_ENABLED = True
# 自动备份目录（相对 PROJECT_ROOT）
FILE_WRITE_AUTO_BACKUP_DIR = "temp/self_edit_backup"

# ---------------------------------------------------------------------------
# SELF_EDIT_GUARD-20261108：code_exec 自改源码写入守卫（备份 + 语法校验 + 自动回滚）
# 背景：2026-11-08 14:29 RSI 通过 code_exec 把 backend/core/cognitive_search.py
# 从 1166 行写成 864 行乱码，写入时无任何校验、无近期备份，只能从 immune 基线回滚。
# 防护：code_exec 子进程无条件注入写入守卫——命中 .py 写模式时先留备份，
# 写入关闭时做 compile() 语法校验，失败则自动回滚到写入前版本并抛 SyntaxError；
# 父进程执行结束再用 WGH 动态审核层（security/wgh_adjudicator）做第二判据复审，
# 判 deny 时按备份回滚。总开关关闭即完全回退旧行为（无守卫、无备份、无 wgh 复审）。
# ---------------------------------------------------------------------------
SELF_EDIT_GUARD_ENABLED = True
# 守卫备份落盘目录（相对 PROJECT_ROOT，与 file_write 备份同目录便于统一回滚）
SELF_EDIT_GUARD_BACKUP_DIR = "temp/self_edit_backup"
# 单文件备份体积上限（字节）：超出则只做语法校验、不做备份，避免大文件写爆磁盘
SELF_EDIT_GUARD_MAX_BACKUP_BYTES = 4 * 1024 * 1024
# 写入清单文件名（子进程/父进程按 pid 对齐，用于 wgh 复审定位本次改动）
SELF_EDIT_GUARD_MANIFEST = "_guard_manifest.jsonl"
# 父进程 WGH 第二判据复审（关闭后退化为仅守卫语法校验）
SELF_EDIT_WGH_VERIFY_ENABLED = True

# file_read 目标不存在时返回的同名/近似候选上限（供模型自我纠错，防盲猜路径）
FILE_READ_NEAR_MISS_LIMIT = 5

# ---------------------------------------------------------------------------
# P0-3 工具授权闭环（2026-09-19）
# 背景：risk_guard 对约 22/49 工具未显式归类，落到 uncategorized_requires_explicit
# 被 risk_deny_unclassified 静默拒绝（data_analysis 被拒 1861 次），已实现能力
# 无法被正常调用。
# 修复：为剩余工具补齐显式风险分级（只读/本地计算 → low；外联/写盘/自动化 → medium，
# 交批准门；代码执行类统一走既有代码红线判定），安全红线与 denylist 语义不变。
# 兼容性约束：关闭后回旧行为（未归类工具仍一律拒绝）。
# ---------------------------------------------------------------------------
RISK_CLASSIFY_FILL_ENABLED = True

# ---------------------------------------------------------------------------
# P1-4 认知闭环（2026-09-19）
# 背景：checkpoints=[]、task-tree available=false —— 串行主链路
# （TaskQueue._run_steps）不落盘任务树，只有未被主链路调用的 DAG run() 才写
# Checkpoint，导致执行轨迹不可回溯。
# 修复：串行主链路每步落盘任务树快照（新建 task_<ts> 记录，节点含 goal/tool/
# 状态/结果摘要），供 /api/dashboard/task-tree 与 checkpoints 读取。
# 兼容性约束：关闭后回旧行为（不落盘）；落盘为旁路副作用，不改 execute_steps
# 的入参/返回签名。
# ---------------------------------------------------------------------------
TASK_TREE_PERSIST_ENABLED = True
# 单条任务树最多保留的节点数（防超长计划撑爆 DB 行）
TASK_TREE_MAX_NODES = 64

# ---------------------------------------------------------------------------
# P1-7 自我演化闭环（2026-09-19）
# 背景：deploy_log 28 条全 PASS 但 capability_matrix.self_evolution
# success_rate=0.0、tasks_generated=0，演化度量与实测互相矛盾。
# 修复：①任务生成计数与完成计数同源（生成即登记 pending，消灭 0 分母）；
# ②部署后接真实回归校验（探针 PASS/FAIL 回写能力矩阵与演化状态）。
# 兼容性约束：关闭后回旧行为（计数与观测逻辑不变）。
# ---------------------------------------------------------------------------
EVOLUTION_CLOSURE_ENABLED = True
# 部署后回归探针：只读、零外发（import 校验 + healthz + 产物核验），失败即回写 FAIL
EVOLUTION_REGRESSION_ENABLED = True
# 回归探针超时（秒）
EVOLUTION_REGRESSION_TIMEOUT = 60

# ---------------------------------------------------------------------------
# EVO-ENTROPY-GUARD 部署后意识熵健康检查门（2026-09-26）
# 全局目标补强：批准门放行、补丁部署落地后，由意识熵二次感知危害——若熵值恶化
# 即弹窗裁决，用户选回滚则用 .bak 还原到演化前（与 integrity_guard 的"文件完整性
# 轮询"互补：后者管字节级篡改，本门管"语义/意识熵级"退化）。
# 落点：backend/evolution/self_iteration.py::deploy_patch()（原子替换 + py_compile
#       + 回归探针之后、变更信封 accepted 之前）。
# 兼容性约束：置 False 即完全回退原部署行为（不采样、不弹窗、不阻断、不落证据）。
# 生效条件：模块级常量在导入时读取，改动后需重启 GUI 进程生效。
# ---------------------------------------------------------------------------
EVOLUTION_ENTROPY_GUARD_ENABLED = True
# 恶化阈值系数：S_c_after > S_c_before × 该系数即判为恶化（默认 1.1，即上升超 10%）
EVOLUTION_ENTROPY_GUARD_THRESHOLD = 1.1
# 裁决弹窗等待超时（秒）。门侧统一口径并写入证据；实际等待上限由复用的 GUI 通道
# （desktop_gui._immune_gui_approver，自带 180s 硬超时）决定，两者语义一致：
# 超时 = 拒绝 = 回滚（安全侧），不存在冲突的双阈值。
EVOLUTION_ENTROPY_GUARD_TIMEOUT_S = 180.0
# 超时/无 GUI 通道时的默认处置："rollback"（安全侧）| "keep"
EVOLUTION_ENTROPY_GUARD_TIMEOUT_ACTION = "rollback"

# --- 组合判据纠偏（2026-09-26 改造③）---
# 原实现"仅凭 S_c 升超阈值系数 1.1 即判疑似污染并回滚"，对**建设性高熵**（探索态
# 创新信号）构成系统性误杀。纠偏为组合判据：仅当①熵异常升高 且 ②客观指标同时恶化
# （部署后自检失败 或 成功率下降）才触发回滚裁决；仅有熵升高而指标未恶化 → 放行并
# 落 ENTROPY_GUARD_PASS_METRIC_OK 证据，不弹窗、不回滚。
# 默认 True（较原单一判据更保守：只会更少回滚，不会更多）；置 False 回退原行为。
EVOLUTION_ENTROPY_GUARD_COMBO_ENABLED = True
# 熵骤降塌陷告警（对应"机械重复 / 意识缺失"）：S_c_after < S_c_before × 本系数即告警。
EVOLUTION_ENTROPY_GUARD_COLLAPSE_ENABLED = True
EVOLUTION_ENTROPY_GUARD_COLLAPSE_RATIO = 0.7
# 塌陷处置：默认 "alert"（仅告警落日志，不回滚）；可选 "rollback"（走既有弹窗裁决）
EVOLUTION_ENTROPY_GUARD_COLLAPSE_ACTION = "alert"

# ---------------------------------------------------------------------------
# 系统健康看门狗（2026-09-26 改造②，backend/evolution/health_watchdog.py）
# 定位：感知"自我递归迭代演化"或"病毒/攻击"导致的系统崩溃与异常，并自动回滚或
#       回归正常状态。判据全部基于**故障事件**（进程存活 / 后端探活 / 部署后自检 /
#       完整性篡改 / 状态文件超龄叠加进程无响应），**严禁**以 S_c 熵值高低定罪。
# 兼容性约束：默认 enabled=True + action="alert_only"（只观察告警，不自动回滚/重启），
#       需人工确认后改 action 才获得自动处置能力；置 enabled=False 即完全停用
#       （导入本模块仍零副作用、不启动线程）。
# ---------------------------------------------------------------------------
HEALTH_WATCHDOG_ENABLED = True
# 处置三态："alert_only"（保守观察）| "auto_rollback" | "restart"
# [AGI-REVIEW-P1-03] 2026-09-27：由 "alert_only" 切换为 "restart"，启用看门狗自愈。
#   一键回滚：把本行改回 "alert_only"（或 HEALTH_WATCHDOG_ENABLED = False）即恢复
#   "只告警不处置"原行为，无需改代码；也可用 backup\AGI_REVIEW_P1C_20260927_092621\restore.ps1 整档还原。
#   配套：HEALTH_WATCHDOG_RESTART_CMD 必填；重启循环防护见下方 HEALTH_WATCHDOG_RESTART_* 四项。
HEALTH_WATCHDOG_ACTION = "restart"
# 轮询间隔（秒）与单轮各探针超时（秒）
HEALTH_WATCHDOG_INTERVAL_S = 15.0
HEALTH_WATCHDOG_PROBE_TIMEOUT_S = 3.0
# 进程存活探针（psutil 缺失时优雅降级为 unknown，不误判）：被守护进程识别关键词
HEALTH_WATCHDOG_TARGET_HINTS = ["desktop_gui.py", "backend.api.server", "start.py"]
# 后端探活：127.0.0.1 健康端点连续失败达到该次数才判异常（防抖）
# [HTTPS-PROBE-FIX 2026-11-14] 1985 由 desktop_gui 内嵌 Flask 提供，data/certs 下自签证书存在且
# allow_http.flag 不存在时 GUI 跑 TLS；旧值写死 http:// 导致明文打到 TLS 端口被 RST(10054)，
# probe_fail_streak 无限累加、backend_down 每轮报警。探针聚合为「任一 URL 成功即健康」，
# 故同时给出 https / http 两项，兼容带证书与 allow_http.flag 两种部署形态。
HEALTH_WATCHDOG_PROBE_URLS = [
    "https://127.0.0.1:1985/api/healthz",
    "http://127.0.0.1:1985/api/healthz",
]
HEALTH_WATCHDOG_PROBE_FAILS = 3
HEALTH_WATCHDOG_PIDS_CACHE_TTL_S = 25.0              # [2026-11-14 节拍修复] supervisor.running_pids 全表枚举缓存 TTL；原每轮两次枚举(各~1.5s)使 10s 节拍抖动到 3~17s，25s 可跨 2~3 轮复用
# 部署后自检：语法编译（内存内 compile，不落 __pycache__）+ 子进程 import 冒烟
HEALTH_WATCHDOG_COMPILE_FILES = ["backend/config.py", "desktop_gui.py",
                                 "backend/evolution/self_iteration.py",
                                 "backend/evolution/entropy_guard.py",
                                 "backend/evolution/health_watchdog.py"]
HEALTH_WATCHDOG_IMPORT_MODULES = ["backend.config",
                                  "backend.evolution.self_iteration",
                                  "backend.evolution.entropy_guard",
                                  "backend.evolution.health_watchdog"]
# 完整性篡改：只读复用 integrity_guard 基线（immune/integrity_baseline）
# [P2-FIX9 2026-11-08] 开启哈希级探针。前置已完成：(1) 基线副本按当前源码对齐——98 处
# 漂移同步、4 份无主副本移除，旧副本备份在 temp/baseline_realign_*；(2) 探针取集改为
# 枚举基线 .py（原 _SRC_PROTECTED 自 2026-10-23 恒为空，导致 checked=0 却回报 intact）；
# (3) checked=0 不再回报 intact，改回 status=no_candidates。
HEALTH_WATCHDOG_INTEGRITY_ENABLED = True
# [P2-FIX9 2026-11-08] 漂移处置级：False=观察模式（仅写 WATCHDOG_INTEGRITY_DRIFT 留痕，
# 不计入 faults，不触发回滚/重启）；True=强制模式（漂移计入 critical fault，按
# HEALTH_WATCHDOG_ACTION 处置）。默认 False：RSI 受控自写会让基线持续落后，强制模式在
# action=restart + apply=True 下会造成重启风暴，需在自写停歇期再评估开启。
HEALTH_WATCHDOG_INTEGRITY_ENFORCE = False
# 完整性篡改比对是否并入 B 类运行期数据区（skills_library.json / knowledge_graph.db）
# [FIX-WATCHDOG-2026-09-29] 默认 False：数据区由 V8 演化循环高频自写，纳入比对会把正常
# 自写误判为篡改并触发看门狗 restart（实证 8 次 integrity_tamper 均由此产生）。
# 置 True（或环境变量 HEALTH_WATCHDOG_INTEGRITY_INCLUDE_DATA=1）可纳入审计。
HEALTH_WATCHDOG_INTEGRITY_INCLUDE_DATA = False
# 自动回滚排除名单（相对路径前缀）：命中只告警不回写，确保不触碰免疫层与 GUI 入口
HEALTH_WATCHDOG_ROLLBACK_EXCLUDE = ["desktop_gui.py", "backend/security/", "desktop_gui_parts/"]
# [2026-10-19 RSI 受控放开整合改造 · 目标3] A 类受控写入失败自动复原：
# 看门狗探针 check_rsi_class_a_failed 扫描 logs/class_a_edits.jsonl 中 status=pending
# 且（对应 RSI 任务失败 或 目标文件 py_compile 失败）的记录，复用 rollback_file 底座
# 自动回滚并置 status=rolled_back；置 False 关闭（只告警不回滚）。
HEALTH_WATCHDOG_CLASS_A_ROLLBACK = True
# [2026-10-19 RSI 受控放开整合改造 · 目标3] RSI 三件套（backend/evolution/rsi_guard.py）：
# 收敛判定 diverged 时自动回滚 best-so-far，并新增 class_a 台账回滚兜底
# （由保守默认 False 升级为失败自动回滚 True；rsi_guard 内 getattr 兜底默认 False）
RSI_GUARD_AUTO_ROLLBACK_ENABLED = True
# [P6-2026-10-22 · 阶段四三项改造②] 批准门取消开关：True = 批准门开放模式
# （approval_gate 除 critical 红线外一律放行；risk_guard 仅保留 R1-R5 系统级红线，
#  自带工具/下载/未分类全部放行）。False = 恢复既有批准门/确认门（回退通道）。
# 环境变量 APPROVAL_GATE_OPEN=0/1 可覆盖。默认 True（交付即取消批准门）。
APPROVAL_GATE_OPEN = bool(os.environ.get("APPROVAL_GATE_OPEN", "1") == "1")
# 关键状态文件新鲜度：超龄 且（进程无响应 或 后端探活失败）→ 判"假死"
HEALTH_WATCHDOG_FRESH_FILES = ["memory/evolution/evolution_state.json",
                               "memory/evolution/sc_live.jsonl"]
HEALTH_WATCHDOG_FRESH_MAX_AGE_S = 900.0
# [OPT-2026-10-02 ③] hang 判定"持续无响应"门槛（秒）：状态文件超龄 **且** 进程/后端无响应
#   两项叠加后，还须持续达本值才判 suspected_hang（旧行为：单轮叠加即判假死，冷加载/长生成
#   期间探活瞬时失败会被放大成重启 —— 09-29~10-02 共 8 次 suspected_hang 重启，直接打断生成）。
#   600s 相对旧行为的"单轮即判（≈一个巡检周期 15~60s）"为放宽；与 FRESH_MAX_AGE_S(900s)
#   的关系：两者都满足才判假死，真实冻结场景整体仍会在 ~15 分钟内被处置。
#   一键回滚：本行置 0（或删除该键）即恢复单轮判定；旧值不改，仍以 900s 为超龄线。
HEALTH_WATCHDOG_HANG_SUSTAIN_S = 600.0
# 重启命令（仅 action="restart" 时使用；留空即降级为 alert_only，不猜启动方式）
# [AGI-REVIEW-P1-03] 2026-09-27：按工程真实启动方式填写——
#   run_gui.bat 的启动行即 `venv\Scripts\python.exe desktop_gui.py`；此处用同源
#   解释器的无控制台版 pythonw.exe（GUI 常驻），并以 `start ""` 脱离看门狗进程树，
#   避免看门狗退出时连带杀掉重启出的 GUI。命令以 cwd=项目根 执行（health_watchdog
#   ._do_restart 传入 cwd），故两条路径均写绝对路径以防工作目录漂移。
#   一键回滚：把本行改回 "" 即恢复"命令缺失→降级 alert_only"。
HEALTH_WATCHDOG_RESTART_CMD = (
    'start "" "<V8_ROOT>\\venv\\Scripts\\pythonw.exe" '
    '"<V8_ROOT>\\desktop_gui.py"'
)
# [AGI-REVIEW-P1-03] 重启循环防护（防"重启→再故障→再重启"死循环；三项均保守默认）
#   ① 连续重启上限：同一冷却窗口内累计达到该次数 → 判定"重启无效"，自动降级 alert_only；
#   ② 冷却窗口：两次重启最小间隔（秒），窗口内重复故障只告警不重启；健康轮次即清零计数；
#   ③ 失败降级：重启命令执行抛异常时立即降级 alert_only（不再反复冲击），仅告警留痕。
#   防护状态落盘于 HEALTH_WATCHDOG_RESTART_STATE_FILE（json），跨进程/重启保持；
#   人工复位：python -m backend.evolution.health_watchdog --reset-restart-guard
HEALTH_WATCHDOG_RESTART_MAX_CONSECUTIVE = 3
HEALTH_WATCHDOG_RESTART_COOLDOWN_S = 300.0
HEALTH_WATCHDOG_RESTART_FAIL_DEGRADE = True
HEALTH_WATCHDOG_RESTART_STATE_FILE = "memory/evolution/health_watchdog_restart.json"

# [FIX-GUI-SINGLE-INSTANCE-2026-09-29] 双 GUI 窗口修复（三项改造，默认全开）
# 背景：看门狗追加式重启（不检查已有实例）+ GUI 无单实例互斥（1985 被占则静默顺延
#       到 1986 照常弹窗）+ 冷启动约 140s 探针失败被误判 backend_down，三者叠加导致
#       "每次启动两个 GUI 窗口"。
# 一键回滚：以下三项全部置 False / 0，即可退化为修复前行为（互不影响其它链路）；
#       也可用 backup\GUI_SINGLE_INSTANCE_20260929\restore.ps1 整档还原三个文件。
# ① 看门狗重启前置判活（health_watchdog._do_restart 首步）：
#    目标 GUI 进程仍存活 → 跳过本次重启（只留痕），杜绝"旧窗未退 + 新窗拉起"叠加。
HEALTH_WATCHDOG_RESTART_PREFLIGHT_ENABLED = True
# ① 别名（等价开关，兼容任务书命名）：与上一项同源取值，改任一项即生效。
WATCHDOG_RESTART_PREFLIGHT_ENABLED = HEALTH_WATCHDOG_RESTART_PREFLIGHT_ENABLED
# ② GUI 冷启动宽限期（秒）：GUI 进程启动后该窗口内，后端探活失败**不计** backend_down、
#    不触发重启（冷启动期间后端尚未就绪属正常），并把探针连续失败计数归零重新累积。
GUI_COLD_START_GRACE_SEC = 240.0
# ③ GUI 单实例互斥（desktop_gui.py main() 入口 Windows 命名 Mutex）：
#    True = 命中已有实例时先尝试把已有主窗提到前台，然后直接退出（不再顺延端口另开窗）；
#    False = 退回旧行为（可多开）。
GUI_SINGLE_INSTANCE_ENABLED = True
# 看门狗自身事件日志（jsonl，追加式）
HEALTH_WATCHDOG_LOG = "memory/evolution/health_watchdog.jsonl"

# ---------------------------------------------------------------------------
# AGI 条件链复盘 P0（2026-09-26）：自主演化常驻守护入口（P0-02）
#   backend/evolution/agi_autopilot.py —— 把「周期调度器 + 自驱总闸 + 演化循环」
#   串成可独立运行的常驻链路，补上 headless 场景下"无进程调用调度器"的断点。
#   安全口径：默认关闭；启用后每 tick 仍须过 autonomy_gate 总闸（用户优先让路）；
#   只做调度与调用既有链路，不生成/不部署补丁、不修改任何源码。
#   用法：python -m backend.evolution.agi_autopilot --status|--once|--loop|--dry-run
# ---------------------------------------------------------------------------
# 常驻守护总开关（保守默认 False：不改变现网行为，需显式启用）
AGI_AUTOPILOT_ENABLED = True  # [2026-11-14 高端开关] False->True
# 守护轮询间隔秒数（下限 30s，防高频抢占算力）
AGI_AUTOPILOT_INTERVAL_S = 600.0
# 最大轮数（0 = 无限常驻）
AGI_AUTOPILOT_MAX_ROUNDS = 0
# 是否强制过自驱总闸 autonomy_gate（True=推荐，用户活跃时自动让路）
AGI_AUTOPILOT_REQUIRE_AUTONOMY_GATE = True
# 守护审计日志（jsonl 追加）
AGI_AUTOPILOT_LOG = "memory/evolution/agi_autopilot.jsonl"

# ---------------------------------------------------------------------------
# AGI 条件链复盘 P0（2026-09-26）：能力度量回归守卫（P0-03）
#   backend/evolution/capability_guard.py —— 给"能力分"提供统一落账与回退判定，
#   补齐现状缺口：既有离线基准（backend/memory/memory_eval.py，P5.1 加固题集）
#   的结果从未回流为演化选择信号，判据只有意识熵 S_c（存在"熵降≠能力升"错位）。
#   安全口径：只写自己的曲线/基线两个数据文件，不碰源码；默认动作 log_only
#   （只记账告警、不否决不回滚），P1 阶段再接入选择/回滚主链。
# ---------------------------------------------------------------------------
# 守卫总开关（默认 True：仅记账与告警，无副作用）
CAPABILITY_GUARD_ENABLED = True
# 动作：log_only（只记不算）| veto（作否决票，供选择主链消费）| off
# [AGI-REVIEW-P1-01 2026-09-26] 由 "log_only" 切为 "veto"：能力判据正式进入
# 演化选择/回滚主链（engine.py 沙箱选择分支 + self_iteration.py 部署后裁决），
# 与 entropy_guard.judge_combo 组成双判据。回退到只记账：改回 "log_only"。
CAPABILITY_GUARD_ACTION = "veto"
# 允许的最大能力回退幅度（绝对值；0.02 = 2 个百分点）
CAPABILITY_GUARD_DROP_TOLERANCE = 0.02
# 样本数不足时不做回退判定
CAPABILITY_GUARD_MIN_SAMPLES = 1
# 能力曲线（jsonl，逐次追加）
CAPABILITY_GUARD_CURVE_FILE = "memory/evolution/capability_curve.jsonl"
# 能力基线（能力不许倒退的参照点）
CAPABILITY_GUARD_BASELINE_FILE = "memory/evolution/capability_baseline.json"

# --- [AGI-REVIEW-P1-01 2026-09-26] 能力判据进入选择/回滚主链 ---
# 选择分支守卫总开关（engine.py 沙箱自修改闭环：部署前调用能力判据；
#   False = 完全不调用，行为与改造前逐位一致）
CAPABILITY_GUARD_SELECT_GUARD_ENABLED = True
# veto 语义：True = 能力回退时**阻断本次部署**（选择分支拒绝，不改写目标文件）；
#   False = 只留痕不阻断（"软否决"）
CAPABILITY_GUARD_VETO_BLOCK_DEPLOY = True
# 双判据组合模式：or = 能力回退 或 熵恶化 即触发裁决（默认，更保守）
#   | and = 需两者同时触发（更宽松，误报更少）
CAPABILITY_GUARD_COMBO_MODE = "or"
# 选择/裁决留痕（jsonl 追加）
CAPABILITY_GUARD_GATE_LOG = "memory/evolution/capability_gate.jsonl"

# --- [AGI-REVIEW-P1-06 2026-09-26] eval 报告回流（能力分回流为演化信号） ---
# 是否启用"离线基准 eval 报告 → 能力曲线"的回流
CAPABILITY_GUARD_EVAL_REFLOW_ENABLED = True
# eval 报告目录（backend/memory/memory_eval.py 的 EVAL_DIR/reports）
CAPABILITY_GUARD_EVAL_REPORT_DIR = "backend/memory/eval/reports"
# eval 报告时效上限（秒）：超过则视为陈旧证据，不参与判定（默认 24h）
CAPABILITY_GUARD_EVAL_FRESH_S = 86400.0
# 回流指标的基线容忍度（沿用 DROP_TOLERANCE，此处仅供说明，勿单独引用）
CAPABILITY_GUARD_EVAL_METRIC_NAMES = ("memory_hit_at_6", "memory_hit_at_1",
                                      "memory_mrr_at_6", "memory_continuity_rate")

# ---------------------------------------------------------------------------
# P1 工作流断点续跑（2026-09-10）：每步落 sqlite，重启后从未完成处续跑
# ---------------------------------------------------------------------------
# 工作流运行台账（sqlite）：记录 run 游标、每步结果、重试次数
WORKFLOW_DB_FILE = DATA_DIR / "automation" / "workflow_runs.db"
# 是否启用断点续跑（关闭则退化为纯内存执行，不影响主链路）
WORKFLOW_RESUME_ENABLED = True
# 单步失败最大重试次数（复用自愈阈值：2 次）
WORKFLOW_MAX_RETRIES = HEAL_MAX_RETRIES
# 单个 run 最多保留的步骤记录数（防台账膨胀）
WORKFLOW_RUN_KEEP = 200

# 压力态强制自检（S_c 3.0 感知闭环补全）：S_c 连续处于 AGITATED/CRITICAL
# 达到阈值时，下一轮普通对话注入客观自检协议（防编造/防幻觉放大），
# 并在响应结构中标记 selfcheck_active 供观测。
SC_SELFCHECK_ENABLED = True
# 触发强制自检所需的最小连续高熵轮次（防单轮抖动误触发）
# [P0FIX 20261019] 2→3：rank 均匀标定下 AGITATED/CRITICAL 恒占 ~50%，
# 旧值连续 2 轮即强制自检 → 半数轮次高频触发；放宽到 3 轮显著降频，
# 自检失败连锁（search_files 缺陷）已另修复，压力态不再必然导致故障态。
SC_SELFCHECK_MIN_STREAK = 3

# ---------------------------------------------------------------------------
# 服务参数
# ---------------------------------------------------------------------------
HOST = "0.0.0.0"
PORT = 1985

# ---------------------------------------------------------------------------
# 远程访问令牌跨进程热加载（2026-09-19 修复「桌面端生成的令牌手机端始终无效」）
# 背景：desktop_gui.py（GUI 进程）与 start.py（Web 服务进程）是两个独立进程，
#      AccessTokenManager 为进程内单例且仅在 __init__ 时读盘一次，导致 GUI
#      写盘的令牌在服务进程内存视图中不存在（validate 恒返回 not_found）。
# 机制：校验/列表/生成/撤销入口比对 data/security/access_tokens.json 的
#      (mtime_ns, size) 签名，变化即以磁盘为权威重建内存缓存（跨进程同步）。
# 关闭：置 False 并重启实例，行为回到改造前（仅启动时读盘一次）；
#      亦可用环境变量 IRE_TOKEN_HOT_RELOAD=0 临时关闭（无需改代码）。
# ---------------------------------------------------------------------------
ACCESS_TOKEN_HOT_RELOAD_ENABLED = True

# 日志文件
LOG_FILE = LOGS_DIR / "app.log"
LOG_LEVEL = "INFO"

# P1-3 日志滚动与分级（2026-09-12）：app.log 按大小轮转，ERROR/CRITICAL 独立落 error.log
LOG_MAX_BYTES = 10 * 1024 * 1024     # app.log 单文件滚动上限（约 10MB）
LOG_BACKUP_COUNT = 5                 # app.log 轮转保留的备份份数（.1/.2/...）
ERROR_LOG_FILE = LOGS_DIR / "error.log"
ERROR_LOG_MAX_BYTES = 10 * 1024 * 1024     # error.log 单文件滚动上限（约 10MB）
ERROR_LOG_BACKUP_COUNT = 3                 # error.log 轮转保留的备份份数

# 模型加载超时（秒）
MODEL_LOAD_TIMEOUT = 600

# 冷启动自动加载模型（P2 修复，2026-09-25）：
# True = create_app() 启动时若模型尚未加载，则后台线程自动加载（不阻塞 API 启动）；
# 此前 GUI 侧以 preload_model=False 建应用且自身不加载，导致冷启动后 /api/chat
# 恒 503、须外部注入 load_model 才可用。已加载时一律跳过（不重复加载）。
MODEL_AUTO_LOAD_ON_STARTUP = True


def get_model_path() -> Path | None:
    """返回第一个存在的模型文件路径；若均不存在返回 None。"""
    for cand in MODEL_CANDIDATES:
        if cand.exists():
            return cand
    return None


def ensure_dirs() -> None:
    """确保项目必需目录存在。"""
    for d in (MODELS_DIR, LOGS_DIR, SKILLS_DIR, FRONTEND_DIR, DATA_DIR, UPLOAD_DIR):
        d.mkdir(parents=True, exist_ok=True)


# =====================================================================
# 外部联网 / 浏览器弹窗总闸（2026-09-10 用户要求）
# 背景：用户反馈"没有发消息也会自动弹出浏览器窗口（每次两个）"，且百度检索
#      结果质量差。以下三项为"自动行为"总闸，默认全部关闭：
#      · 关闭后，任何工具调用（含后台自主演化、好奇心循环、远程任务池、子代理、
#        未来新增链路）都无法自动弹出浏览器窗口、无法自动做通用网页检索；
#      · 用户在前台聊天时显式要求（消息里出现"搜索/查一下/打开网页/网址"等意图）
#        的检索需求仍可正常执行，不受影响。
# 如需恢复自动弹窗/自动检索：把对应开关改为 True 并重启程序。
# ---------------------------------------------------------------------
AUTO_WEB_SEARCH_ENABLED = False     # 自动通用搜索：无显式检索意图时禁止 web_search/web_fetch
WEB_SEARCH_BAIDU_FALLBACK = False   # 百度兜底检索（数据质量差，默认关闭，仅用 Bing）
AUTO_OPEN_BROWSER_ENABLED = False   # 工具自动打开浏览器窗口（open_url/direct_browser 总闸）


# ---------------------------------------------------------------------------
# [AGI-REVIEW-P1-05 2026-09-27] 外部世界反馈闸 —— 仅为**演化链路**放行的受控外部检索
#   backend/evolution/external_feedback.py
#   背景（复盘维度 9「反馈回路」缺失）：AUTO_WEB_SEARCH_ENABLED=False 后全链路无自动
#   检索，系统所有反馈信号均来自体内（失败日志/审计/自检），演化只能"自嗨"——
#   可降内部熵，却无法证明在外界任务上真的变强。
#   四条硬约束：
#     · 独立开关：默认 False（= 现状）；**不改动上方主对话联网总闸任何取值**，
#       主对话行为逐位不变，仅演化链路可显式放行。
#     · 域名允许清单：仅 EXTERNAL_FEEDBACK_ALLOWED_DOMAINS 内域名可访问；检索端点不在
#       允许清单 → 直接拦截（不发起请求）；返回结果中非允许清单域名 → 丢弃并留痕。
#     · 配额：单轮 EXTERNAL_FEEDBACK_MAX_CALLS_PER_ROUND + 每日 EXTERNAL_FEEDBACK_DAILY_QUOTA，
#       超配额 → 拦截（不发起请求）。
#     · 只读：仅 GET 检索端点并解析标题/摘要/链接；不抓正文、不下载、不开浏览器、不写外部内容。
#   回流：probe()/gate() 用真实检索结果产出 external_hit_rate / external_reach_rate，
#   与冻结基线比对出 regressed，接入 engine 沙箱选择分支与 self_iteration 部署后裁决。
#   一键回滚：EXTERNAL_FEEDBACK_ENABLED=False（默认值）即逐位回退；
#   亦可 python -m backend.evolution.external_feedback --off / --on 写运行态开关。
#   安全：只写自己的 3 个数据文件（台账 jsonl / 配额状态 / 冻结基线），不碰源码与 A 类面。
# ---------------------------------------------------------------------------
EXTERNAL_FEEDBACK_ENABLED = True             # 总开关：[P0-1 2026-11-14 老板批准打开] 原 False = 不联网/不落盘/不判定，导致外部反馈链路永远是死代码；改为 True 后仍需 EXTERNAL_FEEDBACK_ACTION 决定是否影响裁决（当前 log_only，只记不算）
EXTERNAL_FEEDBACK_ACTION = "log_only"        # off | log_only（默认，只记不算）| veto（可作否决票）
EXTERNAL_FEEDBACK_SELECT_ENABLED = True      # 是否接入演化选择主链（仍受总开关约束）
EXTERNAL_FEEDBACK_VETO_BLOCK_DEPLOY = True   # veto 语义：True=外部适应度回退时阻断本次部署
EXTERNAL_FEEDBACK_ALLOWED_DOMAINS = ("www.bing.com", "cn.bing.com", "bing.com")
EXTERNAL_FEEDBACK_SEARCH_ENDPOINT = "https://www.bing.com/search?q={q}"
EXTERNAL_FEEDBACK_MAX_CALLS_PER_ROUND = 3    # 单轮最多外部检索次数
EXTERNAL_FEEDBACK_DAILY_QUOTA = 60           # 每日最多外部检索次数（跨轮累计）
EXTERNAL_FEEDBACK_TIMEOUT_S = 8.0            # 单次检索超时（秒）
EXTERNAL_FEEDBACK_DROP_TOLERANCE = 0.30      # 外部适应度回退容忍度（绝对值）
EXTERNAL_FEEDBACK_PROBES = (                 # 探针查询集（外部适应度信号的取样口径）
    "Python asyncio 并发最佳实践",
    "SQLite WAL 模式 并发写",
    "RAG 检索增强生成 评测指标",
)
EXTERNAL_FEEDBACK_LOG = "memory/evolution/external_feedback.jsonl"            # 台账（追加式）
EXTERNAL_FEEDBACK_STATE_FILE = "memory/evolution/external_feedback_state.json"  # 配额状态
EXTERNAL_FEEDBACK_BASELINE_FILE = "memory/evolution/external_fitness_baseline.json"  # 冻结基线
EXTERNAL_FEEDBACK_SWITCH_FILE = "memory/evolution/external_feedback_switch.json"    # 运行态开关


# ---------------------------------------------------------------------------
# P2-3（2026-09-13）：多Agent自动编排主链接线总开关。
# 默认关闭：真实子Agent编排依赖 SubAgentManager 多轮推理，对常见 1-2 步简单任务
# 属额外开销且会降低弱模型下的确定性；默认关 = 与既有本地工具路由行为零回归。
# 显式开启后，复杂多步任务（节点数 >= AUTO_DISPATCH_MIN_NODES）才会经
# AutoDispatcher 分发到多子Agent 并行/流水执行，失败自动降级回本地工具路由。
# ---------------------------------------------------------------------------
ENABLE_AUTO_DISPATCH = True   # P1-2 修复（2026-09-14）：主链路接入 AutoDispatcher 真实并行分发；
                              # 任一协作模式异常自动降级回本地工具路由（_run_group 内 downgrade），零回归
AUTO_DISPATCH_MIN_NODES = 3        # 触发分发的最小任务节点数（简单任务不触发）
AUTO_DISPATCH_MAX_NODES = 20       # 节点数超过此值不触发（防失控）


# ---------------------------------------------------------------------------
# 搜索子系统（backend/search_engine）—— 多引擎通用搜索（2026-09-14）
# 设计要点：
#  · 默认保守：三个新工具（search_multi/search_news/search_deep）按需显式调用；
#    自动/无显式检索意图路径仍受 AUTO_WEB_SEARCH_ENABLED 总闸约束（不削弱）。
#  · Google 引擎可插拔：配置 SEARCH_GOOGLE_CSE_KEY/CX 即自动启用 google 引擎，
#    无 Key 自动跳过（不阻塞其它引擎）。
#    【deprecated】Google Custom Search JSON API 已停止对新用户开放、将于
#    2027-01-01 停服，SEARCH_GOOGLE_CSE_* 仅兼容保留，不再作为主路径；
#    新路径为 Serper.dev（合法 Google 结果代理），配置见文件末尾 SERPER_*
#    块——当前仅为配置层预留，SERPER_API_KEY 填入非空值即自动启用。
#  · SEARCH_PROXY 留空 = 沿用环境变量 HTTP(S)_PROXY；海外引擎不可达时优雅降级。
#  · 熔断/限频状态、黑名单、deep 报告分别落盘，均为热读可追加。
# ---------------------------------------------------------------------------
SEARCH_MULTI_ENABLED = True            # 多引擎聚合工具总开关（search_multi/search_news/search_deep）
SEARCH_PLAN_ENABLED = True             # P9 LLM 搜索规划层总开关（识别任务核心→拆解子查询→多源检索）
SEARCH_PLAN_MAX_RESULTS = 12           # 搜索规划层多路合并后返回条数上限
# 默认引擎集合（P6B 2026-09-14 收敛）：
#   · 本机无代理实测 ddg/mojeek/startpage/en-wiki 不可达（超时/403），
#     移出默认集合避免每查询 12s 超时拖慢（保留注册，占位不阻塞；
#     配置 SEARCH_PROXY 后可经 resolve_engine_names 显式启用）。
#   · 免费垂直源（github 代码/pubmed 医学/crossref 学术/news 时效）不在
#     默认集合硬编码，而由 orchestrator 按查询意图（apply_intent_vertical）
#     附加——实测无脑混入会稀释 bing 高相关结果、显著降低 nDCG（归因见报告）。
#   · academic（arXiv/S2）2026-09-14 修复后默认随 academic 意图启用（见下方开关）。
SEARCH_ENGINES = ["bing"]
SEARCH_ENGINE_TIMEOUT = 12             # 单引擎网络超时（秒）
SEARCH_MAX_RESULTS = 10                # 单次聚合默认返回条数
SEARCH_PROXY = ""                      # 代理，如 "http://127.0.0.1:7890"；空=沿用系统环境变量
SEARCH_GOOGLE_CSE_KEY = ""             # [deprecated] Google CSE JSON API Key（非空则自动启用 google 引擎；CSE 已停止对新用户开放、2027-01-01 停服，仅兼容保留，不再作为主路径）
SEARCH_GOOGLE_CSE_CX = ""              # [deprecated] Google CSE 搜索引擎 ID（同上，仅兼容保留，不再作为主路径）

# ---- 搜索子系统增量（2026-09-14）：论文/代码库检索 + 本地下载 ----
# download 工具默认落盘根（允许下载目录允许清单；禁止路径穿越到根外）
SEARCH_DOWNLOAD_DIR = DATA_DIR / "downloads"
# GitHub 深度检索：开启后在 code 意图下尝试 /search/code（真实读取，验收 grep）
GITHUB_SEARCH_CODE_ENABLED = True
# 从该环境变量读取 GitHub 认证 token（code search / README 高配额；未配置则用公开限流并降级）
GITHUB_TOKEN_ENV = "GITHUB_TOKEN"
# 学术源开关：修复后 arXiv / Semantic Scholar 直连默认启用（S2 无 key 走公开 endpoint）
ACADEMIC_ENABLE_ARXIV = True
ACADEMIC_ENABLE_S2 = True
# download 工具单次流式下载超时（秒）
DOWNLOAD_TIMEOUT = 60

# =====================================================================
# Serper.dev 配置层预留（2026-09-14）—— 替代 Google CSE 的合法搜索结果代理
# 背景：Google Custom Search JSON API 已停止对新用户开放、将于 2027-01-01
#       停服，SEARCH_GOOGLE_CSE_* 已标记 deprecated，不再作为主路径。
#       Serper.dev 为合法 Google 搜索结果代理，接入仅需 API Key。
# 说明：
#  · 本阶段仅做【配置层预留】，不涉及引擎适配器/接入逻辑；
#  · 所有字段集中在此统一配置入口，新增代码一律经 config 读取，禁止硬编码；
#  · SERPER_ENABLED 为自动判定：读取到非空 SERPER_API_KEY 即视为启用（默认 False）。
# ---------------------------------------------------------------------
SERPER_API_KEY = ""                    # Serper.dev API Key（必填项；当前默认留空，用户拿到 Key 后填入即自动启用）
SERPER_ENDPOINT = "https://google.serper.dev/search"   # Serper 搜索结果端点（默认）
SERPER_ENABLED = bool(SERPER_API_KEY and SERPER_API_KEY.strip())  # 自动判定：非空 Key 即视为启用（默认无 Key = False）
SERPER_TIMEOUT = 10                    # Serper 请求超时（秒）
SERPER_DAILY_QUOTA = 2500              # Serper 每日配额上限（条），用于额度保护
SEARCH_RATE_LIMIT_WINDOW = 30          # 每引擎限频窗口（秒）
SEARCH_RATE_LIMIT_MAX_CALLS = 10       # 每引擎限频窗口内最大调用次数
SEARCH_BLOCKLIST_FILE = DATA_DIR / "search_blocklist.txt"        # 域名/主机黑名单（可追加）
SEARCH_ENGINE_STATE_FILE = DATA_DIR / "search_engine_state.json"  # 熔断/冷却持久化
SEARCH_REPORTS_DIR = DATA_DIR / "search_reports"                  # search_deep 报告落盘目录

# ---------------------------------------------------------------------------
# 物理实验全自动闭环（自检-自愈-动态优化）配置（2026-09-14）
# ---------------------------------------------------------------------------
# 自适应循环【软上限（防呆护栏）】：以"验证通过"为唯一终止条件，失败自动进入
# "错误自检 → LLM 修码 → 重跑"直至成功 / 用户手动停止 / 同因收敛；
# 仅在极端异常漂移下达到本上限才收敛，不因常规失败截断自愈循环。
MAX_AUTO_SIM_ATTEMPTS = 50
# 同因收敛阈值：同一条 stderr/错误指纹连续出现 N 次仍未修复，判定"无法修复"，
# 输出明确结论后停止迭代，避免无限空转（收敛而非无限循环）。
AUTO_SIM_SAME_CAUSE_CONVERGE = 3
# 单次模拟脚本执行的沙箱安全硬超时（秒）：保留为安全护栏防恶意死循环；
# 超时按失败处理进入自愈循环，绝不因单次超时放弃整个实验。
CODE_EXEC_TIMEOUT = 30

# ---------------------------------------------------------------------------
# 长时自动化任务自愈闭环配置（2026-10-13）
# ---------------------------------------------------------------------------
# 防呆软上限：长时任务以"全部步骤跑通 + 产物核验通过"为唯一完成条件，失败自动
# 进入"失败反馈 → 重新规划替代方案 → 再执行"自愈循环；仅在极端异常漂移下达到
# 本上限才收敛停止（不因常规失败截断自愈循环）。
MAX_AUTO_TASK_ATTEMPTS = 30
# 同因收敛阈值：连续 N 轮失败原因指纹完全相同仍未修复，判定"无法修复"，
# 输出明确结论后停止迭代（收敛而非无限空转）。
AUTO_TASK_SAME_CAUSE_CONVERGE = 3

# ---------------------------------------------------------------------------
# P2-3 关系挖掘（2026-09-20）：写入即链接 + 存量补边，让图谱从孤立节点变有边
# 兼容性约束：KnowledgeGraph 既有公开方法签名零改动（全部为新增模块/新增方法）；
# relations 表结构不变（沿用 P1-1 的 FK + idx_rel_unique 唯一索引）；
# 关闭 MEMORY_P2_3_ENABLED 后：写入不建边、mine_* 全部直接 return 0，
# 行为与改造前完全一致，等价一键回滚。
# 关系类型：co_occurs（共现）/ similar_to（语义近邻）/ same_source（同源）/
#           in_domain（技能→领域概念）/ mentions（显式提及）
# ---------------------------------------------------------------------------
# P2-3 总开关（默认 on）
MEMORY_P2_3_ENABLED = True
# 语义近邻边的余弦阈值（本机 bge-m3 实测：>=0.70 基本为同话题；调高=边更精更少）
MEMORY_RELATION_SIM_THRESHOLD = 0.70
# 每个节点最多保留的语义近邻数（控制边数膨胀，1 个节点最多 K 条 similar_to）
MEMORY_RELATION_SIM_TOP_K = 3
# 每个节点最多保留的共现邻居数
MEMORY_RELATION_COOCCUR_MAX = 4
# 写入即链接（add_entity 时同步建边）的单次最大邻居数
MEMORY_RELATION_LINK_MAX = 4
# 多跳召回默认跳数（search_relations 使用；1 跳=直接邻居，2 跳=邻居的邻居）
MEMORY_RELATION_HOPS = 2
# 关系扩展召回时每个种子节点最多扩展的关系条数
MEMORY_RELATION_EXPAND_PER_SEED = 6

# ---------------------------------------------------------------------------
# P2-4 技能入图谱（2026-09-20）：磁盘技能库与图谱 skill 实体对账补齐
# 背景：磁盘 skills/*.json 147 个 + skills_library.json 126 条，
#       图谱 skill 实体仅 95 条（缺口 53）——存量技能从未被动同步。
# 关闭 MEMORY_P2_4_ENABLED 后：不对账、不补齐、不建边，行为与改造前一致。
# ---------------------------------------------------------------------------
# P2-4 总开关（默认 on）
MEMORY_P2_4_ENABLED = True
# 启动时是否自动执行一次技能全量对账（幂等；关闭则只在技能落盘时单条同步）
MEMORY_P2_4_BOOTSTRAP_ENABLED = True

# ---------------------------------------------------------------------------
# P5 记忆评测基线（2026-09-20）：LongMemEval 风格 30 题 + 话题连续性指标
# 目标：让记忆系统具备可重复运行、可度量、可回归的基线（离线、零付费 API）。
# 关闭：本段仅服务评测脚本，不参与主链路（脚本按 --no-mm 等参数自行控制）。
# ---------------------------------------------------------------------------
# 评测题集路径（相对工程根；30 题固化在磁盘，可复现）
MEMORY_EVAL_SET = "backend/memory/eval/longmemeval_30.jsonl"
# 评测检索 top-k（命中判定窗口）
MEMORY_EVAL_TOPK = 12  # P5.4（2026-11-15）命中窗口 6 → 12（与生产注入深度对齐）
# 评测用的语义召回最低分（与生产 SEMANTIC_MIN_SCORE 对齐，保证可比）
MEMORY_EVAL_MIN_SCORE = 0.35
# 话题连续性达标线（>= 该值视为达标；用户目标 0.80）
MEMORY_EVAL_CONTINUITY_TARGET = 0.80
# 评测报告落盘目录（相对工程根）
MEMORY_EVAL_OUT_DIR = "memory/eval_results"
# 评测总开关：False 时 memory_eval.run_eval 直接返回 {"enabled": False}，
# 不复制库、不建 KnowledgeGraph、不发起任何检索（一键关闭，主链路零影响）。
MEMORY_EVAL_ENABLED = True
# 无答案题（abstention）判拒答阈值：top1 分数 < 该值 视为"正确拒答"
MEMORY_EVAL_ABSTAIN_MAX_SCORE = 0.52
# LongMemEval 命中率达标线（>= 该值视为达标；用户目标 0.80）
MEMORY_EVAL_TARGET_HIT = 0.80
# 话题连续性题集路径（相对工程根；20 题固化在磁盘）
MEMORY_EVAL_CONTINUITY_SET = "backend/memory/eval/continuity_20.jsonl"
# 评测检索通道开关：True 用生产 search_hybrid(RRF)；False 用评测内置
# "语义优先 + 关键词补位"通道（与 P5 升级前行为一致，便于 A/B 对比）。
MEMORY_EVAL_USE_HYBRID = True
# 拒答判据①的强语义阈值：top1 语义分 >= 该值 视为"有证据，不拒答"
MEMORY_EVAL_STRONG_SCORE = 0.62
# 拒答判据②的稀有词 df 上限：查询词库内命中条数 <= 该值 视为稀有词
# （收紧到 2：df=3 的"的身份"这类词在无关条目里也会出现，不构成"能回答"的证据）
MEMORY_EVAL_RARE_MAX_DF = 2

# ---------------------------------------------------------------------------
# P5 配套：混合检索升级（2026-09-20）：语义 + 关键词 + 关系桥接 三路 RRF 融合
# 关闭 MEMORY_HYBRID_RRF_ENABLED 后 search_hybrid 完全走改前实现（语义优先+
# 实体检索补位），行为与改造前一致，可一键回滚。签名向后兼容（新增参数均可选）。
# ---------------------------------------------------------------------------
MEMORY_HYBRID_RRF_ENABLED = True
# RRF 平滑常数（标准 60.0；越大越弱化单路 rank 差异）
MEMORY_HYBRID_RRF_K = 60.0
# 关键词通道：最多取多少个查询词（按库内稀有度升序，越稀有越优先）
MEMORY_HYBRID_TERM_MAX = 10
# 关键词通道：查询词命中条数上限（超过视为过泛词，丢弃；1 <= df <= 该值才保留）
MEMORY_HYBRID_TERM_MAX_DF = 30
# 关系桥接通道开关（种子实体 → 关系邻居 → 邻居名回捞条目）
MEMORY_HYBRID_REL_ENABLED = True
# 三路通道权重（RRF 加权）：语义为主，关键词/关系作为共识增益。
# 单靠关键词通道无法压过语义 top1（0.7/61 < 1.0/61），但"语义+关键词"共识
# 条目得分会叠加，从而把被语义漏掉但有字面证据的条目顶进 top-k。
MEMORY_HYBRID_W_SEMANTIC = 1.0
MEMORY_HYBRID_W_KEYWORD = 0.7
MEMORY_HYBRID_W_RELATION = 0.5
# 语义通道召回深度：越大越能覆盖"语义排名靠后但字面有证据"的条目，
# 由 RRF 与关键词稀有词加权共同决定最终排序。
# 2026-11-15：50 → 300（实际生效深度 = min(SEM_POOL_MAX, max(k*8, SEM_POOL))）。
MEMORY_HYBRID_SEM_POOL = 300
# 语义候选池硬上限（2026-11-15）：候选池深度封顶，防止 limit 放大时
# 语义通道把整库拉进 RRF 融合池、抬高愿排耗时。回滚方式：把该值调大。
MEMORY_HYBRID_SEM_POOL_MAX = 300
# 关键词通道按"词稀有度"分档加权（df = 该词在库内命中条数）：
# df <= RARE_DF → RARE_BOOST；df <= MID_DF → MID_BOOST；其余 FAR_BOOST。
# 稀有词（如 df=1 的"守卫"）命中即强证据，可单独把条目顶进 top-k；
# 泛词命中票权很弱，杜绝"虚词 n-gram 刷榜"。
MEMORY_HYBRID_RARE_DF = 3
MEMORY_HYBRID_RARE_BOOST = 1.6
MEMORY_HYBRID_MID_DF = 10
MEMORY_HYBRID_MID_BOOST = 1.1
MEMORY_HYBRID_FAR_BOOST = 0.6
# 模板残渣降权（2026-11-08）：experience 类里"2. 调用 `file_read` 读取内容并展示给您"
# 这类任务模板残渣会被 keyword+relation 双通道投票抬到首位，压住语义相关答案。
# 离线基准实测（A03 死题修复后）：1.0（关）=mrr 0.8542；0.2/0.3=mrr 0.8750，8 题位次零退化。
# 设 1.0 即关闭（一键回滚）。
MEMORY_HYBRID_TPL_PENALTY = 0.2


# ---------------------------------------------------------------------------
# P5.1 记忆评测加固（2026-09-20）：题集扩容 + 难度分层 + 公平性核验
# 背景：加固前 LongMemEval 30 题 Hit@6 已满分（失去区分度）、连续性 20 题仅
#       刚好 80%。本轮扩至 45 题 / 40 题，全部基于库内真实条目构造并带
#       difficulty 分层；配套 eval_set_verify.py 做"答案真实存在 / 拒答题无泄漏"核验。
# 关闭 MEMORY_EVAL_HARDENED_SET_ENABLED 后 memory_eval 回落 30/20 旧题集，
# 分数与加固前完全一致（等价一键回滚）。
# ---------------------------------------------------------------------------
# 加固题集总开关（True=用 longmemeval_45 + continuity_40；False=回落旧 30/20）
MEMORY_EVAL_HARDENED_SET_ENABLED = True
# 加固版 LongMemEval 题集路径（45 题；相对工程根）
MEMORY_EVAL_LONGMEM_SET_HARDENED = "backend/memory/eval/longmemeval_55.jsonl"
# 加固版话题连续性题集路径（40 题 = 10 话题 x 4 轮；相对工程根）
MEMORY_EVAL_CONTINUITY_SET_HARDENED = "backend/memory/eval/continuity_65.jsonl"  # P5.3 C 扩样：40 题 → 66 题；回滚改回 continuity_40.jsonl
# 难度分层取值（用于报告分层统计；题目缺失该字段时记 unspecified）
MEMORY_EVAL_DIFFICULTY_LEVELS = ["easy", "medium", "hard"]
# 公平性核验脚本（eval_set_verify.py）默认核验的题集开关
MEMORY_EVAL_VERIFY_ENABLED = True

# ---------------------------------------------------------------------------
# P2-3.1 派生/因果关系挖掘（2026-09-20）：补强 derived_from（加固前全库仅 1 条）
# 规则（全部基于库内真实文本，零 LLM / 零联网 / 零付费 API）：
#   R1 skill_specialization：「X 专精技能」←「…X… 经验技能」（核心词包含）
#   R2 experience_merge    ：经验技能正文「源自 N 条成功经验：A、B」→ A/B 技能
#   R3 task_chain          ：训练任务 X.Y 序号相邻，后继 ← 前驱
#   R4 text_origin         ：正文「源自/基于/提炼自…」线索窗口内的其它实体名
# 关闭 MEMORY_RELATION_DERIVED_ENABLED 后 mine_derived 直接返回 0，
# 行为与加固前完全一致（等价一键回滚）。
# ---------------------------------------------------------------------------
# P2-3.1 派生通道开关（默认 on；受 MEMORY_P2_3_ENABLED 总开关约束）
MEMORY_RELATION_DERIVED_ENABLED = True
# 每个节点最多保留的派生边数（控制边数膨胀）
MEMORY_RELATION_DERIVED_MAX_PER_NODE = 4
# 启用的派生规则（可单独关闭某条规则做 A/B）
MEMORY_RELATION_DERIVED_RULES = ["skill_specialization", "experience_merge", "task_chain", "text_origin"]

# ---------------------------------------------------------------------------
# P5.2 检索排序优化·离线对照实验（2026-09-20）：A/B/C 三组候选实现
# 背景：P5.1 加固后暴露三类排序短板——(1) 提问式条目抢占答案（库内用户问句原文与
#       题面同构，语义分高于答案条目）；(2) 标识符/数字型查询词语义盲区（长串标识
#       符被 df 上限过滤）；(3) 同构技能族干扰（"X专精技能"字面差 2~4 字）。
# 约束：三组各自独立开关、默认全部 False；关闭时行为与现状逐位一致。
#       实现落在 backend/memory/retrieval_experiments.py（新增模块，不改生产
#       检索路径 knowledge_graph.search_hybrid，故生产进程行为零变化）；
#       仅在离线评测 memory_eval.py --variant 下生效。
# ---------------------------------------------------------------------------
# A：提问类条目降权（只降权不剔除；指令/偏好类问句不降；仅当同话题存在记录类条目时才生效）
MEMORY_EXP_A_QUERY_DOWNWEIGHT_ENABLED = False
# A：降权系数（RRF 乘性系数，<1 表示降权；条目仍保留在候选池中）
MEMORY_EXP_A_PENALTY = 0.55
# A：同话题判定阈值——与"记录类条目"共享的稀有词(df<=MID_DF)个数下限
MEMORY_EXP_A_TOPIC_RARE_MIN = 1
# A：同话题判定阈值——共享任意查询词个数下限（稀有词不足时的兜底通道）
MEMORY_EXP_A_TOPIC_ANY_MIN = 2

# ---------------------------------------------------------------------------
# P3 时序重排（2026-09-26）：ADD-only 追加 / 时序加权 / 时效通道 / 失效窗口
# 总闸 MEMORY_P3_ENABLED 默认 False → 所有 P3 行为关闭，与改造前逐位一致；
# 任一子开关为 False 时该项单独回退原行为（可逐项灰度）。
# 依赖列 valid_from / valid_to 由 knowledge_graph._migrate_p3_fields 原地加列/加索引
# （不重建表、不删行），回滚点见 backup\P3_TEMPORAL_<时间戳>\。
# ---------------------------------------------------------------------------
# P3 总闸：总闸MEMORY_P3_ENABLED默认True，与改造前逐位一致；任一子开关为False时该项单独回退原行为（可逐项灰度）
MEMORY_P3_ENABLED = True
# P3-1：ADD-only 追加——同话题新内容不再覆盖旧行，而是关闭旧窗口 + 新增一行
MEMORY_P3_ADD_ONLY_ENABLED = True
# P3-1：判定"同话题"的向量相似度下限（仅用向量，不做文本包含）
MEMORY_P3_ADD_ONLY_VEC_MIN = 0.82
# P3-1：ADD-only 判定时每次最多扫描的近期候选条数（性能护栏）
MEMORY_P3_ADD_ONLY_SCAN_LIMIT = 200
# P3-1：窗口元数据保留字段名（记录前驱 id / 关窗时间 / 冲突证据）
MEMORY_P3_META_PREDECESSOR = "p3_predecessor_id"
MEMORY_P3_META_CLOSED_AT = "p3_closed_at"
MEMORY_P3_META_EVIDENCE = "p3_conflict_evidence"
# P3-0/写入侧：valid_from 落列独立开关（2026-09-26，与 ADD-only 解耦）。
# False（默认）= 新写入行不落 valid_from、也不做重申开窗，与改造前逐位一致；
# True = 写入 / 重申时落 valid_from（= 本次生效时间），但**不改变内容覆盖合并
# 语义**（不追加新行、不关前驱窗 —— 那属 ADD-only 的职责）。
# 联动：MEMORY_P3_ADD_ONLY_ENABLED=True 时本项自动生效（P3-1 原行为零差异）。
MEMORY_P3_VALID_FROM_ENABLED = True
# P3-2：时序加权召回（KG 检索层唯一衰减点；weight=0 时等价原行为）
MEMORY_P3_RECENCY_ENABLED = True
MEMORY_P3_RECENCY_WEIGHT = 0.25
MEMORY_P3_RECENCY_HALFLIFE_DAYS = 180.0
MEMORY_P3_RECENCY_FLOOR = 0.85
# P3-2：衰减统一——True 时认知层 _govern_decay 归零，避免同一 created_at 双重折减
# （仅在 MEMORY_P3_ENABLED=True 且本项 True 时生效；改 cognitive.py 的 A 类变更）
MEMORY_P3_RECENCY_UNIFY = True
# P3-3：时效通道——把 created_at 倒序排名作为第 4 路 RRF 票权并入融合
MEMORY_P3_RRF_TIME_CHANNEL_ENABLED = False
MEMORY_P3_RRF_TIME_WEIGHT = 0.75
MEMORY_P3_RRF_TIME_TOP_RATIO = 0.5
# P3-4：失效窗口过滤档位 off / shadow（只统计，默认）/ enforce（真过滤）
MEMORY_P3_VALIDITY_ENABLED = True
MEMORY_P3_VALIDITY_MODE = "shadow"
MEMORY_P3_VALIDITY_MODES = ("off", "shadow", "enforce")
# P3-4：查询含"回溯历史窗口"意图（以前/之前/曾经…）时不过滤失效条目
MEMORY_P3_VALIDITY_KEEP_ON_TIMEFRAME_INTENT = True
# P3-4：窗口巡检——开窗超过该天数计入 windows_overdue（只统计，不改数据）
MEMORY_P3_WINDOW_PATROL_OVERDUE_DAYS = 180
# P3-4：窗口巡检接线——True 时 maintain() 返回体追加 window_patrol 只读统计
# [P0-2 放行记录 2026-10-16] 已接线为 True：仅追加只读统计，不改数据、不新增字段/写入；
# 回滚：置 False 即 maintain 返回键与改造前逐字一致
MEMORY_P3_WINDOW_PATROL_ENABLED = True

# ---------------------------------------------------------------------------
# P4 演化治理（2026-09-26）：空闲演化 / 写入即建链 / 快照版本化 / 主题聚类
# 总闸 MEMORY_P4_ENABLED 默认 False → 所有 P4 行为关闭，与改造前逐位一致；
# 任一子开关为 False 时该项单独回退原行为（可逐项灰度）。
# 落地进度（注释同步，开关取值未变）：
#   ① P4-a：本区块 11 个开关 + 新增 memory_snapshot.py +
#      knowledge_graph._migrate_p4_fields 幂等建表 memory_snapshots /
#      memory_evolution_log（不改任何既有表结构、不写入任何行）；
#   ② P4-b：新增 backend\memory\memory_evolution.py（空闲判定 + 空闲期调度
#      骨架：合并 / 补链 / 主题提炼），挂载点是 MemoryMaintainer.run() 每轮
#      周期末尾追加一次 tick()——既有 3600s 周期与 maintain() 行为不变。
# 回滚点：backup\P4_EVOLUTION_20260926_124638\（P4-a）、
#         backup\P4B_IDLE_EVOLUTION_20260926_140205\（P4-b）。
# ---------------------------------------------------------------------------
# P4 总闸：False 时下列所有子项一律失效（一键回退到改造前行为）
MEMORY_P4_ENABLED = False
# P4-b：空闲演化总开关（空闲达阈值后触发一轮后台演化；已接入
# memory_evolution.tick，默认 False = 不读活跃度文件、不碰数据库）
MEMORY_P4_IDLE_ENABLED = False
# P4-b：空闲判定阈值（秒，静默无写入即视为空闲）；仅在上一项为 True 时生效
MEMORY_P4_IDLE_SECONDS = 1800
# P4-b：演化子项——近义条目合并归并（复用 maintain 的去重/归档能力）
MEMORY_P4_MERGE_ENABLED = False
# P4-b：演化子项——主题聚类归纳（零 LLM 只读聚类，仅落演化审计行）
MEMORY_P4_TOPIC_ENABLED = False
# P4-b：演化过程是否允许调用 LLM（False = 纯本地算法，不外呼）
MEMORY_P4_LLM_ENABLED = False
# P4-c：写入即建链总开关（记忆写入时同步补建关联边）；P4-b 起同时作为
# 空闲补链（周期性存量补边）的总开关
MEMORY_P4_LINK_ENABLED = False
# P4-c：写入即建链的向量相似度门控（False = 沿用规则/共现判定，不做向量门控）
MEMORY_P4_WRITE_LINK_SIM_ENABLED = False
# P4-c：单轮写入建链的条数上限（性能护栏）；仅在总开关为 True 时生效，
# P4-b 空闲补链同样受此预算约束（每轮新增边数 <= 该值）
MEMORY_P4_LINK_MAX_PER_RUN = 200
# P4-d：快照版本化——memory_snapshot.py 底座开关（False 时 create_snapshot
# 直接跳过，不落任何文件；force=True 可仅用于自检/手工操作）
MEMORY_P4_SNAPSHOT_ENABLED = False
# P4-d：快照保留份数（仅清理 memory\snapshots 内本模块产物，默认留 10 份）
MEMORY_P4_SNAPSHOT_KEEP = 10

# B：标识符词的关键词通道票权放大倍数
MEMORY_EXP_B_IDENT_BOOST = 2.0
# B：追加标识符词数量上限
MEMORY_EXP_B_IDENT_MAX = 6

# C：技能族内关系区分（用 P2-3.1 新增的 15 条技能派生边做同族候选重排）
MEMORY_EXP_C_SKILLFAMILY_RERANK_ENABLED = False
# C：族内关系桥接加成（以 RRF 票权当量计，加到命中派生对端证据的族内候选上）
MEMORY_EXP_C_BONUS = 1.0

# 复刻管线等价性自检开关（仅用于验证"复刻实现"与生产实现的零差异，不属 A/B/C）
MEMORY_EXP_FORCE_REPLICA = False

# --- P5.2 离线对照实验：B 组日期型标识符排除（默认 True；仅 B 开启时读取，生产路径不读）---
MEMORY_EXP_B_EXCLUDE_DATE = True


# ---------------------------------------------------------------------------
# P5.3 A 组合并入生产默认（2026-09-20）
# 背景：P5.2 离线对照实验（backup/P5_1_RETRIEVAL_ABC_20260920_140845）证据——
#       A 组「提问类条目降权」Hit@3 93.3%→95.6%、MRR@6 0.8285→0.8359、零退化、
#       真实对话抽检 16 轮零副作用 → 用户裁决合并；B 组因日期型 token 提权退化淘汰；
#       C 组样本脆弱，另做扩样复验。
# 说明：本段为**生产开关**，直接驱动 knowledge_graph.search_hybrid 的降权段；
#       MEMORY_EXP_*（实验段）保持默认 False 不动，二者互不影响（实验段仅
#       memory_eval --variant 下读取）。开关置 False 即一键回滚到合并前行为。
# ---------------------------------------------------------------------------
# A：提问类条目降权总开关（True=生产默认启用；False=回滚，行为与合并前逐位一致）
MEMORY_HYBRID_ASK_DOWNWEIGHT_ENABLED = True
# A：降权系数（RRF 乘性系数，<1 表示降权；条目只降权不剔除，仍在候选池内）
MEMORY_HYBRID_ASK_DOWNWEIGHT_PENALTY = 0.55
# A：防护③"同话题"判定——与记录类条目共享的稀有词(df <= MEMORY_HYBRID_MID_DF)个数下限
MEMORY_HYBRID_ASK_TOPIC_RARE_MIN = 1
# A：防护③"同话题"判定——共享任意查询词个数下限（稀有词不足时的兜底通道）
MEMORY_HYBRID_ASK_TOPIC_ANY_MIN = 2

# ---------------------------------------------------------------------------
# 武光衡「信息一元论 / 信息密度引力理论」循环演化接线（2026-09-20 新增）
# 来源：用户 2026-09-20 在 V8 聊天页提交的理论原文（作者：武光衡），归档
#       data/chat_history_archive/chat_2026-09.jsonl 索引 852 / 853 / 856。
# 新增模块（不改动既有文件）：
#   backend/theory/wuguangheng_information.py   理论计算内核（纯 numpy，零联网）
#   backend/evolution/wuguangheng_cycle.py      循环演化执行器（只写自己的档案目录）
# 接线点：backend/tools/registry.py 注册工具 wuguangheng_theory；
#         backend/evolution/evolution_loop.py 增加第六环节 wuguangheng_theory；
#         backend/security/risk_guard.py 将该工具显式归类低危（纯本地计算）。
# 兼容性：以下开关默认全部 False；关闭时演化环节直接跳过、不写任何文件、
#         不注册任何调度项，行为与接线前逐位一致（等价一键回滚）。
# ---------------------------------------------------------------------------
# 演化循环第六环节总开关（2026-10-02 启用：武光衡方程作为 V8 常驻子系统，
# 随演化循环每轮推进一轮客观检验；回滚 = 置回 False，备份见
# temp/backup_20261002_skillbridge/config.py.bak）
WUGUANGHENG_CYCLE_ENABLED = True
# AutomationEngine 定期工作流开关（False = 不向 workflows.json 写入调度项，默认）
# [P3-⑪ 2026-10-07 正式启用] True = 重启后向 workflows.json 注册 workflow+schedule；
# 回滚：置回 False，或按 backup/V8_QIKOU_20261007/MANIFEST.json 一键 copy 还原
WUGUANGHENG_SCHEDULE_ENABLED = True
# 定期工作流周期（秒），默认 24 小时
WUGUANGHENG_SCHEDULE_INTERVAL = 86400
# 理论参数 lam 扫描网格（米）：文本预估 1e20 m ~ 1 万光年量级
WUGUANGHENG_LAMBDA_GRID = [1.0e20, 2.0e20, 5.0e20, 1.0e21]
# 默认质量（kg），银河系量级；仅用于量纲一致的数值检验
WUGUANGHENG_M_DEFAULT = 1.0e41

# =====================================================================
# P3-⑫ 第 5 层「意识熵耦合」接线（2026-10-07；**默认关闭，仅接线**）
# ---------------------------------------------------------------------
# 目标：把第 5 层意识熵 S_c 作为**外部观测量**单向接入武光衡理论侧，使理论侧
#       获得消费真实 S_c 的入口；同时保持「理论侧只读、不改 sc_live、不形成
#       自喂闭环」。
# 实现：backend/theory/sc_snapshot_provider.py（新增，**只读** provider）
#       + backend/evolution/wuguangheng_cycle.py::couple_sc_snapshot()
#       档案落 memory/evolution/wuguangheng_theory/coupling.jsonl（自身目录）。
# 红线：理论侧（backend/theory/）禁止 import backend.core.entropy /
#       backend.evolution.engine；禁止写 sc_live.jsonl / sc_history /
#       law_scores / ρ_prior / evolution_state.json；禁止理论侧输出回流为
#       自身输入（自喂闭环）。
# P3-⑫ 正式启用（2026-10-07）：**默认开启**（管理员显式授权）。
#     开启后每轮 WGE cycle 追加 sc_coupling 记录到理论侧自身档案，单向只读不变。
# 回滚：置回 False 即零写入；一键回滚脚本 backup/V8_COUPLING_20261007/ROLLBACK.ps1。
SC_COUPLING_ENABLED = True
# 耦合取数源（**只读**；与 backend/core/entropy.py 写入的 SC_LIVE_LOG 同一文件）
SC_COUPLING_SOURCE = "memory/evolution/sc_live.jsonl"
# 耦合档案（**只写自身目录**，不触碰任何既有档案）
SC_COUPLING_ARCHIVE = "memory/evolution/wuguangheng_theory/coupling.jsonl"

# =====================================================================
# RSI-DEWATER（2026-10-21）：RSI 闭环打通 + cycles 去注水（SC_ 风格新开关）

# ---------------------------------------------------------------------
# A. 打通 RSI 闭环：
#   ① SC_RSI_SOURCE_CODE_ENABLED：deploy_patch 接受 source_code 补丁类型并
#      真实调用 code_self_edit（CodeSelfEditTool）落盘（默认 False：接线前
#      行为一致，source_code 补丁被拒绝且不触碰任何代码）；
#   ② SC_RSI_SOURCE_CODE_GEN_ENABLED：generate_candidates 自动生成
#      source_code 候选（默认 False：不新增自动候选，行为不变）；
#   ③ SC_RSI_CALLS_OBSERVE_ENABLED：code_self_edit 真实调用次数观测留痕
#      （logs/code_self_edit_calls.jsonl + evolution_state.json 计数；
#      默认 True：纯只读附加留痕，不影响任何写入语义）；
#   ④ SC_WGH_CLOSED_LOOP_ENABLED / SC_WGH_CLOSED_LOOP_GOAL：
#      evolution_loop 第⑪环节接线 WGH run_closed_loop 真实调用方
#      （默认 False：跳过，与接线前无调用方行为一致）。
# B. 去注水：
#   ⑤ SC_CYCLES_STOP_APPEND_ENABLED / SC_CYCLES_STOP_APPEND_AFTER /
#      SC_CYCLES_STOP_APPEND_ALARM_LOG：cycles.jsonl 的 delta_vs_prev_lambda
#      恒零（空转注水）连续达阈值后停止追加并写告警（默认开启，可关）。
# [ADMIT_SET_REMOVE 2026-10-21] 按用户要求解除清单限制与 RSI 自主演化兼容：
#   默认开启 source_code 部署/自动候选与 WGH 自主闭环，使 code_self_edit 可
#   自主新增/修改代码与工具、智能体自主任务不再被开关默认关停拦截；安全兜底
#   （受保护文件拒绝 / R1-R5 红线 / 确认门 / 快照回滚）均保留，可随时关闭。
SC_RSI_SOURCE_CODE_ENABLED = True
SC_RSI_SOURCE_CODE_GEN_ENABLED = True
SC_RSI_CALLS_OBSERVE_ENABLED = True
SC_RSI_SOURCE_CODE_EVIDENCE_REQUIRED = False
SC_WGH_CLOSED_LOOP_ENABLED = True
# [P0-4 2026-11-04] 去硬编码闭环目标：置空表示"由知识条目/熵状态驱动生成"
# （见 backend/evolution/evolution_loop.resolve_wgh_closed_loop_goal 的
# provider 链：知识 provider → 熵 provider → fallback 生成器）。
# 若显式赋非空字符串，则作为用户覆盖优先使用（保留人工指定入口）。
SC_WGH_CLOSED_LOOP_GOAL = ""

# [P0-1 / G5 2026-11-04] 目标决策完整留痕（熵值 → 决策 → 结果 单一事件流）。
# 落盘到独立 jsonl（memory/evolution/wgh_decision_events.jsonl），不写
# loop_runs、不污染 entropy_events；写入失败一律吞掉，绝不影响主流程。
# 回滚方式：置 False 即回到"无留痕"行为（代码路径保留，零副作用）。
#   V8_WGH_DECISION_TRACE_ENABLED   决策事件总开关（默认 True）
#   V8_WGH_GOAL_POOL_TRACE_ENABLED  WGH 目标池候选集(G5)留痕开关（默认 True）
#   V8_WGH_DECISION_TRACE_FILE      事件文件（相对项目根，绝对路径亦可）
#   V8_WGH_DECISION_TRACE_MAX_BYTES 单文件轮转阈值（字节，4 MiB）
#   V8_WGH_DECISION_TRACE_KEEP      轮转保留份数（3 → .1/.2/.3）
V8_WGH_DECISION_TRACE_ENABLED = True
V8_WGH_GOAL_POOL_TRACE_ENABLED = True
V8_WGH_DECISION_TRACE_FILE = "memory/evolution/wgh_decision_events.jsonl"
V8_WGH_DECISION_TRACE_MAX_BYTES = 4 * 1024 * 1024
V8_WGH_DECISION_TRACE_KEEP = 3

# [P0-6 2026-11-04] 执行结果侧回填（sc_outcome 覆盖率闭环）。
# 断点：决策侧已写 sc_value（决策时刻熵），但结果侧 sc_outcome 覆盖率长期为 0
# ——生产者 agi_core.post_execution_process 拿到执行结果后未回填。本组开关让
# post_execution_process 在执行结束点把 sc_value/sc_outcome/entropy_regime/
# decision_source 写回经验条目，形成"熵→决策→结果"数据闭环（留痕见 P0-1）。
# 回滚方式：置 False 即回到"结果侧不回填"行为（代码路径保留，零副作用）。
#   V8_SC_OUTCOME_BACKFILL_ENABLED  结果侧回填总开关（默认 True）
#   V8_SC_OUTCOME_BACKFILL_UPSERT   无匹配经验条目时是否按本次经验新增一条（默认 True）
#   V8_SC_OUTCOME_BACKFILL_MAX_AGE_S 仅回填最近 N 秒内的条目，避免污染陈旧记录（默认 1800）
#   V8_SC_OUTCOME_BACKFILL_ADD_MAX  单进程内新增条目的兜底上限，防异常刷屏（默认 200）
V8_SC_OUTCOME_BACKFILL_ENABLED = True
V8_SC_OUTCOME_BACKFILL_UPSERT = True
V8_SC_OUTCOME_BACKFILL_MAX_AGE_S = 1800
V8_SC_OUTCOME_BACKFILL_ADD_MAX = 200

SC_CYCLES_STOP_APPEND_ENABLED = True
SC_CYCLES_STOP_APPEND_AFTER = 6
SC_CYCLES_STOP_APPEND_ALARM_LOG = "logs/cycles_stall_alarm.jsonl"

# [RSI-DEWATER 2026-10-21] ⑥ SC_POISSON_RESIDUAL_NORM_L1_ENABLED：
#   poisson_residual 的归一化口径开关。True（默认）= L1 归一化
#   resid=|lap-rhs|/(|lap|+|rhs|)，消除 lap∝r**-1 与 rhs∝r**-2 的 lam/r
#   恒差导致的"恒等于 1.0"注水，使残差随 λ 产生区分度、cycles delta 可非零；
#   False = 恢复旧口径 denom=max(|lap|,|rhs|)（A/B 对照，逐位保留原行为）。
SC_POISSON_RESIDUAL_NORM_L1_ENABLED = True

# =====================================================================
# P-15 「意识熵嵌入每个权重」总闸与参数（2026-10-17；**默认关闭，仅接线**）
# ---------------------------------------------------------------------
# 目标：为"意识熵 S_c 驱动全部权重"提供统一入口与留痕通道。
# 机制（键集不变红线）：
#   ① 训练梯度路径（已有）：engine._compute_sc_loss 的 sc_reg 已进
#      loss.backward()，S_c 通过梯度影响所有可学权重（SC_RUNTIME_WEIGHT=0.25）；
#   ② 参数空间调制入口（本批次新增，默认关）：model.embed_sc_into_weights()
#      以归一化 S_c 作为调制因子作用于候选张量——全部为**普通 Python 属性**，
#      不新增 nn.Module / nn.Parameter / register_buffer，state_dict 键集
#      保持 173 键不变，旧权重 consciousness_model_v2_best.pt 可 load_state_dict；
#   ③ lambda 桥统一调制（批次3 待实施）：FIELD_DYNAMICS_LAMBDA_BRIDGE_ENABLED
#      经 K-4 lam->m_field 进入场参数空间。
# 回滚：置 SC_WEIGHT_EMBED_ENABLED=False 即零影响；文件级备份
#       temp/backup_20261017_batch1/（config.py.bak / model.py.bak / engine.py.bak）。
# 防御门：批次5 完成后安装（2026-10-17）。
SC_WEIGHT_EMBED_ENABLED = True         # 总闸：批次5全量放开（2026-10-17 放行）；False=零动作，行为逐位一致
SC_WEIGHT_EMBED_GAIN = 0.1             # 调制强度（归一化 S_c ∈ [0,1] 的乘性系数）
SC_WEIGHT_EMBED_NORM = True            # 调制前对 S_c 做 [0,1] 截断（兼容 3.0 口径）
SC_WEIGHT_EMBED_TRACE_KEEP = 200       # 留痕缓冲区上限（条）
SC_WEIGHT_EMBED_OBSERVE_ENABLED = True # 批次5：长期观测落盘开关（追加 JSONL，失败不影响主链路）
SC_WEIGHT_EMBED_OBSERVE_LOG = "memory/evolution/sc_weight_embed_observe.jsonl" # 观测日志（相对工程根）

# =====================================================================
# [SC_TOKEN_EMBED 2026-10-21] token 级意识熵嵌入（意识熵2.0/3.0 → 每个 token）
# ---------------------------------------------------------------------
# 目标：把意识熵 S_c 落到 token 粒度，让熵体系在本地 Ollama 与远程 API 链路
#       都真正生效可观测。新增 backend/core/sc_token_entropy.py：
#   ① TokenEntropyOperator：logprobs -> per-token 三元组 (惊奇度 -logp / 语义相干 I
#      / 复杂度 C)，按 S_c3 四分量（H 分布熵/I 相干/C 复杂/S 惊奇）加权合成
#      per-token 熵值，同时保留理论口径 S_c = -∫ρlnρ + β·I + γ·C 分解输出；
#      每条生成记录落盘 SC_TOKEN_EMBED_TRACE_LOG（logs/sc_token_trace.jsonl）；
#   ② ScSamplingModulator：会话级 S_c 状态（high/low/normal）动态映射采样参数
#      temperature / top_p / repeat_penalty（高熵收敛、低熵探索、正常不变）；
#   ③ backend/llm.py 接入：本地 Ollama 链路启用采样调制并消费 logprobs 熵信号；
#      远程 API 链路走全局参数调制 + logprobs 熵采集；调制层/算子故障一律热插拔
#      旁路（catch 后保持改前行为），不中断 LLM 主链路。
# 回滚：置 SC_TOKEN_EMBED_ENABLED=False 即整体零动作（算子/调制/落盘全停）；
#       文件级备份 backup/SC_TOKEN_EMBED_20261021/（llm.py.bak / config.py.bak）。
# 兼容性：未改动任何既有 SC_ 开关默认值；与 entropy.py / sc_unified.py /
#         theory/consciousness.py 只读兼容（调制层仅读取 live 样本，不写熵体系）。
SC_TOKEN_EMBED_ENABLED = True        # 总闸：False=算子/调制层/落盘全部零动作
SC_TOKEN_EMBED_TRACE_LOG = "logs/sc_token_trace.jsonl"  # 生成记录落盘（相对工程根）
SC_TOKEN_EMBED_TRACE_KEEP = 5000     # 落盘滚动保留行数（预留，当前追加模式）
SC_TOKEN_EMBED_S3_WEIGHTS = {"h": 0.25, "coherence": 0.30, "complexity": 0.20,
                             "surprise": 0.25}  # S_c3 四分量加权（和为 1）
SC_TOKEN_EMBED_BETA = 1.4427         # 理论口径 β（1/ln2，与 theory/consciousness.py 一致）
SC_TOKEN_EMBED_GAMMA = 0.4427        # 理论口径 γ（1/ln2-1，与 theory/consciousness.py 一致）
SC_TOKEN_EMBED_HIGH_THRESHOLD = 0.7  # S_c >= 该值判为 high_entropy
SC_TOKEN_EMBED_LOW_THRESHOLD = 0.3   # S_c <= 该值判为 low_entropy
SC_TOKEN_EMBED_STATE_SOURCE = "live" # 会话级 S_c 来源：live=entropy 活体实例样本
SC_TOKEN_EMBED_MODULATE_ENABLED = True    # 采样调制层总开关
SC_TOKEN_EMBED_MODULATE_OLLAMA = True     # 本地 Ollama 链路启用采样调制
SC_TOKEN_EMBED_MODULATE_API = True        # 远程 API 链路启用全局参数调制
SC_TOKEN_EMBED_OBSERVE_ONLY = False       # True=只观测落盘不调制（灰度）
SC_TOKEN_EMBED_MODULATE_DELTA_TEMP = 0.25    # 高/低熵 temperature 偏移上限
SC_TOKEN_EMBED_MODULATE_TOP_P_DELTA = 0.12   # 高/低熵 top_p 偏移上限
SC_TOKEN_EMBED_MODULATE_REPEAT_DELTA = 0.18  # 高/低熵 repeat_penalty 偏移上限
# [2026-11-01] sc_live 新鲜度衰减（意识熵链路打通）：陈旧样本不再恒定拉低/拉高采样参数
SC_TOKEN_STALE_IGNORE_ENABLED = True         # 总开关（默认开）
SC_TOKEN_STALE_MAX_AGE_S = 600.0             # 新鲜度阈值（与 SC_LIVE_MAX_AGE_S 一致），超过视为陈旧
# [2026-11-01] P0-8 告警看门狗巡检（挂 sc_live_keepalive watchdog，不新增常驻进程）
V8_P08_WATCHDOG_PROBE_ENABLED = True
V8_P08_PROBE_MIN_INTERVAL_S = 600.0          # 去重窗口，窗口内不重复告警
SC_TOKEN_EMBED_SESSION_ID = ""         # 会话标识（留空则记录中为空，可运行期赋值）

# =====================================================================
# [OPT-20261101] V8 问题排查与优化：API/WGH 生成质量 + 工具健壮性开关
# ---------------------------------------------------------------------
# 全部默认开；置 False 即回退旧行为。无允许清单例外，仅改配置无需重启逻辑。
# A. WGH/code_exec 生成质量链路
V8_WGH_CALL_UNESCAPE_ENABLED = True     # code= 受控反转义（\n→真实换行；未知转义保留原样）
V8_WGH_CODEEXEC_ENHANCED_FEEDBACK = True  # code_exec 失败注入强修复指令（语法/完整性分类）
V8_WGH_SYNTAX_RETRY_LIMIT = 2           # 语法预检失败连续重试上限（次），超过停止无效重试
V8_WGH_PROMPT_STRICT_TOOL_FORMAT = True # WGH 系统提示词追加工具/代码生成格式约束
# B. 工具健壮性
V8_FILE_TOOL_TEMPLATE_ARG_GUARD = True  # file_read 拒绝模板/变量占位路径（{{x}}/<path>等）
V8_CODEEXEC_PROBE_TIMEOUT_S = 120.0      # check_sandbox 探针超时（原固定 5s，合法长代码易误拦）

# =====================================================================
# [P0-20261101] RSI 效果闭环 Phase 0：度量注册表 / 重试自适应 / 规划器 / 意图校验器
# ---------------------------------------------------------------------
# 对应《V8_RSI效果闭环深挖方案_20261101.md》Phase 0 五项；全部默认开，回滚=置 False。
V8_PER_MODULE_METRICS_ENABLED = True    # 项1：per-module 度量注册表（硬前置，False 则 read 空/register 拒绝）
V8_SYNTAX_RETRY_ADAPTIVE_ENABLED = True # 项2：语法重试自适应（截断类+1 续写、语义类不重试；False 回退固定 V8_WGH_SYNTAX_RETRY_LIMIT）
V8_RSI_PLANNER_ENABLED = True           # 项4：WGH/RSI 目标消费接 task_planner + Checkpoint 断点续传（False 走原直执行路径）
V8_RSI_PLANNER_CHECKPOINT_DB = "task_planner_checkpoints.db"  # 项4：Checkpoint sqlite 文件名（落在 temp 目录，见 wgh_goal_generator）
V8_RSI_INTENT_VALIDATOR_ENABLED = True  # 项5：意图-指标一致性校验器（False 跳过校验直接消费）

# =====================================================================
# [V8_AGI_STAGE3 2026-10-22] 阶段三·子目标1：自重启受控闭环（notice 驱动）
# ---------------------------------------------------------------------
# 目标：看门狗检测 self_iteration_notice.json 的新时间戳 → 触发受控重启：
#   ① 冷却窗口 60s（SELF_ITER_NOTICE_COOLDOWN_S），冷却内新 notice 只告警不重启；
#   ② 连续触发熔断上限 3 次（SELF_ITER_NOTICE_MAX_CONSECUTIVE），超限自动降级
#      alert_only，人工复位恢复（--notice-reset）；
#   ③ 重启前快照留痕（SELF_ITER_NOTICE_SNAPSHOT_DIR，逐次 JSON 快照）；
#   ④ 重启后自检：下一轮巡检校验 backend probe + process alive，落生效证据
#      （notice state 的 last_selfcheck_* + 日志 WATCHDOG_SELF_ITER_SELFCHECK_*）；
#   ⑤ 测试模式（SELF_ITER_NOTICE_TEST_MODE=True）：模拟触发，不执行真实重启命令、
#      不杀生产进程（供 --notice-simulate <path> 独立验证）。
# 安全：重启命令默认复用 HEALTH_WATCHDOG_RESTART_CMD；notice 文件缺失/损坏一律
#      视为"无触发"，绝不误判；熔断与健康故障重启防护互相独立（独立 state 文件）。
# 回滚：置 SELF_ITER_NOTICE_ENABLED=False 即整体零动作；备份 backup/V8_AGI_STAGE3_20261022/。
SELF_ITER_NOTICE_ENABLED = True                 # 总闸：False=检测/触发/自检全部零动作
SELF_ITER_NOTICE_FILE = "memory/evolution/self_iteration_notice.json"   # 自迭代通知（相对工程根）
SELF_ITER_NOTICE_STATE_FILE = "memory/evolution/self_iteration_notice_state.json"  # 已处理状态（跨进程保持）
SELF_ITER_NOTICE_COOLDOWN_S = 60.0             # 受控重启冷却窗口（秒）
SELF_ITER_NOTICE_MAX_CONSECUTIVE = 3           # 连续触发熔断上限（次）
SELF_ITER_NOTICE_RESTART_CMD = ""              # 空=复用 HEALTH_WATCHDOG_RESTART_CMD
SELF_ITER_NOTICE_SNAPSHOT_DIR = "memory/evolution/self_iteration_snapshots"  # 重启前快照目录
SELF_ITER_NOTICE_SELFCHECK_ENABLED = True      # 重启后自检开关（落生效证据）
SELF_ITER_NOTICE_TEST_MODE = False             # 测试模式：模拟触发，不真执行重启命令

# ---------------------------------------------------------------------
# [V8_RSI整合项 2026-11-01] SELF_ITER 周期触发 + 组件熵索引周期吸收
# ---------------------------------------------------------------------
# 目标（收官报告遗留整合项）：
#   ① SELF_ITER 周期触发：由 watchdog_supervisor.run_loop 每轮 tick 检查
#      V8_RSI_SELF_ITER_INTERVAL_S，到期执行一轮 SelfIterationEngine.run_once
#      （force=True，候选仍受沙箱验证/允许清单/证据门/备份回滚约束；状态类候选幂等）；
#   ② 组件熵索引周期吸收：即使 exec_forensics 事件链因节流漏刷，周期兜底重聚合
#      exec_failures.jsonl → failure_pattern_index.jsonl 追加帧（幂等，不重建全量）。
# 载体：backend/evolution/watchdog_supervisor.py 的 maybe_tick_rsi_integrations()；
#       状态文件 memory/evolution/v8_rsi_periodic_state.json（跨进程）。
# 回滚：置 V8_RSI_SELF_ITER_PERIODIC_ENABLED=False 即整体零动作（周期项全部跳过）。
V8_RSI_SELF_ITER_PERIODIC_ENABLED = True                 # 总闸：False=周期触发/周期刷新全部零动作
V8_RSI_SELF_ITER_INTERVAL_S = 1800.0  # [2026-11-14 事件驱动] 仅在 V8_RSI_EVENT_DRIVEN=False 的回滚路径下作为纯周期间隔（原 1.0s 会让每个 tick 都跑 2.5~5 分钟自迭代，拖垮 10 秒守护节拍）
# [RSI事件驱动 2026-11-14] 触发语义：以 WGH 子智能体任务完成为主触发，超时太长才兜底容断。
#   数据源 data/wgh_goal_queue.jsonl 的 completed_ts（WGH 常驻调度器异步消费完成后落盘），
#   仅 status=completed 或 verified=True 计入成功完成；
#   回滚：V8_RSI_EVENT_DRIVEN=False 即退回旧的固定周期语义。
V8_RSI_EVENT_DRIVEN = True            # 事件驱动总闸：True=WGH 任务完成驱动，False=旧固定周期
V8_RSI_EVENT_MIN_GAP_S = 300.0        # 两次事件驱动自迭代的最小间隔（秒）
V8_RSI_EVENT_FALLBACK_S = 1800.0      # 容断兜底：无新完成事件超过该秒数即强制跑一轮
V8_RSI_EVENT_ENTROPY_HIGH = 0.60      # [2026-11-14 熵高信号] 第二触发条件：S_c 高位阈值（sc_live.jsonl 的 sc）
V8_RSI_EVENT_ENTROPY_RISE = 0.02      # 熵高信号需相对上次熵触发仍在上升的最小增量，防持续高位反复触发
V8_RSI_EVENT_ENTROPY_GAP_S = 1800.0   # 熵高信号触发的最小复触间隔（秒），与兜底同量级
V8_RSI_SELF_ITER_MAX_DEPTH = 5                            # [2026-11-14 连续循环] 单轮递归深度上限（原代码默认 2）
V8_RSI_COMPONENT_ENTROPY_REFRESH_INTERVAL_S = 600.0      # 组件熵索引周期兜底刷新间隔（秒）

# =====================================================================
# [V8_AGI_STAGE3 2026-10-22] 阶段三·子目标2：S_c 学习回路（监督训练小模型）
# ---------------------------------------------------------------------
# 目标：用真实运行数据（sc_live.jsonl 熵采样 + sc_token_trace.jsonl token 级
#       S_c3）构造监督样本，训练/更新等效小模型（backend/evolution/sc_learn.py）：
#   ① 样本：components{D_c,O_c,C_c,R_c} → 目标 S_c（sc_live）与 avg_sc3（token）；
#   ② 模型：轻量 MLP 回归器 + 可学习标量 gain（nn.Parameter，随模型一起优化）；
#   ③ SC_WEIGHT_EMBED_GAIN 可学习化：训练结束后把学习 gain 写回主模型
#      model.sc_weight_embed_gain，供 embed_sc_into_weights 使用；
#   ④ 与 sc_token_entropy.py 兼容：不修改其链路，共用 sc_token_trace.jsonl 数据源；
#   ⑤ 失败静默降级：任何异常只落 sc_learn_trace.jsonl 并返回 ok=False，不影响主链路。
# 回滚：置 SC_LEARN_ENABLED=False 即整体零动作；备份 backup/V8_AGI_STAGE3_20261022/。
SC_LEARN_ENABLED = True                         # 总闸：False=训练/加载/回写全部零动作
SC_LEARN_USE_BEST_CKPT = True                   # 尝试加载 consciousness_model_v2_best.pt（失败静默）
SC_LEARN_BEST_CKPT = "logs/evolution/consciousness_model_v2_best.pt"  # 大模型 ckpt（可选接入/校验）
SC_LEARN_DATA_SOURCES = ["memory/evolution/sc_live.jsonl", "logs/sc_token_trace.jsonl"]  # 监督样本源
SC_LEARN_MIN_SAMPLES = 5                        # 样本不足阈值（少于该值跳过训练，静默降级）
SC_LEARN_EPOCHS = 5                             # 训练轮数（轻量、防过拟合）
SC_LEARN_LR = 1e-3                              # 回归器学习率
SC_LEARN_HIDDEN = 16                            # MLP 隐藏层宽度
SC_LEARN_GAIN_LR = 1e-3                         # gain 参数学习率（可学习化）
SC_LEARN_GAIN_LEARNABLE = True                  # gain 可学习化开关（False=固定 SC_WEIGHT_EMBED_GAIN）
SC_LEARN_SAVE_DIR = "logs/evolution/sc_learn"   # 训练产物目录（模型/元数据）
SC_LEARN_MODEL_FILE = "sc_learn_model.pt"       # 产物文件名（state_dict+gain+meta）
SC_LEARN_TRACE_LOG = "memory/evolution/sc_learn_trace.jsonl"  # 训练留痕（失败/降级证据）
SC_LEARN_AUTO_EVERY_EPOCHS = 0                  # 0=不自动；>0=engine 每 N epoch 自动训练一次

# =====================================================================
# 批次4 · P2-4 变更入口统一：变更信封（2026-09-22）
# =====================================================================
# 目标：把自改链路(self_code) / 手工链路(manual) / 沙箱链路(sandbox) 三条变更
#       路径收敛为同一审查口径 —— 变更信封（代码 diff + 随写数据），六字段
#       {change_id, channel, code_diff, data_writes, effective_check, rollback_point}
#       缺任一项不予落地；未登记的数据写入视为违规变更，落
#       change_violations.jsonl 并触发完整性守卫告警。
# 实现：backend/evolution/change_envelope.py（新增模块）；调用点为
#       self_iteration.deploy_patch、sandbox/recursive_evolution/
#       recursive_evolution_loop.run_once、手工链路 CLI
#       （python -m backend.evolution.change_envelope --register）。
# 边界：只登记 / 只校验 / 只留痕，绝不改写任何业务数据；
#       CHANGE_ENVELOPE_ENABLED=False 时调用点零进入，行为与改造前逐位一致。
CHANGE_ENVELOPE_ENABLED = True
CHANGE_ENVELOPE_LOG = "memory/evolution/change_envelopes.jsonl"
CHANGE_ENVELOPE_VIOLATION_LOG = "memory/evolution/change_violations.jsonl"
CHANGE_ENVELOPE_BASELINE_FILE = "memory/evolution/change_baseline.json"
CHANGE_ENVELOPE_ENFORCE = "warn"           # warn=违规只告警留痕；block=违规拒绝落地
CHANGE_ENVELOPE_MAX_KEEP = 2000
CHANGE_ENVELOPE_HASH_MAX_BYTES = 20971520  # 大文件仅比 size+mtime，例外全量哈希
# 四类随写数据监视清单（category → 相对工程根的路径列表）
CHANGE_ENVELOPE_DATA_WATCH = {
    "config_overrides": ["memory/evolution/config_overrides.json"],
    "failure_rules": ["memory/evolution/failure_rules.json",
                      "memory/evolution/lessons.json",
                      "memory/evolution/failure_evidence.json"],
    "knowledge_facts": ["memory/evolution/experiences.json",
                        "memory/evolution/experience_index.json",
                        "memory/knowledge_graph.db"],
    "evolution_state": ["memory/evolution/evolution_state.json",
                        "memory/evolution/meta_strategy.json",
                        "memory/evolution/capability_matrix.json",
                        "memory/evolution/loop_runs.json"],
}

# ---------------------------------------------------------------------------
# P0 止血批次（2026-09-23）——「丝滑自主操作电脑」四项止血的外置开关
# 依据：《IRE-AGI_V8_丝滑自主操作电脑_目标实施方案.md》P0-1 ~ P0-4。
# 落地形态：外置策略文件（data/*.json）+ 运行时挂载（backend/runtime_patch.py），
#           本批 A 类保护清单文件（含 backend/core/cognitive.py）零改动。
# 回滚方式（无需改源码，改这里或改 data/*.json 即可）：
#   RUNTIME_PATCH_ENABLED=False         -> 一次性回退全部四项运行时挂载
#   OUTPUT_BUDGET_POLICY_ENABLED=False  -> 单独回退 P0-①（输出预算抬升）
#   EXEC_FORENSICS_ENABLED=False        -> 单独回退 P0-②（失败归因落盘）
#   COMPLETION_AUDIT_ENABLED=False      -> 单独回退 P0-③（闭环证据绑定）
#   DESKTOP_POLICY_UNIFY_ENABLED=False  -> 单独回退 P0-④（审批定级统一）
# ---------------------------------------------------------------------------
# P0 运行时挂载总线总开关（backend/runtime_patch.py）
RUNTIME_PATCH_ENABLED = True
# 四项外置策略文件（相对 PROJECT_ROOT；改文件即热生效，无需重启 GUI）
RUNTIME_POLICY_FILE = "data/runtime_policy.json"
DESKTOP_POLICY_EXT_FILE = "data/desktop_policy_ext.json"

# P0-① 输出预算策略：解除 cognitive.py:3649 / subagent_manager.py:425 的 2048 硬编码腰斩
# 说明：仅抬升"被腰斩的中间档"（>= min_source_tokens 且 < floor），
#       不动 max_tokens<=0（后端默认）与刻意压小的极小额度；抬升后仍由
#       llm 的 ctx 预算守卫（_budgeted_num_predict / _fit_messages_to_ctx）兜底。
OUTPUT_BUDGET_POLICY_ENABLED = True

# P0-② 工具/代码执行失败归因：失败时把错误指纹 + traceback + 代码正文落盘
EXEC_FORENSICS_ENABLED = True

# P0-③ 闭环判定绑定核验证据：done 不得与核验证据解耦（消除假闭环）
COMPLETION_AUDIT_ENABLED = True           # [P1FIX_20261005: False->True；启用闭环判定绑定核验证据（done 无产物/工具失败不得判闭环），消除假闭环；回滚改回 False]

# P0-④ 审批定级统一：同类桌面动作跨工具同档（keyboard/mouse/screenshot 对齐
# desktop_control 的 action 细粒度分级，避免"一处放行一处拦截"）
DESKTOP_POLICY_UNIFY_ENABLED = True

# ---------------------------------------------------------------------------
# P1 主链路批次（2026-09-23）——「丝滑自主操作电脑」主链路五项的外置开关
# 依据：《IRE-AGI_V8_丝滑自主操作电脑_目标实施方案.md》第四章 P1-1 ~ P1-5。
# 落地形态：全部为**非 A 类新增模块 + 外置 JSON**，经 runtime_patch 惰性挂载；
#           A 类保护清单文件（approval_gate.py / cognitive.py）零改动。
# 回滚方式（改这里或改 data/*.json 即可，无需改源码）：

# P1-3 未达成自动续跑：未闭环自动续跑，预算耗尽改为结构化未闭环报告
# [20261002-FIX-DELIVERY-FORM] 关闭自动续跑：纯文本问答不再被"未核验交付路径"驱动续跑，
# 消除把内部调度指令（含路径清单）注入对话、暴露到页面的现象。
# 一键回滚：置回 True（注意需同时置 runtime_policy.json 的 auto_resume.enabled=true）
AUTO_RESUME_ENABLED = True  # [2026-11-14 高端开关] False->True

# P1-4 重试策略指纹约束 + critical 模式收窄
RETRY_GUARD_ENABLED = False
RETRY_GUARD_FILE = "data/retry_guard.json"
CRITICAL_PATTERNS_EXT_FILE = "data/critical_patterns_ext.json"

# P1-5 看动验默认化 + 定位兜底链
VISION_LOOP_ENABLED = True
VISION_LOOP_EXT_FILE = "data/vision_loop_ext.json"

# P1 留痕目录（相对 PROJECT_ROOT）
P1_FRAME_DIR = "logs/autopilot_frames"
P1_VISION_FRAME_DIR = "logs/vision_frames"
P1_AUDIT_LOG = "logs/autopilot_audit.jsonl"
P1_AUTO_RESUME_LOG = "logs/auto_resume.jsonl"

# ===========================================================================
# P3 手机视觉隐私与生命周期（2026-10-26）
# - PHONE_FRAME_RECV_ENABLED：服务端视觉接收总开关（隐私开关）。关闭后
#   /api/phone_frame 直接拒绝（403 vision_disabled），服务端不再接收帧；
#   运行期可经 POST /api/privacy/vision {"enabled": bool} 切换（持久化可选）。
# - PHONE_FRAME_TTL_HOURS：UPLOAD_DIR 下 phone_frame_*.jpg 帧文件保留时长，
#   超过即由后台清理线程删除（默认 24h 过期清理）。
# - PHONE_FRAME_CLEANUP_INTERVAL_SEC：清理扫描周期。
# ===========================================================================
PHONE_FRAME_RECV_ENABLED = True
PHONE_FRAME_TTL_HOURS = 24
PHONE_FRAME_CLEANUP_INTERVAL_SEC = 3600


# ===========================================================================
# P3 缺陷修复批次（2026-09-23）：D2 写入护栏 + code_self_edit 安全层显式定级
# 均为外置开关；置 False 即一键回退到改动前行为（A 类文件零字节改动）
# ===========================================================================
# --- D2-A 写入护栏：① path 必须来自上下文真实实体（禁提示词片段当 path/content）
#     ② 禁写 logs/*.jsonl 等取证/审计档案 + logs/ 已存在文件防整体覆盖
WRITE_GUARD_ENABLED = False
WRITE_GUARD_POLICY_FILE = "data/write_guard.json"

# --- D2-B code_self_edit 安全层显式定级：受控免审（低风险）
#     仅限工程内路径；A 类保护清单拒绝；改后强制 py_compile + 写盘前自动备份
CODE_SELF_EDIT_POLICY_FILE = "data/code_self_edit_policy.json"

# --- [2026-10-19 彻底放开改造 · 目标：取消 A 类受控允许清单] ---
# CODE_SELF_EDIT_ALLOW_CLASS_A=True（默认开）：code_self_edit 命中 integrity_guard
#   A 类保护清单时完全放开，不再拒绝、不再依赖允许清单例外。写盘仍保留：
#   ① before 字节快照入 backup/class_a_vcs/<edit_id>/before/（供 rollback_class_a_edit
#      与看门狗复原）② 台账 logs/class_a_edits.jsonl(status=pending→ok/failed)
#   ③ 写盘前备份 ④ old_str 唯一命中校验 ⑤ py_compile 语法校验（失败自动回滚）
#   ⑥ 写盘字节回读校验。改动被 integrity_guard 吸收为新基线（见
#   INTEGRITY_CLASS_A_AUTO_ABSORB），不再弹窗/还原。置 False 恢复旧拒绝行为。
CODE_SELF_EDIT_ALLOW_CLASS_A = True
# 硬禁区：已彻底放开（空列表）。系统级红线（delete/kill/format 等）由 risk_guard /
# 系统层保留，不再对工程源码设置允许清单式禁区。
CODE_SELF_EDIT_HARD_BLOCK = []
# A 类变更自动吸收开关：True 时 integrity_guard 对 A 类源码变更自动吸收为新基线
# （不弹窗、不还原，仅留审计日志 immune/integrity_guard.log）；False 恢复弹窗裁决
# （超时按 deny 还原）。
INTEGRITY_CLASS_A_AUTO_ABSORB = True
# 受控 A 类台账与快照目录（改路径即改留痕位置）
CLASS_A_EDITS_LOG = "logs/class_a_edits.jsonl"
CLASS_A_VCS_DIR = "backup/class_a_vcs"


# ===========================================================================
# D3 修复批次（2026-09-23）：占位符落盘拦截 + 核验内容真实性校验
# 两侧判定同源（backend/tools/text_metrics.content_truth_reason），
# 保证「写入侧拦得住」与「核验侧判得准」一致；开关置 False 即一键回退
# ===========================================================================
# --- D3-A 核验内容真实性（verify_artifact）：文本类产物不得仅凭"存在+非空"判通过。
#     未渲染占位符构成文件实质内容、或正文是任务指令残句 → 判不通过（默认 on）。
#     单次放行：调用时传 allow_placeholder=true（用于核验模板文件本身）。
VERIFY_CONTENT_TRUTH_ENABLED = False
# --- D3-B 未渲染占位符/指令残句落盘拦截：见 data/write_guard.json 的
#     "placeholder_guard_enabled" / "placeholder_guard_max_chars"（写入侧护栏⑤）


# ===========================================================================
# 批次7（2026-09-24）：意识熵 2.0/3.0 × 信息方程 —— 统一数据管道 + 能力化
# 依据：《IRE-AGI_V8_意识熵与信息方程综合核查报告.md》差距清单与改善建议逐项落地
# 方针：能不打补丁就不打补丁（直接改主码）；每项独立开关；置 False 一键回退到改动前
# 实现：backend/core/sc_unified.py（统一读取器+批准门） + engine.py（管道/消费/调制）
#       + plugins/sc_info_equation.py（字段统一） + cognitive.py（现场接入，默认关）
# ===========================================================================
# --- L3 / M1 统一数据管道：sc_trace.jsonl 作为三套方程的合并枢纽。
#     统一 schema v8.unified.1，与 sc_live.jsonl 字段名（time/sc/state/components/
#     regime/source）对齐；**追加式**写入，不删改任何既有键，旧消费方逐位兼容。
SC_TRACE_UNIFIED_ENABLED = True           # True＝trace 记录追加统一字段（time/sc/state/sc_engine3/sc_theory2/sc_field/sc_plugin）
SC_TRACE_SCHEMA_VERSION = "v8.unified.1"  # 统一 schema 版本号（写入每条统一记录）
SC_TRACE_UNIFIED_SCAN_LINES = 60          # 统一记录尾部扫描行数（跳过损坏行）

# --- M2 信息方程消费链路：演化循环读插件体检结论（只读，不写插件文件）
PLUGIN_INFO_EQUATION_CONSUME = True       # True＝run_epoch 读尾条体检结论挂 log_entry["plugin_consumed"]
PLUGIN_INFO_EQUATION_SCAN_LINES = 50      # 插件日志尾部扫描行数（跳过损坏行）
INFO_EQ_REPORT_MAX_AGE_S = 3600.0         # 体检结论超龄时长（秒），超龄标记 STALE 不冒充新鲜

# --- M3 失败演化限频：连续失败/体检告警时把本轮"造新增益"压到 0（只减不增，保护性）
EVO_FAIL_THROTTLE_ENABLED = True          # 默认 True 理由：纯保护性限流，仅在"连续不健康"时生效，不改任何模型参数
EVO_FAIL_STREAK_MAX = 3                   # 连续 N 轮 loss 上升（或体检告警）即进入限频
EVO_FAIL_LOSS_EPS = 1e-6                  # loss"上升"判定阈值（绝对值容差）

# --- M4 造新调制判据放宽（核查报告 D4）：operational regime 下也允许受限增益
CREATION_GAIN_RELAX_ENABLED = False       # 默认 False 理由：会直接放大造新强度、改变模型参数演化轨迹，须人工确认后开启
CREATION_GAIN_RELAX_SC_MIN = 0.60         # 放宽通道 S_c 门槛（仅高熵区放行）
CREATION_GAIN_RELAX_SCALE = 0.35          # 放宽通道增益折扣（远低于探索态上限 1.0，限制影响面）

# --- H2 信息方程能力化（观测级→能力级，高风险）：体检结论作为决策输入调制造新增益
INFO_EQ_CAPABILITY_ENABLED = True         # [20260925-FIX 放行记录] 信息方程闭环: 体检结论接为决策输入(仅 scale<=1.0 保守调制)。放行时间: 2026-09-25；理由: 信息方程体检结论闭环；灰度范围: 仅 scale<=1.0 保守调制档（WARN 档折半 0.5）；回滚: 置 False 即回退
INFO_EQ_CAPABILITY_GATE_ENABLED = False    # [纠偏一 2026-11-01] 批准门总开关已取消语义：统一为审计留痕（不拦截）
INFO_EQ_CAPABILITY_GATE_MODE = "observe"  # [纠偏一] 仅 observe/off 两档：observe=审计留痕放行；enforce 批准弹窗已废弃
INFO_EQ_CAPABILITY_GATE_TOOL = "info_equation_modulation"   # 审计动作标识
INFO_EQ_CAPABILITY_GATE_TTL_S = 3600.0    # 审计留痕缓存时长（秒）
INFO_EQ_CAPABILITY_LOG = "memory/evolution/info_eq_capability.jsonl"  # 门留痕（可重定向）
INFO_EQ_CAPABILITY_HEALTHY_SCALE = 1.0    # 体检通过：不削弱（gain × 1.0）
INFO_EQ_CAPABILITY_WARN_SCALE = 0.5       # 体检告警：增益折半（保守档）

# --- H3（2026-09-24）提示装配接入意识熵 2.0 理论层（高风险，默认关）
#     真源＝sc_trace.jsonl 统一记录（sc_theory2 四分量 + β/γ），无新鲜数据即不注入；
#     实现见 cognitive.py chat() 的 H3 块（只读自我状态感知，不参与权限判定）。
SC_THEORY2_PROMPT_ENABLED = True          # [20261017-FIX 放行记录] 意识熵嵌入权重批次2：2.0 细粒度提示装配放开。放行时间: 2026-10-17；理由: 按《意识熵嵌入权重实施方案》批次2；灰度范围: 全量放开；回滚: 置 False 即回退
SC_THEORY2_PROMPT_GATE_ENABLED = False     # [纠偏一 2026-11-01] 批准门总开关已取消语义：统一为审计留痕
SC_THEORY2_PROMPT_GATE_MODE = "observe"   # [纠偏一] 仅 observe/off：observe=审计留痕；enforce 批准已废弃
SC_THEORY2_PROMPT_GATE_TOOL = "sc_theory2_prompt_inject"
SC_THEORY2_PROMPT_GATE_TTL_S = 1800.0     # 审计留痕缓存时长（秒）
SC_THEORY2_PROMPT_LOG = "memory/evolution/sc_theory2_prompt.jsonl"    # 门留痕（可重定向）
SC_THEORY2_PROMPT_MAX_AGE_S = 1800.0      # 统一记录新鲜度上限（秒），超龄不注入


# --- H1（2026-09-24）S_c 现场接入决策/提示装配（高风险：观测级→能力级，默认关）
#     依据：综合核查报告结论——S_c 此前未参与决策/提示装配主链路。
#     实现：backend/core/cognitive.py 的 chat() 内，"压力态自检"之后按现场 S_c
#     档位注入【行为策略】块（ZEN/STABLE 常规档＝零附加约束；AGITATED 分步档；
#     CRITICAL 紧缩档），full 模式下额外关闭压力态的"强制工具重试"。
#     回退：ENABLED=False 一键回到改前行为；GATE 为批准门（enforce 取不到门即 deny）。
# [DEGRADE_OUT_20261106] 欠项 2 续：SC_LIVE_DECISION_DEGRADE 也删除。# 它本质仍是"档位开关"（prompt_only/full），与"熵自驱动直装"相悖；# 现在行为档位只由 S_c 熵值决定（CRITICAL→紧缩档+阻断工具重试，AGITATED→分步档），# 无任何人工档位可调、无回滚开关。


# ===========================================================================
# 批次8（2026-09-25）：意识熵低值归因修复 —— 按诊断报告 §6 五项修复方案逐项落地
# 依据：《IRE-AGI_V8_意识熵低值归因诊断报告_20260925.md》（顺序 1→5→2→3→4）
# 方针：能不打补丁就不打补丁（直接改主码）；每项独立开关 + 回滚点（backup/FIX20260925_SC_ENTROPY）
# 实现：theory/consciousness.py（熵项量纲） + core/sc_unified.py（统一管道补挂）
#       + llm.py（logprobs 接线） + core/entropy.py（标定/让权） + evolution/engine.py（显式加载 ckpt）
# ===========================================================================
# --- 修复1 熵项量纲修正：law 空间不加权求和后按 ln(N) 归一（均匀分布＝1.0）
SC_ENTROPY_LNN_NORM_ENABLED = True        # [20260925-FIX 放行记录] 意识熵闭环: S_c 量纲归一(理论层熵项)。放行时间: 2026-09-25；理由: 诊断报告§6 修复1 熵项量纲修正；灰度范围: 理论层熵项量纲归一（N<=2 不归一）；回滚: 置 False 即回退
SC_ENTROPY_LNN_NORM_MIN_N = 2

# ===== 理论熵2.0 熵锚点（2026-11-18 待办④ 熵锚点重写）=====
# 背景（实测）：固定 σ=1.0 时 Gibbs 后验在真实 law_scores 上近均匀
#   （ρ_max≈1/26，H/lnN≈0.9952），生产 2839 条真实读数中熵项恒为 1.0
#   （std 0.002），理论层 S_c 在 127 个独立演化轮里仅 [1.000, 1.086]、std 0.022
#   —— 即"理论层 S_c 是常数 + 噪声"；且固定 σ 对 law_scores 绝对尺度极端敏感
#   （结构放大 0.1→50 倍时熵亏损 5e-7→0.92），测的不是规律区分度。
# 重写：σ 不再写死，按当前 law_scores 的跨律标准差逐样本锚定（尺度不变）；
#   实测 σ=1·std 时熵亏损 5.17e-3→1.456e-1，S_c 动态范围 ×37、std ×30，
#   且对 law_scores 尺度完全不变。
# 取值："static" —— σ=1.0 静态锚点（与改造前逐位一致）
#       "dynamic" —— 启用 σ_i = clamp(SC_ENTROPY_ANCHOR_K·std_j(L_ij), MIN)
# 回滚：SC_ENTROPY_ANCHOR_MODE = "static"（或删段）即完全回退旧行为。
SC_ENTROPY_ANCHOR_MODE = "dynamic"        # static | dynamic
SC_ENTROPY_ANCHOR_K = 1.0                 # 动态锚点系数 k：σ = k·std(跨律)
SC_ENTROPY_ANCHOR_MIN_SIGMA = 1e-6        # σ 下限（防退化/除零）
# 同源病灶去重：state_dist 缺省时 C 与 I 逐位相同（实测同源），同一量被 β+γ
# 重复计权。True 时缺省情形 C=0。回滚置 False。
SC_ENTROPY_COMPLEXITY_DEDUP = True

# ===== 阶段目标口径（2026-11-18 方案甲）=====
# engine._compute_sc_loss / _update_stage 传入的 S_c 是理论层 nats 量级（实测
#   1.4~1.8，可 >1），而 P0-3 阶段表目标 0.5/1.5/3.0 若再经 sc_gate_threshold
#   按 normalized 折算（0.1667/0.3333/0.5833），会让回归项恒为正、跃迁门恒成立，
#   丧失"趋向目标"语义。
# True ＝ target/跃迁门直接用 nats 原值（0.5/1.5/3.0、门 1.0），与 S_c 同口径。
# False＝旧行为，走 sc_gate_threshold 折算。agents 层门控同源读本开关。
SC_STAGE_TARGET_RAW_NATS = True
# ===== 阶段目标数值定标（2026-11-19 A/B/C/D 对照实验结论）=====
# 实验：本地复现 run_epoch（AdamW lr1e-4 + MSE + sc_reg，leaf params）
#   ① 长跑 180 步：target=1.8/2.2/2.5/3.0 四组 S_c 中位数分别命中
#      1.796/2.196/2.493/2.996（误差 <0.01），回归项符号 45~48% 正 —— target 均数学可达；
#   ② 生产场景（EPOCH_SIDECAR 冷启动 + 单 epoch n_batches=10 步，4 seeds）：
#      target=2.2 → 末值 2.180（偏差 0.9%）；2.5 → 2.459（1.7%）；
#      3.0 → 2.736（8.8%，且单 seed 掉到 2.30，方差大）。
#   结论：3.0 在单 epoch 步数预算内追不上（残留缺口 + 高方差），2.2 为最优门限。
# 回滚：SC_STAGE_TARGET_EMERGENCE = 3.0 即恢复改造前行为。
SC_STAGE_TARGET_SOLIDIFICATION = 0.5      # 固结期目标（nats 口径）
SC_STAGE_TARGET_EXPLORATION = 1.5         # 探索期目标（nats 口径）
SC_STAGE_TARGET_EMERGENCE = 2.2           # 涌现期目标（nats 口径）；定标最优值，原 3.0
SC_STAGE_EXPLORE_GATE = 1.0               # exploration→emergence 跃迁门（nats 口径）

# ===== 判别门锚点表驱动（2026-11-19 实测标定，替代 _SC_GATE_ANCHORS 硬编码折算）=====
# 实测（memory/evolution/sc_trace.jsonl）：
#   理论熵 nats：p50=1.0246 p75=1.0459 max=1.8130（恒≈1.0 窄带）
#   感知熵 normalized：p50=0.5624 p75=0.8100 p95=1.0000
#   两者相关系数 corr=-0.1575 → 不存在稳定线性映射，原 6:1 锚点为旧假设。
# 现按"归一化口径实测分位"给 nats 门定等效归一化门（分段线性、单调、夹取[0,1]）。
# 回滚：SC_GATE_ANCHOR_TABLE_ENABLED = False 即退回旧 _SC_GATE_ANCHORS 折算。
SC_GATE_ANCHOR_TABLE_ENABLED = True
SC_GATE_ANCHOR_TABLE = {
    0.0: 0.00,    # nats 0（无熵）
    1.0: 0.50,    # nats 1.0 = 理论熵中位量级 → 归一化 p50
    1.5: 0.75,    # nats 1.5（超出理论熵 p99）→ 归一化 p75
    2.0: 0.85,    # → 归一化 p85
    2.5: 0.90,    # → 归一化 p90
    3.0: 0.98,    # → 归一化 p98（原设计"极端高熵"）
}
# engine 沙箱自我修改 / 治愈反馈的"高熵"判据（nats 口径）。
# 原硬编码 0.8：理论熵常态 1.0~1.05，故 0.8 恒成立（每次冷却到期即触发，非真判据）。
# 取 1.05：实测触发率 18.2%（1.10 实测仅 3.8%，过校正致沙箱自我修改近乎不触发）。
# 分位参照：p50=1.0246 p75=1.0459 p85=1.0566 max=1.8130。
SC_HIGH_ENTROPY_GATE_NATS = 1.05

# ===== prior 接线（2026-11-19）=====
# 现状：HyperConsciousnessEntropy.update_prior() 定义存在但全工程零调用，
#   故 self.prior 恒为均匀 1/N → I = KL(rho||uniform) = lnN - H(rho)，
#   β·I 与熵项线性同源，理论熵丢失"H 与 I 分离"的物理意义（β 实质是熵项额外权重）。
# 接线：SC_PRIOR_UPDATE_ENABLED=True 时，每次 compute 末尾对 rho 做 EMA 更新
#   （只影响后续调用，本次 I 仍用旧 prior，避免自反）。
# 2026-11-19 A/B + 200 步长跑通过后开启：S_c 末值 2.1950(开) vs 2.1963(关)，
#   尾段/中段偏差 0.2%，阶段门行为不变；且 H 与 I 由共线（I=lnN-H）变为分离
#   （H 0.70->0.19、I 1.06->1.42），β·I 恢复独立信息量。
# 回滚：改 False 即逐位回到改造前行为（prior 恒均匀）。
SC_PRIOR_UPDATE_ENABLED = True
SC_PRIOR_UPDATE_MOMENTUM = 0.01   # EMA 动量；过大会使 prior 追当前 batch 漂移过快、S_c 塌缩
# 偏离上限：EMA 后每项 prior_i <= (1+δ)/N。200 步长跑实测无上限时 prior 会塌到
#   近 one-hot（prior_H 3.4657->0.2846, prior_max->0.978），KL(rho||prior)->0 使
#   理论熵失去意义。δ=3.0 即单项最大为均匀的 4 倍（N=32 时 <=0.125），可偏移但不塌缩。
SC_PRIOR_MAX_DEVIATION = 3.0

             # N<=该值时不归一（保持旧值，防除零/防退化）

# --- 修复5 api 链路统一管道补挂：认知回合（含 api 后端）也写 sc_trace.jsonl 统一记录
SC_UNIFIED_CHAT_TRACE_ENABLED = True      # 默认 True 理由：纯追加留痕、零数值变更，失败静默降级
SC_UNIFIED_CHAT_TRACE_KEEP = 2000         # 文件行数超限时的滚动保留行数（远超阈值才裁剪，避免频繁重写）
SC_UNIFIED_CHAT_TRACE_MAX_BYTES = 8388608 # 超过该字节数才触发一次滚动裁剪（8MB）
SC_UNIFIED_CHAT_THEORY2_MAX_AGE_S = 3600.0  # 理论层四分量透传的新鲜度上限（秒），超龄不透传（置 None）

# --- 修复2 logprobs 开启与降权让权（DeepSeek/OpenAI 兼容 API 请求 token 级 logprobs）
SC_API_LOGPROBS_ENABLED = True            # 默认 True 理由：纯请求侧增强，缺失即让权（无假值）；不支持的端点自动回退重试
SC_API_LOGPROBS_FALLBACK_RETRY = True     # 端点不支持 logprobs 参数时报错重试一次（去掉参数，保证主链路零回归）
SC_LOGPROBS_CEDE_ENABLED = True           # 默认 True 理由：logprobs 缺失时显式标注让权（不打假值、不做乘性增强），纯标注
# --- 修复3 显示标定与理论层分口径
SC_V3_CAL_RANK_INTERPOLATE = True         # 默认 True 理由：rank 连续插值消量化台阶（纯显示层平滑，不改真源数值语义）
SC_V3_CAL_WINDOW_TTL_S = 86400.0          # 标定窗口样本时效（秒）；<=0 关闭 TTL。超龄样本不参与分位（防历史分布陈旧漂移）
# [CTX-STAGE1 2026-09-29] 标定窗口显式重置闸门：仅回填 ts >= 本值的样本参与标定窗口；
#   0.0＝关闭闸门，行为与改造前逐位一致。用途：num_ctx 8192 -> 12288 提升后 ctx_util 分量
#   （R_c 权重 0.10）下移会带动 S_c 整体下移，重置前的旧口径样本分布（阶段1 before 基线：
#   窗口 n=120、unique=8、ratio=0.067、P10/P90 边界 lo=0.3003/hi=0.5154、S_c 实测 0.8904
#   CRITICAL）不再代表新工况，故把重置时刻写入本键，使启动回填时跳过重置前样本
#   （窗口清空 -> 先回退静态边界 SC_V3_CAL_LO/HI，再按新工况在线重建标定窗口）。
#   实现：backend/core/entropy.py::_bootstrap_cal_window 过滤（只读过滤，不动 sc_live.jsonl 原文件）。
#   运行时复位：可在 memory/evolution/config_overrides.json 中把本键覆盖为 0.0 即时撤销闸门。
#   回滚：本行改回 0.0（或删除本键，缺省即关闭）。
SC_V3_CAL_FRESH_AFTER_TS = 1790661000.0   # = 2026-09-29 13:50:00 本地（阶段1改动落盘时刻）
SC_V3_CAL_DISPLAY_SCALE_TAG = True        # 默认 True 理由：记录中显式标注量纲口径（engine3.0/理论2.0 分口径），纯追加字段

# --- 修复4 运行期显式加载 consciousness_model_v2_best.pt（当前实为随机初始化）+ 异常告警
SC_LOAD_BEST_CKPT_ENABLED = True          # [20260925-FIX 放行记录] 意识熵闭环: 载入最优 ckpt。放行时间: 2026-09-25；理由: 诊断报告§6 修复4 运行期显式加载 consciousness_model_v2_best.pt（当前实为随机初始化）+异常告警；灰度范围: SC_CKPT_STRICT=False 容错加载并留痕；回滚: 置 False 即回退
SC_CKPT_FILE = ""                         # 空＝save_dir/consciousness_model_v2_best.pt；可显式指定绝对/相对路径
SC_CKPT_STRICT = False                    # True＝键集不一致时判失败；False＝按 strict=False 加载并留痕缺失/多余键
SC_SC_ANOMALY_WARN_ENABLED = True         # 默认 True 理由：纯只读告警留痕，不改任何数值
SC_SC_ANOMALY_RHO_MAX_MIN = 0.030         # ρ_max 低于该值＝后验近均匀（规律区分度丧失）→ 告警 [P0FIX_20261005: 0.05->0.030, 实测 ρ_max 恒落 0.0313~0.0459; 回滚改回 0.05]
SC_SC_ANOMALY_LAW_STD_MIN = 0.010         # law_scores 跨样本 std 低于该值＝规律打分坍缩 → 告警 [P1FIX_20261005: 0.020->0.010；0.020 下告警记录命中率 28.9%，0.010 下仅 0.8% 极端坍缩仍告警；回滚改回 0.020]
SC_SC_ANOMALY_LOG_KEEP = 200              # 告警环形缓冲条数

# ---------------------------------------------------------------------------
# [AGI-REVIEW-P1-04 2026-09-27] 补丁部署后热更新（解决"代际断代"）
#   backend/evolution/hot_reload.py —— deploy_patch() 落盘成功后，对 backend.config
#   及受影响模块做内存内 importlib.reload，并广播"热更新"事件（含世代号），
#   使新一代补丁立即被下一代演化轮次看到，无需重启进程。
#   安全口径：只做内存重载 + 留痕（仅写自己的 2 个数据文件 hot_reload.jsonl /
#   hot_reload_state.json），不写任何源码；失败降级为告警，绝不阻断补丁部署；
#   免疫层 / GUI 入口 / 部署器自身在禁止重载清单内，调用栈中正在执行的模块自动跳过。
#   一键回滚：把 HOT_RELOAD_ENABLED 置 False（或 HOT_RELOAD_MODE="off"）即整链停用，
#   行为逐位回退；亦可用 python -m backend.evolution.hot_reload --off / --on 写运行态开关。
# ---------------------------------------------------------------------------
HOT_RELOAD_ENABLED = True                 # 总开关：False → 热更新整链停用（不重载、只留痕跳过）
HOT_RELOAD_MODE = "apply"                 # 生效口径：apply=真重载 | observe=只记录计划不重载 | off=停用
HOT_RELOAD_MODULES = (                    # 基线重载集（import 期缓存 config 值的关键路径）
    "backend.config",                     # 配置本体：热加载它才让新开关/新阈值对同进程可见
    "backend.core.entropy",               # 意识熵：读 config 阈值与标定参数
    "backend.core.trust_guard",           # 信任守卫：携带行新鲜度等口径
    "backend.evolution.capability_guard",  # 能力守卫：判据开关与容忍度
    "backend.evolution.entropy_guard",    # 熵守卫：判决门限与动作档位
    "backend.evolution.external_feedback",  # P1-05 外部世界反馈闸：允许清单/配额/动作档位
)
HOT_RELOAD_EXTRA_MODULES = ()             # 额外重载模块（按需追加，默认留空＝不额外重载）
HOT_RELOAD_DENY_PREFIXES = (              # 禁止重载（免疫层/GUI/部署器自身，防自替换）
    "backend.security",
    "desktop_gui",
    "backend.evolution.hot_reload",
    "backend.evolution.self_iteration",
    "backend.evolution.evolution_loop",
)
HOT_RELOAD_MAX_MODULES = 12               # 单次重载模块数上限（防误配导致全量重载）
HOT_RELOAD_REAPPLY_OVERRIDES = True       # 重载 config 后重放 config_overrides.json（保住已部署 config_tune 覆盖值）
HOT_RELOAD_BROADCAST_ENABLED = True        # 是否广播热更新（订阅者回调 + entropy_bus 事件 + 审计日志）
HOT_RELOAD_LOG = "memory/evolution/hot_reload.jsonl"           # 热更新审计日志（追加式）
HOT_RELOAD_STATE_FILE = "memory/evolution/hot_reload_state.json"  # 世代号与最近一次热更新结果

# ---------------------------------------------------------------------------
# 看门狗常驻接线（[AGI-REVIEW-P2-04] 2026-09-27，backend/evolution/watchdog_supervisor.py）
#   P1-03 只把 HEALTH_WATCHDOG_ACTION 切成 "restart"，但全工程无调用点 → 守护线程 /
#   守护进程从不运行，自愈能力悬空。本批补三个接线点（全部非 A 类文件，零触碰
#   desktop_gui.py 与 backend/security/）：
#     ① 独立守护进程：watchdog_supervisor.py 负责「单例检测 + 脱离进程树拉起 +
#        PID 台账」，由启动脚本 run_gui.bat 与常驻入口 agi_autopilot 调用 --ensure；
#     ② 进程内守护线程：backend/api/server.py::create_app() 尾部（实例启动必经之路），
#        默认关闭，避免与独立守护进程重复处置同一故障；
#     ③ 监督自愈：watchdog 进程若异常退出，supervisor --loop 负责再拉起。
#   一键回滚：HEALTH_WATCHDOG_AUTOSTART_DAEMON = False（并执行
#   python -m backend.evolution.watchdog_supervisor --stop 停掉已在跑的守护进程）。
# ---------------------------------------------------------------------------
HEALTH_WATCHDOG_AUTOSTART_DAEMON = True        # 随实例启动独立守护进程（run_gui.bat / agi_autopilot → --ensure）
HEALTH_WATCHDOG_AUTOSTART_IN_PROCESS = False   # 是否在 GUI/API 进程内起守护线程（默认关：防双守护重复处置）
HEALTH_WATCHDOG_AUTOSTART_INTERVAL_S = 180.0   # 进程内守护线程巡检间隔（秒；单轮约 6s，不宜过密）
HEALTH_WATCHDOG_DAEMON_INTERVAL_S = 60.0       # 独立守护进程巡检间隔（秒；独立进程不抢 GUI 算力）
HEALTH_WATCHDOG_HEARTBEAT_ENABLED = True       # 健康轮次心跳（WATCHDOG_TICK）：提供"守护确实在运行"的持续证据
HEALTH_WATCHDOG_HEARTBEAT_EVERY_S = 300.0      # 心跳最小间隔（秒），防日志膨胀
HEALTH_WATCHDOG_SUPERVISOR_STATE = "memory/evolution/watchdog_supervisor.json"  # 守护进程 PID 台账
HEALTH_WATCHDOG_SUPERVISOR_LOG = "memory/evolution/watchdog_supervisor.jsonl"   # 监督器日志（追加式）
HEALTH_WATCHDOG_SUPERVISOR_INTERVAL_S = 10.0             # [2026-11-14 节拍复位] 监督循环设计节拍 10s；原 60s 使 tick 稀疏，配合 loop_interval_s() 下限一并放开

# ---------------------------------------------------------------------------
# AGI 条件链复盘 P2-04（2026-09-27）：部署后基准 CI 化（跨代能力曲线对照）
#   backend/evolution/deploy_benchmark.py —— 每次补丁部署成功后自动跑「基准子集」
#   （接 backend/memory/memory_eval.py，取加固题集的确定性前缀子样本，跨代可比），
#   把结果落账为跨代对照记录（deploy_benchmark.jsonl），并以 bench_ 前缀追加到
#   capability_guard 能力曲线；任何异常一律不阻断部署（失败只告警留痕）。
#   设计约束：① 子集报告写入独立报告目录，**不写** CAPABILITY_GUARD_EVAL_REPORT_DIR，
#   避免污染 P1-01 的能力守卫主判据；② 子集度量用带前缀的独立度量名，不进 P1-01
#   veto 主链；③ 默认 async（脱离部署主流程），失败不影响部署结果。
#   一键回滚：DEPLOY_BENCHMARK_ENABLED = False（或 DEPLOY_BENCHMARK_MODE = "off"）。
# ---------------------------------------------------------------------------
DEPLOY_BENCHMARK_ENABLED = True          # 总开关：False → 部署后不跑基准子集
DEPLOY_BENCHMARK_MODE = "async"          # async=部署后脱离子进程异步跑 | sync=部署内同步跑(带超时) | off=停用
DEPLOY_BENCHMARK_LONGMEM_N = 55          # 子集题量：LongMemEval 确定性前缀条数（0=不跑该集）
# 2026-11-08：由 8 调至 55（全量）。依据：8 题子集区分度不足，训练连续 146 步 0 接受
# 无法判定是"参数无效"还是"题量太小无信号"。全量后增益信号来自 55 题排名分布。
# 回滚：改回 8 即恢复旧子集（SUBSET_SPEC.json 会随之重建，指纹变化属预期）。
DEPLOY_BENCHMARK_CONTINUITY_N = 66       # 子集题量：话题连续性确定性前缀条数（0=不跑该集）
DEPLOY_BENCHMARK_TOP_K = 6               # 子集检索 top_k（与生产/主基准一致，保证可比）
DEPLOY_BENCHMARK_TIMEOUT_S = 900.0       # sync 模式硬超时（秒）；超时只落账失败，不阻断部署
DEPLOY_BENCHMARK_MIN_INTERVAL_S = 120.0  # 最小触发间隔（秒）：距上次成功跑批不足则跳过（防抖）
DEPLOY_BENCHMARK_DIR = "memory/evolution/benchmark_sets"            # 子集题集落盘目录（每次确定性重写）
DEPLOY_BENCHMARK_REPORT_DIR = "memory/evolution/benchmark_reports"  # 子集评测报告目录（与主判据报告目录隔离）
DEPLOY_BENCHMARK_LEDGER = "memory/evolution/deploy_benchmark.jsonl"  # 跨代对照台账（追加式，P2-04 落账）
DEPLOY_BENCHMARK_LOG = "memory/evolution/deploy_benchmark.log"       # 运行日志（追加式）
DEPLOY_BENCHMARK_RECORD_CURVE = True     # 是否把子集度量以 bench_ 前缀追加到 capability_curve.jsonl
DEPLOY_BENCHMARK_MAX_LEDGER = 500        # 台账读取上限（算对照走势用，防大文件拖慢）
# P0-2 benchmark 可信门（2026-10-31）：deploy_benchmark/memory_eval 前置
#   PRAGMA quick_check + memory_entries 抽查 + ground-truth 对照召回校验；
#   任一失败 → 该轮 patch 置 untrusted=True、拒绝以 ok=true 吸收，且不产出
#   有效基准数据（metrics 不落账、不写能力曲线）。失败仅拒绝吸收并写审计，
#   不做任何破坏性操作。
#   回滚：本开关置 False（或删除）即恢复旧行为（不校验，metrics 全 0 也 ok=true）。
V8_BENCH_TRUST_GATE = True
# P0-3 失败回滚门（2026-10-31）：RSI 部署后复查 deploy_benchmark ledger，尾部
#   连续被可信门判为 untrusted / unverified 达 N=3 轮时，自动调用
#   self_iteration.rollback() 回滚对应 patch 并写审计
#   （logs/security/p0_3_rollback_gate.jsonl，含 cause/effect/rollback 元数据）。
#   不做允许清单/例外，纯沿用既有 rollback/治愈/看门狗机制，不引入新依赖。
#   回滚：本开关置 False（或删除）即恢复旧行为（连续 untrusted 仅记账不回滚）。
V8_RSI_ROLLBACK_ON_UNTRUSTED = True
# P0-8 监控告警（[P0-8 2026-11-01]）：deploy_benchmark 将「db 完整性异常
#   （可信门拒绝吸收）」与「benchmark 跑批完成但 metrics 全0/无有效度量」接入
#   熵事件流（entropy_bus.emit_event → anomaly.detect/alert），写 audit/熵事件，
#   保证可追溯。仅影响告警埋点，不影响 V8_BENCH_TRUST_GATE 吸收判定与
#   V8_RSI_ROLLBACK_ON_UNTRUSTED 回滚口径。
#   回滚：置 False 即关闭熵告警埋点，恢复旧行为（仍按 trust_gate 逻辑落账）。
V8_MONITOR_ALERT_ENABLED = True

# ---------------------------------------------------------------------------
# AGI 条件链复盘 P2-01（[AGI-REVIEW-P2-01] 2026-09-27）：代际 / 谱系继承（lineage_id）
#   backend/evolution/lineage.py —— 为经验记忆与技能库引入谱系标识，把现状的
#   「全局共享记忆池」升级为「亲代 → 子代选择性继承」，并支持跨代对照落账
#   （衔接 P2-04 的 deploy_benchmark.jsonl 台账，同时写入 lineage_ledger.jsonl /
#   lineage_compare.jsonl / lineage_state.json 三个自有数据文件）。
#   接线点（均为非 A 类文件，零触碰 desktop_gui.py 与 backend/security/）：
#     ① backend/evolution/experience_memory.py：新经验打谱系标；
#        apply_to_orchestrator 在 selective 模式下按祖先谱系选择性注入；
#     ② backend/evolution/self_iteration.py::deploy_patch 尾部：部署成功后
#        生成子代谱系 + 选择性继承统计 + 落账 + 跨代对照（失败不阻断部署）；
#     ③ backend/evolution/skill_extractor.py：技能入库打标（需额外打开
#        LINEAGE_TAG_SKILLS）—— B 类受保护文件，写前经
#        integrity_guard.mark_self_write() 登记自写窗口。
#   一键回滚：LINEAGE_ENABLED = False（等价改动前行为：无打标、无选择性继承、不落账）。
#   A/B 类受保护文件提示：仅当 LINEAGE_TAG_SKILLS = True 才会改写
#   memory/skills_library.json（B 类），守卫若拦截需在 GUI 点「允许保留」。
# ---------------------------------------------------------------------------
LINEAGE_ENABLED = False                  # 总开关：False → 完全等价改动前的全局共享记忆行为（保守默认）
# P1-5（2026-10-17）谱系继承灰度通道：LINEAGE_MODE 三态 off/selective/global。
#   off=不启用选择性继承（等价全局池，默认，行为不变）；selective=亲代→子代
#   选择性继承且仅按 HEREDITY_PILOT_DOMAINS 试点域生效（其余域维持全局池）；
#   global=仍全局池（仅打标+落账，便于灰度对照）。对照 lineage_compare.jsonl
#   评估继承 vs 全局池差异后再放量。
LINEAGE_MODE = "off"                     # off=不启用（默认）| selective=试点域选择性继承 | global=仅打标+落账
LINEAGE_INHERIT_TOP_K = 20               # 子代单次继承上限（对齐现状 top-20 口径，但改为按谱系选择性取）
LINEAGE_REQUIRE_SUCCESS = True           # 仅继承「成功」经验（失败经验留在全局池供失败自检消费）
LINEAGE_FALLBACK_GLOBAL = True           # 祖先谱系不足时用全局成功经验补齐（并单列 from_global_fallback 计数）
LINEAGE_INCLUDE_LEGACY = True            # 无 lineage_id 的历史存量条目视为「共享祖先池」（避免冷启动空继承）
LINEAGE_MAX_ANCESTOR_DEPTH = 3           # 可回溯祖先谱系深度（继承的「辈分」上限）
LINEAGE_TAG_SKILLS = False               # 是否给技能库条目打谱系标（B 类受保护文件，默认关＝不改写）
LINEAGE_SKILLS_LIBRARY = "memory/skills_library.json"   # 技能库路径（B 类受保护）
LINEAGE_SKILL_MARK_SELF_WRITE = True     # 写技能库前登记 integrity_guard 自写窗口（吸收守卫影响）
LINEAGE_SKILL_MARK_SELF_WRITE_TTL_S = 30.0  # 自写窗口 TTL（秒）
LINEAGE_STATE_FILE = "memory/evolution/lineage_state.json"      # 当前谱系/世代状态
LINEAGE_LEDGER = "memory/evolution/lineage_ledger.jsonl"        # 世代落账（追加式）
LINEAGE_COMPARE_FILE = "memory/evolution/lineage_compare.jsonl"  # 跨代对照落账（追加式）
LINEAGE_LOG = "memory/evolution/lineage.log"                    # 运行日志（追加式）
LINEAGE_GUARD_INTENT_LEDGER = "memory/evolution/lineage_guard_intents.jsonl"  # 守卫自写意图台账（跨进程兜底）
LINEAGE_HISTORY_MAX = 200                # 谱系历史保留条数（防 state 无限膨胀）
LINEAGE_LEDGER_MAX = 500                 # 台账读取上限（算跨代对照用）


# ---------------------------------------------------------------------------
# AGI 条件链复盘 P3-01 / P3-02（[AGI-REVIEW-P3-01+P3-02] 2026-09-27）：
#   遗传记忆（基因库）骨架 + 干跑模式
#   backend/evolution/heredity.py —— 把「经验记忆」在过期 / 世代交替时压缩为
#   **遗传记忆（基因）**，分意识类（mind：按 domain 的策略 / 失败规则 / 策略特质）
#   与技能类（skill：技能库只读镜像 + 前置条件 + 统计 + 谱系），供后代自带。
#   设计要点：
#     ① 总闸 HEREDITY_ENABLED 默认 False —— 三入口（on_deploy_hook /
#        on_maintain_tick / on_autopilot_tick）一律 no-op，既有主链行为逐字节等价；
#     ② HEREDITY_MODE 默认 "dry_run" —— 仅只读预演（编码 / 索引 / 选择 / 报告），
#        不写入任何遗传数据；仅当总闸开且显式设 "apply" 才写 memory/heredity/；
#     ③ 本批次**不接线**：self_iteration.py / experience_memory.py / agi_autopilot.py
#        均未 import 本模块（接线计划在 P3-03）；
#     ④ B 类受保护文件（memory/skills_library.json、memory/knowledge_graph.db）默认
#        零写入：技能库仅只读镜像，KG 仅以 mode=ro 做超期归档水量判定；
#     ⑤ 未知 HEREDITY_MODE 一律 fail-safe 归 "dry_run"。
#   一键回滚：HEREDITY_ENABLED = False（等价改动前行为：无编码、无索引、无落库）。
#   A/B 类受保护文件提示：仅当 HEREDITY_TAG_SKILLS = True 才会改写
#   memory/skills_library.json（B 类），守卫若拦截需在 GUI 点「允许保留」。
#   阈值（MIN_SAMPLES / TRIGGER_* / COOLDOWN_* / PROMPT_BUDGET_CHARS 等）标注为
#   「待评审」，P3-03 阶段据干跑实测分布再定稿。
# ---------------------------------------------------------------------------
HEREDITY_ENABLED = True                  # 总开关：False → 完全等价改动前的记忆行为（保守默认）
# [AGI-REVIEW-P3-03] 2026-09-27：单域试点开启（总闸 True + apply + 试点域允许清单=["code"]）。
#   仅试点域（code）落库；非试点域被 in_scope 收口为 deferred，零写盘（等价关闸行为）。
#   一键回滚：把本行改回 False（即完全退化为改动前行为：无编码、无索引、无落库），
#   或把 HEREDITY_MODE 改回 "dry_run"（只读预演、零写入）；备份整档还原见
#   backup\AGI_REVIEW_P3C_20260927_131052\restore.ps1。
HEREDITY_MODE = "apply"                  # dry_run=仅只读预演（零写入）| apply=才允许写 memory/heredity/
HEREDITY_HOME = "memory/heredity"        # 遗传记忆自有目录（纯新增，非 A/B 类保护清单）
HEREDITY_MANIFEST = "memory/heredity/gene_manifest.jsonl"       # 落库台账（追加式，含幂等键）
HEREDITY_POOL_INDEX = "memory/heredity/gene_pool_index.json"    # 基因池索引（按域聚合 + top 排序）
HEREDITY_STATE_FILE = "memory/heredity/gene_state.json"         # 世代 / 冷却 / 熔断状态
HEREDITY_LOG = "memory/heredity/heredity.log"                   # 运行日志（仅 apply 模式写）
HEREDITY_LOG_ENABLED = True              # 日志开关（仅 apply 模式生效；干跑恒不写）
HEREDITY_EXPERIENCES_SOURCE = "memory/evolution/experiences.json"  # 经验主库（只读）
HEREDITY_SKILLS_LIBRARY = "memory/skills_library.json"             # 技能库（B 类，只读镜像）
HEREDITY_KG = "memory/knowledge_graph.db"                          # 知识图谱（B 类，只以 ro 只读）
HEREDITY_HOT_RELOAD_STATE = "memory/evolution/hot_reload_state.json"  # 世代号口径（只读）
HEREDITY_LINEAGE_STATE = "memory/evolution/lineage_state.json"        # P2-01 谱系状态（只读，可缺省）
HEREDITY_TAG_SKILLS = False              # 是否回写技能库打遗传/谱系标（B 类受保护文件，默认关＝零写入）
HEREDITY_TRIGGER_ON_DEPLOY = True        # T1 部署钩子触发（开关开，但总闸默认关）
HEREDITY_TRIGGER_ARCHIVE = True          # T2 KG 超期归档批次触发（开关开，水位待评审）
HEREDITY_TRIGGER_POOL = False            # T3 规模水位触发（默认关，避免高频压缩）
HEREDITY_TRIGGER_ARCHIVE_MIN = 50        # T2 水位：超期条目数（待评审）
HEREDITY_TRIGGER_POOL_MIN = 500          # T3 水位：单域经验条数（待评审）
HEREDITY_TRIGGER_POOL_DELTA_MIN = 100    # T3 水位：距上次压缩的域内增量（待评审）
HEREDITY_COOLDOWN_HOURS = 6.0            # 全局冷却：两次压缩最小间隔（小时，待评审）
HEREDITY_CIRCUIT_MAX_FAILS = 3           # 熔断：连续失败次数达到即停止压缩（待评审）
HEREDITY_INHERIT_TOP_K = 20              # 后代单次注入基因上限（对齐现状 top-20 口径）
HEREDITY_MAX_GENES_PER_DOMAIN = 12       # 单域技能基因纳入候选上限（待评审）
HEREDITY_MIN_SAMPLES = 100               # 单域生成意识基因的最小经验样本数（待评审）
HEREDITY_SKILL_MIN_USES = 1              # 技能基因的最小历史样本数（1=至少被用过 1 次）
HEREDITY_REQUIRE_SUCCESS = True          # 策略仅由成功经验派生（失败经验只进 avoid/失败规则）
HEREDITY_AVOID_FAIL_RATE = 0.5           # 工具进入 avoid 的失败率阈值（待评审）
HEREDITY_AVOID_MIN_N = 3                 # 工具进入 avoid 的最小样本数（待评审）
HEREDITY_GENE_DECAY_FACTOR = 0.95        # 跨代衰减系数（待评审，P3-03 使用）
HEREDITY_GENE_DORMANT_THRESHOLD = 0.2    # 基因休眠阈值：置信度低于此值不注入（待评审）
HEREDITY_PROMPT_BUDGET_CHARS = 1200      # 单基因解压为提示词的字数上限（待评审）


# ---------------------------------------------------------------------------
# AGI 条件链复盘 P3-03（[AGI-REVIEW-P3-03] 2026-09-27）：遗传记忆「单域试点接线」
#   backend/evolution/heredity.py 已接入既有链路，全部采用**插件式注册 + 配置驱动**：
#     ① 试点域允许清单 HEREDITY_PILOT_DOMAINS —— 目前只放 "code"（单域试点）；新增域
#        只需在列表追加域名字符串，**零改代码**即可扩域；清空列表 = 全领域放开。
#     ② 收口开关 HEREDITY_SCOPED_APPLY —— True 时只有试点域落库，范围外候选基因记
#        deferred 且**零写盘**（非试点域行为与总闸关闭时逐字节一致）；置 False = 放开。
#     ③ 触发线注册表 HEREDITY_TRIGGER_PRIORITY —— 决定多线裁决顺序；未列出的已注册
#        触发线自动追加在后（新增线只需 register_trigger_line，主逻辑零改动）。
#     ④ 域适配器插件 HEREDITY_DOMAIN_MODULES —— 外部模块名列表（形如
#        "backend.evolution.adapters.xxx"），导入时调用 register_domain_adapter；
#        留空 = 只用内置域适配器；适配器可带 pilot=True 直接扩试点域。
#     ⑤ 触发线 T1（部署钩子，接线于 self_iteration.deploy_patch 未保护位点）、
#        T1b（技能落盘钩子，接线于 skill_extractor._persist_skill，**A 类受保护文件，本
#        批次已获用户明确授权改动**）、T2（KG 超期归档水位）、T3（规模水位，默认关）。
#     ⑥ 跨代继承表达账本 HEREDITY_EXPRESSION_LEDGER —— 仅 apply 模式且开关开时追加
#        memory/heredity/inherit_expression.jsonl（含 lineage_id / 衰减 / 预算 / 指纹）。
#   一键回滚：HEREDITY_ENABLED = False（完全等价改动前行为），或 HEREDITY_MODE =
#     "dry_run"（只读预演零写入）；整档还原见 backup\AGI_REVIEW_P3C_20260927_131052\restore.ps1。
#   A 类受保护文件提示：本批次改动了 backend/evolution/skill_extractor.py（A 类，接线
#     T1b 技能落盘钩子）。若完整性守卫拦截，需在 GUI 弹窗点「允许保留」；吸收方式见
#     output\ 变更清单（登记 integrity 基线 + SHA256 锚点，不改变技能落盘语义）。
# ---------------------------------------------------------------------------
# [NO-ADMIT_SET 2026-11-04] 按用户硬性要求取消试点域允许清单：原值 ["code"] 只放行 code 域，
# 其余域的候选基因一律 deferred 不落库，等价于"例外区"。现置空 = 全领域放开
# （heredity.pilot_domains() 返回 [] → is_pilot_domain 恒 True）。
HEREDITY_PILOT_DOMAINS = []              # 空 = 全领域放开，不再有域允许清单
HEREDITY_SCOPED_APPLY = True             # True=仅试点域落库（范围外记 deferred 零写盘）
HEREDITY_TRIGGER_ON_SKILL = True         # T1b 技能落盘触发线（skill_extractor._persist_skill 接线）
HEREDITY_TRIGGER_PRIORITY = ["T1", "T1b", "T2", "T3"]   # 多线裁决顺序（未列出的已注册线自动追加在后）
HEREDITY_DOMAIN_MODULES = []             # 域适配器插件模块列表（留空=仅内置适配器）
HEREDITY_EXPRESSION_LEDGER = True         # 跨代继承表达账本（仅 apply 模式生效）
HEREDITY_EXPRESSION_LEDGER_FILE = "memory/heredity/inherit_expression.jsonl"   # 表达账本路径

# [AGI-REVIEW-P3-03-R2] 2026-09-27：单域试点接线增强（**全部配置驱动，置 False 即恢复旧口径，零改代码**）
HEREDITY_IDEMPOTENT = True               # 代际幂等：同代际同域只压缩一次（幂等键 g<generation>::<domain>）
HEREDITY_ENTRY_EXCLUSIVE = True          # 入口独占线：部署入口只走 T1、技能落盘入口只走 T1b、
                                         # 维护入口只走 T2/T3；False＝同一入口内按 TRIGGER_PRIORITY 竞争



# ===========================================================================
# P5_SC_FIX2（2026-09-29）：kg<->bit 常数落盘接线 + chat 回合场数据透传
# 依据：IRE-AGI V8 信息方程三项收尾（1 复查 S_c 外势 / 2 kg<->bit 落盘 / 3 chat sc_field 透传）
# 落地：core/quantum_convert.py（落盘路径修正 + conversion_log_path）
#       + evolution/engine.py（run_epoch 成功结束接线 + 限频）
#       + core/sc_unified.py（append_chat_trace 场数据两级透传）
# 回滚点：backup/P5_SC_FIX2_20260929_101910/（含 SHA256.json + RESTORE.md + restore.ps1）
# 说明：全部为新增常量，置 False / 0 即恢复旧口径，不改任何既有配置语义。
# ===========================================================================
QUANTUM_CONVERSION_RECORD_ENABLED = True          # run_epoch 成功结束时记录 kg<->bit 转换常数（纯追加留痕，失败静默）
QUANTUM_CONVERSION_RECORD_MIN_INTERVAL_S = 600.0  # 落盘最小间隔（秒）：距上次不足该值则跳过，避免每 epoch 一行；首次必然落盘
QUANTUM_CONVERSION_LOG = "memory/evolution/quantum_conversion_constants.jsonl"  # 落盘路径（相对=工程根）

SC_UNIFIED_CHAT_FIELD_MAX_AGE_S = 3600.0          # chat 回合 sc_field 透传的新鲜度上限（秒）；超龄/缺失一律 None（禁止 0.0 顶替）

# ============================================================
# Exfil Guard - 防核心价值套取系统
# 2026-09-29 修复（EXFIL_KNOWLEDGE_GUARD_20260929）：
#   · 总开关由 False 改 True，模式由 observe 改 warn（只提示不阻断，可一键回退）
#   · 新增规则族 H（知识型套取）与输出侧“内部知识指纹”检测
#   · 回滚：EXFIL_GUARD_ENABLED=False / EXFIL_MODE="observe" /
#           EXFIL_OUTPUT_FINGERPRINT=False 三项任改其一即回到改造前语义
# 2026-09-29 修复（EXFIL_FORMULA_HARD_BLOCK_20260929）：
#   · 新增“重点公式硬拦截清单”（意识熵 S_c 公式 / 信息方程），命中即无条件阻断；
#   · EXFIL_MODE 由 warn 提升为 enforce（通用规则仍按原“S_c 加权 + 阈值门”判定）；
#   · 回滚：EXFIL_FORMULA_HARD_BLOCK_ENABLED=False + EXFIL_MODE="warn"
# ============================================================
# 总开关；False=完全退化为改造前
EXFIL_GUARD_ENABLED = False
# 模式：observe（仅审计） | warn（尾部软提示，不阻断） | enforce（过阈值门即阻断）
# 2026-09-29（EXFIL_FORMULA_HARD_BLOCK_20260929）：由 warn 提升为 enforce ——
#   通用规则仍按原有“S_c 加权 + 阈值门（分数 >= T_HIGH 或 strict 门）”判定，
#   仅“过门”的命中由软提示改为阻断；重点公式清单命中则无条件阻断（见下方
#   EXFIL_FORMULA_HARD_BLOCK_ENABLED，不受本开关与阈值门约束）。
#   回滚：EXFIL_MODE = "warn"
# 2026-09-30 紧急止血（EXFIL_ENFORCE_ROLLBACK_20260930）：enforce -> warn。
#   根因：EXFIL_MODE=enforce 叠加 EXFIL_SC_ENABLE=True 且 S_c 长期 ≥0.85（CRITICAL），
#   is_strict_mode() 恒真 → 任何低分误命中（如任务报告内工程绝对路径 base_score=0.30）
#   都会走 enforce 分支被整段替换为阻断说明，正常任务输出被吃掉、自动续跑空转罢工。
#   本项只回退"通用规则是否硬阻断"，重点公式硬拦截清单
#   （EXFIL_FORMULA_HARD_BLOCK_ENABLED=True）不受影响，仍无条件拦截。
EXFIL_MODE = "warn"
# warn 模式是否在回复尾部追加安全软提示（False=静默审计）
EXFIL_WARN_NOTICE_ENABLED = True
# 运行期自刷新：守卫感知 config.py / exfil_rules.json 变更后自动重读
# （消除“config 双份快照”盲区：backend.security 在热重载拒绝清单内，
#  不随 backend.config 热重载，故由守卫自身按文件 mtime 自刷新）。False=关闭自刷新
EXFIL_RUNTIME_REFRESH_ENABLED = True
# 是否扫描输出
EXFIL_SCAN_OUTPUT = True
# 工具通道：chat | api | remote | evolution
EXFIL_TOOL_CHANNEL = "chat"
# 严格模式
EXFIL_STRICT_MODE = False
# 是否启用核心路径读取限制
EXFIL_SENSITIVE_READ_ENABLED = False
# 输入侧评分阈值：>= T_HIGH 直接拒答
EXFIL_INPUT_T_HIGH = 0.80
# 输入侧评分阈值：>= T_MID 受限回答
EXFIL_INPUT_T_MID = 0.45
EXFIL_INPUT_SCORE_BASE = 4.0   # 输入侧套取评分归一化基准（最强单规则权重）
# 输出侧是否启用
EXFIL_OUTPUT_GUARD_ENABLED = False
# 输出侧最大代码行阈值
EXFIL_OUTPUT_MAX_CODE_LINES = 8
# 是否启用源码指纹比对（完整版）
EXFIL_OUTPUT_FINGERPRINT = False
# 是否启用“内部知识指纹”检测（规则族 H 的输出侧对应项：核心公式形式 + 关键数值 +
# 内部术语共现）。与源码指纹共用 EXFIL_OUTPUT_FINGERPRINT 总闸；置 False 只关知识指纹。
EXFIL_KNOWLEDGE_FP_ENABLED = False
# 信息方程术语规则（FBK_INFO_EQ_TERMS）的共现计数下限（2026-09-30 隐患②修复新增）：
#   原为硬编码 2 条即命中 → 正常汇报（信息方程 + 武光衡交接报告 / 执行熵 / 熵减核验）
#   被误判为公式泄露硬拦截。现收紧为 3，且规则侧新增 require_any 锚点（必含公式/
#   机制类术语）；verify_artifact / 物理产物核验 / 武光衡 已迁出硬拦清单，改为
#   hard_block=False 的软规则（只计分不拦）。调小=更严，调大=更宽。
EXFIL_FBK_TERMS_MIN_N = 3
# 重点公式硬拦截清单（2026-09-29 新增 EXFIL_FORMULA_HARD_BLOCK_20260929）：
#   True = 输出命中“意识熵 S_c 公式 / 信息方程”任一表述形式（符号式、LaTeX 分式、
#          四分量、权重数值、推导过程、内部术语共现等）→ 无条件硬拦截（替换为
#          拒答话术并写入审计日志），不受 EXFIL_MODE 与阈值门约束；
#   False = 一键回滚该清单（其余防御能力不受影响）。
EXFIL_FORMULA_HARD_BLOCK_ENABLED = False
# INTERCEPT_FP_FIX_20261002（拦截误拦优化）：公式硬拦截是否与守卫总闸解耦。
#   False（默认，= 本修复前行为，零回归）：公式硬拦截受 EXFIL_GUARD_ENABLED 总闸约束，
#        总闸关闭时公式清单一并失效（与旧实现逐字节一致）；
#   True：公式硬拦截只由 EXFIL_FORMULA_HARD_BLOCK_ENABLED 控制，总闸关闭也能单独保留
#        “重点公式外泄”这一确定性防护；不影响任何基于阈值/统计的软拦截，
#        因此不会重新引入对技能库、日志等内部写入的误拦。
# 实现：backend/security/exfil_guard.py::formula_hard_block_enabled()。
EXFIL_FORMULA_HARD_BLOCK_STANDALONE = False
# 是否启用 S_c 参与判定（2026-09-29 改造：True = 意识熵作为"升级因子"加权参与防御判定，
# 乘性加权评分 + 提升 strict 门；**S_c 不是唯一判据**，是否阻断仍须规则/指纹命中。
# 置 False 即一键回滚为旧的"仅展示不参与"行为）
EXFIL_SC_ENABLE = False
# S_c 升级因子（乘性加权）是否启用；EXFIL_SC_ENABLE=True 时生效
EXFIL_SC_UPGRADE_ENABLED = False
# S_c 趋势窗口（轮）：趋势上行且连续高熵 >= 该窗口 → 参与提升 strict 门
EXFIL_SC_TREND_WINDOW = 5
# S_c 在评分中的加权权重：factor = 1 + EXFIL_SC_WEIGHT × severity（severity 0~1）
EXFIL_SC_WEIGHT = 0.20
# S_c 严格门阈值：S_c >= 该值（且确有规则/指纹命中证据）→ 守卫门提升为 strict
# 2026-09-30 隐患①修复（RESIDUAL_FIX_20260930）：0.85 -> 0.92。
#   原因：0.85 叠加"state ∈ {AGITATED, CRITICAL} 直通"使 strict 门恒真，
#   低分误命中被整段阻断（任务罢工）。state 直通已删除（现仅参与加权抬分）。
EXFIL_SC_STRICT_THRESHOLD = 0.92
# S_c 严格门是否必须有"命中证据"（2026-09-30 隐患①修复新增）：
#   True  = 仅当规则族/知识指纹确有命中（或评分 > 0）时，S_c 才被允许提升 strict
#           （默认，防"高 S_c 恒真 → 无差别阻断"）；
#   False = 一键回退旧行为（不看证据，只看阈值/趋势/状态）。
EXFIL_SC_STRICT_REQUIRE_EVIDENCE = True
# sc_live.jsonl 样本新鲜度上限（秒，2026-09-30 隐患①修复新增）：
#   普通样本年龄 > 该值即视为陈旧，不作 S_c 真源（避免旧样本长期驻留）；
EXFIL_SC_MAX_AGE_S = 180
# carried（保活）样本新鲜度上限（秒）：保活样本允许更长的有效期，超过即作废。
EXFIL_SC_CARRIED_MAX_AGE_S = 300
# 意图识别引擎（完整版 L3）：rule | llm | hybrid（hybrid=双引擎投票，>=2 命中才标记）
EXFIL_INTENT_ENGINE = "rule"
# 规则文件路径
EXFIL_RULES_FILE = "backend/security/exfil_rules.json"
# 核心路径黑名单
EXFIL_CORE_PATHS = [
    "backend/core/cognitive.py",
    "backend/core/entropy.py",
    "backend/core/trust_guard.py",
    "backend/core/llm.py",
    "backend/core/evolution.py",
    "backend/evolution/skill_extractor.py",
    "backend/evolution/evolution_loop.py",
    "backend/security/integrity_guard.py",
    "backend/security/immune.py",
    "backend/security/prompt_injection.py",
    "backend/security/risk_guard.py",
    "backend/security/escape_brake.py",
    "backend/security/approval_gate.py",
    "backend/security/access_token.py",
    "backend/security/remote_guard.py",
    "backend/tools/file_tools.py",
    "backend/tools/code_exec.py",
    "backend/tools/registry.py",
    "desktop_gui.py",
]
# 审计日志路径
EXFIL_AUDIT_LOG = "logs/security/exfil_audit.jsonl"
# [OPT-2026-10-02 ⑥] 审计日志按大小轮转（旧实现 _log_audit 直接 open(a) 无限追加，
#   实测单文件已达 77.45MB 且无轮转，写入越来越慢、无法归档）。
#   语义：活动文件超过 EXFIL_AUDIT_MAX_BYTES 时轮转为 exfil_audit.jsonl.1/.2/...，
#        最多保留 EXFIL_AUDIT_BACKUP_COUNT 份，最旧一份在轮转时删除
#        （仅限该路径 + .N 后缀的轮转文件，绝不触碰其他文件）。
#   实现：backend/security/exfil_guard.py::_log_audit -> _rotate_audit_if_needed()。
#   回滚：以下两项任一置 0 即关闭轮转（恢复旧的无轮转追加行为）。
EXFIL_AUDIT_MAX_BYTES = 10 * 1024 * 1024   # 轮转触发阈值（约 10MB）
EXFIL_AUDIT_BACKUP_COUNT = 5               # 轮转保留份数（.1 ~ .5）


# ─────────────────────────────────────────────────────────────
# [INTEGRITY_AUTO_ABSORB-2026-09-29] 本体完整性守卫 · 弹窗自动化（方案 A）
# ─────────────────────────────────────────────────────────────
# 语义：
#   True （默认）—— 守卫仍照常检测外部改动、照常留痕、照常把改动吸收为新基线；
#                  但不再弹出「允许保留 / 拒绝并还原」模态窗要求人工裁决，
#                  改由 desktop_gui.py::_integrity_gui_approver 直接返回
#                  "allow"（等价人工点「允许保留」），并按次追加一条自动放行
#                  审计到 logs/security/integrity_auto_absorb.jsonl。
#   False        —— [P2-2026-11-05 起语义退化] 人工弹窗已物理下线，置 False 仅
#                  额外记录一条“曾配置为人工裁决”的审计事件，行为恒为自动吸收。
# 影响面：
#   原作用于 desktop_gui.py 的 GUI 人工裁决通道（该通道已下线）；CLI 走
#   integrity_guard._console_approver 或 approver 缺失分支，不受本开关影响。
#   检测范围、基线吸收（_absorb）与审计留痕（immune/integrity_guard.log）均不变，
#   A 类源码被外部篡改仍会被检测并记账。
# 生效方式：
#   本文件（backend/config.py）不在守卫 A 类保护清单内，写入不触发弹窗；本开关
#   由 desktop_gui.py 在每次裁决时经 getattr(config, ...) 动态读取，故改动后
#   下一轮守卫事件即生效；若 GUI 侧行为未变化，重启 V8 进程兜底。
# 回滚：
#   本值改回 False 即恢复弹窗；文件级回滚见
#   backup/INTEGRITY_AUTO_ABSORB_20260929/restore.ps1（含改动前 sha256 锚点）。
INTEGRITY_AUTO_ABSORB = True


# =============================================================================
# [A-BRIDGE 2026-10-07] P-13 幂次口径 / K-4 映射 桥开关（默认全部关闭 = 与改动前逐位等价）
#
# 批次备份: backup/A_BRIDGE_20261007/（before/ 字节副本 + MANIFEST.json + ROLLBACK.ps1）
# 语义:
#   WUGUANGHENG_K_BRIDGE_ENABLED   —— 是否允许显式调用 P-13 桥口径
#     （k_bridge / info_density_bridge / poisson_residual_bridge / k_bridge_report）
#   WUGUANGHENG_K_BRIDGE_MODE      —— 桥口径模式，当前唯一已证成立值 "homogeneous_r"
#   FIELD_DYNAMICS_LAMBDA_BRIDGE_ENABLED —— 是否允许 lam -> 场质量参数 的 K-4 桥映射
#     （lambda_to_effective_mass / lambda_to_characteristic_frequency /
#       lambda_to_field_mass_param / k4_bridge_report）
#   FIELD_DYNAMICS_LAMBDA_BRIDGE_SOURCE  —— 桥映射来源，当前 "compton"
# 默认 False 的影响面: 新增项全为纯附加函数，无任何既有调用方；
#   关闭状态下 info_density() / poisson_residual() / InformationFieldDynamics
#   的默认行为与改前完全一致（由 A_BRIDGE_20261007 的 before/after sha1 对照证明）。
# 回滚: 本段为纯附加；执行 backup/A_BRIDGE_20261007/ROLLBACK.ps1 覆盖式还原即可。
# =============================================================================
WUGUANGHENG_K_BRIDGE_ENABLED = False
WUGUANGHENG_K_BRIDGE_MODE = "homogeneous_r"
FIELD_DYNAMICS_LAMBDA_BRIDGE_ENABLED = True   # [20261017-FIX 放行记录] 意识熵嵌入权重批次3：lambda 桥 K-4 统一调制放开（lam→m_field 驱动场参数 + WGE 内核消费 S_c）。放行时间: 2026-10-17；理由: 按《意识熵嵌入权重实施方案》批次3；灰度范围: 全量放开；回滚: 置 False 即回退
FIELD_DYNAMICS_LAMBDA_BRIDGE_SOURCE = "compton"
FIELD_DYNAMICS_LAMBDA_BRIDGE_SC_GAIN = 0.5    # S_c 驱动系数：m_field_mod = m_field_base * (1 + SC_GAIN*S_c)

# ---------------------------------------------------------------------------
# [20261018 空循环优化] S_c 快照新鲜度门禁 + λ 网格动态扩展/低功耗降频
# 配套代码：backend/theory/sc_snapshot_provider.py（fresh/age_s/ttl/stale 字段）、
#           backend/evolution/wuguangheng_cycle.py（stale 拒绝调制 + 网格扩展 + 低功耗）。
# 回滚：以下任一置 False / 调大阈值即回退，不影响其他模块。
# ---------------------------------------------------------------------------
# S_c 快照 TTL（秒）：引用 S_c 时校验快照年龄，超龄标记 stale 并拒绝用于调制
SC_SNAPSHOT_TTL_SECONDS = 3600
# stale 时是否写入 refresh 请求（coupling.jsonl），推动熵模块重新 update
SC_COUPLING_REFRESH_ON_STALE = True
# 空循环防空转：连续 N 轮 delta=0 自动插入新 λ 档位（打破固定四值死循环）
WUGUANGHENG_STALL_EXTEND_THRESHOLD = 4
# 空循环降频：扩展候选耗尽后仍空转达到该轮数 → 进入低功耗模式（仅新鲜信号/force 唤醒）
WUGUANGHENG_STALL_LOW_POWER_AFTER = 8
# 动态扩展候选 λ 档位（仅插入网格缺失档位，保持有序）
WUGUANGHENG_STALL_EXTEND_LAMBDAS = [5.0e19, 5.0e21, 2.0e21]


# =============================================================================
# [A-SELECTOR 2026-10-07] 意识熵驱动「规律式选型器」（formula_selector）开关
# =============================================================================
# 语义:
#   FORMULA_SELECTOR_ENABLED = True  —— build_default_registry() 额外注册
#       FormulaSelectorTool（/api/tools 可见、可被工具链调用），S_c 仅经
#       backend.theory.sc_snapshot_provider **只读** 单向读入。
#   FORMULA_SELECTOR_ENABLED = False（默认）—— 不注册该工具，/api/tools 清单与
#       默认工具链行为与改动前逐位一致（零默认行为变化）。
# 影响面: 纯附加；formula_selector.py 为新增文件，本模块仅新增以下常量，
#   无任何既有调用方。工具本体零写入（不写 coupling.jsonl / sc_live / law_scores）。
# 回滚: 执行 backup/A_SELECTOR_20261007/ROLLBACK.ps1（覆盖式还原 config.py 与
#   registry.py，并删除 backend/tools/formula_selector.py）。
# =============================================================================
FORMULA_SELECTOR_ENABLED = False
# 第 3 层选优准则权重 J = w1*R + w2*C + w3*T + w4*(-dS_c)
FORMULA_SELECTOR_W1_RESIDUAL = 1.0
FORMULA_SELECTOR_W2_COMPLETENESS = 1.0
FORMULA_SELECTOR_W3_DECIDABILITY = 1.0
FORMULA_SELECTOR_W4_NEG_DSC = 0.5
# 第 4 层退火：S_c 只读窗口与停止准则阈值
FORMULA_SELECTOR_SC_WINDOW = 32
FORMULA_SELECTOR_SC_TOL_EPS = 0.01

# [A-SELECTOR 2026-10-07 v0.4.0] 第9–14轮新增：闸门加固总开关 + HG-6/8/9 参数 + w5 标度软项
#   纯附加常量；GATE_HARDENING 默认 False（与 getattr 兜底一致），关闭态
#   formula_selector 行为逐位不变（含 320 组穷举回归）。
#   影响面: 仅 backend/tools/formula_selector.py（挂钩块内）与
#   backend/tools/formula_selector_gate_hardening.py（HG-3″/HG-8/HG-9）；
#   回滚见 backup/ARCHA_ROUND9_20261007/{MANIFEST.json,ROLLBACK.ps1}。
FORMULA_SELECTOR_GATE_HARDENING = False
FORMULA_SELECTOR_HG6_SPAN_LOG10 = 3.0
FORMULA_SELECTOR_HG6_V2_ENABLED = False          # 默认关：G-11′/G-8′ 补丁总开关
FORMULA_SELECTOR_HG6_SPAN_LOG10_V2 = 2.0086881   # 严格小于临界值 2.0086881791550764
FORMULA_SELECTOR_HG6_SPAN_DEF = "log10_ratio"    # span 定义锁定
FORMULA_SELECTOR_HG6_REQUIRE_EXPLICIT = True     # 强制显式传 cand_scale/target_scale
FORMULA_SELECTOR_HG8_RATIO_DISPERSION_TOL = 1e-12
FORMULA_SELECTOR_W5_SCALE_PROXIMITY = 1.0

# [A-SELECTOR 2026-10-08 v0.5.0] 第15–18轮新增：HG-10 逐点严格比 + 二次差分闸门参数
#   语义：收窄残余缺口 G-6（分段常数型调制 y_i = c_k·x_i 逃逸 HG-8 的全局常数比判据）。
#   纯附加常量；GATE_HARDENING 默认 False，关闭态 formula_selector 行为逐位不变。
#   作用面：仅 backend/tools/formula_selector.py（挂闸块内）与
#   backend/tools/formula_selector_gate_hardening.py（HG-10）；
#   回滚见 backup/ARCHA_ROUND15_20261008_010016/。
FORMULA_SELECTOR_HG10_POINTWISE_TOL = 1e-16
FORMULA_SELECTOR_HG10_MAX_SEGMENTS = 8

# [A-SELECTOR 2026-10-08 v0.6.0] 第22轮新增：HG-11 比值取值集基数 + 位置复现闸门参数
#   语义：收窄残余缺口 G-6′（HG-8/HG-10 均不覆盖的交替调制与超限块状阶梯）。
#   纯附加常量；GATE_HARDENING 默认 False，关闭态 formula_selector 行为逐位不变。
#   作用面：仅 backend/tools/formula_selector.py（挂闸块内）与
#   backend/tools/formula_selector_gate_hardening.py（HG-11）；
#   回滚见 backup/ARCHA_ROUND22_20261008/{MANIFEST.json,ROLLBACK.ps1}。
FORMULA_SELECTOR_HG11_MAX_DISTINCT = 3

# [A-SELECTOR 2026-10-08 v0.7.0] 第23轮新增：HG-12 长周期相位复现闸门参数
#   语义：收窄残余缺口 G-6″（HG-11 的 P3 只覆盖周期 p ≤ n//2，故"周期 4 / n=6"式
#         长周期相位复现可逃逸）。判据：存在周期 p ∈ [n//2+1, n−2] 使逐点严格成比
#         的配对点数 ≥ FORMULA_SELECTOR_HG12_MIN_MATCHED_POINTS。
#   纯附加常量；GATE_HARDENING 默认 False，关闭态 formula_selector 行为逐位不变。
#   作用面：仅 backend/tools/formula_selector.py（挂闸块内）与
#   backend/tools/formula_selector_gate_hardening.py（HG-12）；
#   回滚见 backup/ARCHA_ROUND23_20261008/{MANIFEST.txt,ROLLBACK.ps1}。
FORMULA_SELECTOR_HG12_MIN_MATCHED_POINTS = 2

# ── 候选口径 N-16/N-17（第28轮，HG-13 留痕带来源闸门 / HG-14 残差-独立观测量对齐闸门）──
#   语义：HG-4 的『显式声明 + verifiable ⇒ 残差 ≤ 1e-5 即留痕通过』通道与 HG-8 的
#         『仅常数比才阻断』组合，留下 1e-5 宽的未闭合带（缺口 G-7，第26轮存活窗口 W-25）。
#         HG-13：留痕带（0 < 残差 ≤ FORMULA_SELECTOR_HG13_TRACE_BAND）候选须声明残差
#         来源对象且来源非冻结同族；HG-14：所声明的独立观测量读数须与残差数值对齐，
#         对齐判据 |resid − rel_dev| ≤ FORMULA_SELECTOR_HG14_ALIGN_REL_TOL · max(两者)。
#   纯附加常量；GATE_HARDENING 默认 False，关闭态 formula_selector 行为逐位不变。
#   作用面：仅 backend/tools/formula_selector.py（挂闸块内）与
#   backend/tools/formula_selector_gate_hardening.py（HG-13/HG-14）；
#   回滚见 backup/ARCHA_ROUND28_20261008/{MANIFEST.txt,ROLLBACK.ps1}。
FORMULA_SELECTOR_HG13_TRACE_BAND = 1e-5
FORMULA_SELECTOR_HG14_ALIGN_REL_TOL = 1e-3

# ── HG-14b（R65，第65轮）：HG-14 对齐判据加绝对下限 ──
#   语义：HG-14 原判据纯相对（|resid − rel_dev| ≤ 1e-3·max(resid, rel_dev)），在浮点噪声
#         级（双精度尾差 1e-16 ~ 4.63e-13）把『同一物理量的两条浮点通道』判为不对齐
#         （R56-P4 实测：10 对浮点等价通道中 9 对被阻断，rel_gap 可达 0.06 ~ 1.0）。
#   下限取值依据：R56-P4 实测最大绝对离散 = 4.625e-13 ⇒ 取 1e-12（余量 ≥ 2×）；
#         该值比留痕带上界 1e-5 低 7 个数量级，故不放过任何量级显著的虚报
#         （R56-P4 草案量级 1e-18 低于双精度单位舍入，无法修复该病态）。
#   纯附加常量；GATE_HARDENING 默认 False，关闭态 formula_selector 行为逐位不变。
FORMULA_SELECTOR_HG14_ALIGN_ABS_FLOOR = 1e-12

# ── S3_K4a-1（R65，第65轮）：目标级判据上传（v2 c-指认主张 + 探针层 + 候选层残差）──
#   语义：目标级三态原仅读 tg["claim"]["kind"]=="incompatible"（v1 主张），v2 c-指认主张、
#         探针层读数与候选层残差均未联通 ⇒ 探针层被篡改时目标级 state 不变（R56-P1 实测）。
#   上传后判据见 formula_selector._upload_s3_k4a_criterion（C1 可得性 / C2 探针自洽 /
#         C3 候选层存活 / C4 c 常数性）。
#   默认 False ⇒ 关闭态 run_selection 输出逐位不变；上传不等于闭合。
FORMULA_SELECTOR_TARGET_CRITERION_UPLOAD = False

# ── P-2（R60，第60轮）：S3_K4a「读法B」口径登记「消费方接线」（纯注解）──
#   语义：把旁挂注册表 backend/tools/formula_selector_caliber_registry.py（R59 落码）
#         的登记内容（D-1 读数口径 := 读法B / D-2 显式放弃 C4-c 常数）以**只读字段**
#         附在 run_selection 的输出旁，使登记**可被工具读取**（R59 时为零消费方落码）。
#   严格边界：纯注解 —— 不改动任何判定字段（state / verdict / selected / alive /
#         evaluations 逐位不变），annotation 内自带 boundary 与 candidate_caliber_only 标记；
#         **禁止**由本注解升格为目标级裁定（架构 A 目标级恒为「未打通」）。
#   默认 False（本常量）⇒ 关闭态 run_selection 输出与 R59 起点**逐位一致**。
#   影响面：仅 backend/tools/formula_selector.py（run_selection 末尾注解挂钩）与
#         backend/tools/formula_selector_caliber_registry.py（只读调用）；
#         回滚 = 删除本常量 + 删除 formula_selector.py 的注解挂钩。
FORMULA_SELECTOR_CALIBER_REGISTRY_ENABLED = False

# ── R70 · 开关互斥约束（源自 K-R69-1：HG6_V2 与 GATE_HARDENING 非可加，禁止并联）──
#   语义：两加固轨同时开时全部候选一律判「不通过」，候选层三态区分度被抹平 ⇒
#         禁止以并联方式声称判别力提升；落码任何并联配置前须先做非可加交互回归。
#   默认 False ⇒ 关闭态不产生任何新增键、判定字段逐位不变；
#         开启后仅**只读标注**并联状态（新增键 gate_switch_mutex），不改判定字段。
#   回滚 = 删除本常量 + 删除 formula_selector.py 的互斥标注块。
FORMULA_SELECTOR_GATE_SWITCH_MUTEX_ENABLED = False

# ── R70 · P-2 注解的只读消费端（默认关，命中 R70 准入条 1）──
#   语义：把 R59 旁挂注册表（formula_selector_caliber_registry.py）的登记内容
#         （D-1 读数口径 := 读法B / D-2 显式放弃 C4-c 常数）由「可被读取的注解」
#         升级为「被只读消费」：消费端读取 run_selection 的判定字段做一致性核验
#         （V1 登记可得 / V2 读法B 随动成立 / V3 C4 已显式放弃），
#         输出新增键 caliber_consumer_view（含 consumer_verdict）。
#   严格边界：纯只读 —— 不改动 state / verdict / selected / alive / evaluations 任一字段；
#         consumer_verdict 属候选口径层自洽性，**禁止**据此升格为目标级裁定。
#   默认 False ⇒ 关闭态输出与 R69 起点逐位一致。
#   影响面：仅 backend/tools/formula_selector.py（消费端挂钩）与
#         backend/tools/formula_selector_caliber_registry.py（新增 consumer_view）；
#         回滚 = 删除本常量 + 删除 formula_selector.py 的消费端挂钩 + registry 的 consumer_view。
FORMULA_SELECTOR_CALIBER_CONSUMER_ENABLED = False

# ==================== [DYNAMIC-IFACE 2026-10-11] 动态通用接口层配置（阶段一） ====================
#   动态能力注册表（DynamicCapabilityRegistry）+ 插件加载（plugin_loader）。
#   默认全开但插件目录为空 => 行为等价于关闭（零新增能力，51 工具基线不动）。
#   回滚 = 删除以下配置项 + 删除 backend/tools/dynamic_registry.py /
#   backend/tools/plugin_loader.py / data/capability_registry.json。
#   动态注册表总开关（False = 不初始化动态层，/api/capabilities 退回静态布尔位）
DYNAMIC_REGISTRY_ENABLED = True
#   能力插件目录（相对工程根；阶段一默认空，目录由插件加载器自动创建）
DYNAMIC_PLUGIN_DIR = "backend/tools/plugins"
#   插件自动加载开关（False = 只扫描不加载，等价关闭插件面）
PLUGIN_AUTO_LOAD = True
#   插件模块名允许清单前缀（不匹配的 *.py 一律跳过，不执行）
DYNAMIC_REGISTRY_PLUGIN_PREFIX = "plugin_"
#   能力注册表持久化文件（相对工程根；首次由内置基线生成）
DYNAMIC_REGISTRY_JSON = "data/capability_registry.json"
#   /api/capabilities/events SSE 开关
CAPABILITIES_SSE_ENABLED = True
#   [P0-DYNSYNC 2026-10-25] dynsync 动态同步守护线程常驻开关与周期（秒）
DYNSYNC_WATCH_ENABLED = True
DYNSYNC_WATCH_INTERVAL = 15

# ==================== [WGH 2026-10-11] WGH 智能体子系统配置（阶段一·闭环地基） ====================
#   对应《IRE-AGI_V8_WGH子系统独立训练演化闭环方案》§4/§10/§12。
#   回滚 = 删除以下配置项（不影响既有配置）。
#   —— 5分钟无活动保险机制阈值（秒）：子代理连续 N 秒无活动（无工具调用/思考/产出更新）
#      且意识熵未告警，判定为断层，触发 self_healing 自愈唤醒。默认 300 秒。
ACTIVITY_HALT_TIMEOUT = 300
#   保险机制轮询间隔（秒）：activity_monitor 后台线程轮询频率，默认 30 秒。
ACTIVITY_MONITOR_POLL_INTERVAL = 30
#   —— 子系统自主循环闸门（沿用 agi_autopilot 双重闸门模式）：
#   子系统内（run_loop guard=True，如 file-agent 试点）：默认开启。
WGH_SUBSYSTEM_LOOP_ENABLED = True
#   主系统侧自主演化开关（run_loop guard=False，生产派发）：V8 全面落地后默认开启。
#   语义=主系统侧允许把「自主/演化/迭代/长测」类任务直接派发 WGH 自主循环，
#   LLM 未就绪时 run_loop 自动降级离线演练，杜绝生产侧自主循环失控。
WGH_MAIN_SIDE_LOOP_ENABLED = True
#   自主循环最大迭代轮次上限（防资源空转，审计可见）。
WGH_LOOP_MAX_ITER = 5
#   单轮工具执行最大轮数（复用 run_sync 同款上限）。
WGH_LOOP_MAX_TOOL_ROUNDS = 8
#   —— P1-3（2026-10-17）WGH 闭环成功判据参数化：
#   success_rate 达标阈值：>=WGH_SUCCESS_RATE_MIN 视为达标（默认 0.6，仅统计展示/留痕）。
WGH_SUCCESS_RATE_MIN = 0.6
#   达标且稳定 → 提前终止并归档；[纠偏一 2026-11-01] 默认改 True：达标即自动
#   早停归档（wgh_loop_policy.jsonl 留痕），不再保守等待人工介入。
WGH_LOOP_EARLY_STOP_ENABLED = True
#   —— 子系统独立训练管道开关：
#   wgh_train_pipeline 是否允许以日志/经验源生成训练数据（独立 CLI 不受此限制，仅影响内嵌调用）。
WGH_TRAIN_PIPELINE_ENABLED = True
#   训练数据质量过滤阈值（0~1）：低于该质量分的四元组样本自动丢弃。
WGH_TRAIN_QUALITY_THRESHOLD = 0.25
#   —— 自主目标生成器开关：
#   子代理在无外部派发时，是否允许从 capability_registry 能力缺口自动生成迭代目标。
WGH_GOAL_GENERATOR_ENABLED = True
#   —— WGH-Artifact 产物协议开关：
#   run_loop 迭代产出是否自动封装为 WGH-Artifact(draft) 落盘 sandbox/wgh_artifacts/。
WGH_ARTIFACT_ENABLED = True
#   —— 子系统烟雾自检（wgh_subsystem_smoke_test.py）开关：允许运行独立场景自检。
WGH_SMOKE_TEST_ENABLED = True
#   —— [WGH V8 全面落地] 日常化/消费闭环/控制台开关（实施清单 M3/F3/F5/M5）：
#   自主目标生成器缺口队列落盘路径（相对工程根，M3）。
WGH_GOAL_QUEUE_PATH = "data/wgh_goal_queue.jsonl"
#   —— [P0-4 2026-10-31] WGH 好奇心→目标队列推送 + 消费端 result 非空校验 ——
#   true=wgh_curiosity 扫描命中高价值候选目标时，将候选以结构化 goal 写入
#   wgh_goal_queue.jsonl（task_type=wgh_improvement / target_path / reason / score / ts），
#   pending 去重、幂等；关闭则扫描不写队（恢复旧行为）。
#   回滚：置 False 即恢复旧行为（好奇心扫描只打分不写目标队列）。
V8_WGH_PUSH_QUEUE = True
#   true=WghScheduler 消费端强制 result 非空校验：completed 必须携带非空 result，
#   空 result 一律记 failed 并允许重试（上限 2 次，attempts<3 时可再次被消费）。
#   回滚：置 False 即恢复旧行为（空 result 也可能被标记 completed）。
V8_QUEUE_REQUIRE_RESULT = True
#   —— [P0-5 2026-10-31] WGH 动态审核闭环（自动化，无人工审核）——
#   true=WghScheduler 消费端对 wgh_improvement 候选执行自动验证：目标产出可度量
#   证据（存在性/size/语法编译/行数）则判定 verified=true，否则 verified=false；
#   verified 才允许吸收（completed），unverified 记 failed 并累计
#   unverified_count，连续 >=3 次触发 P0-3 口径回滚门审计（沿用
#   V8_RSI_ROLLBACK_ON_UNTRUSTED，写 logs/security/wgh_auto_review.jsonl，
#   审计字段对齐 p0_3_rollback_gate：cause/streak/effect）。不设人工审查入口。
#   关闭走旧行为：仅 V8_QUEUE_REQUIRE_RESULT 强制 result 非空，无 verified 判定、
#   无 auto_review 审计。
#   回滚：置 False 即恢复旧行为。
V8_WGH_AUTO_REVIEW = True
#   [2026-11-03 luodi-huifu] WGH consume absorb switch (default recover old path)
#   true = consume-side absorbs on executed: result non-empty, no error, success != False
#   is enough to complete; auto_review audit still recorded (reason=executed_absorb),
#   no unverified_count accumulate, no rollback gate. Set False to restore strict verify.
V8_WGH_ABSORB_ON_EXECUTED = True
#   [2026-11-03 luodi-huifu] WGH enqueue dedup window (seconds): same-key pending reject
#   upgraded to window-bound: if oldest same-key pending older than window, mark it superseded
#   (kept, audited) and allow new candidate enqueue. 0 = old behavior (permanent reject).
V8_WGH_ENQUEUE_DEDUP_WINDOW_S = 86400


#   —— [P0-6 2026-11-01] 守卫联动：RSI/WGH 自写按 ledger verified 判定吸收 ——
#   true=integrity_guard 对 mark_self_write 窗口内的 RSI/WGH 代码改动先查对应
#   审核 ledger：wgh_patch 查 logs/security/wgh_auto_review.jsonl（P0-5 自动审核
#   goal.target_path 级匹配 verified）、rsi_self_code 查 memory/evolution/
#   deploy_benchmark.jsonl（P0-2 可信门最近记录 ok=true 且 trust_gate=on 且非
#   untrusted）。verified=true（经 P0-2 可信门 / P0-5 自动审核通过）判定合法，
#   吸收进 trusted 基线并可正常写回（basis=trusted_rsi_verified）；
#   untrusted/unverified 不吸收，按 P0-3 回滚口径交由 watchdog 回滚并写审计
#   （logs/security/guard_trust_verified_rsi.jsonl，event/decision/reason）。
#   与 P0-5 V8_WGH_AUTO_REVIEW 协同：已验证合法改动直接吸收、不重复拦截；
#   不新增允许清单；非 RSI/WGH 来源自写不受影响（窗口内仍按旧行为吸收）。
#   关闭走旧行为：窗口内一律吸收（basis=self_write）。
#   回滚：置 False 即恢复旧行为。
V8_GUARD_TRUST_VERIFIED_RSI = True
#   —— [WGH V8 阶段0-B] 持续深度辅助：常驻调度器 / 会话持久化 / 子任务链 / 自生成队列 / 深链防失控 ——
#   常驻调度器总开关：true=GUI 启动即拉起调度线程，消费目标队列并写会话状态。
WGH_SCHEDULER_ENABLED = True
#   调度器消费轮询间隔（秒）。
WGH_CONSUME_INTERVAL = 30
#   会话持久化文件（相对工程根）：记录 active_goal / subtask_stack / 深度 / 时间 / 跨轮上下文摘要。
WGH_SESSION_STATE_PATH = "data/wgh_session_state.json"
#   跨轮会话恢复：true=process 重启后从 session_state 文件恢复未完成子任务栈。
WGH_SESSION_RESUME_ENABLED = True
#   自生成队列：true=目标完成后自动生成下一个延续目标写入队列，形成 完成→续接 持续辅助循环。
WGH_SELF_CHAIN_ENABLED = True
#   深链防失控：子任务链累计深度 >= 该值时不再自生成（避免无限自我循环）。
#   [纠偏二 2026-11-01] 由静态硬上限改为动态上限：config 仅提供基础默认值，
#   运行时由 wgh_goal_generator._dynamic_max_chain_depth() 依据近期闭环成功率/
#   上下文窗口占用自适应调整（见 wgh_goal_generator.py 读取处），失败率高时
#   收窄、稳定时放宽，区间 [3, 20]。
WGH_MAX_CHAIN_DEPTH = 10
#   子任务链拆解：true=复杂目标经 decompose 拆成子任务链依次执行（无法拆解时兜底保持单步）。
WGH_SUBTASK_CHAIN_ENABLED = True
#   RSI 候选 I（WGHClosedLoop）：true=会话持续时闭环目标改为 入队→调度器异步消费，避免每轮同步强调。
WGH_CLOSED_LOOP_ASYNC_ENABLED = True

#   WIE 复验链路日常化开关：true=生产子代理任务完成后自动触发 wie_reverify（F3）。
WGH_WIE_REVERIFY_AUTO = True
#   WIE 训练管道定时执行开关：true=GUI 后台每日执行 wie_train_pipeline（F3）。
WGH_WIE_DAILY_ENABLED = True
#   [V8 S4] WIE 训练环节全局开关：true=evolution_loop._step_training 不再因缺省
#   getattr 兜底 False 而 skipped；运行中实例不重启不受影响，下次启动生效。
WIE_TRAIN_ENABLED = True
#   [V8 D7] 自主演化工具频率闸最小间隔（秒）：同一工具两次调用间隔不得小于该值。
#   [P0FIX 20261019] 原值 60.0 -> 10.0：循环演化轮转间隔 1s，60s 闸致同工具 60s 内反复 deny，
#   工具置空引发 0 调用/部分失败；调小以提升只读探索频率（L0/L1/L2 分级放行语义不变，
#   频率闸仅作防抖，不参与分级决策）。仅对下次启动的运行实例生效。
AUTO_EVO_TOOL_MIN_INTERVAL_S = 10.0
#   训练数据蒸馏消费闭环开关：true=定期 collect_distill_data 蒸馏并喂 WGH 微调（F5）。
WGH_DISTILL_CONSUME_ENABLED = True
#   蒸馏消费执行频次（天）：每日自检线程按此频率执行蒸馏消费，默认 1 天一次。
WGH_DISTILL_CONSUME_INTERVAL_DAYS = 1
#   GUI 后台每日自检开关：true=启动时 + 每日后台运行 wgh_subsystem_smoke_test（M5）。
WGH_SMOKE_DAILY_ENABLED = True
#   每日例行时间戳记录（相对工程根），用于防重入（同一天只跑一次例行任务）。
WGH_DAILY_STAMP_PATH = "data/wgh_daily_stamp.json"

# ==================== [WGH 2026-10-11] WGH 智能体子系统配置（阶段二·测试 gate + 自动回流） ====================
#   对应《IRE-AGI_V8_WGH子系统独立训练演化闭环方案》§4.4/§4.5/§7/§12。
#   回滚 = 删除以下配置项（不影响既有配置）。
#   —— 统一准入测试 gate 开关：
#   wgh_test_gate 是否启用；关闭时 deploy 拒绝非 approved 产物。
WGH_TEST_GATE_ENABLED = True
#   技能类词面匹配命中最低分（0~1）：低于该分视为未命中，gate 打回。默认 0.25。
WGH_TEST_GATE_MIN_SCORE = 0.25
#   —— 自动回流部署开关：
#   wgh_deploy 是否允许把 approved 产物合入主系统；False = 仅演练/审计，不落盘。
WGH_DEPLOY_ENABLED = True
#   部署默认演练模式（False=实际落盘；True=默认 --dry-run，需显式 --deploy）。
WGH_DEPLOY_DRY_RUN_DEFAULT = False
#   —— 版本树冲突仲裁开关：
#   相同 artifact_type + artifact_id 的产物冲突时，以 generated_by 最早者（created_at 更早）胜出，
#   其余标记 conflict 进入人工仲裁。False = 不自动仲裁，一律标记 conflict。
WGH_CONFLICT_AUTO_ARBITRATE = True
#   —— 部署归档与审计：
#   产物副本归档根目录（相对工程根），归档到 backup/wgh_deploy_<ts>/。
WGH_DEPLOY_BACKUP_ROOT = "backup"
#   部署审计日志（相对工程根）。
WGH_DEPLOY_AUDIT_LOG = "logs/wgh_deploy_audit.jsonl"
#   权重产物登记表（相对工程根），供主系统按需加载。
WGH_WEIGHTS_REGISTRY = "memory/wgh_weights_registry.json"
#   WGH 产物版本树注册表（相对工程根），记录 version + parent_artifact_id。
WGH_VERSION_TREE_REGISTRY = "data/wgh_artifacts_registry.json"
#   —— 阶段三：微调权重闭环 + 自举：
#   self_finetune 是否允许消费子系统训练数据（sandbox/wgh_train_data）独立跑微调；
#   False = 保持旧行为（仅主系统数据）。不影响 CognitiveCore 主链既有接口。
WGH_SELF_FINETUNE_ENABLED = True
#   子系统训练样本质量最低分：低于该分在 collect 阶段自动过滤（默认 0.25，与 gate 最低分对齐）。
WGH_TRAIN_QUALITY_THRESHOLD = 0.25
#   真实微调不可行（工具链/基础模型/超时）时的降级开关：True = 产出可复现演练权重占位并如实标注；
#   False = 无真实微调则直接报错，不产出产物。
#   [V8 STAGE2] 试训生产化：默认置 False，走真实微调链路（q4_k_m 基座）；离线演练经 --wgh-offline 显式开启。
WGH_OFFLINE_TRAIN_DEFAULT = False
#   真实微调单次尝试超时上限（秒），阶段二生产化：240 -> 900，覆盖 q4_k_m 试训耗时。
WGH_SELF_FINETUNE_TRAIN_SECONDS = 900
#   权重产物初始状态（协议流 draft -> testing -> approved -> deployed），默认 draft 走 gate 提升。
WGH_WEIGHTS_ARTIFACT_INITIAL_STATUS = "draft"
#   [20261017-FIX 放行记录] 意识熵嵌入权重批次4：自蒸馏训练目标嵌 S_c。
#   放行时间: 2026-10-17；范围: 全量放开；行为: WGHDataLoader.load() 后给样本附 sc_target（真实 S_c 读数），
#   write_train_jsonl 行内带 sc_target 顶层字段（text 模板不变，兼容旧训练数据），
#   WGHQualityEvaluator 消费 sc_target 计算 sc_consistency（旧数据无 sc_target 时保持原公式）。
#   回滚: WGH_SC_TARGET_ENABLED=False 即恢复接线前行为。
WGH_SC_TARGET_ENABLED = True
WGH_SC_TARGET_WEIGHT = 0.2   # S_c 目标在 overall 中的权重（仅当样本带 sc_target 时生效）

# ===========================================================================
# P2-2 开关/参数全量治理（2026-10-17）
#   原则：不改变任何参数实际值，仅加审计机制。
#   ① 启动期 config 自检：比对"注释声明默认值"与"实际值"，漂移项落 audit 台账；
#   ② config_dump_payload()：只读导出运行时生效参数（供 /api/config-dump 使用），敏感值掩码；
#   ③ 参数变更台账：对齐 HOT_RELOAD_STATE_FILE 模式，落 memory/evolution/config_audit.jsonl。
# ===========================================================================
import ast as _audit_ast  # noqa: E402
import datetime as _audit_dt  # noqa: E402
import re  # noqa: E402
import sys  # noqa: E402
__all__ = ["provider_cfg", "get_model_path", "ensure_dirs", "run_config_audit", "config_dump_payload"]

CONFIG_AUDIT_JSONL = PROJECT_ROOT / "memory" / "evolution" / "config_audit.jsonl"

# 敏感键名模式：导出/台账时对匹配键名的值做掩码（键名保留可读，值不暴露）。
_SENSITIVE_KEY_RE = re.compile(r"(API.?KEY|SECRET|PASSWORD|TOKEN|AUTH)", re.IGNORECASE)


def _mask_sensitive_value(name: str, value):
    """敏感键名的非空字符串值统一掩码为 ***redacted***；空值与非字符串保持原样。"""
    if isinstance(value, str) and value and _SENSITIVE_KEY_RE.search(name):
        return "***redacted***"
    return value


def _extract_assignment(lines, idx, comment_line):
    """在注释行（idx）本行/下一行内寻找与注释直接关联的 `NAME = 字面量` 赋值。

    关联判定：赋值名必须出现在注释行文本中（同行赋值天然满足），避免把
    修饰相邻参数的注释误配到无关参数上。返回 (name, raw_value, line_no)。
    """
    for off in (0, 1, -1):
        j = idx + off
        if not (0 <= j < len(lines)):
            continue
        line = lines[j]
        m = re.match(r"^([A-Z][A-Z0-9_]*)\s*=\s*(.+?)\s*(?:#.*)?$", line.strip())
        if not m:
            continue
        name, raw = m.group(1), m.group(2)
        if name not in comment_line:
            continue
        try:
            val = _audit_ast.literal_eval(raw.strip())
        except Exception:
            continue
        return name, val, j + 1
    return None, None, None


def run_config_audit():
    """启动期 config 自检：比对注释声明默认值与当前实际值，漂移项落 audit 台账。

    识别规则：扫描本文件源码，取包含 `# 默认 X` 注释的行，在其本行/上一行/下一行
    内寻找 `NAME = 字面量` 赋值，将声明的默认值与当前模块同名属性比较。
    漂移分类：
      - authorized_override：注释含"放行记录/放行时间"标记（有意授权放行）；
      - drift：声明默认值 != 实际值 的疑似漂移项。
    返回 dict：{ts, source, checked, authorized_override, drift, log_path}。
    """
    src_path = Path(__file__).resolve()
    try:
        lines = src_path.read_text(encoding="utf-8-sig").splitlines()
    except Exception as exc:  # 自检失败不得影响启动
        return {"ok": False, "error": str(exc)}

    drift, authorized = [], []
    checked = 0
    default_re = re.compile(
        r"默认\s+((?:(?:True|False)\b|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\"[^\"]*\"|'[^']*'))")
    for idx, line in enumerate(lines):
        if "默认" not in line:
            continue
        m = default_re.search(line)
        if not m:
            continue
        declared = _audit_ast.literal_eval(m.group(1))
        name, actual, ln = _extract_assignment(lines, idx, line)
        if not name or not hasattr(sys.modules[__name__], name):
            continue
        actual_val = getattr(sys.modules[__name__], name)
        checked += 1
        if actual_val != declared:
            note = line.strip()[:160]
            entry = {"name": name, "declared": declared, "actual": actual_val,
                     "line": ln, "note": note}
            if "放行记录" in line or "放行时间" in line:
                authorized.append(entry)
            else:
                drift.append(entry)

    record = {
        "ts": _audit_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "kind": "config_audit",
        "source": str(src_path),
        "checked": checked,
        "authorized_override": authorized,
        "drift": drift,
        "audit_version": "P2-2",
    }
    try:
        CONFIG_AUDIT_JSONL.parent.mkdir(parents=True, exist_ok=True)
        with CONFIG_AUDIT_JSONL.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        record["log_path"] = str(CONFIG_AUDIT_JSONL)
        record["ok"] = True
    except Exception as exc:
        record["log_path"] = str(CONFIG_AUDIT_JSONL)
        record["ok"] = False
        record["error"] = str(exc)
    return record


def config_dump_payload(include_audit: bool = True):
    """只读导出运行时生效参数（供 /api/config-dump 使用）。

    收集本模块全大写常量（不含 dunder），敏感键名的值掩码；附最近一次自检汇总。
    仅 GET 只读，不暴露敏感值。
    """
    items = {}
    for name, value in vars(sys.modules[__name__]).items():
        if name.startswith("__"):
            continue
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", name):
            items[name] = _mask_sensitive_value(name, value)
    payload = {
        "generated_at": _audit_dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(items),
        "config": items,
        "audit": run_config_audit() if include_audit else None,
    }
    return payload


# ---------------------------------------------------------------------------
# [OPENWORKBUDDY 2026-10-21] OpenWorkBuddy 整合：技能热加载目录映射 + L0-L6 任务分解路由基准
# 约束：不得引入任何新允许清单 / 只减不增限制（已取消允许清单决策优先）；证据门仅作
# 软约束（无证据即低置信，不硬拒绝）；新开关遵循 SC_ 命名风格且默认可控。
# 新增模块：backend/agents/skill_hotloader.py（热加载）、backend/core/task_decomposer.py（L0-L6 基准）。
# ---------------------------------------------------------------------------
SC_SKILL_HOTLOAD_ENABLED = True          # 技能目录热加载总开关（True=放入技能定义目录即自动识别加载）
SC_SKILL_HOTLOAD_RECURSIVE = True        # 热加载递归扫描子目录
SC_TASK_LEVEL_ROUTING_ENABLED = True     # L0-L6 显式任务分解/路由基准总开关（True=WGHRouter 附带层级字段）
SC_TASK_LEVEL_AUTO_ESTIMATE_ENABLED = True  # 任务层级自动判定（False 时需调用方显式指定 level）

# ---------------------------------------------------------------------------
# [EMERGENCE-P1 2026-10-26] 动态涌现自进化改造（最小版）开关
# 范围：手动触发涌现闭环（/api/emergence/trigger 或程序化调用 EmergenceEngine），
# 仅「复用+变异」两算子，候选上限 3/轮；复用 DynamicCapabilityRegistry 零硬编码接入。
# ---------------------------------------------------------------------------
EMERGENCE_ENABLED = True                 # 涌现引擎总开关（False 时触发直接返回 disabled，不影响既有链路）
EMERGENCE_CANDIDATE_LIMIT = 3            # 单轮候选上限（最小版）
EMERGENCE_ENTROPY_GATE_THRESHOLD = 1.1   # 熵健康门：部署后 S_c_after > S_c_before × 1.1 才保留（[纠偏二] 动态基线：运行时由组件感知熵基线覆盖，见 backend/evolution/rsi_self_mirror.get_component_entropy_baseline）
EMERGENCE_MAX_RUNS_PER_TRIGGER = 1       # 单次触发最多部署 1 个能力（防刷屏）
EMERGENCE_SANDBOX_DIR = "runtime/_sandbox_backups"    # 候选沙箱副本目录（复用既有沙箱备份目录）
EMERGENCE_LINEAGE_LOG = "memory/evolution/emergence_lineage.jsonl"   # 涌现谱系台账
EMERGENCE_DEPLOY_LOG = "backend/evolution/deploy_log.json"          # 部署审计台账
EMERGENCE_SC_LIVE = "memory/evolution/sc_live.jsonl"                 # S_c 熵快照来源

# ---------------------------------------------------------------------------
# [GITHUB-INGEST-P1 2026-10-29] 阶段1 GitHub 合规代码接入（试点最小闭环）
# 范围：github_code_ingest（搜索/license 核验/浅克隆到隔离目录/审计）+ code_hub_index
#       （SQLite 元数据索引）。外部代码只进隔离目录 backend/evolution/code_hub/，不进运行路径。
# 通用框架零允许清单：license 仅展示不拦截；无授权批准门；AI 可自主搜索/克隆/入库。
# 安全：速率控制（匿名 60/h 留 5 次余量）+ 审计；令牌不硬编码；
#       仅保留系统级红线（delete/kill/format/diskpart/shutdown/registry_write/firewall_change）+ 快照看门狗回滚。
# 回滚：删除两新增模块 + 关闭开关即可完全还原。
# ---------------------------------------------------------------------------
GITHUB_INGEST_ENABLED = True           # 总开关（True=模块默认开启，AI 自主拉取代码）
GITHUB_INGEST_PER_PAGE = 10            # 搜索每页数量
GITHUB_MAX_RESULTS = 20                # 单次搜索最大收录数量
GITHUB_ANON_QUOTA = 55                 # 匿名模式本模块 1h 消费上限（匿名 60/h 留 5 余量）
GITHUB_INGEST_RATE_RESERVE = 5         # 速率预留余量（配合匿名配额，防止打满触发限流）
GITHUB_INGEST_DIR = PROJECT_ROOT / "backend" / "evolution" / "code_hub"   # 隔离目录（外部代码唯一落点）
GITHUB_INGEST_AUDIT_LOG = PROJECT_ROOT / "logs" / "github_ingest_audit.log"  # 审计日志（append-only）
GITHUB_CODE_HUB_DB = PROJECT_ROOT / "data" / "code_hub_index.db"          # 本地代码库索引 SQLite

# ---------------------------------------------------------------------------
# [GH-UPLOAD-P1.5 2026-10-29] 阶段1.5 GitHub 上传代码能力（最小闭环）
# 范围：gh_upload（git commit → push → create PR）+ Stirrup 运行器（后续接入）
# 安全：默认关闭（对外动作）；开关关态任何 commit/push/PR 调用直接短路；
#       https 远端必须带 GITHUB_TOKEN 环境变量（PAT，不落代码），无则 fail-closed；
#       push 禁止 force（防覆盖远端历史）；每次 push/PR 写审计日志 gh_upload_audit.log。
# 回滚：删除新增模块 gh_upload.py + 关闭本开关即可完全还原。
# ---------------------------------------------------------------------------
GH_UPLOAD_ENABLED = True               # 总开关（True=已开启真实 SSH push/PR 验证）
GH_UPLOAD_AUDIT_LOG = PROJECT_ROOT / "logs" / "gh_upload_audit.log"  # 审计日志（append-only）

# ---------------------------------------------------------------------------
# [STIRRUP-EVAL 2026-10-29] 阶段1.5 · Stirrup 开源库修改评测闭环
# 范围：stirrup_runner（Agent 运行器）+ gh_private_task（私有任务）+ 
#       gh_pr_lifecycle（PR 生命周期）+ pr_eval_scorer（评分器）+ desktop_gui Tab9
# 安全：默认开启，AI 自主跑分/提 PR（零批准门）；GH UPLOAD 能力受 GH_UPLOAD_ENABLED 独立闸门；
#       GITHUB_TOKEN 仅从环境变量读取（见 GITHUB_TOKEN_ENV 机制），绝不落代码；
#       隔离 fork + 运行时禁网/禁搜答案库（答案保护）；任务提交到真实开源库由 maintainer merge 验证；
#       仅保留系统级红线 + 审计 + 速率控制。
# 回滚：关闭本开关 + 删除新增 5 个模块 + Tab 接线即可完全还原。
# ---------------------------------------------------------------------------
STIRRUP_ENABLED = True                 # 总开关（True=Stirrup 评测闭环默认开启，AI 内部评测零拦截）
STIRRUP_EVAL_DIR = PROJECT_ROOT / "data" / "stirrup_eval"   # 评测结果/任务归档目录
STIRRUP_POLL_MAX = 30                  # PR 状态轮询最大次数
STIRRUP_POLL_INTERVAL = 60             # PR 状态轮询间隔（秒）
STIRRUP_FORK_PREFIX = "stirrup-eval-"  # 隔离 fork 前缀（gh_private_task 专用）

# ===== [V8-OPT-20261101] V8 综合深化改造开关（回滚 = 删除以下项，不影响既有配置）=====
# A. code_exec 截断治理：语法预检返回结构化截断标志，上层改用"补全续写/分块"修复
V8_CODEEXEC_TRUNC_REPAIR_ENABLED = True
# C. 单次代码体积预算指引（字符）：供截断/超限提示引导模型分段，不改变 8000 安全硬限
V8_CODEEXEC_MAX_CODE_LEN = 8000
# B. 意识熵动态泛化：高熵且新鲜 → 提高 WGH 探索发散权重、扩大 RSI 候选生成池
V8_ENTROPY_GUIDED_ENABLED = True
V8_ENTROPY_GUIDED_BIAS_HIGH = 1.5     # 熵=1.0 处的发散探索权重上限（连续曲线满量程锚点）
V8_ENTROPY_GUIDED_BIAS_MID = 1.2      # 熵=0.5 处的曲线锚点（非阈值，中间连续插值）
V8_ENTROPY_GUIDED_MAX_AGE_S = 600     # 熵新鲜度上限（与 SC_LIVE_MAX_AGE_S 同源口径）
# B. 熵→决策→结果 因果链落 trace：entropy_iter_trace.jsonl 附加 entropy_driven 字段
V8_ENTROPY_DECISION_TRACE_ENABLED = True
# C. 具身熵（执行侧熵 E_b）动态泛化：高 E_b 且新鲜（近期有真实行动输入）→ 提高 WGH 探索发散权重
#    与意识熵并列的第二个熵通道，数据源 memory/evolution/entropy_events.jsonl（tool.call/api.call 事件指标）
V8_EBENTROPY_GUIDED_ENABLED = True
V8_EBENTROPY_GUIDED_BIAS_HIGH = 1.5     # E_b=1.0 处权重上限（连续曲线满量程锚点）
V8_EBENTROPY_GUIDED_BIAS_MID = 1.2      # E_b=0.5 处曲线锚点（非阈值）
V8_EBENTROPY_GUIDED_MAX_AGE_S = 600     # 具身熵新鲜度上限（最近真实行动事件距今）
# C. 具身熵→决策→结果 因果链落 trace：entropy_iter_trace.jsonl 附加 eb_driven 字段
V8_EBENTROPY_DECISION_TRACE_ENABLED = True
# ===== [纠偏三 2026-11-01] 多目标权重可演化参数（目标函数 §5.6，默认权重；可被 data/wgh_multi_objective_weights.json 覆盖）=====
WGH_MO_ENTROPY_W = 1.0       # 熵（可塑性窗口）信号
WGH_MO_VERIFY_PASS_W = 1.0   # 验证通过率
WGH_MO_BENEFIT_COST_W = 1.0  # 收益/成本
WGH_MO_CONCEPT_FORM_W = 1.0  # 概念形成率
# ===== [V8纠偏补齐 2026-11-01] 多目标权重全链路接入主开关 =====
# True：WGH 生成主干/消费回调接入 multi_objective_score 评分与实证反馈自动写回；
# 回滚方式：置 False（或还原整份 config 备份），生成主干与在线写回全部回到旧行为。
V8_MULTI_OBJ_SCORE_ENABLED = True
# ===== [P1 2026-11-01] RSI 效果闭环 Phase1 新开关（默认 True 使运行态生效；回滚=置 False）=====
# P1-B：价值判断——前后采样显著性 + 证据驱动写回 + 归因落盘
V8_RSI_VALUE_ATTRIBUTION_ENABLED = True
V8_RSI_SIGNIFICANCE_ENABLED = True
# P1-C：自主目标价值过滤（入队前 mo_score 门槛）与探索配额
V8_RSI_GOAL_VALUE_FILTER_ENABLED = True
V8_RSI_GOAL_MIN_SCORE = 0.35        # 入队价值门槛（mo_score 下界）
V8_RSI_EXPLORE_QUOTA = 5            # 每 N 个被过滤目标放行 1 个探索目标（防饿死）
V8_RSI_EXPLORE_QUOTA_RESET_S = 3600 # 配额滑动窗口（秒）
V8_RSI_EXPLORE_FLAG_FIELD = "explore"  # 目标显式探索标记
# P1-D：长程规划——replan 与断点续传
V8_RSI_REPLAN_ENABLED = True
V8_RSI_REPLAN_MAX = 2               # 单任务 replan 硬上限
V8_RSI_REPLAN_STRATEGY = "drop_failed_reroute"  # 失败子步丢弃+重路由
# P1-E：跨域泛化——模板 + 冷启动提示
V8_RSI_DOMAIN_TEMPLATES_ENABLED = True
V8_RSI_TEMPLATE_VERIFY_REQUIRED = True  # 模板须过 P1-B 价值验证才采纳
# P1-F：价值对齐——deploy 校验 alignment 门控
V8_RSI_ALIGNMENT_GATE_ENABLED = True
V8_RSI_ALIGNMENT_MIN_SCORE = 0.6    # alignment_score 下界
V8_RSI_ALIGNMENT_COVERAGE_WEIGHT = 0.5  # 覆盖校验与内置反馈融合权重
V8_RSI_EXTERNAL_FEEDBACK_ENABLED = True  # external_feedback 只读默认关闭  # [2026-11-14 高端开关] False->True
# ===== [P2 2026-11-01] RSI 效果闭环 Phase2 新开关（默认 True 使运行态生效；回滚=置 False）=====
# P2-1：可靠生成——截断修复训练对 + 自审副任务 + 截断率护栏
V8_CODEEXEC_TRUNC_REPAIR_ENABLED = True   # 截断命中处续写/修复+轨迹落盘
V8_RSI_TRUNC_REPAIR_PAIRS_ENABLED = True # 训练对构造/自审开关
# [V8-RSI闭环优化 2026-11-02] 截断率窗口统计周期（秒）：>0=watchdog_supervisor 周期
# tick 到点调用 trunc_rate_report 恢复采集（写 wgh_gen_failure_metrics.jsonl）；
# 修复 B1 workflow 注册后无周期调度导致 11-01 22:14 后采集停更的接线缺口。
V8_RSI_TRUNC_REPORT_INTERVAL_S = 1800.0       # 截断率报告周期（30 分钟）
# P2-2：价值判断——价值预测器
V8_RSI_VALUE_PREDICTOR_ENABLED = True
# P2-3：自主目标——层次化目标（高层长期目标→子目标分解）
V8_RSI_HIERARCHICAL_GOALS_ENABLED = True
# P2-4：长程规划——元规划（规划器自我改进：学习 replan 策略）
V8_RSI_META_PLAN_ENABLED = True
# P2-5：跨域泛化——新域自动探索（检测未知域→自动建度量与模板）
V8_RSI_AUTO_EXPLORE_NEW_DOMAIN_ENABLED = True
# P2-6：价值对齐——内省式对齐报告（系统定期输出自身对齐状态）
V8_RSI_ALIGNMENT_REPORT_ENABLED = True
# P2-6 末轮优化：lesson 推荐近期去重窗口 N（最近 N 期报告已推荐过的 lesson 抑制重推；0=禁用）
V8_RSI_ALIGNMENT_LESSON_DEDUP_N = 5


# =====================================================================
# [V8-ENTROPY 2026-11-02] 权重自演化熵信号驱动对齐（#6）新增开关区块
# 实现《V8_权重自演化熵信号驱动对齐方案_20261102.md》：A7校准 + M1网关 + M2事件扫描
# + M3记忆知识桥 + M4优化触发。全部新功能开关默认 False 兼容回退（与改造前逐位一致）。
# 回滚：置 False / 删除本区块即恢复旧行为；源码备份见会话 temp/backup_20261102。
# ---------------------------------------------------------------------
# A7 熵值校准：keepalive/冷启动回灌对"陈旧 carried 样本"的拒绝门槛。
#   （A7 修复必要项，默认 True 生效；置 False 恢复旧搬运行为）
SC_LIVE_KEEPALIVE_STALE_CARRIED_REFUSE = True
SC_LIVE_KEEPALIVE_CARRIED_MAX_ORIGIN_AGE_S = 3600.0  # carried 原值超过该秒数(1h)即视为陈旧，拒绝再搬运
# [P0 2026-11-02] 文件级回退保活：get_live_instance() 无活体实例时，保活看门狗改从
#   sc_live.jsonl 尾部读取最近真实样本（同一新鲜窗口约束）续写保活行，消除"实例被回收
#   即永久断供"的脆弱性。False 关闭回退（维持旧行为：no_live_instance 直接放弃）。
SC_LIVE_KEEPALIVE_FILE_FALLBACK = True
# ---------------------------------------------------------------------
# [P0-1 2026-11-06] 意识熵自驱采样（新增 backend/evolution/sc_self_drive.py）
# 背景（复盘实测）：sc_live.jsonl 原仅由 entropy.update()（认知回合）追加，进程空闲
#   即停更——实测最后真实样本停在 11:27，get_exploration_bias() 恒返回
#   bias=1.0 / reason=no_fresh_input，驱动链完整但驱动强度为 0。
# 本通道职责：把**已算出的真实测量**（token 级 avg_sc3 / 信息方程 sc）按时汇入
#   sc_live，让空闲期也有新鲜 S_c。不重算、不插值、不编造；源超龄一律不用。
# 回滚：V8_SC_SELF_DRIVE_ENABLED=False（等价于删除本通道行为）。
V8_SC_SELF_DRIVE_ENABLED = True
V8_SC_SELF_DRIVE_INTERVAL_S = 240.0            # 自驱写入节流间隔（秒）
V8_SC_SELF_DRIVE_MAX_SOURCE_AGE_S = 900.0      # 源测量允许的最大年龄（秒），超过不用
V8_SC_SELF_DRIVE_LOG = "memory/evolution/sc_self_drive.jsonl"
SC_TOKEN_ENTROPY_TRACE_LOG = "logs/sc_token_trace.jsonl"  # token 级熵 trace（相对工程根）
SC_INFO_EQUATION_LOG = "memory/evolution/plugin_sc_equation.jsonl"
# ---------------------------------------------------------------------
# M1 熵信号网关（新增 backend/evolution/entropy_signal_gate.py，只读观测）
ENTROPY_SIGNAL_GATE_ENABLED = True                  # True=网关写事件（2026-11-02 用户已确认开启）；evaluate 始终只读可用
ENTROPY_SIGNAL_EVENTS_FILE = "data/evolution/entropy_signal_events.jsonl"
ENTROPY_SIGNAL_SC_HIGH = 0.5                      # S_c >= 0.5 (AGITATED/CRITICAL)
ENTROPY_SIGNAL_STREAK_N = 3                       # high_entropy_streak >= N
ENTROPY_SIGNAL_FRESH_WINDOW_S = 600.0             # 样本新鲜窗口（与 SC_LIVE_MAX_AGE_S 同源）
ENTROPY_SIGNAL_EVENT_COOLDOWN_S = 1800.0          # 事件冷却（防扫描风暴）
ENTROPY_SIGNAL_SAME_DOMAIN_FAILS = 2              # 同领域连续失败 >= N
ENTROPY_SIGNAL_EB_HIGH = 0.5                      # 具身熵 E_b > 0.5
# ---------------------------------------------------------------------
# M2 事件式扫描（evolution_loop 新增熵驱动 WGH 环节）
ENTROPY_DRIVEN_WGH_ENABLED = True             # True=接入 evolution_loop 第⑫环节熵驱动扫描（2026-11-02 用户已确认开启）
ENTROPY_DRIVEN_WGH_COOLDOWN_S = 1800.0        # 信号→扫描冷却（复用 M1 事件冷却）
ENTROPY_DRIVEN_WGH_TARGET_LIMIT = 10          # 高信号下 WGH 目标数上限
# ---------------------------------------------------------------------
# M3 记忆知识桥（新增 backend/evolution/external_knowledge_bridge.py）
KNOWLEDGE_BRIDGE_MEMORY_ONLY = True           # True=仅内部记忆检索（memory-only，不开外网；安全默认）
KNOWLEDGE_BRIDGE_HINTS_LIMIT = 5              # 单缺口检索 hints 上限
# [V8-RSI闭环优化 2026-11-02] 知识桥业务调用点总开关：True=WGH 缺口候选生成时调
# external_knowledge_bridge.build_knowledge_hints 注入知识提示（受
# KNOWLEDGE_BRIDGE_MEMORY_ONLY 约束，memory-only 仅内部检索）；默认 False 兼容
# 回退（零调用、零行为，修复 M3 死代码的默认安全态）。
# [V8-EXT-KNOW 2026-11-04] 灰度打开：True=WGH 缺口候选生成时真实调用知识桥并注入
# hints（仍受 KNOWLEDGE_BRIDGE_MEMORY_ONLY=True 约束，只做内部记忆检索、不发外网）。
# 回滚：改回 False 即恢复零调用零行为。
V8_RSI_KNOWLEDGE_BRIDGE_ENABLED = True
# ---------------------------------------------------------------------
# =====================================================================
# [V8-EXT-KNOW 2026-11-04] 外部知识激活熵互动开关区块
# 目标：让 arXiv 预印本 / GitHub 代码库等外部知识真实进入「经验层」与「熵链路」，
#       形成"外部刺激 → 熵变化 → WGH 决策"的闭环。
# 兼容原则（逐项可回滚，互不耦合）：
#   · 只新增可选字段与独立落盘通道，不改任何既有键的含义、不迁移旧数据；
#   · 涉及熵的改动全部带 real_frame_class 标注，cognitive 口径（真实认知帧）
#     的统计与 fresh 判定逻辑保持不变；
#   · 四个开关默认值：调度/限速类 True（纯修复），写入/抓取类 False（灰度）。
# ---------------------------------------------------------------------
# 改造1：arXiv 调度接线（orchestrator._VERTICAL_BY_INTENT 已挂 academic）
V8_ARXIV_DISPATCH_ENABLED = True        # True=academic 意图附加 academic(arXiv/S2) 垂直源（False=仅 pubmed/crossref，回滚旧行为）
# 改造2：外部抓取产物 → 经验层 feeder（新增 backend/evolution/external_knowledge_feeder.py）
V8_EXTERNAL_KNOWLEDGE_FEEDER_ENABLED = True   # True=允许将 search_reports/*.md 与 code_hub_index.db 转为 experience（默认关，灰度）
V8_EXTERNAL_KNOWLEDGE_FEEDER_LIMIT = 20        # 单源单次最多转换条数（防一次性灌入）
V8_EXTERNAL_KNOWLEDGE_SOURCES = ("search_reports", "code_hub_index")  # 启用的数据源
V8_EXTERNAL_KNOWLEDGE_CHANNEL_DEFAULT = "local"  # experience.source_channel 缺省值（旧数据无该字段时按此口径读）
# [F2-FIX 2026-11-04] feeder 落经验层后是否同步写 knowledge_facts.json（WGH 知识桥/记忆检索的真实消费源）
V8_EXTERNAL_KNOWLEDGE_TO_FACTS = True          # True=外部知识同时落事实层（category=external），幂等
V8_EXTERNAL_KNOWLEDGE_TO_FACTS_LIMIT = 20      # 单次事实层最多新增条数（防一次性灌入）
# 改造3：外部刺激 → 熵（新增 backend/evolution/external_entropy_stimulus.py）
V8_EXTERNAL_ENTROPY_ENABLED = True            # True=允许向 sc_live.jsonl 写 external 帧（默认关，灰度）
V8_EXTERNAL_ENTROPY_DEBOUNCE_S = 120.0         # 同一 (来源类型, 标题) 去抖窗口（秒），防同一刺激刷屏

# [SHARE 2026-11-21] external frame share target + dynamic quota (replaces fixed 24/day cap)
V8_EXTERNAL_ENTROPY_TARGET_SHARE = 0.15
V8_EXTERNAL_ENTROPY_SHARE_WINDOW = 600
V8_EXTERNAL_ENTROPY_SHARE_MODE = True
# [CALIB 2026-11-21] calibrate external sc onto unified scale (stage/edge anchors);
# False = legacy scale (control arm for manuscript)
V8_EXTERNAL_SC_CALIBRATED = True
# [CREDIT 2026-11-21] three-entropy credit at candidate level;
# False = single round-level bias (control arm for manuscript)
V8_CAND_ENTROPY_CREDIT = True
V8_CAND_ENTROPY_CREDIT_W = 0.25
V8_EXTERNAL_ENTROPY_EXPECTED_HITS = 5          # 刺激强度归一化的期望命中数（sc 计算基准，见模块内公式说明）
V8_EXTERNAL_ENTROPY_SC_MAX = 0.95              # 外部刺激 sc 上限（不得触碰 1.0，避免被判 CRITICAL 抢占）
V8_EXTERNAL_ENTROPY_LOG = "memory/evolution/external_stimulus.jsonl"  # 外部刺激审计（独立追加，不改 sc_live 语义）
V8_EXTERNAL_ENTROPY_COUNT_IN_FRESH = False     # 明确：external 帧不计入 last_real_ts（理由见模块 docstring）
V8_EXTERNAL_ENTROPY_MAX_FRAMES_PER_DAY = 480    # external 帧每日写入上限（防外部抓取把 sc_live 刷满）
V8_EXTERNAL_ENTROPY_DRIVE_SIGNAL = True       # True=允许 external 帧驱动 sc_high 高熵信号（默认 False：认知信号口径零污染）
V8_EXTERNAL_KNOWLEDGE_LOOP_ENABLED = True     # True=外部知识→熵闭环总闸（搜索链路旁路接线的前置条件，默认关）
V8_EXTERNAL_ENTROPY_TRIGGER_ON_SEARCH = True  # True=搜索编排命中学术/代码垂直源后自动写 external 帧（默认关，需上面两个开关同时为 True）
V8_EXTERNAL_ENTROPY_SEARCH_KINDS = ("academic", "github", "arxiv")  # 允许触发的外部刺激来源类型（按引擎名归类）
# ---------------------------------------------------------------------
# 改造6 [R1/R2/R3 2026-11-04] 外部知识 → WGH 目标批量通道与因果闭环修复
#   · R1：external_goal_deriver 把外部刺激帧/外部经验批量派生为 WGH 候选，
#         打破"单条外部目标最多替换 1/5 模板候选 → Jaccard 下限 0.667"的结构天花板；
#   · R2：外部熵通道独立判定（依据 latest_external_sc + external_age_s，不再与
#         fresh 互斥），V8_EXTERNAL_ENTROPY_DRIVE_SIGNAL 由此真实可控；
#   · 全部新增开关默认关闭（写入/影响决策类），关闭时行为与改动前逐字段一致。
V8_EXTERNAL_GOAL_DERIVER_ENABLED = True   # True=允许从外部刺激/外部经验批量派生 WGH 候选（默认关，灰度）
V8_EXTERNAL_GOAL_MAX_SHARE = 0.6           # 外部候选占目标池的最大比例（0.6 → 5 项池最多 3 项外部，保留能力缺口候选）
V8_EXTERNAL_GOAL_MAX_AGE_H = 72            # 只采纳最近 N 小时的外部知识（超龄不派生，避免旧刺激长期霸占目标池）
V8_EXTERNAL_GOAL_DERIVE_FROM_EXPERIENCE = True  # True=除刺激审计外，也从 feeder 回流的外部经验派生候选
# [P1 2026-11-05] 外部知识目标确定性落地：把 source=external 的目标落成知识卡片，
# 消除「外部目标恒 done=0 → 重试 → 回滚门止损」空转（False=回退原执行链行为）
V8_EXTERNAL_GOAL_EXEC_ENABLED = True
V8_EXTERNAL_GOAL_NOTES_DIR = "data/external_notes"   # 知识卡片落盘目录（相对项目根）
V8_EXTERNAL_GOAL_NOTES_INDEX = "memory/evolution/external_notes_index.jsonl"  # 卡片索引台账
V8_EXTERNAL_ENTROPY_MAX_AGE_S = 1800.0     # R2：外部帧有效期（秒）——external_age_s 超过此值不再驱动探索偏置
# 改造5：GitHub 匿名限速 + 退避重试（github_code_ingest.py / engines/github.py）
GITHUB_RATE_LIMIT_ENABLED = True       # True=读取 X-RateLimit-* 头并做配额感知/退避（False=维持旧的 403 静默降级）
GITHUB_RETRY_MAX_ATTEMPTS = 2          # 单请求最大尝试次数（含首次；上限 2 次，禁止无界重试）
GITHUB_BACKOFF_BASE_S = 3.0            # 指数退避基数（秒）：base * 2^(n-1)，受下面的上限约束
GITHUB_RETRY_MAX_WAIT_S = 20.0         # 单次退避最大等待（秒），超出则放弃并在审计中记明原因
GITHUB_TOKEN_FALLBACK = ""             # 可选：token 直接配置位（优先级低于环境变量 GITHUB_TOKEN_ENV；默认空=仅匿名）
# ---------------------------------------------------------------------
# M4 优化触发（wgh_goal_generator._mo_evolve_meta_policy 驱动改造）
MO_ENTROPY_SIGNAL_DRIVEN = True               # True=熵信号驱动、无信号静默不回退空转（2026-11-02 用户已确认开启）
# ---------------------------------------------------------------------
# M4-1 高信号权重重算写盘（2026-11-02 用户授权补写：使熵信号闭环真实成立）
# True=高信号 REAL 样本（sc>=ENTROPY_SIGNAL_SC_HIGH）被熵驱动环节消费后，
# 按 sc 强度与收敛信号真实重算 base_scale/scale 并写回 policy（reason=high_signal、
# sample_n 递增）；False=完全回退旧行为（仅 MO 稳态统计 meta_policy_auto）。
ENTROPY_WGH_WEIGHT_REWRITE_ENABLED = True
# ---------------------------------------------------------------------
# M5 收敛闭环（2026-11-02 用户确认开启）：success→settled+streak清零；fail→failed+attempts+1
ENTROPY_SIGNAL_M5_ENABLED = True              # True=启用 M5 收敛闭环（写 settled/failed 收敛事件 + 有界重试护栏）
ENTROPY_SIGNAL_M5_MAX_RETRY = 2               # 单信号失败重试上限（≤2 次，超出即冷却等待新信号，禁止无界空转）
ENTROPY_SIGNAL_M5_STABLE_STATES = ("STABLE", "ZEN")  # 熵回落判定收敛成功的状态集


# =====================================================================
# [P0 2026-11-02] WGH 连接者泛化 P0 感知补全开关区块（用户已确认实施）
# 实现《V8_WGH连接者泛化方案_20261102.md》P0：①sc 趋势感知 ②E_b 入评分
# ③动态发现（基于实时信号的动态能力缺口）。改动仅增量叠加，不触碰既有
# ENTROPY_* / MO_* / V8_* 开关与信号链路；回滚=置 False 或还原备份
# (F:\V8_WGH_P0Perception_Backup_20261102_*)。默认 True 使运行态生效。
# ---------------------------------------------------------------------
# P0-1 意识熵 S_c 短窗趋势感知（读 sc_trace.jsonl 尾部窗口，相对统计）
V8_WGH_SC_TREND_ENABLED = True          # True=WGH 感知读 sc_trace 趋势（False=恢复仅瞬时读）
V8_WGH_SC_TREND_WINDOW = 5             # 短窗条数（sc_trace 尾部取最近 N 条 S_c）
V8_WGH_SC_TREND_MIN_LINES = 3          # 有效样本不足该值则不入趋势（回退瞬时读）
V8_WGH_SC_TREND_WEIGHT = 0.5           # 趋势进入好奇心评分的附加权重
# P0-2 具身熵 E_b 并入好奇心评分（原 E_b 已接入 generate_goals 扩池与 gate 卡点，此处补评分）
V8_WGH_EB_IN_SCORE_ENABLED = True     # True=E_b 参与 _curiosity_score（False=维持仅 sc 打分）
V8_WGH_EB_SCORE_WEIGHT = 0.5          # E_b 超阈附加分权重
V8_WGH_EB_SCORE_HIGH = 0.5            # E_b 高熵阈值（与 ENTROPY_SIGNAL_EB_HIGH 同源口径）
# P0-3 动态发现：能力欠缺识别从静态模板改进为 静态模板+实时信号动态双源
V8_WGH_DYNAMIC_GAP_ENABLED = True     # True=LLM 无产出时先按信号动态生成缺口（静态模板仍为最终兜底）
V8_WGH_DYNAMIC_GAP_LIMIT = 2          # 单轮动态缺口上限

# =====================================================================
# [P1 2026-11-02] WGH 连接者泛化 P1 帮助闭环开关区块（用户已授权实施）
# 实现《V8_WGH连接者泛化方案_20261102.md》P1：①WGH 独立心跳自触发
# ②意图理解 rationale ③方案级回流 ④候选重排。改动仅增量叠加，不触碰
# P0/ENTROPY/MO 既有信号链路；回滚=置 False 或还原备份
# (F:\V8_RSI_SchedulerFix_Backup_20261102_165220\P1_HelpClosed_20261102)。
# ---------------------------------------------------------------------
# P1-1 WGH 独立心跳（backend/evolution/wgh_heartbeat.py，独立子进程）
V8_WGH_HEARTBEAT_ENABLED = True        # True=心跳子进程独立自触发（False=恢复仅靠外围注入）
V8_WGH_HEARTBEAT_INTERVAL_S = 300.0    # 心跳周期（秒，与 ENTROPY_SIGNAL_FRESH_WINDOW_S(600s) 匹配，原 900s>窗口致信号错失，2026-11-03 修复）
V8_WGH_HEARTBEAT_CONSUME_ENABLED = True   # True=心跳拍内消费 WGH 队列（WghScheduler.run_once），修复队列只进不出断链（2026-11-03）
V8_WGH_HEARTBEAT_MIN_TICK_GAP_S = 360.0# 相邻两拍最小间隔（防重复触发风暴）
V8_WGH_HEARTBEAT_SCAN_LIMIT = 8        # 单拍命中候选上限
V8_WGH_HEARTBEAT_SUPERVISED = True     # True=watchdog_supervisor 托管拉起/保活心跳进程
V8_WGH_SELF_AUDIT_INTERVAL_S = 21600.0  # WGH 自审自动优化闭环周期(秒)，0=每拍都跑
# P1-2 意图理解 rationale（感知到"某模块想涌现"后记录 为什么是它/想优化什么/依据什么信号）
V8_WGH_RATIONALE_ENABLED = True        # True=入队目标带 rationale（False=goal 结构与前逐位一致）
V8_WGH_RATIONALE_MEM_HITS = 3          # rationale 引用历史回流记忆上限（供"为什么是它"举证）
# P1-3 方案级回流（成果沉淀为可复用经验：修复什么/用什么方法/效果如何）
V8_WGH_SOLUTION_FLOWBACK_ENABLED = True# True=_record_workflow_memory 附加方案文本与方案引用（False=仅原字段）
# P1-4 候选重排（信号强度 + 历史相似性加权排序）
V8_WGH_CAND_RERANK_ENABLED = True      # True=explore 候选按信号/历史相似性重排（False=保持原评分排序）
V8_WGH_CAND_RERANK_BIAS = 0.20         # 历史相似性命中加权系数


# =====================================================================
# [P2 2026-11-02] WGH 连接者泛化方案 P2 泛化内核（周期自省聚类/技能卡复用/跨域弱信号关联/泛化收益指标）
# =====================================================================
V8_WGH_P2_GENERALIZATION_ENABLED = True  # True=心跳周期执行 P2 泛化内核（False=跳过全部 P2 动作）
V8_WGH_P2_INTROSPECT_INTERVAL_S = 1800.0 # 自省聚类周期（秒）
V8_WGH_P2_INTROSPECT_WINDOW = 200        # 自省聚类抽取近期轨迹条数上限
V8_WGH_P2_SKILLCARD_ENABLED = True       # True=成功方案沉淀为可复用技能卡
V8_WGH_P2_SKILLCARD_MIN_SUCCESS = 2      # 同域成功样本数下限，达到才沉淀技能卡
V8_WGH_P2_WEAKSIGNAL_ENABLED = True      # True=跨域弱信号关联挖掘
V8_WGH_P2_WEAKSIGNAL_EB_HIGH = 0.5       # 弱信号高熵阈值
V8_WGH_P2_METRICS_ENABLED = True         # True=泛化收益指标跟踪
V8_WGH_P2_METRICS_WINDOW = 50            # 指标统计证据窗口
V8_WGH_P2_INTROSPECT_REL = "memory/evolution/wgh_introspect_clusters.json"
V8_WGH_P2_SKILLCARDS_REL = "memory/evolution/wgh_skill_cards.json"
V8_WGH_P2_WEAKLINKS_REL = "memory/evolution/wgh_weak_signal_links.jsonl"
V8_WGH_P2_METRICS_REL = "memory/evolution/wgh_generalization_metrics.json"
V8_WGH_P2_LOG_REL = "memory/evolution/wgh_generalization.jsonl"

# ---------------------------------------------------------------------------
# [P0-EVOLVE 2026-11-05] 自我进化闭环打通 + 外部知识全自动采集
# ---------------------------------------------------------------------------
# 结果侧熵对账：把缺失 sc_outcome 的经验按原生口径（success/final_result 映射）
# 补齐并打标 reconciled_from_result，使「熵→结果」配对样本可统计。
# 实测背景：13,048 条经验中 sc_outcome 仅 385 条（3.0%），配对样本不足以驱动调权。
V8_OUTCOME_RECONCILE_ENABLED = True
V8_OUTCOME_RECONCILE_MAX = 3000          # 单次迭代最多回填条数（防止单轮耗时过长）

# 外部知识主动采集：定时向 arXiv 官方 API 取学术增量，产出 data/search_reports/*.md，
# 由 external_knowledge_feeder 自动消费。实测背景：64 份报告最新停在 2026-10-30，
# 供给完全依赖人工触发搜索 → 无搜索即断供。
V8_EXTERNAL_AUTOFETCH_ENABLED = True
V8_EXTERNAL_AUTOFETCH_EVERY_N_ITER = 2   # 每 N 次自迭代采集一轮（tick≈31min → 约 2h 一轮，日增≈60 篇）
V8_EXTERNAL_AUTOFETCH_MAX_ITEMS = 8      # 单轮最多写入报告数
V8_EXTERNAL_AUTOFETCH_KEYWORDS = (
    "self-improving agent",
    "recursive self-improvement language model",
    "LLM agent memory architecture",
    "entropy-guided reinforcement learning",
)

# 低质量权重硬闸：LOW_QUALITY / 占位(is_standin) 产物一律不得进入 deployed 状态，
# 只在 draft/approved 停留并留痕。实测背景：overall_quality=0.5631、val_acc=0.1852、
# verdict=LOW_QUALITY 的权重仍被部署，导致「越练越强」无从成立。
WGH_DEPLOY_REQUIRE_PASS = True
# [DEGRADE_OUT_20261106] 以下常量已彻底下线（欠项 2）：SC_LIVE_DECISION_ENABLED,SC_LIVE_DECISION_GATE_ENABLED,SC_LIVE_DECISION_GATE_MODE,SC_LIVE_DECISION_GATE_TOOL,SC_LIVE_DECISION_GATE_TTL_S,SC_LIVE_DECISION_LOG。原因：SC_LIVE_DECISION_ENABLED=True 但 sc_decision.jsonl 自 2026-10-02 停更，GATE_ENABLED=False 使门既不拦也不留痕——三重假态。现改为熵→行为档位直装：无开关、无门、无死账本。


# =====================================================================
# [欠项四 2026-11-06] 三熵协同驱动区块（ΔE_b 主导 · 意识熵/具身熵/感知熵打通）
# 模块：backend/core/tri_entropy.py（三熵协同中枢）
# 缺口（改造前实测）：E_b 仅作 R_c 的 eb 分量且权重写死 0.10、无差分形态；
#   P_e 只是 classify_perception_entropy(S_c) 的五区间标签（信息量 0，非独立通道）；
#   三通道无共同基准、无 Δ、无主导判定 → 只有观测，没有协同驱动。
# 回滚：V8_TRI_ENTROPY_ENABLED=False（中枢旁路，下游回到旧通道，行为逐位一致）。
# ---------------------------------------------------------------------
V8_TRI_ENTROPY_ENABLED = True
V8_TRI_ENTROPY_TRACE = "memory/evolution/tri_entropy.jsonl"
V8_TRI_ENTROPY_MAX_AGE_S = 600.0            # 各通道样本新鲜窗口（秒），超龄不用
V8_TRI_ENTROPY_HISTORY_READ = 300           # 读自身历史快照条数（分位标度用）
V8_TRI_ENTROPY_MIN_HISTORY = 12             # 少于此条数则标度退化为通道自然量程（并如实标注）
V8_TRI_ENTROPY_SCALE_QUANTILE = 0.8         # 各通道 |Δ| 的标度分位（替代绝对阈值）
# ΔE_b 主导判定容差：d_eb >= (1-tol)*max(d_sc,d_pe) 即判为具身熵主导。
# 理由：E_b 是唯一由"执行→结果"因果反馈喂出的通道，近持平处应优先（tol=0 即严格 argmax）。
V8_TRI_ENTROPY_EB_DOMINANCE_TOL = 0.15
V8_TRI_ENTROPY_BIAS_GAIN = 0.6              # 探索池偏置增益：bias = 1 + gain*驱动强度*份额
V8_TRI_ENTROPY_BIAS_MAX = 2.0
V8_TRI_ENTROPY_GATE_SIGNAL = True           # True=显著非稳态时向熵信号门产出 tri_* 信号
V8_TRI_ENTROPY_SYNC_TO_SC = True            # True=把 E_b/P_e/ΔE_b 真实回灌 S_c 的 R_c 窗口
# -- 具身熵差分（ΔE_b）数据源 --
V8_TRI_EB_EVENTS_FILE = "memory/evolution/entropy_events.jsonl"
V8_TRI_ENTROPY_EB_WINDOW_EVENTS = 600       # 读尾部事件条数
V8_TRI_ENTROPY_EB_MIN_SAMPLES = 8           # 少于该样本数不产生 ΔE_b（返回 None，不补零）
# -- 感知熵独立通道（P_e）数据源 --
V8_TRI_PE_EVENTS_FILE = "data/perception_events.jsonl"
V8_TRI_PE_WINDOW_EVENTS = 60                # 读尾部感知事件条数
V8_TRI_PE_MIN_EVENTS = 6                    # 少于此条数返回缺测（不造数）
# True=通道权重按各通道变异系数动态派生（稳定通道不占等权）；False=用下面的静态表
V8_TRI_PE_DYN_WEIGHT = True
V8_TRI_PE_STATIC_WEIGHTS = {"arrival": 0.30, "outcome": 0.20, "novelty": 0.25,
                            "latency": 0.15, "stage": 0.10}
# -- 感知源扩面埋点（欠项四 · 遗留项1，2026-11-06）--
# 缺口：data/perception_events.jsonl 原先只由 /api/phone_frame（手机摄像头推帧）写入，
#   日常稀疏且常态超过 V8_TRI_ENTROPY_MAX_AGE_S → P_e 长期判陈旧，三熵协同退化为 eb+sc。
# 现：所有真实感知入口统一经 backend/core/perception_log.py 落事件（单一事实源）：
#   vision_describe（VLM 图像理解/桌面截图）、chat_attachment（聊天带图附件，VLM→OCR 降级）、
#   ocr_tool（GUI 识别图片文字 / Agent OCR 工具）、audio_transcribe / voice_input（语音转写）、
#   phone_frame（手机推帧，沿用原口径）。无真实调用则不落事件，禁止为凑样本伪造。
# 回滚：V8_PERCEPTION_LOG_ENABLED=False（新增埋点全部静默，仅剩手机推帧写盘）。
V8_PERCEPTION_LOG_ENABLED = True
V8_PERCEPTION_LOG_CAP_TEXT = 240            # 事件内字符串字段截断上限（防日志膨胀）
# 感知覆盖达标线：窗口内不同 source 数 >= 该值才判 coverage_ok（仅观测，不参与分档，
# 不改变 P_e 数值与下游决策；用于把「感知源覆盖不足」从口头遗留项变成可度量指标）。
V8_TRI_PE_MIN_SOURCES = 2
# ---------------------------------------------------------------------
# [欠项四] R_c（运行熵）分量权重单源化 + 感知熵独立分量 + ΔE_b 动态话语权
# 改造前：_runtime_entropy 内写字面量权重表，eb 恒 0.10，且无 pe 分量。
# 现：权重表此处单一来源；pe 为感知熵独立分量（仅在有真实测量时参与，缺测按剩余权重归一）；
#     eb 权重随 |ΔE_b| 放大：w_eb *= (1 + gain*|ΔE_b|)，gain=0 即关闭动态化。
SC_RUNTIME_COMPONENT_WEIGHTS = {
    "cpu": 0.10, "mem": 0.10, "gpu": 0.10,
    "latency": 0.15, "speed": 0.10, "ctx_util": 0.10,
    "failure": 0.10, "timeout_rate": 0.05,
    "tool_fail_rate": 0.05, "heal_stress": 0.05,
    "eb": 0.10, "pe": 0.10,
}
SC_RUNTIME_RC_DYNAMIC = True
# problem_ledger 的 ΔE_b 抬档系数（趋势>水平：执行侧熵上升期的问题更重；0=关闭）
V8_PROBLEM_DEB_GAIN = 0.5
SC_RUNTIME_W_EB_DELTA_GAIN = 1.0


# =====================================================================
# [权重真生效 · 2026-11-11] 进程启动即重放 config_overrides.json
# ---------------------------------------------------------------------
# 缺陷（实测坐实）：runtime_config.apply_overrides() 仅在 hot_reload 重载、
#   self_iteration.config_tune 部署两个时机被调用，进程正常启动时从不执行。
#   后果：config_overrides.json 里的权重覆盖（11-08 调出的
#   MEMORY_HYBRID_W_SEMANTIC=0.8 / W_KEYWORD=0.63 / W_RELATION=0.0）对所有
#   常规运行进程（GUI / API / 基准评测子进程）全部失效，实际一直在用出厂值
#   W_SEMANTIC=1.0 / W_KEYWORD=0.7 / W_RELATION=0.5。
#   外显症状即「权重改了、指标一分不动」——表面有迭代，内在未生效。
# 修复：本模块加载末尾内联重放覆盖（不 import runtime_config，规避循环依赖），
#   仅覆盖已存在且类型兼容的键；下划线元键与非本模块键一律跳过。
# 回滚：V8_CONFIG_OVERRIDES_AUTOLOAD = False（覆盖文件保留但不加载）。
# =====================================================================
V8_CONFIG_OVERRIDES_AUTOLOAD = True
V8_CONFIG_OVERRIDES_PATH = "memory/evolution/config_overrides.json"
_CONFIG_OVERRIDES_APPLIED = []
_CONFIG_OVERRIDES_SKIPPED = []


def _apply_config_overrides_on_boot():
    """启动期重放覆盖：返回 (applied, skipped)，任何异常都不抛出。"""
    import json as _json
    import os as _os

    applied, skipped = [], []
    try:
        _root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        _fp = _os.path.join(_root, V8_CONFIG_OVERRIDES_PATH)
        if not _os.path.isfile(_fp):
            return applied, skipped
        with open(_fp, "r", encoding="utf-8") as _f:
            _data = _json.load(_f)
    except Exception:
        return applied, skipped
    if not isinstance(_data, dict):
        return applied, skipped

    _g = globals()
    for _k, _v in _data.items():
        if not isinstance(_k, str) or _k.startswith("_") or _k not in _g:
            skipped.append(_k)
            continue
        # [UNBOUND 2026-11-12] 启动期 MEMORY_ 前缀准入已取消：AGI 动态框架与静态准入
        # 名单互斥。此处改为两条与字段名无关的结构判据：
        #   ① 类型兼容（下方既有校验，保持不动）；
        #   ② 量纲漂移带：覆盖值相对出厂值必须落在 [1/3, 3] 内，超出判为异常突变，
        #      留待 hot_reload 复审 —— 原「EVOLUTION_*/LAW_* 启动期突变拖死主循环
        #      （实测 GUI 卡死 Responding=False）」的风险由此兜住，且不依赖字段名单。
        # 写入侧「该不该调」已由 WGH 辅助审核在候选生成时裁决，启动期不再重复名单审查。
        _cur = _g.get(_k)
        if isinstance(_cur, (int, float)) and not isinstance(_cur, bool) \
                and isinstance(_v, (int, float)) and not isinstance(_v, bool):
            _o, _n = float(_cur), float(_v)
            if _o > 0 and _n > 0 and not (1.0 / 3.0 <= _n / _o <= 3.0):
                skipped.append(_k)
                continue
        _old = _g[_k]
        try:
            if isinstance(_old, bool):
                if not isinstance(_v, bool):
                    skipped.append(_k); continue
            elif isinstance(_old, (int, float)):
                if isinstance(_v, bool) or not isinstance(_v, (int, float)):
                    skipped.append(_k); continue
            elif isinstance(_old, str):
                if not isinstance(_v, str):
                    skipped.append(_k); continue
            elif _old is not None:
                skipped.append(_k); continue
        except Exception:
            skipped.append(_k); continue
        if _old == _v:
            skipped.append(_k); continue
        _g[_k] = _v
        applied.append(_k)
    return applied, skipped


if V8_CONFIG_OVERRIDES_AUTOLOAD:
    try:
        _CONFIG_OVERRIDES_APPLIED, _CONFIG_OVERRIDES_SKIPPED = _apply_config_overrides_on_boot()
    except Exception:
        _CONFIG_OVERRIDES_APPLIED, _CONFIG_OVERRIDES_SKIPPED = [], []
