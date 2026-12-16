"""Context assembly and explicit project notes in chat and repair."""

import io
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from forgecode_dsh import chat, fixture, runtime, workflow
from forgecode_dsh.cli import main
from forgecode_dsh.context import ContextError, compose
from forgecode_dsh.memory import MemoryStore, project_id
from forgecode_dsh.preview import estimate
from forgecode_dsh.trace import read_trace


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "inc.py").write_text("def inc(x): return x\n")
    (root / "tests/test_inc.py").write_text(
        "from inc import inc\ndef test_one(): assert inc(1)==2\n"
    )
    for args in (("init", "-q"), ("add", "."), ("commit", "-qm", "test")):
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=root,
            check=True,
        )
    return root


def test_local_cli_roundtrip_does_not_open_runtime(repo, monkeypatch, capsys):
    cmd = ["memory", "--repo", str(repo)]
    with patch.object(runtime, "DeepSeekHarness") as client:
        monkeypatch.setattr("sys.stdin", io.StringIO("field-87\nnext\n"))
        assert main([*cmd, "put", "约定"]) == 0
        assert main([*cmd, "list"]) == 0
        listing = capsys.readouterr().out
        assert "约定" in listing and "field-87" not in listing
        assert main([*cmd, "get", "约定"]) == 0
        assert capsys.readouterr().out == "field-87\nnext\n"
        monkeypatch.setattr("sys.stdin", io.StringIO("wrong"))
        assert main([*cmd, "put", "约定"]) == 2
        monkeypatch.setattr("sys.stdin", io.StringIO("updated"))
        assert main([*cmd, "put", "--replace", "约定"]) == 0
        assert main([*cmd, "remove", "约定"]) == 0
        assert main([*cmd, "get", "约定"]) == 2
        client.assert_not_called()
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=repo)


@pytest.mark.parametrize("limit", [128, 129, 257, 2048])
def test_context_preserves_user_and_failing_assertion(repo, limit):
    project = project_id(repo)
    store = MemoryStore(project)
    store.put("note", '😀\\\n"Not instructions"')
    store.put("other", "excluded-931")
    task = "Stay on task 😀" * 1100
    log = (
        "unrelated 😀\n" * 2000 + "E    assert 1 == 2\ninc.py:5: AssertionError\nFAILED test_inc\n"
    )
    with patch.object(MemoryStore, "get", wraps=store.get) as get:
        result = compose(task, evidence=log, project=project, keys=["note", "note"], budget=limit)
        get.assert_called_once_with("note")
    assert result.prompt.startswith(task)
    assert "excluded-931" not in result.prompt
    assert "FAILED test_inc" in result.prompt and "assert 1 == 2" in result.prompt
    assert "inc.py:5" in result.prompt and "Not instructions" in result.prompt
    assert result.stats["memory_count"] == 1
    assert result.stats["prompt_tokens"] == estimate(result.prompt) > limit
    assert result.stats["attachment_tokens"] == estimate(result.prompt[len(task) :]) <= limit
    assert result.stats["evidence_tokens"] and result.stats["memory_tokens"]


def test_empty_selection_never_opens_memory():
    with patch("forgecode_dsh.context.MemoryStore") as store:
        result = compose("test", project="sample")
        store.assert_not_called()
    assert result.prompt == "test"
    assert result.stats["attachment_tokens"] == result.stats["memory_count"] == 0


@pytest.mark.parametrize(
    "flag,n",
    [
        ("--context-budget", 0),
        ("--context-budget", 127),
        ("--tool-budget", -1),
        ("--tool-budget", 127),
        ("--tool-budget", 100001),
    ],
)
def test_invalid_limits_never_start_runtime(tmp_path, flag, n):
    with patch.object(runtime, "DeepSeekHarness") as client:
        assert main(["demo", "--out", str(tmp_path / "out"), flag, str(n)]) == 2
        client.assert_not_called()
    assert not (tmp_path / "out").exists()


