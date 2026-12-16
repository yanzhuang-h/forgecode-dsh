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


def test_two_turn_working_tree_repair_over_local_messages(tmp_path, monkeypatch, capsys):
    """Exercise the live CLI path on local edits without provider access or a real key."""
    import io

    from forgecode_dsh import runtime
    from forgecode_dsh.cli import main

    repo = tmp_path / "shop"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\n')
    (repo / "src/unit.py").write_text("def gross(n, price):\n    return n * price\n")
    (repo / "src/cart.py").write_text(
        "from unit import gross\n\ndef total(n, price):\n    return max(0, gross(n, price))\n"
    )
    (repo / "tests/test_cart.py").write_text(
        "from cart import total\ndef test_amount(): assert total(2, 3) == 6\n"
        "def test_negative(): assert total(-1, 7) == 0\n"
    )

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.email=shop@example.org", "-c", "user.name=Fixture", *args], cwd=repo
        )

    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "Good baseline")
    (repo / "src/unit.py").write_text("# local note\ndef gross(n, price):\n    return n + price\n")
    (repo / "src/cart.py").write_text(
        "from unit import gross\n\ndef total(n, price):\n    return gross(n, price)\n"
    )
    (repo / "untracked.py").write_text("private-untracked-sentinel\n")
    before = git("diff")
    assert b"local note" in before
    new_test = "tests/test_forgecode_regression.py"
    steps = {
        0: ("read", {"file_path": "src/unit.py"}),
        1: (
            "edit",
            {"file_path": "src/unit.py", "old_string": "n + price", "new_string": "n * price"},
        ),
        2: (
            "write",
            {
                "file_path": new_test,
                "content": "from cart import total\ndef test_bulk(): assert total(4, 5) == 20\n",
            },
        ),
        3: ("read", {"file_path": "src/cart.py"}),
        4: (
            "edit",
            {
                "file_path": "src/cart.py",
                "old_string": "return gross(n, price)",
                "new_string": "return max(0, gross(n, price))",
            },
        ),
    }
    history = []

    def reply(messages):
        history.append(json.dumps(messages))
        prompts, results = fixture._history(messages)
        index = len(results)
        if index == 3 and len(prompts) == 1:
            return {"type": "text", "text": "Check the first edit."}
        if index not in steps:
            return {"type": "text", "text": "Ready for verification."}
        tool, args = steps[index]
        if tool != "read":
            args.update(sandbox_permissions="workspace-write", justification="Fix cart totals.")
        return {"type": "tool_use", "name": tool, "id": f"cart-{index}", "input": args}

    original = runtime.DeepSeekHarness
    launches = []

    def local_harness(**kwargs):
        launches.append(kwargs["cwd"])
        kwargs.update(base_url=url, api_key="local-only")
        return original(**kwargs)

    # Local terminal input gives one answer per approval. Keep _decide and dsh real.
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(runtime.sys, "stdin", Terminal("y\ny\ny\n"))
    original_select = runtime.select.select

    def ready(inputs, *args):
        if inputs == [runtime.sys.stdin]:
            return inputs, [], []
        return original_select(inputs, *args)

    monkeypatch.setattr(runtime.select, "select", ready)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-only")
    monkeypatch.setattr(fixture, "_next_block", reply)
    monkeypatch.setattr(runtime, "DeepSeekHarness", local_harness)
    out = tmp_path / "evidence"
    with fixture.scripted_model() as url:
        code = main(
            [
                "repair",
                str(repo),
                "--task",
                "Fix cart totals",
                "--working-tree",
                "--send-to-deepseek",
                "--max-attempts",
                "2",
                "--json",
                "--out",
                str(out),
            ]
        )
    stdout, stderr = capsys.readouterr()
    report = json.loads(stdout)
    assert code == 0, (report["status"], stderr)
    assert len(launches) == 1 and stderr.count("Approve this change once?") == 3
    assert report["delivery"] == "checked" and report["workspace"]["working_tree"]
    assert report["workspace"]["tracked_changes"] == 2 and report["workspace"]["untracked"] == 1
    assert report["before"]["failed"] == 2
    assert report["attempts"][0]["after"]["failed"] == 1
    assert report["after"]["passed"] == 3
    assert report["regression_before"]["failed"] == report["regression_after"]["passed"] == 1
    assert "ForgeCode host verification for attempt 1" in history[-1]
    assert "private-untracked-sentinel" not in "".join(history)
    assert "synthetic-only" not in (out / "report.json").read_text()
    assert git("diff") == before and not (repo / new_test).exists()
    patch = out / "changes.patch"
    git("apply", "--check", patch)
    git("apply", patch)
    assert (repo / "src/unit.py").read_text().startswith("# local note\n")
    validated = run_tests(repo, tmp_path / "post_apply", "cart", src_layout=True)
    assert validated["passed"] == 3 and validated["exit_code"] == 0
