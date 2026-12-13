"""Raw dsh event fixtures for the content-free metrics projection."""

import json

from forgecode_dsh.metrics import metrics


def _event(kind, time, turn=0, step=0, **data):
    return {"type": kind, "time": time, "data": {"turn": turn, "step": step, **data}}


def test_parallel_calls_do_not_add_to_wall_time():
    events = [
        _event("step/start", 100),
        _event("assistant/attempt", 110, stream=["private"]),
        _event("assistant/message", 115, usage={"inputTokens": 30, "outputTokens": 4}),
        _event("tool/call", 120, callId="a", arguments="private"),
        _event("tool/call", 125, callId="b", arguments="private"),
        _event("tool/result", 180, message={"toolCallId": "b", "isError": False}),
        _event(
            "tool/result",
            195,
            message={"toolCallId": "a", "isError": True},
            error={"reason": "private"},
        ),
        _event("step/end", 200),
    ]
    result = metrics(events, [{"call_id": "a", "wait_ms": 6}, {"call_id": "b", "wait_ms": 11}])
    assert result == {
        "steps": 1,
        "step_spans": [
            {"turn": 0, "step": 0, "elapsed_ms": 100, "tool_calls": 2, "tool_errors": 1}
        ],
        "tool_calls": 2,
        "tool_errors": 1,
        "attempts_without_message": 1,
        "approval_wait_ms": 17,
        "usage": {"inputTokens": 30, "outputTokens": 4},
    }


def test_steps_are_scoped_to_turn_and_incomplete_timings_stay_unknown():
    events = [
        _event("step/end", 10, turn=0),
        _event("step/start", 20, turn=1),
        _event("step/end", 20, turn=1),
        _event("step/start", 30, turn=2),
        _event("step/end", 29, turn=2),
        _event("step/start", 40, turn=3),
        _event("tool/result", 42, turn=3, error={"code": "error"}),
    ]
    result = metrics(events, [])
    assert result["steps"] == 3
    assert [span["elapsed_ms"] for span in result["step_spans"]] == [0, None, None]
    assert result["tool_calls"] == 0 and result["tool_errors"] == 1
    assert result["usage"] is None


def test_usage_counts_only_complete_message_fields_without_double_counting():
    usage = {
        "inputTokens": 4,
        "outputTokens": 5,
        "cacheReadTokens": 2,
        "reasoningTokens": 3,
        "totalTokens": 11,
        "private": 10,
    }
    events = [
        _event("assistant/message", 1, usage=usage, message={"text": "private"}),
        _event("assistant/message", 2, usage={**usage, "cacheWriteTokens": 8, "totalTokens": 19}),
    ]
    result = metrics(events, [])
    assert "private" not in json.dumps(result)
    assert result["usage"] == {
        "inputTokens": 8,
        "outputTokens": 10,
        "cacheReadTokens": 4,
        "reasoningTokens": 6,
        "totalTokens": 30,
    }
    events.append(_event("assistant/message", 3))
    assert metrics(events, [])["usage"] is None


def test_zero_usage_and_missing_data():
    zero = {"inputTokens": 0, "outputTokens": 0}
    events = [_event("assistant/message", 0, usage=zero), {"type": "step/start", "data": None}]
    result = metrics(events, [{}, {"wait_ms": -1}, {"wait_ms": True}])
    assert result["usage"] == zero
    assert result["steps"] == result["approval_wait_ms"] == 0
    assert metrics([], [])["usage"] is None
