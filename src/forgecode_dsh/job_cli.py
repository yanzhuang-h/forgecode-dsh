"""Foreground controls for detached reviews. A read-only job never approves edits."""

import json
from pathlib import Path

from . import jobs
from .job_store import locate


def jobs_parser(sub):
    p = sub.add_parser("jobs", help="Background Python review with two analysts and a lead")
    commands = p.add_subparsers(dest="action", required=True)
    for name, description in (
        ("start", "Start a background read-only review"),
        ("list", "Show saved jobs"),
        ("status", "Show progress and dependencies"),
        ("wait", "Wait until paused or stopped without changing the job"),
        ("pause", "Finish the active batch, then pause"),
        ("resume", "Retry unfinished stages on the saved snapshot"),
        ("cancel", "Stop active workers and prevent future resumes"),
        ("result", "Read the lead's private repair plan"),
    ):
        cmd = commands.add_parser(name, help=description)
        cmd.add_argument("--json", action="store_true", help="Print a machine-readable result")
        if name not in ("start", "list"):
            cmd.add_argument("job_id", metavar="ID")
        if name in ("start", "resume"):
            cmd.add_argument(
                "--trust-tests",
                action="store_true",
                help="Allow local pytest with your OS permissions",
            )
            cmd.add_argument(
                "--send-to-deepseek",
                action="store_true",
                help="Allow sending task, code and results for paid review",
            )
        if name == "start":
            source = cmd.add_mutually_exclusive_group(required=True)
            source.add_argument(
                "--sample", action="store_true", help="Offline counter fixture, no key needed"
            )
            source.add_argument("--repo", type=Path, help="Trusted Python Git root with tests/")
            cmd.add_argument("--task", help="Question for the reviewers of --repo")
            cmd.add_argument(
                "--working-tree",
                action="store_true",
                help="Also import changes to tracked HEAD files",
            )
            cmd.add_argument(
                "--timeout", type=int, default=180, help="Seconds per worker (1..3600)"
            )
            cmd.add_argument("--tool-budget", type=int, default=0)
            cmd.add_argument(
                "--pause-after", choices=("baseline", "analysis"), help="Pause at this checkpoint"
            )
        if name == "resume":
            cmd.add_argument(
                "--timeout", type=int, help="Override the saved per-step timeout in seconds"
            )
        if name == "wait":
            cmd.add_argument(
                "--timeout",
                type=int,
                default=180,
                help="Seconds to wait, independent of worker timeouts",
            )


def _describe(row):
    summary = " | ".join(
        f"{name} {r['status']} ({r['attempts']})" for name, r in row["roles"].items()
    )
    print(row["id"], row["status"], "|", summary)
    if row["request"]:
        print("Requested:", row["request"])
    if row["error"]:
        print("Reason:", row["error"])


def run_jobs(args):
    action = args.action
    if action == "list":
        rows = jobs.listings()
        if args.json:
            print(json.dumps(rows))
        else:
            for item in rows:
                _describe(item)
            if not rows:
                print("No reviews yet. Run forgecode-dsh jobs start --sample")
        return 0
    if action == "start":
        job = jobs.start(
            repo=args.repo,
            task=args.task,
            working_tree=args.working_tree,
            timeout=args.timeout,
            tool_budget=args.tool_budget,
            pause_after=args.pause_after,
            send=args.send_to_deepseek,
            trust=args.trust_tests,
        )
    else:
        job = args.job_id
        if action == "resume":
            jobs.resume(
                job, send=args.send_to_deepseek, trust=args.trust_tests, timeout=args.timeout
            )
        elif action in ("cancel", "pause"):
            jobs.control(job, action)
        elif action == "result":
            plan = jobs.read_review(job)["plan"]
            if args.json:
                print(json.dumps({"id": job, "plan": plan}))
            else:
                print("Read-only proposal. Recheck before editing.")
                print("".join(c for c in plan if c.isprintable() or c in "\n\t"))
            return 0
    row = jobs.wait(job, args.timeout) if action == "wait" else jobs.status(job)
    if args.json:
        print(json.dumps(row))
    else:
        _describe(row)
        print("Local trace:", locate(job) / "trace.json")
        if row["status"] == "running":
            print("Check later: forgecode-dsh jobs wait", job)
        if row["status"] == "completed":
            print("Review only. No files changed. Run forgecode-dsh jobs result", job)
        if row["status"] in ("paused", "interrupted", "failed"):
            print(
                "Continue: forgecode-dsh jobs resume",
                job,
                "" if row["sample"] else "--trust-tests --send-to-deepseek",
            )
    return int(action == "wait" and row["status"] not in ("completed", "paused"))
