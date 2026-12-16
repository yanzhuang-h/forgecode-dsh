"""Test recovery and host evidence without sending a prompt to any provider."""

import json
from pathlib import Path
from unittest.mock import MagicMock, Mock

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
    session = Mock()
    session.run.side_effect = ApprovalTimeout("hidden")
    chat._turn(tmp_path, state, "Please fix it", session)
    assert "Latest host pytest result" in session.run.call_args.args[0]
    assert state["interrupted"] == "approval_timeout"
    assert state["turns"] == 0
    assert "hidden" not in (tmp_path / "turns.jsonl").read_text()
    (work / fixture.TARGET).write_text("def summarize(calls): return (1, 1, 0)\n")
    assert "stale" in chat._verification(state, chat._manifest(work))
    chat._turn(tmp_path, state, "Check again", session)
    assert "Latest host pytest result" not in session.run.call_args.args[0]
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


@pytest.mark.parametrize("error", [None, ApprovalTimeout, KeyboardInterrupt])
def test_reverting_a_change_retires_the_patch_even_on_interruption(tmp_path, error):
    state = {"base": prepare_chat(None, tmp_path), "turns": 0}
    target = tmp_path / "b" / fixture.TARGET
    original = target.read_bytes()
    target.write_text("# first change\n")
    chat._status(tmp_path, state, export=True)
    patch = tmp_path / "review.patch"
    exported = patch.read_bytes()

    def revert(*args, **kwargs):
        target.write_bytes(original)
        if error:
            raise error("interrupted")
        return {
            "approvals": [{"file": fixture.TARGET, "outcome": "allowed-once"}],
            "response": "Reverted",
            "finish_reason": "completed",
        }

    session = Mock()
    session.run.side_effect = revert
    if error is KeyboardInterrupt:
        with pytest.raises(KeyboardInterrupt):
            chat._turn(tmp_path, state, "Undo", session)
    else:
        chat._turn(tmp_path, state, "Undo", session)
    assert not patch.exists()
    assert chat._status(tmp_path, state, export=True) == []
    (saved,) = tmp_path.glob("review-stale-*.patch")
    assert saved.read_bytes() == exported
    assert not patch.exists()


def test_resume_reconciles_legacy_patches_before_first_prompt(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(chat, "AgentRuntime", MagicMock())
    monkeypatch.setattr("builtins.input", lambda _: ":quit")
    root = tmp_path / "forgecode-dsh" / "0123456789ab"
    root.parent.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    state = {"base": prepare_chat(None, root), "turns": 0}
    chat._save(root, state)
    (root / "session.json").chmod(0o644)  # Legacy files inside a private session.
    target = root / "b" / fixture.TARGET
    target.write_text("# first change\n")
    patch = root / "review.patch"
    data = chat.make_patch(root)
    patch.write_bytes(data)
    assert chat.chat(resume=root.name) == 0
    assert patch.read_bytes() == data
    assert not list(root.glob("review-stale-*.patch"))
    target.write_text("# different change\n")
    assert chat.chat(resume=root.name) == 0
    assert not patch.exists()
    (saved,) = root.glob("review-stale-*.patch")
    assert saved.read_bytes() == data
    assert saved.name in capsys.readouterr().out


def test_failed_export_preserves_previous_contents_and_no_partial_patch(tmp_path, monkeypatch):
    state = {"base": prepare_chat(None, tmp_path), "turns": 0}
    (tmp_path / "b" / fixture.TARGET).write_text("# revised\n")
    patch = tmp_path / "review.patch"
    patch.write_bytes(b"user notes")
    write = Path.write_bytes

    def full_disk(path, data):
        write(path, data[:8])
        raise OSError("disk full")

    with monkeypatch.context() as test:
        test.setattr(Path, "write_bytes", full_disk)
        with pytest.raises(OSError, match="disk full"):
            chat._status(tmp_path, state, export=True)
    assert not patch.exists()
    assert not list(tmp_path.glob("*.tmp"))
    (saved,) = tmp_path.glob("review-stale-*.patch")
    assert saved.read_bytes() == b"user notes"
    chat._status(tmp_path, state, export=True)
    assert patch.read_bytes() == chat.make_patch(tmp_path)


def test_unchanged_turn_preserves_export_and_failed_diff_keeps_a_backup(tmp_path, monkeypatch):
    state = {"base": prepare_chat(None, tmp_path), "turns": 0}
    target = tmp_path / "b" / fixture.TARGET
    target.write_text("# changed\n")
    chat._status(tmp_path, state, export=True)
    patch = tmp_path / "review.patch"
    data = patch.read_bytes()
    session = Mock()
    session.run.side_effect = ApprovalTimeout("interrupted")
    chat._turn(tmp_path, state, "Inspect this", session)
    assert patch.read_bytes() == data
    target.write_text("# changed externally\n")
    monkeypatch.setattr(chat, "make_patch", Mock(side_effect=ValueError("diff failed")))
    with pytest.raises(ValueError, match="diff failed"):
        chat._status(tmp_path, state, export=True)
    assert not patch.exists()
    (saved,) = tmp_path.glob("review-stale-*.patch")
    assert saved.read_bytes() == data


def test_invalid_snapshot_retires_legacy_patch(tmp_path):
    state = {"base": prepare_chat(None, tmp_path), "turns": 0}
    (tmp_path / "b" / fixture.TARGET).write_text("# changed\n")
    chat._status(tmp_path, state, export=True)
    patch = tmp_path / "review.patch"
    data = patch.read_bytes()
    (tmp_path / "b" / "link.py").symlink_to(fixture.TARGET)
    with pytest.raises(ValueError, match="Links"):
        chat._status(tmp_path, state)
    assert not patch.exists()
    (saved,) = tmp_path.glob("review-stale-*.patch")
    assert saved.read_bytes() == data


def test_working_tree_requires_a_new_repository_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    with pytest.raises(ValueError, match="working-tree"):
        prepare_chat(None, tmp_path, working_tree=True)
    with pytest.raises(ValueError, match="working-tree"):
        chat.chat(working_tree=True)
    with pytest.raises(ValueError, match="working-tree"):
        chat.chat(resume="0123456789ab", working_tree=True)
    with pytest.raises(ValueError, match="snapshot"):
        chat.chat(tmp_path, resume="0123456789ab")
    assert not list(tmp_path.iterdir())
