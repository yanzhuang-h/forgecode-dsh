"""Exercise model-visible adaptive reads using the real dsh runtime on loopback."""

import json
import re

import pytest

from forgecode_dsh import fixture, runtime
from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.preview import estimate


def read_sequence(root, home, calls, *, sources, tests=(), adaptive=True):
    results = []

    def respond(messages):
        _, history = fixture._history(messages)
        results[:] = history
        if len(results) == len(calls):
            return {"type": "text", "text": "Finished"}
        return {
            "type": "tool_use",
            "id": f"read-{len(results)}",
            "name": "read",
            "input": calls[len(results)],
        }

    with runtime.AgentRuntime(
        root,
        home,
        demo=True,
        eval_model="script-reference",
        block_handler=respond,
        tool_budget=256,
        focus_symbols=("timeout_seconds",),
        adaptive_preview=adaptive,
        timeout=40,
    ) as agent:
        agent.run("Inspect timeout_seconds.", sources, tests=tests)
    assert len(calls) == len(results)
    assert "forgecodePreview" not in json.dumps(results)
    tools = [s for s in agent.last_spans if s["kind"] == "tool"]
    assert len(tools) == len(calls)
    assert all(str(arg["file_path"]) not in json.dumps(tools) for arg in calls)
    return [r["content"][0]["text"] for r in results], tools


@pytest.mark.integration
def test_adaptive_expands_repeated_reads_and_protects_test_context(tmp_path):
    case = CASES["timeout-units"]
    root = tmp_path / "work"
    root.mkdir()
    (root / "tests").mkdir()
    test = "tests/test_client.py"
    for name in (case.target, "another.py", test):
        (root / name).write_text(case.source)
    target = {"file_path": case.target}
    other = {"file_path": "another.py"}
    read_test = {"file_path": test}
    texts, tools = read_sequence(
        root,
        tmp_path / "home",
        [target, read_test, other, target, {**target, "offset": 2, "limit": 2}],
        sources=[case.target, "another.py"],
        tests=[test],
    )
    first, test_preview, unrelated, again, narrow = texts
    assert "earlier lines omitted" in first and "later lines omitted" in first
    assert "End of file" not in first
    assert "def timeout_seconds" in first and case.bug in first
    assert "def scheduler_config" in first and "timeout_seconds(worker_budget" in first
    numbered = re.findall(r"^(\d+): (.*)$", first, flags=re.MULTILINE)
    lines = case.source.splitlines()
    nums = [int(n) for n, _ in numbered]
    assert nums == list(range(nums[0], nums[-1] + 1))
    assert all(lines[int(n) - 1] == line for n, line in numbered)
    assert max(map(estimate, [first, unrelated])) <= 256
    for text in (test_preview, again):
        assert 256 < estimate(text) <= 1024
        assert "End of file" in text and "ForgeCode:" not in text
        assert "def parse_policy" in text and "def heartbeat_interval" in text
    assert "3: import math" in narrow and "timeout_seconds" not in narrow
    assert [t["trimmed"] for t in tools] == [True, False, True, False, False]
    assert [t["after_tokens"] for t in tools] == list(map(estimate, texts))
    assert tools[0]["before_tokens"] == tools[3]["after_tokens"]
    assert (root / case.target).read_text() == case.source

    # A fresh session gets no expanded allowance inherited from an earlier repair.
    fresh, _ = read_sequence(root, tmp_path / "fresh", [target], sources=[case.target])
    assert fresh == [first]


@pytest.mark.integration
def test_adaptive_range_recovery_stays_bounded_and_does_not_replace_errors(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    (root / "large.py").write_text("".join(f"# row {i:03d} 🟢\n" for i in range(500)))
    target = {"file_path": "large.py"}
    texts, tools = read_sequence(
        root,
        tmp_path / "home",
        [target, {**target, "offset": 51, "limit": 100}, target, {"file_path": "no.py"}],
        sources=["large.py"],
    )
    first, narrow, repeat, error = texts
    assert estimate(first) <= 256 < estimate(repeat) <= 1024
    assert "lines omitted" in first and "lines omitted" in repeat
    assert 256 < estimate(narrow) <= 1024 and "ForgeCode:" not in narrow
    assert "51: # row 050" in narrow and "150: # row 149" in narrow
    assert tools[-1]["status"] == "error" and "before_tokens" not in tools[-1]
    assert "ForgeCode:" not in error


@pytest.mark.integration
def test_original_focused_policy_still_applies_its_budget_on_repeat(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    case = CASES["timeout-units"]
    (root / case.target).write_text(case.source)
    target = {"file_path": case.target}
    texts, tools = read_sequence(
        root, tmp_path / "home", [target, target], sources=[case.target], adaptive=False
    )
    assert texts[0] == texts[1] and estimate(texts[1]) <= 256
    assert "def scheduler_config" not in texts[0]
    assert all(tool["trimmed"] for tool in tools)
