"""P2-1 可靠生成（2026-11-01）：截断修复训练对构造 + 代码完整性自审副任务 + 截断率护栏。

依赖链位置：本模块位于可靠生成层，独立可测；供 code_exec 截断续写区
（P1-A）以延迟导入方式挂钩，避免循环依赖。

能力：
1. build_repair_pairs：从 logs/exec_failures.jsonl 提取截断类失败代码
   （error_msg 含 SyntaxError/截断特征、带 code_body），复用 P1-A 规则
   闭合器（_heal_unclosed）生成"错误样本 → 修复样本"训练对，存
   data/wgh_gen_failure_samples/trunc_repair_pairs.jsonl；
2. self_audit_code：代码完整性自审副任务——语法预检 + 括号/引号闭合扫描，
   输出 {ok, issues, truncated, hint}，作为截断修复的训练信号落盘
   logs/wgh_self_audit.jsonl；
3. track_trunc_failure / trunc_rate_metrics：窗口截断率统计（护栏，
   目标窗口截断占比 <= 10%），落 logs/wgh_gen_failure_metrics.jsonl。

本模块不引入第三方依赖，纯标准库。
"""

from __future__ import annotations

import ast
import hashlib
import json

import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
__all__ = ["scan_unclosed", "heal_unclosed", "build_repair_pairs", "self_truncation_failure", "self_audit_code", "trunc_rate_metrics", "track_trunc_failure", "enabled", "main"]

PROJECT_ROOT = Path(__file__).resolve().parents[2]

REPAIR_PAIRS_PATH = PROJECT_ROOT / "data" / "wgh_gen_failure_samples" / "trunc_repair_pairs.jsonl"
SELF_AUDIT_PATH = PROJECT_ROOT / "data" / "wgh_self_audit.jsonl"
TRUNC_METRICS_PATH = PROJECT_ROOT / "logs" / "wgh_gen_failure_metrics.jsonl"
DEFAULT_FEED_LIMIT = 4000


# ---------------------------------------------------------------------------
# 本地工具：括号/引号闭合扫描（与 code_exec._heal_* 同源语义，独立成库便于复用）
# ---------------------------------------------------------------------------
def scan_unclosed(code: str) -> tuple[list[str], str]:
    """返回 (需按反序补全的括号闭合符列表, 需补全的未闭合引号 '')。"""
    stack = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    closes = {")": "(", "]": "[", "}": "{"}
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if ch == "#":
            while i < n and code[i] not in "\r\n":
                i += 1
            continue
        if ch in "\"'":
            triple = code[i:i + 3]
            q = triple if triple in ('"""', "'''") else ch
            j = i + len(q)
            while j < n:
                if code[j] == "\\":
                    j += 2
                    continue
                if code[j:j + len(q)] == q:
                    j += len(q)
                    break
                j += 1
            i = j if j < n else n
            continue
        if ch in "([{":
            stack.append(ch)
        elif ch in closes:
            if stack and stack[-1] == closes[ch]:
                stack.pop()
        i += 1
    return [pairs[op] for op in stack[::-1]], _open_quote(code)


def _open_quote(code: str) -> str:
    """检测代码末尾未闭合字符串引号（状态机，逻辑同 code_exec）。"""
    state = 0
    i, n = 0, len(code)
    while i < n:
        ch = code[i]
        if state == 0:
            if ch == "#":
                while i < n and code[i] not in "\r\n":
                    i += 1
                continue
            q3 = code[i:i + 3]
            if q3 in ('"""', "'''"):
                state = 3 if q3 == "'''" else 4
                i += 3
                continue
            if ch in "\"'":
                state = 1 if ch == "'" else 2
                i += 1
                continue
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if state in (3, 4):
            q3 = "'''" if state == 3 else '"""'
            if code[i:i + 3] == q3:
                state = 0
                i += 3
                continue
            i += 1
            continue
        q = "'" if state == 1 else '"'
        if ch == q:
            state = 0
        elif ch in "\r\n":
            state = 0
        i += 1
    if state == 3:
        return "'''"
    if state == 4:
        return '"""'
    if state == 1:
        return "'"
    if state == 2:
        return '"'
    return ""


def heal_unclosed(code: str) -> Optional[str]:
    """规则修复：补全截断处缺失括号/引号，AST 通过才返回；否则 None。"""
    if not code:
        return None
    healed = code
    open_q = _open_quote(healed)
    closers, _ = scan_unclosed(healed)
    suffix = ""
    if open_q:
        suffix = open_q + "".join(closers)
    elif closers:
        suffix = "".join(closers)
    if not suffix:
        return None
    healed = healed.rstrip() + suffix + "\n"
    if healed == code:
        return None
    try:
        ast.parse(healed)
    except SyntaxError:
        return None
    return healed





