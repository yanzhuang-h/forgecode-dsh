"""End-to-end chat traces across separate terminal sessions without an external model."""

import json
from unittest.mock import MagicMock

import pytest

from forgecode_dsh import chat, fixture, runtime, trace


def _commands(monkeypatch, *items):
    lines = iter(items)
    monkeypatch.setattr("builtins.input", lambda _: next(lines))


def _session(tmp_path):
    (root,) = (tmp_path / "forgecode-dsh").iterdir()
    return root


@pytest.mark.integration
def test_trace_persists_real_tool_and_test_across_chat_resume(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private-key-483")
    harness = runtime.DeepSeekHarness
    seen = []

    def reply(messages):
        seen.append(json.dumps(messages))
        prompts, results = fixture._history(messages)
        if len(prompts) == 1 and not results:
            return {
                "type": "tool_use",
                "id": "private-call-483",
                "name": "read",
                "input": {"file_path": fixture.TARGET},
            }
        return {"type": "text", "text": "private-answer-483"}

    monkeypatch.setattr(fixture, "_next_block", reply)
    with fixture.scripted_model() as url:

        def launch(**kwargs):
            kwargs.update(base_url=url, api_key="local-only")
            return harness(**kwargs)

        monkeypatch.setattr(runtime, "DeepSeekHarness", launch)
        _commands(monkeypatch, "private-prompt-483", ":test", "y", ":quit")
        assert chat.chat(timeout=20) == 0
        root = _session(tmp_path)
        first = trace.read_trace(root)
        assert first["kind"] == "chat" and first["status"] == "failed"
        assert first["summary"]["tool_calls"] == 1
        (tool,) = [s for s in first["spans"] if s["kind"] == "tool"]
        assert tool["name"] == "read" and tool["status"] == "ok"
        (check,) = [s for s in first["spans"] if s["kind"] == "pytest"]
        assert (check["name"], check["attempt"], check["passed"], check["failed"]) == (
            "chat",
            1,
            2,
            1,
        )
        _commands(monkeypatch, "resume-483", ":trace", ":quit")
        assert chat.chat(resume=root.name, timeout=20) == 0

    path = root / "trace.json"
    data = trace.read_trace(path)
    assert data["status"] == "completed"
    assert [row["status"] for row in data["attempts"]] == ["completed", "completed"]
    assert data["spans"][: len(first["spans"])] == first["spans"]
    assert all(s["start_ms"] >= first["duration_ms"] for s in data["spans"] if s["attempt"] == 2)
    assert [s["name"] for s in data["spans"] if s["kind"] == "runtime"] == ["start", "resume"]
    assert data["summary"]["tool_calls"] == 1 and data["summary"]["messages"] >= 3
    assert str(path) in capsys.readouterr().out
    # Confirm these were present in actual requests and private session state.
    assert all(
        key in seen[-1] for key in ("private-prompt-483", "private-answer-483", "resume-483")
    )
    assert "test_read_not_found" in (root / "session.json").read_text()
    raw = path.read_text()
    for secret in (
        "private-",
        "resume-483",
        "test_read_not_found",
        "AssertionError",
        "def summarize",
        fixture.TARGET,
        str(tmp_path),
        root.name,
    ):
        assert secret not in raw


def test_only_active_time_counts_even_before_first_prompt_and_after_resume(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    clock = [0]
    monkeypatch.setattr(trace, "monotonic_ns", lambda: clock[0] * 1_000_000)
    lines = iter([":test", "n", ":test", "y", "question", ":quit", "follow-up", ":quit"])

    def read(_):
        # Includes thinking time before answering the host's pytest confirmation.
        clock[0] += 100_000
        return next(lines)

    def test(*args, **kwargs):
        clock[0] += 11
        return {
            "passed": 1,
            "failed": 0,
            "errors": 0,
            "skipped": 0,
            "exit_code": 0,
            "elapsed_ms": 11,
            "preview": "private-test-output",
        }

    def ask(prompt, sources, *, resume):
        assert "private-test-output" in prompt
        clock[0] += 17 if resume else 13
        return {"response": "private-answer", "approvals": [], "finish_reason": "completed"}

    agent = MagicMock()
    agent.__enter__.return_value = agent
    agent.run.side_effect = ask
    agent.last_spans = []
    monkeypatch.setattr(chat, "AgentRuntime", lambda *a, **kw: agent)
    monkeypatch.setattr(chat, "run_tests", test)
    monkeypatch.setattr("builtins.input", read)
    assert chat.chat() == 0
    root = _session(tmp_path)
    assert trace.read_trace(root)["duration_ms"] == 24
    clock[0] += 86_400_000
    assert chat.chat(resume=root.name) == 0
    data = trace.read_trace(root)
    assert data["duration_ms"] == 41
    assert data["summary"]["pytest_ms"] == 11
    assert [
        (s["attempt"], s["start_ms"], s["duration_ms"])
        for s in data["spans"]
        if s["kind"] in ("agent", "pytest")
    ] == [(0, 0, 11), (1, 11, 13), (2, 24, 17)]
    assert "private-" not in (root / "trace.json").read_text()


@pytest.mark.parametrize(
    ("error", "status", "span_status"),
    [
        (runtime.ApprovalTimeout, "approval_timeout", "timeout"),
        (TimeoutError, "runtime_timeout", "timeout"),
        (RuntimeError, "runtime_error", "error"),
        (KeyboardInterrupt, "interrupted", "interrupted"),
    ],
)
def test_interruption_is_persisted_without_exposing_error_text(
    tmp_path, monkeypatch, error, status, span_status
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    agent = MagicMock()
    agent.__enter__.return_value = agent
    agent.run.side_effect = error("private-diagnostic")
    agent.last_spans = [
        {
            "kind": "tool",
            "name": "read",
            "start_ms": 0,
            "status": "incomplete",
            "tool_id": 1,
            "arguments": "private-content",
            "call_id": "private-call",
        }
    ]
    monkeypatch.setattr(chat, "AgentRuntime", lambda *a, **kw: agent)
    _commands(monkeypatch, "private-command", ":quit")
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            chat.chat()
    else:
        assert chat.chat() == 0
    root = _session(tmp_path)
    data = trace.read_trace(root)
    assert data["attempts"][0]["status"] == data["status"] == status
    (turn,) = [row for row in data["spans"] if row["kind"] == "agent"]
    assert turn["status"] == span_status
    assert data["summary"]["tool_calls"] == 1 and data["summary"]["tool_ms"] is None
    assert "private-" not in (root / "trace.json").read_text()
    agent.run.assert_called_once()


def test_interrupted_host_test_leaves_trace_without_false_result(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(chat, "run_tests", MagicMock(side_effect=KeyboardInterrupt))
    _commands(monkeypatch, ":test", "y")
    with pytest.raises(KeyboardInterrupt):
        chat.chat()
    root = _session(tmp_path)
    data = trace.read_trace(root)
    assert not data["attempts"]
    (check,) = data["spans"]
    assert check["kind"] == "pytest" and check["passed"] is None
    assert check["status"] == data["status"] == "interrupted"
    assert "check" not in json.loads((root / "session.json").read_text())


def test_damaged_trace_does_not_block_session_or_overwrite_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    _commands(monkeypatch, ":quit", ":test", "y", ":quit")
    assert chat.chat() == 0
    root = _session(tmp_path)
    path = root / "trace.json"
    path.write_bytes(b"corrupt trace")
    assert chat.chat(resume=root.name) == 0
    assert path.read_bytes() == b"corrupt trace"
    assert "1 failed" in json.loads((root / "session.json").read_text())["check"]["summary"]
