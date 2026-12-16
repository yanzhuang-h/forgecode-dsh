"""Verify the complete trace projection and offline CLI without any external provider."""

import json
import stat
from pathlib import Path

import pytest

from forgecode_dsh import workflow
from forgecode_dsh.cli import main
from forgecode_dsh.trace import Trace, read_trace


@pytest.mark.integration
@pytest.mark.parametrize("deny", [None, "write"])
def test_repair_trace_matches_sdk_and_host_checks(tmp_path, deny):
    out = tmp_path / "private-name"
    report = workflow.execute(
        out, retry_demo=True, max_attempts=2, deny=deny, task="sensitive-sentinel"
    )
    trace = read_trace(out)
    assert trace == json.loads((out / "trace.json").read_text())
    assert stat.S_IMODE((out / "trace.json").stat().st_mode) == 0o600
    assert trace["status"] == report["status"] == ("approval_denied" if deny else "accepted")
    assert len(trace["attempts"]) == (1 if deny else 2)
    assert trace["summary"]["denied"] == int(bool(deny))
    assert trace["summary"]["usage"]["totalTokens"] == 0
    assert trace["summary"]["tool_calls"] == (4 if deny else 6)
    assert trace["summary"]["approvals"] == (2 if deny else 3)
    assert trace["summary"]["steps"] == sum(
        t["agent"]["metrics"]["steps"] for t in report["attempts"]
    )
    assert trace["summary"]["messages"] == (5 if deny else 8)
    assert trace["duration_ms"] >= trace["summary"]["pytest_ms"] > 0
    spans = trace["spans"]
    assert [s["start_ms"] for s in spans] == sorted(s["start_ms"] for s in spans)
    assert [s["name"] for s in spans if s["kind"] == "runtime"] == (
        ["start"] if deny else ["start", "reuse"]
    )
    assert len([s for s in spans if s["name"] == "dispatch"]) == len(trace["attempts"])
    for row in (s for s in spans if s["kind"] == "approval"):
        matches = [
            s
            for s in spans
            if s["kind"] == "tool"
            and (s["attempt"], s["tool_id"]) == (row["attempt"], row["tool_id"])
        ]
        assert len(matches) == 1 and matches[0]["name"] == row["name"]
    assert [s["failed"] for s in spans if s["name"] == "after"] == ([1] if deny else [1, 0])
    if not deny:
        assert trace["delivery"] == "fixture"
        assert any(s["name"] == "delivery" for s in spans)
        assert [s["status"] for s in spans if s["name"].startswith("regression_")] == [
            "expected_failure",
            "ok",
        ]
    serialized = json.dumps(trace)
    for token in (
        "private-name",
        "sensitive-sentinel",
        "edit-1",
        "calculator.py",
        "test_cancelled",
        "assert ",
        "executions",
        "source file",
    ):
        assert token not in serialized


def test_error_after_successful_checks_cannot_leave_retrying_trace(tmp_path, monkeypatch):
    from forgecode_dsh import fixture

    def propose(work, *args, new_test, **kwargs):
        source = work / fixture.TARGET
        code = source.read_text()
        if fixture._BUG in code:
            source.write_text(code.replace(fixture._BUG, fixture._PARTIAL))
            (work / new_test).write_text(fixture._REGRESSION)
            changes = [fixture.TARGET, new_test]
        else:
            source.write_text(code.replace(fixture._PARTIAL, fixture._FIX))
            changes = [fixture.TARGET]
        return {
            "events": [],
            "finish_reason": "completed",
            "approvals": [{"file": p, "outcome": "allowed-once"} for p in changes],
        }

    def fail(root):
        raise RuntimeError("sensitive-sentinel")

    monkeypatch.setattr(workflow, "run_agent", propose)
    monkeypatch.setattr(workflow, "make_patch", fail)
    out = tmp_path / "run"
    with pytest.raises(RuntimeError, match="sensitive-sentinel"):
        workflow.execute(out, max_attempts=2)
    trace = read_trace(out)
    assert trace["status"] == trace["attempts"][1]["status"] == "error"
    assert trace["spans"][-1]["name"] == "delivery"
    assert "sensitive-sentinel" not in json.dumps(trace)
    assert not (out / "changes.patch").exists()


