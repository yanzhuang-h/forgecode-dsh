"""CLI for paired, checkpointed model and tool-policy evaluations."""

import json
import sys
from pathlib import Path


def eval_parser(sub):
    parser = sub.add_parser("eval", help="Evaluate isolated repairs on the versioned Python suite")
    commands = parser.add_subparsers(dest="action", required=True)
    listing = commands.add_parser("list", help="List benchmark tasks without solutions")
    run = commands.add_parser("run", help="Start a new matrix, offline by default")
    resume = commands.add_parser(
        "resume", help="Continue a matching evaluation, skipping committed trials"
    )
    report = commands.add_parser("report", help="Inspect a saved evaluation offline")
    for cmd in (listing, run, resume, report):
        cmd.add_argument("--json", action="store_true")
    for cmd in (run, resume):
        cmd.add_argument("--limit", type=int, help="Stop after N new trials and keep a checkpoint")
        cmd.add_argument(
            "--send-to-deepseek", action="store_true", help="Permit paid provider requests"
        )
        cmd.add_argument(
            "--trust-tests",
            action="store_true",
            help="Allow pytest on manually approved model changes",
        )
    for cmd in (resume, report):
        cmd.add_argument("folder", type=Path)
    run.add_argument(
        "--out", type=Path, required=True, help="New private evaluation directory on Linux"
    )
    selector = run.add_mutually_exclusive_group()
    selector.add_argument(
        "--length-sweep",
        action="store_true",
        help="Compare short, medium and long timeout modules instead of the default four tasks.",
    )
    selector.add_argument(
        "--case",
        dest="cases",
        metavar="ID",
        action="append",
        help="Repeat to select cases (default: original four)",
    )
    run.add_argument(
        "--model",
        dest="models",
        action="append",
        help="Repeat to compare models. Default is both local scripted profiles",
    )
    run.add_argument(
        "--policy",
        dest="policies",
        action="append",
        choices=["native", "bounded", "focused", "adaptive", "adaptive-v2", "self-check"],
        help=(
            "Repeat to select policies (default: native, bounded). Adaptive expands clipped "
            "rereads. Self-check uses native output, a separate prompt and pre-write checks."
        ),
    )
    run.add_argument(
        "--reread-probability",
        type=float,
        metavar="P",
        help="Assumed full reread probability for adaptive-v2 (0..1, default 0.75).",
    )
    run.add_argument(
        "--skip-skills",
        action="store_true",
        help="Disable dsh tool-skill only in this synthetic evaluation. Changes the tool catalog.",
    )
    run.add_argument("--seed", type=int, default=42, help="Shuffle matched trials reproducibly")
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument(
        "--timeout",
        type=int,
        default=180,
        help="Seconds of repair turn time, including approvals, per trial",
    )
    run.add_argument("--max-attempts", type=int, default=1, choices=(1, 2, 3))
    run.add_argument(
        "--prices",
        type=Path,
        help="Optional live JSON model rates in one currency per million tokens",
    )


def _display(data, root, as_json):
    if as_json:
        print(json.dumps(data, indent=2))
        return
    mode = "SCRIPTED decisions on loopback" if data["mode"] == "scripted" else "Live provider"
    print(f"{data['suite']} | {mode} | {len(data['rows'])}/{data['planned']} recorded")
    if data["mode"] == "scripted":
        print("Pipeline calibration only. These scores cannot rank real models.")

    def fmt(v):
        return "?" if v is None else str(v)

    if data.get("prompt_mode") == "self-check-v1":
        print(
            "Self-check uses a separate prompt. Preflight blocks are counted "
            "separately from human rejections."
        )
    for g in data["groups"]:
        checks = ""
        if g["policy"] == "self-check":
            checks = (
                f" | preflight checked {fmt(g['total_preflight_checked'])}"
                f" / blocked {fmt(g['total_preflight_blocked'])}"
                f" (observed {g['preflight_observed']}/{g['finished']} trials)"
            )
        print(
            f"{g['model']:20} {g['policy']:8} | accepted {g['accepted']}/{g['finished']}"
            f" | public pass / hidden fail {g['public_only']}"
            f" | reference conflicts {g['reference_conflicts']}{checks}"
            f" | median {fmt(g['p50_elapsed_ms'])} ms"
            f" | excluding approval {fmt(g['p50_active_ms'])} ms"
            f" | dispatch {fmt(g['p50_dispatch_ms'])} ms"
            f" | provider tokens total {fmt(g['total_provider_tokens'])}"
            f" | median tool text estimate {fmt(g['p50_tool_tokens'])}"
            f" | cost {fmt(g['total_cost'])}"
        )
    print("Dashboard:", root / "index.html")
    if not data["complete"]:
        print(
            "Incomplete matrix. Resume with forgecode-dsh eval resume",
            root,
            "" if data["mode"] == "scripted" else "--send-to-deepseek --trust-tests",
        )


