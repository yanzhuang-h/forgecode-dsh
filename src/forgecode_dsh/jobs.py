"""Launch and manage a persisted, read-only team review of a trusted Python snapshot."""

import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .checkout import prepare_repair
from .context import validate_budgets
from .fixture import TASK, create_fixture
from .handoff import fingerprint
from .job_store import (
    NEEDS,
    check_private,
    job_ids,
    locate,
    lock,
    reconcile,
    request,
    save_state,
    spawn,
    storage,
    write_json,
)
from .project import snapshot, split_files

_RESUMABLE = {"paused", "failed", "interrupted"}


def _consent(sample, send, trust):
    if sample:
        if send or trust:
            raise ValueError("The sample is fully local. Omit provider and trust flags.")
    elif not send or not trust or not os.getenv("DEEPSEEK_API_KEY"):
        raise ValueError(
            "Live jobs require --trust-tests, --send-to-deepseek and DEEPSEEK_API_KEY "
            "each time. Only run trusted code. Model requests may incur costs."
        )


def start(
    *,
    repo=None,
    task=None,
    working_tree=False,
    timeout=180,
    tool_budget=0,
    pause_after=None,
    send=False,
    trust=False,
):
    sample = repo is None
    _consent(sample, send, trust)
    if sample and (working_tree or task is not None):
        raise ValueError("Use --task and --working-tree only with --repo.")
    if not sample and (not task or not task.strip() or len(task) > 16000):
        raise ValueError("Provide a nonempty --task up to 16000 characters.")
    if not 1 <= timeout <= 3600:
        raise ValueError("Use 1 to 3600 seconds per step.")
    validate_budgets(2048, tool_budget)
    parent = storage()
    if repo is not None and (
        parent.resolve().is_relative_to(repo.resolve()) or parent.is_relative_to(repo.resolve())
    ):
        raise ValueError("Choose a state directory outside the repository.")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    check_private(parent)
    root = parent / uuid4().hex[:12]
    # Discard incomplete exports, including a rejected real-project snapshot.
    with TemporaryDirectory(dir=parent, prefix=".import-") as staging:
        staging = Path(staging)
        base = staging / "snapshot"
        base.mkdir(mode=0o700)
        if sample:
            (staging / "acceptance").mkdir()
            create_fixture(base, staging / "acceptance")
            info = {"commit": "sample", "src_layout": False}
        else:
            info = prepare_repair(repo, base, working_tree=working_tree)
        sources, tests = split_files(snapshot(base))
        if not sources or not tests:
            raise ValueError("A review needs Python source files and tests.")
        config = dict(
            sample=sample,
            commit=info["commit"],
            src_layout=info["src_layout"],
            task=TASK if sample else task,
            working_tree=working_tree,
            timeout=timeout,
            tool_budget=tool_budget,
            fingerprint=fingerprint(base),
        )
        state = dict(
            version=1,
            status="paused",
            created=int(time.time()),
            duration_ms=0,
            resumes=0,
            runs=[],
            results={},
            config=config,
            error=None,
        )
        staging.rename(root)
    with lock(root):
        _launch(root, state, pause_after)
    return root.name


def _launch(root, state, pause_after):
    if pause_after not in (None, "baseline", "analysis"):
        raise ValueError("Unknown checkpoint.")
    with lock(root, owner=True) as fd:
        if fd is None:
            raise ValueError("Another worker still owns this job. Try again after it exits.")
        (root / "request.json").unlink(missing_ok=True)
        state.update(status="running", pause_after=pause_after, error=None)
        save_state(root, state)
        try:
            spawn(root, fd, live=not state["config"]["sample"])
        except OSError:
            state.update(status="failed", error="launch_failed")
            save_state(root, state)
            raise


def resume(job_id, *, send=False, trust=False, timeout=None):
    root = locate(job_id)
    with lock(root):
        state = reconcile(root)
        if state["status"] not in _RESUMABLE:
            raise ValueError("Resume requires a paused, interrupted or failed job.")
        config = state["config"]
        _consent(config["sample"], send, trust)
        if fingerprint(root / "snapshot") != config["fingerprint"]:
            raise ValueError("Job snapshot changed. Start a fresh review.")
        if timeout is not None:
            if not 1 <= timeout <= 3600:
                raise ValueError("Use 1 to 3600 seconds per step.")
            config["timeout"] = timeout
        state["resumes"] += 1
        _launch(root, state, None)


def control(job_id, action):
    root = locate(job_id)
    with lock(root):
        state = reconcile(root)
        if action == "cancel" and state["status"] in _RESUMABLE:
            state.update(status="cancelled", error=None)
            save_state(root, state)
        elif action not in ("pause", "cancel") or state["status"] != "running":
            raise ValueError("This action requires a running job.")
        elif request(root) == "cancel":
            raise ValueError("Cancellation is already pending.")
        else:
            write_json(root / "request.json", {"action": action})


def status(job_id):
    root = locate(job_id)
    with lock(root):
        return _describe(job_id, root, reconcile(root))


def _describe(job_id, root, state):
    config = state["config"]
    roles = {}
    for name, needs in NEEDS.items():
        runs = [run for run in state["runs"] if run["role"] == name]
        ready = all(k in state["results"] for k in needs)
        label = "ready" if ready else "blocked"
        if runs:
            label = runs[-1]["status"]
        if state["status"] == "cancelled" and name not in state["results"]:
            label = "cancelled"
        roles[name] = {"status": label, "attempts": len(runs), "needs": list(needs)}
    return {
        "id": job_id,
        "status": state["status"],
        "sample": config["sample"],
        "commit": config["commit"],
        "working_tree": config["working_tree"],
        "resumes": state["resumes"],
        "created": state["created"],
        "duration_ms": state["duration_ms"],
        "error": state["error"],
        "request": request(root) if state["status"] == "running" else None,
        "roles": roles,
    }


def listings():
    return sorted(
        (status(job_id) for job_id in job_ids()), key=lambda s: s["created"], reverse=True
    )


def wait(job_id, timeout=180):
    if timeout <= 0:
        raise ValueError("Use a positive wait timeout.")
    deadline = time.monotonic() + timeout
    root = locate(job_id)
    while True:
        with lock(root):
            state = reconcile(root)
            if state["status"] != "running":
                # Never probe the owner lock concurrently with a new launch.
                with lock(root, owner=True) as fd:
                    if fd is not None:
                        return _describe(job_id, root, state)
        if time.monotonic() >= deadline:
            raise TimeoutError("Wait timed out. This does not stop the job.")
        time.sleep(0.1)


def read_review(job_id):
    root = locate(job_id)
    with lock(root):
        state = reconcile(root)
        if state["status"] != "completed" or set(state["results"]) != set(NEEDS):
            raise ValueError("A completed team review is required.")
        config = state["config"]
        if fingerprint(root / "snapshot") != config["fingerprint"]:
            raise ValueError("Job snapshot changed. Start a fresh review.")
        return {
            **{
                key: config[key]
                for key in ("sample", "commit", "src_layout", "working_tree", "fingerprint")
            },
            "plan": state["results"]["lead"],
        }
