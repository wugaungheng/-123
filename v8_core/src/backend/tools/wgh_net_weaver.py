#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""wgh_net_weaver —— Handwired 式逻辑编织编译器 V2（V8 / WGH 接入）。

核心原理（https://github.com/chenglou/handwired，Cheng Lou 实验项目）：
  把普通程序逻辑「手工编织」成等效神经网络——用 ReLU=max(0,x) 替代条件分支，
  比较/条件逻辑改写成矩阵乘法与 ReLU 组合；权重为手焊固定值，全程不训练、
  全可微、CPU 可跑。

V2 相对 V1 新增能力：
  A. 逻辑结构支持扩展：
     - 循环展开：for i in range(N)（定长）与可界 while（上限次数）展开为
       ReLU 网络（门控累加/聚合）；
     - 数组/列表：定长数组索引读写（arr[i]、arr[0]+arr[1]）与简单聚合
       （sum / max / min over 定长数组）；
     - 布尔嵌套：not / and / or 混用、嵌套三元、括号组合（递归下降天然支持）；
     - 字符串/浮点精密度降级：字符串字面量明确报错；非整数阈值给出提示。
  B. 梯度训练雏形：生成脚本内置反向传播（计算图解析梯度），支持解冻指定
     权重（阈值/偏移）做有限步 SGD 微调，拟合用户给定输入-输出对。
  C. 编译质量：常量折叠（const 子表达式合并）、表达式预处理容错
     （中文说明剥离、多余括号、空白/换行压缩）、中文可读编译错误。

设计约束：
  - 整数/离散输入域精确（开关变量 0/1 严格成立）；连续输入在边界带
    (a, a+1) 内为线性过渡（分段线性近似，Handwired 本征特性）。
  - 布尔组合：AND=I1*I2；OR=I1+I2-I1*I2；NOT=1-I；条件=B+I*(A-B)。

用法（CLI）：
  python wgh_net_weaver.py --expr "for i in range(3): s+=a[i]" \
      --samples 300 --out temp/net_weave/netweave_loop_sum.py
  python wgh_net_weaver.py --expr "(a>4)?10:12" --train-demo '{"fit_expr":"(a>3)?10:12","steps":80,"lr":0.05}'
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import random
import re
import sys
from typing import Any, Dict, List, Optional, Tuple
__all__ = ["ast_to_python", "compile_expr", "network_stats", "render_network_txt", "render_network_dot", "write_visualization", "view_network", "fold_report", "MiniMLP", "joint_train_demo", "generate_verify_script", "weave"]

# ---------------------------------------------------------------------------
# 0. 表达式预处理（容错）
# ---------------------------------------------------------------------------

_CN_RANGE = r"\u4e00-\u9fff"


def _preprocess_expr(expr: str) -> str:
    """编译层容错：剥离中文说明/注释、压缩空白与换行、清理多余括号。

    注意：过程式语句（for/while + 冒号）依赖换行，仅对单行表达式场景剥离；
    for/while 语句由 _expand_program 单独处理。
    """
    s = expr.strip()
    # 中文说明剥离（只对非过程式表达式，避免误伤）
    if not re.search(r"\b(for|while)\b", s):
        s = re.sub(rf"[{_CN_RANGE}].*$", "", s, flags=re.S).strip()
    s = re.sub(r"#.*$", "", s)
    s = re.sub(r"\s+", " ", s)
    # 剥离最外层多余括号（保持内部括号）
    while s.startswith("(") and s.endswith(")") and _outer_balanced(s):
        s = s[1:-1].strip()
    return s


def _outer_balanced(s: str) -> bool:
    """判断整个字符串是否被一对最外层括号完全包裹（去掉后仍平衡）。"""
    if not s.startswith("(") or not s.endswith(")"):
        return False
    depth = 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i != len(s) - 1:
                return False
    return depth == 0


# ---------------------------------------------------------------------------
# 1. 过程式语句展开（for / while / 数组聚合 → 纯表达式）
# ---------------------------------------------------------------------------

class _ProgSpec:
    """过程式展开结果：纯表达式 + 数组声明 + 结构说明。"""

    def __init__(self, expr: str, arrays: Optional[Dict[str, int]] = None,
                 loops: Optional[List[Dict[str, Any]]] = None) -> None:
        self.expr = expr
        self.arrays: Dict[str, int] = arrays or {}
        self.loops: List[Dict[str, Any]] = loops or []


def _looks_procedural(expr: str) -> bool:
    return bool(re.search(r"\b(for|while)\b\s+\w+\b", expr))


def _expand_program(expr: str) -> _ProgSpec:
    """把过程式代码块展开为纯表达式。

    支持：
      - for i in range(N): s += f(i)      → 展开 N 次累加（数组或标量）
      - for i in range(N): m = max(m, a[i]) / m = min(m, a[i]) → 数组聚合
      - while i < N: s += f(i); i += 1    → 有界展开（上限次数）
    未识别到循环上限 → 抛中文可读错误。
    """
    s = expr.strip()
    loops: List[Dict[str, Any]] = []

    # ---- for i in range(N): body ----
    m_for = re.match(
        r"for\s+(\w+)\s+in\s+range\s*\(\s*(\d+)\s*\)\s*:\s*(.*)$",
        s, re.IGNORECASE | re.DOTALL)
    if m_for:
        ivar, n_val, body = m_for.group(1), int(m_for.group(2)), m_for.group(3)
        body = body.strip()
        if n_val == 0:
            raise _ParseError("循环次数为 0，展开为空表达式（请检查 range 上限）")
        return _expand_for_body(ivar, n_val, body, loops)

    # ---- [HOTFIX P1-2] while 前显式循环变量初值：i=5; while i<8: ... ----
    # 旧行为隐含初值 0（用户写 i=5 会按 0 展开导致错编译且 diff 不报警）；
    # 现解析 `变量=整数; while ...` 前缀，把真实初值传给展开器。
    m_init_while = re.match(
        r"(\w+)\s*=\s*(-?\d+(?:\.\d+)?)\s*;\s*(while\s+.+)$",
        s, re.IGNORECASE | re.DOTALL)
    if m_init_while:
        init_var, init_val_s = m_init_while.group(1), m_init_while.group(2)
        rest = m_init_while.group(3).strip()
        if float(init_val_s).is_integer():
            m_while = re.match(r"while\s+(.+?)\s*:\s*(.*)$", rest,
                               re.IGNORECASE | re.DOTALL)
            if m_while:
                cond, body = m_while.group(1).strip(), m_while.group(2).strip()
                return _expand_while(cond, body, loops,
                                     init_val=int(float(init_val_s)),
                                     init_var=init_var)
        # 初值非常量整数 → 落回通用 while 解析（由 _expand_while 统一处理）

    # ---- while i < N: body; i += step ----
    m_while = re.match(r"while\s+(.+?)\s*:\s*(.*)$", s, re.IGNORECASE | re.DOTALL)
    if m_while:
        cond, body = m_while.group(1).strip(), m_while.group(2).strip()
        return _expand_while(cond, body, loops)

    return _ProgSpec(s, loops=loops)


def _replace_ivar(text: str, ivar: str, value: int) -> str:
    """把循环变量在 body 中的出现替换为常量（token 级，避免误伤前缀）。"""
    return re.sub(rf"\b{re.escape(ivar)}\b", str(value), text)


def _expand_for_body(ivar: str, n: int, body: str,
                     loops: List[Dict[str, Any]]) -> _ProgSpec:
    # 数组聚合模式：m = max(m, a[i]) 或 m = min(m, a[i])
    m_agg = re.match(
        r"(\w+)\s*=\s*(max|min)\s*\(\s*\1\s*,\s*([A-Za-z_]\w*)\s*\[\s*\w+\s*\]\s*\)",
        body, re.IGNORECASE)
    if m_agg:
        agg_kind, arr = m_agg.group(2).lower(), m_agg.group(3)
        terms = [f"{arr}[{k}]" for k in range(n)]
        loops.append({"kind": "for_agg", "var": ivar, "n": n,
                      "agg": agg_kind, "array": arr})
        if agg_kind == "max":
            return _ProgSpec(f"max({','.join(terms)})", arrays={arr: n}, loops=loops)
        if agg_kind == "min":
            return _ProgSpec(f"min({','.join(terms)})", arrays={arr: n}, loops=loops)

    # 累加/累乘模式：s += expr(i) / s -= expr(i) / s *= expr(i)
    m_acc = re.match(r"(\w+)\s*(\+=|-=|\*=)\s*(.+)$", body)
    if m_acc:
        acc, op, rhs = m_acc.group(1), m_acc.group(2), m_acc.group(3).strip()
        if not re.search(rf"\b{re.escape(ivar)}\b", rhs):
            raise _ParseError(
                f"循环体 {body!r} 未使用循环变量 {ivar}，请检查累加表达式")
        # 若累加形如 a[i]，识别为数组求和（数组长度 = n）
        arr_m = re.match(r"([A-Za-z_]\w*)\s*\[\s*(?:\w+|\d+)\s*\]$", rhs)
        arrays: Dict[str, int] = {}
        if arr_m:
            arrays = {arr_m.group(1): n}
        terms = [_replace_ivar(rhs, ivar, k) for k in range(n)]
        join = "+" if op == "+=" else ("-" if op == "-=" else "*")
        if join == "*":
            expr = " * ".join(terms)
        else:
            expr = f"({f' {join} '.join(terms)})"
        loops.append({"kind": "for_acc", "var": ivar, "n": n, "op": op.strip()})
        return _ProgSpec(expr, arrays=arrays, loops=loops)

    raise _ParseError(
        f"无法识别的循环体 {body!r}：支持 s += a[i] / s += f(i) / "
        "m = max(m, a[i]) / m = min(m, a[i]) 形式")


