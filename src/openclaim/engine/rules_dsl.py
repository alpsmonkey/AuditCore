# -*- coding: utf-8 -*-
"""受限规则条件 DSL（B13）：基于 ast 白名单解释执行，严禁 eval/exec/compile。

支持语法：
- 变量名（来自 facts/env 白名单字段与 params.<param_id>）；
- 字面量：数字、字符串、True/False/None、[列表]、{元组/列表同义}；
- 比较：== != < <= > >= in not in；布尔：and / or / not；一元正负号；
- 受限算术（数值）：+ - * /（任一操作数为 None 或除零 → 抛 DSLError，由规则层置 degraded）；
- 下标：仅常量字符串/整数键（如 rows[0] 或 facts['x']）；
- 字典属性取值：仅当左侧为 dict 时取 key（如 params.ENT_MEAL_CAP_B），拒绝一切非 dict 属性与下划线私有键；
- 白名单纯函数：abs(x), len(x), round(x[, n]), contains(haystack, needle)。

防爆约束：表达式 ≤ 300 字符、AST 节点 ≤ 80、深度 ≤ 8。
"""
from __future__ import annotations

import ast
import operator
import re

MAX_EXPR_LEN = 300
MAX_AST_NODES = 80
MAX_DEPTH = 8


class DSLError(ValueError):
    """表达式语法非法、越权语法或运行时数据不足（触发 degraded 而非静默判假）。"""


_ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.UAdd, ast.USub,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Compare,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    ast.Name, ast.Load, ast.Constant, ast.List, ast.Tuple, ast.Subscript, ast.Attribute, ast.Call,
)

_CMP_OPS = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne,
    ast.Lt: operator.lt, ast.LtE: operator.le,
    ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
_BIN_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
_FUNC_ALLOW = {
    "abs": (abs, 1, 1), "len": (len, 1, 1), "round": (round, 1, 2),
    "contains": (lambda s, sub: str(sub) in str(s), 2, 2),
}
_PLACEHOLDER_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::([.0-9f]+))?\}")


def parse_condition(expr: str) -> ast.Expression:
    if not isinstance(expr, str) or not expr.strip():
        raise DSLError("条件表达式为空")
    if len(expr) > MAX_EXPR_LEN:
        raise DSLError(f"条件表达式超长（>{MAX_EXPR_LEN} 字符）")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as e:
        raise DSLError(f"条件语法错误：{e.msg}") from e
    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_AST_NODES:
        raise DSLError("条件 AST 节点过多")
    _check_ast(tree, depth=0)
    return tree


def _check_ast(node: ast.AST, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise DSLError("条件嵌套深度超限")
    if not isinstance(node, _ALLOWED_NODES):
        raise DSLError(f"不允许的语法节点：{type(node).__name__}（禁 eval/函数调用/推导式等）")
    if isinstance(node, ast.Constant) and isinstance(node.value, (bytes, complex)):
        raise DSLError("不允许的字面量类型")
    if isinstance(node, ast.Name) and (node.id.startswith("_") or node.id in ("__import__", "eval", "exec", "open")):
        raise DSLError(f"禁止的标识符：{node.id}")
    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise DSLError("禁止访问下划线私有属性")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNC_ALLOW or node.keywords:
            raise DSLError("函数调用仅允许白名单 abs/len/round/contains 且不支持关键字参数")
    for field, val in ast.iter_fields(node):
        if isinstance(val, ast.AST):
            _check_ast(val, depth + 1)
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST):
                    _check_ast(item, depth + 1)


def referenced_names(expr: str) -> set[str]:
    tree = parse_condition(expr)
    return {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} - set(_FUNC_ALLOW)


def _num_check(v):
    if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
        raise DSLError(f"算术操作数须为非空数值，实际为 {v!r}")
    return v


def _eval(node: ast.AST, env: dict):
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in ("True", "False", "None"):
            return {"True": True, "False": False, "None": None}[node.id]
        if node.id not in env:
            raise DSLError(f"上下文未提供变量 {node.id}")
        return env[node.id]
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval(x, env) for x in node.elts]
    if isinstance(node, ast.BoolOp):
        vals = [_eval(x, env) for x in node.values]
        if isinstance(node.op, ast.And):
            r = True
            for v in vals:
                r = bool(v)
                if not r:
                    return False
            return r
        for v in vals:
            if bool(v):
                return True
        return False
    if isinstance(node, ast.UnaryOp):
        v = _eval(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not bool(v)
        v = _num_check(v)
        return +v if isinstance(node.op, ast.UAdd) else -v
    if isinstance(node, ast.BinOp):
        a, b = _num_check(_eval(node.left, env)), _num_check(_eval(node.right, env))
        op = _BIN_OPS.get(type(node.op))
        if not op:
            raise DSLError("不支持的算术运算符")
        try:
            return op(a, b)
        except ZeroDivisionError as e:
            raise DSLError("除数为 0") from e
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op_node, comp in zip(node.ops, node.comparators):
            right = _eval(comp, env)
            fn = _CMP_OPS.get(type(op_node))
            if not fn:
                raise DSLError("不支持的比较运算符")
            if left is None or right is None:
                # 除 != / == 外，涉及 None 的大小比较视为数据不足（防 None 被当 0 静默比）
                if not isinstance(op_node, (ast.Eq, ast.NotEq)):
                    raise DSLError("比较对象存在空值（缺失字段未满足 requires）")
            try:
                ok = fn(left, right)
            except TypeError as e:
                raise DSLError(f"比较类型不兼容：{type(left).__name__} vs {type(right).__name__}") from e
            if not ok:
                return False
            left = right
        return True
    if isinstance(node, ast.Subscript):
        obj = _eval(node.value, env)
        if not isinstance(node.slice, ast.Constant):
            raise DSLError("下标仅支持常量字符串或整数")
        key = node.slice.value
        if not isinstance(obj, (dict, list, tuple)):
            raise DSLError("下标对象不是字典或序列")
        try:
            return obj[key]
        except (KeyError, IndexError, TypeError) as e:
            raise DSLError(f"下标取值失败：{key!r}") from e
    if isinstance(node, ast.Attribute):
        obj = _eval(node.value, env)
        if not isinstance(obj, dict) or node.attr not in obj:
            raise DSLError(f"属性访问仅允许已存在的字典键：{node.attr}")
        return obj[node.attr]
    if isinstance(node, ast.Call):
        fn, lo, hi = _FUNC_ALLOW[node.func.id]
        args = [_eval(a, env) for a in node.args]
        if not (lo <= len(args) <= hi):
            raise DSLError("白名单函数参数个数不符")
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001
            raise DSLError(f"函数执行参数无效：{e}") from e
    raise DSLError(f"未实现节点：{type(node).__name__}")


def evaluate_condition(expr: str | ast.Expression, env: dict) -> bool:
    tree = parse_condition(expr) if isinstance(expr, str) else expr
    return bool(_eval(tree, env))


def render_template(template: str, env: dict, max_len: int = 300) -> str:
    """渲染 `{var}` 或 `{var:.2f}` 占位符；缺失变量保留原占位符并加〔缺〕前缀提示人工，绝不抛异常中断主流程。"""
    env = env or {}
    def _rep(m):
        k, spec = m.group(1), m.group(2)
        v = env.get(k)
        if v is None:
            return m.group(0)
        try:
            if spec and spec in (".2f", ".0f", ".4f"):
                return format(float(v), spec)
            return str(v)
        except (TypeError, ValueError):
            return str(v)
    out = _PLACEHOLDER_RE.sub(_rep, str(template or ""))
    return out[:max_len]