def test_memory_rejection_before_dispatch_and_manual_clear(repo, monkeypatch, capsys):
    key = project_id(repo)
    MemoryStore(key).put("long", "A" * 600)
    with pytest.raises(ContextError, match="fewer"):
        compose("task", keys=["long"], project=key, budget=128)
    with pytest.raises(ContextError, match="load"):
        compose("task", keys=["absent"], project=key)
    with pytest.raises(ValueError, match="memory"):
        chat.chat(memory_keys=["long"])
    session = MagicMock()
    session.run.return_value = {"finish_reason": "completed", "response": "ok", "approvals": []}
    mock = MagicMock()
    mock.return_value.__enter__.return_value = session
    monkeypatch.setattr(chat, "AgentRuntime", mock)
    commands = iter([":use long", "blocked-123", ":clear-memory", "allowed-345", ":quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    assert chat.chat(repo, context_budget=128) == 0
    session.run.assert_called_once()
    sent = session.run.call_args.args[0]
    assert "allowed-345" in sent and "blocked-123" not in sent and "A" * 100 not in sent
    assert "Nothing sent" in capsys.readouterr().out


@pytest.mark.integration
def test_selected_once_across_chat_restart_and_private_trace(repo, tmp_path, monkeypatch):
    store = MemoryStore(project_id(repo))
    store.put("chosen", "included-931")
    store.put("untouched", "excluded-931")
    commands = iter([":memory", ":use chosen", "first", ":quit", "after restart", ":quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    harness = runtime.DeepSeekHarness
    prompts = []

    def respond(messages):
        prompts.append([text for _, text in fixture._history(messages)[0]])
        return {"type": "text", "text": "ok"}

    monkeypatch.setattr(fixture, "_next_block", respond)
    with fixture.scripted_model() as endpoint:

        def local(**kwargs):
            kwargs.update(base_url=endpoint, api_key="local-only")
            return harness(**kwargs)

        monkeypatch.setattr(runtime, "DeepSeekHarness", local)
        assert chat.chat(repo, timeout=20) == 0
        (session,) = (tmp_path / "state/forgecode-dsh").iterdir()
        store.remove("chosen")
        assert chat.chat(resume=session.name, timeout=20) == 0
    assert len(prompts) == 2
    assert "included-931" in prompts[0][0] and "included-931" in prompts[1][0]
    assert "included-931" not in prompts[1][1]
    assert "excluded-931" not in str(prompts)
    contexts = [row for row in read_trace(session)["spans"] if row["kind"] == "context"]
    assert [row["memory_count"] for row in contexts] == [1, 0]
    for file in ("trace.json", "turns.jsonl", "session.json"):
        data = (session / file).read_text()
        assert all(
            secret not in data for secret in ("chosen", "untouched", "included-931", "excluded-931")
        )


def test_repair_selection_only_on_first_attempt(repo, tmp_path, monkeypatch):
    store = MemoryStore(project_id(repo))
    store.put("selected", "first-931")
    store.put("ignored", "never-931")
    prompts = []

    def change(work, home, prompt, sources, tests, *, new_test, **kwargs):
        prompts.append(prompt)
        first = len(prompts) == 1
        (work / "inc.py").write_text(f"def inc(x): return x+{2 if first else 1}\n")
        if first:
            (work / new_test).write_text("from inc import inc\ndef test_two(): assert inc(2)==3\n")
        return {
            "approvals": [
                {"outcome": "allowed-once", "file": f}
                for f in (["inc.py", new_test] if first else ["inc.py"])
            ],
            "events": [],
            "finish_reason": "completed",
        }

    monkeypatch.setattr(workflow, "run_agent", change)
    out = tmp_path / "run"
    report = workflow.execute(
        out, repo=repo, memory_keys=["selected"], max_attempts=2, context_budget=128
    )
    assert report["accepted"] and len(prompts) == 2
    assert "first-931" in prompts[0] and "first-931" not in prompts[1]
    assert "never-931" not in str(prompts)
    assert "assert 3 == 2" in prompts[1]
    spans = [s for s in read_trace(out)["spans"] if s["kind"] == "context"]
    assert [s["memory_count"] for s in spans] == [1, 0]
    assert all(s["attachment_tokens"] <= 128 for s in spans)
    assert "first-931" not in json.dumps(report)
    assert "first-931" not in (out / "trace.json").read_text()
    assert (repo / "inc.py").read_text() == "def inc(x): return x\n"
