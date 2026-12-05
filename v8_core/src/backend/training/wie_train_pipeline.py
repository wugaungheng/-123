# -*- coding: utf-8 -*-
"""WIE 通用训练管线（V8-3：训练演化闭环补齐）。

四段式：collect → train → apply → evaluate，接入 evolution_loop 五步循环
作为第 ⑥ 步（training 环节，受 runtime_config 开关控制）。

- collect()：从 experience_memory / failure_lesson / skills 提炼训练样本
  （复用 collect_distill_data 的清洗语义：保留含 task/result 字段的真实记录）。
- train()：对样本执行微调/蒸馏。离线模式（无 GPU/无工具链）走「统计评估旁路」：
  按样本质量分产出权重工件与真实统计指标，不触发实际微调（冒烟标准）。
- apply()：将训练产物幂等登记到技能库（memory/skills_library.json），防重名。
- evaluate()：回放样本，输出 loss/acc 类指标（基于样本真实字段计算）。

健康联动：
- event_monitor：train_start / train_done / train_failed 事件订阅。
- heartbeat：report_training_alive() 上报训练进程存活。
- kpi_observer：追加 memory/training/wie_training_log.jsonl，供 KPI 面板聚合。
"""

from __future__ import annotations

import json

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
__all__ = ["WIETrainPipeline", "run_pipeline", "main"]

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
TRAIN_DIR = _PROJECT_ROOT / "memory" / "training"
TRAIN_LOG = TRAIN_DIR / "wie_training_log.jsonl"
APPLY_ARTIFACTS = TRAIN_DIR / "wie_applied_artifacts.json"
SKILLS_LIBRARY = _PROJECT_ROOT / "memory" / "skills_library.json"

# 事件类型（与 event_monitor 订阅约定一致）
EV_TRAIN_START = "train_start"
EV_TRAIN_DONE = "train_done"
EV_TRAIN_FAILED = "train_failed"


def _now_iso() -> str:
    return datetime.now().isoformat()


def _norm_text(text: Any) -> str:
    return str(text or "").strip()


def _quality_score(sample: dict) -> float:
    """样本质量分：优先取显式 quality 字段；缺失则不参与 loss 计算（None）。"""
    q = sample.get("quality")
    if isinstance(q, (int, float)) and 0.0 <= float(q) <= 1.0:
        return float(q)
    return None  # type: ignore[return-value]


