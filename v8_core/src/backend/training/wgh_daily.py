# -*- coding: utf-8 -*-
"""wgh_daily.py —— [WGH V8 全面落地 · F3/F5/F6] 日常化例行模块。

入口：run_wgh_daily(force=False, dry_run=False) -> dict

- F3：WGH_WIE_DAILY_ENABLED 时执行 wie_train_pipeline.run_pipeline
      （WIE 训练管道定时执行，offline 安全默认，产出回写 sandbox/wgh_wie 知识沉淀）。
- F5：WGH_DISTILL_CONSUME_ENABLED 时把 sandbox/wgh_train_data/*.jsonl
      经 WGHDataLoader 蒸馏清洗为 SFT 训练集（distilled/ 目录落盘），
      随后按 WGH_SELF_FINETUNE_ENABLED 走 run_wgh_pipeline 微调（受控）。
- F6：weights 类产物经 wgh_test_gate → wgh_deploy 合入
      memory/wgh_weights_registry.json（改前先备份登记表）。

防重入：data/wgh_daily_stamp.json（同一天只跑一次，force=True 可绕过）。
全部异常捕获为结果字段，不向 GUI 主线程抛出；不改动任何既有接口。
"""
import json
import shutil
import time
from datetime import datetime
from pathlib import Path
__all__ = ["run_wie_daily", "run_distill_consume", "run_wgh_daily"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

try:
    from .. import config as _CONFIG
except Exception:  # noqa: BLE001
    try:
        import config as _CONFIG
    except Exception:  # noqa: BLE001
        _CONFIG = None


def _cfg(name, default):
    if _CONFIG is None:
        return default
    return getattr(_CONFIG, name, default)


def _cfg_strict(name, default=None):
    """[因果链修复 P0-2 2026-11-03] 严格读取配置项 → (value, ok, reason)。

    与 _cfg 的差别：_cfg 在 config 模块缺失 / 属性不存在 / 读取异常时静默回退
    default，对门控开关等价于"配置坏了也照跑"，是"真实微调失败仍判 approved
    并 deploy"的路径之一。_cfg_strict 不静默：读不到即 ok=False 并把原因带回，
    由调用方显式记失败，绝不默认放宽。
    """
    if _CONFIG is None:
        return default, False, "config_module_unavailable"
    try:
        if not hasattr(_CONFIG, name):
            return default, False, "config_missing:%s" % name
        return getattr(_CONFIG, name), True, "ok"
    except Exception as exc:  # noqa: BLE001
        return default, False, "config_read_error:%s:%s" % (name, str(exc)[:120])


def _stamp_path() -> Path:
    rel = _cfg("WGH_DAILY_STAMP_PATH", "data/wgh_daily_stamp.json")
    return PROJECT_ROOT / str(rel).replace("\\", "/")


def _should_run(force: bool) -> tuple:
    if force:
        return True, "force"
    p = _stamp_path()
    if not p.exists():
        return True, "first"
    day = ""
    try:
        with open(p, "r", encoding="utf-8") as f:
            day = json.load(f).get("day", "")
    except Exception:  # noqa: BLE001
        day = ""
    today = datetime.now().strftime("%Y-%m-%d")
    if day == today:
        return False, "already_today"
    return True, "new_day"


def _write_stamp(summary: dict) -> None:
    p = _stamp_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "day": datetime.now().strftime("%Y-%m-%d"),
        "ts": datetime.now().isoformat(timespec="seconds"),
        "summary": summary,
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _backup_registry() -> Path:
    """F5 受控：微调前把 wgh_weights_registry 备份到 backup/wgh_daily_<ts>/。"""
    rel = _cfg("WGH_WEIGHTS_REGISTRY", "memory/wgh_weights_registry.json")
    src = PROJECT_ROOT / str(rel).replace("\\", "/")
    ts = time.strftime("%Y%m%d_%H%M%S")
    dst_dir = PROJECT_ROOT / "backup" / f"wgh_daily_{ts}"
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src.exists():
        dst = dst_dir / ("wgh_weights_registry_" + ts + ".json")
        shutil.copy2(src, dst)
        return dst
    return Path("")


def run_wie_daily() -> dict:
    """[F3] WIE 训练管道定时执行（offline 安全默认）。"""
    try:
        from backend.training import wie_train_pipeline as _WIE
        rep = _WIE.run_pipeline(offline=True, verbose=False)
        return {"ok": rep.get("status") == "ok",
                "status": rep.get("status", "unknown"),
                "detail": str(rep)[:200]}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}


