"""SelfFinetuneEngine：V8 自动微调闭环（权重级自进化）。

链路：
  数据采集(collect) -> 数据清洗(train.jsonl) -> llama-finetune LoRA 微调(train)
  -> llama-gguf lora-merge 合并(merge) -> 沙箱回归验证(validate)
  -> 热替换模型(swap) -> 状态记录(self_iteration_log)

设计原则：
  - 不动现有 venv 推理依赖（llama_cpp/llama.cpp b10595 DLL 原样保留）；
  - 微调工具链独立下载到 tools/llama_cpp/（llama-finetune.exe / llama-gguf.exe + CUDA DLL）；
  - 训练数据使用模型自带 Qwen im_start 模板（GGUF tokenizer.chat_template）；
  - 热替换前先备份旧模型，可回滚；文件被占用时降级为 v2 文件名并更新 config.MODEL_CANDIDATES。
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .. import config
__all__ = ["RealTrainFailed", "TrainConfig", "ToolchainError", "ensure_toolchain", "DataCollector", "WGHDataLoader", "WGHQualityEvaluator", "build_wgh_weights_artifact", "run_wgh_pipeline", "select_trainer", "SelfFinetuneEngine", "main"]

logger = logging.getLogger("ire_agi.self_finetune")

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
PROJECT_ROOT = config.PROJECT_ROOT
MODELS_DIR = config.MODELS_DIR
TOOLS_DIR = PROJECT_ROOT / "tools" / "llama_cpp"
TRAINING_DIR = PROJECT_ROOT / "backend" / "training"
DATA_DIR = TRAINING_DIR / "data"          # 清洗后的训练数据与中间产物
ARTIFACTS_DIR = TRAINING_DIR / "artifacts"  # lora / merged 模型产物
REPORT_DIR = TRAINING_DIR / "reports"     # 验证报告
BACKUPS_DIR = MODELS_DIR / "backups"      # 旧模型备份

CHAT_HISTORY = PROJECT_ROOT / "data" / "chat_history.jsonl"
ITER_LOG = PROJECT_ROOT / "backend" / "evolution" / "self_iteration_log.json"
DEPLOY_LOG = PROJECT_ROOT / "backend" / "evolution" / "deploy_log.json"
KG_DB = PROJECT_ROOT / "backend" / "memory" / "knowledge_graph.db"

LLAMA_CPP_REPO = "https://github.com/ggml-org/llama.cpp/releases/download"
# 若 GitHub API 不可用则回退到该已知版本（web 确认存在）
LLAMA_CPP_TAG_FALLBACK = "b10647"
# GitHub release 镜像前缀（直连 github.com 下载常被阻断；镜像按顺序尝试）
GH_MIRRORS = [
    "https://ghfast.top/",
    "https://gh-proxy.com/",
    "https://gh.ddlc.top/",
    "",
]

BASE_MODEL_FILENAME = "ire-agi-v8-core-f16.gguf"
BASE_MODEL = MODELS_DIR / BASE_MODEL_FILENAME
# WSL 训练专用底座：WSL 内 llama-finetune 强制 load_mode=none（权重须可写），
# 会额外展开一份 f32 副本（约底座 2 倍体积）。f16 底座 14.2GB 合计需 43GB 内存，
# 实测在 WSL 内存不足时加载阶段长时间无响应（>25 分钟零进展）；
# q4_k_m 4.68GB 合计约 14GB，32 秒即可进入训练。可用 V8_WSL_BASE_MODEL 覆盖。
WSL_BASE_MODEL_FILENAME = os.environ.get("V8_WSL_BASE_MODEL", "ire-agi-v8-core-q4_k_m.gguf")
WSL_BASE_MODEL = MODELS_DIR / WSL_BASE_MODEL_FILENAME
# 步数预算：该训练器按 token 计步（步数≈总token/批大小），小样本集也会膨胀到上万步，
# 故按此上限反推最小批大小，避免 ETA 以小时计。
WSL_MAX_STEPS = int(os.environ.get("V8_WSL_MAX_STEPS", "400"))
# 单轮训练时间预算（秒）：q4_k_m 在 CPU 上实测约 0.23 s/字符（b=64 时 1.3 万字≈39 分钟），
# 超预算时按「轮转切片」取语料子集，保证单轮时长可控；设 0 表示不限（跑全量语料）。
WSL_TIME_BUDGET = int(os.environ.get("V8_WSL_TIME_BUDGET", "1800"))
WSL_SEC_PER_CHAR = float(os.environ.get("V8_WSL_SEC_PER_CHAR", "0.23"))
BACKUP_MODEL = MODELS_DIR / "ire-agi-v8-core-f16.gguf.bak"
FT_MODEL = MODELS_DIR / "ire-agi-v8-core-f16.ft.gguf"   # 合并后新模型（候选文件名）

# ---------------------------------------------------------------------------
# WGH 子系统训练数据接入（阶段三：微调权重闭环 + 自举）
#  - 消费 sandbox/wgh_train_data/*.jsonl（wgh_train_pipeline 四元组产物）
#  - 质量评估模块：基于训练前后 loss 下降幅度 / 验证集准确率 / 幻觉率量化样本质量
#  - 微调产物封装为 WGH-Artifact(weights)，经 wgh_test_gate -> approved -> wgh_deploy
# ---------------------------------------------------------------------------
WGH_TRAIN_DATA_DIR = PROJECT_ROOT / "sandbox" / "wgh_train_data"
# 样本质量最低分（低于该分自动过滤；与 WGH_TEST_GATE_MIN_SCORE 默认 0.25 对齐）
WGH_QUALITY_THRESHOLD = float(getattr(config, "WGH_TRAIN_QUALITY_THRESHOLD", 0.25))
# 离线演练默认开关：无真实训练链（finetune.exe 加载 15GB 基础模型不可行/超时）时降级为可复现演练权重
WGH_OFFLINE_TRAIN_DEFAULT = bool(getattr(config, "WGH_OFFLINE_TRAIN_DEFAULT", True))
# 真实微调单次尝试超时上限（秒）
WGH_TRAIN_TIMEOUT = int(getattr(config, "WGH_SELF_FINETUNE_TRAIN_SECONDS", 240))
# [A7-FIX 2026-11-04] 真实微调失败证据保留上限：stderr 关键行最多保留 1600 字符 / 12 行
WGH_REAL_TRAIN_STDERR_MAX_CHARS = int(
    getattr(config, "WGH_REAL_TRAIN_STDERR_MAX_CHARS", 1600))

# ---------------------------------------------------------------------------
# [WSL-CUDA 2026-11-12] WSL 真实训练通道（Windows 侧只下发任务 / 等待 / 收产物）
#  背景：Windows 侧 llama-finetune.exe 被 Smart App Control 拦截
#        （VerifiedAndReputablePolicyState=1，关闭需重装系统），原生权重链路已断。
#  方案：真实训练改由 WSL Ubuntu 内的 CUDA 版 llama-finetune 承担；
#        Windows 侧只负责生成语料、下发命令、等待结果、校验并收下产物文件。
#  开关：V8_WSL_TRAIN=1 默认启用；设 0 则回退到 Windows exe 通道（保留原逻辑）。
# ---------------------------------------------------------------------------
WSL_TRAIN_ENABLED = str(os.environ.get("V8_WSL_TRAIN", "1")).strip().lower() not in (
    "0", "false", "off", "no", "disable", "disabled")
WSL_DISTRO = os.environ.get("V8_WSL_DISTRO", "Ubuntu")
WSL_TRAIN_BIN = os.environ.get("V8_WSL_TRAIN_BIN",
                               "/root/llama.cpp/build-cuda/bin/llama-finetune")
# 产物落地盘：C 盘剩余空间不足（<25GB）且单次产物约等于基座体积，默认落 D 盘不再复制
WSL_WORK_DIR = Path(os.environ.get("V8_WSL_WORK_DIR", r"D:\IRE-AGI_V8_Backup\wsl_train"))
WSL_TRAIN_TIMEOUT = int(os.environ.get("V8_WSL_TRAIN_TIMEOUT", "7200"))
WSL_COPY_TO_ARTIFACTS = str(os.environ.get("V8_WSL_COPY_TO_ARTIFACTS", "0")).strip().lower() in (
    "1", "true", "on", "yes")


class RealTrainFailed(RuntimeError):
    """真实微调失败异常（携带 rc / stderr 关键行，供上层保留失败证据）。

    [A7-FIX 2026-11-04] 断点1 修复：原实现只抛 RuntimeError 文本，上层
    ``except`` 后用 ``repr(e)[:300]`` 承载原因，随后又被无条件覆盖成
    "offline 模式演练"，导致真实失败（rc=0xC0000409 / arch 不匹配）既
    丢失 stderr 又不可达阻断门。本异常把失败事实结构化，禁止被洗白。
    """

    def __init__(self, message: str, *, stage: str = "run",
                 returncode: Optional[int] = None, stderr_tail: str = "",
                 extra: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.stage = str(stage)
        self.returncode = returncode
        self.stderr_tail = str(stderr_tail or "")
        self.extra = dict(extra or {})

    def to_stamp(self) -> dict[str, Any]:
        """转换为 real_train 状态字段（attempted/ok/reason 三件套不可被覆盖）。"""
        out: dict[str, Any] = {
            "attempted": True,
            "ok": False,
            "reason": "real_train_failed",
            "stage": self.stage,
            "error": str(self)[:300],
        }
        if self.returncode is not None:
            out["returncode"] = int(self.returncode)
            out["returncode_hex"] = hex(int(self.returncode) & 0xFFFFFFFF)
        if self.stderr_tail:
            out["stderr_tail"] = self.stderr_tail
        if self.extra:
            out.update(self.extra)
        return out


def _tail_key_lines(text: Any, max_chars: Optional[int] = None,
                    max_lines: int = 12) -> str:
    """从 finetune 输出中提取关键失败行（截断保存，不整段丢弃 stderr）。

    优先保留命中 rc / error / fail / arch / unsupported 等关键词的行；
    无命中时回退到末 max_lines 行。返回末尾 max_chars 字符。
    """
    try:
        raw = str(text or "")
    except Exception:  # noqa: BLE001
        return ""
    limit = int(max_chars or WGH_REAL_TRAIN_STDERR_MAX_CHARS)
    lines = [ln.rstrip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return ""
    pat = re.compile(
        r"(?i)(error|fail|exception|abort|assert|unsupport|invalid|arch|"
        r"rc=|returncode|not supported|cannot|unable|out of memory|oom)")
    key = [ln for ln in lines if pat.search(ln)]
    picked = key[-max_lines:] if key else lines[-max_lines:]
    return "\n".join(picked)[-limit:]
WGH_DEFAULT_ORIGIN = "wgh-sub-file"
WGH_DEFAULT_GENERATED_BY = "wgh_self_finetune"

# ---------------------------------------------------------------------------
# Qwen im_start 模板（与 GGUF tokenizer.chat_template 对齐）
# ---------------------------------------------------------------------------
TMPL_SYS = "<|im_start|>system\n{content}<|im_end|>\n"
TMPL_USER = "<|im_start|>user\n{content}<|im_end|>\n"
TMPL_ASST = "<|im_start|>assistant\n{content}<|im_end|>\n"

DEFAULT_SYSTEM = (
    "你是 IRE-AGI V8，一个本地智能体助手。遇到计算/文件/代码/系统/网络需求时，"
    "必须先调用工具完成，再根据工具结果回答。回答使用中文，简洁准确。"
)

# ---------------------------------------------------------------------------
# 训练参数（llama-finetune）
# ---------------------------------------------------------------------------
@dataclass
class TrainConfig:
    """微调超参。

    [RSI-W3 2026-11-04] 参数名与 llama-finetune / finetune.exe 真实 CLI 对齐
    （batch / adam-alpha / epochs / save-every / warmup / cos-decay-steps）。
    旧实现使用 --batch-size / --learning-rate，这两个参数在训练器里并不存在，
    属于"参数只写建议、从未进入训练进程"的截断点，此处一并修正。
    """

    batch_size: int = 4
    ctx: int = 2048
    adam_iter: int = 300          # 训练迭代数（小数据量）
    lora_r: int = 16
    lora_alpha: float = 32.0
    learning_rate: float = 2e-4
    # [RSI-W4 2026-11-04] 真实能力约束（非允许清单）：finetune.cpp:648 对 --use-flash 直接
    # GGML_ASSERT("ggml_flash_attn_ext() not yet supported") → exit=3。默认关闭，真实支持才开。
    use_flash: bool = False
    threads: int = field(default_factory=lambda: max(1, (os.cpu_count() or 4) - 2))
    epochs: int = -1             # -1 表示用 adam_iter 控制步数
    save_every: int = 10
    warmup: int = 0
    cos_decay_steps: int = 0
    grad_acc: int = 1
    # 熵驱动溯源（真实消费方：entropy_train_params.derive_train_params）
    entropy: Optional[float] = None
    entropy_tier: str = "manual"
    driven_by: str = "manual"
    # [RSI-W3 2026-11-04] 熵门控：train_enabled 由熵值决定本环节是否真实训练，
    # 原 from_entropy 未落该字段，导致调用方取 cfg.train_enabled 直接 AttributeError。
    train_enabled: bool = True
    entropy_reason: str = ""

    def to_args(self) -> list[str]:
        """真实训练器命令行参数（逐项对齐 llama-finetune.exe --help）。"""
        args = [
            "--batch", str(int(self.batch_size)),
            "--ctx", str(int(self.ctx)),
            "--lora-r", str(int(self.lora_r)),
            "--lora-alpha", str(float(self.lora_alpha)),
            "--adam-alpha", str(float(self.learning_rate)),
            "--epochs", str(int(self.epochs)),
            "--save-every", str(int(self.save_every)),
            "--warmup", str(int(self.warmup)),
            "--cos-decay-steps", str(int(self.cos_decay_steps)),
            "--grad-acc", str(int(self.grad_acc)),
            "--threads", str(int(self.threads)),
        ]
        if int(self.epochs) <= 0:
            args += ["--adam-iter", str(int(self.adam_iter))]
        if self.use_flash:
            args.append("--use-flash")
        return args

    def to_meta(self) -> dict:
        """登记到 registry 的训练参数快照。"""
        return {
            "batch_size": int(self.batch_size),
            "ctx": int(self.ctx),
            "adam_iter": int(self.adam_iter),
            "epochs": int(self.epochs),
            "lora_r": int(self.lora_r),
            "lora_alpha": float(self.lora_alpha),
            "adam_alpha": float(self.learning_rate),
            "save_every": int(self.save_every),
            "warmup": int(self.warmup),
            "cos_decay_steps": int(self.cos_decay_steps),
            "grad_acc": int(self.grad_acc),
            "threads": int(self.threads),
            "use_flash": bool(self.use_flash),
            "entropy": self.entropy,
            "entropy_tier": self.entropy_tier,
            "driven_by": self.driven_by,
            "train_enabled": bool(self.train_enabled),
        }

    @classmethod
    def from_entropy(cls, entropy_state: Optional[dict] = None,
                     base: Optional["TrainConfig"] = None) -> "TrainConfig":
        """熵 → 训练参数的真实映射入口（唯一映射源在 entropy_train_params）。"""
        from .entropy_train_params import derive_train_params

        p = derive_train_params(entropy_state)
        cfg = base or cls()
        cfg.batch_size = int(p.get("batch_size") or cfg.batch_size)
        cfg.ctx = int(p.get("ctx") or cfg.ctx)
        cfg.adam_iter = int(p.get("adam_iter") or cfg.adam_iter)
        cfg.lora_r = int(p.get("lora_r") or cfg.lora_r)
        cfg.lora_alpha = float(p.get("lora_alpha") or cfg.lora_alpha)
        cfg.learning_rate = float(p.get("learning_rate") or cfg.learning_rate)
        cfg.epochs = int(p.get("epochs", -1))
        cfg.save_every = int(p.get("save_every") or cfg.save_every)
        cfg.warmup = int(p.get("warmup") or 0)
        cfg.cos_decay_steps = int(p.get("cos_decay_steps") or 0)
        cfg.threads = int(p.get("threads") or cfg.threads)
        cfg.entropy = p.get("entropy")
        cfg.entropy_tier = str(p.get("tier") or "none")
        cfg.driven_by = "entropy_train_params"
        cfg.entropy_reason = str(p.get("reason") or "")
        cfg.train_enabled = bool(p.get("train_enabled", True))
        return cfg


# ---------------------------------------------------------------------------
# 工具链（llama.cpp release 下载与解压）
# ---------------------------------------------------------------------------
class ToolchainError(RuntimeError):
    pass


def _latest_llama_cpp_tag() -> str:
    """尝试从 GitHub API 获取最新 tag；失败回退已知版本。"""
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest",
            headers={"User-Agent": "IRE-AGI-V8"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = (data.get("tag_name") or "").strip()
        if re.fullmatch(r"b\d+", tag):
            return tag
    except Exception as exc:  # noqa: BLE001
        logger.warning("获取 llama.cpp 最新版本失败(%s)，回退 %s", exc, LLAMA_CPP_TAG_FALLBACK)
    return LLAMA_CPP_TAG_FALLBACK


def _download(url: str, dest: Path, timeout: int = 900) -> None:
    """下载文件（带简单进度日志）。"""
    logger.info("下载 %s -> %s", url, dest)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "IRE-AGI-V8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            if total:
                logger.info("  进度 %d%% (%d/%d MB)", done * 100 // total, done >> 20, total >> 20)
    shutil.move(str(tmp), str(dest))
    logger.info("下载完成: %s (%.1f MB)", dest.name, dest.stat().st_size / 1e6)


def _extract_7z(archive: Path, dest_dir: Path) -> None:
    """解压工具链压缩包（zip 用标准库，7z 用 py7zr 兜底）。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    if archive.suffix.lower() == ".zip":
        import zipfile
        with zipfile.ZipFile(archive) as z:
            z.extractall(path=dest_dir)
    else:
        try:
            import py7zr
        except ImportError:
            logger.info("安装 py7zr 用于解压 llama.cpp 工具链")
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "-q", "py7zr"],
                stdout=subprocess.DEVNULL,
             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            import py7zr
        with py7zr.SevenZipFile(archive) as z:
            z.extractall(path=dest_dir)
    logger.info("解压完成: %s -> %s", archive.name, dest_dir)


