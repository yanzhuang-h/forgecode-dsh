"""Foreground controls, durable checkpoints and real detached loopback processes."""

import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from forgecode_dsh import jobs
from forgecode_dsh.cli import main
from forgecode_dsh.job_store import load_state, locate, storage
from forgecode_dsh.trace import read_trace


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    children = []
    launch = jobs.spawn

    def track(*args, **kwargs):
        proc = launch(*args, **kwargs)
        children.append(proc)
        return proc

    monkeypatch.setattr(jobs, "spawn", track)
    yield children
    for proc in children:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=12)


def eventually(job, role):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        state = jobs.status(job)
        if state["roles"][role]["status"] == "running":
            return
        if state["status"] != "running":
            break
        time.sleep(0.03)
    pytest.fail(str(state))


def test_no_implicit_provider_or_test_permissions(tmp_path, monkeypatch):
    for flags in (
        [],
        ["--trust-tests"],
        ["--send-to-deepseek"],
        ["--send-to-deepseek", "--trust-tests"],
    ):
        assert main(["jobs", "start", "--repo", str(tmp_path), "--task", "inspect", *flags]) == 2
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unused")
    assert (
        main(["jobs", "start", "--repo", str(tmp_path), "--task", "inspect", "--send-to-deepseek"])
        == 2
    )
    assert main(["jobs", "start", "--sample", "--send-to-deepseek"]) == 2
    assert main(["jobs", "start", "--sample", "--working-tree"]) == 2
    assert main(["jobs", "start", "--sample", "--tool-budget", "12"]) == 2
    assert main(["jobs", "start", "--sample", "--timeout", "0"]) == 2
    assert not storage().exists()


def test_ids_and_private_state(tmp_path):
    assert jobs.listings() == []
    assert main(["jobs", "status", "../000000000000"]) == 2
    assert main(["jobs", "resume", "000000000000"]) == 2
    storage().mkdir(parents=True, mode=0o700)
    (storage() / "0123456789ab").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="private"):
        jobs.status("0123456789ab")


