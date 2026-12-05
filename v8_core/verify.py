#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IRE-AGI V8 Core 完整性自检。

用法:
    python verify.py                 # 结构 + 语法自检
    python verify.py --checksums     # 追加逐文件 sha256 比对
    python verify.py --weights       # 追加权重文件哈希比对

退出码 0 表示全部通过。
"""
import argparse
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))

EXPECTED_DIRS = [
    "src",
    "src/backend",
    "src/backend/api",
    "src/backend/core",
    "src/backend/agents",
    "src/backend/memory",
    "src/backend/tools",
    "src/backend/training",
    "src/frontend",
    "weights",
    "scripts",
]

EXPECTED_FILES = [
    "README.md",
    "QUICKSTART.md",
    "REPRODUCE.md",
    "WEIGHTS.md",
    "requirements.txt",
    "CHECKSUMS.sha256",
    "src/desktop_gui.py",
    "src/start.py",
    "weights/wgh_lora_20261022.gguf",
]

WEIGHT_HASHES = {
    "weights/wgh_lora_20261022.gguf":
        "709c9355dfefe0906731a50e7e94cdd959856f3288720ada0c8990d41156aaed",
}

# 开源包明确不含的模块特征（命中即报错）
FORBIDDEN_PATTERNS = ("rsi_autoloop", "rsi_llm_brain", "rsi_param_nodes", "rsi_guard",
                      "rsi_master_switch", "rsi_metrics", "rsi_self_mirror",
                      "rsi_switch_hub", "rsi_antiwater", "gui_rsi_vis_mixin")

fails = []
warns = []


def ok(msg):
    print("  [PASS] " + msg)


def bad(msg):
    fails.append(msg)
    print("  [FAIL] " + msg)


def warn(msg):
    warns.append(msg)
    print("  [WARN] " + msg)


def section(title):
    print("\n== " + title + " ==")


def check_structure():
    section("目录结构")
    for d in EXPECTED_DIRS:
        p = os.path.join(ROOT, d.replace("/", os.sep))
        (ok if os.path.isdir(p) else bad)("目录 " + d)
    section("关键文件")
    for f in EXPECTED_FILES:
        p = os.path.join(ROOT, f.replace("/", os.sep))
        if os.path.isfile(p):
            ok("%s (%.1f KB)" % (f, os.path.getsize(p) / 1024))
        else:
            bad("缺失文件 " + f)


def iter_py():
    base = os.path.join(ROOT, "src")
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for fn in filenames:
            if fn.endswith(".py"):
                yield os.path.join(dirpath, fn)


def check_syntax():
    section("Python 语法")
    n_ok = n_fail = 0
    for fp in iter_py():
        rel = os.path.relpath(fp, ROOT)
        try:
            with open(fp, "r", encoding="utf-8") as f:
                compile(f.read(), rel, "exec")
            n_ok += 1
        except SyntaxError as e:
            n_fail += 1
            bad("%s 语法错误: %s (行 %s)" % (rel, e.msg, e.lineno))
        except Exception as e:
            n_fail += 1
            bad("%s 读取失败: %s" % (rel, e))
    if n_fail == 0:
        ok("%d 个 Python 文件全部通过" % n_ok)


def check_forbidden():
    section("开源边界（不含 RSI 模块）")
    hits = []
    for fp in iter_py():
        name = os.path.basename(fp).lower()
        for pat in FORBIDDEN_PATTERNS:
            if pat in name:
                hits.append(os.path.relpath(fp, ROOT))
    if hits:
        for h in hits:
            bad("发现不应存在的模块: " + h)
    else:
        ok("未发现 RSI 相关模块")


def sha256(path, chunk=8 * 1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def check_weights():
    section("权重文件")
    for rel, expect in WEIGHT_HASHES.items():
        p = os.path.join(ROOT, rel.replace("/", os.sep))
        if not os.path.isfile(p):
            bad("权重缺失: " + rel)
            continue
        size_mb = os.path.getsize(p) / 1048576
        actual = sha256(p)
        if actual == expect:
            ok("%s (%.1f MB) 哈希一致" % (rel, size_mb))
        else:
            bad("%s 哈希不符\n         期望 %s\n         实际 %s" % (rel, expect, actual))


def check_checksums():
    section("逐文件校验和")
    man = os.path.join(ROOT, "CHECKSUMS.sha256")
    if not os.path.isfile(man):
        bad("CHECKSUMS.sha256 不存在，先运行 scripts/make_checksums.py 生成")
        return
    total = matched = 0
    with open(man, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2:
                continue
            expect, rel = parts
            total += 1
            p = os.path.join(ROOT, rel.replace("/", os.sep))
            if not os.path.isfile(p):
                bad("文件缺失: " + rel)
                continue
            if sha256(p) == expect:
                matched += 1
            else:
                bad("哈希不符: " + rel)
    if total and matched == total:
        ok("%d 个文件校验和全部一致" % total)
    elif total:
        warn("%d/%d 一致" % (matched, total))


def main():
    ap = argparse.ArgumentParser(description="IRE-AGI V8 Core 完整性自检")
    ap.add_argument("--checksums", action="store_true", help="逐文件比对 sha256")
    ap.add_argument("--weights", action="store_true", help="只比对权重哈希")
    args = ap.parse_args()

    print("IRE-AGI V8 Core 完整性自检")
    print("目录: " + ROOT)

    if args.weights:
        check_weights()
    else:
        check_structure()
        check_syntax()
        check_forbidden()
        check_weights()
        if args.checksums:
            check_checksums()

    print("\n" + "-" * 52)
    if fails:
        print("失败 %d 项，警告 %d 项" % (len(fails), len(warns)))
        print("RESULT: FAILED")
        return 1
    print("失败 0 项，警告 %d 项" % len(warns))
    print("RESULT: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
