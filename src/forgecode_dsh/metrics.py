"""Project dsh events onto numeric, content-free turn metrics."""

_TOKEN_FIELDS = (
    "inputTokens",
    "outputTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "reasoningTokens",
    "totalTokens",
)


def _count(value: object) -> bool:
    return type(value) is int and value >= 0


def _usage(samples: list[dict]) -> dict | None:
    """Sum only counters reported by every assistant message, preserving real zeros."""
    if not samples:
        return None
    totals = {}
    for name in _TOKEN_FIELDS:
        if all(_count(sample.get(name)) for sample in samples):
            totals[name] = sum(sample[name] for sample in samples)
    return totals or None


def metrics(events: list[dict], approvals: list[dict]) -> dict:
    """Summarize one dsh stream. Step wall time includes any concurrent tools and approvals.

    Usage covers assistant/message only. An assistant/attempt has no committed
    message and is counted separately. Neither value represents a provider bill.
    """
    starts = {}
    spans = {}
    samples = []
    calls = errors = attempts = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        data = event.get("data")
        if not isinstance(data, dict):
            data = {}
        turn, step = data.get("turn"), data.get("step")
        key = (turn, step) if _count(turn) and _count(step) else None
        span = spans.get(key)

        if kind == "step/start" and key is not None and span is None:
            starts[key] = event.get("time")
            spans[key] = {
                "turn": turn,
                "step": step,
                "elapsed_ms": None,
                "tool_calls": 0,
                "tool_errors": 0,
            }
        elif kind == "step/end" and span is not None:
            start, end = starts[key], event.get("time")
            if _count(start) and _count(end) and end >= start:
                span["elapsed_ms"] = end - start
        elif kind == "assistant/message":
            usage = data.get("usage")
            samples.append(usage if isinstance(usage, dict) else {})
        elif kind == "assistant/attempt":
            attempts += 1
        elif kind == "tool/call":
            calls += 1
            if span is not None:
                span["tool_calls"] += 1
        elif kind == "tool/result":
            message = data.get("message")
            if data.get("error") or (isinstance(message, dict) and message.get("isError")):
                errors += 1
                if span is not None:
                    span["tool_errors"] += 1

    return {
        "steps": len(spans),
        "step_spans": list(spans.values()),
        "tool_calls": calls,
        "tool_errors": errors,
        "attempts_without_message": attempts,
        "approval_wait_ms": sum(
            row["wait_ms"]
            for row in approvals
            if isinstance(row, dict) and _count(row.get("wait_ms"))
        ),
        "usage": _usage(samples),
    }
