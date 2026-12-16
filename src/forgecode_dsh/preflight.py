"""Static review of a proposed Python regression before requesting a write.

Runs as an isolated stdlib-only script. Output is a single code; source, paths
and parser diagnostics stay out of the tool response. This heuristic cannot
prove a test correct or safe to execute.
"""

import ast
import sys
import warnings

_MAX_BYTES = 64 * 1024
_MAX_DEPTH = 128
_COMPARISONS = {
    "assertEqual",
    "assertNotEqual",
    "assertAlmostEqual",
    "assertNotAlmostEqual",
    "assertLess",
    "assertLessEqual",
    "assertGreater",
    "assertGreaterEqual",
}
_ASSERTIONS = _COMPARISONS | {
    "assertTrue",
    "assertFalse",
    "assertIs",
    "assertIsNot",
    "assertIsNone",
    "assertIsNotNone",
    "assertIn",
    "assertNotIn",
    "assertIsInstance",
    "assertNotIsInstance",
    "assertRaises",
    "assertRaisesRegex",
    "assertWarns",
    "assertWarnsRegex",
    "assertRegex",
    "assertNotRegex",
    "assertCountEqual",
    "assertListEqual",
    "assertDictEqual",
    "assertTupleEqual",
    "assertSetEqual",
    "assertSequenceEqual",
}


def _large_literal(expr: ast.AST) -> bool:
    # Check only direct operands. A large input to f(), or a calculation
    # such as (upper_bound // divisor), is not a literal expected value.
    while isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
        expr = expr.operand
    return isinstance(expr, ast.Constant) and type(expr.value) is int and abs(expr.value) >= 1 << 53


def _inspect(tree: ast.Module) -> str:
    found = False
    pending = [(tree, 0, False)]
    while pending:
        node, depth, in_assert = pending.pop()
        if depth > _MAX_DEPTH:
            return "invalid"
        if isinstance(node, ast.Assert):
            found = True
            # A failure message need not follow the expected-value convention.
            pending.append((node.test, depth + 1, True))
            continue
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if (
                method in ("raises", "warns")
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "pytest"
            ):
                found = True
            if method in _ASSERTIONS:
                found = True
                if method in _COMPARISONS:
                    operands = node.args[:2] + [
                        kw.value for kw in node.keywords if kw.arg in ("first", "second")
                    ]
                    if any(map(_large_literal, operands)):
                        return "large_expected"
                in_assert = method in ("assertTrue", "assertFalse")
        if in_assert and isinstance(node, ast.Compare):
            if _large_literal(node.left) or any(map(_large_literal, node.comparators)):
                return "large_expected"
        pending.extend((child, depth + 1, in_assert) for child in ast.iter_child_nodes(node))
    return "ok" if found else "no_assert"


def check(source: str) -> str:
    """Classify source without importing it, evaluating it or inspecting project files."""
    if not isinstance(source, str):
        return "invalid"
    try:
        if len(source) > _MAX_BYTES or len(source.encode("utf-8")) > _MAX_BYTES:
            return "too_large"
        with warnings.catch_warnings():
            # Even a syntax warning can include a line of the proposed source.
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
        return _inspect(tree)
    except SyntaxError:
        return "syntax"
    except (ValueError, RecursionError, OverflowError, MemoryError):
        return "invalid"


def main() -> str:
    try:
        data = sys.stdin.buffer.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            return "too_large"
        return check(data.decode("utf-8"))
    except (UnicodeError, OSError):
        return "invalid"


if __name__ == "__main__":
    sys.stdout.write(main())