def run_distill_consume() -> dict:
    """[F5+F6] 训练数据蒸馏消费闭环 + weights 产物 gate/deploy。

    受控顺序：蒸馏落盘 → 备份权重登记表 → 微调（按现有开关）→
    gate(approved) → deploy(合入 wgh_weights_registry)。
    """
    out = {"ok": False}
    try:
        from backend.training import self_finetune as _SF
        from backend.training import wgh_artifact as _WA
        # [因果链修复 P0-2 2026-11-03] 门控开关严格读取：配置缺失/读取异常
        # 不得静默当作 True 继续跑真实微调，一律显式失败并记录原因。
        _sf_on, _sf_ok, _sf_why = _cfg_strict("WGH_SELF_FINETUNE_ENABLED", None)
        if not _sf_ok:
            out["ok"] = False
            out["failed_stage"] = "config"
            out["reason"] = "self_finetune_switch_unreadable"
            out["error"] = _sf_why
            return out
        if not _sf_on:
            out["ok"] = True
            out["reason"] = "self_finetune_disabled"
            return out
        if not _SF.WGH_TRAIN_DATA_DIR.exists():
            out["reason"] = "train_data_missing"
            return out
        # 1) 蒸馏：WGHDataLoader 清洗 → SFT 训练集落盘 distilled/
        loader = _SF.WGHDataLoader()
        samples, meta = loader.load()
        if not samples:
            out["ok"] = True
            out["reason"] = "no_samples_after_distill"
            out["collect"] = meta
            return out
        distilled_dir = _SF.WGH_TRAIN_DATA_DIR / "distilled"
        distilled_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        train_jsonl = loader.write_train_jsonl(
            samples, distilled_dir / f"wgh_train_distilled_{ts}.jsonl")
        out["distilled"] = {"path": str(train_jsonl), "kept": len(samples),
                            "raw": meta.get("raw", 0)}
        # 2) 受控：备份权重登记表（若存在）
        backup_path = _backup_registry()
        if backup_path:
            out["registry_backup"] = str(backup_path)
        # 3) 微调/权重产物：走 run_wgh_pipeline
        #    origin 须落在 ORIGIN_PATTERN 允许的 12 域内（wgh_artifact 强校验）
        # [REAL-WEIGHT 2026-11-04] offline 不再硬读 WGH_OFFLINE_TRAIN_DEFAULT：
        # 原实现 bool(_cfg(...,True)) 恒为 True → 日常流程永远跳过真实训练，
        # 只能产出 597B 占位（历史累计 154 个），权重链路事实上从未真实闭环。
        # 现改为 offline=None，由 TrainConfig.from_entropy 的熵门控唯一决定是否真训；
        # 仅当显式 WGH_OFFLINE_FORCE=True（诊断用）才强制离线，且离线产物不得上线。
        _offline_arg = None
        if bool(_cfg("WGH_OFFLINE_FORCE", False)):
            _offline_arg = True
        steps = _SF.run_wgh_pipeline(
            offline=_offline_arg,
            origin="wgh-sub-code_dev", generated_by="wgh_daily_routine")
        out["pipeline"] = {k: steps.get(k) for k in
                           ("result", "quality", "artifact", "real_train", "collect")}
        # [因果链修复 P0-2 2026-11-03] 真实微调失败必须显式短路：
        # 原实现忽略 real_train.ok，微调失败后仍生成 draft 权重 → gate 判
        # approved → deploy，把"微调失败"静默转成"上线成功"。
        # 注意区分两种 ok=False：attempted=True（真跑失败，必须阻断）与
        # attempted=False（offline 演练占位，属既定安全默认，不阻断但如实标注）。
        _rt = steps.get("real_train") or {}
        _rt_attempted = bool(isinstance(_rt, dict) and _rt.get("attempted"))
        _rt_ok = bool(isinstance(_rt, dict) and _rt.get("ok"))
        # [A7-FIX 2026-11-04] stamp 保留失败证据：rc / stage / stderr 关键行，
        # 避免"复盘时只剩一句 reason、看不到真实报错"（历史 rc=0xC0000409 无迹可查）。
        _stderr_tail = str((_rt or {}).get("stderr_tail") or "")[:1200]
        out["real_train"] = {"attempted": _rt_attempted, "ok": _rt_ok,
                             "reason": str((_rt or {}).get("reason") or "")[:200],
                             "stage": str((_rt or {}).get("stage") or "")[:40],
                             "returncode": (_rt or {}).get("returncode"),
                             "stderr_tail": _stderr_tail}
        if _rt_attempted and not _rt_ok:
            out["ok"] = False
            out["failed_stage"] = "real_train"
            out["reason"] = "real_train_failed"
            _rc = (_rt or {}).get("returncode")
            out["error"] = ("真实微调失败，已阻断 gate/deploy："
                            + str((_rt or {}).get("reason") or "")[:250]
                            + (f" | rc={_rc}" if _rc is not None else "")
                            + (f" | stderr={_stderr_tail[-600:]}" if _stderr_tail else ""))
            return out
        # 4) [F6] weights draft -> gate(approved) -> deploy(wgh_weights_registry)
        art_id = (steps.get("artifact") or {}).get("artifact_id", "")
        if not art_id:
            # [P0-2 2026-11-03] 无权重产物不得静默判成功
            out["ok"] = False
            out["failed_stage"] = "artifact"
            out["reason"] = "artifact_missing"
            return out
        from backend.training import wgh_test_gate as _WGT
        from backend.training import wgh_deploy as _WGD
        art = _WA.load_artifact(art_id)
        if art is None:
            out["ok"] = False
            out["failed_stage"] = "artifact"
            out["reason"] = "artifact_unloadable"
            return out
        gate = _WGT.run_gate(art, update_status=True)
        out["gate"] = {"verdict": gate.get("verdict"),
                       "detail": str(gate.get("detail") or "")[:160]}
        if gate.get("verdict") != "approved":
            # [P0-2 2026-11-03] 未过门控显式记失败（原实现静默 out.ok=True）
            out["ok"] = False
            out["failed_stage"] = "gate"
            # [REAL-WEIGHT 2026-11-04] 占位权重被门控拒绝时单独标注：
            # 这不是"门控故障"，而是"本次没有真实权重可上线"，便于复盘区分。
            if (steps.get("artifact") or {}).get("is_standin") or \
                    "占位" in str(gate.get("detail") or ""):
                out["reason"] = "standin_weight_rejected"
                out["note"] = "本次仅有离线演练占位，未部署；需真实训练产出 adapter-*.lora"
            else:
                out["reason"] = "gate_not_approved"
            return out
        dep = _WGD.deploy_artifact(art_id, dry_run=False)
        out["deploy"] = {
            "arbitration": dep.get("arbitration"),
            "detail": str(dep.get("detail", ""))[:120],
        }
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:300]
    return out


def run_wgh_daily(force: bool = False, dry_run: bool = False) -> dict:
    """主入口：日常例行（F3 WIE 训练 + F5/F6 蒸馏消费权重闭环）。"""
    go, why = _should_run(force)
    summary = {
        "trigger": why,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "skipped": False,
        "wie": {},
        "distill": {},
    }
    if not go:
        summary["skipped"] = True
        return summary
    if _cfg("WGH_WIE_DAILY_ENABLED", True) and not dry_run:
        summary["wie"] = run_wie_daily()
    if _cfg("WGH_DISTILL_CONSUME_ENABLED", True) and not dry_run:
        summary["distill"] = run_distill_consume()
    if not dry_run:
        _write_stamp(summary)
    return summary


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="WGH 日常化例行（F3/F5/F6）")
    ap.add_argument("--force", action="store_true", help="绕过每日防重入")
    ap.add_argument("--dry-run", action="store_true", help="只算触发条件，不执行")
    args = ap.parse_args()
    report = run_wgh_daily(force=args.force, dry_run=args.dry_run)
    print(json.dumps(report, ensure_ascii=False, indent=2))
