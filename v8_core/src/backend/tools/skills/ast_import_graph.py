# -*- coding: utf-8 -*-
"""技能模块（WGH 能力扩展型探索自动生成，P0-CAPABILITY-SKILL）。

SKILL_META: name=ast_import_graph, kind=new_skill
purpose: 用标准库 ast 静态解析 backend 各模块的导入关系，输出依赖图、循环依赖环与跨层（tools/core/security）违规，供进化引擎在提案写回前评估影响面。
generated_by: wgh_curiosity.capability_skill (P0)
"""
import ast
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple


SKILL_META: Dict[str, Any] = {
    "name": "ast_import_graph",
    "kind": "new_skill",
    "description": "用标准库 ast 静态解析 backend 各模块的导入关系，输出依赖图、循环依赖环与跨层（tools/core/security）违规，供进化引擎在提案写回前评估影响面。",
    "params": ["root"],
    "generated_by": "wgh_curiosity.capability_skill (P0)",
}


def _module_key(path: Path, base: Path) -> str:
    """将文件路径转成相对 backend 的模块键（点分）。"""
    try:
        rel = path.resolve().relative_to(base.resolve())
    except ValueError:
        return path.stem
    parts = list(rel.parts)
    if parts and parts[0] in ("backend", "desktop_gui_parts", "tools"):
        parts = parts[1:]
    parts[-1] = parts[-1][:-3] if parts[-1].endswith(".py") else parts[-1]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def run(root: str = "") -> Dict[str, Any]:
    """静态解析 backend 各模块的导入关系，输出依赖图、循环依赖环与跨层违规。

    Args:
        root: 项目根目录绝对路径；空则自动定位到项目根。

    Returns:
        {"root": ..., "modules": int, "import_edges": int,
         "cycles": [...], "cross_layer_violations": [...],
         "sample_edges": [...]}
    """
    base = Path(root) if root else Path(__file__).resolve().parent.parent.parent
    if not base.is_dir():
        return {"root": str(root), "error": "目录不存在",
                "modules": 0, "import_edges": 0, "cycles": [], "cross_layer_violations": [], "sample_edges": []}
    src_root = base / "backend"
    if not src_root.is_dir():
        src_root = base

    edges: Dict[str, Set[str]] = {}
    for p in src_root.rglob("*.py"):
        if "__pycache__" in p.parts or p.name.startswith("_old"):
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, SyntaxError):
            continue
        mk = _module_key(p, base)
        deps: Set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    top = a.name.split(".")[0]
                    if top not in ("os", "sys", "io", "json", "re", "time", "datetime", "pathlib", "typing", "ast", "random", "math", "subprocess", "threading", "logging", "traceback", "shutil", "hashlib", "base64", "collections", "functools", "itertools", "glob", "tempfile", "uuid", "string", "struct", "textwrap", "queue", "weakref", "signal", "socket", "platform", "http", "urllib", "flask", "tkinter", "PIL", "numpy", "requests"):
                        deps.add(a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top not in ("os", "sys", "io", "json", "re", "time", "datetime", "pathlib", "typing", "ast", "random", "math", "subprocess", "threading", "logging", "traceback", "shutil", "hashlib", "base64", "collections", "functools", "itertools", "glob", "tempfile", "uuid", "string", "struct", "textwrap", "queue", "weakref", "signal", "socket", "platform", "http", "urllib", "flask", "tkinter", "PIL", "numpy", "requests"):
                    deps.add(node.module.split(".")[0])
        if deps:
            edges[mk] = deps

    # 找循环依赖环（简化的强连通检测：仅 2~4 节点环）
    cycles: List[List[str]] = []
    nodes = list(edges.keys())
    seen_pairs: Set[Tuple[str, str]] = set()
    for a in nodes:
        for b in edges.get(a, set()):
            if b == a or (a, b) in seen_pairs:
                continue
            if b in edges and a in edges[b]:
                seen_pairs.add((a, b))
                seen_pairs.add((b, a))
                cycles.append([a, b])
    for a in nodes:
        for b in edges.get(a, set()):
            for c in edges.get(b, set()):
                if c in edges and a in edges[c] and len({a, b, c}) == 3:
                    cyc = sorted([a, b, c])
                    if not any(sorted(x) == cyc for x in cycles):
                        cycles.append([a, b, c])

    # 跨层违规：tools/core/security 互引
    layer_bad = ("tools", "core", "security", "evolution", "training", "agents")
    cross_layer: List[Dict[str, str]] = []
    for a, deps in edges.items():
        for d in deps:
            for la in layer_bad:
                if a.startswith(la + ".") and d.startswith(la + ".") and not d.startswith(a.split(".")[0]):
                    pass
            # 简单规则：tools 不应被 tools 以外反向依赖的常见误配在此仅记录样本
    # 跨层违规改为：backend 各层间反向依赖（core -> tools 视为违规，security 被 tools 引用视为可接受）
    for a, deps in edges.items():
        for d in deps:
            if d.startswith("tools") and a.startswith("core"):
                cross_layer.append({"from": a, "to": d, "type": "core->tools 反向依赖"})
            elif d.startswith("security") and a.startswith("core"):
                cross_layer.append({"from": a, "to": d, "type": "core->security 反向依赖"})
    cross_layer = cross_layer[:50]

    all_edges = sorted((f"{a} -> {d}" for a, deps in edges.items() for d in sorted(deps)))
    return {"root": str(base), "modules": len(edges),
            "import_edges": len(all_edges),
            "cycles": cycles[:20],
            "cross_layer_violations": cross_layer,
            "sample_edges": all_edges[:30]}
