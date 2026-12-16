"""Interactive guidance and local dispatch. All inputs and workspaces are synthetic."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from forgecode_dsh import chat, fixture, runtime
from forgecode_dsh.memory import MemoryStore, project_id


def test_help_and_malformed_commands_stay_local(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock())
    monkeypatch.setattr(chat, "_test", Mock())
    commands = [
        ":help",
        " ：help ",
        ":teest private-123",
        "：typo private-456",
        ":test extra",
        ":use",
        "：files",
        "：quit",
    ]
    monkeypatch.setattr("builtins.input", Mock(side_effect=commands))
    assert chat.chat() == 0
    output = capsys.readouterr().out
    assert "Try :test to reproduce test_read_not_found" in output
    assert "Each edit needs approval" in output
    assert output.count("Local commands do not call the model.") == 2
    assert "review.patch" in output and "Earlier prompts remain in history" in output
    assert "Select a note with :use KEY" in output and fixture.TARGET in output
    assert output.count("Nothing sent.") == 3
    assert "private-123" not in output and "private-456" not in output
    (root,) = (tmp_path / "forgecode-dsh").iterdir()
    assert root.parent.stat().st_mode & 0o077 == 0
    assert not (root / "turns.jsonl").exists()
    assert not (root / "runtime").exists()
    chat._test.assert_not_called()
    runtime.DeepSeekHarness.assert_not_called()


def test_resume_guidance_surfaces_interruption_without_replaying(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(runtime, "DeepSeekHarness", Mock())
    monkeypatch.setattr("builtins.input", Mock(side_effect=[":quit", ":help", ":quit"]))
    assert chat.chat() == 0
    capsys.readouterr()
    (root,) = (tmp_path / "forgecode-dsh").iterdir()
    saved = root / "session.json"
    state = json.loads(saved.read_text())
    state.update(interrupted="approval_timeout", has_history=True, last="Previous reply")
    state["check"] = {"files": chat._manifest(root / "b"), "summary": "3 passed"}
    chat._save(root, state)
    (root / "b" / fixture.TARGET).write_text("# interrupted edit\n")
    before = saved.read_bytes()
    assert chat.chat(resume=root.name) == 0
    output = capsys.readouterr().out
    assert "Reopened the saved copy. No prompt resent." in output
    assert "Try :test to reproduce" not in output
    assert "approval_timeout" in output and "Recheck :diff" in output
    assert "Host pytest: stale" in output and "Last reply: Previous reply" in output
    assert saved.read_bytes() == before
    runtime.DeepSeekHarness.assert_not_called()


def test_local_commands_preserve_next_note_and_colons_in_questions(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("print(1)\n")
    for args in [("init", "-q"), ("add", "."), ("commit", "-qm", "sample")]:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            cwd=repo,
            check=True,
        )
    MemoryStore(project_id(repo)).put("guide", "selected-note-567")
    turns = []

    def fake_run(self, prompt, files, *, resume):
        turns.append(prompt)
        return {"finish_reason": "completed", "response": "ok", "approvals": []}

    monkeypatch.setattr(chat.AgentRuntime, "run", fake_run)
    lines = ["：use guide", ":help", ":typo", "Explain: foo：bar", "Next prompt", ":quit"]
    monkeypatch.setattr("builtins.input", Mock(side_effect=lines))
    assert chat.chat(repo) == 0
    assert "Use :files to check the snapshot" in capsys.readouterr().out
    first, second = turns
    assert "Explain: foo：bar" in first and "selected-note-567" in first
    assert "Next prompt" in second and "selected-note-567" not in second


def test_relative_state_path_leaves_current_directory_untouched(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    with pytest.raises(ValueError, match="absolute"):
        chat.chat()
    assert not list(tmp_path.iterdir())


def test_resume_rejects_an_exposed_directory_before_reading_history(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    root = tmp_path / "forgecode-dsh" / "0123456789ab"
    root.parent.mkdir(mode=0o700)
    root.mkdir()
    root.chmod(0o755)
    (root / "session.json").write_text('{"last":"private-231"}')
    with pytest.raises(ValueError, match="0700"):
        chat.chat(resume=root.name)
    assert not (root / "owner.lock").exists()
    assert "private-231" not in capsys.readouterr().out


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_resume_skips_linked_metadata_before_locking(tmp_path, monkeypatch, link):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    root = tmp_path / "forgecode-dsh" / "0123456789ab"
    root.parent.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    other = tmp_path / "unrelated"
    other.write_text("{}")
    record = root / "session.json"
    if link == "symlink":
        record.symlink_to(other)
    else:
        record.hardlink_to(other)
    with pytest.raises(ValueError):
        chat.chat(resume=root.name)
    assert not (root / "owner.lock").exists()
    assert other.read_text() == "{}"
