"""Failure handling, fresh approvals and evidence boundaries for bounded repair."""

import json
import subprocess
from pathlib import Path

import pytest

from forgecode_dsh import fixture, workflow
from forgecode_dsh.cli import main
from forgecode_dsh.runtime import ApprovalTimeout


def _turn(allowed=(), denied=(), finish="completed"):
    return {
        "approvals": [
            *({"file": path, "outcome": "allowed-once"} for path in allowed),
            *({"file": path, "outcome": "rejected"} for path in denied),
        ],
        "events": [],
        "finish_reason": finish,
    }


@pytest.mark.integration
def test_demo_retry_reuses_one_session_with_fresh_approvals(tmp_path, capsys):
    out = tmp_path / "demo"
    assert main(["demo", "--retry", "--out", str(out), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    first, second = report["attempts"]
    assert first["agent"]["runtime_mode"] == "start"
    assert second["agent"]["runtime_mode"] == "reuse"
    assert first["status"] == "repair_failed" and first["retry_reason"] == "pytest_failure"
    assert "test_cancelled_before_dispatch" in first["after"]["preview"]
    assert second["status"] == "accepted" and second["after"]["passed"] == 4
    assert second["changed"] == [fixture.TARGET]
    assert report["changed"] == [fixture.TARGET, fixture.NEW_TEST]
    assert report["acceptance"]["passed"] == 3 and report["accepted"]
    assert report["regression_before"]["failed"] == report["regression_after"]["passed"] == 1
    assert (out / "attempt-01/after.log").read_text() != (out / "after.log").read_text()
    assert (out / "attempt-02/after.log").read_bytes() == (out / "after.log").read_bytes()
    events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
    assert events == first["agent"]["events"] + second["agent"]["events"]
    assert [a["call_id"] for row in (first, second) for a in row["agent"]["approvals"]] == [
        "edit-1",
        "write-1",
        "edit-2",
    ]
    assert {row["attempt"] for row in events} == {1, 2}
    assert (out / "changes.patch").is_file()


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("denied", "approval_denied"),
        ("approval_timeout", "approval_timeout"),
        ("timeout", "runtime_timeout"),
        ("crash", "runtime_error"),
        ("interrupted", "interrupted"),
        ("no_change", "repair_failed"),
        ("incomplete", "turn_incomplete"),
        ("reuse_approval", "scope_violation"),
        ("rewrite_test", "scope_violation"),
        ("mode", "scope_violation"),
    ],
)
def test_stop_on_second_attempt(tmp_path, monkeypatch, action, expected):
    prompts = []

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        prompts.append(prompt)
        target = work / fixture.TARGET
        if len(prompts) == 1:
            target.write_text(target.read_text().replace(fixture._BUG, fixture._PARTIAL))
            (work / new_test).write_text(fixture._REGRESSION)
            return _turn([fixture.TARGET, new_test])
        assert len(prompts) == 2
        if action == "denied":
            return _turn(denied=[fixture.TARGET])
        if action == "no_change":
            return _turn()
        if action == "incomplete":
            return _turn(finish="cancelled")
        if action == "reuse_approval":
            target.write_text(target.read_text().replace(fixture._PARTIAL, fixture._FIX))
            return _turn()
        if action == "rewrite_test":
            (work / new_test).write_text("def test_always(): pass\n")
            return _turn([new_test])
        if action == "mode":
            (work / "tests/test_calculator.py").chmod(0o755)
            return _turn()
        raise {
            "timeout": TimeoutError,
            "approval_timeout": ApprovalTimeout,
            "crash": RuntimeError,
            "interrupted": KeyboardInterrupt,
        }[action]("diagnostic-sentinel")

    monkeypatch.setattr(workflow, "run_agent", propose)
    out = tmp_path / "case"
    if action == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            workflow.execute(out, max_attempts=3)
    else:
        workflow.execute(out, max_attempts=3)
    data = (out / "report.json").read_text()
    assert "diagnostic-sentinel" not in data
    report = json.loads(data)
    assert len(report["attempts"]) == len(prompts) == 2
    assert report["attempts"][-1]["status"] == report["status"] == expected
    assert "test_cancelled_before_dispatch" in prompts[1]
    assert "test_success_failure_and_cancellation" not in prompts[1]
    if action == "no_change":
        assert report["stop_reason"] == "no_progress"
    assert not report["accepted"] and not (out / "changes.patch").exists()


