"""Check focused Python reads on the actual dsh tool path and local scripted endpoint."""

import json
import re

import pytest

from forgecode_dsh import fixture, runtime
from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.preview import estimate


@pytest.mark.integration
def test_focused_preview_avoids_search_and_reread(tmp_path):
    case = CASES["timeout-units"]
    work = tmp_path / "work"
    external = tmp_path / "external"
    work.mkdir()
    external.mkdir()
    case.create(work, external)
    profile = "script-reference"
    script = case.handler(profile)
    observed = {}

    def respond(messages):
        _, results = fixture._history(messages)
        for result in results:
            observed[result["tool_use_id"]] = result["content"][0]["text"]
        return script(messages)

    with runtime.AgentRuntime(
        work,
        tmp_path / "home",
        demo=True,
        eval_model=profile,
        block_handler=respond,
        tool_budget=256,
        focus_symbols=(case.function,),
        timeout=30,
    ) as session:
        report = session.run(
            case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
        )

    assert list(observed) == ["read-1", "edit-1", "write-1"]
    preview = observed["read-1"]
    assert estimate(preview) <= 256
    assert "earlier lines omitted" in preview and "later lines omitted" in preview
    assert f"def {case.function}(" in preview and case.bug in preview
    assert case.fix not in preview and "test_large_integer_remainder" not in preview
    assert "def parse_policy(" not in preview and "def heartbeat_interval(" not in preview
    assert "End of file" not in preview
    lines = case.source.splitlines()
    numbered = re.findall(r"^(\d+): (.*)$", preview, flags=re.MULTILINE)
    assert numbered
    for n, line in numbered:
        assert line == lines[int(n) - 1]
    ids = [int(n) for n, _ in numbered]
    assert ids == list(range(ids[0], ids[-1] + 1))

    read, edit, write = [span for span in session.last_spans if span["kind"] == "tool"]
    assert read["trimmed"] and read["after_tokens"] == estimate(preview)
    assert "trimmed" not in edit and "trimmed" not in write
    assert [a["outcome"] for a in report["approvals"]] == ["allowed-once"] * 2
    assert (work / case.target).read_text() == case.source.replace(case.bug, case.fix)
    assert (work / case.new_test).read_text() == case.regression


@pytest.mark.integration
def test_focused_preview_preserves_scope_and_falls_back_on_nonmatch(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    padding = "".join(f"# padding {i:03d} 😀\n" for i in range(120))
    distractors = "# def fetch():\ndef fetch_more():\n    return fetch()\n"
    source = (
        distractors
        + padding
        + "class Queue:\n"
        + "    @staticmethod\n"
        + "    async def fetch(\n"
        + "        key,\n"
        + "    ):\n"
        + "        return key\n"
        + "    def save(self): pass\n"
        + padding
    )
    (work / "queue.py").write_text(source)
    (work / "other.py").write_text(distractors + padding)
    calls = [
        {"file_path": "queue.py"},
        {"file_path": "other.py"},
        {"file_path": "queue.py", "offset": 2, "limit": 2},
        {"file_path": "../outside.py"},
    ]
    observed = []

    def respond(messages):
        _, results = fixture._history(messages)
        observed[:] = results
        if len(results) == len(calls):
            return {"type": "text", "text": "Done."}
        return {
            "type": "tool_use",
            "id": f"read-{len(results)}",
            "name": "read",
            "input": calls[len(results)],
        }

    with runtime.AgentRuntime(
        work,
        tmp_path / "home",
        demo=True,
        eval_model="script-reference",
        block_handler=respond,
        tool_budget=256,
        focus_symbols=("fetch",),
        timeout=30,
    ) as session:
        session.run("Inspect fetch.", ["queue.py", "other.py"])

    assert "forgecodePreview" not in json.dumps(observed)
    first, fallback, narrow = [result["content"][0]["text"] for result in observed[:3]]
    assert max(map(estimate, (first, fallback, narrow))) <= 256
    assert "@staticmethod" in first and "async def fetch(" in first and "return key" in first
    assert "fetch_more" not in first and "def save(" not in first
    assert "def fetch_more(" in fallback and "padding 119 😀" in fallback
    assert "lines omitted" in fallback and "earlier lines omitted" not in fallback
    assert "def fetch_more(" in narrow and "ForgeCode:" not in narrow
    assert observed[-1]["is_error"] and "lines omitted" not in str(observed[-1])
    assert (work / "queue.py").read_text() == source