@pytest.mark.integration
def test_detached_analysts_checkpoint_and_handoff(capsys, tmp_path):
    # This CLI has exited before any wait, resume or foreground action is made.
    task = subprocess.run(
        [
            sys.executable,
            "-m",
            "forgecode_dsh",
            "jobs",
            "start",
            "--sample",
            "--tool-budget",
            "128",
            "--pause-after",
            "analysis",
            "--json",
        ],
        check=True,
        timeout=15,
        capture_output=True,
    )
    job = json.loads(task.stdout)["id"]
    paused = jobs.wait(job, 40)
    assert paused["status"] == "paused"
    assert paused["roles"]["lead"] == {
        "status": "ready",
        "attempts": 0,
        "needs": ["source", "tests"],
    }
    root = locate(job)
    assert root.stat().st_mode & 0o077 == 0
    assert (root / "state.json").stat().st_mode & 0o077 == 0
    before = load_state(root)
    assert set(before["results"]) == {"baseline", "source", "tests"}
    assert "calculator.py" in before["results"]["source"]
    assert "(2, 2, 1)" in before["results"]["tests"]
    with pytest.raises(ValueError, match="completed"):
        jobs.read_review(job)

    def compete(_):
        try:
            jobs.resume(job)
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete, range(2))) == [False, True]
    done = jobs.wait(job, 40)
    assert done["status"] == "completed" and done["resumes"] == 1
    assert all(role["attempts"] == 1 for role in done["roles"].values())
    assert load_state(root)["runs"][:3] == before["runs"]
    assert "summarize" in jobs.read_review(job)["plan"]
    assert main(["jobs", "result", job]) == 0 and "(2, 2, 1)" in capsys.readouterr().out
    assert main(["jobs", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [done]
    assert not (root / "changes.patch").exists()
    trace = read_trace(root)
    assert trace["summary"]["parallel_ms"] > 0
    assert trace["summary"]["approvals"] == 0
    assert trace["summary"]["tool_calls"] >= 6
    assert not any(
        text in json.dumps([trace, done])
        for text in ["summarize", "test_calculator", "mixed_calls", str(tmp_path)]
    )
    with pytest.raises(ValueError, match="Resume"):
        jobs.resume(job)
    out = tmp_path / "repair"
    assert main(["demo", "--review-job", job, "--out", str(out), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["accepted"] and report["review"]["used"]
    assert report["regression_before"]["failed"] == report["regression_after"]["passed"] == 1
    assert not (root / "snapshot/tests/test_mixed_calls.py").exists()


@pytest.mark.integration
def test_supervisor_killed_in_parallel_then_explicit_recovery(isolated):
    job = jobs.start(timeout=30)
    eventually(job, "tests")
    supervisor = isolated[0]
    supervisor.kill()
    supervisor.wait(timeout=4)
    interrupted = jobs.wait(job, 20)
    assert interrupted["status"] == "interrupted"
    assert interrupted["roles"]["baseline"]["status"] == "completed"
    assert interrupted["roles"]["lead"]["attempts"] == 0
    jobs.resume(job, timeout=35)
    assert jobs.wait(job, 40)["status"] == "completed"
    state = load_state(locate(job))
    assert state["config"]["timeout"] == 35
    assert [r["role"] for r in state["runs"]].count("baseline") == 1
    assert any(r["status"] == "interrupted" for r in state["runs"])
    assert state["runs"][-1]["role"] == "lead"


@pytest.mark.integration
def test_cancel_active_workers_is_terminal():
    job = jobs.start()
    eventually(job, "source")
    with pytest.raises(TimeoutError, match="does not stop"):
        jobs.wait(job, 0.001)
    jobs.control(job, "cancel")
    final = jobs.wait(job, 20)
    assert final["status"] == "cancelled"
    assert final["roles"]["lead"]["attempts"] == 0
    assert read_trace(locate(job))["status"] == "cancelled"
    with pytest.raises(ValueError):
        jobs.resume(job)


@pytest.mark.integration
def test_checkpoint_guards_against_stale_workspace():
    job = jobs.start(pause_after="baseline")
    assert jobs.wait(job, 15)["status"] == "paused"
    (locate(job) / "snapshot/agent_metrics/calculator.py").write_text("changed")
    with pytest.raises(ValueError, match="snapshot"):
        jobs.resume(job)
    jobs.control(job, "cancel")
    assert jobs.status(job)["status"] == "cancelled"


@pytest.mark.integration
def test_explicit_pause_and_no_resume_after_cancel():
    job = jobs.start()
    jobs.control(job, "pause")
    assert jobs.wait(job, 20)["status"] == "paused"
    assert jobs.status(job)["roles"]["lead"]["attempts"] == 0
    jobs.control(job, "cancel")
    with pytest.raises(ValueError):
        jobs.resume(job)


def test_kill_after_grace_expires():
    from unittest.mock import Mock
    from forgecode_dsh.job_worker import _stop

    child = Mock()
    child.poll.return_value = None
    child.wait.side_effect = [subprocess.TimeoutExpired(["role"], 6), -9]
    group = {0: child}
    _stop(group)
    assert not group
    child.kill.assert_called_once()
    child.stdin.close.assert_called_once()


def test_invalid_import_keeps_no_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "never-used")

    def reject(repo, base, **kwargs):
        (base / "part.py").write_text("print('private')")
        raise ValueError("missing tests")

    monkeypatch.setattr(jobs, "prepare_repair", reject)
    with pytest.raises(ValueError, match="missing tests"):
        jobs.start(repo=tmp_path / "repo", task="inspect", send=True, trust=True)
    assert not list(storage().iterdir())


def test_malformed_job_record(capsys):
    from forgecode_dsh.job_store import write_json

    root = storage() / "1234567890ab"
    storage().mkdir(mode=0o700, parents=True)
    root.mkdir(mode=0o700)
    write_json(root / "state.json", {"version": 1})
    assert main(["jobs", "status", root.name]) == 2
    assert "unsupported" in capsys.readouterr().err
