"""The preflight may reject a draft, but cannot grant approval or change acceptance."""

import json
import sys
from unittest.mock import Mock

import pytest

from forgecode_dsh import cli, evaluation, runtime, workflow
from forgecode_dsh.eval_cases import CASES, LENGTH_CASES
from forgecode_dsh.state_io import write_json


def plan(**changes):
    options = dict(
        case_ids=["timeout-units"],
        models=["script-boundary"],
        policies=["native", "self-check"],
        repeats=1,
        seed=42,
        timeout=45,
        max_attempts=1,
        prices={},
    )
    return evaluation.build_plan(**{**options, **changes})


def test_fault_injection_is_outside_the_versioned_task():
    # Keep the full task specification and scripts independently versioned.
    assert {name: c.fingerprint for name, c in LENGTH_CASES.items()} == {
        "timeout-short": "76a72ad2eb08c5829ef0a434f55fae711f3bfe2c489ab5fcc74a6d30063f5464",
        "timeout-units": "628349d7439e5a24c57a8f38e02a87f0a6b7e57014772cfa21b3140b6bf2d539",
        "timeout-long": "b05ef81e85bdc2f53b4a998e607cda4cae8d1160ef535441219edbd2c2a97bc7",
    }


def test_selection_and_guard_boundaries(tmp_path, monkeypatch):
    assert plan()["prompt_mode"] == "self-check-v1"
    assert plan()["tool_budgets"] == {"native": 0, "self-check": 0}
    assert plan(policies=["native"])["prompt_mode"] == "matched-v1"
    with pytest.raises(ValueError):
        evaluation._validated({**plan(), "prompt_mode": "matched-v1"})
    with pytest.raises(ValueError):
        plan(case_ids=["cache-ttl"])
    with pytest.raises(ValueError):
        workflow.execute(tmp_path / "trial", self_check=1)
    for kwargs in (dict(chat_id="fc-chat"), dict(review=True)):
        with pytest.raises(ValueError):
            runtime.AgentRuntime(tmp_path, tmp_path / "home", timeout=12, self_check=True, **kwargs)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-placeholder")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    stub = Mock(side_effect=ValueError("offline"))
    monkeypatch.setattr(workflow, "execute", stub)
    if hasattr(cli, "execute"):
        monkeypatch.setattr(cli, "execute", stub)
    assert (
        cli.main(
            ["repair", str(tmp_path), "--task", "test f", "--send-to-deepseek", "--self-check"]
        )
        == 2
    )
    assert stub.call_args.kwargs["self_check"] is True


def test_metrics_only_keep_checked_counts(tmp_path):
    path = tmp_path / "preflight.json"
    assert workflow._preflight_counts(tmp_path) is None
    for invalid in ([], {"checked": 3, "blocked": 4}, {"checked": True, "blocked": 0}):
        write_json(path, invalid)
        assert workflow._preflight_counts(tmp_path) is None
    counts = {"checked": 3, "blocked": 1}
    write_json(path, {**counts, "source": "secret"})
    assert workflow._preflight_counts(tmp_path) == counts


@pytest.mark.integration
def test_bad_draft_revised_before_first_write_approval(tmp_path):
    root = tmp_path / "trial"
    cfg = plan()
    assert not evaluation.evaluate(root, cfg, limit=1)["complete"]
    data = evaluation.evaluate(root)
    assert evaluation.read_results(root) == data
    rows = {r["policy"]: r for r in data["rows"]}
    old, new = rows["native"], rows["self-check"]
    assert not old["accepted"] and old["oracle_status"] == "reference_conflict"
    assert new["accepted"] and new["hidden_pass"] and new["regression_pass"]
    assert new["oracle_status"] is None and new["provider_tokens"] is None
    assert new["prompt_sha256"] != old["prompt_sha256"]
    assert (new["preflight_checked"], new["preflight_blocked"]) == (2, 1)
    assert new["tool_errors"] == 1
    folder = (root / new["trace"]).parent
    report = json.loads((folder / "report.json").read_text())
    assert report["preflight"] == {"checked": 2, "blocked": 1}
    assert [a["call_id"] for a in report["agent"]["approvals"]] == ["edit-1", "write-2"]
    assert all(a["outcome"] == "allowed-once" for a in report["agent"]["approvals"])
    assert len(report["attempts"]) == 1 and report["after"]["passed"] == 4
    assert report["acceptance"]["passed"] == 3
    assert "9223372036854776" not in (folder / "changes.patch").read_text()
    assert "9223372036854776" not in (root / "index.html").read_text()


@pytest.mark.integration
@pytest.mark.parametrize("block", ["human", "unavailable"])
def test_failed_preflight_and_user_denial_are_distinct(tmp_path, monkeypatch, block):
    original = runtime._write_scope

    def broken(*args, **kwargs):
        original(*args, **kwargs)
        path = args[0] / "scope.yml"
        config = json.loads(path.read_text())
        plugin = config[0]["insert"][-1]
        plugin["config"]["preflight"]["script"] = str(tmp_path / "missing.py")
        path.write_text(json.dumps(config))

    if block == "unavailable":
        monkeypatch.setattr(runtime, "_write_scope", broken)
    out = tmp_path / "trial"
    report = workflow.execute(out, deny="write", self_check=True, timeout=45)
    assert not report["accepted"] and not (out / "changes.patch").exists()
    assert report["preflight"] == {"checked": 1, "blocked": int(block == "unavailable")}
    assert json.loads((out / "report.json").read_text())["preflight"] == report["preflight"]
    approvals = report["agent"]["approvals"]
    if block == "human":
        assert report["status"] == "approval_denied"
        assert approvals[-1]["tool"] == "write" and approvals[-1]["outcome"] == "rejected"
    else:
        assert [a["tool"] for a in approvals] == ["edit"]
        assert report["status"] == "missing_regression"


def test_script_will_not_retry_a_denial():
    handler = CASES["timeout-units"].handler("script-boundary")
    result = dict(type="tool_result", tool_use_id="write-1", is_error=True, content="Access denied")
    assert handler([{"role": "user", "content": [result]}])["type"] == "text"
