"""Evaluate bounded repairs with real pytest and loopback-only dsh requests."""

import io
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from forgecode_dsh import fixture, runtime, workflow
from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.trace import read_trace


@pytest.mark.parametrize(
    "option",
    [
        {"eval_case": None},
        {"eval_case": "missing"},
        {"eval_model": None},
        {"eval_model": "script-unknown"},
        {"eval_model": "deepseek-"},
        {"eval_model": "deepseek-FLASH"},
        {"eval_model": "deepseek-flash/path"},
        {"eval_model": "deepseek-" + "a" * 56},
        {"interactive": True},
        {"repo": "local"},
        {"working_tree": True},
        {"review_job": "another-run"},
        {"task": "other input"},
        {"memory_keys": ("notes",)},
        {"retry_demo": True},
        {"deny": "write"},
    ],
)
def test_invalid_evaluation_never_starts_a_run(tmp_path, option):
    options = {"eval_case": "cache-ttl", "eval_model": "script-reference", **option}
    out = tmp_path / "run"
    with pytest.raises(ValueError):
        workflow.execute(out, **options)
    assert not out.exists()


@pytest.mark.parametrize("missing", ["interactive", "terminal", "key"])
def test_provider_requires_manual_approval_and_key(tmp_path, monkeypatch, missing):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "" if missing == "key" else "local-only")
    monkeypatch.setattr(runtime.sys, "stdin", Mock(isatty=lambda: missing != "terminal"))
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock())
    out = tmp_path / "run"
    with pytest.raises(ValueError, match="interactive|DEEPSEEK_API_KEY"):
        workflow.execute(
            out,
            eval_case="cache-ttl",
            eval_model="deepseek-flash",
            interactive=missing != "interactive",
        )
    runtime.DeepSeekHarness.assert_not_called()
    assert not out.exists()


@pytest.mark.integration
@pytest.mark.parametrize(
    ("profile", "status"),
    [("script-reference", "accepted"), ("script-partial", "acceptance_failed")],
)
def test_hidden_suite_is_separate_and_terminal(tmp_path, monkeypatch, profile, status):
    case = CASES["tag-dedup"]
    out = tmp_path / "run"
    sdk = runtime.DeepSeekHarness
    history = []

    def offline(**kwargs):
        assert kwargs["base_url"].startswith("http://127.0.0.1:")
        assert kwargs["api_key"] == "local-demo-only"
        return sdk(**kwargs)

    def endpoint(*, block_handler):
        def capture(messages):
            history.append(json.dumps(messages))
            return block_handler(messages)

        return fixture.scripted_model(block_handler=capture)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused-key")
    monkeypatch.setattr(runtime, "DeepSeekHarness", offline)
    monkeypatch.setattr(runtime, "scripted_model", endpoint)
    report = workflow.execute(
        out, eval_case=case.id, eval_model=profile, timeout=30, max_attempts=3
    )
    assert report["status"] == status
    assert report["mode"] == "demo" and report["eval_case"] == case.id
    assert report["eval_model"] == report["agent"]["model"] == profile
    assert len(report["attempts"]) == 1
    assert report["after"]["passed"] == 4
    assert report["regression_before"]["failed"] == report["regression_after"]["passed"] == 1
    hidden = report["acceptance"]
    assert hidden["failed"] == int(status == "acceptance_failed")
    assert len(hidden["ids"]) == case.hidden_count
    assert report["accepted"] == (out / "changes.patch").is_file() == (status == "accepted")
    assert (out / "original/tests/test_public.py").read_text() == case.public
    assert not list((out / "original").rglob("test_acceptance.py"))
    assert history and case.task in history[0]
    assert "test_expanding_fold" not in "".join(history)
    trace = read_trace(out)
    assert trace["kind"] == "demo" and trace["status"] == status
    assert [s["name"] for s in trace["spans"] if s["kind"] == "pytest"] == [
        "before",
        "after",
        "regression_before",
        "regression_after",
        "acceptance",
    ]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("model", "answer", "status"),
    [
        ("deepseek-flash", "y", "accepted"),
        ("deepseek-v4-pro", "y", "accepted"),
        ("deepseek-flash", "n", "approval_denied"),
    ],
)
def test_live_model_on_the_wire_with_individual_approvals(
    tmp_path, monkeypatch, capsys, model, answer, status
):
    case = CASES["cache-ttl"]
    out = tmp_path / "run"
    sdk, events, select = runtime.DeepSeekHarness, fixture._events, runtime.select.select
    wire = []

    def loopback(**kwargs):
        assert kwargs["provider"] == "deepseek-official" and kwargs["base_url"] is None
        assert kwargs["api_key"] == "local-only"
        kwargs["base_url"] = url
        return sdk(**kwargs)

    def observe(request_model, block):
        wire.append(request_model)
        return events(request_model, block)

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    def ready(inputs, *args):
        if inputs == [runtime.sys.stdin]:
            return inputs, [], []
        return select(inputs, *args)

    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    monkeypatch.setattr(runtime.sys, "stdin", Terminal(f"y\n{answer}\n"))
    monkeypatch.setattr(runtime.select, "select", ready)
    monkeypatch.setattr(runtime, "DeepSeekHarness", loopback)
    monkeypatch.setattr(fixture, "_events", observe)
    with fixture.scripted_model(block_handler=case.handler("script-reference")) as url:
        report = workflow.execute(
            out, eval_case=case.id, eval_model=model, interactive=True, timeout=30, max_attempts=3
        )
    assert report["status"] == status and len(report["attempts"]) == 1
    assert report["mode"] == "live" and read_trace(out)["kind"] == "repair"
    assert report["agent"]["model"] == model and set(wire) == {model}
    assert capsys.readouterr().err.count("Approve this change once?") == 2
    edit, write = report["agent"]["approvals"]
    assert edit["outcome"] == "allowed-once"
    assert write["outcome"] == ("allowed-once" if answer == "y" else "rejected")
    assert ("acceptance" in report) == (out / "changes.patch").is_file() == (answer == "y")
    assert "local-only" not in (out / "report.json").read_text()


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("modify_public", "scope_violation"),
        ("weak", "weak_regression"),
        ("few_hidden", "acceptance_failed"),
    ],
)
def test_host_checks_cannot_be_waived_for_evaluation(tmp_path, monkeypatch, action, status):
    case = CASES["cache-ttl"]
    if action == "few_hidden":
        monkeypatch.setitem(CASES, case.id, replace(case, hidden_count=case.hidden_count + 1))

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        assert sources == [case.target] and tests == ["tests/test_public.py"]
        (work / case.target).write_text(case.source.replace(case.bug, case.fix))
        (work / new_test).write_text(
            "def test_ok(): pass\n" if action == "weak" else case.regression
        )
        if action == "modify_public":
            (work / tests[0]).write_text(case.public + "# changed\n")
        return {
            "finish_reason": "completed",
            "events": [],
            "approvals": [
                {"file": f, "outcome": "allowed-once"} for f in (*sources, *tests, new_test)
            ],
        }

    monkeypatch.setattr(workflow, "run_agent", propose)
    out = tmp_path / "run"
    report = workflow.execute(out, eval_case=case.id, eval_model="script-reference", max_attempts=3)
    assert report["status"] == status and len(report["attempts"]) == 1
    assert not report["accepted"] and not (out / "changes.patch").exists()
