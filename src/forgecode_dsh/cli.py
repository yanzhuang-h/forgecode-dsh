"""Only the explicitly opted-in repair command uses a remote provider."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from .benchmark import run_benchmark
from .chat import chat
from .fixture import TASK
from .replay import run_replay
from .workflow import execute


def _parser():
    p = argparse.ArgumentParser(
        prog="forgecode-dsh",
        description="Resumable coding sessions and test-driven Python repair on dsh",
    )
    sub = p.add_subparsers(dest="command", required=True)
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
    run.add_argument("--out", type=Path, help="New directory for local artifacts")
    run.add_argument("--timeout", type=int, default=180, help="dsh turn deadline in seconds")
    demo = sub.add_parser("demo", parents=[run], help="Real SDK and tools, scripted local model")
    decisions = demo.add_mutually_exclusive_group()
    decisions.add_argument(
        "--ask", action="store_true", help="Manually approve each proposed change"
    )
    decisions.add_argument("--deny", choices=("edit", "write"), help="Reject one tool approval")
    repair = sub.add_parser(
        "repair", parents=[run], help="Run on trusted Python files from Git HEAD"
    )
    repair.add_argument(
        "repo", type=Path, help="Trusted root-importable Python project with tests/"
    )
    repair.add_argument("--task", required=True)
    repair.add_argument(
        "--send-to-deepseek",
        action="store_true",
        required=True,
        help="Permit sending the task, code and logs to DeepSeek (may incur costs)",
    )
    return p


def _print_run(report, out):
    print("Artifacts:", out)
    for stage in ("before", "after", "acceptance", "regression_before", "regression_after"):
        if stage in report:
            r = report[stage]
            print(
                f"{stage:18} {r['passed']} passed, {r['failed']} failed, "
                f"{r['errors']} errors, {r['skipped']} skipped"
            )
    if agent := report.get("agent"):
        tools = [e["tool"] for e in agent["events"] if e["type"] == "tool/call"]
        print("Tools:", " -> ".join(tools))
        print("Approvals:", ", ".join(f"{a['tool']}={a['outcome']}" for a in agent["approvals"]))
        print("SDK:", agent["finish_reason"])
    print("Verdict:", report["status"], report.get("error_type", ""))
    if report["accepted"]:
        print("Review:", out / "changes.patch")


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if not 5 <= getattr(args, "budget", 1500) <= 100_000:
        parser.error("Use a preview budget between 5 and 100000.")
    try:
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
        if args.timeout <= 0:
            parser.error("Use a positive timeout.")
        if getattr(args, "ask", False) and (not sys.stdin.isatty() or sys.platform != "linux"):
            parser.error("Use an interactive Linux terminal for --ask.")
        if args.command in ("chat", "repair"):
            if not os.getenv("DEEPSEEK_API_KEY"):
                parser.error("Set DEEPSEEK_API_KEY for live use.")
            if not sys.stdin.isatty() or sys.platform != "linux":
                parser.error("Live use requires an interactive Linux terminal.")
            if args.command == "chat":
                return chat(args.repo, resume=args.resume, timeout=args.timeout)
            if not args.task.strip():
                parser.error("Provide a nonempty task.")
            print(
                "Only use trusted code. Pytest runs locally, including accepted edits. "
                "Committed Python files and logs may reach DeepSeek.",
                file=sys.stderr,
            )
        out = args.out or Path(tempfile.gettempdir()) / ("forgecode-run-" + uuid4().hex)
        report = execute(
            out,
            repo=getattr(args, "repo", None),
            task=getattr(args, "task", TASK),
            deny=getattr(args, "deny", None),
            interactive=getattr(args, "ask", False),
            budget=args.budget,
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
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"forgecode-dsh: {exc}", file=sys.stderr)
        return 2
