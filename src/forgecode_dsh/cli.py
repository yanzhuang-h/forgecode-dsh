"""Chat and repair both require explicit permission for remote provider use."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from . import __version__
from .benchmark import run_benchmark
from .context import DEFAULT_BUDGET, validate_budgets
from .doctor import doctor
from .eval_cli import eval_parser, run_eval
from .fixture import TASK
from .job_cli import jobs_parser, run_jobs
from .memory import MAX_NOTE_BYTES, MemoryStore, project_id
from .replay import run_replay
from .sessions import list_sessions
from .trace_view import show_trace, trace_parser


def _parser():
    p = argparse.ArgumentParser(
        prog="forgecode-dsh",
        description="Resumable coding sessions and test-driven Python repair on dsh",
        epilog="First run: forgecode-dsh doctor, then forgecode-dsh demo --retry (no API key).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("doctor", "Check your local installation without contacting a model"),
        ("sessions", "List saved chat IDs and timestamps offline"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--json", action="store_true", help="Print machine-readable results")
    trace_parser(sub)
    jobs_parser(sub)
    eval_parser(sub)
    memory = sub.add_parser("memory", help="Manage local notes without a model or API key")
    memory.add_argument("--repo", type=Path, required=True, help="Project Git root")
    actions = memory.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="List keys without reading note bodies")
    put = actions.add_parser("put", help="Store a UTF-8 note from standard input")
    put.add_argument("--replace", action="store_true", help="Permit replacing a saved note")
    for action in (put, actions.add_parser("get"), actions.add_parser("remove")):
        action.add_argument("key", metavar="KEY")
    talk = sub.add_parser("chat", help="Start or resume an interactive coding session")
    source = talk.add_mutually_exclusive_group(required=True)
    source.add_argument("--repo", type=Path, help="Start from a trusted repository's Git HEAD")
    source.add_argument("--sample", action="store_true", help="Use a synthetic Python project")
    source.add_argument("--resume", metavar="ID", help="Continue a saved private session")
    talk.add_argument(
        "--send-to-deepseek",
        action="store_true",
        required=True,
        help="Permit provider use including code and test context (may incur costs)",
    )
    talk.add_argument("--timeout", type=int, default=180)
    local_edits = (
        "Use current disk contents for eligible files already in HEAD and still tracked. "
        "Never includes new paths. Local code may reach DeepSeek."
    )
    talk.add_argument("--working-tree", action="store_true", help=local_edits)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--budget", type=int, default=1500, help="Estimated tokens per log preview")
    common.add_argument("--json", action="store_true", help="Print the machine-readable report")
    bench = sub.add_parser(
        "benchmark", parents=[common], help="Compare two failure previews offline"
    )
    bench.add_argument(
        "--synthetic", action="store_true", help="Use hand-built logs instead of pytest"
    )
    run = argparse.ArgumentParser(add_help=False, parents=[common])
    run.add_argument("--strategy", choices=("pytest", "head_tail"), default="pytest")
    run.add_argument(
        "--review-job",
        metavar="ID",
        help="Use a completed read-only plan on the identical snapshot",
    )
    run.add_argument("--out", type=Path, help="New directory for local artifacts")
    run.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Seconds for all repair turns combined, including approvals",
    )
    demo = sub.add_parser("demo", parents=[run], help="Real SDK and tools, scripted local model")
    run_attempts = dict(
        type=int,
        choices=range(1, 4),
        help="Maximum repair turns including the first (default 1, or 2 with demo --retry)",
    )
    demo.add_argument("--max-attempts", **run_attempts)
    demo.add_argument(
        "--retry",
        action="store_true",
        help="Script an incomplete first fix and use the next pytest result to correct it",
    )
    decisions = demo.add_mutually_exclusive_group()
    decisions.add_argument(
        "--ask", action="store_true", help="Manually approve each proposed change"
    )
    decisions.add_argument("--deny", choices=("edit", "write"), help="Reject one tool approval")
    repair = sub.add_parser(
        "repair", parents=[run], help="Run on trusted Python files from Git HEAD"
    )
    repair.add_argument(
        "repo",
        type=Path,
        help="Trusted Python project with tests/ and root or configured src imports",
    )
    repair.add_argument("--task", required=True)
    repair.add_argument(
        "--self-check",
        action="store_true",
        help="Guide boundary tests and statically check new test drafts before write approval.",
    )
    repair.add_argument(
        "--adaptive-preview",
        action="store_true",
        help="Recover more context for tests and rereads. Requires --tool-budget (soft target).",
    )
    repair.add_argument(
        "--reread-probability",
        type=float,
        metavar="P",
        help="Enable adaptive-v2 with a full reread probability from 0 to 1. Requires --tool-budget.",
    )
    repair.add_argument(
        "--focus-symbol",
        action="append",
        default=[],
        metavar="NAME",
        help="Prioritize this Python function in oversized reads. Requires --tool-budget. Repeat up to 8 times.",
    )
    repair.add_argument("--max-attempts", **run_attempts)
    repair.add_argument("--working-tree", action="store_true", help=local_edits)
    repair.add_argument(
        "--send-to-deepseek",
        action="store_true",
        required=True,
        help="Permit sending the task, code and logs to DeepSeek (may incur costs)",
    )
    for command in (repair, talk):
        command.add_argument(
            "--memory",
            metavar="KEY",
            action="append",
            default=[],
            help="Include a local note in the first prompt to DeepSeek (repeatable)",
        )
    for command in (demo, repair, talk):
        command.add_argument(
            "--tool-budget",
            type=int,
            default=0,
            metavar="N",
            help="Estimate limit per eligible read/grep/glob result (0 off, or 128..100000)",
        )
        command.add_argument(
            "--context-budget",
            type=int,
            default=None,
            metavar="N",
            help="Combined estimate for notes and test evidence only (128..100000)",
        )
    return p


def _memory(args):
    store = MemoryStore(project_id(args.repo))
    if args.action == "list":
        for key in store.list():
            print(key)
    elif args.action == "put":
        if sys.stdin.isatty():
            try:
                text = input("Local note (one line, or pipe multiline UTF-8 input): ")
            except EOFError as exc:
                raise ValueError("No note supplied.") from exc
        else:
            text = sys.stdin.read(MAX_NOTE_BYTES + 1)
        store.put(args.key, text, replace=args.replace)
        print("Saved locally:", args.key)
    elif args.action == "get":
        text = store.get(args.key)
        if sys.stdout.isatty():
            from .chat import _printable

            text = _printable(text)
        sys.stdout.write(text)
        if sys.stdout.isatty() and not text.endswith("\n"):
            print()
    else:
        store.remove(args.key)
        print("Removed locally. Previous prompts remain in session history.")
    return 0


def _print_run(report, out):
    print("Artifacts:", out)
    if (out / "trace.json").is_file():
        print("Timeline: forgecode-dsh trace", out, "--html review.html")
    for stage in ("before", "after", "acceptance", "regression_before", "regression_after"):
        if stage in report:
            r = report[stage]
            print(
                f"{stage:18} {r['passed']} passed, {r['failed']} failed, "
                f"{r['errors']} errors, {r['skipped']} skipped"
            )
    if "preflight" in report:
        counts = report["preflight"]
        if counts is None:
            print("Test preflight: measurements unavailable")
        else:
            print(f"Test preflight: {counts['checked']} checked, {counts['blocked']} blocked")
    attempts = report["attempts"]
    if len(attempts) > 1:
        for row in attempts:
            after = row.get("after")
            evidence = (
                f"{after['passed']} passed, {after['failed']} failed" if after else "no retest"
            )
            print(f"Attempt {row['number']}: {row['status']} ({evidence})")
    for row in attempts:
        if not (agent := row.get("agent")):
            continue
        if len(attempts) > 1:
            print(f"Attempt {row['number']} trace")
        tools = [e["tool"] for e in agent["events"] if e["type"] == "tool/call"]
        print("Tools:", " -> ".join(tools))
        print("Approvals:", ", ".join(f"{a['tool']}={a['outcome']}" for a in agent["approvals"]))
        print("SDK:", agent["finish_reason"])
    print("Verdict:", report["status"], report.get("error_type", ""))
    if report["status"].startswith("baseline_"):
        print("Pytest could not establish a baseline. See", out / "before.log")
    if report.get("delivery") == "head_only":
        print(
            "HEAD only: local edits differ. Review against the pinned commit in a clean checkout."
        )
    if report.get("delivery") in ("workspace_changed", "patch_conflict"):
        print("Checkout or patch conflict. No patch exported. Recheck your working tree.")
    if report["accepted"]:
        print("Review:", out / "changes.patch")


def main(argv=None):
    parser = _parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if not 5 <= getattr(args, "budget", 1500) <= 100_000:
        parser.error("Use a preview budget between 5 and 100000.")
    try:
        if args.command == "doctor":
            return doctor(args.json)
        if args.command == "sessions":
            return list_sessions(args.json)
        if args.command == "eval":
            return run_eval(args)
        if args.command == "jobs":
            return run_jobs(args)
        if args.command == "memory":
            return _memory(args)
        if args.command == "trace":
            return show_trace(args)
        if args.command == "benchmark":
            run = run_benchmark if args.synthetic else run_replay
            report = run(args.budget)
            if args.json:
                print(json.dumps(report, indent=2))
            else:
                print("Evidence retention only. No model calls. Budget:", args.budget)
                for name in ("head_tail", "pytest"):
                    row = report[name]
                    print(
                        f"{name:12} {row['hits']}/{row['total']} complete"
                        f" | mean estimated tokens {row['mean_estimated_tokens']:.1f}"
                    )
            return 0
        validate_budgets(
            DEFAULT_BUDGET if args.context_budget is None else args.context_budget, args.tool_budget
        )
        if args.timeout <= 0:
            parser.error("Use a positive timeout.")
        if getattr(args, "ask", False) and (not sys.stdin.isatty() or sys.platform != "linux"):
            parser.error("Use an interactive Linux terminal for --ask.")
        if args.command in ("chat", "repair"):
            if args.command == "chat" and args.working_tree and args.repo is None:
                parser.error("Use --working-tree only with --repo.")
            if not os.getenv("DEEPSEEK_API_KEY"):
                parser.error("Set DEEPSEEK_API_KEY for live use.")
            if not sys.stdin.isatty() or sys.platform != "linux":
                parser.error("Live use requires an interactive Linux terminal.")
            if args.command == "chat":
                from .chat import chat

                return chat(
                    args.repo,
                    resume=args.resume,
                    memory_keys=args.memory,
                    tool_budget=args.tool_budget,
                    context_budget=args.context_budget or DEFAULT_BUDGET,
                    timeout=args.timeout,
                    working_tree=args.working_tree,
                )
            if not args.task.strip():
                parser.error("Provide a nonempty task.")
            print(
                "Only use trusted code. Pytest runs locally, including accepted edits. "
                "Python files, logs, review plans and selected notes may reach DeepSeek. "
                + (
                    "Includes edits on disk to tracked HEAD files."
                    if args.working_tree
                    else "Uses committed HEAD only. Local edits are excluded."
                ),
                file=sys.stderr,
            )
        out = args.out or Path(tempfile.gettempdir()) / ("forgecode-run-" + uuid4().hex)
        retry_demo = getattr(args, "retry", False)
        from .workflow import execute

        report = execute(
            out,
            review_job=args.review_job,
            max_attempts=args.max_attempts or (2 if retry_demo else 1),
            retry_demo=retry_demo,
            working_tree=getattr(args, "working_tree", False),
            repo=getattr(args, "repo", None),
            task=getattr(args, "task", TASK),
            deny=getattr(args, "deny", None),
            interactive=getattr(args, "ask", False),
            budget=args.budget,
            context_budget=args.context_budget,
            tool_budget=args.tool_budget,
            memory_keys=getattr(args, "memory", ()),
            focus_symbols=tuple(getattr(args, "focus_symbol", ())),
            adaptive_preview=getattr(args, "adaptive_preview", False),
            reread_probability=getattr(args, "reread_probability", None),
            self_check=getattr(args, "self_check", False),
            strategy=args.strategy,
            timeout=args.timeout,
        )
        if args.json:
            print(
                json.dumps(
                    {**report, "artifacts": str(out.resolve())}, ensure_ascii=False, indent=2
                )
            )
        else:
            _print_run(report, out.resolve())
        return 0 if report["accepted"] else 1
    except ImportError:
        print("Cannot load a dependency. Run forgecode-dsh doctor.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"forgecode-dsh: {exc}", file=sys.stderr)
        return 2
