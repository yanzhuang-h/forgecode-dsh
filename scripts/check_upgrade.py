"""Check a 0.9.2rc1 -> 1.0.0 upgrade using two installed Linux environments.

python3 scripts/check_upgrade.py --old-python old/bin/python --new-python new/bin/python

Requires Git, iproute2 and unprivileged user/network/PID namespaces. Each version
runs in its own loopback-only namespace and uses the same synthetic state. Only
the model responses, terminal input and one approval are scripted.
"""

import argparse
import io
import json
import os
import platform
import pty
import socket
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

NOTE = "upgrade-note-782"
FIRST, SECOND = "create-sample-827", "inspect-sample-792"
ANSWER = "saved-sample-637"
FILE = "sample.py"
BODY = "VALUE = 1234"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, text="", expected=0):
    result = subprocess.run(args, text=True, input=text, capture_output=True, timeout=90)
    if result.returncode != expected:
        raise RuntimeError(f"Exit {result.returncode} from {args[0]}: {result.stderr[-600:]}")
    return result


def cli(*args, **kwargs):
    return command(sys.executable, "-I", "-B", "-m", "forgecode_dsh", *args, **kwargs)


def report(*args):
    return json.loads(cli(*args, "--json").stdout)


def session(repo, state, resume):
    """One turn in this interpreter. Check history at the model boundary."""
    from deepseek_harness import DeepSeekHarness

    from forgecode_dsh import chat, fixture, runtime

    storage = state / "forgecode-dsh"
    if resume:
        (root,) = storage.iterdir()
        original_patch = (root / "review.patch").read_bytes()
        options = {"resume": root.name}
        commands = [":use rules", SECOND]
    else:
        options = {"repo": repo}
        commands = [FIRST]

    requests = []
    tool = "read" if resume else "write"

    def respond(messages):
        requests.append(messages)
        if len(requests) > 1:
            return {"type": "text", "text": "reopened" if resume else ANSWER}
        args = {"file_path": FILE}
        if not resume:
            args.update(
                content=BODY, sandbox_permissions="workspace-write", justification="Add sample."
            )
        return {"type": "tool_use", "name": tool, "input": args, "id": f"{tool}-1"}

    def local_harness(**kwargs):
        kwargs.update(base_url=url, api_key="local-only")
        return DeepSeekHarness(**kwargs)

    master, slave = pty.openpty()
    with (
        os.fdopen(master, "wb", buffering=0) as answers,
        os.fdopen(slave) as terminal,
        fixture.scripted_model(block_handler=respond) as url,
        patch.dict(os.environ, {"DEEPSEEK_API_KEY": "local-only"}),
        patch.object(runtime, "DeepSeekHarness", local_harness),
        patch.object(sys, "stdin", terminal),
        patch("builtins.input", side_effect=[*commands, ":diff", ":quit"]),
        redirect_stdout(io.StringIO()),
        redirect_stderr(io.StringIO()),
    ):
        if not resume:
            answers.write(b"y\n")
        require(chat.chat(timeout=30, **options) == 0, "Chat exited unsuccessfully")

    (root,) = storage.iterdir()
    turns = [json.loads(line) for line in (root / "turns.jsonl").read_text().splitlines()]
    modes = [row["runtime_mode"] for row in turns if row["finish_reason"] == "completed"]
    require(modes == (["start", "resume"] if resume else ["start"]), "Unexpected chat modes")
    require(len(requests) == 2, "Expected one tool request and one response")
    require((root / "b" / FILE).read_text().strip() == BODY, "Private edit missing")
    require(not command("git", "-C", repo, "status", "--porcelain").stdout, "Checkout changed")
    results = [event for event in turns[-1]["events"] if event["type"] == "tool/result"]
    require(
        len(results) == 1 and results[0]["tool"] == tool and not results[0]["error"],
        f"Missing successful {tool} event",
    )
    require(turns[0]["approvals"][0]["outcome"] == "allowed-once", "Missing one-time approval")
    prompt = json.dumps(requests[0][-1])
    if resume:
        history = [(m["role"], json.dumps(m["content"])) for m in requests[0][:-1]]
        require(
            any(role == "user" and FIRST in text for role, text in history)
            and any(role == "assistant" and ANSWER in text for role, text in history),
            "SDK did not restore user/assistant turns",
        )
        require(SECOND in prompt and NOTE in prompt, "Selected note missing from resumed prompt")
        require(BODY in json.dumps(requests[-1][-1]), "Read failed after resume")
        require((root / "review.patch").read_bytes() == original_patch, "Review patch changed")
    else:
        require(FIRST in prompt and NOTE not in prompt, "Unselected memory entered chat")
        require(BODY.encode() in (root / "review.patch").read_bytes(), "Missing review patch")
    return modes


