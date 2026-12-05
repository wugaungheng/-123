"""_analyze: V8 自演化引擎自动补全的模块说明（self_code 生成，纯增量、可回滚）。"""
import pathlib
ROOT = pathlib.Path(r"<V8_ROOT>")
target = ROOT / "backend/core/cognitive_search.py"
text = target.read_text(encoding="utf-8-sig")
lines = text.splitlines()
for i, line in enumerate(lines, 1):
    if "search_plan" in line:
        lo = max(1, i - 30)
        hi = min(len(lines), i + 30)
        print("=== search_plan at line", i, "===")
        for j in range(lo, hi + 1):
            print(f"{j:5d}: {lines[j-1]}")
        print()
