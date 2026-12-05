# -*- coding: utf-8 -*-
"""目录占用统计工具（WGH 能力扩展型探索自动生成，P0-CAPABILITY）。

purpose: 统计指定目录的文件数与总占用大小（只读），供容量分析与巡检使用。
generated_by: wgh_curiosity.capability (P0)
"""
from pathlib import Path
from typing import Dict, List
__all__ = ["dir_size_report"]


def dir_size_report(root: str, top_n: int = 10) -> Dict[str, object]:
    """只读统计指定目录：文件数、总字节、占用 Top N 子目录。

    Args:
        root: 目录绝对路径。
        top_n: 返回占用最大的子目录数量。

    Returns:
        {"root": ..., "file_count": int, "total_bytes": int,
         "top_dirs": [{"dir": str, "files": int, "bytes": int}, ...]}
    """
    base = Path(root)
    if not base.is_dir():
        return {"root": str(root), "file_count": 0, "total_bytes": 0,
                "top_dirs": []}
    file_count = 0
    total_bytes = 0
    dir_stats: Dict[str, List[int]] = {}
    for p in base.rglob("*"):
        if p.is_file():
            file_count += 1
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            total_bytes += size
            parent = str(p.parent)
            d = dir_stats.setdefault(parent, [0, 0])
            d[0] += 1
            d[1] += size
    top = sorted(dir_stats.items(), key=lambda kv: kv[1][1],
                 reverse=True)[:max(1, int(top_n or 1))]
    return {
        "root": str(root),
        "file_count": file_count,
        "total_bytes": total_bytes,
        "top_dirs": [{"dir": k, "files": v[0], "bytes": v[1]} for k, v in top],
    }
