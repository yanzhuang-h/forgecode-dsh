"""Trace-local timing and optional estimates for the pinned dsh token format."""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext

from .metrics import _count, _usage


def _covered_ms(spans: list[dict]) -> int | None:
    """Length of the union. An open interval leaves the total unknown."""
    intervals = []
    for row in spans:
        start, duration = row.get("start_ms"), row.get("duration_ms")
        if not _count(start) or not _count(duration):
            return None
        intervals.append((start, start + duration))
    total = right = 0
    for start, end in sorted(intervals):
        total += max(0, end - max(start, right))
        right = max(right, end)
    return total


def summarize(spans: list[dict]) -> dict:
    """Overlap is removed within each category only. Approval can overlap tool time."""
    groups = defaultdict(list)
    for span in spans:
        if isinstance(span, dict) and isinstance(span.get("kind"), str):
            groups[span["kind"]].append(span)

    models, tools, approvals = groups["model"], groups["tool"], groups["approval"]
    messages = [m for m in models if m.get("name") == "message"]
    samples = [m["usage"] if isinstance(m.get("usage"), dict) else {} for m in messages]
    return {
        "messages": len(messages),
        "model_attempts": sum(m.get("name") == "attempt" for m in models),
        "steps": len(groups["step"]),
        "tool_calls": len(tools),
        "tool_errors": sum(t.get("status") == "error" for t in tools),
        "approvals": len(approvals),
        "denied": sum(a.get("status") == "rejected" for a in approvals),
        "approval_ms": _covered_ms(approvals),
        "tool_ms": _covered_ms(tools),
        "model_ms": _covered_ms(models),
        "pytest_ms": _covered_ms(groups["pytest"]),
        "startup_ms": _covered_ms(groups["runtime"]),
        "usage": _usage(samples),
    }


def _rate(value: str | None) -> Decimal | None:
    if value is None:
        return None
    try:
        rate = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Expected a decimal rate per million tokens.") from exc
    if not rate.is_finite() or rate < 0:
        raise ValueError("Rates must be finite and nonnegative.")
    # Bound fixed-point output even for a malformed CLI argument such as 1e999999.
    if abs(rate.adjusted()) > 100 or len(rate.as_tuple().digits) > 100:
        raise ValueError("Rate exceeds supported precision or scale.")
    return rate


def estimate_cost(
    summary: dict, *, input_rate, output_rate, cache_read_rate=None, cache_write_rate=None
) -> str | None:
    """Price known message usage at user-supplied rates per million, in a single currency.

    dsh TokenUsage reports uncached input and two separate cache buckets.
    Reasoning is a subset of output. Uncommitted attempts can incur additional cost.
    """
    rates = [_rate(r) for r in (input_rate, output_rate, cache_read_rate, cache_write_rate)]
    usage = summary.get("usage")
    if None in rates[:2] or not isinstance(usage, dict) or summary.get("model_attempts"):
        return None
    fields = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheWriteTokens")
    if any(
        key in usage and not _count(usage[key])
        for key in (*fields, "totalTokens", "reasoningTokens")
    ):
        return None
    if "inputTokens" not in usage or "outputTokens" not in usage:
        return None
    if usage.get("reasoningTokens", 0) > usage["outputTokens"]:
        return None
    counts = [usage.get(key, 0) for key in fields]
    # Only treat omitted cache counters as zero when an exact total proves it.
    if "totalTokens" in usage:
        if sum(counts) != usage["totalTokens"]:
            return None
    elif not all(key in usage for key in fields):
        return None

    with localcontext() as ctx:
        ctx.prec = 340  # Supports the allowed rate scales and dsh safe-integer counts.
        amount = Decimal(0)
        for count, rate in zip(counts, rates, strict=True):
            if count:
                if rate is None:
                    return None
                amount += count * rate
        return format((amount / 1_000_000).normalize(), "f")
