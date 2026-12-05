"""计算器工具：安全的算术表达式求值。"""

from __future__ import annotations

import ast
import operator
from typing import Any

from .registry import BaseTool, ToolError
__all__ = ["CalculatorTool"]

# 允许的二元运算
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

# 允许的一元运算
_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

# 允许的比较运算（2026-10-22 FIX：支持 0<=sc<=1 区间判断等 Compare/BoolOp 形态）
_CMP_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}

# 允许的布尔运算（and/or）
_BOOL_OPS = {
    ast.And: lambda a, b: bool(a) and bool(b),
    ast.Or: lambda a, b: bool(a) or bool(b),
}

_ALLOWED_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "range": range,
    "len": len,
    "sqrt": lambda x: x ** 0.5,
    "log": __import__("math").log,
    "log10": __import__("math").log10,
    "exp": __import__("math").exp,
    "sin": __import__("math").sin,
    "cos": __import__("math").cos,
    "tan": __import__("math").tan,
    "pi": __import__("math").pi,
    "e": __import__("math").e,
}


class _SafeEval(ast.NodeVisitor):
    """基于 AST 的安全求值器，仅允许数值与准入集合函数。"""

    def visit_Expression(self, node: ast.Expression) -> Any:  # noqa: N802
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> Any:  # noqa: N802
        if isinstance(node.value, (int, float)):
            return node.value
        raise ToolError(f"不支持的常量: {node.value!r}")

    def visit_Name(self, node: ast.Name) -> Any:  # noqa: N802
        if node.id in _ALLOWED_FUNCS:
            return _ALLOWED_FUNCS[node.id]
        if node.id in ("pi", "e"):
            return _ALLOWED_FUNCS[node.id]
        raise ToolError(f"未知名称: {node.id}")

    def visit_UnaryOp(self, node: ast.UnaryOp) -> Any:  # noqa: N802
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise ToolError("不支持的一元运算")
        return op(self.visit(node.operand))

    def visit_BinOp(self, node: ast.BinOp) -> Any:  # noqa: N802
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise ToolError("不支持的二元运算")
        return op(self.visit(node.left), self.visit(node.right))

    def visit_Call(self, node: ast.Call) -> Any:  # noqa: N802
        if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
            raise ToolError("只允许调用准入集合函数")
        func = _ALLOWED_FUNCS[node.func.id]
        args = [self.visit(a) for a in node.args]
        kwargs = {kw.arg: self.visit(kw.value) for kw in node.keywords if kw.arg}
        return func(*args, **kwargs)

    def visit_Compare(self, node: ast.Compare) -> Any:  # noqa: N802
        """支持比较表达式（如 0.9 >= 0.0），可链式比较。"""
        left = self.visit(node.left)
        for op_node, comparator in zip(node.ops, node.comparators):
            op = _CMP_OPS.get(type(op_node))
            if op is None:
                raise ToolError(f"不支持的比较运算: {type(op_node).__name__}")
            right = self.visit(comparator)
            if not op(left, right):
                return False
            left = right
        return True

    def visit_BoolOp(self, node: ast.BoolOp) -> Any:  # noqa: N802
        """支持布尔运算 and/or（短路求值）。"""
        op = _BOOL_OPS.get(type(node.op))
        if op is None:
            raise ToolError(f"不支持的布尔运算: {type(node.op).__name__}")
        acc = self.visit(node.values[0])
        for v in node.values[1:]:
            acc = op(acc, self.visit(v))
        return acc

    def generic_visit(self, node: ast.AST) -> Any:  # noqa: N802
        raise ToolError(f"不支持的语法: {type(node).__name__}")


class CalculatorTool(BaseTool):
    """数学计算工具：执行四则运算与常用数学函数。"""

    name = "calculator"
    description = "执行数学计算，支持 + - * / // % ** 与 abs/round/sqrt/log/sin/cos/tan 等函数。"
    parameters = {
        "type": "object",
        "properties": {
            "expression": {
                "type": "string",
                "description": "数学表达式，如 '25 * 4 + 10'",
            }
        },
        "required": ["expression"],
    }

    def run(self, expression: str = "") -> Any:
        if not expression:
            raise ToolError("缺少 expression 参数")
        try:
            tree = ast.parse(expression, mode="eval")
        except SyntaxError as exc:
            raise ToolError(f"表达式语法错误: {exc}") from exc
        value = _SafeEval().visit(tree)
        # 避免浮点显示过长
        if isinstance(value, float):
            value = round(value, 10)
        return {"expression": expression, "result": value}