# ---------------------------------------------------------------------------
# 训练对构造
# ---------------------------------------------------------------------------
def _unescape_code(s: str) -> str:
    """exec_failures 的 code_body 常为双重转义（字面 \\n 而非真实换行），
    仅当含字面反斜杠+n 且无真实换行时反转义回可解析代码。"""
    if s and "\\n" in s and "\n" not in s:
        try:
            import codecs
            return codecs.decode(s, "unicode_escape")
        except Exception:  # noqa: BLE001
            return s
    return s


def build_repair_pairs(feed_path: Optional[Path] = None,
                       limit: int = DEFAULT_FEED_LIMIT) -> dict:
    """从 exec_failures 提取截断样本，构造 错误→修复 训练对。

    [P2-1 优化 2026-11-01] 稳定指纹去重：改用 hashlib.sha256 稳定签名
    （原 hash() 受 PYTHONHASHSEED 随机化影响，跨进程去重失效导致修复
    对重复累积）；并加载历史已写对做跨运行去重，避免存量膨胀。
    """
    feed = feed_path or (PROJECT_ROOT / "logs" / "exec_failures.jsonl")
    pairs: list[dict] = []
    seen_sig: set[str] = set()
    n_trunc = 0
    n_total = 0

    def _stable_sig(code: str) -> str:
        return hashlib.sha256(code[-120:].encode("utf-8", errors="replace")).hexdigest()

    # 加载历史已写对的签名，跨运行去重（防止同一样本反复追加）
    hist_sig: set[str] = set()
    try:
        if REPAIR_PAIRS_PATH.is_file():
            with open(REPAIR_PAIRS_PATH, "r", encoding="utf-8",
                      errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        hr = json.loads(line)
                    except Exception:
                        continue
                    src = str(hr.get("source_broken") or "")
                    if src:
                        hist_sig.add(_stable_sig(src))
    except Exception:  # noqa: BLE001
        hist_sig = set()

    # 按错误类型分桶统计（供后续回流消费：模板/权重更新优先按高发桶）
    pattern_bucket: dict[str, int] = {}
    if feed.is_file():
        with open(feed, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                n_total += 1
                if not self_truncation_failure(rec):
                    continue
                n_trunc += 1
                code_body = _unescape_code(str(rec.get("code_body") or "").strip())
                if not code_body:
                    continue
                repaired = heal_unclosed(code_body)
                sig = _stable_sig(code_body)
                if sig in seen_sig or sig in hist_sig:
                    continue
                seen_sig.add(sig)
                pattern = _pattern_of(code_body)
                pattern_bucket[pattern] = pattern_bucket.get(pattern, 0) + 1
                pairs.append({
                    "ts": str(rec.get("ts") or datetime.now().isoformat(timespec="seconds")),
                    "tool": str(rec.get("tool") or ""),
                    "error_type": str(rec.get("error_type") or ""),
                    "error_msg": str(rec.get("error_msg") or "")[:300],
                    "source_broken": code_body,
                    "repaired": repaired or "",
                    "repairable": repaired is not None,
                    "pattern": pattern,
                })
                if len(pairs) >= limit:
                    break
    REPAIR_PAIRS_PATH.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(REPAIR_PAIRS_PATH, "a", encoding="utf-8") as f:
        for p in pairs:
            if not p.get("repairable"):
                continue
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
            written += 1
    return {
        "written": written,
        "candidates": len(pairs),
        "trunc_failures": n_trunc,
        "total_failures": n_total,
        "feed": str(feed),
        "seed_count": len(hist_sig),
        "pattern_buckets": dict(sorted(
            pattern_bucket.items(), key=lambda kv: -kv[1])),
    }


def _pattern_of(code: str) -> str:
    closers, open_q = scan_unclosed(code)
    if open_q:
        return "open_string_quote"
    if closers:
        return "unclosed_" + "".join(closers)
    return "syntax_other"


def self_truncation_failure(rec: dict) -> bool:
    """更稳健的截断失败判定：错误行尾特征 or 代码体 AST 不完整 + message 指向截断。"""
    em = str(rec.get("error_msg") or "")
    code_body = _unescape_code(str(rec.get("code_body") or "").strip())
    if "截断" in em or "unexpected EOF" in em or "unexpected end of file" in em.lower():
        return True
    if ("f-string expression part cannot include a backslash" in em
            or ("backslash" in em and "f-string" in em)):
        return False  # f-string 反斜杠限制（P1-A 已有 hint），非截断
    if "SyntaxError" in em and code_body:
        try:
            ast.parse(code_body)
            return False
        except SyntaxError:
            return True
    if rec.get("error_type") == "exit_code" and code_body:
        try:
            ast.parse(code_body)
            return False
        except SyntaxError:
            # 仅当错误信息带行尾未闭合特征才算截断
            tail = em.strip().splitlines()[-1] if em.strip() else ""
            return "SyntaxError" in em or "line" in tail
    return False


# ---------------------------------------------------------------------------
# 代码完整性自审副任务
# ---------------------------------------------------------------------------
def self_audit_code(code: str, context: Optional[dict] = None) -> dict:
    """代码完整性自审：语法 + 括号/引号闭合 + 截断判定。

    context 可带 {tool, goal, seq} 便于溯源；审计行追加 data/wgh_self_audit.jsonl。
    """
    issues: list[str] = []
    truncated_est = False
    hint = ""
    ok = True
    if not code or not code.strip():
        ok = False
        issues.append("empty_code")
    if ok:
        try:
            ast.parse(code)
        except SyntaxError as e:
            ok = False
            issues.append(f"syntax_error_line_{e.lineno}:{e.msg}")
            truncated_est = True
            hint = "语法未闭合，疑似截断，应按 P1-A 规则补全后重试或拆分短块"
    if ok:
        closers, open_q = scan_unclosed(code)
        if closers or open_q:
            ok = False
            issues.append("unclosed_brackets_or_string")
            truncated_est = True
            hint = f"存在未闭合结构（{''.join(closers)}{open_q}），疑似截断"
    n_issues_limit = 20000
    audit_rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "ok": ok,
        "truncated": truncated_est,
        "issues": issues[:8],
        "issues_count": len(issues),
        "hint": hint,
        "context": context or {},
    }
    try:
        if SELF_AUDIT_PATH.stat().st_size > 20 * 1024 * 1024:
            _rotate_jsonl(SELF_AUDIT_PATH)
    except OSError:
        pass
    try:
        SELF_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(SELF_AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(audit_rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return audit_rec


def _rotate_jsonl(path: Path, max_lines: int = 20_000) -> None:
    """超出阈值时丢弃旧行，保留尾部 max_lines 行（防无限增长）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
        if len(lines) <= max_lines:
            return
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines[-max_lines:])
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 截断率护栏（窗口统计）
# ---------------------------------------------------------------------------
def trunc_rate_metrics(window_s: int = 7 * 86400) -> dict:
    """计算窗口内截断失败占比（护栏目标 <=10%）。落 logs/wgh_gen_failure_metrics.jsonl。"""
    feed = PROJECT_ROOT / "logs" / "exec_failures.jsonl"
    now = time.time()
    trunc_cnt = 0
    total_cnt = 0
    if feed.is_file():
        with open(feed, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                try:
                    ts = datetime.fromisoformat(str(rec.get("ts") or "")).timestamp()
                except Exception:
                    continue
                if now - ts > window_s:
                    continue
                total_cnt += 1
                if self_truncation_failure(rec):
                    trunc_cnt += 1
    rate = (trunc_cnt / total_cnt) if total_cnt else 0.0
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "window_s": window_s,
        "trunc_failures": trunc_cnt,
        "total_failures": total_cnt,
        "trunc_rate": round(rate, 4),
        "target": 0.10,
        "met": rate <= 0.10,
    }
    try:
        TRUNC_METRICS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(TRUNC_METRICS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    return rec


def track_trunc_failure(error_msg: str, code_body: str = "") -> None:
    """供 code_exec 截断命中处回调（延迟导入，静默失败）。"""
    try:
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "error_msg": str(error_msg)[:300],
            "code_body": str(code_body)[:4000],
            "repairable": heal_unclosed(str(code_body)) is not None,
        }
        SELF_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(PROJECT_ROOT / "data" / "wgh_generated_trunc_trace.jsonl",
                  "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def enabled() -> bool:
    try:
        from backend import config as _cfg
        return bool(getattr(_cfg, "V8_RSI_TRUNC_PAIR_ENABLED", True))
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------------------
# B1 遗留项（2026-11-01）：截断率统计 CLI 入口（可手动触发 / 供 automation 调度）
# ---------------------------------------------------------------------------
def main(argv: Optional[list] = None) -> int:
    """截断率窗口统计入口（B1 可自动化项落地）。

    python -m backend.tools.trunc_repair_pairs --window-days 7
    输出真实截断率并追加落盘 logs/wgh_gen_failure_metrics.jsonl。
    """
    import argparse

    parser = argparse.ArgumentParser(description="窗口截断率统计（B1）")
    parser.add_argument("--window-days", type=int, default=7,
                        help="统计窗口天数（默认 7）")
    parser.add_argument("--json", action="store_true",
                        help="以 JSON 单行输出")
    args = parser.parse_args(argv)

    window_s = max(1, int(args.window_days)) * 86400
    rec = trunc_rate_metrics(window_s=window_s)
    if args.json:
        print(json.dumps(rec, ensure_ascii=False))
    else:
        print(f"ts={rec['ts']} window_days={args.window_days} "
              f"trunc_failures={rec['trunc_failures']} "
              f"total_failures={rec['total_failures']} "
              f"trunc_rate={rec['trunc_rate']} "
              f"target={rec['target']} met={rec['met']}")
    return 0


if __name__ == "__main__":  # pragma: no cover —— 独立/调度入口
    raise SystemExit(main())