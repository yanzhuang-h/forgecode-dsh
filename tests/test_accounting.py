"""Synthetic spans and arbitrary rates, independent of any provider or checkout."""

from copy import deepcopy

import pytest

from forgecode_dsh.accounting import estimate_cost, summarize


def span(kind, start, duration, name=None, status="ok", **more):
    return {
        "kind": kind,
        "name": name or kind,
        "status": status,
        "start_ms": start,
        "duration_ms": duration,
        **more,
    }


def test_overlap_is_removed_per_category_across_unordered_spans():
    spans = [
        span("runtime", 0, 12, "start"),
        span("agent", 0, 900),
        span("runtime", 200, 1, "reuse"),
        span("step", 10, 160),
        span("model", 20, 30, "message", usage={"inputTokens": 2}),
        span("model", 10, 20, "attempt", "error"),
        span("tool", 120, 70, "read", tool_id=2),
        span("tool", 55, 50, "glob", "error", tool_id=1),
        span("tool", 80, 70, "read", tool_id=3),
        span("tool", 140, 10, "edit", tool_id=4),
        span("approval", 97, 13, "edit", "rejected"),
        span("approval", 90, 10, "edit", "allowed-once"),
        span("approval", 170, 2, "write", "timeout"),
        span("pytest", 210, 10),
        span("pytest", 225, 25),
    ]
    original = deepcopy(spans)
    assert summarize(spans) == {
        "messages": 1,
        "model_attempts": 1,
        "steps": 1,
        "tool_calls": 4,
        "tool_errors": 1,
        "approvals": 3,
        "denied": 1,
        "approval_ms": 22,
        "tool_ms": 135,
        "model_ms": 40,
        "pytest_ms": 35,
        "startup_ms": 13,
        "usage": {"inputTokens": 2},
    }
    assert spans == original


@pytest.mark.parametrize("start,duration", [(1, None), (1, True), (None, 3), (5, -1)])
def test_missing_or_invalid_timing_leaves_only_its_category_unknown(start, duration):
    summary = summarize(
        [
            span("tool", 3, 13),
            span("tool", start, duration, status="incomplete"),
            span("model", 50, 0, "message"),
        ]
    )
    assert summary["tool_calls"] == 2 and not summary["tool_errors"]
    assert summary["tool_ms"] is None
    assert summary["approval_ms"] == summary["model_ms"] == 0
    assert summary["usage"] is None


def test_partial_reports_keep_only_complete_usage_fields_and_exact_zeros():
    first = {"inputTokens": 0, "outputTokens": 10, "reasoningTokens": 5, "other": 1}
    second = {"inputTokens": 0, "outputTokens": 40, "other": 2}
    rows = [
        span("model", 4, 3, "message", usage=first),
        span("model", 17, None, "message", usage=second),
        span("model", 2, 2, "attempt", usage=first),
    ]
    assert summarize(rows)["usage"] == {"inputTokens": 0, "outputTokens": 50}
    assert summarize(rows + [span("model", 9, 2, "message")])["usage"] is None
    assert summarize([])["usage"] is None


def priced(usage, **kwargs):
    return estimate_cost({"usage": usage}, input_rate="2.2", output_rate="6", **kwargs)


def test_separate_cache_buckets_and_reasoning_is_an_output_subset():
    usage = {
        "inputTokens": 120,
        "outputTokens": 24,
        "reasoningTokens": 18,
        "cacheReadTokens": 30,
        "cacheWriteTokens": 2,
        "totalTokens": 176,
    }
    assert priced(usage, cache_read_rate="0.2", cache_write_rate="4") == "0.000422"
    assert priced(usage, cache_read_rate="0.2") is None
    assert priced(usage, cache_write_rate="4") is None
    del usage["totalTokens"]
    assert priced(usage, cache_read_rate="0.2", cache_write_rate="4") == "0.000422"


def test_missing_cache_can_only_be_zero_when_proven_by_total():
    sample = {"inputTokens": 2, "outputTokens": 4}
    assert priced(sample) is None
    assert priced({**sample, "totalTokens": 6}) == "0.0000284"
    assert priced({**sample, "totalTokens": 10}) is None
    assert priced({**sample, "totalTokens": 3}) is None
    assert priced({**sample, "totalTokens": 6, "cacheReadTokens": 1}) is None
    assert priced({"inputTokens": 0, "outputTokens": 0, "totalTokens": 0}) == "0"


def test_uncounted_attempts_and_unknown_usage_cannot_be_quoted_as_full_cost():
    rows = [
        span(
            "model", 5, 5, "message", usage={"inputTokens": 1, "outputTokens": 1, "totalTokens": 2}
        ),
        span("model", 2, 3, "attempt", "error"),
    ]
    summary = summarize(rows)
    assert summary["usage"]["totalTokens"] == 2
    assert estimate_cost(summary, input_rate="1", output_rate="2") is None
    assert priced(None) is None
    assert (
        priced({"inputTokens": 1, "outputTokens": 2, "totalTokens": 3, "reasoningTokens": 3})
        is None
    )
    assert estimate_cost({"usage": summary["usage"]}, input_rate=None, output_rate="1") is None
    assert priced({"inputTokens": True, "outputTokens": 1, "totalTokens": 2}) is None
    assert priced({"inputTokens": 1, "totalTokens": 2}) is None


@pytest.mark.parametrize("rate", ["NaN", "-1", "Infinity", "-Infinity", "not-a-rate", "1e9999999"])
def test_validate_all_supplied_rates_even_for_missing_usage(rate):
    with pytest.raises(ValueError):
        priced(None, cache_read_rate=rate)


def test_precision_does_not_depend_on_float_rounding():
    usage = {"inputTokens": 1, "outputTokens": 0, "totalTokens": 1}
    rate = "0.123456789012345678901234567899"
    assert (
        estimate_cost({"usage": usage}, input_rate=rate, output_rate="0") == "0.000000" + rate[2:]
    )
