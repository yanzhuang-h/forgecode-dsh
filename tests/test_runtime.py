"""Lifecycle tests for a CLI-owned dsh process."""

import json
import os
from threading import Event
from unittest.mock import Mock

import pytest
from deepseek_harness import Notification, RunResult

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
        (startup,) = agent.last_spans
        assert (startup["kind"], startup["name"]) == ("runtime", "start")
        assert startup["status"] == ("interrupted" if failure is KeyboardInterrupt else "error")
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
                event = {"type": "step/start", "data": {"turn": 2, "step": 9}}
                on_notification(
                    Notification("session.event", {"sessionId": "fc-test", "event": event})
                )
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
        startup, partial = agent.last_spans
        assert (startup["name"], startup["status"]) == ("reuse", "ok")
        assert (partial["kind"], partial["status"], partial["step"]) == ("step", "incomplete", 9)
        assert len(sessions) == 1 and sessions[0].stopped.is_set()
        assert sessions[0].reads == 1
        agent.timeout = 2
        assert agent.run("third", [], resume=True)["runtime_mode"] == "resume"
        (resumed,) = agent.last_spans
        assert resumed["name"] == "resume"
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
    instances = []

    def record_session(*args, **kwargs):
        agent = runtime.AgentRuntime(*args, **kwargs)
        instances.append(agent)
        return agent

    monkeypatch.setattr(chat, "AgentRuntime", record_session)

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
    first_spans = instances[0].last_spans
    (approval,) = [span for span in first_spans if span["kind"] == "approval"]
    (tool,) = [span for span in first_spans if span["kind"] == "tool"]
    assert approval["status"] == "timeout" and approval["tool_id"] == tool["tool_id"]
    assert approval["duration_ms"] >= 0 and tool["name"] == "write"
    assert all(key not in json.dumps(first_spans) for key in ("write-first", "note.py", "case-239"))
    assert instances[1].last_spans[0]["name"] == "resume"
    rows = [json.loads(line) for line in (root / "turns.jsonl").read_text().splitlines()]
    assert [r["finish_reason"] for r in rows] == ["approval_timeout", "completed"]
    assert rows[1]["runtime_mode"] == "resume" and not rows[1]["approvals"]


def test_startup_time_counts_before_sending_a_prompt(tmp_path, monkeypatch):
    clock = iter([1.0, 4.0])
    monkeypatch.setattr(runtime, "monotonic", lambda: next(clock))
    with runtime.AgentRuntime(tmp_path, tmp_path / "home", timeout=2, demo=True) as session:
        monkeypatch.setattr(session, "_start", Mock())
        pool = Mock()
        session._pool = pool
        with pytest.raises(TimeoutError, match="startup"):
            session.run("never sent", [])
        pool.submit.assert_not_called()
        assert session.last_spans[0]["status"] == "timeout"


@pytest.mark.integration
def test_approval_spans_use_local_ids_and_stay_out_of_sdk_report(tmp_path):
    work, acceptance = tmp_path / "work", tmp_path / "acceptance"
    work.mkdir()
    acceptance.mkdir()
    fixture.create_fixture(work, acceptance)
    with runtime.AgentRuntime(
        work, tmp_path / "home", timeout=20, demo=True, deny="write"
    ) as agent:
        result = agent.run(
            "synthetic-prompt-328",
            [fixture.TARGET],
            tests=["tests/test_calculator.py"],
            new_test=fixture.NEW_TEST,
        )
    assert "spans" not in result and "last_spans" not in result
    spans = agent.last_spans
    assert spans[0]["name"] == "start" and spans[0]["start_ms"] == 0
    assert spans[0]["duration_ms"] <= result["elapsed_ms"]
    assert not any(
        key in json.dumps(spans)
        for key in ("synthetic-prompt-328", "edit-1", "write-1", fixture.TARGET)
    )
    approval = [row for row in spans if row["kind"] == "approval"]
    assert [(row["name"], row["status"]) for row in approval] == [
        ("edit", "allowed-once"),
        ("write", "rejected"),
    ]
    tools = {row["tool_id"]: row["name"] for row in spans if row["kind"] == "tool"}
    assert all(tools[row["tool_id"]] == row["name"] for row in approval)


@pytest.mark.parametrize("broken_init", [True, False])
def test_tracing_failure_never_drops_a_prompt_or_exposes_diagnostics(
    tmp_path, monkeypatch, broken_init
):
    error = RuntimeError("diagnostic-sentinel")
    trace = Mock()
    trace.observe.side_effect = trace.finish.side_effect = error
    monkeypatch.setattr(
        runtime, "TurnTrace", Mock(side_effect=error if broken_init else None, return_value=trace)
    )
    sdk = Mock()
    stopped = Event()
    sdk.close.side_effect = stopped.set
    sdk.client.next_request.side_effect = lambda: stopped.wait(2)
    session = sdk.start_session.return_value

    def run(prompt, *, on_notification):
        on_notification(
            Notification(
                "session.event",
                {
                    "sessionId": "fc-demo",
                    "event": {"type": "step/start", "data": {"turn": 1, "step": 1}},
                },
            )
        )
        return RunResult("fc-demo", "done", "completed", [], [])

    session.run.side_effect = run
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock(return_value=sdk))
    with runtime.AgentRuntime(tmp_path, tmp_path / "home", chat_id="fc-demo", timeout=3) as agent:
        assert agent.run("first", [])["finish_reason"] == "completed"
    assert agent.history_started
    session.run.assert_called_once()
    (startup,) = agent.last_spans
    assert startup["kind"] == "runtime" and "diagnostic-sentinel" not in json.dumps(startup)
    if not broken_init:
        trace.observe.assert_called_once()
        trace.finish.assert_called_once()
