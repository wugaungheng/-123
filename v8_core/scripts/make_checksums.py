#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 CHECKSUMS.sha256。

用法:
    python scripts/make_checksums.py

扫描范围：本目录下除 __pycache__、.git、models、third_party 之外的全部文件。
封面文件（README 等）与源码、权重都会纳入。
"""
import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_DIRS = {"__pycache__", ".git", ".idea", "models", "third_party", ".venv", "venv"}
SKIP_FILES = {"CHECKSUMS.sha256"}
SKIP_EXT = {".pyc", ".pyo", ".log", ".tmp"}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    entries = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            if fn in SKIP_FILES:
                continue
            if os.path.splitext(fn)[1].lower() in SKIP_EXT:
                continue
            fp = os.path.join(dirpath, fn)
            rel = os.path.relpath(fp, ROOT).replace(os.sep, "/")
            entries.append((sha256(fp), rel))

    out = os.path.join(ROOT, "CHECKSUMS.sha256")
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        for h, rel in entries:
            f.write("%s  %s\n" % (h, rel))

    total_size = sum(os.path.getsize(os.path.join(ROOT, r.replace("/", os.sep)))
                     for _, r in entries)
    print("已写入 %s" % out)
    print("文件数 %d，合计 %.2f MB" % (len(entries), total_size / 1048576))
    return 0


if __name__ == "__main__":
    sys.exit(main())
