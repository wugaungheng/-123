#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""技能库实现参考包自检脚本。

校验项：
  1. src/ 下 11 个实现源文件齐全
  2. samples/skills 下 3 个技能 JSON 可解析，且字段结构完整
  3. samples/strategies 下 1 个策略 YAML 非空且可取顶层键
  4. samples/wgh_weights_sample.json 恰好 1 条记录，路径为占位符
  5. schema/schema.sql 可在内存库执行，7 张表均可查询，索引齐全
  6. 全包无本机绝对路径 / 用户名残留

用法：python verify.py
全部通过打印 PASS 并返回码 0，否则打印 FAIL 并返回码 1。
"""
from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(ROOT, "src")
SAMPLE_DIR = os.path.join(ROOT, "samples")
SCHEMA_PATH = os.path.join(ROOT, "schema", "schema.sql")

EXPECTED_SRC = [
    "auto_evo_skill_bridge.py",
    "knowledge_graph.py",
    "relation_miner.py",
    "skill_extraction_strategy.py",
    "skill_extractor.py",
    "skill_graph_sync.py",
    "skill_hotloader.py",
    "skill_ledger.py",
    "skill_matcher.py",
    "skill_quality.py",
    "skill_registry.py",
]
EXPECTED_SKILL_SAMPLES = 3
EXPECTED_STRATEGY_SAMPLES = 1
EXPECTED_TABLES = [
    "entities",
    "memory_entries",
    "memory_evolution_log",
    "memory_snapshots",
    "patterns",
    "relations",
    "skills",
]
MIN_INDEXES = 15

SKIP_RESIDUE_FILES = {"verify.py"}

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


def check_skills() -> None:
    d = os.path.join(SAMPLE_DIR, "skills")
    check(os.path.isdir(d), "缺少 samples/skills 目录")
    if not os.path.isdir(d):
        return
    files = sorted(f for f in os.listdir(d) if f.endswith(".json"))
    check(len(files) == EXPECTED_SKILL_SAMPLES,
          "技能样例数量应为 %d，实际 %d" % (EXPECTED_SKILL_SAMPLES, len(files)))
    for f in files:
        p = os.path.join(d, f)
        try:
            obj = json.loads(read(p))
        except Exception as exc:  # noqa: BLE001
            failures.append("技能 JSON 解析失败 %s: %s" % (f, exc))
            continue
        check(isinstance(obj, dict), "技能 JSON 顶层应为对象: %s" % f)
        for key in ("name", "description", "prompt", "score"):
            check(key in obj, "技能 JSON 缺字段 %s: %s" % (key, f))
        if isinstance(obj, dict) and obj.get("name"):
            check(obj["name"] == os.path.splitext(f)[0],
                  "技能 name 与文件名不一致: %s" % f)
        check(os.path.getsize(p) > 100, "技能 JSON 疑似空文件: %s" % f)
    notes.append("skills: %d 个技能 JSON 合法" % len(files))


def check_strategies() -> None:
    d = os.path.join(SAMPLE_DIR, "strategies")
    check(os.path.isdir(d), "缺少 samples/strategies 目录")
    if not os.path.isdir(d):
        return
    files = sorted(f for f in os.listdir(d) if f.lower().endswith((".yaml", ".yml")))
    check(len(files) == EXPECTED_STRATEGY_SAMPLES,
          "策略样例数量应为 %d，实际 %d" % (EXPECTED_STRATEGY_SAMPLES, len(files)))
    for f in files:
        text = read(os.path.join(d, f))
        check(bool(text.strip()), "策略 YAML 为空: %s" % f)
        for key in ("id", "name", "module"):
            check(re.search(r"(?m)^%s\s*:" % key, text) is not None,
                  "策略 YAML 缺顶层键 %s: %s" % (key, f))
        check("strategies:" in text, "策略 YAML 缺 strategies 段: %s" % f)
    notes.append("strategies: %d 个 YAML 合法" % len(files))


def check_weights() -> None:
    p = os.path.join(SAMPLE_DIR, "wgh_weights_sample.json")
    check(os.path.isfile(p), "缺少 samples/wgh_weights_sample.json")
    if not os.path.isfile(p):
        return
    try:
        obj = json.loads(read(p))
    except Exception as exc:  # noqa: BLE001
        failures.append("权重样例解析失败: %s" % exc)
        return
    recs = obj.get("weights") if isinstance(obj, dict) else obj
    check(isinstance(recs, list), "权重样例结构应为 {weights: [...]}")
    if not isinstance(recs, list):
        return
    check(len(recs) == 1, "权重样例应恰好 1 条，实际 %d 条" % len(recs))
    if recs:
        path_val = str(recs[0].get("model_path", ""))
        check(path_val.startswith("<"), "权重样例 model_path 未占位化: %s" % path_val)
        check(not re.search(r"(?i)^[a-z]:[\\/]", path_val),
              "权重样例 model_path 含本机盘符: %s" % path_val)
    notes.append("weights: 1 条注册样例")


def check_schema() -> None:
    check(os.path.isfile(SCHEMA_PATH), "缺少 schema/schema.sql")
    if not os.path.isfile(SCHEMA_PATH):
        return
    script = read(SCHEMA_PATH)
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(script)
    except Exception as exc:  # noqa: BLE001
        failures.append("schema.sql 执行失败: %s" % exc)
        return
    for t in EXPECTED_TABLES:
        try:
            n = con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        except Exception as exc:  # noqa: BLE001
            failures.append("schema.sql 缺表或不可查询 %s: %s" % (t, exc))
            continue
        check(n >= 1, "表 %s 无样例行" % t)
    idx = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'")]
    check(len(idx) >= MIN_INDEXES,
          "索引数量不足，期望 >= %d，实际 %d" % (MIN_INDEXES, len(idx)))
    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    check(integrity == "ok", "schema.sql 建库完整性检查异常: %s" % integrity)
    check("knowledge_graph.db" not in script or "不携带" in script,
          "schema.sql 未说明不携带全量数据库")
    con.close()
    notes.append("schema: 7 表 / %d 索引，样例可查询" % len(idx))


DRIVE_PATH = re.compile(r"(?<![<\w])[A-Za-z]:[\\/]")
USER_NAME = re.compile("(?i)" + "admin" + "istrator")
SCAN_EXT = (".py", ".json", ".jsonl", ".yaml", ".yml", ".md", ".sql", ".txt")


def check_residue() -> None:
    hits: list[str] = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in {"__pycache__", ".git"}]
        for f in files:
            if f in SKIP_RESIDUE_FILES:
                continue
            if not f.lower().endswith(SCAN_EXT):
                continue
            p = os.path.join(base, f)
            text = read(p)
            rel = os.path.relpath(p, ROOT)
            for m in DRIVE_PATH.finditer(text):
                hits.append("%s: 本机盘符路径 %s" % (rel, m.group(0)))
                break
            if USER_NAME.search(text):
                hits.append("%s: 含本机用户名" % rel)
    check(not hits, "存在脱敏残留: " + "; ".join(hits[:8]))
    notes.append("residue: 0 处本机路径/用户名")


def main() -> int:
    check_sources()
    check_skills()
    check_strategies()
    check_weights()
    check_schema()
    check_residue()

    for n in notes:
        print("  - %s" % n)
    if failures:
        print("\nFAIL")
        for f in failures:
            print("  x %s" % f)
        return 1
    print("\nPASS skill_lib_core")
    return 0


if __name__ == "__main__":
    sys.exit(main())
