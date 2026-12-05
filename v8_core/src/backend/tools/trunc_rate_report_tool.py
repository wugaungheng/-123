"""B1 遗留项（2026-11-01）：截断率窗口统计自动化工具。

作为 workflow 可调度步骤（tool_name="trunc_rate_report"），也供手动触发：
  python -c "from backend.tools.trunc_rate_report_tool import TruncRateReportTool; \
print(TruncRateReportTool().run())"
内部复用 trunc_repair_pairs.trunc_rate_metrics 统计真实截断率，
并追加落盘 logs/wgh_gen_failure_metrics.jsonl（与 CLI 入口同源）。
"""
from __future__ import annotations

import json

from backend.tools.registry import BaseTool
from backend.tools import trunc_repair_pairs
__all__ = ["TruncRateReportTool"]


class TruncRateReportTool(BaseTool):
    """窗口截断率统计（B1）：返回当前窗口截断率、与目标 ≤10% 的达标情况。"""

    name: str = "trunc_rate_report"
    description: str = (
        "统计截断修复护栏指标：给定窗口（默认 7 天≈604800s）内 exec_failures "
        "中因代码截断导致的失败占比 trunc_rate，与目标 target=0.10 对比输出 met；"
        "结果追加落盘 logs/wgh_gen_failure_metrics.jsonl。"
    )
    parameters: dict = {
        "type": "object",
        "properties": {
            "window_days": {
                "type": "integer",
                "description": "统计窗口天数（默认 7）",
            },
        },
    }

    def run(self, window_days: int = 7) -> dict:
        window_s = max(1, int(window_days)) * 86400
        try:
            rec = trunc_repair_pairs.trunc_rate_metrics(window_s=window_s)
            rec["tool"] = self.name
            rec["window_days"] = int(window_days)
            return rec
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "tool": self.name,
                "error": f"trunc_rate_metrics 执行失败: {exc}",
            }


if __name__ == "__main__":  # pragma: no cover —— 直接手动触发
    print(json.dumps(TruncRateReportTool().run(7), ensure_ascii=False))