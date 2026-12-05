# -*- coding: utf-8 -*-
"""wgh_train_pipeline.py —— WGH 子系统独立训练管道（阶段一 · 断点1）

对应方案 §4.2 / §12：输入 WGH 子代理任务经验（subagent_state / audit / 任务日志），
清洗抽取 (指令, 动作, 结果, 反思) 四元组生成训练样本，输出 sandbox/wgh_train_data/*.jsonl。
独立 CLI 运行，不依赖主系统在线；含质量评估量化，低质量样本自动过滤。

兼容性：纯增量模块，不改 CognitiveCore 主链既有接口；消费端为阶段三
self_finetune.py（子系统数据微调）。回滚 = 删除本文件 + sandbox/wgh_train_data。

用法：
  python backend/training/wgh_train_pipeline.py --source data/subagent_state.json --output sandbox/wgh_train_data
  python backend/training/wgh_train_pipeline.py --source logs/app.log --output sandbox/wgh_train_data --log-source app
  python backend/training/wgh_train_pipeline.py --self-test   # 内置样例冒烟
"""

from __future__ import annotations

import argparse
import json
import logging

import re
import sys
from datetime import datetime
from pathlib import Path
__all__ = ["now_iso", "extract_from_subagent_state", "extract_from_app_log", "filter_low_quality", "write_jsonl", "build_report", "run", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = PROJECT_ROOT / "sandbox" / "wgh_train_data"
DEFAULT_SOURCE = PROJECT_ROOT / "data" / "subagent_state.json"

logger = logging.getLogger("wgh.train_pipeline")

# 四元组字段
QUAD_FIELDS = ("instruction", "action", "result", "reflection")

# 低质量判定阈值（可配环境变量覆盖）
MIN_SAMPLE_LEN = 8           # 有效内容最短字符数
MIN_CONFIDENCE = 0.3         # 子代理结果 confidence 下限
QUALITY_MIN_SCORE = 0.25     # 质量分下限，低于则过滤


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _norm_text(text) -> str:
    """归一化：去除多余空白与前后噪音。"""
    if text is None:
        return ""
    s = str(text)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _clean_instruction(task_text: str) -> str:
    """清洗指令：去掉任务前缀噪音、超长截断。"""
    s = _norm_text(task_text)
    if not s:
        return ""
    # 去掉常见包装前缀
    s = re.sub(r"^(请|麻烦|帮我|需要你)?(执行|完成|处理)?[:：]?\s*", "", s)
    return s[:800]


def _clean_result(result_text) -> str:
    """清洗结果：提取关键结论行，去掉冗长堆栈/工具重复。"""
    s = _norm_text(result_text)
    if not s:
        return ""
    # 工具调用残留噪音行
    lines = [ln for ln in s.split("\n") if ln and not ln.startswith("[CALL_TOOL:")]
    s = " ".join(lines)
    # 过长截断
    return s[:1200]


def _extract_reflection(agent: dict) -> str:
    """从 agent 状态中提取反思：acceptance/verification/错误信息。"""
    parts: list[str] = []
    res = agent.get("result") or {}
    if isinstance(res, dict):
        acc = res.get("acceptance") or {}
        if isinstance(acc, dict):
            if acc.get("success") is not None:
                parts.append(f"acceptance={'pass' if acc.get('success') else 'fail'}")
            if acc.get("refusal_reason"):
                parts.append(f"refusal={acc.get('refusal_reason')}")
        err = agent.get("error")
        if err:
            parts.append(f"error={_norm_text(err)}")
        if res.get("success") is not None:
            parts.append(f"success={'true' if res.get('success') else 'false'}")
    status = agent.get("status")
    if status:
        parts.append(f"status={status}")
    if not parts:
        return "no-reflection"
    return "; ".join(parts[:8])


def _quality_score(sample: dict) -> float:
    """量化样本质量（0~1）：长度、四元组完整度、指令含金量。"""
    score = 0.0
    total = 0.0
    for field in QUAD_FIELDS:
        v = _norm_text(sample.get(field, ""))
        total += 1.0
        if v and len(v) >= MIN_SAMPLE_LEN:
            score += 1.0
        elif v:
            score += 0.4
    completeness = score / total if total else 0.0

    instr = _norm_text(sample.get("instruction", ""))
    # 指令越具体质量越高：包含动词/工具名加分
    verb_bonus = 0.2 if any(k in instr for k in ("提取", "查找", "生成", "整理",
                                                 "分析", "创建", "写", "转", "搜")) else 0.0
    length_bonus = min(0.2, len(instr) / 1000.0)
    q = min(1.0, completeness * 0.6 + verb_bonus + length_bonus + 0.1)
    return round(q, 3)


def extract_from_subagent_state(path: Path) -> list[dict]:
    """从 subagent_state.json 提取经验四元组。"""
    samples: list[dict] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.error("读取 subagent_state 失败 %s: %s", path, exc)
        return samples
    agents = data.get("agents") or {}
    for name, agent in agents.items():
        if not isinstance(agent, dict):
            continue
        desc = agent.get("description") or ""
        res = agent.get("result") or {}
        if isinstance(res, str):
            res = {"response": res}
        if not isinstance(res, dict):
            continue
        response = res.get("response") or res.get("result") or ""
        instruction = _clean_instruction(desc or agent.get("task") or name)
        action = _norm_text(agent.get("tools") and ",".join(agent.get("tools", [])) or "")
        if not action:
            action = _norm_text(res.get("tool_used") or res.get("action") or "no-tool")
        result = _clean_result(response)
        reflection = _extract_reflection(agent)
        if not instruction or not result:
            continue
        samples.append({
            "instruction": instruction,
            "action": action,
            "result": result,
            "reflection": reflection,
        })
    return samples


def extract_from_app_log(path: Path, limit: int = 500) -> list[dict]:
    """从 app.log 任务日志提取经验四元组（按子代理相关行启发式切分）。"""
    samples: list[dict] = []
    if not path.exists():
        logger.warning("日志不存在: %s", path)
        return samples
    lines: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[-limit:]
    except Exception as exc:  # noqa: BLE001
        logger.error("读取日志失败: %s", exc)
        return samples

    buf: list[str] = []
    for line in lines:
        if any(k in line for k in ("subagent", "WGH", "子代理", "TaskAgent",
                                   "FileAgent", "run_sync", "run_loop")):
            buf.append(_norm_text(line[:500]))
        else:
            if buf and len(buf) >= 2:
                samples.append({
                    "instruction": _clean_instruction(buf[0][:200]),
                    "action": "log-trace",
                    "result": _clean_result(" | ".join(buf[1:])),
                    "reflection": "from-app-log",
                })
            buf = []
    if buf and len(buf) >= 2:
        samples.append({
            "instruction": _clean_instruction(buf[0][:200]),
            "action": "log-trace",
            "result": _clean_result(" | ".join(buf[1:])),
            "reflection": "from-app-log",
        })
    return samples


def filter_low_quality(samples: list[dict]) -> tuple[list[dict], list[dict]]:
    """低质量过滤：返回 (保留, 过滤)。质量分低于阈值或关键字段缺失即过滤。"""
    kept: list[dict] = []
    dropped: list[dict] = []
    for s in samples:
        score = _quality_score(s)
        s["_quality"] = score
        if score < QUALITY_MIN_SCORE or not _norm_text(s.get("result", "")):
            dropped.append(s)
        else:
            kept.append(s)
    return kept, dropped


def write_jsonl(samples: list[dict], out_dir: Path, run_tag: str) -> Path:
    """输出训练数据 jsonl（每行一个样本，带质量分与来源）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fname = f"wgh_train_{run_tag}_{ts}.jsonl"
    out_path = out_dir / fname
    with open(out_path, "w", encoding="utf-8") as f:
        for s in samples:
            record = {k: s.get(k, "") for k in QUAD_FIELDS}
            record["quality_score"] = s.get("_quality", 0.0)
            record["generated_at"] = now_iso()
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return out_path


def build_report(samples, dropped, out_path: Path) -> dict:
    """生成管道质量评估报告。"""
    total = len(samples) + len(dropped)
    avg_q = round(sum(s.get("_quality", 0) for s in samples) / len(samples), 3) if samples else 0.0
    by_domain: dict[str, int] = {}
    for s in samples:
        key = s.get("instruction", "")[:20]
        by_domain[key] = by_domain.get(key, 0) + 1
    return {
        "total_samples": total,
        "kept": len(samples),
        "dropped_low_quality": len(dropped),
        "keep_rate": round(len(samples) / total, 3) if total else 0.0,
        "avg_quality_score": avg_q,
        "output_file": str(out_path),
        "generated_at": now_iso(),
        "quality_filter_threshold": QUALITY_MIN_SCORE,
        "sample_domain_top": sorted(by_domain.items(), key=lambda x: -x[1])[:5],
    }


def run(source: Path, out_dir: Path, log_source: bool = False, self_test: bool = False) -> dict:
    """主流程：提取 → 过滤 → 写盘 → 报告。返回报告 dict。"""
    samples: list[dict] = []
    if self_test:
        samples = [
            {"instruction": "从桌面整理所有合同并汇总成表格",
             "action": "file_search,file_read,excel_generate",
             "result": "共发现 3 份合同，已生成汇总表 output/contracts.xlsx",
             "reflection": "success=true; acceptance=pass"},
            {"instruction": "查找近期的发票并提取金额",
             "action": "search_file,invoice_parsing",
             "result": "找到 2 张发票，金额合计 5300 元",
             "reflection": "success=true; status=idle"},
            {"x": "缺字段样本", "y": "应被过滤"},
        ]
        # 第三条字段缺失会被过滤，验证质量过滤生效
    elif log_source:
        samples = extract_from_app_log(source)
    else:
        samples = extract_from_subagent_state(source)

    kept, dropped = filter_low_quality(samples)
    if not kept:
        return {"total_samples": len(samples), "kept": 0, "dropped_low_quality": len(dropped),
                "keep_rate": 0.0, "output_file": "", "generated_at": now_iso(),
                "warning": "无有效样本产出（输入为空或全部低质量）"}

    run_tag = Path(source).stem if source and not self_test else "selftest"
    out_path = write_jsonl(kept, out_dir, run_tag)
    report = build_report(kept, dropped, out_path)
    logger.info("管道完成: kept=%d dropped=%d file=%s", len(kept), len(dropped), out_path)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="WGH 子系统独立训练管道（四元组抽取 → jsonl）")
    ap.add_argument("--source", default=str(DEFAULT_SOURCE), help="输入经验源（subagent_state / 日志）")
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT), help="输出目录（默认 sandbox/wgh_train_data）")
    ap.add_argument("--log-source", action="store_true", help="输入为 app.log 任务日志")
    ap.add_argument("--self-test", action="store_true", help="内置样例冒烟（不读外部输入）")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        report = run(Path(args.source), Path(args.output),
                     log_source=args.log_source, self_test=args.self_test)
    except Exception as exc:  # noqa: BLE001
        logger.error("管道执行失败: %s", exc)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("kept", 0) > 0 else 0 if report.get("total_samples", 0) == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