def prepare(repo, state, evaluation):
    command("git", "init", "-q", repo)
    (repo / "initial.py").write_text("INITIAL = True\n")
    command("git", "-C", repo, "add", "initial.py")
    command(
        "git",
        "-C",
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "Synthetic upgrade fixture",
    )
    cli("memory", "--repo", repo, "put", "rules", text=NOTE)
    session(repo, state, resume=False)
    job = report("jobs", "start", "--sample", "--pause-after", "analysis")["id"]
    paused = report("jobs", "wait", job, "--timeout", "60")
    require(paused["status"] == "paused", "Expected paused review")
    require(paused["roles"]["lead"]["status"] == "ready", "Analysts did not finish")
    saved = report(
        "eval",
        "run",
        "--out",
        evaluation,
        "--case",
        "timeout-units",
        "--model",
        "script-reference",
        "--policy",
        "native",
        "--repeats",
        "2",
        "--limit",
        "1",
    )
    require(not saved["complete"] and len(saved["rows"]) == 1, "Expected a partial evaluation")
    require(saved["rows"][0]["accepted"], "Old evaluation failed")


def recover(repo, state, evaluation):
    require(cli("memory", "--repo", repo, "get", "rules").stdout == NOTE, "Note changed")
    modes = session(repo, state, resume=True)

    (job,) = report("jobs", "list")
    require(job["status"] == "paused", "Paused state lost")
    job_id = job["id"]
    record = state / "forgecode-jobs" / job_id / "state.json"
    before = json.loads(record.read_text())
    report("jobs", "resume", job_id)
    done = report("jobs", "wait", job_id, "--timeout", "60")
    require(done["status"] == "completed" and done["resumes"] == 1, "Resume failed")
    attempts = {name: role["attempts"] for name, role in done["roles"].items()}
    require(attempts == dict(baseline=1, source=1, tests=1, lead=1), "Work repeated or lost")
    after = json.loads(record.read_text())
    require(before["runs"] == after["runs"][:3], "Earlier job evidence changed")
    require(before["results"].items() <= after["results"].items(), "Review findings lost")
    plan = report("jobs", "result", job_id)["plan"]
    require("summarize" in plan and "(2, 2, 1)" in plan, "Missing analyst findings")

    checkpoint = evaluation / "checkpoint.json"
    previous = checkpoint.read_bytes()
    saved = json.loads((evaluation / "evaluation.json").read_text())
    restored = report("eval", "report", evaluation)
    require(saved["rows"] == restored["rows"], "Old evaluation records changed")
    require(restored["environment"]["forgecode"] == "0.9.2rc1", "Origin version lost")
    rejected = cli("eval", "resume", evaluation, expected=2)
    require("implementation changed" in rejected.stderr, "Unexpected resume refusal")
    require(previous == checkpoint.read_bytes(), "Checkpoint overwritten")
    require(len(list((evaluation / "runs").iterdir())) == 1, "New trial unexpectedly started")
    return {
        "chat": {"modes": modes, "history_restored": True, "read_edit": True, "patch_kept": True},
        "memory": {"unselected_absent": True, "selected_on_resume": True},
        "job": {"before": "paused", "after": done["status"], "attempts": attempts},
        "evaluation": {
            "old_rows": len(restored["rows"]),
            "resume_exit": rejected.returncode,
            "checkpoint_unchanged": True,
        },
    }


def worker(phase):
    require(os.getpid() == 1 and socket.if_nameindex() == [(1, "lo")], "Namespaces required")
    command("ip", "link", "set", "lo", "up")
    args = (Path.cwd() / "project", Path(os.environ["XDG_STATE_HOME"]), Path.cwd() / "eval")
    current = version("forgecode-dsh")
    expected = "0.9.2rc1" if phase == "prepare" else "1.0.0"
    require(current == expected, f"Expected ForgeCode {expected}, got {current}")
    checks = prepare(*args) if phase == "prepare" else recover(*args)
    require(
        not any(Path.cwd().rglob("fc-native-*")) and not any(Path.cwd().rglob(".cache/pkg")),
        "Native package cache retained",
    )
    print(
        json.dumps(
            {
                "forgecode": current,
                "python": platform.python_version(),
                "sdk": version("deepseek-harness-sdk"),
                "runtime": version("deepseek-harness-runtime-bin"),
                "native_cache_retained": False,
                **(checks or {}),
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--old-python", type=Path, required=True)
    parser.add_argument("--new-python", type=Path, required=True)
    options = parser.parse_args()
    results = {}
    with TemporaryDirectory(prefix="fc-upgrade-") as temp:
        for phase, python in [("prepare", options.old_python), ("recover", options.new_python)]:
            # A PID namespace keeps even detached workers inside this trial on timeout.
            result = subprocess.run(
                [
                    "unshare",
                    "-Urnpf",
                    "--kill-child",
                    "--mount-proc",
                    "--",
                    python.absolute(),
                    "-I",
                    "-B",
                    Path(__file__).resolve(),
                    phase,
                ],
                cwd=temp,
                env={
                    "HOME": temp,
                    "XDG_STATE_HOME": str(Path(temp) / "state"),
                    "TMPDIR": temp,
                    "LANG": "C.UTF-8",
                    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                },
                check=True,
                text=True,
                stdout=subprocess.PIPE,
                timeout=180,
            )
            results[phase] = json.loads(result.stdout)
    require(not Path(temp).exists(), "Temporary state retained")
    print(json.dumps({**results, "scratch_removed": True}, indent=2))


if __name__ == "__main__":
    if sys.argv[1:] in (["prepare"], ["recover"]):
        worker(sys.argv[1])
    else:
        main()
