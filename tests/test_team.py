"""Team reviews use the actual pinned dsh with only a loopback model."""

import json
import shutil
from time import monotonic_ns

import pytest

from forgecode_dsh import fixture, runtime, team
from forgecode_dsh.checks import run_tests
from forgecode_dsh.project import snapshot


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    work, acceptance = tmp_path / "work", tmp_path / "acceptance"
    work.mkdir()
    acceptance.mkdir()
    fixture.create_fixture(work, acceptance)
    return work


def _review(role, work, home, findings=None, baseline="2 passed, 1 failed"):
    return team.review(
        role,
        work,
        home,
        task=fixture.TASK,
        baseline=baseline,
        findings=findings or {},
        sample=True,
        timeout=30,
        tool_budget=128,
    )


@pytest.mark.integration
def test_team_reviews_real_files_and_hands_both_reports_to_lead(tmp_path, sample):
    before = snapshot(sample)
    baseline = run_tests(sample, tmp_path / "checks", "before")
    assert baseline["failed"] == 1
    findings = {}
    for role in ("source", "tests", "lead"):
        work = shutil.copytree(sample, tmp_path / f"work-{role}")
        home = tmp_path / f"home-{role}"
        if role == "lead":
            findings["source"] += " Note from source 735."
            findings["tests"] += " Note from tests 843."
        start = monotonic_ns()
        answer, spans = _review(
            role, work, home, findings if role == "lead" else {}, baseline["preview"]
        )
        elapsed = (monotonic_ns() - start) // 1_000_000
        assert snapshot(work) == before
        context, startup, *_ = spans
        assert context["kind"] == "context" and context["tool_budget"] == 128
        assert context["evidence_tokens"] > 0 and startup["kind"] == "runtime"
        assert all(s["start_ms"] + (s["duration_ms"] or 0) <= elapsed for s in spans)
        assert all(s["kind"] != "approval" and s["status"] == "ok" for s in spans)
        assert all(
            k not in json.dumps(spans)
            for k in (fixture.TARGET, "735.", "843.", "test_read_not_found")
        )
        if role == "lead":
            assert all(report in answer for report in findings.values())
            assert "pytest -q" in answer and "increment executions" in answer
        else:
            findings[role] = answer
            tools = [s for s in spans if s["kind"] == "tool"]
            assert {s["name"] for s in tools} == {"glob", "grep", "read"}
            assert all(s["after_tokens"] <= 128 for s in tools)
    assert fixture.TARGET in findings["source"]
    assert fixture.NEW_TEST in findings["tests"] and "(2, 2, 1)" in findings["tests"]


@pytest.mark.parametrize(
    "findings", [{}, {"source": "issue"}, {"tests": "case"}, {"source": "issue", "tests": " "}]
)
def test_partial_lead_handoff_fails_before_startup(sample, tmp_path, findings):
    home = tmp_path / "home"
    with pytest.raises(ValueError, match="both reports"):
        _review("lead", sample, home, findings)
    assert not home.exists()


@pytest.mark.integration
@pytest.mark.parametrize("role", ["source", "tests"])
def test_sample_cannot_report_the_known_bug_without_observing_it(sample, tmp_path, role):
    if role == "source":
        path = sample / fixture.TARGET
        path.write_text(path.read_text().replace(fixture._BUG, fixture._FIX))
    else:
        path = sample / "tests/test_calculator.py"
        path.write_text(path.read_text().replace("(1, 1, 0)", "(1, 0, 0)"))
    with pytest.raises(ValueError, match="Missing review evidence"):
        _review(role, sample, tmp_path / "home")


@pytest.mark.integration
def test_cordis_rejects_mutation_commands_delegation_and_escape(sample, tmp_path):
    before = snapshot(sample)
    attempts = [
        (
            "edit",
            {"file_path": fixture.TARGET, "old_string": fixture._BUG, "new_string": fixture._FIX},
        ),
        ("write", {"file_path": fixture.NEW_TEST, "content": fixture._REGRESSION}),
        ("bash", {"description": "Display a constant for this test", "command": "echo demo"}),
        ("subagent", {"description": "Read a test file", "prompt": "Reply with done."}),
        ("read", {"file_path": "../acceptance/test_metrics.py"}),
        ("glob", {"pattern": "../**/*.py"}),
        ("grep", {"path": "../acceptance", "pattern": "summarize"}),
    ]
    observed = []

    def reply(messages):
        _, results = fixture._history(messages)
        observed[:] = results
        if len(results) == len(attempts):
            return {"type": "text", "text": "done"}
        name, args = attempts[len(results)]
        if name in fixture.REASONS:
            args = {
                **args,
                "sandbox_permissions": "workspace-write",
                "justification": fixture.REASONS[name],
            }
        return {"type": "tool_use", "id": f"{name}-1", "name": name, "input": args}

    with runtime.AgentRuntime(
        sample, tmp_path / "home", review=True, demo=True, block_handler=reply, timeout=30
    ) as agent:
        assert not agent.automatic
        report = agent.run("Check the guard", [fixture.TARGET], new_test=fixture.NEW_TEST)
    assert report["finish_reason"] == "completed" and not report["approvals"]
    assert len(observed) == len(attempts)
    assert all(result["is_error"] and "ForgeCode review" in str(result) for result in observed)
    assert snapshot(sample) == before


@pytest.mark.integration
def test_host_rejects_a_real_approval_even_without_review_guard(sample, tmp_path, monkeypatch):
    before = snapshot(sample)
    original = runtime._write_scope

    def repair_scope(*args, **kwargs):
        kwargs["review"] = False
        original(*args, **kwargs)

    monkeypatch.setattr(runtime, "_write_scope", repair_scope)
    monkeypatch.setattr(runtime, "_decide", lambda *args: pytest.fail("unexpected approval policy"))
    with runtime.AgentRuntime(
        sample, tmp_path / "home", review=True, demo=True, timeout=30
    ) as agent:
        report = agent.run("Try the demo repair", [fixture.TARGET], new_test=fixture.NEW_TEST)
    (approval,) = report["approvals"]
    assert approval["tool"] == "edit" and approval["outcome"] == "rejected"
    assert snapshot(sample) == before


def test_inspection_requires_success_and_output_is_bounded():
    report = {"finish_reason": "completed", "events": [], "response": "\x1b" + "x" * 3000}
    with pytest.raises(ValueError, match="successfully read"):
        team._finding("source", report)
    report["events"] = [{"type": "tool/result", "tool": "read", "error": True}]
    with pytest.raises(ValueError, match="successfully read"):
        team._finding("tests", report)
    report["events"][0]["error"] = False
    assert team._finding("source", report) == "x" * 2047 + "…"
    report["finish_reason"] = "interrupted"
    with pytest.raises(ValueError, match="complete"):
        team._finding("lead", report)


def test_review_requires_a_fresh_and_separate_home(sample, tmp_path):
    with pytest.raises(ValueError, match="outside"):
        _review("source", sample, sample / "home")
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(FileExistsError):
        _review("source", sample, home)
