#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""经验库实现参考包自检脚本。

校验项：
  1. src/ 下 5 个实现源文件齐全且未被裁剪
  2. samples/experiences_sample.json 为数组、恰好 3 条，字段完整且三类结果齐全
  3. samples/failure_experience_sample.jsonl 恰好 3 行且每行合法
  4. samples/facts 下 2 个 Markdown 非空
  5. 全包无本机绝对路径 / 用户名残留

用法：python verify.py
全部通过打印 PASS 并返回码 0，否则打印 FAIL 并返回码 1。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(ROOT, "src")
SAMPLE_DIR = os.path.join(ROOT, "samples")

EXPECTED_SRC = [
    "cognitive_memory.py",
    "cognitive_utils.py",
    "experience_backflow.py",
    "experience_memory.py",
    "trust_guard.py",
]
EXPECTED_EXP = 3
EXPECTED_FAIL = 3
EXPECTED_FACTS = 2

REQUIRED_EXP_FIELDS = [
    "exp_id", "task", "domain", "task_description", "final_result", "success",
    "outcome_score", "sc_value", "sc_outcome", "source",
]
REQUIRED_FAIL_FIELDS = ["ts", "task", "summary"]

SKIP_RESIDUE_FILES = {"verify.py"}
SCAN_EXT = (".py", ".json", ".jsonl", ".yaml", ".yml", ".md", ".sql", ".txt")

failures: list[str] = []
notes: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        failures.append(msg)


def read(path: str) -> str:
    with io.open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def check_sources() -> None:
    check(os.path.isdir(SRC_DIR), "缺少 src 目录")
    if not os.path.isdir(SRC_DIR):
        return
    actual = sorted(f for f in os.listdir(SRC_DIR) if f.endswith(".py"))
    missing = [f for f in EXPECTED_SRC if f not in actual]
    extra = [f for f in actual if f not in EXPECTED_SRC]
    check(not missing, "src 缺少实现文件: %s" % ", ".join(missing))
    check(not extra, "src 存在非预期文件: %s" % ", ".join(extra))
    for f in actual:
        text = read(os.path.join(SRC_DIR, f))
        check(len(text.splitlines()) > 30, "源码内容过短，疑似被裁剪: %s" % f)
    notes.append("src: %d 个实现文件" % len(actual))


def check_experiences() -> None:
    p = os.path.join(SAMPLE_DIR, "experiences_sample.json")
    check(os.path.isfile(p), "缺少 samples/experiences_sample.json")
    if not os.path.isfile(p):
        return
    try:
        obj = json.loads(read(p))
    except Exception as exc:  # noqa: BLE001
        failures.append("经验样例解析失败: %s" % exc)
        return
    recs = obj["experiences"] if isinstance(obj, dict) and "experiences" in obj else obj
    check(isinstance(recs, list), "经验样例应为数组")
    if not isinstance(recs, list):
        return
    check(len(recs) == EXPECTED_EXP,
          "经验样例应为 %d 条，实际 %d 条" % (EXPECTED_EXP, len(recs)))
    labels = set()
    for i, r in enumerate(recs):
        if not isinstance(r, dict):
            failures.append("第 %d 条经验不是对象" % (i + 1))
            continue
        for key in REQUIRED_EXP_FIELDS:
            check(key in r, "第 %d 条经验缺字段 %s" % (i + 1, key))
        labels.add(str(r.get("final_result", "")))
        check(str(r.get("exp_id", "")).startswith("exp"),
              "第 %d 条经验 exp_id 格式异常" % (i + 1))
    for label in ("成功", "部分成功", "失败"):
        check(label in labels, "经验样例缺少结果类型: %s" % label)
    notes.append("experiences: %d 条（%s）" % (len(recs), "/".join(sorted(labels))))


def check_failures() -> None:
    p = os.path.join(SAMPLE_DIR, "failure_experience_sample.jsonl")
    check(os.path.isfile(p), "缺少 samples/failure_experience_sample.jsonl")
    if not os.path.isfile(p):
        return
    lines = [l for l in read(p).splitlines() if l.strip()]
    check(len(lines) == EXPECTED_FAIL,
          "失败经验样例应为 %d 行，实际 %d 行" % (EXPECTED_FAIL, len(lines)))
    for i, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            failures.append("失败经验第 %d 行解析失败: %s" % (i, exc))
            continue
        for key in REQUIRED_FAIL_FIELDS:
            check(key in row, "失败经验第 %d 行缺字段 %s" % (i, key))
    notes.append("failure: %d 行 JSONL 合法" % len(lines))


def check_facts() -> None:
    d = os.path.join(SAMPLE_DIR, "facts")
    check(os.path.isdir(d), "缺少 samples/facts 目录")
    if not os.path.isdir(d):
        return
    files = sorted(f for f in os.listdir(d) if f.lower().endswith(".md"))
    check(len(files) == EXPECTED_FACTS,
          "事实卡片应为 %d 个，实际 %d 个" % (EXPECTED_FACTS, len(files)))
    for f in files:
        text = read(os.path.join(d, f))
        check(len(text.strip()) > 20, "事实卡片内容过短: %s" % f)
    notes.append("facts: %d 个卡片" % len(files))


DRIVE_PATH = re.compile(r"(?<![<\w])[A-Za-z]:[\\/]")
USER_NAME = re.compile("(?i)" + "admin" + "istrator")


def check_residue() -> None:
    hits: list[str] = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git"}]
        for f in files:
            if f in SKIP_RESIDUE_FILES or not f.lower().endswith(SCAN_EXT):
                continue
            p = os.path.join(base, f)
            text = read(p)
            rel = os.path.relpath(p, ROOT)
            m = DRIVE_PATH.search(text)
            if m:
                hits.append("%s: 本机盘符路径 %s" % (rel, m.group(0)))
            if USER_NAME.search(text):
                hits.append("%s: 含本机用户名" % rel)
    check(not hits, "存在脱敏残留: " + "; ".join(hits[:8]))
    notes.append("residue: 0 处本机路径/用户名")


def main() -> int:
    check_sources()
    check_experiences()
    check_failures()
    check_facts()
    check_residue()

    for n in notes:
        print("  - %s" % n)
    if failures:
        print("\nFAIL")
        for f in failures:
            print("  x %s" % f)
        return 1
    print("\nPASS experience_lib_core")
    return 0


if __name__ == "__main__":
    sys.exit(main())
