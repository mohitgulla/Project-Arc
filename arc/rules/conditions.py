"""Safe evaluator for trigger conditions in ``config/routines.yaml``.

Conditions are tiny boolean expressions such as
``new_candidates > 0 and session == 'open'``. They are parsed with :mod:`ast`
and only a whitelist of nodes is allowed: names, literals, comparisons,
``and``/``or``/``not`` and unary minus. No calls, attributes, subscripts or
``eval``. Unknown names evaluate to ``None`` so a condition on a metric a job
did not report is simply false (``None > 0`` is treated as false).

Entry/exit rules (:mod:`arc.rules`) use the same expressions with two differences:
:func:`numeric_condition_names` accepts only comparisons of numbers, and
:func:`evaluate_known` answers ``None`` (unknown) when a missing value decides the result.
"""

from __future__ import annotations

import ast
import math
import operator
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

_CMP = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
}


class ConditionError(ValueError):
    """A trigger condition is not a supported expression."""


def parse_condition(expr: str) -> ast.Expression:
    """Parse and whitelist-check *expr*; raise :class:`ConditionError` if unsafe."""
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        msg = f"invalid condition {expr!r}: {exc.msg}"
        raise ConditionError(msg) from None
    for node in ast.walk(tree):
        if not isinstance(
            node,
            (
                ast.Expression,
                ast.BoolOp,
                ast.And,
                ast.Or,
                ast.UnaryOp,
                ast.Not,
                ast.USub,
                ast.Compare,
                ast.Name,
                ast.Load,
                ast.Constant,
                ast.Tuple,
                ast.List,
                *_CMP,
            ),
        ):
            msg = f"unsupported syntax {type(node).__name__} in condition {expr!r}"
            raise ConditionError(msg)
    return tree


def _eval(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_eval(e, env) for e in node.elts)
    if isinstance(node, ast.BoolOp):
        values = (_eval(v, env) for v in node.values)
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp):
        val = _eval(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not val
        return -val if val is not None else None
    if isinstance(node, ast.Compare):
        left = _eval(node.left, env)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, env)
            try:
                ok = _CMP[type(op)](left, right)
            except TypeError:  # e.g. None > 0 when a metric is missing
                return False
            if not ok:
                return False
            left = right
        return True
    msg = f"unsupported node {type(node).__name__}"  # pragma: no cover - parse whitelists
    raise ConditionError(msg)


def evaluate_condition(expr: str | None, env: Mapping[str, Any]) -> bool:
    """Evaluate *expr* against *env*. ``None``/empty means always true."""
    if not expr:
        return True
    return bool(_eval(parse_condition(expr), env))


def numeric_condition_names(expr: str) -> frozenset[str]:
    """The names *expr* compares; raise unless it is comparisons of numbers and names.

    Rejects what :func:`evaluate_condition` would quietly read as true or false: a bare
    name, a string constant, an expression without any name.
    """
    names: set[str] = set()

    def operand(node: ast.AST, *, container: bool = False) -> None:
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            operand(node.operand)
        elif container and isinstance(node, (ast.Tuple, ast.List)):
            for e in node.elts:
                operand(e)
        elif not (
            isinstance(node, ast.Constant)
            and type(node.value) in (int, float)
            and math.isfinite(node.value)
        ):
            msg = f"only names and finite numbers can be compared in condition {expr!r}"
            raise ConditionError(msg)

    def boolean(node: ast.AST) -> None:
        if isinstance(node, ast.BoolOp):
            for v in node.values:
                boolean(v)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            boolean(node.operand)
        elif isinstance(node, ast.Compare):
            operand(node.left)
            for op, right in zip(node.ops, node.comparators, strict=True):
                is_in = isinstance(op, (ast.In, ast.NotIn))
                if is_in and not isinstance(right, (ast.Tuple, ast.List)):
                    msg = f"'in' needs a list of numbers in condition {expr!r}"
                    raise ConditionError(msg)
                operand(right, container=is_in)
        else:
            msg = f"condition {expr!r} is not a comparison"
            raise ConditionError(msg)

    boolean(parse_condition(expr).body)
    if not names:
        msg = f"condition {expr!r} reads no input"
        raise ConditionError(msg)
    return frozenset(names)


def all_known(values: Iterable[bool | None]) -> bool | None:
    """Three-valued ``and``: one false decides it, else one unknown leaves it unknown."""
    seen = list(values)
    return False if False in seen else None if None in seen else True


def any_known(values: Iterable[bool | None]) -> bool | None:
    """Three-valued ``or``: one true decides it, else one unknown leaves it unknown."""
    seen = list(values)
    return True if True in seen else None if None in seen else False


def _compare_known(op: ast.cmpop, a: Any, b: Any) -> bool | None:
    if a is None or b is None or (isinstance(b, tuple) and None in b):
        return None
    return bool(_CMP[type(op)](a, b))


def _eval_known(node: ast.AST, env: Mapping[str, float | None]) -> bool | None:
    if isinstance(node, ast.BoolOp):
        combine = all_known if isinstance(node.op, ast.And) else any_known
        return combine(_eval_known(v, env) for v in node.values)
    if isinstance(node, ast.UnaryOp):  # ``not``: the only unary allowed around a comparison
        val = _eval_known(node.operand, env)
        return None if val is None else not val
    if isinstance(node, ast.Compare):
        values = [_eval(n, env) for n in (node.left, *node.comparators)]
        return all_known(
            _compare_known(op, a, b)
            for op, a, b in zip(node.ops, values[:-1], values[1:], strict=True)
        )
    msg = f"unsupported node {type(node).__name__}"  # pragma: no cover - checked before
    raise ConditionError(msg)


def evaluate_known(expr: str, env: Mapping[str, float | None]) -> bool | None:
    """Evaluate a numeric condition; ``None`` when a missing value decides the result."""
    numeric_condition_names(expr)
    return _eval_known(parse_condition(expr).body, env)
