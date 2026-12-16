"""Check the Git input mode using only temporary, synthetic repositories."""

import subprocess

import pytest

from forgecode_dsh import workflow
from forgecode_dsh.cli import main
from forgecode_dsh.project import export_head, snapshot


def _git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True)


def _commit(repo, *paths):
    _git(repo, "add", *paths)
    _git(
        repo,
        "-c",
        "user.email=test@example.org",
        "-c",
        "user.name=Fixture",
        "commit",
        "-q",
        "-m",
        "Synthetic input",
    )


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
    _commit(path, ".")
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


def test_two_repairs_keep_both_regressions(repo, tmp_path, monkeypatch):
    _git(repo, "restore", "counter.py")
    first = "tests/test_forgecode_regression.py"
    second = "tests/test_forgecode_regression_2.py"

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        assert new_test in prompt and not (work / new_test).exists()
        if new_test == first:
            function, op, expected = "inc", "+", 5
        else:
            assert new_test == second and first in tests
            function, op, expected = "dec", "-", 3
        source = work / "counter.py"
        body = f"def {function}(x): return x"
        source.write_text(source.read_text().replace(body, f"{body} {op} 1"))
        (work / new_test).write_text(
            f"from counter import {function}\ndef test_again(n): assert {function}(n) == {expected}\n"
        )
        return {
            "approvals": [{"file": p, "outcome": "allowed-once"} for p in ("counter.py", new_test)],
            "finish_reason": "completed",
            "events": [],
        }

    monkeypatch.setattr(workflow, "run_agent", propose)
    out = tmp_path / "first"
    assert workflow.execute(out, repo=repo, task="Fix inc")["accepted"]
    _git(repo, "apply", out / "changes.patch")
    original = (repo / first).read_bytes()
    _commit(repo, "counter.py", first)

    source = repo / "counter.py"
    source.write_text(source.read_text() + "def dec(x): return x\n")
    (repo / "tests/test_dec.py").write_text(
        "from counter import dec\ndef test_dec(): assert dec(1) == 0\n"
    )
    _commit(repo, "counter.py", "tests/test_dec.py")
    out = tmp_path / "second"
    report = workflow.execute(out, repo=repo, task="Fix dec")
    assert report["accepted"] and report["after"]["passed"] == 4
    assert report["changed"] == ["counter.py", second]
    _git(repo, "apply", out / "changes.patch")
    assert (repo / first).read_bytes() == original
    assert "dec(n) == 3" in (repo / second).read_text()


def test_regression_name_skips_directories_and_case_variants(repo, tmp_path):
    folder = repo / "tests/test_forgecode_regression.py"
    folder.mkdir()
    (folder / "notes.md").write_text("occupied")
    (repo / "tests/Test_ForgeCode_Regression_2.PY").write_text("# occupied")
    (repo / "tests/test_forgecode_regression_4.py").write_text("# occupied")
    _commit(repo, "tests")
    base = tmp_path / "base"
    base.mkdir()
    commit = export_head(repo, base)
    assert workflow._regression_path(repo, commit) == "tests/test_forgecode_regression_3.py"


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


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ("import missing_module_fc_62\n", "baseline_error"),
        ("# no tests\n", "baseline_empty"),
        ("import pytest\ndef test_it(): pytest.skip()\n", "baseline_skipped"),
        ("def test_it(): pass\n", "no_reproducible_failure"),
    ],
)
def test_distinguish_unusable_baselines_from_green(repo, tmp_path, monkeypatch, body, status):
    (repo / "tests/test_counter.py").write_text(body)
    _commit(repo, "tests")
    monkeypatch.setattr(workflow, "run_agent", lambda *a, **kw: pytest.fail("unexpected model"))
    report = workflow.execute(tmp_path / "out", repo=repo)
    assert report["status"] == status and not report["accepted"]
    assert "agent" not in report and not (tmp_path / "out/changes.patch").exists()


def test_repair_src_layout_from_committed_settings_only(repo, tmp_path, monkeypatch):
    name = "src/forge_src_demo.py"
    (repo / "src").mkdir()
    (repo / name).write_text("def inc(x): return x\n")
    (repo / "tests/test_counter.py").write_text(
        "from forge_src_demo import inc\ndef test_inc(): assert inc(1) == 2\n"
    )
    config = repo / "pyproject.toml"
    config.write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\naddopts = "--collect-only"\n'
        '[tool.local]\nlabel = "local-sentinel"\n'
    )
    _commit(repo, "src", "pyproject.toml", "tests")
    config.write_text('[tool.pytest.ini_options]\npythonpath = ["../external"]\n')

    def propose(work, home, prompt, sources, tests, *, new_test, **kwargs):
        assert "test_inc" in prompt and "local-sentinel" not in prompt
        assert not (work / "pyproject.toml").exists()
        (work / name).write_text("def inc(x): return x + 1\n")
        (work / new_test).write_text(
            "from forge_src_demo import inc\ndef test_other(): assert inc(2) == 3\n"
        )
        return {
            "approvals": [{"file": p, "outcome": "allowed-once"} for p in (name, new_test)],
            "finish_reason": "completed",
            "events": [],
        }

    monkeypatch.setattr(workflow, "run_agent", propose)
    out = tmp_path / "out"
    report = workflow.execute(out, repo=repo)
    assert report["src_layout"] and report["accepted"]
    assert report["before"]["failed"] == 1 and report["after"]["passed"] == 2
    assert "local-sentinel" not in (out / "report.json").read_text()
    _git(repo, "apply", "--check", out / "changes.patch")


@pytest.mark.parametrize(
    "raw",
    ['["../another"]', '["src", "/var"]', '["/src"]', '"src ../other"', "invalid toml"],
)
def test_no_arbitrary_pythonpath(repo, raw):
    from forgecode_dsh.project import uses_src_layout

    (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\npythonpath = " + raw)
    _commit(repo, "pyproject.toml")
    assert not uses_src_layout(repo, "HEAD")


def test_baseline_timeout_stops_before_agent(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(workflow, "run_tests", lambda *a, **kw: {"exit_code": 124, "errors": 1})
    monkeypatch.setattr(workflow, "run_agent", lambda *a, **kw: pytest.fail("unexpected model"))
    report = workflow.execute(tmp_path / "out", repo=repo)
    assert report["status"] == "baseline_timeout" and not report["accepted"]
