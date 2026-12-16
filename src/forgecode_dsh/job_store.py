"""Private Linux job records and checkpoint boundaries. Only the owner runs work."""

import os
import re
import subprocess
import sys
from pathlib import Path

from .state_io import check_private, lock, read_json, write_json
from .trace import save_job_trace

# This host-defined graph cannot be modified by the task description or the agents.
NEEDS = {
    "baseline": (),
    "source": ("baseline",),
    "tests": ("baseline",),
    "lead": ("source", "tests"),
}
_ID = re.compile("[0-9a-f]{12}")


def storage():
    state = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not state.is_absolute():
        raise ValueError("Use an absolute state directory.")
    return state / "forgecode-jobs"


def locate(job_id):
    if not _ID.fullmatch(job_id):
        raise ValueError("Use a 12-character job ID.")
    root = storage() / job_id
    check_private(root.parent)
    check_private(root)
    return root


def job_ids():
    if storage().exists():
        check_private(storage())
        for child in sorted(storage().iterdir()):
            if _ID.fullmatch(child.name) and (child / "state.json").is_file():
                yield child.name


def load_state(root):
    state = read_json(root / "state.json")
    try:
        config = state["config"]
        valid = (
            state["version"] == 1
            and state["status"]
            in ("running", "paused", "failed", "cancelled", "completed", "interrupted")
            and all(
                type(state[k]) is int and state[k] >= 0
                for k in ("created", "resumes", "duration_ms")
            )
            and isinstance(config, dict)
            and type(config["sample"]) is bool
            and config["sample"] == (config["commit"] == "sample")
            and (config["sample"] or re.fullmatch(r"[a-f0-9]{40,64}", config["commit"]))
            and type(config["working_tree"]) is bool
            and type(config["src_layout"]) is bool
            and re.fullmatch("[0-9a-f]{64}", config["fingerprint"])
            and isinstance(config["task"], str)
            and type(config["timeout"]) is int
            and 1 <= config["timeout"] <= 3600
            and type(config["tool_budget"]) is int
            and state["pause_after"] in (None, "baseline", "analysis")
            and state["error"]
            in (None, "launch_failed", "timeout", "step_failed", "supervisor_error")
            and isinstance(state["results"], dict)
            and all(
                k in NEEDS and isinstance(v, str) and v.strip() for k, v in state["results"].items()
            )
            and isinstance(state["runs"], list)
            and all(
                r["role"] in NEEDS
                and r["status"] in ("running", "completed", "interrupted", "failed", "cancelled")
                and isinstance(r["spans"], list)
                and type(r["start_ms"]) is int
                and type(r["duration_ms"]) is int
                for r in state["runs"]
            )
        )
    except (TypeError, KeyError):
        valid = False
    if not valid:
        raise ValueError("Invalid or unsupported job record.")
    return state


def save_state(root, state):
    write_json(root / "state.json", state)
    # Tracing is best-effort. Never turn an observability failure into a retry.
    try:
        save_job_trace(root, state["runs"], state["status"], state["duration_ms"])
    except (OSError, ValueError, KeyError, TypeError):
        print("Job trace unavailable.", file=sys.stderr)


def request(root):
    path = root / "request.json"
    return read_json(path)["action"] if path.exists() else None


def reconcile(root):
    """Called under control lock. No PID probing or signaling by persisted ID."""
    state = load_state(root)
    if state["status"] == "running":
        with lock(root, owner=True) as fd:
            if fd is not None:
                status = "cancelled" if request(root) == "cancel" else "interrupted"
                state.update(status=status, error=None)
                for run in state["runs"]:
                    if run["status"] == "running":
                        run["status"] = status
                save_state(root, state)
    return state


def spawn(root, owner_fd, *, role_index=None, live=False):
    # Do not inherit user Python startup files, unrelated environment or a shell.
    # Pin the import root to this installation, including for an editable checkout.
    env = {
        "PATH": os.defpath,
        "HOME": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
    }
    if live:
        env["DEEPSEEK_API_KEY"] = os.environ["DEEPSEEK_API_KEY"]
    cmd = [sys.executable, "-P", "-m", "forgecode_dsh.job_worker", str(owner_fd)]
    if role_index is not None:
        cmd.append(str(role_index))
    return subprocess.Popen(
        cmd,
        cwd=root,
        env=env,
        start_new_session=True,
        pass_fds=(owner_fd,),
        stdin=subprocess.PIPE if role_index is not None else subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
