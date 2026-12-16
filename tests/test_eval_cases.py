"""Calibrate the offline scripts against independent pytest verdicts and actual dsh reads."""

import re
import shutil
from dataclasses import replace

import pytest

from forgecode_dsh import fixture, runtime
from forgecode_dsh.checks import run_tests
from forgecode_dsh.eval_cases import CASES, SUITE_VERSION
from forgecode_dsh.preview import estimate


def _project(case, root):
    base, external = root / "project", root / "external"
    base.mkdir()
    external.mkdir()
    case.create(base, external)
    return base, external


def _result(call_id, content="", **kwargs):
    return {"type": "tool_result", "tool_use_id": call_id, "content": content, **kwargs}


def _request(handler, *results):
    messages = [{"role": "user", "content": list(results)}]
    block = handler(messages)
    assert handler(messages) == block
    return block


def test_versioned_case_identity_and_isolation(tmp_path):
    assert SUITE_VERSION == "python-repair-v1"
    assert len({c.fingerprint for c in CASES.values()}) == len(CASES) == 4
    for name, case in CASES.items():
        assert name == case.id and re.fullmatch(r"[a-z0-9-]+", name)
        assert re.fullmatch(r"[a-f0-9]{64}", case.fingerprint)
        assert replace(case).fingerprint == case.fingerprint
        for key in ("task", "public", "hidden", "source", "fix", "regression"):
            changed = replace(case, **{key: getattr(case, key) + "\n"})
            assert changed.fingerprint != case.fingerprint
    case = CASES["cache-ttl"]
    with pytest.raises(ValueError, match="separate"):
        case.create(tmp_path, tmp_path)
    base, external = _project(case, tmp_path)
    with pytest.raises(ValueError, match="empty"):
        case.create(base, external)
    with pytest.raises(ValueError, match="profile"):
        case.handler("unknown")


@pytest.mark.parametrize("case_id", CASES)
def test_original_regression_and_both_scripts(tmp_path, case_id):
    case = CASES[case_id]
    base, external = _project(case, tmp_path)
    assert set(p.relative_to(base).as_posix() for p in base.rglob("*.py")) == {
        case.target,
        "tests/test_public.py",
    }
    assert (external / "test_acceptance.py").read_text("utf-8") == case.hidden
    out = tmp_path / "artifacts"
    before = run_tests(base, out, "before")
    assert (before["exit_code"], before["failed"], before["passed"]) == (1, 1, 2)
    original = run_tests(base, out, "original", external=external)
    assert original["exit_code"] == 1 and original["failed"] > 0 and not original["errors"]
    assert len(original["ids"]) == case.hidden_count

    for profile in ("script-reference", "script-partial"):
        work = shutil.copytree(base, tmp_path / profile)
        target = work / case.target
        source = target.read_text("utf-8")
        script = case.handler(profile)
        read = _request(script)
        assert read["id"] == "read-1" and read["input"]["file_path"] == case.target
        results = [_result("read-1", source)]
        edit = _request(script, *results)
        write = _request(script, *results, _result("edit-1"))
        assert (edit["id"], write["id"]) == ("edit-1", "write-1")
        for block in (edit, write):
            args = block["input"]
            assert args["sandbox_permissions"] == "workspace-write"
            assert args["justification"] == fixture.REASONS[block["name"]]
        args = edit["input"]
        assert args["file_path"] == case.target and source.count(args["old_string"]) == 1
        assert write["input"]["file_path"] == case.new_test
        assert write["input"]["content"] == case.regression
        (work / case.new_test).write_text(write["input"]["content"], encoding="utf-8")
        red = run_tests(work, out, profile + "-red", selection=case.new_test)
        assert (red["exit_code"], red["failed"], red["errors"]) == (1, 1, 0)

        target.write_text(source.replace(args["old_string"], args["new_string"]), encoding="utf-8")
        public = run_tests(work, out, profile)
        assert (public["exit_code"], public["passed"]) == (0, 4), public["preview"]
        assert set(public["ids"]) == set(before["ids"] + red["ids"])
        hidden = run_tests(work, out, profile + "-external", external=external)
        fails = profile == "script-partial" and case_id in {"tag-dedup", "timeout-units"}
        assert hidden["ids"] == original["ids"]
        assert (hidden["exit_code"], hidden["failed"], hidden["passed"]) == (
            int(fails),
            int(fails),
            case.hidden_count - int(fails),
        ), hidden["preview"]


def test_script_requires_actual_read_evidence_and_stops_on_denial():
    case = CASES["timeout-units"]
    script = case.handler("script-reference")
    broad = _result("read-1", "[lines omitted]")
    assert _request(script, broad)["id"] == "grep-1"
    assert _request(script, broad, _result("grep-1", ""))["type"] == "text"
    search = _result("grep-1", "Line 87: def timeout_seconds(millis: int) -> int:")
    window = _request(script, broad, search)
    assert window["id"] == "read-2" and window["input"]["offset"] == 87
    unrelated = _result("read-2", "89: # " + case.bug)
    assert _request(script, broad, search, unrelated)["type"] == "text"
    assert _request(script, _result("other", case.bug))["type"] == "text"
    denial = _result("edit-1", is_error=True)
    assert _request(script, _result("read-1", case.bug), denial)["type"] == "text"


@pytest.mark.integration
@pytest.mark.parametrize("budget", [0, 256])
def test_script_recovers_clipped_evidence_in_real_dsh(tmp_path, budget):
    case = CASES["timeout-units"]
    work, _ = _project(case, tmp_path)
    profile = "script-reference"
    script = case.handler(profile)
    observed = {}

    def record(messages):
        _, results = fixture._history(messages)
        for result in results:
            observed[result["tool_use_id"]] = result["content"][0]["text"]
        return script(messages)

    with runtime.AgentRuntime(
        work,
        tmp_path / "home",
        demo=True,
        eval_model=profile,
        block_handler=record,
        tool_budget=budget,
        timeout=30,
    ) as session:
        report = session.run(
            case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
        )
    assert [a["outcome"] for a in report["approvals"]] == ["allowed-once"] * 2
    if budget:
        assert list(observed) == ["read-1", "grep-1", "read-2", "edit-1", "write-1"]
        assert case.bug not in observed["read-1"] and case.bug in observed["read-2"]
        assert all(estimate(observed[k]) <= budget for k in ("read-1", "grep-1", "read-2"))
    else:
        assert list(observed) == ["read-1", "edit-1", "write-1"]
        assert case.bug in observed["read-1"]
    assert (work / case.target).read_text("utf-8") == case.source.replace(case.bug, case.fix)
    assert (work / case.new_test).read_text("utf-8") == case.regression
