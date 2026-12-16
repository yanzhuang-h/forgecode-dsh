"""Calibrate model-visible rereads on small, medium and long Python modules."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from forgecode_dsh import runtime
from forgecode_dsh.eval_cases import ALL_CASES, CASES, LENGTH_CASES


def test_length_controls_are_opt_in():
    assert list(LENGTH_CASES) == ["timeout-short", "timeout-units", "timeout-long"]
    assert len(CASES) == 4 and len(ALL_CASES) == 6
    medium = CASES["timeout-units"]
    assert LENGTH_CASES[medium.id] is medium
    assert len({c.fingerprint for c in ALL_CASES.values()}) == 6
    for case in LENGTH_CASES.values():
        assert case.source.count(case.bug) == 1
        for field in (
            "task",
            "target",
            "function",
            "bug",
            "fix",
            "partial",
            "public",
            "regression",
            "hidden",
        ):
            assert getattr(case, field) == getattr(medium, field)
        assert '"timeout": timeout_seconds(worker_budget(policy))' in case.source


def test_reread_needs_source_evidence_and_stops_after_denial():
    case = LENGTH_CASES["timeout-units"]
    respond = case.handler("script-reread")
    history = []
    notice = "[ForgeCode: earlier lines omitted. Use read with offset and limit.]"

    def step(call_id, value, **extra):
        history.append(dict(type="tool_result", tool_use_id=call_id, content=value, **extra))
        messages = [{"role": "user", "content": history}]
        block = respond(messages)
        assert respond(messages) == block
        return block

    assert respond([])["id"] == "glob-1"
    assert step("glob-1", case.target)["id"] == "read-1"
    assert step("read-1", notice)["id"] == "read-2"
    broad = step("read-2", case.bug)
    assert broad["id"] == "read-3" and broad["input"] == {"file_path": case.target}
    assert step("read-3", notice)["id"] == "grep-1"
    window = step("grep-1", "Line 19: def timeout_seconds(millis: int) -> int:")
    assert window["input"] == {"file_path": case.target, "offset": 19, "limit": 5}
    assert step("read-4", "21: " + case.bug)["id"] == "edit-1"
    assert step("edit-1", "", is_error=True)["type"] == "text"
    history.clear()
    assert step("unknown", case.bug)["type"] == "text"


@pytest.fixture
def eval_root():
    # The dsh read header includes its absolute file path. Keep that part
    # constant across hosts and avoid a longer path for each pytest parameter.
    with TemporaryDirectory(prefix="forgecode-", dir="/tmp") as folder:
        yield Path(folder)


@pytest.mark.integration
@pytest.mark.parametrize("case_id", LENGTH_CASES)
def test_reread_profile_sees_real_dsh_source_lengths(eval_root, case_id):
    case = LENGTH_CASES[case_id]
    work, external = eval_root / "work", eval_root / "external"
    work.mkdir()
    external.mkdir()
    case.create(work, external)
    profile = "script-reread"
    with runtime.AgentRuntime(
        work,
        eval_root / "home",
        demo=True,
        eval_model=profile,
        block_handler=case.handler(profile),
        timeout=45,
    ) as ar:
        report = ar.run(
            case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
        )
    tools = [s for s in ar.last_spans if s["kind"] == "tool"]
    assert [s["name"] for s in tools] == ["glob", "read", "read", "edit", "write"]
    size = tools[1]["after_tokens"]
    if case_id == "timeout-short":
        assert size <= 256
    elif case_id == "timeout-long":
        assert size > 1500
    else:
        assert 256 < size < 1024
    assert [a["outcome"] for a in report["approvals"]] == ["allowed-once"] * 2
    assert (work / case.target).read_text() == case.source.replace(case.bug, case.fix)
    assert (work / case.new_test).read_text() == case.regression
