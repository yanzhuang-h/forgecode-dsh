"""Test recovery and host evidence without sending a prompt to any provider."""

import json
from unittest.mock import Mock

import pytest

from forgecode_dsh import chat, fixture, runtime
from forgecode_dsh.runtime import ApprovalTimeout
from forgecode_dsh.workspace import prepare_chat


def test_lock_and_session_boundaries(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    with chat._lock(tmp_path), pytest.raises(ValueError, match="active"), chat._lock(tmp_path):
        pytest.fail("second owner acquired lock")
    with pytest.raises(ValueError, match="session ID"):
        chat.chat(resume="../bypass")
    with pytest.raises(ValueError, match="Unknown"):
        chat.chat(resume="0123456789ab")


def test_host_verification_and_timeout(tmp_path, monkeypatch, capsys):
    prepare_chat(None, tmp_path)
    state = {"turns": 0}
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert chat._verification(state, {}) == "not run"
    chat._test(tmp_path, state)
    work = tmp_path / "b"
    assert "1 failed" in chat._verification(state, chat._manifest(work))
    monkeypatch.setattr(chat, "run_agent", Mock(side_effect=ApprovalTimeout("hidden")))
    chat._turn(tmp_path, state, "Please fix it", 10)
    assert "Latest host pytest result" in chat.run_agent.call_args.args[2]
    assert state["interrupted"] == "approval_timeout"
    assert state["turns"] == 0
    assert "hidden" not in (tmp_path / "turns.jsonl").read_text()
    (work / fixture.TARGET).write_text("def summarize(calls): return (1, 1, 0)\n")
    assert "stale" in chat._verification(state, chat._manifest(work))
    chat._turn(tmp_path, state, "Check again", 10)
    assert "Latest host pytest result" not in chat.run_agent.call_args.args[2]
    chat._trace(tmp_path)
    assert "approval_timeout" in capsys.readouterr().out


@pytest.mark.integration
def test_resume_from_second_process_lifetime(tmp_path, monkeypatch, capsys):
    """Recreate the runtime and confirm its outgoing message has the original conversation."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-sentinel-key")
    original = runtime.DeepSeekHarness
    seen = []

    def reply(messages):
        history = json.dumps(messages)
        seen.append(history)
        answer = "second response" if "resume question" in history else "first response"
        return {"type": "text", "text": answer}

    monkeypatch.setattr(fixture, "_next_block", reply)
    with fixture.scripted_model() as url:

        def launch(**kwargs):
            kwargs.update(base_url=url, api_key="local-only")
            return original(**kwargs)

        monkeypatch.setattr(runtime, "DeepSeekHarness", launch)
        lines = iter(["remember case-472", ":quit", "resume question", ":trace", ":quit"])
        monkeypatch.setattr("builtins.input", lambda _: next(lines))
        assert chat.chat() == 0
        (root,) = (tmp_path / "forgecode-dsh").iterdir()
        assert chat.chat(resume=root.name) == 0

    assert any(
        all(term in s for term in ("case-472", "first response", "resume question")) for s in seen
    )
    assert json.loads((root / "session.json").read_text())["turns"] == 2
    timeline = (root / "turns.jsonl").read_text()
    assert all(
        text not in timeline for text in ("local-sentinel-key", "second response", "case-472")
    )
    assert all(json.loads(line)["metrics"]["steps"] for line in timeline.splitlines())
    assert "second response" in capsys.readouterr().out