def ensure_toolchain(force: bool = False) -> Path:
    """确保 llama-finetune.exe / llama-gguf.exe 可用，返回工具目录。"""
    finetune = TOOLS_DIR / "llama-finetune.exe"
    gguf_tool = TOOLS_DIR / "llama-gguf.exe"
    if not force and finetune.exists() and gguf_tool.exists():
        return TOOLS_DIR

    tag = _latest_llama_cpp_tag()
    # 优先 CUDA 12.4 包；全部失败时回退 cpu 包（finetune 仍可跑，速度较慢）
    asset_names = [
        f"llama-{tag}-bin-win-cuda-12.4-x64.zip",
        f"llama-{tag}-bin-win-cpu-x64.zip",
    ]
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    archive = TOOLS_DIR / f"llama-{tag}-bin.zip"
    ok = False
    for name in asset_names:
        for prefix in GH_MIRRORS:
            url = prefix + f"{LLAMA_CPP_REPO}/{tag}/{name}"
            try:
                _download(url, archive)
                ok = True
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("下载失败 %s: %s", url, exc)
        if ok:
            break
    if not ok:
        raise ToolchainError("llama.cpp 工具链下载失败，请检查网络后重试")

    _extract_7z(archive, TOOLS_DIR)
    # release 包内文件在根层级，flatten 到 TOOLS_DIR
    for exe in ("llama-finetune.exe", "llama-gguf.exe"):
        p = TOOLS_DIR / exe
        if not p.exists():
            for cand in TOOLS_DIR.rglob(exe):
                shutil.move(str(cand), str(p))
                break
    # CUDA DLL 支持：优先复制 llama_cpp 自带 DLL（已有 b10595），其次下载 cudart 包
    _ensure_cuda_dlls(tag)
    if not (TOOLS_DIR / "llama-finetune.exe").exists() or not (TOOLS_DIR / "llama-gguf.exe").exists():
        raise ToolchainError("解压后未找到 llama-finetune.exe / llama-gguf.exe")
    return TOOLS_DIR


