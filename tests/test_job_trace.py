"""Offline parallel review timelines must contain only closed labels and numeric observations."""

import json
import stat
from copy import deepcopy

import pytest

from forgecode_dsh.cli import main
from forgecode_dsh.trace import Trace, read_trace, save_job_trace


def _run(role, start, duration, *spans, status="completed"):
    return {
        "role": role,
        "start_ms": start,
        "duration_ms": duration,
        "status": status,
        "spans": list(spans),
        "path": "/private-repo",
        "text": "private-findings",
        "job_id": "a3c91b000955",
    }


def _span(kind, name, start, duration, **fields):
    return {
        "kind": kind,
        "name": name,
        "start_ms": start,
        "duration_ms": duration,
        "status": "ok",
        "text": "private-answer",
        "attempt": 79,
        "callId": "private-call",
        "role": "private-name",
        **fields,
    }


def _reviews():
    usage = {"inputTokens": 4, "outputTokens": 1, "totalTokens": 5, "extra": "private-note"}
    return [
        _run(
            "baseline",
            0,
            10,
            _span(
                "pytest",
                "before",
                1,
                8,
                status="expected_failure",
                passed=2,
                failed=1,
                skipped=0,
                errors=0,
            ),
        ),
        _run("source", 10, 20, status="interrupted"),
        _run("tests", 14, 16, status="failed"),
        _run(
            "source",
            32,
            40,
            _span("runtime", "start", 0, 5),
            _span("step", "step", 8, 32, step=1),
            _span("model", "message", 8, 22, usage=usage),
            _span(
                "tool", "read", 30, 11, tool_id=1, before_tokens=40, after_tokens=12, trimmed=True
            ),
        ),
        _run("tests", 34, 36, _span("model", "message", 8, 16, usage=usage)),
        _run("lead", 72, 9, _span("model", "message", 0, 9, usage=usage)),
    ]


def test_active_clock_overlaps_retries_and_redaction(tmp_path):
    runs = _reviews()
    original = deepcopy(runs)
    save_job_trace(tmp_path, runs, "completed", 80)
    assert runs == original
    data = read_trace(tmp_path)
    path = tmp_path / "trace.json"
    assert data == json.loads(path.read_text())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "private-" not in path.read_text() and "a3c91b000955" not in path.read_text()
    assert data["kind"] == "job" and data["status"] == "completed" and data["delivery"] is None
    assert [a["role"] for a in data["attempts"]] == [r["role"] for r in runs]
    assert [a["status"] for a in data["attempts"]] == [r["status"] for r in runs]
    assert data["duration_ms"] == 80
    summary = data["summary"]
    assert summary["parallel_ms"] == 16 + 36
    assert summary["model_ms"] == 22 + 8 and summary["dispatch_ms"] == 3
    assert summary["usage"] == {"inputTokens": 12, "outputTokens": 3, "totalTokens": 15}
    assert summary["tool_ms"] == 10 and summary["tool_trimmed"] == 1
    assert summary["pytest_ms"] == 8
    assert [
        (s["attempt"], s["start_ms"], s["duration_ms"])
        for s in data["spans"]
        if s["kind"] == "model"
    ] == [(4, 40, 22), (5, 42, 16), (6, 72, 8)]


@pytest.mark.parametrize("status", ["running", "paused", "failed", "cancelled", "interrupted"])
def test_checkpoint_without_observations_is_not_billed(tmp_path, status):
    runs = [] if status == "paused" else [_run("baseline", 0, 2, status=status)]
    save_job_trace(tmp_path, runs, status, 2)
    data = read_trace(tmp_path)
    assert data["status"] == status and data["summary"]["parallel_ms"] == 0
    assert data["summary"]["usage"] is None and not data["spans"]


