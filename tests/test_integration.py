"""Real dsh binary, local Messages API, no credentials or remote model."""

import json
import shutil
import subprocess

import pytest

from forgecode_dsh import fixture
from forgecode_dsh.checks import run_tests
from forgecode_dsh.workflow import execute

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    ("deny", "changed", "passed"),
    [
        (None, [fixture.TARGET, fixture.NEW_TEST], 4),
        ("write", [fixture.TARGET], 3),
        ("edit", [], 2),
    ],
)
def test_dsh_decisions(tmp_path, monkeypatch, deny, changed, passed):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sensitive-sentinel")
    out = tmp_path / "run"
    report = execute(out, deny=deny, timeout=45)
    assert "sensitive-sentinel" not in (out / "report.json").read_text()
    assert report["changed"] == changed
    agent = report["agent"]
    assert agent["finish_reason"] == "completed"
    assert report["before"]["failed"] == 1 and report["after"]["passed"] == passed
    events = [json.loads(line) for line in (out / "events.jsonl").read_text().splitlines()]
    assert events == agent["events"]
    results = [e for e in events if e["type"] == "tool/result"]
    assert [e["tool"] for e in results] == ["glob", "read", "edit"] + (
        [] if deny == "edit" else ["write"]
    )
    assert results[-1]["error"] == bool(deny)
    patch = out / "changes.patch"
    if deny:
        assert not report["accepted"] and report["status"] == "approval_denied"
        assert agent["approvals"][-1]["outcome"] == "rejected"
        assert not patch.exists()
        return

    assert report["accepted"] and report["acceptance"]["passed"] == 3
    assert report["regression_before"]["failed"] == report["regression_after"]["passed"] == 1
    assert [a["outcome"] for a in agent["approvals"]] == ["allowed-once"] * 2
    other = shutil.copytree(out / "original", tmp_path / "other")
    subprocess.run(["git", "init", "-q"], cwd=other, check=True)
    subprocess.run(["git", "apply", "--check", patch], cwd=other, check=True)
    subprocess.run(["git", "apply", patch], cwd=other, check=True)
    assert run_tests(other, tmp_path / "verify", "applied")["passed"] == 4


def test_dsh_scope_blocks_writing_an_existing_test(tmp_path, monkeypatch):
    original = fixture._next_block

    def wrong_path(messages):
        step = original(messages)
        if step.get("name") == "write":
            step["input"]["file_path"] = "tests/test_calculator.py"
        return step

    monkeypatch.setattr(fixture, "_next_block", wrong_path)
    r = execute(tmp_path / "scope", timeout=45)
    assert r["changed"] == [fixture.TARGET]
    assert not r["accepted"]
    assert r["agent"]["events"][-1]["error"]


def test_manual_approval_in_terminal(tmp_path):
    """Give the actual CLI a pseudo-terminal and answer the two separate requests."""
    import os
    import pty
    import select
    import sys

    out = tmp_path / "manual"
    master, slave = pty.openpty()
    try:
        with subprocess.Popen(
            [sys.executable, "-m", "forgecode_dsh", "demo", "--ask", "--out", str(out)],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=slave,
            start_new_session=True,
        ) as proc:
            try:
                for target, answer in [(fixture.TARGET, b"y\n"), (fixture.NEW_TEST, b"n\n")]:
                    output = b""
                    while b"[y/N]" not in output:
                        assert select.select([master], [], [], 30)[0]
                        output += os.read(master, 8192)
                    assert target.encode() in output
                    os.write(master, answer)
                assert proc.wait(timeout=30) == 1
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        os.close(master)
        os.close(slave)
    report = json.loads((out / "report.json").read_text())
    assert report["changed"] == [fixture.TARGET]
    assert report["status"] == "approval_denied"
    assert report["after"]["passed"] == 3
    assert not (out / "changes.patch").exists()
