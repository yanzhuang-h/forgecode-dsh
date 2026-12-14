"""Lifecycle tests for a CLI-owned dsh process."""

import json
import os
from threading import Event
from unittest.mock import Mock

import pytest
from deepseek_harness import RunResult

from forgecode_dsh import chat, fixture, runtime


def test_local_commands_do_not_start_dsh(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock())
    monkeypatch.setattr("builtins.input", Mock(side_effect=[":status", ":files", EOFError]))
    assert chat.chat() == 0
    runtime.DeepSeekHarness.assert_not_called()


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError])
def test_failed_handshake_closes_client(tmp_path, monkeypatch, failure):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    sdk = Mock()
    sdk.start_session.side_effect = failure
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock(return_value=sdk))
    with runtime.AgentRuntime(tmp_path, tmp_path / "home", chat_id="fc-test", timeout=2) as agent:
        with pytest.raises(failure):
            agent.run("first", [])
        sdk.close.assert_called_once()
        assert not agent.history_started
        assert os.environ["DEEPSEEK_API_KEY"] == "local-only"
    sdk.close.assert_called_once()


def test_turn_timeout_and_scope_reload(tmp_path, monkeypatch):
    """A stuck turn and its reader must both be released before a new input."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    monkeypatch.setenv("HOST_ONLY", "sentinel")
    sessions = []
    inputs = []

    class Harness:
        def __init__(self, **kwargs):
            self.client = self
            self.stopped = Event()
            self.reading = Event()
            self.reads = 0
            sessions.append(self)

        def start_session(self, session_id):
            assert "HOST_ONLY" not in os.environ
            assert len(sessions) == 1
            return self

        def resume_session(self, session_id, options):
            assert sessions[-2].stopped.is_set()
            assert session_id == "fc-test" and options["permission_mode"] == "read-only"
            return self

        def run(self, prompt, *, on_notification):
            assert os.environ["HOST_ONLY"] == "sentinel"
            inputs.append(prompt)
            if prompt == "block":
                assert self.stopped.wait(2)
                raise RuntimeError("stopped")
            assert self.reading.wait(2)
            return RunResult("fc-test", "done", "completed", [], [])

        def next_request(self):
            self.reads += 1
            self.reading.set()
            assert self.stopped.wait(3)
            raise RuntimeError("closed")

        def close(self):
            self.stopped.set()

    monkeypatch.setattr(runtime, "DeepSeekHarness", Harness)
    with runtime.AgentRuntime(tmp_path, tmp_path / "home", chat_id="fc-test", timeout=2) as agent:
        assert agent.run("first", [])["runtime_mode"] == "start"
        assert agent.run("second", [], resume=True)["runtime_mode"] == "reuse"
        agent.timeout = 0.1
        with pytest.raises(TimeoutError):
            agent.run("block", [], resume=True)
        assert len(sessions) == 1 and sessions[0].stopped.is_set()
        assert sessions[0].reads == 1
        agent.timeout = 2
        assert agent.run("third", [], resume=True)["runtime_mode"] == "resume"
        assert agent.run("fourth", ["added.py"], resume=True)["runtime_mode"] == "resume"
        assert "added.py" in (tmp_path / "home/scope.yml").read_text()
    assert len(sessions) == 3 and all(s.stopped.is_set() for s in sessions)
    assert inputs == ["first", "second", "block", "third", "fourth"]


@pytest.mark.integration
def test_first_approval_timeout_keeps_history_without_replay(tmp_path, monkeypatch):
    """Interrupt the first write before a reply, then explicitly reopen the chat."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    sdk = runtime.DeepSeekHarness
    requests = []

    def launch(**kwargs):
        kwargs.update(base_url=url, api_key="local-only")
        return sdk(**kwargs)

    def reply(messages):
        requests.append(json.dumps(messages))
        if "create sample-239" in json.dumps(messages[-1]):
            return {
                "type": "tool_use",
                "id": "write-first",
                "name": "write",
                "input": {
                    "file_path": "note.py",
                    "content": "VALUE = 1",
                    "sandbox_permissions": "workspace-write",
                    "justification": "Create note.",
                },
            }
        return {"type": "text", "text": "recovered"}

    monkeypatch.setattr(fixture, "_next_block", reply)
    monkeypatch.setattr(runtime, "DeepSeekHarness", launch)
    monkeypatch.setattr(runtime, "_decide", Mock(side_effect=runtime.ApprovalTimeout))
    monkeypatch.setattr(
        "builtins.input", Mock(side_effect=["create sample-239", ":quit", "check history", ":quit"])
    )
    with fixture.scripted_model() as url:
        assert chat.chat(timeout=15) == 0
        (root,) = (tmp_path / "forgecode-dsh").iterdir()
        state = json.loads((root / "session.json").read_text())
        assert state["turns"] == 0 and state["interrupted"] == "approval_timeout"
        assert chat.chat(resume=root.name, timeout=15) == 0
    assert (
        len(requests) == 2 and "create sample-239" in requests[1] and "check history" in requests[1]
    )
    assert not (root / "b/note.py").exists()
    runtime._decide.assert_called_once()
    rows = [json.loads(line) for line in (root / "turns.jsonl").read_text().splitlines()]
    assert [r["finish_reason"] for r in rows] == ["approval_timeout", "completed"]
    assert rows[1]["runtime_mode"] == "resume" and not rows[1]["approvals"]
