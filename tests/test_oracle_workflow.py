"""The host may diagnose reviewed synthetic tests only after dsh closes."""

import json
from pathlib import Path

import pytest

from forgecode_dsh import evaluation, fixture, oracles, runtime, workflow
from forgecode_dsh.eval_cases import CASES, Case


@pytest.mark.integration
@pytest.mark.parametrize(
    ("case_id", "assertion", "verdict", "requests"),
    [
        ("cache-ttl", "assert not is_fresh(50, 51, 10)", "repair_failed", 4),
        (
            "timeout-units",
            "assert timeout_seconds(2**63 - 1000) == (2**63 - 1000) // 1000",
            "approval_denied",
            5,
        ),
        ("queue-order", None, "accepted", 4),
    ],
)
def test_reference_probe_is_terminal(tmp_path, monkeypatch, case_id, assertion, verdict, requests):
    case = CASES[case_id]
    original = Case.handler
    close = runtime.AgentRuntime.close
    runner = oracles.run_tests
    events = []
    prompts = []

    def scripted(self, profile):
        respond = original(self, profile)

        def handle(messages):
            events.append("model")
            inputs, results = fixture._history(messages)
            prompts.extend(s for _, s in inputs)
            if verdict == "approval_denied" and len(results) == 3:
                # Reproduce a second write to the test path after the authorized first one.
                return {
                    "type": "tool_use",
                    "id": "write-2",
                    "name": "write",
                    "input": {
                        "file_path": case.new_test,
                        "content": "def test_overwrite(): pass",
                        "sandbox_permissions": "workspace-write",
                        "justification": fixture.REASONS["write"],
                    },
                }
            block = respond(messages)
            if assertion and block.get("id") == "write-1":
                module = Path(case.target).stem
                block["input"]["content"] = (
                    f"from {module} import {case.function}\n\ndef test_wrong_expectation():\n    {assertion}\n"
                )
            return block

        return handle

    def finish(self):
        close(self)
        events.append("closed")

    def replay(*args, **kwargs):
        events.append("probe")
        return runner(*args, **kwargs)

    monkeypatch.setattr(Case, "handler", scripted)
    monkeypatch.setattr(runtime.AgentRuntime, "close", finish)
    monkeypatch.setattr(oracles, "run_tests", replay)
    plan = evaluation.build_plan(
        case_ids=[case_id],
        models=["script-reference"],
        policies=["native"],
        seed=1,
        repeats=1,
        timeout=45,
        max_attempts=1,
        prices={},
    )
    out = tmp_path / "results"
    data = evaluation.evaluate(out, plan)
    (row,) = data["rows"]
    folder = out / "runs" / "0001"
    report = json.loads((folder / "report.json").read_text())
    assert report["status"] == row["status"] == verdict
    assert row["accepted"] == (folder / "changes.patch").exists() == (assertion is None)
    assert prompts and case.task in prompts[0]
    for text in prompts:
        assert case.fix.strip() not in text and "reference_conflict" not in text
        assert "test_acceptance" not in text
    assert events == ["model"] * requests + ["closed"] + (["probe"] if assertion else [])
    if assertion:
        assert report["oracle"]["status"] == row["oracle_status"] == "reference_conflict"
        assert report["oracle"]["conflicts"] == 1 and report["after"]["failed"] == 1
        assert row["hidden_pass"] is None and "acceptance" not in report
        assert "test_wrong_expectation" not in json.dumps(data)
        assert "test_overwrite" not in report["after"]["preview"]
        assert not (folder / "reference.xml").exists()
    else:
        assert "oracle" not in report and row["oracle_status"] is None
    assert evaluation.read_results(out) == data
    assert evaluation.evaluate(out) == data
    assert events.count("model") == requests
    assert events.count("probe") == int(bool(assertion))


def test_unapproved_regression_is_never_compared(tmp_path, monkeypatch):
    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        (work / new_test).write_text("def test_new():\n    assert False\n")
        return {"events": [], "finish_reason": "completed", "approvals": []}

    def unexpected(*args, **kwargs):
        pytest.fail("No approved regression snapshot exists")

    monkeypatch.setattr(workflow, "run_agent", propose)
    monkeypatch.setattr(oracles, "run_tests", unexpected)
    out = tmp_path / "run"
    report = workflow.execute(out, eval_case="cache-ttl", eval_model="script-reference")
    assert report["status"] == "scope_violation"
    assert "oracle" not in report and not (out / "after.xml").exists()