@pytest.mark.parametrize(
    "section,patch",
    [
        ("top", {"status": "accepted"}),
        ("attempts", {"role": "</script>private-role"}),
        ("attempts", {"status": "accepted"}),
        ("attempts", {"start_ms": True}),
        ("attempts", {"duration_ms": 81}),
        ("spans", {"attempt": 0}),
        ("spans", {"attempt": 4}),
        ("spans", {"start_ms": 9}),
        ("spans", {"name": "acceptance"}),
        ("spans", {"status": "accepted"}),
    ],
)
def test_invalid_labels_and_cross_role_events_are_rejected(tmp_path, section, patch):
    save_job_trace(tmp_path, _reviews(), "completed", 80)
    data = read_trace(tmp_path)
    row = data if section == "top" else data[section][0]
    row.update(patch)
    (tmp_path / "trace.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Invalid"):
        read_trace(tmp_path)


def test_cli_and_html_rebuild_counts_and_compare_with_old_trace(tmp_path, capsys):
    save_job_trace(tmp_path, _reviews(), "completed", 80)
    path = tmp_path / "trace.json"
    data = read_trace(path)
    data["summary"]["parallel_ms"] = 855
    data["delivery"] = "fixture"
    data["spans"][0]["path"] = "private-path"
    data["attempts"][0]["name"] = "</script>private-name"
    path.write_text(json.dumps(data))

    ref = tmp_path / "ref"
    ref.mkdir()
    save_job_trace(ref, [], "running", 0)
    cmd = ["trace", str(path), "--compare", str(ref), "--input-rate", "1", "--output-rate", "1"]
    assert main(cmd + ["--json"]) == 0
    compared = json.loads(capsys.readouterr().out)
    assert compared["delta"]["parallel_ms"] == 52
    assert compared["current"]["delivery"] is None
    assert compared["current"]["summary"]["estimated_cost"] is None
    assert main(cmd) == 0
    output = capsys.readouterr().out
    assert "Source/tests overlap 52 (+52) ms" in output and "Read-only review" in output
    assert "source" in output and "interrupted" in output and "private-" not in output

    Trace(ref, "chat").save("completed")
    html = tmp_path / "output.html"
    assert main(cmd + ["--html", str(html), "--json"]) == 0
    compared = json.loads(capsys.readouterr().out)
    assert "parallel_ms" not in compared["delta"]
    page = html.read_text()
    assert "private-" not in page and "__TRACE_PAYLOAD__" not in page
    assert "并行审阅轨迹" in page and "源码审阅" in page and "测试审阅" in page
    assert "Content-Security-Policy" in page


@pytest.mark.parametrize(
    "review,clipped", [(None, None), ("private-plan", 0), ("private-plan" * 300, 1)]
)
def test_review_stats_in_foreground_context_are_optional(tmp_path, capsys, review, clipped):
    from forgecode_dsh.context import compose

    stats = compose("fix", evidence="failed", review=review, budget=128).stats
    if review is None:
        # A v0.5 trace never contained either review field.
        del stats["review_tokens"], stats["review_truncated"]
    trace = Trace(tmp_path, "repair")
    trace.attempts.append({"status": "completed"})
    trace.context(1, {**stats, "plan": "private-plan"})
    trace.save("completed")
    path = tmp_path / "trace.json"
    data = read_trace(path)
    (event,) = data["spans"]
    assert "private-plan" not in path.read_text()
    assert main(["trace", str(path)]) == 0
    terminal = capsys.readouterr().out
    if review is None:
        assert "review_tokens" not in event and "review_truncated" not in event
        assert "includes review" not in terminal
        return
    assert 0 < event["review_tokens"] == stats["review_tokens"] <= event["evidence_tokens"]
    assert event["review_truncated"] == clipped
    assert "includes review" in terminal and ("truncated" if clipped else "full") in terminal
    for key, value in [("review_truncated", 2), ("review_truncated", True), ("review_tokens", 999)]:
        event[key] = value
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError, match="Invalid"):
            read_trace(path)
        event[key] = stats[key]