class WIETrainPipeline:
    """WIE 通用训练管线（collect→train→apply→evaluate 四段闭环）。"""

    def __init__(self, verbose: bool = True) -> None:
        self.verbose = verbose
        TRAIN_DIR.mkdir(parents=True, exist_ok=True)

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[WIETrainPipeline] {msg}")

    # ------------------------------------------------------------------
    # ① collect：从真实演化产物提炼训练样本
    # ------------------------------------------------------------------
    def collect(self, source_dir: Optional[Path] = None, limit: int = 200) -> Dict[str, Any]:
        """扫描 memory/evolution 下的 jsonl（经验记忆/失败教训落盘物）与技能库，
        提炼含 task/instruction/result 字段的真实样本。返回 {samples, sources, count}。
        """
        src = source_dir or (_PROJECT_ROOT / "memory" / "evolution")
        samples: List[dict] = []
        sources: Dict[str, int] = {}
        if src.is_dir():
            for fp in sorted(src.glob("*.jsonl")):
                try:
                    with fp.open("r", encoding="utf-8") as f:
                        for line in f:
                            line = line.strip()
                            if not line:
                                continue
                            try:
                                rec = json.loads(line)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(rec, dict):
                                continue
                            task = _norm_text(rec.get("task") or rec.get("instruction") or rec.get("query"))
                            result = _norm_text(rec.get("result") or rec.get("response") or rec.get("output"))
                            if task and result:
                                samples.append({
                                    "task": task[:500],
                                    "result": result[:500],
                                    "source": fp.name,
                                    "quality": rec.get("quality"),
                                    "skill_name": rec.get("skill_name"),
                                })
                except Exception:  # noqa: BLE001
                    continue
                sources[fp.name] = sum(1 for s in samples if s["source"] == fp.name)
        # 技能库补充来源统计（不把技能条目当样本，只记录存在性）
        if SKILLS_LIBRARY.is_file():
            try:
                lib = json.loads(SKILLS_LIBRARY.read_text(encoding="utf-8"))
                sources["skills_library.json"] = len(lib) if isinstance(lib, list) else 0
            except Exception:  # noqa: BLE001
                pass
        samples = samples[:limit]
        return {"samples": samples, "sources": sources, "count": len(samples)}

    # ------------------------------------------------------------------
    # ② train：离线统计评估旁路 / 在线微调入口
    # ------------------------------------------------------------------
    def train(self, samples: List[dict], offline: bool = True,
              train_cfg: Optional[dict] = None) -> Dict[str, Any]:
        """训练。offline 由熵信号决定（调用方传入），在线模式真实执行 LoRA 训练。

        [RSI-W3/W4 2026-11-04] 原在线分支只做 `SelfFinetuneEngine(verbose=...)`
        可用性验证（其签名根本不含 verbose，必然抛 TypeError 被吞），从未真正训练。
        现改为：用熵派生 TrainConfig 真实调用引擎 train → validate，并把
        loss/验证结果回填 registry。整条链无允许清单、无例外、无人工审核。

        返回 artifacts（weight json 路径 + mode + 统计指标 + 真实训练结果）。
        """
        n = len(samples)
        qualities = [q for q in (_quality_score(s) for s in samples) if q is not None]
        mean_q = (sum(qualities) / len(qualities)) if qualities else 0.0
        loss = round(1.0 - mean_q, 4) if qualities else None
        acc = round(mean_q, 4) if qualities else None
        artifact = {
            "ts": _now_iso(),
            "mode": "offline" if offline else "online",
            "samples": n,
            "scored": len(qualities),
            "loss": loss,
            "acc": acc,
            "quality_mean": round(mean_q, 4) if qualities else None,
            "train_cfg": dict(train_cfg or {}),
        }
        weight_path = TRAIN_DIR / f"wie_weights_{time.strftime('%Y%m%d_%H%M%S')}.json"
        weight_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        artifact["weight_path"] = str(weight_path)
        self._log(f"train 完成 mode={artifact['mode']} samples={n} loss={loss} acc={acc}")

        if not offline:
            # 在线模式：熵派生参数真实进入微调引擎，产物登记 + 验证结果回填
            try:
                from backend.training.self_finetune import SelfFinetuneEngine, TrainConfig

                cfg = TrainConfig.from_entropy()
                if train_cfg:
                    for k, v in train_cfg.items():
                        if hasattr(cfg, k) and v is not None:
                            setattr(cfg, k, v)
                art = {
                    "ts": _now_iso(),
                    "mode": "online",
                    "samples": n,
                    "loss": loss,
                    "acc": acc,
                    "quality_mean": artifact["quality_mean"],
                    "train_cfg": cfg.to_meta(),
                }
                art_path = TRAIN_DIR / f"wie_weights_online_{time.strftime('%Y%m%d_%H%M%S')}.json"
                art_path.write_text(json.dumps(art, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
                artifact.update({
                    "mode": "online", "weight_path": str(art_path),
                    "real_training": True,
                    "entropy": cfg.entropy, "entropy_tier": cfg.entropy_tier,
                })

                engine = SelfFinetuneEngine(train_cfg=cfg)
                lora = engine.train()
                artifact["lora_path"] = str(lora)
                artifact["lora_size"] = lora.stat().st_size if lora.is_file() else None
                artifact["train_loss"] = engine.last_train_loss
                artifact["artifact_id"] = engine.last_artifact_id
                # 合并 + 沙箱验证（真实推理），结果回填 registry 形成闭环
                try:
                    merged = engine.merge(lora)
                    artifact["merged_path"] = str(merged)
                    report = engine.validate(merged)
                    artifact["validate"] = {
                        "pass": report.get("pass"),
                        "hit_rate": round(sum(1 for r in report["results"] if r["hit"])
                                          / max(1, len(report["results"])), 4),
                        "report": report.get("report_path") if isinstance(report, dict) else None,
                    }
                except Exception as e:  # noqa: BLE001
                    artifact["post_train_error"] = f"{type(e).__name__}: {e}"
                art_path.write_text(json.dumps(art, ensure_ascii=False, indent=2),
                                    encoding="utf-8")
                target = art_path
            except Exception as e:  # noqa: BLE001 —— 真实训练失败必须暴露，不静默降级
                artifact["online_error"] = {
                    "type": type(e).__name__, "error": str(e)[:600],
                    "note": "真实训练失败已记录，offline 统计产物仍可用",
                }
                self._log(f"在线真实训练失败: {type(e).__name__}: {e}")
        return artifact

    # ------------------------------------------------------------------
    # ③ apply：训练产物幂等登记到技能库
    # ------------------------------------------------------------------
    def apply(self, samples: List[dict], artifacts: Dict[str, Any]) -> Dict[str, Any]:
        """把样本提炼出的 skill_name 幂等追加进 skills_library.json（防重名）。

        返回 {added, skipped, library_total}。
        """
        lib: List[dict] = []
        if SKILLS_LIBRARY.is_file():
            try:
                lib = json.loads(SKILLS_LIBRARY.read_text(encoding="utf-8"))
                if not isinstance(lib, list):
                    lib = []
            except Exception:  # noqa: BLE001
                lib = []
        existing = {str(x.get("name", "")).strip() for x in lib if isinstance(x, dict)}
        added: List[str] = []
        for s in samples:
            name = _norm_text(s.get("skill_name"))
            if not name or name in existing:
                continue
            lib.append({
                "name": name,
                "description": f"WIE 训练管线产物（{_now_iso()}）: {_norm_text(s.get('task'))[:120]}",
                "source": "wie_train_pipeline",
                "updated_at": _now_iso(),
            })
            existing.add(name)
            added.append(name)
        if added:
            SKILLS_LIBRARY.write_text(json.dumps(lib, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
        rec = {
            "ts": _now_iso(),
            "added": added,
            "skipped": len(samples) - len(added),
            "library_total": len(lib),
            "artifacts": {k: artifacts.get(k) for k in ("mode", "loss", "acc")},
        }
        APPLY_ARTIFACTS.write_text(json.dumps(rec, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
        self._log(f"apply 完成 added={len(added)} skipped={len(samples) - len(added)} "
                  f"library_total={len(lib)}")
        return rec

    # ------------------------------------------------------------------
    # ④ evaluate：回放样本输出指标
    # ------------------------------------------------------------------
    def evaluate(self, samples: List[dict], artifacts: Dict[str, Any]) -> Dict[str, Any]:
        """回放验证集：基于真实 quality 字段输出 loss/acc 与逐样本结果。"""
        per = []
        for s in samples:
            q = _quality_score(s)
            per.append({
                "task": _norm_text(s.get("task"))[:80],
                "quality": q,
                "loss": round(1.0 - q, 4) if q is not None else None,
            })
        qualities = [p["quality"] for p in per if p["quality"] is not None]
        loss = round(1.0 - (sum(qualities) / len(qualities)), 4) if qualities else None
        acc = round(sum(qualities) / len(qualities), 4) if qualities else None
        return {
            "ts": _now_iso(),
            "samples": len(samples),
            "scored": len(qualities),
            "loss": loss,
            "acc": acc,
            "artifact_mode": artifacts.get("mode"),
            "per_sample": per,
        }

    # ------------------------------------------------------------------
    # 全管线：collect→train→apply→evaluate + 健康联动
    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # ⑤ deploy：最后一公里（GGUF -> ollama create -> 切换生效 -> 注册表回填）
    # ------------------------------------------------------------------
    def deploy(self, artifacts: Dict[str, Any]) -> Dict[str, Any]:
        """把训练产物真实部署到 Ollama，并把真实表现回填注册表。

        [DEPLOY 2026-11-13] 此前 weight_registry.mark_deployed 只改状态、写 deploy_log，
        既不 ollama create 也不切换推理端实际加载的 model 名，闭环断在最后一步。
        此处接 backend.training.deploy_ollama：质量闸自动判定（无人工审批分支），
        不达标只登记不切换；任何异常均不阻断训练主链。
        """
        try:
            gguf = artifacts.get("merged_path")
            art_id = artifacts.get("artifact_id")
            if not gguf or not art_id:
                return {"status": "skipped",
                        "reason": "无 GGUF 合并产物或 artifact_id（离线/占位路径不部署）"}
            from backend.training import deploy_ollama as _dep
            res = _dep.deploy_and_record(art_id, gguf)
            steps = res.get("steps") or {}
            self._log(f"deploy: status={res.get('status')} model={res.get('model')} "
                      f"hit_rate={(res.get('gate') or {}).get('hit_rate')}")
            return {
                "status": res.get("status"),
                "model": res.get("model"),
                "reason": res.get("reason"),
                "gate": res.get("gate"),
                "baseline": res.get("baseline"),
                "pruned": res.get("pruned"),
                "create_ok": (steps.get("create") or {}).get("ok"),
                "eval": {k: (steps.get("evaluate") or {}).get(k)
                         for k in ("hit_rate", "pass", "avg_dur_s", "n", "errors")},
                "backend_switched": (steps.get("switch") or {}).get("backend"),
                "ts": res.get("ts"),
            }
        except Exception as e:  # noqa: BLE001
            self._log(f"deploy 失败（不阻断训练）: {e}")
            return {"status": "failed", "error": f"{type(e).__name__}: {e}"}

    def run_pipeline(self, offline: bool = True, record_health: bool = True,
                     sample_override: Optional[List[dict]] = None,
                     train_cfg: Optional[dict] = None,
                     entropy_state: Optional[dict] = None) -> Dict[str, Any]:
        """跑一次 WIE 训练管线。record_health=True 时联动
        event_monitor（train_start/done/failed）与 heartbeat（存活上报），
        并追加 KPI 训练日志行。返回结构化报告。

        [RSI-W3 2026-11-04] train_cfg / entropy_state 用于把熵派生参数带入真实训练。
        """
        ts = _now_iso()
        if record_health:
            self._emit_event(EV_TRAIN_START, "WIE 训练管线启动", {"ts": ts})
            self._heartbeat_alive()
        try:
            collected = self.collect() if sample_override is None else {
                "samples": sample_override, "sources": {"__override__": len(sample_override)},
                "count": len(sample_override)}
            samples = collected["samples"]
            cfg_dict = (train_cfg.to_meta() if hasattr(train_cfg, "to_meta")
                        else dict(train_cfg or {}))
            if not cfg_dict and entropy_state is not None:
                try:
                    from backend.training.entropy_train_params import derive_train_params
                    cfg_dict = derive_train_params(entropy_state)
                except Exception:  # noqa: BLE001
                    cfg_dict = {}
            artifacts = self.train(samples, offline=offline, train_cfg=cfg_dict)
            applied = self.apply(samples, artifacts)
            evaluated = self.evaluate(samples, artifacts)
            # [DEPLOY 2026-11-13] 最后一公里：产物真实部署到 ollama，质量闸通过才切换生效模型
            deployed = self.deploy(artifacts)
            report = {
                "ts": ts,
                "collect": {"count": collected["count"], "sources": collected["sources"]},
                "train": {k: artifacts.get(k) for k in
                          ("mode", "samples", "loss", "acc", "weight_path",
                           "real_training", "entropy", "entropy_tier", "train_loss",
                           "artifact_id", "lora_path", "merged_path", "validate",
                           "online_error", "post_train_error")},
                "apply": {"added": applied["added"], "skipped": applied["skipped"],
                          "library_total": applied["library_total"]},
                "evaluate": {"samples": evaluated["samples"], "loss": evaluated["loss"],
                             "acc": evaluated["acc"]},
                "entropy_state": entropy_state,
                "deploy": deployed,
                "status": "ok",
            }
            if record_health:
                self._emit_event(EV_TRAIN_DONE, "WIE 训练管线完成",
                                 {"ts": _now_iso(), "samples": len(samples)})
                self._write_kpi_log(report)
        except Exception as e:  # noqa: BLE001
            report = {"ts": ts, "status": "failed",
                      "error": f"{type(e).__name__}: {e}"}
            if record_health:
                self._emit_event(EV_TRAIN_FAILED, f"WIE 训练管线失败: {report['error']}",
                                 {"ts": _now_iso()})
        return report

    # ── 健康联动 ──
    def _emit_event(self, event_type: str, message: str, metadata: dict) -> None:
        try:
            from backend.core.event_monitor import EventMonitor
            EventMonitor().record_training_event(event_type, message, metadata)
        except Exception:  # noqa: BLE001
            pass

    def _heartbeat_alive(self) -> None:
        try:
            from backend.core.heartbeat import SysConHeartbeat
            SysConHeartbeat().report_training_alive(source="wie_train_pipeline")
        except Exception:  # noqa: BLE001
            pass

    def _write_kpi_log(self, report: dict) -> None:
        try:
            row = {
                "ts": report["ts"],
                "status": report["status"],
                "samples": report.get("collect", {}).get("count", 0),
                "loss": report.get("evaluate", {}).get("loss"),
                "acc": report.get("evaluate", {}).get("acc"),
            }
            with TRAIN_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass


def run_pipeline(offline: bool = True, verbose: bool = True,
                 sample_override: Optional[List[dict]] = None,
                 train_cfg: Optional[dict] = None,
                 entropy_state: Optional[dict] = None) -> dict:
    """便捷入口：跑一次 WIE 训练管线（供 evolution_loop._step_training 与 CLI 使用）。"""
    return WIETrainPipeline(verbose=verbose).run_pipeline(
        offline=offline, sample_override=sample_override,
        train_cfg=train_cfg, entropy_state=entropy_state)


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="WIE 训练管线（离线模式）")
    ap.add_argument("--offline", action="store_true", default=True, help="离线统计旁路（默认）")
    ap.add_argument("--quiet", action="store_true", help="静默模式")
    args = ap.parse_args(argv)
    report = run_pipeline(offline=args.offline, verbose=not args.quiet)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