def run_eval(args):
    from .eval_cases import CASES, LENGTH_CASES, SUITE_VERSION
    from .runtime import SCRIPT_MODELS
    from .evaluation import (
        DEFAULT_POLICIES,
        LIVE_MODELS,
        POLICIES,
        SCRIPTS,
        build_plan,
        evaluate,
        read_results,
    )

    if args.action == "list":
        tasks = [
            {
                "id": case.id,
                "title": case.title,
                "task": case.task,
                "fingerprint": case.fingerprint,
                "hidden_count": case.hidden_count,
            }
            for case in CASES.values()
        ]
        if args.json:
            print(
                json.dumps(
                    {
                        "suite": SUITE_VERSION,
                        "cases": tasks,
                        "scripted": SCRIPT_MODELS,
                        "length_sweep": list(LENGTH_CASES),
                        "live": LIVE_MODELS,
                        "tool_budgets": POLICIES,
                    },
                    indent=2,
                )
            )
        else:
            print(SUITE_VERSION)
            for item in tasks:
                print(f"  {item['id']:20} {item['title']}")
            print("Optional --length-sweep:", ", ".join(LENGTH_CASES))
            print("Offline profiles:", ", ".join(SCRIPT_MODELS))
            print("Live model IDs:", ", ".join(LIVE_MODELS), "(provider access required)")
            print(
                "Tool results: native = unchanged, bounded = 256 estimated tokens each.\n"
                "Opt-in focused = 256. Adaptive recovers up to 1024 on tests or rereads. "
                "Adaptive-v2 compares the preview plus expected reread with the full result.\n"
                "Self-check uses native results with a separate prompt and checks the "
                "regression test before write approval."
            )
        return 0
    root = args.out if args.action == "run" else args.folder
    if args.action == "report":
        _display(read_results(root), root, args.json)
        return 0
    plan = None
    if args.action == "run":
        prices = json.loads(args.prices.read_text("utf-8")) if args.prices else {}
        plan = build_plan(
            case_ids=list(LENGTH_CASES) if args.length_sweep else args.cases or list(CASES),
            models=args.models or SCRIPTS,
            policies=args.policies or list(DEFAULT_POLICIES),
            repeats=args.repeats,
            seed=args.seed,
            timeout=args.timeout,
            max_attempts=args.max_attempts,
            prices=prices,
            skip_skills=args.skip_skills,
            reread_probability=args.reread_probability,
        )

    def progress(i, n, cell):
        print(
            f"[{i}/{n}] {cell['case']} | {cell['model']} | {cell['policy']} | repeat {cell['repeat']}",
            file=sys.stderr,
            flush=True,
        )

    data = evaluate(
        root,
        plan,
        send=args.send_to_deepseek,
        trust=args.trust_tests,
        limit=args.limit,
        progress=progress,
    )
    _display(data, root, args.json)
    return int(
        any(
            row["status"] in ("runner_error", "invalid_evidence", "runtime_error")
            for row in data["rows"]
        )
    )