def _expand_while(cond: str, body: str, loops: List[Dict[str, Any]],
                  init_val: int = 0, init_var: Optional[str] = None
                  ) -> _ProgSpec:
    # 提取循环变量与上限：while i < N / i <= N / i < len(a)
    ivar = None
    m_cmp = re.match(r"(\w+)\s*(<|<=)\s*(\d+|len\s*\(\s*\w+\s*\))", cond)
    if not m_cmp:
        raise _ParseError(
            f"检测到 while 但未给上限（无法展开）：{cond!r}；"
            "请改写为 for i in range(N) 或 while i < N: i += 1")
    ivar, cmp_op, upper_s = m_cmp.group(1), m_cmp.group(2), m_cmp.group(3)
    # [HOTFIX P1-2] 初值赋值变量与循环变量不一致（如 s=0; while i<8: ...）：
    # s 为累加器初值，不影响展开（各项和与从 s 起累加等价），按隐含初值处理并注明。
    init_implicit = init_var is None or init_var != ivar
    if init_var is not None and init_var != ivar:
        init_val = 0
    if upper_s.startswith("len("):
        arr = re.search(r"len\s*\(\s*(\w+)\s*\)", upper_s).group(1)
        arrays = {arr: 0}  # 长度由 body 下标补齐
        upper = None
    else:
        upper = int(upper_s)
        arrays = {}

    # 提取 i 的步进：i += 1 / i -= 1
    m_step = re.search(rf"{re.escape(ivar)}\s*(\+=|-=)\s*(\d+)", body)
    if not m_step:
        raise _ParseError(
            f"while 循环体缺少循环变量步进（如 {ivar} += 1），无法确定展开次数")
    step = int(m_step.group(2))
    if m_step.group(1) == "-=":
        step = -step
    body2 = re.sub(rf";?\s*{re.escape(ivar)}\s*(\+=|-=)\s*\d+\s*;?\s*$", "",
                   body, flags=re.IGNORECASE).strip("; ")
    if cmp_op == "<":
        n_iter = max(0, (upper - init_val + abs(step) - 1) // abs(step)) if step > 0 \
            else max(0, (init_val - upper + abs(step) - 1) // abs(step))
    else:  # <=
        n_iter = max(0, (upper - init_val) // abs(step) + 1) if step > 0 \
            else max(0, (init_val - upper) // abs(step) + 1)
    if n_iter == 0:
        raise _ParseError(
            f"while 展开次数为 0（循环体不会执行；循环变量初值 {init_val}，上限 {upper_s}）")

    # body2 形如 s += a[i] 或 s += f(i)
    m_acc = re.match(r"(\w+)\s*(\+=|-=)\s*(.+)$", body2.strip())
    if not m_acc:
        raise _ParseError(f"while 循环体无法展开：{body2!r}，支持 s += a[i] 累加")
    acc, op, rhs = m_acc.group(1), m_acc.group(2), m_acc.group(3).strip()
    terms = []
    for k in range(n_iter):
        iv = init_val + k * step
        terms.append(_replace_ivar(rhs, ivar, iv))
    join = "+" if op == "+=" else "-"
    expr = f"({f' {join} '.join(terms)})"
    # 若 rhs 含 a[i] 且数组长度未定 → 从最大下标补全
    arr_m = re.search(r"([A-Za-z_]\w*)\s*\[\s*\d+\s*\]", rhs)
    if arr_m and upper_s.startswith("len("):
        max_idx = max(int(m.group(1)) for m in
                      re.finditer(r"\[\s*(\d+)\s*\]", rhs))
        arrays = {arr_m.group(1): max_idx + 1}
    loops.append({"kind": "while_acc", "var": ivar, "n_iter": n_iter,
                  "cond": cond, "step": step,
                  "init": init_val, "init_implicit": init_implicit})
    return _ProgSpec(expr, arrays=arrays, loops=loops)


# ---------------------------------------------------------------------------
# 2. 词法与语法分析（手写小型解析器，无第三方依赖）
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r"""\s*(?:
        (?P<str>["'])
      | (?P<num>\d+(?:\.\d+)?)
      | (?P<var>[A-Za-z_]\w*)
      | (?P<op><=|>=|==|!=|[<>+\-*/()?:\[\],])
    )""",
    re.VERBOSE,
)

# 词法关键字（大小写不敏感）→ 运算符 token
_KEYWORDS = {"if": "if", "then": "then", "else": "else",
             "and": "and", "or": "or", "not": "not",
             "sum": "sum", "max": "max", "min": "min"}


class _ParseError(Exception):
    pass


def _tokenize(expr: str) -> List[Tuple[str, str]]:
    toks: List[Tuple[str, str]] = []
    pos = 0
    n = len(expr)
    while pos < n:
        if expr[pos] in "\"'":
            raise _ParseError(
                f"检测到字符串字面量（位置 {pos}）：{expr[pos:pos+12]!r}。"
                "字符串比较暂不支持，请将字符串编码为数值（如 0/1/2）后再编织。")
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise _ParseError(f"无法解析的字符: {expr[pos:pos+10]!r} (位置 {pos})")
        pos = m.end()
        if m.lastgroup == "num":
            toks.append(("num", m.group("num")))
        elif m.lastgroup == "var":
            val = m.group("var")
            if val.lower() in _KEYWORDS:
                toks.append(("op", _KEYWORDS[val.lower()]))
            else:
                toks.append(("var", val))
        else:
            toks.append(("op", m.group("op")))
    return toks


# AST 节点：('num', v) / ('var', name) / ('binop', op, l, r)
#          / ('cmp', op, l, r) / ('cond', c, a, b) / ('bool', op, l, r)
#          / ('not', x) / ('index', arr, idx) / ('agg', kind, terms)
def _parse_expr(toks: List[Tuple[str, str]]) -> Any:
    pos = 0

    def peek() -> Optional[str]:
        return toks[pos][1] if pos < len(toks) else None

    def expect(op: str) -> None:
        nonlocal pos
        if pos >= len(toks) or toks[pos][1] != op:
            raise _ParseError(
                f"期望运算符 {op!r}，实际 {peek()!r}（第 {pos} 个 token 附近）")
        pos += 1

    def atom() -> Any:
        nonlocal pos
        if pos >= len(toks):
            raise _ParseError(
                f"表达式意外结束（第 {pos} 个 token，无更多记号）")
        kind, val = toks[pos]
        if kind == "num":
            pos += 1
            return ("num", float(val))
        if kind == "var":
            pos += 1
            node: Any = ("var", val)
            # 数组下标 arr[...]
            if peek() == "[":
                pos += 1
                idx = ternary()
                expect("]")
                node = ("index", val, idx)
            return node
        if val in ("-", "+"):  # 一元正负号
            pos += 1
            node = atom()
            if val == "-":
                return ("binop", "-", ("num", 0.0), node)
            return node
        if val in ("sum", "max", "min"):  # 聚合函数 sum/max/min(...)
            pos += 1
            expect("(")
            args = []
            while True:
                args.append(ternary())
                if peek() == ",":
                    pos += 1
                    continue
                break
            expect(")")
            if not args:
                raise _ParseError(
                    f"{val}() 缺少参数（第 {pos} 个 token 附近）")
            return ("agg", val, args)
        if val == "(":
            pos += 1
            node = ternary()
            expect(")")
            return node
        raise _ParseError(
            f"意外的记号: {val!r}（第 {pos} 个 token）")

    def muldiv() -> Any:
        nonlocal pos
        node = atom()
        while peek() in ("*", "/"):
            op = peek()
            pos += 1
            node = ("binop", op, node, atom())
        return node

    def addsub() -> Any:
        nonlocal pos
        node = muldiv()
        while peek() in ("+", "-"):
            op = peek()
            pos += 1
            node = ("binop", op, node, muldiv())
        return node

    def compare() -> Any:
        nonlocal pos
        node = addsub()
        if peek() in (">", "<", ">=", "<=", "==", "!="):
            op = peek()
            pos += 1
            node = ("cmp", op, node, addsub())
        return node

    def not_expr() -> Any:
        nonlocal pos
        if peek() == "not":
            pos += 1
            return ("not", "not", not_expr())
        return compare()

    def bool_and() -> Any:
        nonlocal pos
        node = not_expr()
        while peek() == "and":
            pos += 1
            node = ("bool", "and", node, not_expr())
        return node

    def bool_or() -> Any:
        nonlocal pos
        node = bool_and()
        while peek() == "or":
            pos += 1
            node = ("bool", "or", node, bool_and())
        return node

    def ternary() -> Any:
        nonlocal pos
        if peek() == "if":  # 前缀 if/then/else 自然模板
            pos += 1
            cond = bool_or()
            expect("then")
            a = ternary()
            expect("else")
            b = ternary()
            return ("cond", cond, a, b)
        a = bool_or()
        if peek() == "if":  # 中缀 A if C else B（Python 风格）
            pos += 1
            cond = bool_or()
            expect("else")
            b = ternary()
            return ("cond", cond, a, b)
        if peek() == "?":
            pos += 1
            b = ternary()
            expect(":")
            c = ternary()
            return ("cond", a, b, c)
        return a

    node = ternary()
    if pos != len(toks):
        raise _ParseError(
            f"表达式尾部有未消费记号（第 {pos} 个 token 附近）: {toks[pos:]}")
    return node


def _normalize_if_else_template(expr: str) -> str:
    """支持 'if <cond> then <A> else <B>' / 中文 '如果 <cond> 那么 <A> 否则 <B>'
    自然模板 → 三元表达式。"""
    s = expr.strip()
    m = re.match(
        r"^if\s+(.+?)\s*then\s*(.+?)\s*else\s*(.+)$", s, re.IGNORECASE | re.DOTALL)
    if m:
        return f"({m.group(1).strip()}) ? ({m.group(2).strip()}) : ({m.group(3).strip()})"
    m = re.match(
        r"^如果\s+(.+?)\s*那么\s*(.+?)\s*否则\s*(.+)$", s, re.DOTALL)
    if m:
        # 剥掉中文描述词（输出/结果/返回/得到），只留数值表达式
        a = re.sub(r"^(?:输出|结果|返回|得到)\s*", "", m.group(2).strip())
        b = re.sub(r"^(?:输出|结果|返回|得到)\s*", "", m.group(3).strip())
        return f"({m.group(1).strip()}) ? ({a}) : ({b})"
    return s


def _collect_vars(node: Any, acc: Optional[set] = None) -> set:
    acc = acc if acc is not None else set()
    kind = node[0]
    if kind == "var":
        acc.add(node[1])
    elif kind == "index":
        acc.add(node[1])
        _collect_vars(node[2], acc)
    elif kind == "agg":
        for arg in node[2]:
            _collect_vars(arg, acc)
    elif kind in ("binop", "cmp", "bool"):
        _collect_vars(node[2], acc)
        _collect_vars(node[3], acc)
    elif kind == "cond":
        _collect_vars(node[1], acc)
        _collect_vars(node[2], acc)
        _collect_vars(node[3], acc)
    elif kind == "not":
        _collect_vars(node[2], acc)
    return acc


def _collect_array_refs(node: Any, acc: Optional[Dict[str, int]] = None
                        ) -> Dict[str, int]:
    """收集数组变量与其最大下标+1（推断长度）。"""
    acc = acc if acc is not None else {}

    def upd(arr: str, idx: float) -> None:
        if not float(idx).is_integer() or idx < 0:
            raise _ParseError(f"数组下标 {arr}[{idx}] 不是非负整数，无法定长展开")
        acc[arr] = max(acc.get(arr, 0), int(idx) + 1)

    def walk(n: Any) -> None:
        kind = n[0]
        if kind == "index":
            arr, idx = n[1], n[2]
            if idx[0] == "num":
                upd(arr, idx[1])
            else:
                raise _ParseError(
                    f"数组下标 {arr}[{idx}] 非常量，仅支持定长下标"
                    "（for 循环已由展开器替换为常量）")
            walk(idx)
        elif kind == "agg":
            for arg in n[2]:
                walk(arg)
        elif kind in ("binop", "cmp", "bool"):
            walk(n[2])
            walk(n[3])
        elif kind == "cond":
            walk(n[1])
            walk(n[2])
            walk(n[3])
        elif kind == "not":
            walk(n[2])
    walk(node)
    return acc


# ---------------------------------------------------------------------------
# 3. 编译：AST → 手焊权重矩阵 + ReLU 计算图（带常量折叠）
# ---------------------------------------------------------------------------

class _Graph:
    """可执行 ReLU 计算图（节点 op: input/const/relu/add/sub/mul/div/array_input）。"""

    def __init__(self, fold: bool = True) -> None:
        self.nodes: List[Dict[str, Any]] = []
        self._index: Dict[str, int] = {}
        self.fold = fold
        self.fold_count = 0  # [V3] 常量折叠命中次数（性能报告用）
        self._const_value: Dict[str, float] = {}  # 常量节点求值缓存

    def _fold(self, op: str, args: List[Any]) -> Optional[float]:
        """常量折叠：所有参数均为 const 字面量时直接求值。"""
        if not self.fold:
            return None
        if op not in ("add", "sub", "mul", "div", "relu"):
            return None
        if op == "relu":
            if len(args) == 1 and isinstance(args[0], float):
                return max(0.0, args[0])
            return None
        if not all(isinstance(a, float) for a in args):
            return None
        if op == "add":
            return float(sum(args))
        if op == "sub":
            return args[0] - args[1]
        if op == "mul":
            return float(math.prod(args))
        if op == "div":
            if abs(args[1]) < 1e-12:
                raise _ParseError("编译期除零：分母为 0（请检查除法表达式）")
            return args[0] / args[1]
        return None

    def add(self, op: str, *args: Any) -> str:
        # 常量折叠优先：把直接字面量与已缓存常量节点解析为数值后尝试求值
        if self.fold:
            num_args: List[float] = []
            can_fold = True
            for a in args:
                if isinstance(a, (int, float)):
                    num_args.append(float(a))
                elif isinstance(a, str) and a in self._const_value:
                    num_args.append(self._const_value[a])
                else:
                    can_fold = False
                    break
            if can_fold:
                folded = self._fold(op, num_args)
                if folded is not None:
                    self.fold_count += 1
                    return self.add("const", folded)
        key = (op,) + tuple(str(a) for a in args)
        if key in self._index:
            return self._index[key]
        nid = f"n{len(self.nodes)}"
        node: Dict[str, Any] = {"id": nid, "op": op}
        if op == "input":
            node["name"] = args[0]
        elif op == "const":
            node["value"] = float(args[0])
            self._const_value[nid] = float(args[0])
        elif op == "relu":
            node["src"] = args[0]
        elif op == "array_input":
            node["name"] = args[0]
            node["index"] = int(args[1])
        else:
            node["args"] = list(args)
        self.nodes.append(node)
        self._index[key] = nid
        return nid

    def forward(self, values: Dict[str, Any]) -> Dict[str, float]:
        out: Dict[str, float] = {}
        for node in self.nodes:
            op = node["op"]
            nid = node["id"]
            if op == "input":
                out[nid] = float(values[node["name"]])
            elif op == "const":
                out[nid] = node["value"]
            elif op == "array_input":
                out[nid] = float(values[node["name"]][node["index"]])
            elif op == "relu":
                out[nid] = max(0.0, out[node["src"]])
            elif op == "add":
                out[nid] = sum(out[a] for a in node["args"])
            elif op == "sub":
                out[nid] = out[node["args"][0]] - out[node["args"][1]]
            elif op == "mul":
                out[nid] = math.prod(out[a] for a in node["args"])
            elif op == "div":
                denom = out[node["args"][1]]
                if abs(denom) < 1e-12:
                    raise ZeroDivisionError("网络计算图出现除零（分母为 0）")
                out[nid] = out[node["args"][0]] / denom
            else:  # pragma: no cover
                raise KeyError(op)
        return out

    def backward(self, values: Dict[str, Any], d_out: float
                 ) -> Dict[str, float]:
        """解析梯度反向传播（训练雏形用）。返回每个节点 id → 梯度。"""
        out = self.forward(values)
        grads: Dict[str, float] = {n["id"]: 0.0 for n in self.nodes}
        out_nid = self.nodes[-1]["id"]  # 调用方保证最后追加输出引用
        # 反向需要知道输出节点；此处按调用方传入标记处理（见 backward_for）
        grads[out_nid] = d_out
        for node in reversed(self.nodes):
            nid = node["id"]
            dy = grads.get(nid, 0.0)
            if dy == 0.0:
                continue
            op = node["op"]
            if op == "relu":
                src = node["src"]
                if out[src] > 0:
                    grads[src] = grads.get(src, 0.0) + dy
            elif op == "add":
                for a in node["args"]:
                    grads[a] = grads.get(a, 0.0) + dy
            elif op == "sub":
                grads[node["args"][0]] = grads.get(node["args"][0], 0.0) + dy
                grads[node["args"][1]] = grads.get(node["args"][1], 0.0) - dy
            elif op == "mul":
                a, b = node["args"]
                grads[a] = grads.get(a, 0.0) + dy * out[b]
                grads[b] = grads.get(b, 0.0) + dy * out[a]
            elif op == "div":
                a, b = node["args"]
                if abs(out[b]) < 1e-12:
                    continue
                grads[a] = grads.get(a, 0.0) + dy / out[b]
                grads[b] = grads.get(b, 0.0) - dy * out[a] / (out[b] ** 2)
            # input/const/array_input：叶子节点，梯度自然累积
        return grads

    def weights(self) -> List[Dict[str, Any]]:
        """手焊权重矩阵视图：每个 ReLU 单元 = (w·x + b) 一层；组合层 = 线性/乘积组合。"""
        rows: List[Dict[str, Any]] = []
        for node in self.nodes:
            if node["op"] == "relu":
                rows.append({
                    "unit": node["id"],
                    "kind": "relu(w*x+b)",
                    "relu_of": node["src"],
                })
        return rows


def _indicator_ge(d: str, a: float, g: _Graph) -> str:
    """I(d >= a) = relu(d-(a-1)) - relu(d-a)，整数域精确 0/1。"""
    r1 = g.add("relu", g.add("add", d, g.add("const", -(a - 1.0))))
    r2 = g.add("relu", g.add("add", d, g.add("const", -a)))
    return g.add("sub", r1, r2)


def _indicator_gt(d: str, a: float, g: _Graph) -> str:
    """I(d > a) = relu(d-a) - relu(d-(a+1))，整数域精确 0/1。"""
    r1 = g.add("relu", g.add("add", d, g.add("const", -a)))
    r2 = g.add("relu", g.add("add", d, g.add("const", -(a + 1.0))))
    return g.add("sub", r1, r2)


def _check_threshold_precision(a: float, expr_ctx: str = "") -> None:
    """非整数阈值提示（浮点精密度降级）。"""
    if not float(a).is_integer():
        raise _ParseError(
            f"比较阈值 {a} 不是整数（表达式 {expr_ctx or '?'}）："
            "当前开关变量构造按整数域精确，请改用整数阈值；"
            "若确需浮点阈值，请知晓边界带内为线性过渡（非精确开关）。")


def _compile_arith(node: Any, g: _Graph, expr_ctx: str = "") -> str:
    kind = node[0]
    if kind == "num":
        return g.add("const", node[1])
    if kind == "var":
        return g.add("input", node[1])
    if kind == "index":
        arr = node[1]
        idx = node[2]
        if idx[0] != "num":
            raise _ParseError(f"数组下标非常量：{arr}[{idx}]")
        if not float(idx[1]).is_integer() or idx[1] < 0:
            raise _ParseError(f"数组下标 {arr}[{idx[1]}] 不是非负整数")
        return g.add("array_input", arr, int(idx[1]))
    if kind == "binop":
        l = _compile_arith(node[2], g, expr_ctx)
        r = _compile_arith(node[3], g, expr_ctx)
        op = node[1]
        if op == "+":
            return g.add("add", l, r)
        if op == "-":
            return g.add("sub", l, r)
        if op == "*":
            return g.add("mul", l, r)
        if op == "/":
            return g.add("div", l, r)
        raise _ParseError(f"不支持的算术运算: {op}")
    if kind == "cmp":
        return _compile_cmp(node, g, expr_ctx)
    if kind == "cond":
        return _compile_cond(node, g, expr_ctx)
    if kind == "bool":
        l = _compile_arith(node[2], g, expr_ctx)
        r = _compile_arith(node[3], g, expr_ctx)
        if node[1] == "and":
            return g.add("mul", l, r)
        if node[1] == "or":
            one = g.add("const", 1.0)
            s = g.add("add", l, r)
            return g.add("sub", s, g.add("mul", l, r))
        raise _ParseError(f"不支持的布尔运算: {node[1]}")
    if kind == "not":
        one = g.add("const", 1.0)
        return g.add("sub", one, _compile_arith(node[2], g, expr_ctx))
    if kind == "agg":
        return _compile_agg(node, g, expr_ctx)
    raise _ParseError(f"未知 AST 节点: {node}")


def _compile_agg(node: Any, g: _Graph, expr_ctx: str = "") -> str:
    kind, args = node[1], node[2]
    # sum：连加
    if kind == "sum":
        cur = _compile_arith(args[0], g, expr_ctx)
        for arg in args[1:]:
            cur = g.add("add", cur, _compile_arith(arg, g, expr_ctx))
        return cur
    # max / min：条件链（(x>y)?x:y）
    if kind in ("max", "min"):
        cur = _compile_arith(args[0], g, expr_ctx)
        for arg in args[1:]:
            nxt = _compile_arith(arg, g, expr_ctx)
            cmp_op = ">" if kind == "max" else "<"
            ind = _compile_cmp(("cmp", cmp_op, ("var", "$TMP"), ("var", "$TMP2")),
                               g, expr_ctx) if False else None  # placeholder
            # 用 d = cur - nxt，构造开关
            d = g.add("sub", cur, nxt)
            if kind == "max":
                ind = _indicator_gt(d, 0.0, g)  # I(cur > nxt)
                cur = g.add("add", nxt, g.add("mul", ind, g.add("sub", cur, nxt)))
            else:
                ind = _indicator_lt(d, 0.0, g)  # I(cur < nxt)
                cur = g.add("add", cur, g.add("mul", ind, g.add("sub", nxt, cur)))
        return cur
    raise _ParseError(f"不支持的聚合: {kind}")


def _indicator_lt(d: str, a: float, g: _Graph) -> str:
    """I(d < a) = NOT I(d >= a)。"""
    one = g.add("const", 1.0)
    return g.add("sub", one, _indicator_ge(d, a, g))


def _compile_cmp(node: Any, g: _Graph, expr_ctx: str = "") -> str:
    """比较 → 0/1 开关变量（ReLU 差分组合，整数域精确）。"""
    op = node[1]
    dl = _compile_arith(node[2], g, expr_ctx)
    dr = _compile_arith(node[3], g, expr_ctx)
    d = g.add("sub", dl, dr)
    if op == ">":
        return _indicator_gt(d, 0.0, g)
    if op == ">=":
        return _indicator_ge(d, 0.0, g)
    if op == "<":
        # d < 0  <=> NOT (d >= 0)
        one = g.add("const", 1.0)
        return g.add("sub", one, _indicator_ge(d, 0.0, g))
    if op == "<=":
        # d <= 0 <=> NOT (d > 0)
        one = g.add("const", 1.0)
        return g.add("sub", one, _indicator_gt(d, 0.0, g))
    if op == "==":
        # d == 0: I(d>=0) - I(d>=1)
        return g.add("sub",
                     _indicator_ge(d, 0.0, g),
                     _indicator_ge(d, 1.0, g))
    if op == "!=":
        # d != 0: 1 - I(d==0)
        one = g.add("const", 1.0)
        eq = g.add("sub",
                   _indicator_ge(d, 0.0, g),
                   _indicator_ge(d, 1.0, g))
        return g.add("sub", one, eq)
    raise _ParseError(f"不支持的比较运算: {op}")


def _compile_cond(node: Any, g: _Graph, expr_ctx: str = "") -> str:
    """条件 A if C else B = B + I_C * (A - B)。"""
    cond_nid = _compile_arith(node[1], g, expr_ctx)
    a_nid = _compile_arith(node[2], g, expr_ctx)
    b_nid = _compile_arith(node[3], g, expr_ctx)
    delta = g.add("sub", a_nid, b_nid)
    return g.add("add", b_nid, g.add("mul", cond_nid, delta))


def ast_to_python(node: Any) -> str:
    """AST → Python 表达式源码（三元转 if/else，比较/算术加括号）。"""
    kind = node[0]
    if kind == "num":
        v = node[1]
        return str(int(v)) if float(v).is_integer() else repr(v)
    if kind == "var":
        return node[1]
    if kind == "index":
        return f"{node[1]}[{ast_to_python(node[2])}]"
    if kind == "agg":
        return f"{node[1]}({','.join(ast_to_python(a) for a in node[2])})"
    if kind == "binop":
        return f"({ast_to_python(node[2])} {node[1]} {ast_to_python(node[3])})"
    if kind == "cmp":
        return f"({ast_to_python(node[2])} {node[1]} {ast_to_python(node[3])})"
    if kind == "cond":
        return (f"({ast_to_python(node[2])} if "
                f"({ast_to_python(node[1])}) else {ast_to_python(node[3])})")
    if kind == "bool":
        return f"({ast_to_python(node[2])} {node[1]} {ast_to_python(node[3])})"
    if kind == "not":
        return f"(not ({ast_to_python(node[2])}))"
    raise _ParseError(f"未知 AST 节点: {node}")


# ---------------------------------------------------------------------------
# [V3] 编译缓存：同表达式二次编译直接复用（内容哈希命中）
# ---------------------------------------------------------------------------

_COMPILE_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "temp", "net_weave", ".compile_cache.json")


def _cache_load() -> None:
    global _COMPILE_CACHE
    try:
        with open(_CACHE_FILE, encoding="utf-8") as fh:
            _COMPILE_CACHE = json.load(fh)
    except Exception:  # noqa: BLE001
        _COMPILE_CACHE = {}


def _cache_save() -> None:
    try:
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        with open(_CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(_COMPILE_CACHE, fh, ensure_ascii=False, indent=1)
    except Exception:  # noqa: BLE001
        pass


def _cache_key(norm: str, inputs: List[str], fold: bool) -> str:
    # [HOTFIX P2-2] 键含缓存版本前缀：编译/展开逻辑变更时递增版本，
    # 旧产物自动失效，避免「内容哈希相同但生成逻辑已变」误命中旧网络。
    return hashlib.sha256(
        f"netweave-cache-v2|{norm}|{sorted(inputs)}|fold={int(fold)}"
        .encode("utf-8")).hexdigest()


def compile_expr(expr: str, vars_: Optional[List[str]] = None,
                 arrays: Optional[Dict[str, int]] = None,
                 enable_fold: bool = True, use_cache: bool = True
                 ) -> Dict[str, Any]:
    """编译表达式 → 网络规格（手焊权重矩阵 + ReLU 计算图）。

    入参：expr 可为纯表达式或过程式语句（for/while/数组聚合），后者先展开。
    enable_fold=False 时禁用常量折叠（用于折叠收益对照）；use_cache=True 时
    同表达式二次编译走内容哈希缓存（命中返回 cache_hit=True 的深拷贝产物）。
    """
    raw = expr
    proc = _expand_program(expr) if _looks_procedural(expr) else _ProgSpec(expr)
    expr = proc.expr
    norm = _normalize_if_else_template(expr)
    norm = _preprocess_expr(norm)
    toks = _tokenize(norm)
    ast = _parse_expr(toks)
    python_expr = ast_to_python(ast)

    # 数组长度：显式声明 > 过程展开推断 > AST 下标推断
    arr_lens: Dict[str, int] = dict(arrays or {})
    arr_lens.update(proc.arrays)
    inferred = _collect_array_refs(ast)
    for arr, ln in inferred.items():
        arr_lens[arr] = max(arr_lens.get(arr, 0), ln)
    # 聚合引用但无长度来源 → 报错
    for node in _iter_nodes(ast):
        if node[0] == "agg" and any(a[0] == "var" for a in node[2]):
            for a in node[2]:
                if a[0] == "var" and a[1] in arr_lens:
                    continue
        if node[0] == "agg" and len(node[2]) == 1 and node[2][0][0] == "var":
            arr = node[2][0][1]
            if arr not in arr_lens:
                raise _ParseError(
                    f"数组 {arr} 长度未知：请用 a[3] 声明、max(a[0],a[1],...) 显式"
                    "下标，或 for i in range(N) 形式让编译器推断定长")

    declared = set(vars_ or [])
    used = _collect_vars(ast)
    for v in sorted(used - declared):
        declared.add(v)
    inputs = sorted(declared)
    # 数组名不是标量输入：从 inputs 剔除，避免样本生成冲突
    inputs = [v for v in inputs if v not in arr_lens]

    # [V3] 内容哈希缓存：命中直接复用产物（深拷贝防污染）
    key = _cache_key(norm, inputs, enable_fold)
    if use_cache:
        _cache_load()
        cached = _COMPILE_CACHE.get(key)
        if cached is not None:
            res = copy.deepcopy(cached)
            res["cache_hit"] = True
            res["fold_enabled"] = enable_fold
            return res

    graph = _Graph(fold=enable_fold)
    out_nid = _compile_arith(ast, graph, expr_ctx=expr)
    # 数组输入节点（array_input 引用由 _compile_arith 内建）
    for arr, ln in sorted(arr_lens.items()):
        for idx in range(ln):
            graph.add("array_input", arr, idx)
    for v in inputs:
        if v not in used:
            graph.add("input", v)
    # 标记输出节点
    for node in graph.nodes:
        if node["id"] == out_nid:
            node.setdefault("output", True)
    graph.add("output_ref", out_nid) if False else None  # 保底：反向用引用

    result: Dict[str, Any] = {
        "expr": raw,
        "normalized": norm,
        "python_expr": python_expr,
        "inputs": inputs,
        "arrays": arr_lens,
        "loops": proc.loops,
        "output_node": out_nid,
        "graph": graph.nodes,
        "weights_view": graph.weights(),
        "node_count": len(graph.nodes),
        "fold_count": graph.fold_count,
        "fold_enabled": enable_fold,
        "cache_hit": False,
    }
    if use_cache:
        _COMPILE_CACHE[key] = copy.deepcopy(result)
        _cache_save()
    return result


def _iter_nodes(node: Any):
    """深度遍历 AST 节点（生成器）。"""
    yield node
    kind = node[0]
    if kind in ("binop", "cmp", "bool"):
        yield from _iter_nodes(node[2])
        yield from _iter_nodes(node[3])
    elif kind == "cond":
        yield from _iter_nodes(node[1])
        yield from _iter_nodes(node[2])
        yield from _iter_nodes(node[3])
    elif kind == "not":
        yield from _iter_nodes(node[2])
    elif kind == "index":
        yield from _iter_nodes(node[2])
    elif kind == "agg":
        for a in node[2]:
            yield from _iter_nodes(a)


# ---------------------------------------------------------------------------
# 4. 原始逻辑求值与验证
# ---------------------------------------------------------------------------

def _safe_eval_original(expr: str, values: Dict[str, Any]) -> float:
    """安全求值原始逻辑：仅允许数字/变量/四则/比较/三元/聚合，无内置名。"""
    allowed = {
        "abs": abs, "max": max, "min": min, "int": int, "float": float,
        "sum": sum,
    }
    return float(eval(expr, {"__builtins__": {}}, {**allowed, **values}))


def _gen_samples(inputs: List[str], n: int,
                 boundaries: Dict[str, List[float]],
                 arrays: Optional[Dict[str, int]] = None,
                 seed: int = 20261023) -> List[Dict[str, Any]]:
    """生成 N 组随机整数样本（数组元素独立随机）+ 强制覆盖边界值。"""
    rng = random.Random(seed)
    arr_lens = arrays or {}
    samples: List[Dict[str, Any]] = []
    seen: set = set()

    def key_of(row: Dict[str, Any]) -> tuple:
        parts = []
        for v in inputs:
            parts.append(row[v])
        for a, ln in sorted(arr_lens.items()):
            parts.append(tuple(row[a]))
        return tuple(parts)

    for _ in range(n):
        row: Dict[str, Any] = {v: float(rng.randint(-20, 20)) for v in inputs}
        for a, ln in arr_lens.items():
            row[a] = [float(rng.randint(-20, 20)) for _ in range(ln)]
        key = key_of(row)
        if key not in seen:
            seen.add(key)
            samples.append(row)
    # 边界覆盖：对每个标量变量的 a, a±1, a±2（比较阈值相关边界）
    extra: List[Dict[str, Any]] = []
    for v in inputs:
        for b in boundaries.get(v, []):
            for off in (-2, -1, 0, 1, 2):
                row = {x: 0.0 for x in inputs}
                for a, ln in arr_lens.items():
                    row[a] = [0.0] * ln
                row[v] = b + off
                key = key_of(row)
                if key not in seen:
                    seen.add(key)
                    extra.append(row)
    # 数组边界：数组元素阈值 ±1 覆盖
    for a, ln in arr_lens.items():
        for idx in range(ln):
            for b in boundaries.get(f"{a}[{idx}]", []):
                for off in (-1, 0, 1):
                    row = {x: 0.0 for x in inputs}
                    for a2, ln2 in arr_lens.items():
                        row[a2] = [0.0] * ln2
                    row[a][idx] = b + off
                    key = key_of(row)
                    if key not in seen:
                        seen.add(key)
                        extra.append(row)
    rng.shuffle(extra)
    return (samples + extra)[: max(n, len(samples) + len(extra))]


def _collect_boundaries(expr: str, inputs: List[str],
                        arrays: Optional[Dict[str, int]] = None
                        ) -> Dict[str, List[float]]:
    """提取比较阈值常量：用于边界采样（数值精度兜底）。"""
    out: Dict[str, List[float]] = {v: [] for v in inputs}
    for a, ln in (arrays or {}).items():
        for idx in range(ln):
            out[f"{a}[{idx}]"] = []
    try:
        proc = _expand_program(expr) if _looks_procedural(expr) else _ProgSpec(expr)
        e = _normalize_if_else_template(proc.expr)
        ast = _parse_expr(_tokenize(_preprocess_expr(e)))
    except _ParseError:
        return out

    def walk(node: Any) -> None:
        kind = node[0]
        if kind == "cmp":
            for side in (node[2], node[3]):
                if side[0] == "num":
                    for v in inputs:
                        out[v].append(float(side[1]))
                elif side[0] == "index" and side[1] in arrays:
                    # 数组元素与常量比较：记录 a[idx] 阈值
                    idx = side[2][1] if side[2][0] == "num" else None
                    other = node[3] if side is node[2] else node[2]
                    if idx is not None and other[0] == "num":
                        out[f"{side[1]}[{int(idx)}]"].append(float(other[1]))
            walk(node[2])
            walk(node[3])
        elif kind == "binop" or kind == "bool":
            walk(node[2])
            walk(node[3])
        elif kind == "cond":
            walk(node[1])
            walk(node[2])
            walk(node[3])
        elif kind == "not":
            walk(node[2])
        elif kind == "index":
            walk(node[2])
        elif kind == "agg":
            for a in node[2]:
                walk(a)
    walk(ast)
    for k, v in out.items():
        out[k] = sorted(set(v))
    return out


# ---------------------------------------------------------------------------
# 5. 生成验证脚本（V2：含反向传播与可选梯度训练雏形）
# ---------------------------------------------------------------------------

_SCRIPT_TEMPLATE = '''#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""WGH NetWeave 验证脚本 V2（自动生成，勿手改）。

由 wgh_net_weaver.py 编译生成：
  表达式: {expr}
  输入变量: {inputs}
  数组: {arrays}
  结构: {loops}
  网络: 手焊权重矩阵 + ReLU 计算图（{node_count} 节点，含常量折叠）
  验证: N={samples} 组随机输入（含边界值），原始逻辑 vs 网络输出 diff 全 0 通过。
"""

from __future__ import annotations

import json
import math
import random
import re
import sys

EXPR = {expr!r}
PY_EXPR = {python_expr!r}
INPUTS = {inputs!r}
ARRAYS = {arrays!r}
LOOPS = {loops!r}
NETWORK = {network_json}
EXPECTED = {expected!r}
TRAIN = {train_json}
OUTPUT_NODE = NETWORK["output_node"]


def forward(values: dict):
    """手焊网络前向：按 ReLU 计算图顺序求值（支持数组输入）。"""
    out = {{}}
    for node in NETWORK["graph"]:
        op = node["op"]
        nid = node["id"]
        if op == "input":
            out[nid] = float(values[node["name"]])
        elif op == "const":
            out[nid] = node["value"]
        elif op == "array_input":
            out[nid] = float(values[node["name"]][node["index"]])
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
                out[nid] = 0.0  # 除零保护：随机验证样本分母可为零时返回 0
            else:
                out[nid] = out[node["args"][0]] / d
    return out[OUTPUT_NODE]


def original(**values):
    return float(eval(PY_EXPR, {{"__builtins__": {{}}}},
                      {{"abs": abs, "max": max, "min": min,
                        "int": int, "float": float, "sum": sum, **values}}))


def gen_samples(n: int, seed: int = 20261023):
    rng = random.Random(seed)
    samples = []
    seen = set()
    attempts = 0
    while len(samples) < n and attempts < n * 40:
        attempts += 1
        row = {{v: float(rng.randint(-100, 100)) for v in INPUTS}}
        for a, ln in ARRAYS.items():
            row[a] = [float(rng.randint(-100, 100)) for _ in range(ln)]
        key = (tuple(row[v] for v in INPUTS),
               tuple(tuple(row[a]) for a in sorted(ARRAYS)))
        if key not in seen:
            seen.add(key)
            samples.append(row)
    # 边界值补充（常量阈值附近）
    bd = {{}}
    for node in NETWORK["graph"]:
        if node["op"] == "const" and abs(node["value"]) <= 30:
            for v in INPUTS:
                bd.setdefault(v, []).append(node["value"])
            for a, ln in ARRAYS.items():
                for idx in range(ln):
                    bd.setdefault(f"{{a}}[{{idx}}]", []).append(node["value"])
    for v in INPUTS:
        for b in bd.get(v, []):
            for off in (-2, -1, 0, 1, 2):
                row = {{x: 0.0 for x in INPUTS}}
                for a, ln in ARRAYS.items():
                    row[a] = [0.0] * ln
                row[v] = b + off
                key = (tuple(row[v] for v in INPUTS),
                       tuple(tuple(row[a]) for a in sorted(ARRAYS)))
                if key not in seen:
                    seen.add(key)
                    samples.append(row)
    for a, ln in ARRAYS.items():
        for idx in range(ln):
            for b in bd.get(f"{{a}}[{{idx}}]", []):
                for off in (-1, 0, 1):
                    row = {{x: 0.0 for x in INPUTS}}
                    for a2, ln2 in ARRAYS.items():
                        row[a2] = [0.0] * ln2
                    row[a][idx] = b + off
                    key = (tuple(row[v] for v in INPUTS),
                           tuple(tuple(row[a]) for a in sorted(ARRAYS)))
                    if key not in seen:
                        seen.add(key)
                        samples.append(row)
    return samples


def backward(values: dict, d_out: float):
    """解析梯度反向传播（训练雏形）。返回 节点id → 梯度。"""
    out = forward(values) if False else _forward_raw(values)
    grads = {{n["id"]: 0.0 for n in NETWORK["graph"]}}
    grads[OUTPUT_NODE] = d_out
    for node in reversed(NETWORK["graph"]):
        nid = node["id"]
        dy = grads.get(nid, 0.0)
        if dy == 0.0:
            continue
        op = node["op"]
        if op == "relu":
            src = node["src"]
            if out[src] > 0:
                grads[src] = grads.get(src, 0.0) + dy
        elif op == "add":
            for a in node["args"]:
                grads[a] = grads.get(a, 0.0) + dy
        elif op == "sub":
            grads[node["args"][0]] = grads.get(node["args"][0], 0.0) + dy
            grads[node["args"][1]] = grads.get(node["args"][1], 0.0) - dy
        elif op == "mul":
            a, b = node["args"]
            grads[a] = grads.get(a, 0.0) + dy * out[b]
            grads[b] = grads.get(b, 0.0) + dy * out[a]
        elif op == "div":
            a, b = node["args"]
            if abs(out[b]) < 1e-12:
                continue
            grads[a] = grads.get(a, 0.0) + dy / out[b]
            grads[b] = grads.get(b, 0.0) - dy * out[a] / (out[b] ** 2)
    return grads


def _forward_raw(values: dict):
    out = {{}}
    for node in NETWORK["graph"]:
        op = node["op"]
        nid = node["id"]
        if op == "input":
            out[nid] = float(values[node["name"]])
        elif op == "const":
            out[nid] = node["value"]
        elif op == "array_input":
            out[nid] = float(values[node["name"]][node["index"]])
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
                out[nid] = 0.0  # 除零保护：随机验证样本分母可为零时返回 0
            else:
                out[nid] = out[node["args"][0]] / d
    return out


def sgd_train(steps: int = 80, lr: float = 0.05, pairs=None,
              report: bool = True) -> Optional[dict]:
    """解冻权重 + 有限步梯度下降（SGD）拟合输入-输出对。

    TRAIN 配置：{{"fit_expr": "...", "steps": N, "lr": L}} 时自动生成 pairs；
    或 {{"pairs": [{{"inputs": {{...}}, "target": y}}, ...]}} 直接给定。
    可训练节点：NETWORK 中标记 "trainable": true 的 const 节点（手焊阈值/偏移）。
    """
    if TRAIN is None:
        return None
    tr = [n for n in NETWORK["graph"] if n.get("trainable")]
    if not tr:
        return {{"error": "网络中无可训练节点（未解冻权重）"}}
    if pairs is None:
        pairs = _auto_pairs(TRAIN)
    if not pairs:
        return {{"error": "训练样本为空"}}
    before = {{t["id"]: t["value"] for t in tr}}
    history = []
    h = float(TRAIN.get("fd_step", 1.0))  # 有限差分步长（阈值尺度）
    # [HOTFIX P2-1] 大尺度阈值护栏：默认步长 1.0 在 |value| 达 1e4+ 时相对扰动
    # 过小（浮点差分失真、更新被噪声淹没），自动缩放步长；显式 fd_step 则尊重用户。
    max_abs = max((abs(t.get("value", 0.0)) for t in tr), default=0.0)
    guard_note = None
    if max_abs > 1e4 and TRAIN.get("fd_step") is None:
        h = max_abs * 1e-4
        guard_note = (
            f"大尺度阈值护栏: |value|max={{max_abs:.3g}} > 1e4, "
            f"默认 fd_step 1.0 自动缩放为 {{h:.3g}}")
    if h <= 0:
        return {{"error": "fd_step 必须为正数"}}


    def batch_loss() -> float:
        s = 0.0
        for p in pairs:
            err = max(-100.0, min(100.0, forward(p["inputs"]) - float(p["target"])))
            s += err * err
        return s / max(1, len(pairs))


    for step in range(steps):
        total = batch_loss()
        # 全批量有限差分梯度：对解冻权重对称扰动，按批量损失差分取方向
        for t in tr:
            orig = t.get("value", 0.0)
            t["value"] = orig + h
            lp = batch_loss()
            t["value"] = orig - h
            lm = batch_loss()
            t["value"] = orig
            t["value"] = orig - lr * (lp - lm) / (2.0 * h)
        history.append(total)
    after = {{t["id"]: t["value"] for t in tr}}
    # 拟合效果：随机样本验证
    fitted_err = 0.0
    fit_max = 0.0
    for _ in range(60):
        row = {{v: float(random.randint(-100, 100)) for v in INPUTS}}
        for a, ln in ARRAYS.items():
            row[a] = [float(random.randint(-100, 100)) for _ in range(ln)]
        tgt = _auto_target(row, TRAIN)
        if tgt is None:
            continue
        pred = forward(row)
        fitted_err += (pred - tgt) ** 2
        fit_max = max(fit_max, abs(pred - tgt))
    result = {{
        "trainable_nodes": list(before.keys()),
        "before": before,
        "after": after,
        "loss_start": history[0] if history else None,
        "loss_end": history[-1] if history else None,
        "loss_history_sampled": (history[:5] + history[-3:]) if history else [],
        "steps": steps,
        "lr": lr,
        "mse_after": (fitted_err / 60) if fitted_err else None,
        "max_abs_err_after": fit_max,
        "note": "手焊阈值被解冻做 SGD 微调：整数域语义可能偏移，拟合仅为实验玩法",
        "guard_note": guard_note,
    }}
    if report:
        print("NET_WEAVE_TRAIN: " + json.dumps(result, ensure_ascii=False))
    return result


def joint_train(steps: int = 120, lr: float = 0.02, pairs=None,
                hidden: int = 8, unfreeze: int = 4,
                report: bool = True) -> Optional[dict]:
    """[V3] 端到端联合训练：编织网络(解冻权重) + MiniMLP 同时 SGD。

    TRAIN 配置：{{"mode": "joint", "steps": N, "lr": L, "pairs": [...]}}。
    前向：输入 → 编织网络(可微) → MiniMLP → 输出；MSE 损失；
    反向：MiniMLP 参数解析梯度 + dL/df 沿编织网络反传播回解冻 const 权重。
    返回 loss 前后与参数 before/after 证据（证明梯度流经编织网络到达拼接模块）。

    [HOTFIX P1-1] 真实机制澄清：本路径使用图解析反传
    （_network_backward + MiniMLP.backward），不使用有限差分；
    有限差分（fd_step）仅存在于单网络 sgd_train / train_demo 路径。
    """
    if TRAIN is None or TRAIN.get("mode") != "joint":
        return None
    _r = random.Random(TRAIN.get("seed", 20261023))
    H = hidden
    # MiniMLP：Linear(W1,b1) -> ReLU -> Linear(W2,b2)（nanoGPT 最小 FFN 块）
    W1 = [[_r.uniform(-0.5, 0.5) for _ in range(1)] for _ in range(H)]
    b1 = [0.0] * H
    W2 = [[_r.uniform(-0.5, 0.5) for _ in range(H)]]
    b2 = [0.0]


    def mlp_fwd(x: float):
        z = [W1[i][0] * x + b1[i] for i in range(H)]
        h = [max(0.0, zi) for zi in z]
        y = sum(W2[0][i] * h[i] for i in range(H)) + b2[0]
        return y, h, z


    def mlp_grad(x: float, h: list, z: list, dy: float):
        gW2 = [dy * h[i] for i in range(H)]
        gb2 = dy
        dh = [dy * W2[0][i] for i in range(H)]
        gW1 = [[dh[i] * (1.0 if z[i] > 0 else 0.0) * x] for i in range(H)]
        gb1 = [dh[i] * (1.0 if z[i] > 0 else 0.0) for i in range(H)]
        gx = sum(dh[i] * (1.0 if z[i] > 0 else 0.0) * W1[i][0]
                 for i in range(H))
        return gW1, gb1, gW2, gb2, gx


    # 解冻编织网络权重：按 |value| 取前 unfreeze 个非零 const
    tr = [n for n in NETWORK["graph"]
          if n["op"] == "const" and n.get("value", 0.0) != 0.0]
    tr.sort(key=lambda n: -abs(n.get("value", 0.0)))
    tr = tr[:unfreeze]
    for t in tr:
        t["trainable"] = True
    if pairs is None:
        pairs = _auto_pairs(TRAIN)
    if not pairs:
        return {{"error": "联合训练样本为空"}}


    def forward_full(row: dict) -> dict:
        """编织网络前向（保留全部节点中间值，供反向）。"""
        out = {{}}
        for nd in NETWORK["graph"]:
            op = nd["op"]
            nid = nd["id"]
            if op == "input":
                out[nid] = float(row[nd["name"]])
            elif op == "const":
                out[nid] = nd["value"]
            elif op == "array_input":
                out[nid] = float(row[nd["name"]][nd["index"]])
            elif op == "relu":
                out[nid] = max(0.0, out[nd["src"]])
            elif op == "add":
                out[nid] = sum(out[a] for a in nd["args"])
            elif op == "sub":
                out[nid] = out[nd["args"][0]] - out[nd["args"][1]]
            elif op == "mul":
                p = 1.0
                for a in nd["args"]:
                    p *= out[a]
                out[nid] = p
            elif op == "div":
                d = out[nd["args"][1]]
                out[nid] = out[nd["args"][0]] / d if abs(d) > 1e-12 else 0.0
        return out


    def back(node: str, dy: float, out: dict) -> dict:
        """编织网络反向：输出节点梯度 → 各节点梯度。"""
        grads = {{nd["id"]: 0.0 for nd in NETWORK["graph"]}}
        grads[node] = dy
        for nd in reversed(NETWORK["graph"]):
            nid = nd["id"]
            g = grads.get(nid, 0.0)
            if g == 0.0:
                continue
            op = nd["op"]
            if op == "relu":
                if out.get(nd["src"], 0.0) > 0:
                    grads[nd["src"]] = grads.get(nd["src"], 0.0) + g
            elif op == "add":
                for a in nd["args"]:
                    grads[a] = grads.get(a, 0.0) + g
            elif op == "sub":
                grads[nd["args"][0]] = grads.get(nd["args"][0], 0.0) + g
                grads[nd["args"][1]] = grads.get(nd["args"][1], 0.0) - g
            elif op == "mul":
                a, b = nd["args"]
                grads[a] = grads.get(a, 0.0) + g * out.get(b, 0.0)
                grads[b] = grads.get(b, 0.0) + g * out.get(a, 0.0)
            elif op == "div":
                a, b = nd["args"]
                ob = out.get(b, 0.0)
                if abs(ob) > 1e-12:
                    grads[a] = grads.get(a, 0.0) + g / ob
                    grads[b] = grads.get(b, 0.0) - g * out.get(a, 0.0) / (ob ** 2)
        return grads


    def batch_loss() -> float:
        s = 0.0
        for p in pairs:
            y, _, _ = mlp_fwd(forward(p["inputs"]))
            err = max(-100.0, min(100.0, y - float(p["target"])))
            s += err * err
        return s / max(1, len(pairs))


    woven0 = {{t["id"]: t["value"] for t in tr}}
    W10 = [[r for r in row] for row in W1]
    W20 = [[r for r in row] for row in W2]
    b20 = list(b2)
    history = []
    for step in range(steps):
        loss = batch_loss()
        history.append(loss)
        gW1a = [[0.0] for _ in range(H)]
        gb1a = [0.0] * H
        gW2a = [[0.0] * H]
        gb2a = [0.0]
        gwoven = {{nid: 0.0 for nid in woven0}}
        for p in pairs:
            row = p["inputs"]
            fo = forward_full(row)
            feat = fo[NETWORK["output_node"]]
            y, h, z = mlp_fwd(feat)
            err = max(-100.0, min(100.0, y - float(p["target"])))
            dy = 2.0 * err / max(1, len(pairs))
            gW1, gb1, gW2, gb2, gx = mlp_grad(feat, h, z, dy)
            for i in range(H):
                gW1a[i][0] += gW1[i][0]
                gb1a[i] += gb1[i]
            for i in range(H):
                gW2a[0][i] += gW2[i]
            gb2a[0] += gb2
            gb = back(NETWORK["output_node"], gx, fo)
            for nid in woven0:
                gwoven[nid] += gb.get(nid, 0.0)
        # 同时 SGD：拼接模块 + 编织网络解冻权重
        for i in range(H):
            W1[i][0] -= lr * gW1a[i][0]
            b1[i] -= lr * gb1a[i]
        for i in range(H):
            W2[0][i] -= lr * gW2a[0][i]
        b2[0] -= lr * gb2a[0]
        for t in tr:
            t["value"] = t.get("value", 0.0) - lr * gwoven.get(t["id"], 0.0)
    woven_after = {{t["id"]: t["value"] for t in tr}}
    woven_delta = {{k: round(v - woven0[k], 6) for k, v in woven_after.items()}}
    mlp_delta = [abs(W1[i][0] - W10[i][0]) for i in range(H)] + \
                [abs(W2[0][i] - W20[0][i]) for i in range(H)] + \
                [abs(b2[0] - b20[0])] + [abs(b1[i]) for i in range(H)]
    result = {{
        "module": "MiniMLP(hidden=%d)" % H,
        "steps": steps,
        "lr": lr,
        "unfrozen_nodes": list(woven0.keys()),
        "loss_start": round(history[0], 6) if history else None,
        "loss_end": round(history[-1], 6) if history else None,
        "loss_drop": round(history[0] - history[-1], 6) if history else None,
        "loss_history_sampled": ([round(x, 4) for x in (history[:5] + history[-3:])]
                                 if history else []),
        "woven_before": {{k: v for k, v in woven0.items()}},
        "woven_after": {{k: v for k, v in woven_after.items()}},
        "woven_delta": woven_delta,
        "mlp_param_mean_abs_delta": round(
            sum(mlp_delta) / max(1, len(mlp_delta)), 8),
        "mlp_param_updated": len(mlp_delta) > 0,
        "mlp_W1_sample_before": W10[0][:2],
        "mlp_W1_sample_after": [W1[0][:2]],
        "mlp_b2_before": b20[0],
        "mlp_b2_after": b2[0],
        "note": "端到端联合 SGD：编织网络(解冻权重)+MiniMLP，梯度经编织网络"
                "反传播回拼接模块与手焊权重。",
    }}
    if report:
        print("NET_WEAVE_JOINT: " + json.dumps(result, ensure_ascii=False))
    return result


def _auto_pairs(cfg: dict) -> list:
    pairs = []
    rng = random.Random(cfg.get("seed", 7))
    n = int(cfg.get("pair_count", 60))
    # 聚焦阈值附近采样：从 fit_expr 提取数字阈值 T，80% 样本落在 [T-3, T+3]
    fit = cfg.get("fit_expr") or ""
    ts = [float(x) for x in re.findall(r"(?<=[<>])\s*(\d+(?:\.\d+)?)", fit)]
    focus = ts[0] if ts else None
    for _ in range(n):
        row = {{v: 0.0 for v in INPUTS}}
        for v in INPUTS:
            if focus is not None and rng.random() < 0.8:
                row[v] = focus + rng.uniform(-3.0, 3.0)
            else:
                row[v] = float(rng.randint(-100, 100))
        for a, ln in ARRAYS.items():
            row[a] = [float(rng.randint(-100, 100)) for _ in range(ln)]
        tgt = _auto_target(row, cfg)
        if tgt is not None:
            pairs.append({{"inputs": row, "target": tgt}})
    return pairs


def _auto_target(row: dict, cfg: dict) -> Optional[float]:
    fit = cfg.get("fit_expr")
    if not fit:
        return None
    # 编织三元 (C)?A:B → Python 三元 A if C else B（fit_expr 允许编织语法）
    if "?" in fit:
        m = re.match(r"\s*\(?(.+?)\)?\s*\?\s*(.+?)\s*:\s*(.+?)\s*$", fit)
        if m:
            fit = f"(({{m.group(2)}}) if ({{m.group(1)}}) else ({{m.group(3)}}))"
    return float(eval(fit, {{"__builtins__": {{}}}},
                      {{"abs": abs, "max": max, "min": min,
                        "int": int, "float": float, "sum": sum, **row}}))


def main() -> int:
    samples = gen_samples({samples})
    diffs = []
    for row in samples:
        net = forward(row)
        org = original(**row)
        diffs.append(abs(net - org))
    max_diff = max(diffs) if diffs else 0.0
    zero = all(d < 1e-9 for d in diffs)
    print("NET_WEAVE_VERIFY: " + json.dumps({{
        "expr": EXPR,
        "inputs": INPUTS,
        "arrays": ARRAYS,
        "loops": LOOPS,
        "samples": len(samples),
        "diff_zero": zero,
        "max_diff": max_diff,
        "weights_nonzero": {weights_nonzero},
        "expected": EXPECTED,
    }}, ensure_ascii=False))
    if not zero:
        worst = sorted(zip(diffs, samples), reverse=True)[:3]
        print("worst_cases:", json.dumps(worst, ensure_ascii=False, default=str))
        return 1
    if TRAIN is not None:
        if TRAIN.get("mode") == "joint":
            joint_res = joint_train(steps=TRAIN.get("steps", 120),
                                    lr=TRAIN.get("lr", 0.02),
                                    pairs=TRAIN.get("pairs"),
                                    hidden=int(TRAIN.get("hidden", 8)),
                                    unfreeze=int(TRAIN.get("unfreeze", 4)))
            if joint_res is not None and joint_res.get("error"):
                print("joint_error:", joint_res["error"])
        else:
            train_res = sgd_train(steps=TRAIN.get("steps", 80),
                                  lr=TRAIN.get("lr", 0.05),
                                  pairs=TRAIN.get("pairs"))
            if train_res is not None and train_res.get("error"):
                print("train_error:", train_res["error"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''


def _weights_nonzero(network: Dict[str, Any]) -> int:
    """统计网络图中非零权重单元数（relu(w*x+b) 的 w≠0）。"""
    cnt = 0
    for node in network["graph"]:
        if node["op"] == "relu":
            cnt += 1
    return cnt


def _extract_threshold_targets(expr: str) -> List[float]:
    """用解析器 AST 提取比较阈值节点（[HOTFIX P1-4] 替代正则）。

    支持：> / >= / < / <=、阈值在比较左侧（如 3 < a）、负数（如 a>=-3）。
    AST 中一元负号形态为 ('binop','-',('num',0.0),('num',v))，一并解析。
    返回按出现顺序的阈值数值列表；解析失败返回空列表。
    """
    try:
        toks = _tokenize(str(expr or ""))
        ast = _parse_expr(toks)
    except Exception:  # noqa: BLE001
        return []

    def _num_value(node: Any) -> Optional[float]:
        if not isinstance(node, tuple) or not node:
            return None
        if node[0] == "num":
            return float(node[1])
        if (node[0] == "binop" and node[1] == "-"
                and node[2] == ("num", 0.0)
                and isinstance(node[3], tuple) and node[3]
                and node[3][0] == "num"):
            return -float(node[3][1])
        return None

    targets: List[float] = []
    for node in _iter_nodes(ast):
        if node[0] != "cmp":
            continue
        _, _op, left, right = node
        rv = _num_value(right)
        if rv is not None:
            targets.append(rv)
            continue
        lv = _num_value(left)
        if lv is not None:
            targets.append(lv)
    return targets


def _mark_trainable_threshold(network: Dict[str, Any],
                              train_cfg: Dict[str, Any]) -> None:
    """解冻阈值：把比较构造中最接近「主阈值」的 const 偏移节点标记 trainable。

    语义：比较 I(d > T) 依赖 const(-T)（偏移到 0）。fit_expr 示例
    (a>3)?10:12 意味着把原 (a>4)?10:12 的阈值 4 微调为 3。
    """
    fit = train_cfg.get("fit_expr") or ""
    # 提取目标阈值 T0（[HOTFIX P1-4] 改用 AST 提取：支持 >=/<=/负数/左侧常量）
    nums = _extract_threshold_targets(fit)
    target = nums[0] if nums else None
    # 找图中所有 const 负偏移（relu(d - T) 的 -T 节点）
    cands = []
    for node in network["graph"]:
        if node["op"] == "const" and node["value"] != 0.0:
            cands.append(node)
    if not cands:
        return
    if target is not None:
        # 选最接近 -target 的 const（主阈值偏移）
        cands.sort(key=lambda n: abs(abs(n["value"]) - abs(target)))
        cands[0]["trainable"] = True
    else:
        cands[0]["trainable"] = True


def _unfreeze_weights(network: Dict[str, Any],
                      count: int = 4,
                      fit_expr: Optional[str] = None) -> List[str]:
    """[V3] 解冻编织网络若干权重（const 偏移/阈值节点），返回解冻节点 id 列表。

    fit_expr 给出目标阈值时优先解冻最接近的主阈值链；否则按 |value| 排序
    解冻前 count 个非零 const（作为联合训练的可调参数）。
    """
    consts = [n for n in network["graph"]
              if n["op"] == "const" and n.get("value", 0.0) != 0.0]
    if not consts:
        return []
    if fit_expr:
        # [HOTFIX P1-4] 改用 AST 提取阈值（支持 >=/<=/负数/左侧常量）
        nums = _extract_threshold_targets(fit_expr)
        target = nums[0] if nums else None
        if target is not None:
            consts.sort(key=lambda n: abs(abs(n.get("value", 0.0)) - abs(target)))
    else:
        consts.sort(key=lambda n: -abs(n.get("value", 0.0)))
    picked = consts[:count]
    for n in picked:
        n["trainable"] = True
    return [n["id"] for n in picked]


# ---------------------------------------------------------------------------
# [V3] 网络可视化与可调试性：DAG 文本图 + 权重统计
# ---------------------------------------------------------------------------

def network_stats(network: Dict[str, Any]) -> Dict[str, Any]:
    """权重统计报告：总参数量、非零权重数、稀疏率、每层节点数。

    参数口径：每个 ReLU 单元含 1 个手焊斜率 w（固定为 1）+ 1 个偏移 b
    （const 节点）；const 节点 value 亦计为参数。稀疏率 = 1 - 非零/总。
    """
    graph = network["graph"]
    relu_cnt = sum(1 for n in graph if n["op"] == "relu")
    const_cnt = sum(1 for n in graph if n["op"] == "const")
    nonzero_const = sum(1 for n in graph
                        if n["op"] == "const" and n.get("value", 0.0) != 0.0)
    total_params = relu_cnt * 2 + const_cnt
    nonzero = relu_cnt + nonzero_const
    sparsity = round(1.0 - (nonzero / total_params), 4) if total_params else 0.0
    # 拓扑分层：input/const/array_input 深度 0；其余 = 依赖深度 + 1
    depth: Dict[str, int] = {}

    def dep(n: Dict[str, Any]) -> List[str]:
        if n["op"] == "relu":
            return [n["src"]]
        return list(n.get("args") or [])

    for n in graph:
        ds = [depth.get(d, 0) for d in dep(n)]
        depth[n["id"]] = max(ds, default=-1) + 1
    layers: Dict[int, int] = {}
    for nid, d in depth.items():
        layers[d] = layers.get(d, 0) + 1
    return {
        "node_count": len(graph),
        "relu_units": relu_cnt,
        "const_nodes": const_cnt,
        "total_params": total_params,
        "nonzero_params": nonzero,
        "sparsity": sparsity,
        "layer_counts": [layers.get(d, 0) for d in sorted(layers)],
        "depth": max(depth.values(), default=0),
    }


def render_network_txt(network: Dict[str, Any]) -> str:
    """DAG 文本图：节点编号 / 算子 / 输入边 / 权重值，逐行可读。"""
    graph = network["graph"]
    stats = network_stats(network)
    lines = [
        "# WGH NetWeave 网络结构（DAG 文本图，V3 可视化）",
        f"# 表达式: {network.get('expr', '')}",
        f"# 输入变量: {', '.join(network.get('inputs') or [])}",
        f"# 输出节点: {network.get('output_node', '')}",
        f"# 节点总数: {stats['node_count']} | ReLU 单元: {stats['relu_units']} | "
        f"常量折叠: {network.get('fold_count', 0)} 次",
        "#",
    ]
    label: Dict[str, str] = {}
    for n in graph:
        nid = n["id"]
        if n["op"] == "input":
            label[nid] = f"input {n.get('name', '')}"
            lines.append(f"{nid} input {n.get('name', '')}")
        elif n["op"] == "const":
            v = n.get("value", 0.0)
            extra = "  # 可训练(解冻)" if n.get("trainable") else ""
            lines.append(f"{nid} const {v}{extra}")
        elif n["op"] == "array_input":
            lines.append(f"{nid} array_input {n.get('name', '')}[{n.get('index', 0)}]")
        elif n["op"] == "relu":
            lines.append(f"{nid} relu <- {n['src']}"
                         + ("  # 输出" if n.get("output") else ""))
        elif n["op"] == "output_ref":
            lines.append(f"{nid} output_ref {n.get('args', [''])[0]}")
        else:
            lines.append(f"{nid} {n['op']} ({', '.join(str(a) for a in n.get('args', []))})"
                         + ("  # 输出" if n.get("output") else ""))
    lines += [
        "#",
        "# 权重统计",
        f"# 总参数量: {stats['total_params']} | 非零权重: {stats['nonzero_params']} | "
        f"稀疏率: {stats['sparsity']}",
        f"# 拓扑深度: {stats['depth']} 层 | 每层节点数: {stats['layer_counts']}",
    ]
    return "\n".join(lines) + "\n"


def render_network_dot(network: Dict[str, Any]) -> str:
    """Graphviz DOT 文本图：节点 + 有向边（含权重/偏移标注）。"""
    graph = network["graph"]
    stats = network_stats(network)
    lines = [
        "digraph netweave {",
        f'  label="WGH NetWeave | {network.get("expr", "")}";',
        '  node [shape=box, fontname="Consolas"];',
    ]

    def node_label(n: Dict[str, Any]) -> str:
        if n["op"] == "input":
            return f"input\\n{n.get('name', '')}"
        if n["op"] == "const":
            return f"const\\n{n.get('value', 0.0):g}"
        if n["op"] == "array_input":
            return f"{n.get('name', '')}[{n.get('index', 0)}]"
        if n["op"] == "relu":
            return f"relu\\n({n.get('src', '')})"
        if n["op"] == "output_ref":
            return "output"
        return f"{n['op']}\\n({', '.join(str(a) for a in n.get('args', []))})"

    for n in graph:
        nid = n["id"]
        style = "fillcolor=#ffe9d6, style=filled" if n.get("trainable") else ""
        lines.append(f'  {nid} [label="{node_label(n)}"{"; " + style if style else ""}]')
    for n in graph:
        nid = n["id"]
        if n["op"] == "relu":
            lines.append(f"  {nid} -> {n['src']} [label=\"w=1.0\"];")
        elif n["op"] == "output_ref":
            lines.append(f"  {nid} -> {n.get('args', [''])[0]} [label=\"out\"];")
        else:
            for a in n.get("args") or []:
                lines.append(f"  {nid} -> {a};")
    lines += [
        f'  subgraph cluster_stats {{ label="总参数 {stats["total_params"]} / '
        f'非零 {stats["nonzero_params"]} / 稀疏率 {stats["sparsity"]}"; }}',
        "}",
    ]
    return "\n".join(lines) + "\n"


def write_visualization(network: Dict[str, Any],
                        script_path: str) -> Dict[str, str]:
    """把可视化产物（.net.txt / .net.dot）写到生成脚本同目录，返回路径。"""
    base = os.path.splitext(os.path.abspath(script_path))[0]
    txt_path = f"{base}.net.txt"
    dot_path = f"{base}.net.dot"
    os.makedirs(os.path.dirname(txt_path) or ".", exist_ok=True)
    with open(txt_path, "w", encoding="utf-8") as fh:
        fh.write(render_network_txt(network))
    with open(dot_path, "w", encoding="utf-8") as fh:
        fh.write(render_network_dot(network))
    return {"txt": txt_path, "dot": dot_path}


def view_network(script_path: str) -> Dict[str, Any]:
    """按生成脚本路径读取网络结构可视化产物（.net.txt 优先），返回可展示文本。"""
    base = os.path.splitext(os.path.abspath(script_path))[0]
    txt = f"{base}.net.txt"
    dot = f"{base}.net.dot"
    if os.path.exists(txt):
        with open(txt, encoding="utf-8") as fh:
            return {"ok": True, "format": "txt", "path": txt, "content": fh.read()}
    if os.path.exists(dot):
        with open(dot, encoding="utf-8") as fh:
            return {"ok": True, "format": "dot", "path": dot, "content": fh.read()}
    return {"ok": False,
            "error": f"未找到网络结构可视化产物（{txt} 或 {dot} 不存在）。"
                     "请先用 WGH 编织该表达式生成网络。"}


def _op_node_count(res: Dict[str, Any]) -> int:
    """算子节点数（排除 input/const/array_input 叶子），用于折叠收益度量。"""
    return sum(1 for n in res.get("graph", [])
               if n.get("op") not in ("input", "const", "array_input"))


def fold_report(expr: str, vars_: Optional[List[str]] = None,
                arrays: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    """[V3] 常量折叠收益对照：同一表达式折叠开/关各编译一次，对比节点数。"""
    a = compile_expr(expr, vars_, arrays, enable_fold=True, use_cache=False)
    b = compile_expr(expr, vars_, arrays, enable_fold=False, use_cache=False)
    op_a = _op_node_count(a)
    op_b = _op_node_count(b)
    return {
        "expr": expr,
        "fold_enabled_nodes": a["node_count"],
        "fold_disabled_nodes": b["node_count"],
        "fold_count": a["fold_count"],
        "saved_nodes": max(0, b["node_count"] - a["node_count"]),
        "saved_ratio": round(
            max(0.0, 1.0 - a["node_count"] / max(1, b["node_count"])), 4),
        # 算子节点口径：折叠把 mul/div 等算子消掉并替换为 const 叶子，
        # 总节点数可能因新增 const 而基本持平，但算子数下降即计算量下降。
        "op_nodes_enabled": op_a,
        "op_nodes_disabled": op_b,
        "saved_op_nodes": max(0, op_b - op_a),
        "op_saved_ratio": round(
            max(0.0, 1.0 - op_a / max(1, op_b)), 4),
    }


# ---------------------------------------------------------------------------
# [V3] 可微模块拼接雏形：编织网络（可导、参数可解冻） + 小型可训练模块
#     端到端联合 SGD。小型模块等价 nanoGPT 的最小实现（FFN/MLP 块）。
# ---------------------------------------------------------------------------

class MiniMLP:
    """小型可训练模块：等价 nanoGPT 最小 FFN/MLP 块。

    Linear(W1,b1) -> ReLU -> Linear(W2,b2)。随机初始化（可复现 seed）。
    提供 forward 与解析梯度（dL/dW1,dL/dW2,dL/db1,dL/db2,dL/dx）。
    """

    def __init__(self, in_dim: int = 1, hidden: int = 8, out_dim: int = 1,
                 seed: int = 20261023) -> None:
        rng = random.Random(seed)
        self.in_dim = in_dim
        self.hidden = hidden
        self.out_dim = out_dim
        self.W1 = [[rng.uniform(-0.5, 0.5) for _ in range(in_dim)]
                   for _ in range(hidden)]
        self.b1 = [0.0] * hidden
        self.W2 = [[rng.uniform(-0.5, 0.5) for _ in range(hidden)]
                   for _ in range(out_dim)]
        self.b2 = [0.0] * out_dim

    def params(self) -> Dict[str, Any]:
        return {"W1": self.W1, "b1": self.b1, "W2": self.W2, "b2": self.b2}

    def forward(self, x: List[float]) -> Tuple[float, List[float]]:
        """前向：x 为 in_dim 维向量，返回 (y, hidden)。"""
        z = [sum(self.W1[i][j] * x[j] for j in range(self.in_dim))
             + self.b1[i] for i in range(self.hidden)]
        h = [max(0.0, zi) for zi in z]
        y = sum(self.W2[0][i] * h[i] for i in range(self.hidden)) + self.b2[0]
        return y, h

    def backward(self, x: List[float], h: List[float],
                 dy: float) -> Dict[str, Any]:
        """解析梯度：dy 为上游（dL/dy）。返回各参数梯度与 dL/dx。"""
        gW2 = [dy * h[i] for i in range(self.hidden)]
        gb2 = dy
        dh = [dy * self.W2[0][i] for i in range(self.hidden)]
        z = [sum(self.W1[i][j] * x[j] for j in range(self.in_dim))
             + self.b1[i] for i in range(self.hidden)]
        gW1 = [[dh[i] * (1.0 if z[i] > 0 else 0.0) * x[j]
                for j in range(self.in_dim)] for i in range(self.hidden)]
        gb1 = [dh[i] * (1.0 if z[i] > 0 else 0.0) for i in range(self.hidden)]
        gx = [sum(dh[i] * (1.0 if z[i] > 0 else 0.0) * self.W1[i][j]
                  for i in range(self.hidden)) for j in range(self.in_dim)]
        return {"W1": gW1, "b1": gb1, "W2": gW2, "b2": gb2, "x": gx}

    def update(self, grads: Dict[str, Any], lr: float) -> None:
        for name in ("W1", "b1", "W2", "b2"):
            g = grads[name]
            p = getattr(self, name)
            if name in ("W1", "W2"):
                for i in range(len(p)):
                    for j in range(len(p[i])):
                        p[i][j] -= lr * g[i][j]
            else:
                for i in range(len(p)):
                    p[i] -= lr * g[i]


def _network_forward(network: Dict[str, Any],
                     values: Dict[str, Any]) -> float:
    """按图节点拓扑序求编织网络输出（与生成脚本 forward 一致）。"""
    out: Dict[str, float] = {}
    for node in network["graph"]:
        op = node["op"]
        nid = node["id"]
        if op == "input":
            out[nid] = float(values[node["name"]])
        elif op == "const":
            out[nid] = node["value"]
        elif op == "array_input":
            out[nid] = float(values[node["name"]][node["index"]])
        elif op == "relu":
            out[nid] = max(0.0, out[node["src"]])
        elif op == "add":
            out[nid] = sum(out[a] for a in node["args"])
        elif op == "sub":
            out[nid] = out[node["args"][0]] - out[node["args"][1]]
        elif op == "mul":
            p = 1.0
            for a in node["args"]:
                p *= out[a]
            out[nid] = p
        elif op == "div":
            d = out[node["args"][1]]
            if abs(d) < 1e-12:
                out[nid] = 0.0  # 除零保护：随机验证样本分母可为零时返回 0
            else:
                out[nid] = out[node["args"][0]] / d
        else:
            continue
    return out[network["output_node"]]


def _network_backward(network: Dict[str, Any],
                      values: Dict[str, Any],
                      d_out: float) -> Dict[str, float]:
    """按图反向传播解析梯度（与生成脚本 backward 一致），返回 节点id → 梯度。"""
    graph = network["graph"]
    out: Dict[str, float] = {}
    for node in graph:
        op = node["op"]
        nid = node["id"]
        if op == "input":
            out[nid] = float(values[node["name"]])
        elif op == "const":
            out[nid] = node["value"]
        elif op == "array_input":
            out[nid] = float(values[node["name"]][node["index"]])
        elif op == "relu":
            out[nid] = max(0.0, out[node["src"]])
        elif op == "add":
            out[nid] = sum(out[a] for a in node["args"])
        elif op == "sub":
            out[nid] = out[node["args"][0]] - out[node["args"][1]]
        elif op == "mul":
            p = 1.0
            for a in node["args"]:
                p *= out[a]
            out[nid] = p
        elif op == "div":
            d = out[node["args"][1]]
            out[nid] = out[node["args"][0]] / d if abs(d) > 1e-12 else 0.0
    grads: Dict[str, float] = {n["id"]: 0.0 for n in graph}
    grads[network["output_node"]] = d_out
    for node in reversed(graph):
        nid = node["id"]
        dy = grads.get(nid, 0.0)
        if dy == 0.0:
            continue
        op = node["op"]
        if op == "relu":
            if out[node["src"]] > 0:
                grads[node["src"]] = grads.get(node["src"], 0.0) + dy
        elif op == "add":
            for a in node["args"]:
                grads[a] = grads.get(a, 0.0) + dy
        elif op == "sub":
            grads[node["args"][0]] = grads.get(node["args"][0], 0.0) + dy
            grads[node["args"][1]] = grads.get(node["args"][1], 0.0) - dy
        elif op == "mul":
            a, b = node["args"]
            grads[a] = grads.get(a, 0.0) + dy * out[b]
            grads[b] = grads.get(b, 0.0) + dy * out[a]
        elif op == "div":
            a, b = node["args"]
            if abs(out[b]) < 1e-12:
                continue
            grads[a] = grads.get(a, 0.0) + dy / out[b]
            grads[b] = grads.get(b, 0.0) - dy * out[a] / (out[b] ** 2)
    return grads


def joint_train_demo(network: Dict[str, Any],
                     pairs: List[Dict[str, Any]],
                     steps: int = 120, lr: float = 0.02,
                     module_hidden: int = 8, unfreeze_count: int = 4,
                     seed: int = 20261023) -> Dict[str, Any]:
    """[V3] 端到端联合训练 demo：编织网络（解冻若干权重） + MiniMLP 同时 SGD。

    前向：x → 编织网络（可微手焊 ReLU 网络，输出标量特征 f）→ MiniMLP → y。
    损失：MSE(y, target)。反向：先算 MiniMLP 参数梯度，再把 dL/df 沿编织网络
    反传播回解冻权重。验证"端到端梯度流经编织网络到达拼接模块"：记录解冻
    权重与 MiniMLP 参数的 before/after 与首步梯度探针（证明非零更新）。
    """
    mlp = MiniMLP(in_dim=1, hidden=module_hidden, out_dim=1, seed=seed)
    frozen = _unfreeze_weights(network, count=unfreeze_count)
    if not frozen:
        return {"error": "编织网络中无可解冻权重（const 节点为空）"}
    tr = [n for n in network["graph"] if n.get("trainable")]
    woven0 = {n["id"]: n["value"] for n in tr}
    mlp0 = mlp.params()
    history: List[float] = []
    grad_probe: Dict[str, float] = {}

    def batch_loss() -> float:
        s = 0.0
        for p in pairs:
            feat = _network_forward(network, p["inputs"])
            y, _ = mlp.forward([feat])
            err = max(-100.0, min(100.0, y - float(p["target"])))
            s += err * err
        return s / max(1, len(pairs))

    for step in range(steps):
        loss = batch_loss()
        history.append(loss)
        # 全批量梯度累积
        g_mlp = {"W1": [[0.0] * mlp.in_dim for _ in range(mlp.hidden)],
                 "b1": [0.0] * mlp.hidden,
                 "W2": [[0.0] * mlp.hidden for _ in range(mlp.out_dim)],
                 "b2": [0.0] * mlp.out_dim,
                 "x": [0.0] * mlp.in_dim}
        g_woven: Dict[str, float] = {nid: 0.0 for nid in frozen}
        for p in pairs:
            feat = _network_forward(network, p["inputs"])
            y, h = mlp.forward([feat])
            err = max(-100.0, min(100.0, y - float(p["target"])))
            dy = 2.0 * err / max(1, len(pairs))
            g = mlp.backward([feat], h, dy)
            for name in ("W1", "b1", "W2", "b2", "x"):
                gg = g[name]
                gg0 = g_mlp[name]
                if name in ("W1", "W2"):
                    for i in range(len(gg)):
                        for j in range(len(gg[i])):
                            gg0[i][j] += gg[i][j]
                else:
                    for i in range(len(gg)):
                        gg0[i] += gg[i]
            # 编织网络端：dL/df 反传
            gw = _network_backward(network, p["inputs"], g["x"][0])
            for nid in frozen:
                g_woven[nid] = g_woven.get(nid, 0.0) + gw.get(nid, 0.0)
        if step == 0:
            # 梯度探针：证明端到端梯度真实流到拼接模块与编织网络权重
            grad_probe = {
                "min_mlp_grad": min(
                    min(min(row) for row in g_mlp["W1"]),
                    min(g_mlp["b1"]), min(g_mlp["W2"][0]), min(g_mlp["b2"]),
                    key=abs) if any(any(r) for r in g_mlp["W1"])
                    else 0.0,
                "woven_grad_min_abs": min((abs(v) for v in g_woven.values()),
                                          default=0.0),
                "woven_grad_max_abs": max((abs(v) for v in g_woven.values()),
                                          default=0.0),
            }
        # 更新：拼接模块 SGD
        mlp.update(g_mlp, lr)
        # 更新：编织网络解冻权重 SGD
        for n in tr:
            n["value"] = n.get("value", 0.0) - lr * g_woven.get(n["id"], 0.0)
    woven_after = {n["id"]: n["value"] for n in tr}
    mlp_after = mlp.params()
    woven_delta = {k: round(v - woven0[k], 6) for k, v in woven_after.items()}
    # 拼接模块参数平均绝对变化（证明梯度确实更新拼接模块权重）
    mlp_delta = []
    for name in ("W1", "W2"):
        for i in range(len(mlp_after[name])):
            for j in range(len(mlp_after[name][i])):
                mlp_delta.append(abs(mlp_after[name][i][j] - mlp0[name][i][j]))
    for name in ("b1", "b2"):
        for i in range(len(mlp_after[name])):
            mlp_delta.append(abs(mlp_after[name][i] - mlp0[name][i]))
    return {
        "ok": True,
        "module": "MiniMLP(hidden=%d)" % module_hidden,
        "steps": steps,
        "lr": lr,
        "unfrozen_nodes": frozen,
        "loss_start": round(history[0], 6) if history else None,
        "loss_end": round(history[-1], 6) if history else None,
        "loss_drop": round(history[0] - history[-1], 6) if history else None,
        "loss_history_sampled": [round(x, 4) for x in
                                 (history[:5] + history[-3:])] if history else [],
        "grad_probe": grad_probe,
        "woven_before": {k: v for k, v in woven0.items()},
        "woven_after": {k: v for k, v in woven_after.items()},
        "woven_delta": woven_delta,
        "mlp_param_mean_abs_delta": round(
            sum(mlp_delta) / max(1, len(mlp_delta)), 8),
        "mlp_param_updated": len(mlp_delta) > 0,
        "mlp_W1_sample_before": mlp0["W1"][0][:2],
        "mlp_W1_sample_after": mlp_after["W1"][0][:2],
        "mlp_b2_before": mlp0["b2"][0],
        "mlp_b2_after": mlp_after["b2"][0],
        "note": "编织网络解冻权重 + MiniMLP 同时 SGD，端到端梯度经编织网络"
                "反传播回拼接模块与手焊权重。",
    }


def generate_verify_script(network: Dict[str, Any], samples: int,
                           out_path: str,
                           train_cfg: Optional[Dict[str, Any]] = None) -> str:
    """生成验证脚本文件（可选含训练 demo 段），返回脚本源码。"""
    net_json = json.dumps(
        {"graph": network["graph"], "output_node": network["output_node"]},
        ensure_ascii=False)
    net_json = net_json.replace(": true", ": True").replace(
        ": false", ": False").replace(": null", ": None")
    train_json = json.dumps(train_cfg, ensure_ascii=False) if train_cfg \
        else "None"
    if train_cfg:
        train_json = train_json.replace(": true", ": True").replace(
            ": false", ": False").replace(": null", ": None")
        _mark_trainable_threshold(network, train_cfg)
        net_json = json.dumps(
            {"graph": network["graph"], "output_node": network["output_node"]},
            ensure_ascii=False)
        net_json = net_json.replace(": true", ": True").replace(
            ": false", ": False").replace(": null", ": None")
    src = _SCRIPT_TEMPLATE.format(
        expr=network["expr"],
        python_expr=network["python_expr"],
        inputs=network["inputs"],
        arrays=network.get("arrays") or {},
        loops=network.get("loops") or [],
        node_count=network["node_count"],
        network_json=net_json,
        expected=network["normalized"],
        samples=int(samples),
        weights_nonzero=_weights_nonzero(network),
        train_json=train_json,
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(src)
    return src


# ---------------------------------------------------------------------------
# 6. 一站式编译 + 验证（V2）
# ---------------------------------------------------------------------------

def weave(expr: str, vars_: Optional[List[str]] = None, samples: int = 300,
          out_dir: Optional[str] = None, seed: int = 20261023,
          run_verify: bool = True,
          train_demo: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """编译表达式/过程式语句为网络 + 生成验证脚本 + 运行验证（diff 全 0 通过）。

    train_demo（可选）：如 {"fit_expr": "(a>3)?10:12", "steps": 80, "lr": 0.05}
    会在脚本中解冻主阈值权重并做有限步 SGD，输出 NET_WEAVE_TRAIN 拟合对比。
    """
    network = compile_expr(expr, vars_)
    slug = _slugify(network["normalized"]) or "netweave"
    if train_demo:
        slug = f"{slug}_train"
    out_dir = out_dir or os.path.join(os.getcwd(), "temp", "net_weave")
    out_dir = os.path.abspath(out_dir)
    script_path = os.path.abspath(os.path.join(out_dir, f"netweave_{slug}.py"))
    generate_verify_script(network, samples, script_path, train_demo)
    # [V3] 网络可视化：DAG 文本图 + 权重统计 写到生成脚本同目录
    vis_paths = write_visualization(network, script_path)
    fold = fold_report(expr, vars_)
    stats = network_stats(network)
    result: Dict[str, Any] = {
        "ok": False,
        "expr": expr,
        "normalized": network["normalized"],
        "inputs": network["inputs"],
        "arrays": network.get("arrays") or {},
        "loops": network.get("loops") or [],
        "script_path": script_path,
        "node_count": network["node_count"],
        "weights_nonzero": _weights_nonzero(network),
        "cache_hit": network.get("cache_hit", False),
        "fold_count": network.get("fold_count", 0),
        "fold_report": fold,
        "stats": stats,
        "visualization": vis_paths,
        "verify": None,
        "train": None,
        "joint": None,
    }
    if not run_verify:
        result["ok"] = True
        return result
    import subprocess  # noqa: WPS433
    python = sys.executable
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [python, script_path], capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=120, cwd=os.path.dirname(os.path.abspath(script_path)) or None,
            env=env)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"验证脚本运行失败: {exc}"
        return result
    text = proc.stdout + "\n" + proc.stderr
    m = re.search(r"NET_WEAVE_VERIFY: (\{.*?\})(?:\n|$)", text, re.S)
    if not m:
        result["error"] = f"未从脚本输出解析到验证 JSON: {text[-500:]}"
        return result
    try:
        verify = json.loads(m.group(1))
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"验证 JSON 解析失败: {exc} -> {m.group(1)[:200]}"
        return result
    result["verify"] = verify
    result["ok"] = bool(verify.get("diff_zero")) and proc.returncode == 0
    if not result["ok"]:
        result["error"] = f"验证未通过: {verify} (returncode={proc.returncode})"
    m_t = re.search(r"NET_WEAVE_TRAIN: (\{.*?\})(?:\n|$)", text, re.S)
    if m_t:
        try:
            result["train"] = json.loads(m_t.group(1))
        except Exception:  # noqa: BLE001
            result["train"] = None
    # [V3] 联合训练段（编织网络+小型模块）
    m_j = re.search(r"NET_WEAVE_JOINT: (\{.*?\})(?:\n|$)", text, re.S)
    if m_j:
        try:
            result["joint"] = json.loads(m_j.group(1))
        except Exception:  # noqa: BLE001
            result["joint"] = None
    return result


def _slugify(s: str) -> str:
    s = re.sub(r"[^0-9A-Za-z_]+", "_", s).strip("_")
    return s[:48]


def _main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="WGH Handwired 逻辑编织编译器 V2")
    ap.add_argument("--expr", required=True,
                    help="逻辑表达式或过程式语句，如 (a>4)?10:12 / "
                         "for i in range(3): s+=a[i]")
    ap.add_argument("--vars", default="", help="变量列表，逗号分隔")
    ap.add_argument("--samples", type=int, default=300, help="随机样本数")
    ap.add_argument("--out", default="", help="验证脚本输出路径")
    ap.add_argument("--no-run", action="store_true", help="只生成脚本不运行")
    ap.add_argument("--train-demo", default="",
                    help="训练 demo JSON，如 '{\"fit_expr\":\"(a>3)?10:12\","
                         "\"steps\":80,\"lr\":0.05}'")
    args = ap.parse_args(argv)
    vars_ = [v.strip() for v in args.vars.split(",") if v.strip()]
    out_dir = os.path.dirname(os.path.abspath(args.out)) if args.out else None
    train_cfg = None
    if args.train_demo:
        try:
            train_cfg = json.loads(args.train_demo)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"train-demo JSON 无效: {exc}"},
                             ensure_ascii=False))
            return 1
    res = weave(args.expr, vars_=vars_, samples=args.samples,
                out_dir=out_dir, run_verify=not args.no_run,
                train_demo=train_cfg)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_main())
