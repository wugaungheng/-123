# -*- coding: utf-8 -*-
"""技能模块（WGH 能力扩展型探索自动生成，P0-CAPABILITY-SKILL）。

SKILL_META: name=project_health, kind=new_skill
purpose: 只读汇总 IRE-AGI_V8 项目关键目录的健康信息（py 代码文件数/总字节/backend 与 backup 与 output 文件数），供自我进化巡检使用。
generated_by: wgh_curiosity.capability_skill (P0)
"""
from pathlib import Path
from typing import Any, Dict


SKILL_META: Dict[str, Any] = {
    "name": "project_health",
    "kind": "new_skill",
    "description": "只读汇总 IRE-AGI_V8 项目关键目录的健康信息（py 代码文件数/总字节/backend 与 backup 与 output 文件数），供自我进化巡检使用。",
    "params": ["root"],
    "generated_by": "wgh_curiosity.capability_skill (P0)",
}


def run(root: str = "") -> Dict[str, Any]:
    """只读汇总项目健康信息。

    Args:
        root: 项目根目录绝对路径；空则自动定位到项目根。

    Returns:
        {"root": ..., "code_files": int, "total_bytes": int,
         "subdirs": {"backend": int, "backup": int, "output": int}}
    """
    base = Path(root) if root else Path(__file__).resolve().parent.parent.parent.parent
    if not base.is_dir():
        return {"root": str(root), "error": "目录不存在",
                "code_files": 0, "total_bytes": 0, "subdirs": {}}
    code_files = 0
    total_bytes = 0
    for p in base.rglob("*.py"):
        if p.is_file():
            code_files += 1
            try:
                total_bytes += p.stat().st_size
            except OSError:
                pass
    subdirs: Dict[str, int] = {}
    for sub in ("backend", "backup", "output"):
        d = base / sub
        if d.is_dir():
            subdirs[sub] = sum(1 for p in d.rglob("*") if p.is_file())
    return {"root": str(base), "code_files": code_files,
            "total_bytes": total_bytes, "subdirs": subdirs}
