"""Pre-write checks for synthetic Python test proposals. No model calls."""

import subprocess
import sys
from pathlib import Path

import pytest

from forgecode_dsh import preflight


@pytest.mark.parametrize(
    "statement",
    [
        "assert f(9_223_372_036_854_775_807) == q",
        "assert f(x) == 9_007_199_254_740_991",
        "assert -9_007_199_254_740_991 == f(x)",
        "assert f(x) == (9223372036854775807 // 1000) + 1",
        "assert f(x) == 2**63 - 1",
        "assert f(x) == '9223372036854776'",
        "assert f(x), 9223372036854776",
        "assert f(x) == 42  # 9_223_372_036_854_776",
        "if x == 9223372036854776:\n        assert f(x) == 0",
        "self.assertEqual(f(9_223_372_036_854_775_807), q)",
        "self.assertRaises(ValueError, f, 9_223_372_036_854_775_807)",
        "with self.assertRaises(ValueError):\n        f(x)",
        "self.assertAlmostEqual(f(x), 1.2)",
        "self.assertIsNone(f(x))",
        "with pytest.raises(ValueError):\n        f(x)",
        "with pytest.warns(UserWarning):\n        f(x)",
    ],
)
def test_inputs_derived_values_and_small_constants_are_allowed(statement):
    assert preflight.check("def test_case():\n    " + statement) == "ok"


@pytest.mark.parametrize(
    "statement",
    [
        "assert f(high - 807) == 9223372036854776",
        "assert f(high - 808) == 9_223_372_036_854_776",
        "assert 9_007_199_254_740_992 == f(x)",
        "assert f(x) != -9_007_199_254_740_992",
        "assert f(x) <= +0x20_0000_0000_0000",
        "assert f(x) == --9223372036854776",
        "assert 1 <= f(x) < 9223372036854776",
        "assert valid and f(x) == 9223372036854776",
        "self.assertEqual(9223372036854776, actual)",
        "self.assertEqual(first=actual, second=9223372036854776)",
        "self.assertTrue(f(x) == 9223372036854776)",
    ],
)
def test_large_integer_operands_need_independent_derivation(statement):
    proposal = "def test_case():\n    assert f(0) == 0\n    " + statement
    assert preflight.check(proposal) == "large_expected"


@pytest.mark.parametrize(
    ("source", "status"),
    [
        ("", "no_assert"),
        ("# assert tricky\nprint('assert x')", "no_assert"),
        ("def test_case():\n    pass", "no_assert"),
        ("self.assertive_message(x)", "no_assert"),
        ("assert (", "syntax"),
        ("assert x\x00", "syntax"),
        ("assert \ud800", "invalid"),
        ("assert " + "+ " * 130 + "1", "invalid"),
        ("assert " + "x+" * 12000 + "1", "invalid"),
        ("assert x\n#" + "a" * 65526, "ok"),
        ("assert x\n#" + "a" * 65527, "too_large"),
        ("assert x\n#" + "你" * 22000, "too_large"),
    ],
)
def test_invalid_or_incomplete_source(source, status):
    assert preflight.check(source) == status


@pytest.mark.parametrize(
    ("source", "status"),
    [
        (b"assert True", b"ok"),
        (b"assert '\\q' == 'PRIVATE'", b"ok"),
        (b"assert PRIVATE(", b"syntax"),
        (b"assert f('PRIVATE') == 9223372036854776", b"large_expected"),
        (b"# PRIVATE", b"no_assert"),
        (b"\xffPRIVATE", b"invalid"),
        (b"#" * 65536 + b"\xff", b"too_large"),
    ],
)
def test_cli_outputs_only_a_code(source, status, tmp_path):
    proposal = b"open('sentinel', 'w').close()\n" + source
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", str(Path(preflight.__file__).resolve())],
        input=proposal,
        cwd=tmp_path,
        capture_output=True,
        check=True,
        timeout=5,
    )
    assert result.stdout == status
    assert result.stderr == b""
    assert not (tmp_path / "sentinel").exists()
