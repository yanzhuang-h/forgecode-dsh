"""One timeline from concurrent host observations, with no raw SDK contents."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from forgecode_dsh.instrument import TurnTrace


def emit(trace, kind, at, turn=1, step=1, **data):
    # Stored SDK wall times are deliberately unrelated to the host receipt clock.
    trace.observe(
        {"type": kind, "time": 9000 - at, "data": {"turn": turn, "step": step, **data}}, at
    )


def test_step_preparation_and_retry_are_counted_once():
    t = TurnTrace()
    emit(t, "step/start", 0)
    emit(t, "request/context", 1, provider="private")
    emit(t, "assistant/attempt", 5, usage={"inputTokens": 100}, stream=["private"])
    emit(t, "assistant/message", 12, usage={"inputTokens": 0, "outputTokens": 3})
    emit(t, "step/end", 16)
    emit(t, "step/start", 17, step=2)
    emit(t, "assistant/message", 17, step=2, interrupted=True)
    emit(t, "step/end", 18, step=2)
    rows = t.finish()
    assert [(r["name"], r["start_ms"], r["duration_ms"], r["status"]) for r in rows] == [
        ("step", 0, 16, "ok"),
        ("attempt", 0, 5, "error"),
        ("message", 5, 7, "ok"),
        ("step", 17, 1, "ok"),
        ("message", 17, 0, "interrupted"),
    ]
    assert rows[1]["usage"] is rows[-1]["usage"] is None
    assert rows[2]["usage"] == {"inputTokens": 0, "outputTokens": 3}
    rows[2]["usage"]["inputTokens"] = 765
    assert t.finish()[2]["usage"]["inputTokens"] == 0


def test_parallel_results_reverse_order_and_reused_ids():
    t = TurnTrace()
    emit(t, "tool/call", 10, name="edit", callId="a")
    emit(t, "tool/call", 11, name="read", callId="b")
    emit(t, "tool/result", 24, message={"toolCallId": "b", "isError": True})
    emit(t, "tool/result", 32, message={"toolCallId": "a"})
    emit(t, "tool/call", 36, name="write", callId="a", step=2)
    emit(t, "tool/result", 41, message={"toolCallId": "a"}, step=2, error={"code": "private"})
    # Process approvals last, in reverse notification order.
    t.approval("a", 38, 40, "rejected")
    t.approval("a", 12, 30, "allowed-once")
    assert [
        (r["kind"], r["name"], r["tool_id"], r["step"], r["duration_ms"], r["status"])
        for r in t.finish()
    ] == [
        ("tool", "edit", 1, 1, 22, "ok"),
        ("tool", "read", 2, 1, 13, "error"),
        ("approval", "edit", 1, 1, 18, "allowed-once"),
        ("tool", "write", 3, 2, 5, "error"),
        ("approval", "write", 3, 2, 2, "rejected"),
    ]


def test_incomplete_records_do_not_invent_invocations_or_zero_latency():
    t = TurnTrace()
    emit(t, "tool/result", 0, message={"toolCallId": "orphan"})
    emit(t, "step/end", 0)
    emit(t, "step/start", 1)
    emit(t, "tool/call", 3, name="write", callId="same")
    emit(t, "tool/call", 4, name="edit", callId="same", turn=2)
    emit(t, "tool/result", 7, turn=2, callId="same")
    t.approval("same", 3, 4, "timeout")
    emit(t, "assistant/message", 8, step=3)
    step, first, approval, second, orphan = t.finish()
    assert step["duration_ms"] is first["duration_ms"] is orphan["duration_ms"] is None
    assert step["status"] == first["status"] == "incomplete"
    assert approval["tool_id"] == first["tool_id"]
    assert approval["status"] == "timeout"
    assert second["duration_ms"] == 3
    assert orphan["kind"] == "model" and orphan["usage"] is None


def test_projection_rejects_private_data_and_invalid_counters():
    t = TurnTrace()
    emit(t, "tool/call", 2, name="private", callId="private", arguments="/private")
    emit(
        t,
        "assistant/message",
        3,
        step="private",
        message={"text": "private"},
        usage={
            "inputTokens": False,
            "outputTokens": -1,
            "cacheReadTokens": 0,
            "cacheWriteTokens": 2**55,
            "totalTokens": "private",
            "reasoningTokens": 3.0,
            "private": 4,
        },
    )
    emit(t, "tool/result", 5, message={"toolCallId": "private", "text": "private"}, error="private")
    emit(t, "assistant/attempt", 7, stream=[{"text": "private"}])
    t.approval("private", 3, 4, "private")
    for bad in (None, {}, {"type": []}, {"type": "step/start", "data": []}):
        t.observe(bad, 9)
    for time in (-1, True, "private", None):
        t.observe({"type": "tool/call", "data": {"name": "edit", "callId": "private"}}, time)
        t.approval("secret", time, 2, "rejected")
    rows = t.finish()
    assert "private" not in json.dumps(rows)
    assert len(rows) == 4
    assert rows[0]["name"] == "unknown" and rows[0]["status"] == "error"
    model = next(row for row in rows if row["name"] == "message")
    assert model["step"] is None and model["usage"] == {"cacheReadTokens": 0}


@pytest.mark.parametrize("outcome", ["interrupted", "timeout", "rejected", "allowed-once"])
def test_unmatched_approval_is_anonymous_and_does_not_create_a_tool(outcome):
    t = TurnTrace()
    t.approval("private", 10, 15, outcome)
    (row,) = t.finish()
    assert row == {
        "kind": "approval",
        "name": "unknown",
        "tool_id": 1,
        "status": outcome,
        "step": None,
        "start_ms": 10,
        "duration_ms": 5,
    }


def test_concurrent_callbacks_and_snapshots():
    t = TurnTrace()

    def collect(i):
        emit(t, "tool/result", 100 + i, step=i, message={"toolCallId": str(i)})
        t.approval(str(i), i + 1, i + 2, "allowed-once")
        emit(t, "tool/call", i, step=i, callId=str(i), name="edit")
        t.finish()

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(collect, range(50)))
    rows = t.finish()
    assert len(rows) == 100
    assert [r["start_ms"] for r in rows] == sorted(r["start_ms"] for r in rows)
    assert all(row["tool_id"] == row["step"] + 1 for row in rows)
    assert all(row["duration_ms"] == 100 for row in rows if row["kind"] == "tool")


def test_approval_after_result_does_not_borrow_a_closed_call():
    t = TurnTrace()
    t.approval("a", 1, 1, "allowed-once")
    emit(t, "tool/call", 1, callId="a", name="write")
    emit(t, "tool/result", 1, callId="a")
    t.approval("a", 2, 5, "timeout")
    tool, first, late = t.finish()
    assert first["duration_ms"] == tool["duration_ms"] == 0
    assert first["tool_id"] == tool["tool_id"]
    assert late["tool_id"] != tool["tool_id"] and late["name"] == "unknown"
