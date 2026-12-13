"""Offline checks for the text-only preview and its synthetic benchmark."""

import json
from itertools import chain, repeat

import pytest

from forgecode_dsh.benchmark import run_benchmark
from forgecode_dsh.preview import estimate, head_tail, preview


def test_short_log_is_verbatim():
    assert preview([]) == ""
    log = "ERROR abc\nE   assert False\n1 failed in 0.04s\n"
    assert preview(iter(log.splitlines(keepends=True))) == log


def test_unknown_format_keeps_both_ends():
    log = ["first\n", "INFO example.py:12: sample\n", "ERROR generic\n", "x" * 50_000, "last\n"]
    text = preview(iter(log), budget=24)
    assert text == head_tail(log, 24)
    assert text.startswith("first") and text.endswith("last\n")
    assert estimate(text) <= 24


def test_each_kind_gets_space_and_repetitions_collapse():
    log = chain(
        repeat("E   assert 2 == 4\n", 2000),
        (f"E   assert {i} == 0\n" for i in range(50)),
        [
            "tests/test_math.py:15: in test_sum\n",
            "E   AssertionError: unexpected result\n",
            "\033[31mFAILED\033[0m tests/test_math.py::test_sum\n",
            "=== 1 failed, 2 passed in 0.03s ===\n",
        ],
    )
    text = preview(log, 70)
    assert estimate(text) <= 70
    assert "[x2000] E   assert 2 == 4" in text
    assert text.count("assert 2 == 4") == 1
    assert "tests/test_math.py:15" in text
    assert "AssertionError: unexpected result" in text
    assert "FAILED tests/test_math.py::test_sum" in text
    assert text.endswith("=== 1 failed, 2 passed in 0.03s ===")
    assert "exit code" not in text


def test_unicode_uses_utf16_units_even_for_large_single_lines():
    assert estimate("中文🐍") == 5
    assert estimate("🐍🐍🐍") == 6
    log = ["🐍" * 50_000, "E   assert '一' == '二'\n", "1 failed in 0.01s\n"]
    for budget in range(5, 60):
        for render in (preview, head_tail):
            text = render(log, budget)
            assert estimate(text) <= budget
            assert "\ufffd" not in text


@pytest.mark.parametrize("budget", [4, 0, -1, 50.5, True])
def test_invalid_budget(budget):
    with pytest.raises(ValueError):
        preview([], budget)


def test_four_position_probe():
    result = run_benchmark()
    assert json.loads(json.dumps(result)) == result
    assert result["lines"] == 50_000
    assert result["head_tail"]["hit_rate"] == 0.25
    assert result["pytest"]["hit_rate"] == 1
    assert len(result["cases"]) == 8
    assert all(row["estimated_tokens"] <= result["budget"] for row in result["cases"])
