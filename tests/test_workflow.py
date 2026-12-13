"""Check the Git input mode using only temporary, synthetic repositories."""

import subprocess

import pytest

from forgecode_dsh import workflow
from forgecode_dsh.cli import main
from forgecode_dsh.project import export_head, snapshot


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    (path / "tests").mkdir(parents=True)
    (path / "counter.py").write_text("def inc(x): return x\n")
    (path / "tests/test_counter.py").write_text(
        "from counter import inc\ndef test_inc(): assert inc(1) == 2\n"
    )
    (path / "tests/conftest.py").write_text("import pytest\n@pytest.fixture\ndef n(): return 4\n")
    (path / ".env").write_text("example only")
    _git(path, "init", "-q")
    _git(path, "add", ".")
    _git(
        path,
        "-c",
        "user.email=test@example.org",
        "-c",
        "user.name=Fixture",
        "commit",
        "-q",
        "-m",
        "Synthetic input",
    )
    (path / "counter.py").write_text("local work stays here\n")
    (path / "untouched.py").write_text("untracked")
    return path


def test_git_input_excludes_local_work(repo, tmp_path):
    dest = tmp_path / "copy"
    dest.mkdir()
    export_head(repo, dest)
    assert set(snapshot(dest)) == {"counter.py", "tests/conftest.py", "tests/test_counter.py"}
    assert (dest / "counter.py").read_text() == "def inc(x): return x\n"
    with pytest.raises(ValueError, match="outside"):
        workflow.execute(repo / "out", repo=repo)
    assert not (repo / "out").exists()


@pytest.mark.parametrize("weak", [False, True])
def test_repair_requires_real_regression_and_keeps_original(repo, tmp_path, monkeypatch, weak):
    out = tmp_path / "evidence"

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        assert "test_inc" in prompt and sources == ["counter.py"]
        assert "tests/conftest.py" in tests
        (work / "counter.py").write_text("def inc(x): return x + 1\n")
        comparison = "n == 4" if weak else "inc(n) == 5"
        (work / new_test).write_text(
            f"from counter import inc\ndef test_again(n): assert {comparison}\n"
        )
        return {
            "approvals": [{"file": p, "outcome": "allowed-once"} for p in ("counter.py", new_test)],
            "finish_reason": "completed",
            "events": [],
        }

    monkeypatch.setattr(workflow, "run_agent", propose)
    report = workflow.execute(out, repo=repo, task="Fix inc")
    assert report["status"] == ("weak_regression" if weak else "accepted")
    assert (out / "changes.patch").exists() != weak
    assert (repo / "counter.py").read_text() == "local work stays here\n"
    assert not (repo / "tests/test_forgecode_regression.py").exists()


def test_no_silent_change_to_old_tests():
    with pytest.raises(ValueError, match="protected"):
        workflow._review(
            {"tests/test_x.py": b"original"},
            {"tests/test_x.py": b"changed"},
            ["calculator.py"],
            "tests/test_new.py",
            {},
        )
    with pytest.raises(ValueError, match="approval"):
        workflow._review(
            {"f.py": b"original"},
            {"f.py": b"changed"},
            ["f.py"],
            "tests/test_new.py",
            {"approvals": []},
        )


def test_live_cli_requires_explicit_opt_in_and_key(monkeypatch, tmp_path):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    command = ["repair", str(tmp_path), "--task", "fix"]
    for flags in ([], ["--send-to-deepseek"]):
        with pytest.raises(SystemExit) as error:
            main(command + flags)
        assert error.value.code == 2


def test_no_overwrite(tmp_path):
    with pytest.raises(FileExistsError):
        workflow.execute(tmp_path)


def test_timeout_and_runtime_error_omit_diagnostics(tmp_path, monkeypatch):
    def broken(*args, **kw):
        raise RuntimeError("sensitive-sentinel")

    monkeypatch.setattr(workflow, "run_agent", broken)
    out = tmp_path / "fail"
    report = workflow.execute(out)
    assert report["status"] == "runtime_error"
    assert "sensitive-sentinel" not in (out / "report.json").read_text()
