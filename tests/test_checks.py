"""Exercise pytest in a real subprocess, without dsh or model access."""

import os
import signal
from xml.etree import ElementTree as ET

import pytest

from forgecode_dsh.checks import run_tests
from forgecode_dsh.fixture import create_fixture
from forgecode_dsh.preview import head_tail


@pytest.mark.parametrize("single_file", [False, True])
def test_failed_ids_and_separate_acceptance(tmp_path, single_file):
    project, external, artifacts = tmp_path / "project", tmp_path / "external", tmp_path / "out"
    project.mkdir()
    external.mkdir()
    create_fixture(project, external)
    before = run_tests(project, artifacts, "before")
    assert (before["exit_code"], before["passed"], before["failed"]) == (1, 2, 1)
    assert before["ids"] == sorted(before["ids"])
    assert "tests.test_calculator::test_read_not_found" in before["ids"]
    assert "assert (1, 0, 0) == (1, 1, 0)" in before["preview"]
    assert before["elapsed_ms"] >= 0
    suite = external / "test_metrics.py" if single_file else external
    check = run_tests(project, artifacts, "external", external=suite)
    assert (check["passed"], check["failed"]) == (1, 2)
    assert set(check["ids"]).isdisjoint(before["ids"])
    assert len(ET.parse(artifacts / "external.xml").findall(".//testcase")) == 3


def test_clean_env_and_disposable_copy(tmp_path, monkeypatch):
    project, artifacts = tmp_path / "project", tmp_path / "out"
    tests = project / "tests"
    tests.mkdir(parents=True)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sentinel")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    (tests / "test_probe.py").write_text(
        """import os
from pathlib import Path


def test_probe():
    assert not {"DEEPSEEK_API_KEY", "PYTHONPATH", "PYTEST_ADDOPTS"} & os.environ.keys()
    Path("marker").touch()
    Path.home().joinpath("state").touch()
""",
        encoding="utf-8",
    )
    result = run_tests(project, artifacts, "after", budget=18, strategy="head_tail")
    assert result["exit_code"] == 0 and result["passed"] == 1
    assert set(project.rglob("*")) == {tests, tests / "test_probe.py"}
    with (artifacts / "after.log").open(encoding="utf-8") as lines:
        assert result["preview"] == head_tail(lines, 18)


@pytest.mark.parametrize(
    ("source", "skipped", "errors"),
    [
        ("", 0, 0),
        ("import pytest\ndef test_ok(): pass\ndef test_skip(): pytest.skip()", 1, 0),
        ("def test_broken(missing_fixture): pass", 0, 1),
        ("import os\nos._exit(0)", 0, 1),
    ],
)
def test_no_false_green(tmp_path, source, skipped, errors):
    project, artifacts = tmp_path / "project", tmp_path / "out"
    (project / "tests").mkdir(parents=True)
    (project / "tests/test_bad.py").write_text(source, encoding="utf-8")
    result = run_tests(project, artifacts, "check")
    assert result["exit_code"] != 0
    assert (result["skipped"], result["errors"]) == (skipped, errors)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_timeout_kills_group_and_replaces_stale_report(tmp_path, monkeypatch):
    project, artifacts = tmp_path / "project", tmp_path / "out"
    (project / "tests").mkdir(parents=True)
    (project / "tests/test_slow.py").write_text("import time\ntime.sleep(30)", encoding="utf-8")
    artifacts.mkdir()
    (artifacts / "slow.xml").write_text('<testsuite><testcase name="old"/></testsuite>')
    killed = []
    killpg = os.killpg

    def record_kill(group, sig):
        killed.append((group, sig))
        killpg(group, sig)

    monkeypatch.setattr(os, "killpg", record_kill)
    result = run_tests(project, artifacts, "slow", timeout=0.2)
    assert len(killed) == 1 and killed[0][1] == signal.SIGKILL
    assert result["exit_code"] == 124 and result["ids"] == []
    assert "timed out" in result["preview"]
    assert ET.parse(artifacts / "slow.xml").getroot().get("errors") == "1"


def test_pytest_is_independent_of_tmpdir_ancestors(tmp_path, monkeypatch):
    """Different random temp names must never become part of a test ID."""
    import tempfile

    parent = tmp_path / "outer project"
    parent.mkdir()
    (parent / "pytest.ini").write_text("[pytest]\npython_functions = ignored_*\n")
    (parent / "conftest.py").write_text("raise AssertionError('external conftest loaded')\n")
    monkeypatch.setattr(tempfile, "tempdir", str(parent))
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "tests/test_case.py").write_text("def test_ok(): pass\n")
    for stage in ("before", "after"):
        result = run_tests(project, tmp_path / "artifacts", stage)
        assert result["exit_code"] == 0
        assert result["ids"] == ["tests.test_case::test_ok"]
