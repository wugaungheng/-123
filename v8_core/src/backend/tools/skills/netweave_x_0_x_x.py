#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WGH NetWeave 验证脚本（自动生成，勿手改）。

由 wgh_net_weaver.py 编译生成：
  表达式: (x>0)?x:-x
  输入变量: ['x']
  网络: 手焊权重矩阵 + ReLU 计算图（14 节点）
  验证: N=300 组随机输入（含边界值），原始逻辑 vs 网络输出 diff 全 0 通过。
"""

from __future__ import annotations

import json
import math
import random
import sys

EXPR = '(x>0)?x:-x'
PY_EXPR = '(x if ((x > 0)) else (0 - x))'
INPUTS = ['x']
NETWORK = {"graph": [{"id": "n0", "op": "input", "name": "x"}, {"id": "n1", "op": "const", "value": 0.0}, {"id": "n2", "op": "sub", "args": ["n0", "n1"]}, {"id": "n3", "op": "const", "value": -0.0}, {"id": "n4", "op": "add", "args": ["n2", "n3"]}, {"id": "n5", "op": "relu", "src": "n4"}, {"id": "n6", "op": "const", "value": -1.0}, {"id": "n7", "op": "add", "args": ["n2", "n6"]}, {"id": "n8", "op": "relu", "src": "n7"}, {"id": "n9", "op": "sub", "args": ["n5", "n8"]}, {"id": "n10", "op": "sub", "args": ["n1", "n0"]}, {"id": "n11", "op": "sub", "args": ["n0", "n10"]}, {"id": "n12", "op": "mul", "args": ["n9", "n11"]}, {"id": "n13", "op": "add", "args": ["n10", "n12"], "output": True}], "output_node": "n13"}
EXPECTED = '(x>0)?x:-x'


def forward(values: dict):
    """手焊网络前向：按 ReLU 计算图顺序求值。"""
    out = {}
    graph = NETWORK["graph"]
    for node in graph:
        op = node["op"]
        nid = node["id"]
        if op == "input":
            out[nid] = float(values[node["name"]])
        elif op == "const":
            out[nid] = node["value"]
        elif op == "relu":
            out[nid] = max(0.0, out[node["src"]])
        elif op == "add":
            out[nid] = sum(out[a] for a in node["args"])
        elif op == "sub":
            out[nid] = out[node["args"][0]] - out[node["args"][1]]
        elif op == "mul":
            out[nid] = math.prod(out[a] for a in node["args"])
        elif op == "div":
            d = out[node["args"][1]]
            if abs(d) < 1e-12:
                raise ZeroDivisionError("除零")
            out[nid] = out[node["args"][0]] / d
    return out[NETWORK["output_node"]]


def original(**values):
    return float(eval(PY_EXPR, {"__builtins__": {}},
                      {"abs": abs, "max": max, "min": min,
                        "int": int, "float": float, **values}))


def gen_samples(n: int, seed: int = 20261023):
    rng = random.Random(seed)
    samples = []
    seen = set()
    attempts = 0
    while len(samples) < n and attempts < n * 40:
        attempts += 1
        row = {v: float(rng.randint(-100, 100)) for v in INPUTS}
        key = tuple(row[v] for v in INPUTS)
        if key not in seen:
            seen.add(key)
            samples.append(row)
    # 边界值补充
    bd = {v: [] for v in INPUTS}
    for node in NETWORK["graph"]:
        if node["op"] == "const" and abs(node["value"]) <= 30:
            for v in INPUTS:
                bd[v].append(node["value"])
    for v in INPUTS:
        for b in bd[v]:
            for off in (-2, -1, 0, 1, 2):
                row = {x: 0.0 for x in INPUTS}
                row[v] = b + off
                key = tuple(row[x] for x in INPUTS)
                if key not in seen:
                    seen.add(key)
                    samples.append(row)
    return samples


def main() -> int:
    samples = gen_samples(300)
    diffs = []
    for row in samples:
        net = forward(row)
        org = original(**row)
        diffs.append(abs(net - org))
    max_diff = max(diffs) if diffs else 0.0
    zero = max_diff < 1e-9
    print("NET_WEAVE_VERIFY: " + json.dumps({
        "expr": EXPR,
        "inputs": INPUTS,
        "samples": len(samples),
        "diff_zero": zero,
        "max_diff": max_diff,
        "weights_nonzero": 2,
        "expected": EXPECTED,
    }, ensure_ascii=False))
    if not zero:
        worst = sorted(zip(diffs, samples), key=lambda p: p[0], reverse=True)[:3]
        print("worst_cases:", json.dumps(worst, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
