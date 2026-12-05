"""熵 → 训练参数 真实耦合通道。

本模块是「熵值 → 训练超参」的唯一映射源，供下列真实消费方共用：

- backend.training.self_finetune.SelfFinetuneEngine / _try_real_finetune
  （参数最终拼进 llama-finetune.exe 命令行，真正进入训练进程）
- backend.evolution.evolution_loop._step_training（决定 offline 与否）
- backend.evolution.report_schema 的 L3 消费者（偏差 → 真实参数覆盖文件）
- backend.training.wie_train_pipeline（在线模式真实训练）

设计约束（与项目既有硬约束一致）：
- 纯确定性映射，无允许清单、无例外名单、无人工审核入口；
- 熵不可得时不放行训练（train_enabled=False），绝不用默认值假装“已打通”；
- 每次映射都返回完整可审计字段（entropy / tier / params / reason / sources）。

熵来源优先级：
1. ``backend.evolution.sc_entropy_guidance.get_exploration_bias()``（意识熵，bias 越大熵越高）
2. ``backend.evolution.eb_entropy_guidance.get_exploration_bias()``（具身熵）
3. ``data/entropy_signal_events.jsonl`` 最近一条信号（sc 值）
4. 以上皆不可得 → entropy=None（train_enabled=False）

映射（可经环境变量调整，默认值见 DEFAULT_PROFILE）：
    e = clamp(entropy, 0, 1)
    lr          = LR_BASE * (1 + LR_GAIN * e)         # 1e-4 * (1+3e) → 1e-4 ~ 4e-4
    adam_iter   = ITER_BASE + round(ITER_SPAN * e)     # 2 ~ 6（CPU f16 基座的单轮时间预算）
    lora_r      = 8 / 16 / 32（e < .34 / < .67 / 否则）
    lora_alpha  = 2 * lora_r
    ctx         = 32（e < .5）/ 64（否则）
    batch       = 1（e < .5）/ 2（否则）
    save_every  = 1（小步数训练，保证 checkpoint 落盘可续）
    train_enabled = e >= MIN_ENTROPY（默认 0.05）：熵过低说明系统已收敛，不训练
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("ire_agi.entropy_train_params")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
ENTROPY_EVENTS = DATA_DIR / "entropy_signal_events.jsonl"
OVERRIDE_FILE = DATA_DIR / "wie_param_overrides.json"


from backend.core import dynamic_mapping as DM  # 动态连续映射：取代全部档位阈值
__all__ = ["load_entropy_state", "derive_train_params", "latest_previous_loss", "recent_losses", "describe"]


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


def _clamp01(x: float) -> float:
    return 0.0 if x < 0.0 else (1.0 if x > 1.0 else x)


# ---------------------------------------------------------------------------
# 熵读取
# ---------------------------------------------------------------------------
def _bias_to_entropy(bias: Any) -> Optional[float]:
    """把 guidance 的 bias（≥1.0）折算为 [0,1] 熵强。"""
    try:
        b = float(bias)
    except (TypeError, ValueError):
        return None
    if b <= 0:
        return None
    # bias=1.0（无放大）→ 0；bias>=2.0（放大两倍）→ 1
    return _clamp01(b - 1.0)


def _read_events_tail(max_lines: int = 400) -> Optional[dict]:
    if not ENTROPY_EVENTS.is_file():
        return None
    try:
        with ENTROPY_EVENTS.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            block = min(size, 64 * 1024)
            f.seek(-block, os.SEEK_END)
            raw = f.read().decode("utf-8", "replace")
        lines = [ln for ln in raw.splitlines() if ln.strip().startswith("{")]
        for ln in reversed(lines[-max_lines:]):
            try:
                rec = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(rec, dict):
                return rec
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取熵事件失败: %s", exc)
    return None


def load_entropy_state() -> dict:
    """读取当前熵状态；返回 {entropy, sc, eb, sample_n, sources}。"""
    out: dict[str, Any] = {"entropy": None, "sc": None, "eb": None,
                           "sample_n": None, "sources": []}
    sc_val: Optional[float] = None
    eb_val: Optional[float] = None
    for mod_name, key in (("backend.evolution.sc_entropy_guidance", "sc"),
                          ("backend.evolution.eb_entropy_guidance", "eb")):
        try:
            mod = __import__(mod_name, fromlist=["get_exploration_bias"])
            rec = mod.get_exploration_bias() or {}
            val = _bias_to_entropy(rec.get("bias"))
            if val is not None:
                out[key] = round(val, 6)
                out["sources"].append(f"{mod_name}:bias={rec.get('bias')}")
                if rec.get("sample_n") is not None:
                    out["sample_n"] = rec.get("sample_n")
                if key == "sc":
                    sc_val = val
                else:
                    eb_val = val
        except Exception as exc:  # noqa: BLE001
            logger.debug("读取 %s 熵失败: %s", mod_name, exc)

    if sc_val is None and eb_val is None:
        rec = _read_events_tail()
        if rec:
            for cand in ("sc", "sc_fresh", "signal_score", "entropy"):
                try:
                    val = float(rec.get(cand))
                except (TypeError, ValueError):
                    continue
                if 0.0 <= val <= 1.0:
                    out["sc"] = round(val, 6)
                    out["sources"].append(f"{ENTROPY_EVENTS.name}:{cand}={val}")
                    sc_val = val
                    break
            if sc_val is None:
                out["sources"].append(f"{ENTROPY_EVENTS.name}:无可用熵字段")

    vals = [v for v in (sc_val, eb_val) if v is not None]
    if vals:
        out["entropy"] = round(max(vals), 6)
    return out


# ---------------------------------------------------------------------------
# 映射
# ---------------------------------------------------------------------------
def derive_train_params(entropy_state: Optional[dict] = None,
                        base_overrides: Optional[dict] = None) -> dict:
    """熵值 → 真实训练参数。返回可直接拼进训练命令行的完整参数集。"""
    state = entropy_state if isinstance(entropy_state, dict) else load_entropy_state()
    e_raw = state.get("entropy")
    min_entropy = _env_float("V8_TRAIN_MIN_ENTROPY", 0.05)

    params: dict[str, Any] = {
        "entropy": e_raw,
        "tier": "none",
        "train_enabled": False,
        "learning_rate": None,
        "adam_iter": 0,
        "lora_r": None,
        "lora_alpha": None,
        "ctx": None,
        "batch_size": None,
        "save_every": 1,
        "epochs": -1,
        "threads": max(1, (os.cpu_count() or 4) - 2),
        "warmup": 0,
        "cos_decay_steps": 0,
        "sources": list(state.get("sources") or []),
        "reason": "",
    }

    if e_raw is None:
        params["reason"] = "熵不可得（无 guidance bias / 无熵事件），不放行真实训练"
        return _apply_overrides(params, base_overrides)

    e = _clamp01(float(e_raw))
    lr_base = _env_float("V8_TRAIN_LR_BASE", 1e-4)
    lr_gain = _env_float("V8_TRAIN_LR_GAIN", 3.0)
    iter_base = _env_int("V8_TRAIN_ITER_BASE", 2)
    iter_span = _env_int("V8_TRAIN_ITER_SPAN", 4)
    iter_floor = _env_int("V8_TRAIN_ITER_FLOOR", 30)

    params["learning_rate"] = round(lr_base * (1.0 + lr_gain * e), 8)
    # [P1-WEIGHT-OPT 2026-11-05] 步数下限保留（原 2~6 iter 跑不完一个 epoch）。
    # [DYN 2026-11-07] 改为连续式：下限随熵位次连续抬升，不再恒等于 iter_floor。
    _iter_gain = _env_float("V8_TRAIN_ITER_E_GAIN", 1.0)
    params["adam_iter"] = max(1, int(round(iter_floor * (0.5 + _iter_gain * e)))
                              + int(round(iter_span * e)))

    # [DYN 2026-11-07] 拆除全部静态档位：原 e<0.34/0.67 切 lora_r=8/16/32、e<0.5 切
    # ctx=256/512 与 batch=1/2、warmup=0/2、cos=0/iter —— 阈值跳变对新增能力不友好。
    # 现改为：标称活值（训练器当前可接受取值，仅作能力镜像）+ 运行时推导的区间/曲线，
    # 任意新增数值参数自动纳入映射，无需改本函数（见 backend/core/dynamic_mapping.py）。
    _nominal = {
        "lora_r": _env_int("V8_TRAIN_LORA_R_NOMINAL", 16),
        "ctx": _env_int("V8_TRAIN_CTX_NOMINAL", 256),
        "batch_size": _env_int("V8_TRAIN_BATCH_NOMINAL", 1),
        "warmup": _env_int("V8_TRAIN_WARMUP_NOMINAL", 2),
    }
    _dyn = DM.map_all(_nominal, e)
    # 旧配置若显式给了 ctx 上下限，则作为区间事实喂入（而非再当阈值用）
    _ctx_lo = _env_float("V8_TRAIN_CTX_LOW", None)
    _ctx_hi = _env_float("V8_TRAIN_CTX_HIGH", None)
    if _ctx_lo is not None or _ctx_hi is not None:
        _dyn["ctx"] = DM.map_value(
            "ctx", e, _nominal["ctx"],
            lo=float(_ctx_lo if _ctx_lo is not None else _nominal["ctx"]),
            hi=float(_ctx_hi if _ctx_hi is not None else _nominal["ctx"] * 2))

    params["lora_r"] = int(_dyn["lora_r"]["value"])
    params["lora_alpha"] = 2 * int(params["lora_r"])
    params["ctx"] = int(_dyn["ctx"]["value"])
    params["batch_size"] = max(1, int(_dyn["batch_size"]["value"]))
    params["warmup"] = int(_dyn["warmup"]["value"])
    params["save_every"] = 1
    # cos 衰减步数按熵位次取总步数的连续比例（非档位），e=0 时等价旧 0 步
    params["cos_decay_steps"] = int(round(float(params["adam_iter"]) * e))
    params["tier"] = f"e={e:.3f}"
    params["dynamic_map"] = {k: {"lo": v["lo"], "hi": v["hi"], "shape": v["shape"],
                                 "source": v["source"]} for k, v in _dyn.items()}
    params["train_enabled"] = e >= min_entropy

    # 上一轮真实 loss 回填：闭环读回（非 null 时才生效）
    prev = latest_previous_loss()
    if prev is not None:
        params["prev_loss"] = prev
        # [RSI-W5 2026-11-04] 反馈改为"趋势驱动"：原实现按固定阈值 2.0 判定，
        # 而真实 loss 恒在 15+ 量级 → 永远命中"loss>2.0 → adam_iter+1"，参数单调递增，
        # 等价于没有反馈。现比较最近两轮 loss 的升降决定 lr 与迭代步数。
        try:
            hist2 = recent_losses(2)
            eps = _env_float("V8_TRAIN_LOSS_EPS", 1e-3)
            if len(hist2) >= 2:
                prev2, last = hist2[-2], hist2[-1]
                delta = last - prev2
                if delta < -eps:                    # loss 下降 → 保持方向，略增 lr
                    params["learning_rate"] = round(float(params["learning_rate"]) * 1.2, 8)
                    params["adam_iter"] = int(params["adam_iter"]) + 1
                    params["loss_feedback"] = f"loss {prev2:.6f}→{last:.6f} 下降({delta:+.6f}) → lr×1.2, adam_iter+1"
                elif delta > eps:                   # loss 上升 → 降 lr、减步数，纠正方向
                    params["learning_rate"] = round(float(params["learning_rate"]) * 0.6, 8)
                    params["adam_iter"] = max(iter_base, int(params["adam_iter"]) - 1)
                    params["loss_feedback"] = f"loss {prev2:.6f}→{last:.6f} 恶化({delta:+.6f}) → lr×0.6, adam_iter-1"
                else:                               # 停滞 → 轻微加大步长打破平台
                    params["learning_rate"] = round(float(params["learning_rate"]) * 1.1, 8)
                    params["adam_iter"] = int(params["adam_iter"]) + 1
                    params["loss_feedback"] = f"loss {prev2:.6f}→{last:.6f} 平台({delta:+.6f}) → lr×1.1, adam_iter+1"
                params["loss_trend"] = [prev2, last]
            else:
                params["loss_feedback"] = f"仅 1 轮真实 loss={prev}（无趋势，保持基线参数）"
                params["loss_trend"] = [prev]
        except (TypeError, ValueError):
            params["loss_feedback"] = f"prev_loss={prev}（未参与调整）"
    else:
        params["prev_loss"] = None
        params["loss_feedback"] = "无历史真实 loss（首轮）"

    # [RSI-W5 2026-11-04] 闭环补口：存在真实历史 loss 时，训练放行改由 loss 趋势闭环决定，
    # 不再被"低熵阈值 e>=min_entropy"单点关停（熵低谷期会让 train_enabled=False 永久断链，
    # 权重→参数→再训练的回流无法闭合）。仅当既无熵、也无真实 loss 时才保持关闭。
    if params.get("prev_loss") is not None and not params.get("train_enabled"):
        params["train_enabled"] = True
        params["train_gate"] = "loss_trend_driven"
    else:
        params.setdefault("train_gate", "entropy_threshold")

    params["reason"] = (
        f"entropy={e:.4f} tier={params['tier']} → lr={params['learning_rate']}, "
        f"adam_iter={params['adam_iter']}, lora_r={params['lora_r']}, "
        f"ctx={params['ctx']}, batch={params['batch_size']}, "
        f"train_enabled={params['train_enabled']}")
    return _apply_overrides(params, base_overrides)


def _apply_overrides(params: dict, base_overrides: Optional[dict]) -> dict:
    """叠加 L3 报告消费者写入的真实参数覆盖（R_STAR/EPS_SCALE/lr 系数）。"""
    ov = dict(base_overrides or {})
    if not ov and OVERRIDE_FILE.is_file():
        try:
            ov = json.loads(OVERRIDE_FILE.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            ov = {}
    params["overrides"] = {}
    if not isinstance(ov, dict) or not ov:
        return params
    lr_mult = ov.get("learning_rate_mult")
    if lr_mult is not None and params.get("learning_rate") is not None:
        try:
            mult = max(0.1, min(10.0, float(lr_mult)))
            params["learning_rate"] = round(float(params["learning_rate"]) * mult, 8)
            params["overrides"]["learning_rate_mult"] = mult
        except (TypeError, ValueError):
            pass
    if ov.get("iter_bonus") is not None and params.get("adam_iter") is not None:
        try:
            bonus = max(0, min(8, int(ov.get("iter_bonus"))))
            params["adam_iter"] = int(params["adam_iter"]) + bonus
            params["overrides"]["iter_bonus"] = bonus
        except (TypeError, ValueError):
            pass
    if ov.get("reason"):
        params["overrides"]["reason"] = ov.get("reason")
    if params["overrides"]:
        params["reason"] += f" + overrides={params['overrides']}"
    return params


def latest_previous_loss() -> Optional[float]:
    """读取 registry 中最近一次真实训练 loss（闭环回填入口）。"""
    reg = DATA_DIR / "wgh_artifacts_registry.json"
    if not reg.is_file():
        return None
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    nodes = data.get("nodes") if isinstance(data, dict) else data
    # [RSI-W4 2026-11-04] 生产 registry 的 nodes 是 list（节点数组），
    # 原实现只接受 dict，导致上一轮真实 loss 永远读不到（闭环断点）。
    if isinstance(nodes, list):
        nodes = {(n.get("artifact_id") or str(i)): n
                 for i, n in enumerate(nodes) if isinstance(n, dict)}
    if not isinstance(nodes, dict):
        return None
    best: Optional[tuple[str, float]] = None
    for _aid, node in nodes.items():
        if not isinstance(node, dict):
            continue
        if not str(node.get("artifact_type", "")).startswith("weights"):
            continue
        loss = node.get("best_loss")
        if loss is None:
            loss = node.get("train_loss")
        if loss is None:
            hist = node.get("loss_history") or []
            if hist:
                try:
                    loss = hist[-1]
                except Exception:  # noqa: BLE001
                    loss = None
        if loss is None:
            continue
        try:
            val = float(loss)
        except (TypeError, ValueError):
            continue
        # [RSI-W4 2026-11-04] 丢弃 <=0 占位值：训练器 iter=0 打印 loss=0.0，原实现据此
        # 得出 prev_loss=0 → "adam_iter-1" 反向调参，闭环反馈方向错误。
        if not (val == val) or val <= 0.0:
            continue
        ts = str(node.get("created_at") or node.get("trained_at") or "")
        if best is None or ts >= best[0]:
            best = (ts, val)
    return best[1] if best else None


def recent_losses(n: int = 2) -> list:
    """读取 registry 中最近 n 次真实训练 loss（按 created_at 升序，剔除 <=0 占位值）。

    闭环调参依据"趋势"而非固定阈值：需要至少两轮才能判断 loss 是在下降还是恶化。
    """
    reg = DATA_DIR / "wgh_artifacts_registry.json"
    if not reg.is_file():
        return []
    try:
        data = json.loads(reg.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    nodes = data.get("nodes") if isinstance(data, dict) else data
    if isinstance(nodes, dict):
        nodes = list(nodes.values())
    if not isinstance(nodes, list):
        return []
    rows = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if not str(node.get("artifact_type", "")).startswith("weights"):
            continue
        loss = node.get("best_loss")
        if loss is None:
            loss = node.get("train_loss")
        if loss is None:
            hist = node.get("loss_history") or []
            vals = [h.get("loss") if isinstance(h, dict) else h for h in hist]
            vals = [v for v in vals if isinstance(v, (int, float)) and v > 0]
            loss = vals[-1] if vals else None
        try:
            val = float(loss)
        except (TypeError, ValueError):
            continue
        if not (val == val) or val <= 0.0:
            continue
        rows.append((str(node.get("created_at") or node.get("trained_at") or ""), val))
    rows.sort(key=lambda x: x[0])
    return [v for _t, v in rows[-max(1, int(n)):]]


def describe() -> dict:
    """审计输出：当前熵、派生参数、来源。"""
    state = load_entropy_state()
    return {"entropy_state": state, "params": derive_train_params(state)}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print(json.dumps(describe(), ensure_ascii=False, indent=2))
