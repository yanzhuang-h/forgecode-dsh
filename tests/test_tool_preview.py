"""Check model-visible result lengths against the SDK event projection."""

import json
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

from forgecode_dsh import fixture, runtime
from forgecode_dsh.instrument import TurnTrace
from forgecode_dsh.preview import estimate
from forgecode_dsh.trace import read_trace


@pytest.mark.integration
def test_paired_loopback_repairs(tmp_path):
    compare = runpy.run_path(str(Path(__file__).parents[1] / "scripts/benchmark_context.py"))[
        "compare"
    ]
    report = compare(tmp_path)
    for mode in ("native", "bounded"):
        row = report[mode]
        data = read_trace(tmp_path / mode)
        summary = data["summary"]
        assert data["status"] == "accepted"
        assert summary["tool_after_tokens"] == row["estimated_once"]
        assert summary["tool_trimmed"] == (0 if mode == "native" else 3)
        assert row["fault_in_last_read"] and row["acceptance_passed"] == 3
        assert row["regression_red"] == row["regression_green"] == 1
        (context,) = [s for s in data["spans"] if s["kind"] == "context"]
        assert context["tool_budget"] == row["tool_budget"]
        assert (tmp_path / mode / "changes.patch").read_bytes()
    assert report["native"]["estimated_once"] > report["bounded"]["estimated_once"]
    assert report["native"]["loopback_requests"] < report["bounded"]["loopback_requests"]


@pytest.mark.integration
def test_small_limit_keeps_complete_lines_and_does_not_replace_errors(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    source = "".join(f"# line {n:03d} 😀\n" for n in range(150))
    (work / "a.py").write_text(source)
    results = []

    def respond(messages):
        _, blocks = fixture._history(messages)
        results[:] = blocks
        calls = [
            {"file_path": "a.py"},
            {"file_path": "a.py", "offset": 74, "limit": 2},
            {"file_path": "../outside.py"},
        ]
        if len(blocks) == len(calls):
            return {"type": "text", "text": "Done"}
        return {
            "type": "tool_use",
            "id": f"call-{len(blocks)}",
            "name": "read",
            "input": calls[len(blocks)],
        }

    with (
        patch.object(fixture, "_next_block", respond),
        runtime.AgentRuntime(
            work, tmp_path / "home", demo=True, tool_budget=128, timeout=25
        ) as session,
    ):
        session.run("inspect", ["a.py"])
    assert "forgecodePreview" not in json.dumps(results)
    broad, narrow, error = results
    preview = broad["content"][0]["text"]
    assert estimate(preview) <= 128 and "ForgeCode:" in preview and "offset" in preview
    assert "# line 000 😀" in preview and "# line 149 😀" in preview and "# line 073" not in preview
    assert "# line 073 😀" in narrow["content"][0]["text"]
    assert error["is_error"] and "lines omitted" not in str(error)
    a, b, c = [s for s in session.last_spans if s["kind"] == "tool"]
    assert a["trimmed"] and a["after_tokens"] == estimate(preview)
    assert b["trimmed"] is False and "before_tokens" not in c
    assert (work / "a.py").read_text() == source


@pytest.mark.parametrize(
    "bad",
    [None, {"before": True, "after": 5}, {"before": 20, "after": 4}, {"before": 1, "after": 5}],
)
def test_unsupported_projection_does_not_leak_into_trace(bad):
    trace = TurnTrace()
    trace.observe({"type": "tool/call", "data": {"callId": "a", "name": "read"}}, 0)
    block = {"type": "text", "text": "xyz", "forgecodePreview": bad}
    trace.observe(
        {"type": "tool/result", "data": {"message": {"toolCallId": "a", "content": [block]}}}, 1
    )
    (row,) = trace.finish()
    assert row["status"] == "ok" and "before_tokens" not in row
    assert "xyz" not in str(row)
