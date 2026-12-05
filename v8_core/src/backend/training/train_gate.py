"""V8 权重训练有效性闸（P1-WEIGHT-OPT 2026-11-05）。

背景（实测证据）：2026-11-05 当日 24 个 LoRA 产物全部登记为 deployed，但训练日志显示
`seen train_samples=0, train_epochs=0, tokens=591`、n_ctx=64、train_loss 15.5~17.1
（随机基线 ln(100000)≈11.5），即训练未完成任何一个 epoch、损失劣于随机猜测，
产物对系统行为零贡献（属"空壳产出"）。

本模块在两侧设硬闸：
1. preflight：启动 llama-finetune 之前，校验训练数据规模/结构/上下文，不达标直接拒绝，
   不再空烧 GPU 与磁盘（单次训练约 25 分钟、产物 90~180MB、checkpoint 约 870MB）。
2. deploy_decision：登记权重之前，校验"真实训练证据"，不达标则 status 记为 invalid，
   不再写 deployed，也不再计入已部署权重。

硬约束：无允许清单、无例外区、无人工审核分支；任何不通过都显式写审计，禁止静默放行。
回滚：环境变量 V8_WGH_TRAIN_GATE=0 即整体关闭（两侧同时退化为原行为）。
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Optional
__all__ = ["scan_train_file", "preflight", "parse_train_evidence", "deploy_decision", "summary_line"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
AUDIT_PATH = PROJECT_ROOT / "logs" / "wgh_train_gate_audit.jsonl"

# -- 开关与阈值（可用环境变量覆盖，便于灰度） ---------------------------------
GATE_ENABLED = os.getenv("V8_WGH_TRAIN_GATE", "1").strip() not in ("0", "false", "False")
MIN_SAMPLES = int(os.getenv("V8_WGH_MIN_TRAIN_SAMPLES", "50"))
MIN_TOKENS = int(os.getenv("V8_WGH_MIN_TRAIN_TOKENS", "8000"))
MIN_CTX = int(os.getenv("V8_WGH_MIN_TRAIN_CTX", "512"))
MIN_LOSS_POINTS = int(os.getenv("V8_WGH_MIN_LOSS_POINTS", "3"))
# 随机基线：词表 V 上的均匀分布损失 ln(V)。100k 词表 ≈ 11.51，192k ≈ 12.17。
RANDOM_LOSS_BASELINE = float(os.getenv("V8_WGH_RANDOM_LOSS_BASELINE", "11.6"))


def _audit(event: str, payload: dict) -> None:
    """闸门审计：一行一个 JSON，失败不阻断主流程。"""
    try:
        AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": event}
        rec.update(payload)
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _estimate_tokens(chars: int) -> int:
    """粗略 token 估算：中文约 1 字 1 token，英文约 4 字符 1 token，取 2.5 字符/token 折中。"""
    return int(chars / 2.5)


def scan_train_file(train_path: Path) -> dict:
    """统计训练文件真实规模：样本数、字符数、估算 token、结构完整率。"""
    stat = {"path": str(train_path), "samples": 0, "chars": 0, "est_tokens": 0,
            "structured": 0, "with_assistant": 0, "readable": False}
    try:
        if not train_path.exists():
            return stat
        stat["readable"] = True
        with train_path.open(encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                stat["samples"] += 1
                stat["chars"] += len(line)
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                stat["structured"] += 1
                msgs = rec.get("messages")
                has_asst = isinstance(msgs, list) and any(
                    isinstance(m, dict) and m.get("role") == "assistant" for m in msgs)
                # [P1-WEIGHT-OPT 2026-11-05] 兼容 llama-finetune 的 {"text": ...} 形态：
                # 既有 ChatML 渲染串（<|im_start|>assistant）也有蒸馏纯文本，此前只认
                # {"messages":[{"role":"assistant"}]} 导致 92 条有效样本被误判为
                # no_assistant_target 而整体拒绝启动训练。
                if not has_asst:
                    txt = rec.get("text")
                    if isinstance(txt, str) and txt.strip():
                        has_asst = True
                    elif isinstance(rec.get("response"), str) and rec["response"].strip():
                        has_asst = True
                if has_asst:
                    stat["with_assistant"] += 1
    except Exception as exc:  # noqa: BLE001
        stat["error"] = repr(exc)
    stat["est_tokens"] = _estimate_tokens(stat["chars"])
    return stat


def preflight(train_path: Path, ctx: Optional[int] = None) -> dict:
    """训练前置闸：数据规模 / 结构 / 上下文长度三项同时达标才允许启动训练。"""
    stat = scan_train_file(Path(train_path))
    cfg_ctx = int(ctx or 0)
    verdict = {"ok": True, "reason": "pass", "stat": stat, "gate": "preflight",
               "thresholds": {"min_samples": MIN_SAMPLES, "min_tokens": MIN_TOKENS,
                              "min_ctx": MIN_CTX}}
    if not GATE_ENABLED:
        verdict["reason"] = "gate_disabled"
        return verdict
    if not stat["readable"]:
        verdict.update(ok=False, reason="train_file_unreadable")
    elif stat["samples"] < MIN_SAMPLES:
        verdict.update(ok=False, reason=f"samples_lt_{MIN_SAMPLES}")
    elif stat["est_tokens"] < MIN_TOKENS:
        verdict.update(ok=False, reason=f"tokens_lt_{MIN_TOKENS}")
    elif stat["with_assistant"] <= 0 and stat["structured"] > 0:
        verdict.update(ok=False, reason="no_assistant_target")
    elif cfg_ctx and cfg_ctx < MIN_CTX:
        verdict.update(ok=False, reason=f"ctx_lt_{MIN_CTX}")
    _audit("preflight", {"ok": verdict["ok"], "reason": verdict["reason"],
                         "ctx": cfg_ctx, **{k: stat[k] for k in
                                            ("samples", "est_tokens", "with_assistant")}})
    return verdict


def _grab_int(line: str, key: str) -> Optional[int]:
    """从「main: seen train_samples     0」这类对齐空格行里取出整数。"""
    seg = line.split(key, 1)[-1]
    m = re.search(r"-?\d+", seg)
    try:
        return int(m.group()) if m else None
    except (TypeError, ValueError):
        return None


def parse_train_evidence(log_text: str) -> dict:
    """从 llama-finetune 日志解析真实训练证据。

    [P1-WEIGHT-OPT 2026-11-05] 实测 llama-finetune 输出为「对齐空格分隔、无等号」：
      main: seen train_samples     0
      main: completed train_epochs 0
    原实现按 "key=" 切分永远解析不到，闸门只能靠 loss 判断，0 epoch 产物全部漏放。
    """
    ev = {"seen_samples": None, "train_tokens": None, "epochs": None,
          "unique": None, "tokens": None, "n_ctx": None,
          "train_iterations": None, "train_data_changed": False}
    for raw in (log_text or "").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if "seen train_samples" in line:
            ev["seen_samples"] = _grab_int(line, "train_samples")
        elif "seen train_tokens" in line:
            ev["train_tokens"] = _grab_int(line, "train_tokens")
        elif "completed train_epochs" in line:
            ev["epochs"] = _grab_int(line, "train_epochs")
        elif "total train_iterations" in line:
            ev["train_iterations"] = _grab_int(line, "train_iterations")
        elif "n_ctx" in line and ev["n_ctx"] is None:
            ev["n_ctx"] = _grab_int(line, "n_ctx")
        elif "train data seems to have changed" in line:
            ev["train_data_changed"] = True
    return ev


def deploy_decision(log_text: str, losses: Optional[list] = None,
                    ctx: Optional[int] = None, train_path: Optional[Path] = None,
                    adapter_path: Optional[Path] = None) -> dict:
    """部署闸：没有真实训练证据、或产物引擎无法加载的权重，禁止写 deployed。

    [P1-WEIGHT-OPT 2026-11-05] 校准说明：
    - 绝对 loss 阈值（RANDOM_LOSS_BASELINE）只作为可疑标记，不再单独否决。实测同一基座在
      自有语料上 PPL=2.6079（≈CE 0.96），而训练日志 best_loss≈15.5，两者口径不同（日志为
      批次累计和），直接比较会把正常产物误杀。真实质量以 PPL 复测为准。
    - 新增硬判据：产物魔数必须为 GGUF。实测 llama-finetune 落盘 b'algg'，llama.cpp 加载
      直接报 invalid magic characters —— 只登记不部署，避免"空壳权重"占位。
    """
    raw_losses = [float(x) for x in (losses or []) if isinstance(x, (int, float))]
    # [P1-WEIGHT-OPT 2026-11-05] 剔除首步 loss=0.000000 噪声（llama-finetune 恒输出该占位值，
    # 曾导致 best_loss 恒为 0、loss_drop=15.86 的虚假提升假象），非有限值同样剔除。
    losses = [x for x in raw_losses if math.isfinite(x) and x > 0.0]
    ev = parse_train_evidence(log_text or "")
    stat = scan_train_file(Path(train_path)) if train_path else None
    best = min(losses) if losses else None
    magic = b""
    if adapter_path:
        try:
            magic = Path(adapter_path).open("rb").read(4)
        except Exception:  # noqa: BLE001
            magic = b""
    verdict = {
        "ok": True, "reason": "pass", "gate": "deploy",
        "evidence": ev,
        "best_loss": best,
        "loss_points": len(losses),
        "random_baseline": RANDOM_LOSS_BASELINE,
        "loss_baseline_suspect": bool(best is not None and best >= RANDOM_LOSS_BASELINE),
        "adapter_magic": magic.decode("latin-1"),
        "adapter_loadable": magic == b"GGUF",
        "train_stat": stat,
    }
    if not GATE_ENABLED:
        verdict["reason"] = "gate_disabled"
        return verdict
    if not losses or len(losses) < MIN_LOSS_POINTS:
        verdict.update(ok=False, reason=f"loss_points_lt_{MIN_LOSS_POINTS}")
    elif best is not None and not math.isfinite(best):
        verdict.update(ok=False, reason="loss_not_finite")
    elif adapter_path and magic != b"GGUF":
        verdict.update(ok=False, reason="adapter_not_loadable")
    elif ev["epochs"] is not None and ev["epochs"] < 1:
        verdict.update(ok=False, reason="no_completed_epoch")
    elif ev["seen_samples"] is not None and ev["seen_samples"] < 1:
        verdict.update(ok=False, reason="no_completed_sample")
    _audit("deploy", {"ok": verdict["ok"], "reason": verdict["reason"],
                      "best_loss": best, "loss_points": len(losses),
                      "seen_samples": ev["seen_samples"], "epochs": ev["epochs"],
                      "n_ctx": ev["n_ctx"]})
    return verdict


def summary_line(verdict: dict) -> str:
    """给日志/报告用的一行结论。"""
    return (f"[TRAIN-GATE:{verdict.get('gate')}] ok={verdict.get('ok')} "
            f"reason={verdict.get('reason')} best_loss={verdict.get('best_loss')} "
            f"points={verdict.get('loss_points')} baseline={RANDOM_LOSS_BASELINE}")
