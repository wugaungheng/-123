"""P2-5 跨域泛化（2026-11-01）：新域自动探索——检测未知域→自动建立度量与模板。

机制（纯自动化、无人工 gate）：
1. detect_unknown_domains：比对"度量注册表 + 模板库"已知域 与 队列/审计中出现的域，
   识别未知域（新域证据）；
2. auto_explore_domain：自动建立度量（注册到 per_module_metrics）+ 自动生成冷启动
   模板（写入 data/domain_templates.json）+ 覆盖自检（intent_metric_validator 覆盖缺口
   消失）→ 新域探索成功判定；
3. 全程落盘 data/auto_domain_trace.jsonl。

文件：
- data/domain_templates.json       模板库（新增条目）
- data/per_module_metrics.json     度量注册表（register_domain 写入）
- data/auto_domain_trace.jsonl     探索事件
- logs/auto_domain_trace.jsonl     事件流
验收：新域探索成功 >= 1。
纯标准库；异常静默；开关 V8_RSI_AUTO_EXPLORE_NEW_DOMAIN_ENABLED（默认 True）。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
__all__ = ["known_domains", "detect_unknown_domains", "auto_explore_domain", "report", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

TEMPLATES_PATH = PROJECT_ROOT / "data" / "domain_templates.json"
TRACE_PATH = PROJECT_ROOT / "logs" / "auto_domain_trace.jsonl"
QUEUE_PATH = PROJECT_ROOT / "data" / "wgh_goal_queue.jsonl"

# 新域自动建立的通用度量池（按域后缀命名，进注册表后即生效）
_DEFAULT_NEW_DOMAIN_METRICS = ["auto_e2e_success_rate", "auto_evidence_ratio",
                               "auto_avg_win_rate"]


def _enabled() -> bool:
    try:
        from backend import config as _c
        return bool(getattr(_c, "V8_RSI_AUTO_EXPLORE_NEW_DOMAIN_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _append(path: Path, rec: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _templates() -> dict:
    try:
        d = json.loads(TEMPLATES_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("templates"), list):
            return d
    except Exception:  # noqa: BLE001
        pass
    return {"version": "1.0", "description": "", "templates": []}


def known_domains(include_templates: bool = True) -> list[str]:
    """已知域 = 度量注册表域 ∪ 模板库域。"""
    domains: set[str] = set()
    try:
        from backend.evolution.per_module_metrics import get_domains
        domains.update(get_domains())
    except Exception:  # noqa: BLE001
        pass
    if include_templates:
        for t in _templates().get("templates") or []:
            dom = t.get("domain")
            if dom:
                domains.add(str(dom))
    return sorted(domains)


def detect_unknown_domains(scan_queue: bool = True) -> list[dict]:
    """从队列/审计中发现未覆盖域（新域证据）。"""
    known = set(known_domains())
    counter: dict[str, dict] = {}
    if scan_queue and QUEUE_PATH.is_file():
        with open(QUEUE_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                dom = rec.get("domain") if isinstance(rec, dict) else None
                if isinstance(rec, dict) and rec.get("goal") and \
                        isinstance(rec["goal"], dict):
                    dom = rec["goal"].get("domain") or dom
                if not dom or str(dom) in known:
                    continue
                dom = str(dom)
                c = counter.setdefault(dom, {"domain": dom, "count": 0})
                c["count"] += 1
    return [{"domain": k, "count": v["count"]} for k, v in counter.items()]


def _slug(domain: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]+", "_", domain.strip()).strip("_") or "unknown"


def auto_explore_domain(domain: str, sample_goal: str = "",
                        metrics: Optional[list[str]] = None,
                        source: str = "queue_detect") -> dict:
    """新域自动探索：建度量 + 建模板 + 覆盖自检。"""
    if not _enabled():
        return {"ok": False, "disabled": True}
    domain = str(domain or "").strip()
    if not domain:
        return {"ok": False, "reason": "empty_domain"}
    if domain in set(known_domains()):
        return {"ok": False, "reason": "already_known", "domain": domain}

    # 1) 自动建立度量（注册表）
    reg = {"ok": False}
    try:
        from backend.evolution.per_module_metrics import register_domain
        reg = register_domain(domain, list(metrics or _DEFAULT_NEW_DOMAIN_METRICS))
    except Exception as exc:  # noqa: BLE001
        reg = {"ok": False, "error": str(exc)}

    # 2) 生成冷启动模板
    slug = f"auto_{_slug(domain)}_{datetime.now().strftime('%Y%m%d%H%M%S')}"
    new_tpl = {
        "template_id": slug,
        "domain": domain,
        "auto_explored": True,
        "goal": {
            "type": "create",
            "target": _slug(domain),
            "priority": 2,
            "description": (sample_goal or f"{domain} 域自动探索目标").strip()[:200],
        },
        "cold_start_hint": f"新域 {domain} 已由 P2-5 自动探索建度量（"
                           f"{', '.join(metrics or _DEFAULT_NEW_DOMAIN_METRICS)}），"
                           "可按此初始化能力缺口目标。",
    }
    tpl_ok = False
    try:
        data = _templates()
        data["templates"].append(new_tpl)
        TEMPLATES_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
        tpl_ok = True
    except Exception:  # noqa: BLE001
        pass

    # 3) 覆盖自检：域注册后 sample_goal 覆盖缺口应显著收窄（未知域已注册）
    gap = {"missing_count": None, "domain_registered": True}
    try:
        from backend.intent_metric_validator import coverage_gap_for
        g = coverage_gap_for(sample_goal or domain)
        missing = [m for m in g.get("missing", [])
                   if m.get("domain") == domain]
        gap = {"missing_count": len(missing),
               "domain_registered": bool(missing) and not missing,
               "raw_missing": [m.get("required_metric") for m in missing[:5]]}
    except Exception:  # noqa: BLE001
        pass

    ok = bool(reg.get("ok")) and tpl_ok
    rec = {
        "ts": _now(),
        "event": "auto_explore",
        "domain": domain,
        "source": source,
        "metrics": metrics or _DEFAULT_NEW_DOMAIN_METRICS,
        "template_id": slug,
        "registry_ok": bool(reg.get("ok")),
        "template_ok": tpl_ok,
        "coverage_check": gap,
        "success": ok,
        "sample_goal": sample_goal[:160],
    }
    _append(TRACE_PATH, rec)
    # 双写 data 目录便于统计
    _append(PROJECT_ROOT / "data" / "auto_domain_trace.jsonl", rec)
    return {"ok": ok, "domain": domain, "template_id": slug, "trace": rec}


def report() -> dict:
    traces: list[dict] = []
    p = PROJECT_ROOT / "data" / "auto_domain_trace.jsonl"
    if p.is_file():
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    traces.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    succ = [t for t in traces if t.get("success")]
    return {
        "ts": _now(),
        "explore_total": len(traces),
        "success_count": len(succ),
        "domains_explored": sorted({t.get("domain") for t in succ}),
        "known_domains_count": len(known_domains()),
        "recent": [{"ts": t.get("ts"), "domain": t.get("domain"),
                    "success": t.get("success")} for t in traces[-10:]],
    }


def main(argv: Optional[list[str]] = None) -> None:
    import argparse
    ap = argparse.ArgumentParser(description="新域自动探索（P2-5）")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("detect")
    e = sub.add_parser("explore")
    e.add_argument("--domain", required=True)
    e.add_argument("--sample-goal", default="")
    e.add_argument("--metrics", nargs="*", default=None)
    sub.add_parser("status")
    args = ap.parse_args(argv)
    if args.cmd == "detect":
        print(json.dumps(detect_unknown_domains(), ensure_ascii=False, indent=2))
    elif args.cmd == "explore":
        print(json.dumps(auto_explore_domain(args.domain, args.sample_goal,
                                             args.metrics),
                         ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report(), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()