@pytest.mark.parametrize("value", [0, 4, True, 2.0])
def test_attempts_have_small_hard_limit(tmp_path, value):
    out = tmp_path / "run"
    with pytest.raises(ValueError, match="attempts"):
        workflow.execute(out, max_attempts=value)
    assert not out.exists()


def test_missing_regression_can_be_added_without_reapproving_previous_files(tmp_path, monkeypatch):
    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        path = work / fixture.TARGET
        if fixture._BUG in path.read_text():
            path.write_text(path.read_text().replace(fixture._BUG, fixture._FIX))
            return _turn([fixture.TARGET])
        assert "missing regression" in prompt
        (work / new_test).write_text(fixture._REGRESSION)
        return _turn([new_test])

    monkeypatch.setattr(workflow, "run_agent", propose)
    report = workflow.execute(tmp_path / "run", max_attempts=2)
    assert report["accepted"]
    assert report["attempts"][0]["retry_reason"] == "missing_regression"


def _git(repo: Path, *args):
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize(
    ("change", "working_tree", "status"),
    [
        ("edit", True, "workspace_changed"),
        ("commit", False, "workspace_changed"),
        ("occupied", True, "patch_conflict"),
        ("dirty_and_occupied", False, "patch_conflict"),
        ("dirty", False, "accepted"),
    ],
)
def test_delivery_is_tied_to_the_snapshot(tmp_path, monkeypatch, change, working_tree, status):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "inc.py").write_text("def inc(x): return x\n")
    (repo / "tests/test_inc.py").write_text(
        "from inc import inc\ndef test_one(): assert inc(1)==2\n"
    )
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "counter")
    if change.startswith("dirty"):
        (repo / "inc.py").write_text("def inc(x): return x * 2\n")

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        (work / "inc.py").write_text("def inc(x): return x+1\n")
        (work / new_test).write_text("from inc import inc\ndef test_two(): assert inc(2)==3\n")
        if change == "edit":
            (repo / "inc.py").write_text("def inc(x): return x+2\n")
        if change == "commit":
            _git(repo, "commit", "--allow-empty", "-qm", "new HEAD")
        if change.endswith("occupied"):
            (repo / new_test).write_text("# another user's file\n")
        return _turn(["inc.py", new_test])

    monkeypatch.setattr(workflow, "run_agent", propose)
    out = tmp_path / "run"
    report = workflow.execute(out, repo=repo, working_tree=working_tree)
    assert report["status"] == status
    assert (out / "changes.patch").exists() == report["accepted"]
    if change == "dirty":
        assert report["delivery"] == "head_only"
    if change.endswith("occupied"):
        assert (
            repo / "tests/test_forgecode_regression.py"
        ).read_text() == "# another user's file\n"


def test_existing_empty_regression_is_not_retried(tmp_path, monkeypatch):
    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        target = work / fixture.TARGET
        target.write_text(target.read_text().replace(fixture._BUG, fixture._FIX))
        (work / new_test).write_text("# no actual tests\n")
        return _turn([fixture.TARGET, new_test])

    monkeypatch.setattr(workflow, "run_agent", propose)
    report = workflow.execute(tmp_path / "out", max_attempts=3)
    assert report["status"] == "missing_regression" and len(report["attempts"]) == 1


def test_attempts_share_a_runtime_budget(tmp_path, monkeypatch):
    elapsed = [0.0]
    timeouts = []

    def propose(work, home, prompt, sources, tests, *, new_test, timeout, **kwargs):
        timeouts.append(timeout)
        target = work / fixture.TARGET
        target.write_text(target.read_text() + "# partial edit\n")
        elapsed[0] += 1.5
        return _turn([fixture.TARGET])

    monkeypatch.setattr(workflow, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(workflow, "run_agent", propose)
    report = workflow.execute(tmp_path / "out", timeout=2, max_attempts=3)
    assert timeouts == [2, 0.5]
    assert report["status"] == "runtime_timeout" and not report["accepted"]
    assert report["attempts"][-1]["status"] == "runtime_timeout"