def _ensure_cuda_dlls(tag: str) -> None:
    """把 CUDA 运行时 DLL 放到工具目录（finetune 依赖）。"""
    need = any((TOOLS_DIR / d).exists() for d in ("cudart64_12.dll", "cublas64_12.dll", "ggml-cuda.dll"))
    if need:
        return
    try:
        import llama_cpp  # noqa: F401
        lib_dir = Path(llama_cpp.__file__).parent / "lib"
        if lib_dir.exists():
            for dll in lib_dir.glob("*.dll"):
                dest = TOOLS_DIR / dll.name
                if not dest.exists():
                    shutil.copy2(str(dll), str(dest))
            logger.info("已从 llama-cpp-python 复制 CUDA DLL 到工具链")
            return
    except Exception as exc:  # noqa: BLE001
        logger.warning("复制 llama_cpp DLL 失败: %s", exc)
    # 兜底：下载 cudart 包
    try:
        name = "cudart-llama-bin-win-cuda-12.4-x64.zip"
        archive = TOOLS_DIR / "cudart.zip"
        for prefix in GH_MIRRORS:
            try:
                _download(prefix + f"{LLAMA_CPP_REPO}/{tag}/{name}", archive)
                _extract_7z(archive, TOOLS_DIR)
                break
            except Exception as exc:  # noqa: BLE001
                logger.warning("cudart 下载失败 %s: %s", prefix or "direct", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("cudart 下载失败（CPU 模式也可运行）: %s", exc)


# ---------------------------------------------------------------------------
# 数据采集与清洗
# ---------------------------------------------------------------------------
class DataCollector:
    """从对话历史 / 迭代日志 / 知识图谱采集并清洗训练样本。"""

    MIN_TEXT_LEN = 8
    SYSTEM_TRACE_PATTERN = re.compile(
        r"\[任务闭环完成\]|tool_call|调用工具|<tool_call>|\[工具结果\]|\[系统\]|\[SYSTEM\]"
    )

    def __init__(self, out_dir: Path = DATA_DIR) -> None:
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def collect(self) -> list[dict[str, str]]:
        """返回 [{text: 完整模板文本}] 样本列表。"""
        samples: list[dict[str, str]] = []
        samples += self._from_chat_history()
        samples += self._from_iter_log()
        samples += self._from_knowledge_graph()
        samples += self._from_corpus_files()
        # 去重
        seen: set[str] = set()
        uniq: list[dict[str, str]] = []
        for s in samples:
            if s["text"] not in seen:
                seen.add(s["text"])
                uniq.append(s)
        return uniq

    # -- 离线语料（distill / wgh 预置） ---------------------------------------
    def _from_corpus_files(self) -> list[dict[str, str]]:
        """[P1-WEIGHT-OPT 2026-11-05] 接入已沉淀的离线语料。

        实测：原三源合计只采到 4 条 / 287 token，而 training/data 下已有
        distill_data.jsonl（35 条 / 29.6K token）与 wgh_train.jsonl（27 条 / 3.2K token）
        从未进入训练集 —— 语料缺失是权重无法收敛的直接原因之一，这里并入并去重。
        """
        data_dir = Path(__file__).resolve().parent / "data"
        out: list[dict[str, str]] = []
        for name in ("distill_data.jsonl", "wgh_train.jsonl"):
            path = data_dir / name
            if not path.exists():
                continue
            try:
                with path.open(encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:  # noqa: BLE001
                            continue
                        if isinstance(rec, dict) and isinstance(rec.get("text"), str)\
                                and rec["text"].strip():
                            out.append({"text": rec["text"].strip()})
                            continue
                        if not isinstance(rec, dict):
                            continue
                        user = str(rec.get("prompt") or rec.get("user") or "")
                        asst = str(rec.get("response") or rec.get("assistant") or "")
                        for m in rec.get("messages") or []:
                            if not isinstance(m, dict):
                                continue
                            if m.get("role") == "user" and not user:
                                user = str(m.get("content") or "")
                            elif m.get("role") == "assistant" and not asst:
                                asst = str(m.get("content") or "")
                        if user.strip() and asst.strip():
                            out.append({"text": self._render(user.strip(), asst.strip())})
            except Exception as exc:  # noqa: BLE001
                logger.warning("离线语料读取失败 %s: %r", name, exc)
        if out:
            logger.info("离线语料并入训练集 %d 条（distill/wgh）", len(out))
        return out

    # -- 对话历史 -----------------------------------------------------------
    def _from_chat_history(self) -> list[dict[str, str]]:
        if not CHAT_HISTORY.exists():
            logger.info("chat_history.jsonl 不存在，跳过")
            return []
        samples: list[dict[str, str]] = []
        try:
            with open(CHAT_HISTORY, encoding="utf-8") as f:
                rows = [json.loads(l) for l in f if l.strip()]
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取对话历史失败: %s", exc)
            return []
        for i in range(len(rows) - 1):
            u, a = rows[i], rows[i + 1]
            if u.get("role") != "user" or a.get("role") != "assistant":
                continue
            user_text = (u.get("content") or "").strip()
            asst_text = (a.get("content") or "").strip()
            if len(user_text) < self.MIN_TEXT_LEN or len(asst_text) < self.MIN_TEXT_LEN:
                continue
            if self.SYSTEM_TRACE_PATTERN.search(user_text) or self.SYSTEM_TRACE_PATTERN.search(asst_text):
                continue
            samples.append({"text": self._render(user_text, asst_text)})
        logger.info("对话历史样本: %d 条", len(samples))
        return samples

    # -- 迭代日志（经验沉淀问答） -------------------------------------------
    def _from_iter_log(self) -> list[dict[str, str]]:
        if not ITER_LOG.exists():
            return []
        try:
            data = json.loads(ITER_LOG.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取迭代日志失败: %s", exc)
            return []
        iters = data.get("iterations", [])
        samples: list[dict[str, str]] = []
        for it in iters[-40:]:  # 近期最多 40 次
            reason = it.get("reason", "")
            status = it.get("status", "")
            signals = it.get("signals", {})
            q = f"系统刚完成了一次自迭代（原因：{reason}，状态：{status}）。这次迭代发生了什么？"
            a = (
                f"这是一次自动迭代：触发原因为 {reason}，执行状态 {status}。"
                f"当前阶段 {signals.get('stage', 'unknown')}，"
                f"累计周期 {signals.get('total_cycles', 0)}，"
                f"最新意识置信度 {signals.get('latest_sc', 'N/A')}。"
            )
            samples.append({"text": self._render(q, a)})
        logger.info("迭代日志样本: %d 条", len(samples))
        return samples

    # -- 知识图谱（经验/技能实体问答） --------------------------------------
    def _from_knowledge_graph(self) -> list[dict[str, str]]:
        if not KG_DB.exists():
            logger.info("knowledge_graph.db 不存在，跳过")
            return []
        samples: list[dict[str, str]] = []
        try:
            conn = sqlite3.connect(str(KG_DB))
            cur = conn.cursor()
            cur.execute(
                "SELECT entity_type, name, description FROM entities "
                "WHERE entity_type IN ('experience','skill') AND description IS NOT NULL AND length(description) > 20 "
                "LIMIT 60"
            )
            for etype, name, desc in cur.fetchall():
                q = f"你积累了一条{etype}：{name}。它是什么？请简要说明。"
                a = desc.strip()
                samples.append({"text": self._render(q, a)})
            conn.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取知识图谱失败: %s", exc)
        logger.info("知识图谱样本: %d 条", len(samples))
        return samples

    # -- 渲染 ----------------------------------------------------------------
    def _render(self, user: str, assistant: str, system: str = DEFAULT_SYSTEM) -> str:
        return (
            TMPL_SYS.format(content=system)
            + TMPL_USER.format(content=user)
            + TMPL_ASST.format(content=assistant)
        )

    def write(self, samples: list[dict[str, str]]) -> Path:
        """写入 train.jsonl（llama-finetune 格式：每行 {"text": ...}）。"""
        path = self.out_dir / "train.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for s in samples:
                f.write(json.dumps(s, ensure_ascii=False) + "\n")
        logger.info("训练数据已写入 %s（%d 条）", path, len(samples))
        return path


# ---------------------------------------------------------------------------
# WGH 子系统训练数据接入（阶段三）
# ---------------------------------------------------------------------------
class WGHDataLoader:
    """消费 sandbox/wgh_train_data/*.jsonl（四元组：instruction/action/result/reflection）。

    过滤规则：
      - quality_score < 阈值（默认 0.25）→ 低质量丢弃；
      - instruction/result 缺失或过短 → 不完整丢弃；
      - (instruction, action 前缀) 重复 → 去重丢弃。
    返回 (samples, meta)，meta 含原始量/保留量/各类丢弃统计，供质量评估与审计。
    """

    def __init__(self, data_dir: Optional[Path | str] = None,
                 quality_threshold: Optional[float] = None):
        self.data_dir = Path(data_dir or WGH_TRAIN_DATA_DIR)
        self.threshold = (WGH_QUALITY_THRESHOLD if quality_threshold is None
                          else float(quality_threshold))

    def load(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if not self.data_dir.exists():
            raise FileNotFoundError(f"子系统训练数据目录不存在: {self.data_dir}")
        raw: list[dict[str, Any]] = []
        for f in sorted(self.data_dir.glob("*.jsonl")):
            with open(f, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict):
                        obj["_source"] = str(f)
                        raw.append(obj)
        dropped = {"low_quality": 0, "incomplete": 0, "too_short": 0, "duplicate": 0}
        samples: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for obj in raw:
            try:
                q = float(obj.get("quality_score") or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            if q < self.threshold:
                dropped["low_quality"] += 1
                continue
            ins = str(obj.get("instruction") or "").strip()
            act = str(obj.get("action") or "").strip()
            res = str(obj.get("result") or "").strip()
            ref = str(obj.get("reflection") or "").strip()
            if not (ins and res):
                dropped["incomplete"] += 1
                continue
            if len(ins) < 4 or len(res) < 2:
                dropped["too_short"] += 1
                continue
            key = (ins, act[:80])
            if key in seen:
                dropped["duplicate"] += 1
                continue
            seen.add(key)
            samples.append({
                "instruction": ins, "action": act, "result": res,
                "reflection": ref, "quality_score": q, "source": obj.get("_source"),
            })
        meta = {
            "raw": len(raw), "kept": len(samples), "dropped": dropped,
            "quality_threshold": self.threshold,
            "sources": [str(p) for p in sorted(self.data_dir.glob("*.jsonl"))],
        }
        return samples, meta

    def write_train_jsonl(self, samples: list[dict[str, Any]],
                          out_path: Optional[Path | str] = None) -> Path:
        """按 Qwen im_start 模板渲染并写出子系统训练集 wgh_train.jsonl。"""
        out = Path(out_path or DATA_DIR / "wgh_train.jsonl")
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            for s in samples:
                asst = s["result"]
                if s["action"]:
                    asst = f"调用工具完成：{s['action']}\n{s['result']}"
                text = (TMPL_SYS.format(content=DEFAULT_SYSTEM)
                        + TMPL_USER.format(content=s["instruction"])
                        + TMPL_ASST.format(content=asst))
                f.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
        logger.info("子系统训练集已写入 %s（%d 条）", out, len(samples))
        return out


class WGHQualityEvaluator:
    """质量评估模块（阶段三）：量化样本质量并自动过滤低质量样本。

    指标（全部真实计算，禁止伪造）：
      - loss_drop：训练前后 loss 下降幅度。仅真实微调日志（loss=... 序列）存在时可用；
        离线演练模式置 None 并标记 loss_available=False。
      - val_accuracy：验证集准确率（离线代理指标：指令关键词在结果中的命中率）。
      - hallucination_rate：幻觉/无效输出率（结果过短或空动作+纯失败占位输出的占比）。
      - overall_quality：0.4*平均样本分 + 0.4*val_accuracy + 0.2*(1-hallucination_rate)。
      - verdict：真实训练时若 loss 不降且准确率不升 → LOW_QUALITY（自动过滤语义）；
        离线模式以 overall_quality 是否达标为准。
    """

    STOPWORDS = {"的", "了", "吗", "呢", "请", "帮", "我", "你", "把", "一下", "一个",
                 "这个", "那个", "然后", "并且", "或者", "文件", "系统", "任务", "in", "to",
                 "the", "a", "an", "is", "are", "for", "and", "of", "on", "with"}

    def __init__(self, threshold: float = WGH_QUALITY_THRESHOLD):
        self.threshold = threshold

    @staticmethod
    def parse_loss_series(train_log: Optional[str]) -> list[float]:
        if not train_log:
            return []
        return [float(m) for m in re.findall(r"loss=([0-9.]+)", train_log)]

    def _val_accuracy(self, samples: list[dict[str, Any]]) -> float:
        hit_total, hit_ok = 0, 0
        for s in samples:
            ins = s["instruction"]
            res = s["result"]
            tokens = [t for t in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", ins)
                      if t not in self.STOPWORDS]
            if not tokens:
                continue
            hit_total += 1
            if any(t in res for t in tokens):
                hit_ok += 1
        return round(hit_ok / hit_total, 4) if hit_total else 0.0

    def _hallucination_rate(self, samples: list[dict[str, Any]]) -> float:
        bad = 0
        for s in samples:
            res = s["result"]
            if len(res) < 10 and not s["action"]:
                bad += 1
            elif any(k in res for k in ("失败", "错误", "无法完成", "未找到", "不可用"))\
                    and not s["action"]:
                bad += 1
        return round(bad / len(samples), 4) if samples else 0.0

    def evaluate(self, samples: list[dict[str, Any]],
                 train_log: Optional[str] = None) -> dict[str, Any]:
        avg_q = (sum(s["quality_score"] for s in samples) / len(samples)
                 if samples else 0.0)
        loss_series = self.parse_loss_series(train_log)
        loss_drop = None
        if len(loss_series) >= 2:
            loss_drop = round(loss_series[0] - loss_series[-1], 6)
        val_acc = self._val_accuracy(samples)
        hal_rate = self._hallucination_rate(samples)
        overall = round(0.4 * avg_q + 0.4 * val_acc + 0.2 * (1.0 - hal_rate), 4)
        if loss_series and len(loss_series) >= 2:
            verdict = ("LOW_QUALITY" if loss_drop <= 0 and val_acc < 0.5 else "PASS")
        else:
            verdict = ("PASS" if overall >= self.threshold else "LOW_QUALITY")
        return {
            "loss_available": bool(loss_series),
            "loss_before": loss_series[0] if loss_series else None,
            "loss_after": loss_series[-1] if loss_series else None,
            "loss_drop": loss_drop,
            "val_accuracy": val_acc,
            "hallucination_rate": hal_rate,
            "avg_sample_quality": round(avg_q, 4),
            "overall_quality": overall,
            "verdict": verdict,
            "low_quality_auto_filtered": (verdict == "LOW_QUALITY"),
            "note": "loss 指标仅真实微调日志可用；验证集准确率为指令关键词命中代理指标",
        }


def build_wgh_weights_artifact(
        model_path: Path | str, artifact_id: Optional[str] = None,
        origin: str = WGH_DEFAULT_ORIGIN,
        generated_by: str = WGH_DEFAULT_GENERATED_BY,
        quality: Optional[dict] = None,
        parent_artifact_id: Optional[str] = None,
        version: int = 1,
        status: str = "draft") -> tuple[dict[str, Any], Path]:
    """将微调权重产物封装为 WGH-Artifact(weights) 并落盘 sandbox/wgh_artifacts/。"""
    from . import wgh_artifact as WA
    mp = Path(model_path)
    if not mp.exists():
        raise FileNotFoundError(f"权重文件不存在: {mp}")
    if artifact_id is None:
        stamp = time.strftime("%Y%m%d")
        stem = re.sub(r"[^0-9A-Za-z_]+", "_", mp.stem)[:24] or "weights"
        artifact_id = f"wgh_weights_{stamp}_{stem}"
    content = {
        "model_path": str(mp),
        "name": mp.name,
        "format": mp.suffix.lstrip(".") or "bin",
        "size_bytes": mp.stat().st_size,
    }
    art = WA.build_artifact(
        "weights", artifact_id, origin, generated_by, content,
        tests=["test_weights_cli_smoke"], version=version,
        parent_artifact_id=parent_artifact_id, status=status, quality=quality)
    manifest_path = WA.save_artifact(art, overwrite=True)
    logger.info("WGH-Artifact(weights) 已落盘: %s", manifest_path)
    return art, manifest_path


def _make_offline_weight_file(samples: list[dict[str, Any]],
                              quality: dict[str, Any]) -> Path:
    """离线演练权重占位文件（真实写入 disk，非幻觉）。

    当真实微调不可行（15GB f16 基础模型 CPU 训练不可用/超时）时，
    写入带真实统计的轻量权重占位文件，仍可被 gate/deploy 真实通道闭环。
    """
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    p = ARTIFACTS_DIR / f"wgh_weights_offline_{ts}.wghbin"
    payload = {
        "schema": "wgh-weights-offline-standin",
        "mode": "offline-standin",
        "note": "真实微调产物路径由 --wgh-train 提供；本文件为可复现演练权重占位",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "samples_consumed": len(samples),
        "quality": quality,
    }
    p.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    return p


def run_wgh_pipeline(
        wgh_data_dir: Optional[Path | str] = None,
        quality_threshold: Optional[float] = None,
        offline: Optional[bool] = None,
        adam_iter: Optional[int] = None,
        artifact_id: Optional[str] = None,
        origin: str = WGH_DEFAULT_ORIGIN,
        generated_by: str = WGH_DEFAULT_GENERATED_BY,
        parent_artifact_id: Optional[str] = None,
        train_cfg: Optional[TrainConfig] = None,
        entropy_state: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """WGH 全链路：消费子系统训练数据 → 质量评估 → (可选真实微调) → 封装 weights WGH-Artifact(draft)。

    [RSI-W3 2026-11-04] offline 不再由调用方硬编码：传 None 时由真实熵信号决定
    （熵驱动模块判定 train_enabled → 决定是否走真实训练），传 True/False 视为
    外部显式指定（供诊断用，无允许清单语义）。

    返回 steps，含 collect 统计 / 训练集路径 / 质量报告 / 产物信息。
    真实微调（offline=False）会尝试 finetune.exe 小步数；失败则记录原因并降级离线权重。
    """
    steps: dict[str, Any] = {}
    # [RSI-W3 2026-11-04] 熵 → 训练参数 真实耦合：未显式给配置时由熵唯一决定
    _cfg = train_cfg or TrainConfig.from_entropy(entropy_state)
    if offline is None:
        offline = not bool(_cfg.train_enabled)
        steps["entropy_gate"] = {
            "entropy": _cfg.entropy, "tier": _cfg.entropy_tier,
            "train_enabled": bool(_cfg.train_enabled),
            "reason": getattr(_cfg, "entropy_reason", ""),
            "decided_offline": offline,
        }
    if adam_iter is not None and _cfg.entropy is None:
        _cfg.adam_iter = int(adam_iter)
        _cfg.epochs = -1
    steps["train_cfg"] = _cfg.to_meta()
    loader = WGHDataLoader(wgh_data_dir, quality_threshold)
    samples, meta = loader.load()
    steps["collect"] = meta
    train_jsonl = loader.write_train_jsonl(samples)
    steps["train_data"] = {"path": str(train_jsonl), "count": len(samples)}

    train_log = None
    real_model = None
    real_attempted = False
    if not offline:
        # [A7-FIX 2026-11-04] 只要进入真实微调分支就记 attempted=True，
        # 失败原因结构化保留（含 rc / stderr 关键行），供 wgh_daily 阻断门读取。
        real_attempted = True
        try:
            real_model, train_log = _try_real_finetune(
                train_jsonl, adam_iter=adam_iter, samples=samples, cfg=_cfg)
        except RealTrainFailed as e:
            steps["real_train"] = e.to_stamp()
            logger.warning("真实微调失败(已保留证据): %s", str(e)[:200])
        except Exception as e:  # 真实训练不可行 → 降级并如实记录
            steps["real_train"] = {
                "attempted": True, "ok": False, "reason": "real_train_failed",
                "stage": "unknown", "error": repr(e)[:300],
                "stderr_tail": _tail_key_lines(repr(e), max_lines=4)}
    if real_model is not None:
        steps["real_train"] = {"attempted": True, "ok": True,
                               "model_path": str(real_model)}
    else:
        # [A7-FIX 2026-11-04] 断点1：真实失败状态禁止被 else 分支覆盖。
        # 原实现无条件写 attempted=False + "offline 模式" → 真实失败被洗成演练，
        # wgh_daily 的 `attempted and not ok` 阻断门永不可达。现按"是否真跑过"分流：
        prev_rt = steps.get("real_train")
        if isinstance(prev_rt, dict) and prev_rt.get("attempted") and not prev_rt.get("ok"):
            # 已真跑且失败：原样保留失败事实（含 stderr），只补兜底标记，不改写状态
            prev_rt.setdefault("reason", "real_train_failed")
            prev_rt["blocking"] = True
            prev_rt["standin_fallback"] = True
            steps["real_train"] = prev_rt
        elif real_attempted:
            # 极端兜底：进入过真实分支却既无产物也无结构化失败记录
            steps["real_train"] = {"attempted": True, "ok": False,
                                   "reason": "real_train_failed",
                                   "stage": "unknown", "blocking": True,
                                   "detail": "未拿到产物且无异常记录，按真实失败处理"}
        else:
            # 确实未尝试真实微调（offline=True）：如实标注，文案与实际入参一致
            steps["real_train"] = {
                "attempted": False, "ok": False,
                "reason": "offline_not_attempted",
                "offline_flag": True,
                "note": "offline=True（WGH_OFFLINE_TRAIN_DEFAULT 或调用方显式指定），本次未尝试真实微调"}

    evaluator = WGHQualityEvaluator(quality_threshold or WGH_QUALITY_THRESHOLD)
    quality = evaluator.evaluate(samples, train_log)
    steps["quality"] = quality

    _rt = steps.get("real_train") or {}
    _real_failed = bool(_rt.get("attempted")) and not bool(_rt.get("ok"))
    if real_model is not None:
        model_path = real_model
    else:
        model_path = _make_offline_weight_file(samples, quality)
        if _real_failed:
            # 真实失败仍写占位权重仅用于追溯与链路不断，但明确标注不可视为演练成功
            steps["offline_standin"] = {
                "path": str(model_path),
                "reason": "real_train_failed_fallback_standin",
                "blocking": True,
                "note": "真实微调失败后的占位权重，仅供追溯；gate/deploy 必须阻断"}
        else:
            steps["offline_standin"] = {
                "path": str(model_path),
                "reason": "offline_not_attempted_standin",
                "blocking": False,
                "note": "offline=True 未尝试真实微调，已生成可复现演练权重"}
    art, manifest_path = build_wgh_weights_artifact(
        model_path, artifact_id=artifact_id, origin=origin,
        generated_by=generated_by, quality=quality,
        parent_artifact_id=parent_artifact_id, status="draft")
    steps["artifact"] = {
        "artifact_id": art["artifact_id"], "manifest": str(manifest_path),
        "status": art["status"], "model_path": str(model_path),
        "schema_version": art["schema_version"], "version": art["version"],
        "parent_artifact_id": art["parent_artifact_id"],
    }
    if real_model is None:
        # [REAL-WEIGHT 2026-11-04] 占位产物打真实标记：manifest 内 is_standin=True，
        # 供 gate/deploy/复盘一次性识别"这不是真实权重"，不依赖文件名约定。
        steps["artifact"]["is_standin"] = True
        try:
            from . import wgh_artifact as _WA_S
            _a = _WA_S.load_artifact(art["artifact_id"])
            if isinstance(_a, dict):
                _c = dict(_a.get("content") or {})
                _c["is_standin"] = True
                _c["real_weight"] = False
                _a["content"] = _c
                _WA_S.save_artifact(_a, overwrite=True)
        except Exception as _exc:  # noqa: BLE001
            logger.debug("占位标记写入失败: %s", _exc)
    if _real_failed:
        # [A7-FIX 2026-11-04] 真实失败优先于质量判定，链路结果显式标失败
        steps["result"] = "WGH_SELF_FINETUNE_REAL_TRAIN_FAILED"
    else:
        steps["result"] = ("WGH_SELF_FINETUNE_OK" if quality["verdict"] == "PASS"
                           else "WGH_SELF_FINETUNE_LOW_QUALITY")
    return steps


def _gguf_architecture(model_path: Path) -> Optional[str]:
    """直接解析 GGUF 头部 general.architecture（不依赖外部库）。"""
    import struct

    try:
        with model_path.open("rb") as f:
            head = f.read(8)
            if len(head) < 8 or head[:4] != b"GGUF":
                return None
            n_tensors = struct.unpack("<Q", f.read(8))[0]
            n_kv = struct.unpack("<Q", f.read(8))[0]
            if n_kv <= 0 or n_kv > 100000 or n_tensors <= 0:
                return None

            def read_str() -> str:
                ln = struct.unpack("<Q", f.read(8))[0]
                return f.read(ln).decode("utf-8", "replace")

            _fixed = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1,
                      10: 8, 11: 8, 12: 8}

            def skip_value(t: int) -> None:
                if t in _fixed:
                    f.read(_fixed[t])
                elif t == 8:
                    read_str()
                elif t == 9:
                    it = struct.unpack("<I", f.read(4))[0]
                    cnt = struct.unpack("<Q", f.read(8))[0]
                    for _ in range(int(cnt)):
                        skip_value(it)
                else:
                    raise ValueError(f"未知 GGUF 类型 {t}")

            for _ in range(int(n_kv)):
                key = read_str()
                vtype = struct.unpack("<I", f.read(4))[0]
                if key == "general.architecture" and vtype == 8:
                    return read_str()
                skip_value(vtype)
    except Exception as exc:  # noqa: BLE001
        logger.debug("解析 GGUF 架构失败 %s: %s", model_path, exc)
    return None


# 旧版 llama.cpp finetune 内置架构锁的断言标记：命中即只支持 llama 架构，
# 加载 qwen2 等其它架构会 GGML_ASSERT abort（Windows 表现为 0xC0000409）。
_ARCH_LOCK_MARK = b"arch == expected_arch"


def _trainer_supports_arch(exe: Path, arch: Optional[str]) -> tuple[bool, str]:
    """按真实能力判断训练器能否处理该模型架构（非允许清单，纯能力探测）。"""
    try:
        blob = exe.read_bytes()
    except OSError as exc:
        return False, f"二进制不可读: {exc}"
    # [NO-ADMIT_SET 2026-11-04] 用户硬性要求：禁止任何允许清单/例外区。
    # 原实现按二进制内嵌断言标记做"架构 ∈ 支持列表"式静态预判（等价允许清单），
    # 且 _gguf_architecture 解析偏移错误导致真实 qwen2 基础模型被误判为 unknown →
    # 两个候选训练器全部被拒，权重链路永远走不到真实训练。
    # 现改为：架构仅作记录，不参与放行决策；能否训练交由真实训练进程的退出码/日志判定，
    # 真实失败即真实失败（stderr 原样上传），不存在任何例外通道。
    return True, f"ok（arch={arch or 'unknown'} 仅记录，不做准入集合预判）"


def select_trainer(base_model: Optional[Path] = None) -> tuple[Path, dict]:
    """选择能真实处理当前基础模型架构的训练器。

    候选按「独立训练器目录 → 工具根目录 → 递归搜索」顺序枚举，
    每个候选都做架构能力探测，记录拒绝原因，全程无允许清单/例外/人工确认。
    """
    model = base_model or BASE_MODEL
    arch = _gguf_architecture(model) if model.exists() else None
    names = ("llama-finetune.exe", "finetune.exe")
    ordered: list[Path] = []
    seen: set[str] = set()

    def push(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if rp.exists() and str(rp).lower() not in seen:
            seen.add(str(rp).lower())
            ordered.append(rp)

    for d in (TOOLS_DIR / "bin_finetune", TOOLS_DIR):
        for n in names:
            push(d / n)
    for n in names:
        for cand in sorted(TOOLS_DIR.rglob(n)):
            push(cand)

    rejects: list[dict] = []
    for cand in ordered:
        ok, why = _trainer_supports_arch(cand, arch)
        if ok:
            info = {"selected": str(cand), "arch": arch, "rejected": rejects,
                    "candidates": [str(x) for x in ordered]}
            logger.info("选用训练器 %s（arch=%s，候选 %d 个，拒绝 %d 个）",
                        cand, arch, len(ordered), len(rejects))
            return cand, info
        rejects.append({"path": str(cand), "reason": why})
        logger.warning("训练器不可用 %s：%s", cand, why)

    raise RealTrainFailed(
        "无可用训练器：候选均已拒绝（arch=%s）：%s"
        % (arch, "; ".join(f"{r['path']} → {r['reason']}" for r in rejects) or "无候选文件"),
        stage="toolchain",
        extra={"arch": arch, "rejected": rejects})


_LOSS_RE = re.compile(r"iter[=:\s]*(\d+)[^\n]*?loss[=:\s]*([0-9]+(?:\.[0-9]+)?)",
                      re.IGNORECASE)


def _parse_losses(log: str) -> list[float]:
    """从训练日志中抽取真实 loss 序列（llama-finetune/finetune.exe 输出）。"""
    out: list[float] = []

    def _push(val: str) -> None:
        try:
            f = float(val)
        except (TypeError, ValueError):
            return
        # [RSI-W4 2026-11-04] 排除 nan/inf，并丢弃 loss<=0 的占位行：训练器起步会打印
        # iter=0 loss=0.0，原实现把它当 best(min) → prev_loss=0，参数反馈方向反转。
        if f == f and 0.0 < f < 1e6:
            out.append(f)

    for _it, val in _LOSS_RE.findall(log or ""):
        _push(val)
    if not out:
        for ln in (log or "").splitlines():
            low = ln.lower()
            if "loss" not in low:
                continue
            m = re.search(r"loss[=:\s]+([0-9]+(?:\.[0-9]+)?)", low)
            if m:
                _push(m.group(1))
    return out


# ---------------------------------------------------------------------------
# [WSL-CUDA 2026-11-12] WSL 训练通道：探测 / 参数映射 / 下发 / 收产物
# ---------------------------------------------------------------------------
def _win_to_wsl_path(p: Path | str) -> str:
    """Windows 绝对路径 -> WSL 挂载路径（C:\\a\\b -> /mnt/c/a/b）。"""
    raw = str(p)
    try:
        raw = str(Path(p).resolve())
    except Exception:  # noqa: BLE001
        raw = str(p)
    if len(raw) >= 2 and raw[1] == ":":
        return "/mnt/" + raw[0].lower() + raw[2:].replace("\\", "/")
    return raw.replace("\\", "/")


_wsl_state: Optional[dict[str, Any]] = None


def wsl_probe(force: bool = False) -> dict[str, Any]:
    """探测 WSL CUDA 训练通道是否可用（结果缓存；force=True 重新探测）。"""
    global _wsl_state, WSL_TRAIN_BIN
    if _wsl_state is not None and not force:
        return dict(_wsl_state)
    info: dict[str, Any] = {
        "channel": "wsl", "enabled": bool(WSL_TRAIN_ENABLED),
        "distro": WSL_DISTRO, "trainer": WSL_TRAIN_BIN,
        "available": False, "reason": "",
    }
    if not WSL_TRAIN_ENABLED:
        info["reason"] = "disabled_by_env(V8_WSL_TRAIN=0)"
        _wsl_state = info
        return dict(info)
    # [WSL-CUDA-FIX] CPU 版 llama-finetune 训练到优化器阶段必崩
    # （GGML_ASSERT(*cur_backend_id != -1)，rc=134），探测必须校验 CUDA 后端：
    # 依候选顺序找可执行文件，用 ldd 判断是否链接 libggml-cuda，并锁定实际路径。
    _cands: list[str] = []
    for _c in (WSL_TRAIN_BIN,
               "/root/llama.cpp/build-cuda/bin/llama-finetune",
               "/root/llama.cpp/build/bin/llama-finetune"):
        if _c and _c not in _cands:
            _cands.append(_c)
    _ok = ""
    _nocuda = ""
    _last_err = ""
    _rc = 0
    for _cand in _cands:
        _q = "'" + _cand + "'"
        _cmd = ("if test -x " + _q + "; then "
                "if ldd " + _q + " 2>/dev/null | grep -q libggml-cuda; then "
                "echo TRAINER_OK; else echo TRAINER_NOCUDA; fi; "
                "else echo TRAINER_ABSENT; fi")
        try:
            _proc = subprocess.run(
                ["wsl.exe", "-d", WSL_DISTRO, "-u", "root", "--", "bash", "-lc", _cmd],
                capture_output=True, text=True, timeout=120,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as exc:  # noqa: BLE001 -- 探测失败只降级，不抛
            info["reason"] = "probe_error: " + type(exc).__name__ + ": " + str(exc)[:200]
            _wsl_state = info
            return dict(info)
        _rc = _proc.returncode
        _o = (_proc.stdout or "") + (_proc.stderr or "")
        if "TRAINER_OK" in _o:
            _ok = _cand
            break
        if "TRAINER_NOCUDA" in _o:
            _nocuda = _cand
            continue
        _last_err = _o
    if _ok:
        if _ok != WSL_TRAIN_BIN:
            logger.warning("[WSL] trainer switch: %s -> %s", WSL_TRAIN_BIN, _ok)
        WSL_TRAIN_BIN = _ok
        info["trainer"] = _ok
        info["available"] = True
        info["reason"] = "ok"
        # 内存预检：训练器需展开可写副本，内存不足时会在加载阶段静默卡死数十分钟，
        # 故在探针阶段就明确判定不可用并给出原因，避免上层以为训练在跑。
        _mg = _wsl_mem_guard()
        info["mem"] = _mg
        if not _mg.get("ok"):
            info["available"] = False
            info["reason"] = str(_mg.get("reason") or "insufficient_wsl_memory")
    elif _nocuda:
        info["trainer"] = _nocuda
        info["reason"] = "trainer_without_cuda: " + _nocuda
    else:
        info["reason"] = ("trainer_not_found rc=" + str(_rc) + ": "
                          + _tail_key_lines(_last_err, max_lines=3))

    _wsl_state = info
    logger.info("[WSL] 训练通道探测: available=%s reason=%s", info["available"], info["reason"])
    return dict(info)


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return int(default)


def _wsl_mem_guard(model_path: Optional[Path] = None) -> dict:
    """WSL 内存预检。

    llama-finetune 强制 load_mode=none（权重须可写），会额外展开一份 f32 副本，
    峰值内存约底座体积 2 倍。内存不足时进程不报错、只在加载阶段静默卡死数十分钟，
    上层会误以为训练在跑。故在探针阶段显式判定：可用内存 < 需求即拒绝并写明原因。
    """
    info: dict = {"ok": False, "reason": "unknown"}
    mp = Path(model_path) if model_path else (WSL_BASE_MODEL if WSL_BASE_MODEL.exists() else BASE_MODEL)
    try:
        size = mp.stat().st_size
    except Exception:  # noqa: BLE001
        size = 0
    need_gb = max(4.0, round((size * 2) / (1024 ** 3) + 2.0, 1))
    info["model"] = mp.name
    info["model_gb"] = round(size / (1024 ** 3), 2)
    info["need_gb"] = need_gb
    try:
        proc = subprocess.run(
            ["wsl.exe", "-d", WSL_DISTRO, "-u", "root", "--", "bash", "-lc",
             "grep -E '^(MemTotal|MemAvailable)' /proc/meminfo"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=25, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        avail_kb = None
        for ln in (proc.stdout or "").splitlines():
            parts = ln.split()
            if len(parts) >= 2 and parts[0].startswith("MemAvailable"):
                avail_kb = int(parts[1])  # /proc/meminfo 单位为 kB
        if avail_kb is None:
            info["ok"] = True  # 探测不到时不阻塞训练，仅记录
            info["reason"] = "mem_unknown"
            return info
        avail_gb = round(avail_kb / (1024 * 1024), 1)
        info["avail_gb"] = avail_gb
        if avail_gb < need_gb:
            info["reason"] = (
                "insufficient_wsl_memory: 可用 %.1fGB < 需要 %.1fGB（底座 %s %.2fGB x2 + 2GB 余量）；"
                "请调大 .wslconfig 的 memory，或用 V8_WSL_BASE_MODEL 指定更小底座"
                % (avail_gb, need_gb, mp.name, info["model_gb"])
            )
            return info
        info["ok"] = True
        info["reason"] = "ok"
    except Exception as e:  # noqa: BLE001
        info["ok"] = True  # 探测失败不阻塞，理由照实记录
        info["reason"] = "mem_probe_failed: %s" % e
    return info


def _wsl_train_args(train_jsonl: Path, cfg: "TrainConfig", out_wsl: str) -> list[str]:
    """把熵驱动超参映射到 WSL 内 CUDA 版 llama-finetune 的新版 CLI。

    新版 CLI 与 Windows 老 exe 参数体系不同：-m/-f/-c/-b/-ub/-lr/--epochs/-ngl/-o，
    不存在 --model-base / --train-data / --lora-out / --adam-iter，
    故不能直接复用 TrainConfig.to_args()，必须显式映射。
    """
    # ctx 下限 512：cfg.ctx 曾低至 194，会把每条样本截断到不足 1/4，训练等于空转。
    ctx = max(512, _env_int("V8_WSL_CTX", int(getattr(cfg, "ctx", 2048) or 2048)))
    train_jsonl = Path(train_jsonl)
    # 底座选择：训练器需可写的 f32 副本，f16 底座会撑爆 WSL 内存并静默卡死，默认走 q4_k_m。
    model_path = WSL_BASE_MODEL if WSL_BASE_MODEL.exists() else BASE_MODEL
    batch = max(1, _env_int("V8_WSL_BATCH", max(int(getattr(cfg, "batch_size", 4) or 4), 8)))
    # ubatch 曾固定 32，训练器告警「n_ubatch != n_ctx，K/V 投影不接收梯度」；
    # 实测 ubatch 提到 batch 大小步速不变，但能让 KV 投影获得梯度，故默认对齐 batch。
    ubatch = max(0, _env_int("V8_WSL_UBATCH", 0))
    epochs = _env_int("V8_WSL_EPOCHS", int(getattr(cfg, "epochs", -1) or 1))
    if epochs <= 0:
        epochs = 1
    ngl = _env_int("V8_WSL_NGL", _env_int("V8_TRAIN_NGL", 99))
    # 实测 22 线程（超订 16 核）与 16 线程步速一致，默认贴物理核数，避免调度抖动。
    threads = max(1, _env_int("V8_WSL_THREADS", min(16, os.cpu_count() or 8)))
    try:
        _lines = [ln for ln in train_jsonl.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except Exception:  # noqa: BLE001
        _lines = []
    n_lines = len(_lines)
    # 步数预算：训练器按 token 计步（步数≈总token/批大小），小样本集也会膨胀到上万步，
    # 故按 WSL_MAX_STEPS 反推最小批大小（仅在未显式指定 V8_WSL_BATCH 时生效）。
    _tok = 0
    for _ln in _lines:
        try:
            # 中文语料 1 字≈1 token（按 len/4 估算会低估约 4 倍，导致步数预算失效，
            # 实测 27 行 1.3 万字语料被算成 3192 token，实际跑 18 分钟仍未收敛）
            _tok += max(1, len(str(json.loads(_ln).get("text") or "")))
        except Exception:  # noqa: BLE001
            _tok += 384
    if _tok > 0 and _env_int("V8_WSL_BATCH", -1) <= 0:
        # 批大小直接取实测吞吐最优值 64（b=16→1300、32→1476、64→2229、128→1820 t/s，
        # b=128 因内存带宽饱和反而变慢）；单轮时长改由下方语料时间预算控制，
        # 不再按 WSL_MAX_STEPS 反推（反推得 26→规整成 16，白白丢掉 71% 吞吐）。
        _need = 64
        batch = max(batch, min(_need, 64))
    # 训练器断言 GGML_ASSERT(n_ctx_train % n_batch == 0)，曾用 -b 31 直接 SIGABRT(rc=134)，
    # 故批大小统一规整为不超过目标值的最大 2 的幂（1/2/4/8/16/32/64）。
    _p2 = 1
    while _p2 * 2 <= batch:
        _p2 *= 2
    batch = _p2
    if ubatch <= 0:
        ubatch = batch
    _u2 = 1
    while _u2 * 2 <= ubatch:
        _u2 *= 2
    ubatch = _u2
    # 单轮时长与语料量近似线性（0.23 s/字符）。超预算时按时间戳偏移做「轮转切片」：
    # 保持行序、每轮换起点，多轮迭代可覆盖全语料，避免每轮只学前几行。
    if WSL_TIME_BUDGET > 0 and WSL_SEC_PER_CHAR > 0 and _lines and _tok > 0:
        _budget_chars = max(1024, int(WSL_TIME_BUDGET / WSL_SEC_PER_CHAR))
        if _tok > _budget_chars:
            _rot = int(time.time()) % max(1, n_lines)
            _ord = _lines[_rot:] + _lines[:_rot]
            _pick, _acc = [], 0
            for _ln in _ord:
                try:
                    _c = max(1, len(str(json.loads(_ln).get("text") or "")))
                except Exception:  # noqa: BLE001
                    _c = 384
                _pick.append(_ln)
                _acc += _c
                if _acc >= _budget_chars:
                    break
            try:
                WSL_WORK_DIR.mkdir(parents=True, exist_ok=True)
                _sub = WSL_WORK_DIR / "wsl_train_sub.jsonl"
                _sub.write_text("\n".join(_pick) + "\n", encoding="utf-8")
                train_jsonl = _sub
                n_lines = len(_pick)
                logger.info("[WSL] 语料按时间预算切片: %d行/%d字 -> %d行/%d字 (budget=%ds)",
                            len(_lines), _tok, len(_pick), _acc, WSL_TIME_BUDGET)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[WSL] 语料切片失败，回退全量语料: %s", exc)
    val_split = os.environ.get("V8_WSL_VAL_SPLIT", "0.05" if n_lines >= 20 else "0")
    return [
        WSL_TRAIN_BIN,
        "-m", _win_to_wsl_path(model_path),
        "-f", _win_to_wsl_path(train_jsonl),
        "-c", str(ctx), "-b", str(batch), "-ub", str(ubatch),
        "--epochs", str(epochs),
        "-lr", str(float(getattr(cfg, "learning_rate", 2e-4) or 2e-4)),
        "--optimizer", os.environ.get("V8_WSL_OPTIMIZER", "adamw"),
        "--threads", str(threads),
        "-ngl", str(ngl),
        # CPU 路径下 -fa on 比 auto 快约 7%（实测 2229 vs 2074 t/s）
        "-fa", os.environ.get("V8_WSL_FA", "on"),
        "--val-split", str(val_split),
        "-o", out_wsl,
    ]


_WSL_LOSS_RES = (
    re.compile(r"(?:iter|step|epoch)[^\n]{0,40}?loss\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", re.I),
    re.compile(r"train(?:ing)?\s+loss\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", re.I),
    re.compile(r"val(?:idation)?\s+loss\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)", re.I),
    re.compile(r"\bloss\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", re.I),
)


def _parse_wsl_losses(log: str) -> list[float]:
    """解析 WSL CUDA 训练日志里的 loss 序列（先套旧格式，再按新版输出兜底）。"""
    text = log or ""
    out = _parse_losses(text)
    if out:
        return out
    for rx in _WSL_LOSS_RES:
        for m in rx.findall(text):
            try:
                v = float(m)
            except (TypeError, ValueError):
                continue
            if v == v and 0.0 < v < 1e6:
                out.append(v)
        if out:
            break
    return out


def _run_wsl_finetune(train_jsonl: Path, cfg: "TrainConfig", *,
                      stamp: Optional[str] = None) -> tuple[Path, str, list[str]]:
    """在 WSL Ubuntu 内用 CUDA 版 llama-finetune 真实训练，并收下产物。

    Windows 侧只做三件事：生成语料（调用方已完成）、下发命令、等待并校验产物。
    返回 (权重路径, 训练日志, 实际命令行)；失败抛 RealTrainFailed（保留 rc/stderr）。
    """
    stamp = stamp or time.strftime("%Y%m%d_%H%M%S")
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        WSL_WORK_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as exc:  # noqa: BLE001
        raise RealTrainFailed(f"WSL 产物目录不可写: {WSL_WORK_DIR} ({exc})",
                              stage="workdir") from exc
    out_win = WSL_WORK_DIR / ("wsl_ft_" + stamp + ".gguf")
    # 训练前内存预检：内存不足时训练器会静默卡在加载阶段，宁可明确失败也不空等。
    _mg = _wsl_mem_guard()
    if not _mg.get("ok"):
        raise RealTrainFailed(
            "WSL 内存不足，拒绝启动训练：" + str(_mg.get("reason")),
            stage="precheck", extra={"channel": "wsl", "mem": _mg})
    logger.info("[WSL] 内存预检通过：可用 %sGB / 需要 %sGB（底座 %s）",
                _mg.get("avail_gb"), _mg.get("need_gb"), _mg.get("model"))
    inner = _wsl_train_args(train_jsonl, cfg, _win_to_wsl_path(out_win))
    # [WSL-LOG-FIX] wsl.exe 在命令不含管道时会把子进程 stdout 直连控制台，
    # Windows 侧管道捕获为空（曾导致训练日志仅 16 字节、loss 解析恒空）；
    # 末尾接 `2>&1 | cat` 强制走管道，pipefail 保证训练失败码仍能透出。
    inner_cmd = "set -o pipefail; " + " ".join(inner) + " 2>&1 | cat"
    wsl_cmd = ["wsl.exe", "-d", WSL_DISTRO, "-u", "root", "--", "bash", "-lc", inner_cmd]
    logger.info("[WSL] 下发训练任务(熵=%s tier=%s): %s",
                getattr(cfg, "entropy", None), getattr(cfg, "entropy_tier", ""), " ".join(inner))
    t0 = time.time()
    try:
        proc = subprocess.run(wsl_cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=WSL_TRAIN_TIMEOUT,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        _err = exc.stderr if isinstance(exc.stderr, str) else ""
        raise RealTrainFailed(
            f"WSL 训练超时（>{WSL_TRAIN_TIMEOUT}s）: {str(_err)[-200:]}",
            stage="timeout", stderr_tail=_tail_key_lines(str(_err)),
            extra={"channel": "wsl", "cmd": " ".join(inner)}) from exc
    elapsed = time.time() - t0
    log = (proc.stdout or "") + "\n---STDERR---\n" + (proc.stderr or "")
    log_path = ARTIFACTS_DIR / ("wsl_train_" + stamp + ".log")
    log_ref = str(log_path)
    try:
        log_path.write_text(log, encoding="utf-8")
    except Exception:  # noqa: BLE001
        log_ref = ""
    if proc.returncode != 0 or not out_win.exists() or out_win.stat().st_size <= 0:
        raise RealTrainFailed(
            "WSL 训练失败 rc=" + str(proc.returncode)
            + ("" if out_win.exists() else "/产物缺失") + ": " + log[-300:],
            stage=("no_artifact" if proc.returncode == 0 else "run"),
            returncode=proc.returncode, stderr_tail=_tail_key_lines(proc.stderr or log),
            extra={"channel": "wsl", "cmd": " ".join(inner), "log": log_ref})
    try:
        magic = out_win.open("rb").read(4)
    except Exception:  # noqa: BLE001
        magic = b""
    if magic != b"GGUF":
        raise RealTrainFailed(f"WSL 产物魔数非 GGUF: {magic!r}（{out_win}）",
                              stage="format", extra={"channel": "wsl", "artifact": str(out_win)})
    weight_path = out_win
    if WSL_COPY_TO_ARTIFACTS:
        dst = ARTIFACTS_DIR / ("wsl_finetuned_" + stamp + ".gguf")
        try:
            shutil.copy2(out_win, dst)
            weight_path = dst
        except Exception as exc:  # noqa: BLE001
            raise RealTrainFailed(f"WSL 产物回收失败: {exc}", stage="collect") from exc
    logger.info("[WSL] 训练完成 %.0fs，产物 %.2f GB -> %s",
                elapsed, weight_path.stat().st_size / 1e9, weight_path)
    return weight_path, log, inner


def _wsl_try_real_finetune(train_jsonl: Path, adam_iter: int,
                           samples: list[dict[str, Any]],
                           cfg: Optional["TrainConfig"] = None) -> tuple[Path, str]:
    """_try_real_finetune 的 WSL 分支：真实训练 + loss 抽取 + 权重登记。"""
    train_cfg = cfg or TrainConfig.from_entropy()
    if adam_iter and train_cfg.entropy is None:
        train_cfg.adam_iter = int(adam_iter)
        train_cfg.epochs = -1
    weight_path, log, cmd = _run_wsl_finetune(train_jsonl, train_cfg)
    losses = _parse_wsl_losses(log)
    best = min(losses) if losses else None
    if not losses:
        logger.warning("[WSL] 训练成功但未解析到 loss（日志尾部: %s）", log[-200:])
    stamp = time.strftime("%Y%m%d_%H%M%S")
    try:
        from . import weight_registry as _wr
        art_id = f"wgh_weights_wsl_{stamp}"
        node = _wr.register_weight(
            art_id, weight_path, loss=best, loss_history=losses,
            entropy=train_cfg.entropy, train_params=train_cfg.to_meta(),
            source={"train_data": str(train_jsonl), "samples": len(samples or []),
                    "entry": "_wsl_try_real_finetune", "channel": "wsl",
                    "cmd": " ".join(cmd)},
            tool=WSL_TRAIN_BIN, base_model=str(BASE_MODEL),
            adapter_path=None, merged_path=str(weight_path),
            extra={"channel": "wsl", "distro": WSL_DISTRO,
                   "train_log_tail": _tail_key_lines(log, max_lines=6)},
            deploy=True)
        log += f"\n[WSL-CUDA] 权重已登记 artifact_id={art_id} loss={best} status={node.get('status')}\n"
    except Exception as exc:  # noqa: BLE001 —— 登记失败必须暴露，绝不静默
        raise RealTrainFailed(
            f"训练成功但权重登记失败: {type(exc).__name__}: {exc}",
            stage="registry", extra={"channel": "wsl", "artifact": str(weight_path)}) from exc
    return weight_path, log


def _try_real_finetune(train_jsonl: Path, adam_iter: int,
                       samples: list[dict[str, Any]],
                       cfg: Optional["TrainConfig"] = None) -> tuple[Path, str]:
    """对子系统训练集做真实 LoRA 微调（参数真实进入训练进程）。

    仅当 base 模型与工具链存在时尝试；超时/内存不足会抛异常由上层降级。
    """
    # [WSL-CUDA 2026-11-12] 优先走 WSL CUDA 通道（Windows 侧只下发/等待/收产物）
    _wsl = wsl_probe()
    if _wsl.get("available"):
        logger.info("[WSL] 启用 WSL CUDA 训练通道（distro=%s）", _wsl.get("distro"))
        return _wsl_try_real_finetune(train_jsonl, adam_iter, samples, cfg)
    logger.info("[WSL] 通道不可用，回退 Windows exe: %s", _wsl.get("reason"))
    ft, tool_info = select_trainer()
    if not BASE_MODEL.exists():
        raise RealTrainFailed(f"基础模型不存在: {BASE_MODEL}", stage="base_model")
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    lora_out = ARTIFACTS_DIR / f"wgh_lora_{stamp}.lora"
    ckpt_dir = ARTIFACTS_DIR / f"wgh_ckpt_{stamp}"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    # [RSI-W3 2026-11-04] 熵派生参数真实进入训练进程：不再写死 --threads 4，
    # 而是用 TrainConfig.to_args() 输出与训练器 CLI 对齐的完整超参。
    train_cfg = cfg or TrainConfig.from_entropy()
    if adam_iter and train_cfg.entropy is None:
        # 仅当熵不可得时才接受外部显式步数（熵可得时步数由熵唯一决定，避免旁路覆盖）
        train_cfg.adam_iter = int(adam_iter)
        train_cfg.epochs = -1
    cmd = [str(ft), "--model-base", str(BASE_MODEL), "--train-data", str(train_jsonl),
           "--lora-out", str(lora_out),
           "--checkpoint-out", str(ckpt_dir / "checkpoint-LATEST.gguf")] + train_cfg.to_args()
    logger.info("真实微调启动(熵驱动=%s, tier=%s): %s",
                train_cfg.entropy, train_cfg.entropy_tier, " ".join(cmd))
    # [A7-FIX 2026-11-04] 失败路径统一保留 rc + stderr 关键行：
    #  · 非零退出码 → RealTrainFailed(returncode, stderr_tail)
    #  · 超时        → 保留 TimeoutExpired 携带的 stderr 尾部
    #  · 产物缺失    → rc=0 但无 lora 也要判失败，禁止静默降级
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=WGH_TRAIN_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        _out = exc.stdout if isinstance(exc.stdout, str) else (
            (exc.stdout or b"").decode("utf-8", "replace")
            if isinstance(exc.stdout, (bytes, bytearray)) else "")
        _err = exc.stderr if isinstance(exc.stderr, str) else (
            (exc.stderr or b"").decode("utf-8", "replace")
            if isinstance(exc.stderr, (bytes, bytearray)) else "")
        raise RealTrainFailed(
            f"finetune 超时（>{WGH_TRAIN_TIMEOUT}s）: {(str(_err) or str(_out))[-200:]}",
            stage="timeout", stderr_tail=_tail_key_lines(f"{_err}\n{_out}")) from exc
    log = (proc.stdout or "") + (proc.stderr or "")
    stderr_key = _tail_key_lines(proc.stderr or "") or _tail_key_lines(log)
    if proc.returncode != 0 or not lora_out.exists():
        raise RealTrainFailed(
            f"finetune 失败 rc={proc.returncode}"
            f"{'' if lora_out.exists() else '/lora 产物缺失'}: {log[-300:]}",
            stage=("no_artifact" if proc.returncode == 0 else "run"),
            returncode=proc.returncode, stderr_tail=stderr_key,
            extra={"lora_out": str(lora_out),
                   "tool": str(ft),
                   "stdout_tail": _tail_key_lines(proc.stdout or "", max_lines=4)})

    # [RSI-W4 2026-11-04] 真实 loss 抽取 + 权重登记（闭环下行入口）
    losses = _parse_losses(log)
    best = min(losses) if losses else None
    ckpt = ckpt_dir / "checkpoint-LATEST.gguf"
    weight_file = ckpt if ckpt.exists() else lora_out
    if not losses:
        logger.warning("训练成功但未解析到 loss（日志尾部: %s）", log[-200:])
    try:
        from . import weight_registry as _wr
        art_id = f"wgh_weights_{stamp}"
        node = _wr.register_weight(
            art_id,
            weight_file,
            loss=best,
            loss_history=losses,
            entropy=train_cfg.entropy,
            train_params=train_cfg.to_meta(),
            source={"train_data": str(train_jsonl), "samples": len(samples or []),
                    "entry": "_try_real_finetune",
                    "cmd": " ".join(cmd)},
            tool=str(ft),
            base_model=str(BASE_MODEL),
            adapter_path=lora_out,
            merged_path=str(ckpt) if ckpt.exists() else None,
            extra={"tool_selection": tool_info,
                   "train_log_tail": _tail_key_lines(log, max_lines=6)},
            deploy=True,
        )
        log += f"\n[RSI-W4] 权重已登记 artifact_id={art_id} loss={best} status={node.get('status')}\n"
    except Exception as exc:  # noqa: BLE001 —— 登记失败必须暴露，绝不静默
        raise RealTrainFailed(
            f"训练成功但权重登记失败: {type(exc).__name__}: {exc}",
            stage="registry", extra={"lora_out": str(lora_out)}) from exc
    return lora_out, log


# ---------------------------------------------------------------------------
# 微调引擎
# ---------------------------------------------------------------------------
class SelfFinetuneEngine:
    """自动微调闭环主引擎。"""

    def __init__(self, train_cfg: Optional[TrainConfig] = None) -> None:
        # [RSI-W3 2026-11-04] 默认配置改为熵驱动派生（不再是固定死值手工超参）
        self.cfg = train_cfg or TrainConfig.from_entropy()
        self.tools_dir: Optional[Path] = None
        self.last_artifact_id: Optional[str] = None
        self.last_train_channel: str = ""
        self.last_train_loss: Optional[float] = None
        for d in (DATA_DIR, ARTIFACTS_DIR, REPORT_DIR, BACKUPS_DIR):
            d.mkdir(parents=True, exist_ok=True)

    # -- 工具定位 ------------------------------------------------------------
    def _tool(self, name: str) -> Path:
        if self.tools_dir is None:
            self.tools_dir = ensure_toolchain()
        p = self.tools_dir / name
        if not p.exists():
            raise ToolchainError(f"工具缺失: {p}")
        return p

    # -- 1. 数据采集 ----------------------------------------------------------
    def collect(self) -> Path:
        samples = DataCollector().collect()
        if not samples:
            raise RuntimeError("未采集到任何训练样本（请先积累对话/迭代经验）")
        return DataCollector().write(samples)

    # -- 2. LoRA 微调 ----------------------------------------------------------
    def _train_via_wsl(self, train_data: Path, cfg: "TrainConfig") -> Path:
        """[WSL-CUDA 2026-11-12] 由 WSL CUDA 通道承担真实训练。

        Windows 侧只负责：语料已在本地生成 -> 下发命令 -> 等待结果 -> 校验并收下产物。
        """
        from . import train_gate as _tg
        from . import weight_registry as _wr
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        weight_path, log_text, cmd = _run_wsl_finetune(train_data, cfg, stamp=stamp)
        self.last_train_channel = "wsl"
        losses = _parse_wsl_losses(log_text)
        best = min(losses) if losses else None
        self.last_train_loss = best
        verdict = _tg.deploy_decision(
            log_text, losses=losses, ctx=getattr(cfg, "ctx", None),
            train_path=train_data, adapter_path=weight_path)
        logger.info("[WSL] %s", _tg.summary_line(verdict))
        art_id = f"wgh_weights_wsl_{stamp}"
        node = _wr.register_weight(
            art_id, weight_path, loss=best, loss_history=losses,
            entropy=cfg.entropy, train_params=cfg.to_meta(),
            source={"train_data": str(train_data), "channel": "wsl",
                    "cmd": " ".join(cmd), "gate": verdict},
            tool=WSL_TRAIN_BIN, base_model=str(BASE_MODEL),
            adapter_path=None, merged_path=str(weight_path),
            extra={"channel": "wsl", "distro": WSL_DISTRO,
                   "gate_ok": verdict.get("ok"),
                   "train_log_tail": _tail_key_lines(log_text, max_lines=6)},
            deploy=bool(verdict.get("ok")))
        self.last_artifact_id = art_id
        logger.info("[WSL] 权重已登记 %s status=%s loss=%s",
                    art_id, node.get("status"), best)
        return weight_path

    def train(self, train_data: Optional[Path] = None, adam_iter: Optional[int] = None) -> Path:
        train_data = train_data or (DATA_DIR / "train.jsonl")
        if not train_data.exists():
            train_data = self.collect()
        if not BASE_MODEL.exists():
            raise ToolchainError(f"基础模型不存在: {BASE_MODEL}")

        cfg = self.cfg
        if adam_iter is not None and cfg.entropy is None:
            cfg.adam_iter = adam_iter
        # [P1-WEIGHT-OPT 2026-11-05] 训练前置有效性闸：数据规模/结构/上下文不达标即拒绝，
        # 不再空烧 GPU 与磁盘（实测原实现用 4 条/287 token 数据 + ctx=64 训练，产物零贡献）。
        from . import train_gate as _tg
        _pf = _tg.preflight(train_data, ctx=getattr(cfg, "ctx", None))
        if not _pf.get("ok"):
            logger.warning("训练前置闸拒绝: %s", _tg.summary_line(_pf))
            raise RealTrainFailed(
                f"训练前置闸拒绝: {_pf.get('reason')} (stat={_pf.get('stat')})",
                stage="preflight")
        logger.info(_tg.summary_line(_pf))
        # [WSL-CUDA 2026-11-12] 通道选择：WSL CUDA 可用即由它承担真实训练，
        # 本侧只下发任务、等待结果、收下产物（不可用时保持原 Windows exe 路径）
        _wsl = wsl_probe()
        if _wsl.get("available"):
            logger.info("[WSL] 启用 WSL CUDA 训练通道（distro=%s）", _wsl.get("distro"))
            return self._train_via_wsl(train_data, cfg)
        logger.info("[WSL] 通道不可用，回退 Windows exe: %s", _wsl.get("reason"))
        self.last_train_channel = "windows_exe"
        # [RSI-W2 2026-11-04] 不用固定文件名取工具，改为按基础模型架构能力探测
        finetune, tool_info = select_trainer()
        stamp = time.strftime('%Y%m%d_%H%M%S')
        lora_out = ARTIFACTS_DIR / f"adapter-{stamp}.lora"
        # [P1-WEIGHT-OPT 2026-11-05] GPU 卸载：原命令不含任何 GPU 参数，15.2GB f16 基座全程
        # 跑 CPU（实测约 250 秒/步，7 步耗 29 分钟），这使"跑完 1 个 epoch"在物理上不可能，
        # 日志里 completed train_epochs=0 / seen train_samples=0 即由此产生。
        _ngl = int(os.environ.get("V8_TRAIN_NGL", "99"))
        _gpu_args = ["-ngl", str(_ngl)] if _ngl > 0 else []
        cmd = [
            str(finetune),
            "--model-base", str(BASE_MODEL),
            "--train-data", str(train_data),
            "--lora-out", str(lora_out),
        ] + _gpu_args + cfg.to_args()
        logger.info("执行微调(熵=%s tier=%s): %s", cfg.entropy, cfg.entropy_tier, " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log_path = ARTIFACTS_DIR / f"train-{lora_out.stem}.log"
        log_text = proc.stdout + "\n---STDERR---\n" + proc.stderr
        log_path.write_text(log_text, encoding="utf-8")
        if proc.returncode != 0 or not lora_out.exists():
            raise RuntimeError(f"微调失败（exit={proc.returncode}），日志: {log_path}")
        # [P1-WEIGHT-OPT 2026-11-05] 格式归一：实测 llama-finetune 落盘的是自研 algg 容器
        # （魔数 b'algg'），llama.cpp 加载直接报 invalid magic characters，注册表里 24/24 个
        # 标为 deployed 的权重实际一个都挂不上。此处自动转 GGUF 并校验魔数，失败即训练失败。
        lora_usable = lora_out
        try:
            _magic = lora_out.open("rb").read(4)
        except Exception:  # noqa: BLE001
            _magic = b""
        if _magic != b"GGUF":
            try:
                from .convert_algg_to_gguf import convert_algg_to_gguf as _algg2gguf
                _gguf_out = lora_out.with_suffix(".lora.gguf")
                _n_t, _n_b = _algg2gguf(str(lora_out), str(_gguf_out), meta={
                    "general.type": "adapter", "general.architecture": "qwen2",
                    "adapter.type": "lora", "adapter.lora.alpha": float(cfg.lora_alpha)})
                if _gguf_out.open("rb").read(4) != b"GGUF":
                    raise RealTrainFailed("LoRA 转换后魔数非 GGUF", stage="convert")
                lora_usable = _gguf_out
                logger.info("LoRA 已归一为 GGUF: %s（%d tensors / %d bytes）",
                            _gguf_out, _n_t, _n_b)
            except RealTrainFailed:
                raise
            except Exception as exc:  # noqa: BLE001
                raise RealTrainFailed(f"LoRA 格式归一失败: {exc!r}", stage="convert") from exc
        logger.info("LoRA 产物: %s", lora_usable)
        # [RSI-W4 2026-11-04] 真实 loss + 权重登记（下一轮可读回）
        losses = _parse_losses(log_text)
        best = min(losses) if losses else None
        self.last_train_loss = best
        from . import weight_registry as _wr
        from . import train_gate as _tg
        # [P1-WEIGHT-OPT 2026-11-05] 部署硬闸：无真实训练证据（0 epoch / 0 sample）或损失
        # 劣于随机基线的产物，只登记不部署，杜绝"空壳权重"占住 deployed 名额。
        _dd = _tg.deploy_decision(log_text, losses, ctx=getattr(cfg, "ctx", None),
                                  train_path=train_data, adapter_path=lora_usable)
        logger.info(_tg.summary_line(_dd))
        art_id = f"wgh_weights_engine_{stamp}"
        _wr.register_weight(
            art_id, lora_usable, loss=best, loss_history=losses,
            entropy=cfg.entropy, train_params=cfg.to_meta(),
            source={"train_data": str(train_data), "entry": "SelfFinetuneEngine.train",
                    "cmd": " ".join(cmd)},
            tool=str(finetune), base_model=str(BASE_MODEL),
            adapter_path=lora_out,
            extra={"tool_selection": tool_info,
                   "train_log_tail": _tail_key_lines(log_text, max_lines=6),
                   "train_gate": {k: _dd.get(k) for k in
                                  ("ok", "reason", "best_loss", "loss_points", "random_baseline")}},
            deploy=bool(_dd.get("ok")),
        )
        self.last_artifact_id = art_id
        return lora_out

    # -- 3. 合并 GGUF -----------------------------------------------------------
    def merge(self, lora: Path) -> Path:
        if not lora.exists():
            raise ToolchainError(f"LoRA 不存在: {lora}")
        gguf_tool = self._tool("llama-gguf.exe")
        out = ARTIFACTS_DIR / f"merged-{lora.stem.replace('adapter-', '')}.gguf"
        cmd = [
            str(gguf_tool),
            "lora-merge",
            "--model", str(BASE_MODEL),
            "--lora", str(lora),
            "--output", str(out),
        ]
        logger.info("合并 GGUF: %s", " ".join(cmd))
        proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0 or not out.exists():
            log_path = ARTIFACTS_DIR / f"merge-{lora.stem}.log"
            log_path.write_text(proc.stdout + "\n---STDERR---\n" + proc.stderr, encoding="utf-8")
            raise RuntimeError(f"合并失败（exit={proc.returncode}），日志: {log_path}")
        logger.info("合并产物: %s (%.1f MB)", out, out.stat().st_size / 1e6)
        return out

    # -- 4. 沙箱回归验证 ---------------------------------------------------------
    VALIDATE_QA: list[tuple[str, str]] = [
        ("计算 17 * 23 等于多少？", "391"),
        ("IRE-AGI V8 是什么？", "智能体"),
        ("请用一句话介绍你自己。", "助手"),
    ]

    def validate(self, model: Path) -> dict[str, Any]:
        """加载新模型跑评测样本，输出质量报告（新进程隔离，不污染 GUI 推理）。"""
        script = r"""
import json, sys, time
sys.stdout.reconfigure(encoding='utf-8')
model_path = sys.argv[1]
qa = json.loads(sys.argv[2])
from llama_cpp import Llama
t0 = time.time()
llm = Llama(model_path=model_path, n_gpu_layers=-1, n_ctx=2048, verbose=False)
load_s = time.time() - t0
results = []
for q, kw in qa:
    t0 = time.time()
    out = llm.create_chat_completion(
        messages=[{"role": "user", "content": q}],
        temperature=0.2, max_tokens=256,
    )
    text = ((out.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    results.append({"q": q, "kw": kw, "hit": kw in text, "len": len(text), "dur": round(time.time() - t0, 2)})
print(json.dumps({"load_s": round(load_s, 1), "results": results}, ensure_ascii=False))
"""
        qa_json = json.dumps(self.VALIDATE_QA, ensure_ascii=False)
        code = r"""
import sys, json, subprocess
code = sys.argv[1]; model = sys.argv[2]; qa = sys.argv[3]
r = subprocess.run([sys.executable, "-c", code, model, qa], capture_output=True, text=True, timeout=1800, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
sys.stdout.write(r.stdout[-4000:])
if r.returncode != 0:
    sys.stderr.write(r.stderr[-2000:])
    sys.exit(r.returncode)
"""
        proc = subprocess.run(
            [sys.executable, "-c", code, script, str(model), qa_json],
            capture_output=True, text=True, timeout=1900,
         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if proc.returncode != 0:
            raise RuntimeError(f"验证执行失败: {proc.stderr[-2000:]}")
        report = json.loads(proc.stdout.strip().splitlines()[-1])
        report["model"] = str(model)
        report["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        hits = [r for r in report["results"] if r["hit"]]
        report["pass"] = len(hits) == len(report["results"])
        report_path = REPORT_DIR / f"validate-{time.strftime('%Y%m%d_%H%M%S')}.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("验证报告: %s pass=%s", report_path, report["pass"])
        # [RSI-W4 2026-11-04] 效果真实回填：部署后的验证结果写回同一 registry 节点，
        # 下一轮训练通过 entropy_train_params.latest_previous_loss 读回，形成闭环。
        if self.last_artifact_id:
            try:
                from . import weight_registry as _wr
                _wr.record_effect(self.last_artifact_id, {
                    "kind": "validate",
                    "model": str(model),
                    "pass": report.get("pass"),
                    "hit_rate": round(len(hits) / max(1, len(report["results"])), 4),
                    "checks": [{"q": r.get("q"), "hit": r.get("hit"), "dur": r.get("dur")}
                               for r in report["results"]],
                    "load_s": report.get("load_s"),
                    "report_path": str(report_path),
                }, guidance={"next_entropy_hint": "low_pass" if not report.get("pass") else "keep"})
            except Exception as exc:  # noqa: BLE001
                logger.warning("效果回填失败（不静默）: %s", exc)
        return report

    # -- 5. 热替换 --------------------------------------------------------------
    def swap(self, merged: Path) -> Path:
        """备份旧模型并部署新模型；被占用时用 ft 文件名并更新 config。"""
        if not merged.exists():
            raise ToolchainError(f"待部署模型不存在: {merged}")

        # 备份旧模型
        bak = BACKUPS_DIR / f"{BASE_MODEL.stem}.bak_{time.strftime('%Y%m%d_%H%M%S')}.gguf"
        shutil.copy2(str(BASE_MODEL), str(bak))
        logger.info("旧模型已备份: %s", bak)

        deployed: Optional[Path] = None
        try:
            os.replace(str(BASE_MODEL), str(BACKUP_MODEL))  # 移走旧文件探测占用
            os.replace(str(merged), str(BASE_MODEL))        # 新模型占原文件名
            deployed = BASE_MODEL
        except OSError:
            logger.warning("原模型文件被占用，改用候选文件名部署")
            shutil.copy2(str(merged), str(FT_MODEL))
            deployed = FT_MODEL
            self._update_model_candidates(FT_MODEL)

        # 状态记录
        self._record_finetune(merged, deployed, bak)
        logger.info("模型已热替换: %s", deployed)
        return deployed

    def _update_model_candidates(self, new_model: Path) -> None:
        """把新模型插入 config.MODEL_CANDIDATES 首位（保留源码备份）。"""
        cfg_path = config.__file__
        src = Path(cfg_path).read_text(encoding="utf-8")
        if str(new_model).replace("\\", "/") in src.replace("\\", "/"):
            return
        bak = Path(cfg_path).with_suffix(".py.bak_finetune")
        if not bak.exists():
            bak.write_text(src, encoding="utf-8")
        new_entry = f'    MODELS_DIR / "{new_model.name}",'
        src2 = re.sub(
            r"MODEL_CANDIDATES\s*=\s*\[",
            "MODEL_CANDIDATES = [\n" + new_entry,
            src,
            count=1,
        )
        Path(cfg_path).write_text(src2, encoding="utf-8")
        logger.info("config.MODEL_CANDIDATES 已更新，备份: %s", bak)

    # -- 6. 状态记录 -------------------------------------------------------------
    def _record_finetune(self, merged: Path, deployed: Path, backup: Path) -> None:
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "kind": "FINETUNE",
            "status": "DEPLOYED",
            "merged_model": str(merged),
            "deployed_model": str(deployed),
            "backup_model": str(backup),
            "train_data": str(DATA_DIR / "train.jsonl"),
            "cfg": {
                "batch_size": self.cfg.batch_size,
                "adam_iter": self.cfg.adam_iter,
                "lora_r": self.cfg.lora_r,
            },
        }
        if ITER_LOG.exists():
            try:
                data = json.loads(ITER_LOG.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                data = {"iterations": []}
        else:
            data = {"iterations": []}
        data.setdefault("iterations", []).append(entry)
        ITER_LOG.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("微调记录已写入 %s", ITER_LOG)

    # -- 全流程 ---------------------------------------------------------------
    def pipeline(self, adam_iter: Optional[int] = None, auto_swap: bool = True) -> dict[str, Any]:
        """执行 collect -> train -> merge -> validate -> swap 全流程。"""
        steps: dict[str, Any] = {}
        steps["train_data"] = str(self.collect())
        lora = self.train(adam_iter=adam_iter)
        steps["lora"] = str(lora)
        # [WSL-CUDA 2026-11-12] WSL 通道直接产出完整 GGUF 权重，无需 lora-merge
        if getattr(self, "last_train_channel", "") == "wsl":
            merged = lora
            steps["merge"] = "SKIPPED(wsl_full_model)"
            logger.info("[WSL] 跳过 merge：WSL 产物为完整模型 %s", lora)
        else:
            merged = self.merge(lora)
        steps["merged"] = str(merged)
        report = self.validate(merged)
        steps["validate"] = report
        if not report["pass"]:
            steps["swap"] = "SKIPPED（验证未通过，未部署）"
            logger.warning("验证未通过，保留产物不部署: %s", merged)
            return steps
        if auto_swap:
            deployed = self.swap(merged)
            steps["deployed"] = str(deployed)
        else:
            steps["deployed"] = "SKIPPED（--no-swap）"
        return steps

    # -- 状态 ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "base_model": str(BASE_MODEL) if BASE_MODEL.exists() else None,
            "base_model_exists": BASE_MODEL.exists(),
            # 根目录 llama-finetune/llama-gguf（新版包）或 b2000/finetune.exe（旧版包，真实权重链路）
            "toolchain_ready": (
                ((TOOLS_DIR / "llama-finetune.exe").exists() and (TOOLS_DIR / "llama-gguf.exe").exists())
                or (TOOLS_DIR / "b2000" / "finetune.exe").exists()
            ),
            "train_data": str(DATA_DIR / "train.jsonl") if (DATA_DIR / "train.jsonl").exists() else None,
            "last_artifacts": sorted(str(p) for p in ARTIFACTS_DIR.glob("merged-*.gguf"))[-3:] if ARTIFACTS_DIR.exists() else [],
            "wsl_channel": wsl_probe(), "backups": sorted(str(p) for p in BACKUPS_DIR.glob("*.gguf"))[-3:] if BACKUPS_DIR.exists() else [],
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="IRE-AGI V8 自动微调闭环")
    parser.add_argument("--status", action="store_true", help="查看微调闭环状态")
    parser.add_argument("--collect", action="store_true", help="采集并清洗训练数据")
    parser.add_argument("--train", action="store_true", help="执行 LoRA 微调")
    parser.add_argument("--merge", action="store_true", help="合并 LoRA 到 GGUF")
    parser.add_argument("--validate", action="store_true", help="沙箱回归验证")
    parser.add_argument("--swap", action="store_true", help="热替换模型")
    parser.add_argument("--pipeline", action="store_true", help="全流程（collect->train->merge->validate->swap）")
    parser.add_argument("--iter", type=int, default=None, help="覆盖训练迭代数")
    parser.add_argument("--lora", type=str, default=None, help="指定 LoRA 文件")
    parser.add_argument("--merged", type=str, default=None, help="指定合并模型文件")
    parser.add_argument("--no-swap", action="store_true", help="pipeline 验证后不部署")
    # -- WGH 阶段三：微调权重闭环 + 自举 -----------------------------------
    parser.add_argument("--wgh-data", type=str, default=None,
                        help="子系统训练数据目录（默认 sandbox/wgh_train_data）")
    parser.add_argument("--wgh-collect", action="store_true",
                        help="消费子系统训练数据并写出 wgh_train.jsonl（含低质量过滤）")
    parser.add_argument("--wgh-evaluate", action="store_true",
                        help="对子系统样本执行质量评估（loss/准确率/幻觉率量化）")
    parser.add_argument("--wgh-artifact", action="store_true",
                        help="将权重文件封装为 WGH-Artifact(weights)，默认 draft")
    parser.add_argument("--pipeline-wgh", action="store_true",
                        help="WGH 全链路：collect -> evaluate -> (可选真实微调) -> weights artifact")
    parser.add_argument("--wgh-train", action="store_true",
                        help="尝试真实微调（finetune.exe 小步数 LoRA）")
    parser.add_argument("--wgh-iter", type=int, default=1,
                        help="真实微调迭代步数（默认 1，小步数冒烟）")
    parser.add_argument("--wgh-offline", dest="wgh_offline", action="store_true",
                        default=None, help="强制离线演练模式（不尝试真实微调）")
    parser.add_argument("--wgh-real", dest="wgh_offline", action="store_false",
                        help="强制尝试真实微调（--pipeline-wgh 配合）")
    parser.add_argument("--wgh-artifact-id", type=str, default=None,
                        help="权重产物 artifact_id（默认自动生成）")
    parser.add_argument("--wgh-origin", type=str, default=WGH_DEFAULT_ORIGIN,
                        help="产出子代理域（默认 wgh-sub-file）")
    parser.add_argument("--wgh-generated-by", type=str, default=WGH_DEFAULT_GENERATED_BY,
                        help="演化引擎标识（默认 wgh_self_finetune）")
    parser.add_argument("--wgh-parent", type=str, default=None,
                        help="父产物 artifact_id（版本继承）")
    # [REAL-WEIGHT 2026-11-04] 占位权重默认不允许被封装为权重产物：
    # 历史 154 个 597B 占位仅凭"文件存在"通过 gate 并被 deploy，闭环虚假成立。
    parser.add_argument("--allow-standin", dest="allow_standin", action="store_true",
                        help="允许把离线演练占位(.wghbin)封装为权重产物（仅诊断，不得上线）")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(TRAINING_DIR / "self_finetune.log", encoding="utf-8"),
        ],
    )

    engine = SelfFinetuneEngine()
    # -- WGH 阶段三分支 -----------------------------------------------------
    if args.pipeline_wgh:
        # [REAL-WEIGHT 2026-11-04] 与 wgh_daily 一致：未显式指定时交由熵门控决定，
        # 不再默认 WGH_OFFLINE_TRAIN_DEFAULT(True) 把全链路钉死在离线占位。
        offline = args.wgh_offline
        result = run_wgh_pipeline(
            wgh_data_dir=args.wgh_data, offline=offline, adam_iter=args.wgh_iter,
            artifact_id=args.wgh_artifact_id, origin=args.wgh_origin,
            generated_by=args.wgh_generated_by, parent_artifact_id=args.wgh_parent)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.wgh_collect:
        samples, meta = WGHDataLoader(args.wgh_data).load()
        out = WGHDataLoader(args.wgh_data).write_train_jsonl(samples)
        print(json.dumps({"kept": len(samples), "meta": meta, "train_data": str(out)},
                         ensure_ascii=False, indent=2))
        return 0
    if args.wgh_evaluate:
        samples, meta = WGHDataLoader(args.wgh_data).load()
        report = WGHQualityEvaluator().evaluate(samples)
        print(json.dumps({"samples": len(samples), "meta": meta, "quality": report},
                         ensure_ascii=False, indent=2))
        return 0
    if args.wgh_train:
        samples, meta = WGHDataLoader(args.wgh_data).load()
        train_jsonl = WGHDataLoader(args.wgh_data).write_train_jsonl(samples)
        try:
            real_model, train_log = _try_real_finetune(
                train_jsonl, adam_iter=args.wgh_iter, samples=samples)
        except Exception as e:
            print(json.dumps({"ok": False, "reason": repr(e)[:300],
                              "kept": len(samples)}, ensure_ascii=False, indent=2))
            return 1
        quality = WGHQualityEvaluator().evaluate(samples, train_log)
        art, manifest = build_wgh_weights_artifact(
            real_model, artifact_id=args.wgh_artifact_id, origin=args.wgh_origin,
            generated_by=args.wgh_generated_by, quality=quality,
            parent_artifact_id=args.wgh_parent)
        print(json.dumps({"ok": True, "model_path": str(real_model),
                          "artifact_id": art["artifact_id"], "manifest": str(manifest),
                          "quality": quality}, ensure_ascii=False, indent=2))
        return 0
    if args.wgh_artifact:
        # [REAL-WEIGHT 2026-11-04] 封装优先级：合并 GGUF > 真实 LoRA adapter > 占位
        # 原实现把 .wghbin 占位当作候选（merged 为空时直接用占位），是占位进入
        # gate/deploy 的主要入口。现在占位只有在显式 --allow-standin 时才允许封装。
        merged = sorted(ARTIFACTS_DIR.glob("merged-*.gguf"))
        adapters = sorted(ARTIFACTS_DIR.glob("adapter-*.lora"))
        cands = sorted(ARTIFACTS_DIR.glob("wgh_weights_offline_*.wghbin"))
        real = merged or adapters
        if real:
            model_path = real[-1]
        elif cands and args.allow_standin:
            model_path = cands[-1]
            print("[warn] 使用离线演练占位 %s（--allow-standin 显式指定，不得上线）"
                  % model_path.name)
        else:
            print("未找到真实权重产物（merged-*.gguf / adapter-*.lora）；"
                  "占位需显式 --allow-standin。先运行 --wgh-train 或 --pipeline-wgh")
            return 1
        art, manifest = build_wgh_weights_artifact(
            model_path, artifact_id=args.wgh_artifact_id, origin=args.wgh_origin,
            generated_by=args.wgh_generated_by, parent_artifact_id=args.wgh_parent)
        print(json.dumps({"artifact_id": art["artifact_id"], "manifest": str(manifest),
                          "status": art["status"]}, ensure_ascii=False, indent=2))
        return 0
    if args.status:
        print(json.dumps(engine.status(), ensure_ascii=False, indent=2))
        return 0
    if args.pipeline:
        result = engine.pipeline(adam_iter=args.iter, auto_swap=not args.no_swap)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.collect:
        print("训练数据:", engine.collect())
        return 0
    if args.train:
        print("LoRA:", engine.train(adam_iter=args.iter))
        return 0
    if args.merge:
        lora = Path(args.lora or "").expanduser()
        if not lora.exists():
            cands = sorted(ARTIFACTS_DIR.glob("adapter-*.lora"))
            lora = cands[-1] if cands else lora
        print("合并:", engine.merge(lora))
        return 0
    if args.validate:
        merged = Path(args.merged or "").expanduser()
        if not merged.exists():
            cands = sorted(ARTIFACTS_DIR.glob("merged-*.gguf"))
            merged = cands[-1] if cands else merged
        report = engine.validate(merged)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.swap:
        merged = Path(args.merged or "").expanduser()
        if not merged.exists():
            cands = sorted(ARTIFACTS_DIR.glob("merged-*.gguf"))
            merged = cands[-1] if cands else merged
        print("部署:", engine.swap(merged))
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