@pytest.mark.parametrize("code,expected", [(1, "expected_failure"), (2, "error"), (124, "timeout")])
def test_interrupted_collection_is_not_an_expected_red_test(tmp_path, code, expected):
    trace = Trace(tmp_path, "demo")
    trace.pytest("before", 0, lambda: {"exit_code": code, "failed": 1, "errors": 0, "skipped": 0})
    assert trace.spans[0]["status"] == expected


def _fixture(path: Path, count: int):
    path.mkdir()
    raw = {
        "kind": "repair",
        "version": 1,
        "duration_ms": 100 * count,
        "status": "accepted",
        "attempts": [{"status": "accepted", "changed": 1}],
        "summary": {"tool_calls": 999, "secret": "sensitive-sentinel"},
        "spans": [
            {
                "kind": "model",
                "name": "message",
                "start_ms": 10,
                "duration_ms": 20,
                "attempt": 1,
                "status": "ok",
                "usage": {
                    "inputTokens": 100,
                    "cacheReadTokens": 50,
                    "outputTokens": 20,
                    "totalTokens": 170,
                },
                "text": "sensitive-sentinel",
            }
            for _ in range(count)
        ]
        + [
            {
                "kind": "tool",
                "name": "</script>sensitive-sentinel",
                "attempt": 1,
                "start_ms": 30,
                "duration_ms": 0,
                "step": 1,
                "status": "ok",
                "tool_id": 1,
            }
        ],
    }
    (path / "trace.json").write_text(json.dumps(raw))
    return raw


def test_cli_compare_recalculates_data_and_export_is_non_destructive(tmp_path, capsys):
    a, b = tmp_path / "a", tmp_path / "b"
    _fixture(a, 1)
    _fixture(b, 2)
    html = tmp_path / "report.html"
    cmd = [
        "trace",
        str(b / "trace.json"),
        "--compare",
        str(a),
        "--input-rate",
        "2",
        "--output-rate",
        "5",
        "--cache-read-rate",
        "0.5",
        "--json",
        "--html",
        str(html),
    ]
    assert main(cmd) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["delta"]["duration_ms"] == 100 and data["delta"]["messages"] == 1
    assert data["current"]["summary"]["tool_calls"] == 1
    assert data["current"]["summary"]["estimated_cost"] == "0.00065"
    page = html.read_text(encoding="utf-8")
    assert "sensitive-sentinel" not in page + json.dumps(data)
    assert "__TRACE_PAYLOAD__" not in page and "Content-Security-Policy" in page
    assert main(cmd) == 2 and html.read_text(encoding="utf-8") == page
    assert main(["trace", str(b), "--input-rate", "1"]) == 2
    assert main(["trace", str(a), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["estimated_cost"] is None


@pytest.mark.parametrize("bad", ["foo", "[]", "null", '{"version": 1}', '{"version": true}'])
def test_cli_rejects_unrelated_or_damaged_inputs(tmp_path, bad, capsys):
    (tmp_path / "trace.json").write_text(bad)
    assert main(["trace", str(tmp_path)]) == 2
    assert "Invalid" in capsys.readouterr().err


def test_input_validation_and_missing_usage(tmp_path, capsys):
    src = tmp_path / "dir"
    raw = _fixture(src, 1)
    raw["spans"][0]["usage"]["inputTokens"] = "bad"
    (src / "trace.json").write_text(json.dumps(raw))
    assert main(["trace", str(src)]) == 2
    raw["spans"][0]["usage"] = None
    (src / "trace.json").write_text(json.dumps(raw))
    assert main(["trace", str(src), "--json", "--input-rate", "3", "--output-rate", "4"]) == 0
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["usage"] is None and summary["estimated_cost"] is None
