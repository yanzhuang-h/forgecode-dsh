"""A reproducible matrix of fresh, isolated Python repairs with durable progress."""

import hashlib
import itertools
import json
import os
import platform
import random
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic

from . import __version__
from .accounting import _rate
from .eval_cases import ALL_CASES, CASES as CASES, LENGTH_CASES, SUITE_VERSION
from .eval_metrics import aggregate, enrich_archived, observation
from .runtime import DEFAULT_SCRIPTS, SCRIPT_MODELS, validate_probability
from .state_io import check_private, lock, read_json, write_json
from .workflow import execute

LIVE_MODELS = ("deepseek-flash", "deepseek-v4-pro")
# Keep the existing default matrix (including the number of paid trials).
SCRIPTS = DEFAULT_SCRIPTS
DEFAULT_POLICIES = ("native", "bounded")
POLICIES = {
    "native": 0,
    "bounded": 256,
    "focused": 256,
    "adaptive": 256,
    "adaptive-v2": 256,
    "self-check": 0,
}
DEFAULT_REREAD_PROBABILITY = 0.75
_RATE_KEYS = {"input_rate", "output_rate", "cache_read_rate", "cache_write_rate"}


def _environment():
    # Catch an edited guard, prompt or case even before its next version bump.
    source = Path(__file__).parent
    digest = hashlib.sha256()
    for path in sorted(source.iterdir()):
        if path.suffix in {".py", ".mjs"}:
            digest.update(path.name.encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return {
        "forgecode": __version__,
        "sdk": version("deepseek-harness-sdk"),
        "runtime": version("deepseek-harness-runtime-bin"),
        "python": platform.python_version(),
        "pytest": version("pytest"),
        "system": platform.system(),
        "machine": platform.machine(),
        "implementation_sha256": digest.hexdigest(),
    }


def _unique(values, pool, label):
    if (
        not values
        or not isinstance(values, (list, tuple))
        or any(not isinstance(v, str) or v not in pool for v in values)
        or len(values) != len(set(values))
    ):
        raise ValueError(f"Choose distinct {label} from {', '.join(pool)}.")
    return list(values)


def _prices(prices, models, live):
    if not isinstance(prices, dict) or not prices.keys() <= set(models) or (prices and not live):
        raise ValueError("Provide prices for selected live models only.")
    table = {}
    for model, fields in prices.items():
        if (
            not isinstance(fields, dict)
            or not {"input_rate", "output_rate"} <= fields.keys() <= _RATE_KEYS
        ):
            raise ValueError(
                "Provide per-million input_rate and output_rate for each priced model."
            )
        rates = {}
        for name, value in fields.items():
            rate = _rate(value)
            if rate is None:
                raise ValueError("Omit unknown rates.")
            rates[name] = format(rate, "f")
        table[model] = rates
    return table


def build_plan(
    *,
    case_ids,
    models,
    policies,
    repeats,
    seed,
    timeout,
    max_attempts,
    prices,
    skip_skills=False,
    reread_probability=None,
):
    case_ids = _unique(case_ids, ALL_CASES, "case IDs")
    models = _unique(models, (*SCRIPT_MODELS, *LIVE_MODELS), "model IDs")
    policies = _unique(policies, POLICIES, "policies")
    if "script-boundary" in models and any(c not in LENGTH_CASES for c in case_ids):
        raise ValueError("Use script-boundary with --case timeout-units or --length-sweep.")
    if "adaptive-v2" in policies:
        if reread_probability is None:
            reread_probability = DEFAULT_REREAD_PROBABILITY
        validate_probability(reread_probability, POLICIES["adaptive-v2"])
        reread_probability = float(reread_probability)
    elif reread_probability is not None:
        raise ValueError("Select adaptive-v2 to use a reread probability.")
    if type(skip_skills) is not bool:
        raise ValueError("Invalid skill catalog setting.")
    live = all(m in LIVE_MODELS for m in models)
    if not live and not all(m in SCRIPT_MODELS for m in models):
        raise ValueError("Use separate output directories for scripted and live evaluations.")
    if not all(type(n) is int for n in (repeats, seed, timeout, max_attempts)) or not (
        1 <= repeats <= 100
        and 0 <= seed < 2**32
        and 1 <= timeout <= 3600
        and 1 <= max_attempts <= 3
    ):
        raise ValueError(
            "Expected repeats 1..100, 32-bit unsigned seed, timeout 1..3600, attempts 1..3."
        )
    return {
        "format": 1,
        "schedule_version": "counterbalanced-v1",
        "prompt_mode": "self-check-v1" if "self-check" in policies else "matched-v1",
        "skip_skills": skip_skills,
        "reread_probability": reread_probability,
        "suite": SUITE_VERSION,
        "mode": "live" if live else "scripted",
        "environment": _environment(),
        "cases": [
            {"id": c.id, "title": c.title, "fingerprint": c.fingerprint}
            for c in (ALL_CASES[k] for k in case_ids)
        ],
        "models": models,
        "policies": policies,
        "tool_budgets": {p: POLICIES[p] for p in policies},
        "preview_strategy": "pytest",
        "preview_budget": 1500,
        "context_budget": 2048,
        "repeats": repeats,
        "seed": seed,
        "timeout": timeout,
        "max_attempts": max_attempts,
        "prices": _prices(prices, models, live),
        "planned": len(case_ids) * len(policies) * len(models) * repeats,
    }


def schedule(plan):
    """Counterbalance order without changing the legacy checkpoint permutation."""
    if plan.get("schedule_version") == "counterbalanced-v1":
        yield from _balanced(plan)
        return
    if "schedule_version" in plan:
        raise ValueError("Unsupported evaluation schedule.")
    rng = random.Random(plan["seed"])
    cases = [c["id"] for c in plan["cases"]]
    for repeat in range(1, plan["repeats"] + 1):
        rng.shuffle(cases)
        for case_id in cases:
            options = list(itertools.product(plan["models"], plan["policies"]))
            rng.shuffle(options)
            for model, policy in options:
                yield {"case": case_id, "repeat": repeat, "model": model, "policy": policy}


def _balanced(plan):
    # Cases in each adjacent pair see opposite order. Every second repetition
    # also reverses each individual case, including an unpaired last case.
    rng = random.Random(plan["seed"])
    arms = list(itertools.product(plan["models"], plan["policies"]))
    cases = [c["id"] for c in plan["cases"]]
    for first in range(1, plan["repeats"] + 1, 2):
        rng.shuffle(cases)
        assigned = {}
        for index, case_id in enumerate(cases):
            if index % 2 == 0:
                rng.shuffle(arms)
            assigned[case_id] = arms.copy() if index % 2 == 0 else arms[::-1]
        for repeat in range(first, min(first + 2, plan["repeats"] + 1)):
            order = cases.copy()
            if repeat != first:
                rng.shuffle(order)
            for case_id in order:
                block = assigned[case_id]
                for model, policy in block if repeat == first else reversed(block):
                    yield {"case": case_id, "repeat": repeat, "model": model, "policy": policy}


def _consent(plan, send, trust):
    if plan["mode"] == "scripted":
        if send or trust:
            raise ValueError("Omit the live flags on an offline run.")
    elif not (
        send
        and trust
        and os.getenv("DEEPSEEK_API_KEY", "").strip()
        and sys.platform == "linux"
        and sys.stdin.isatty()
    ):
        raise ValueError(
            "For live evaluation use a Linux terminal, DEEPSEEK_API_KEY, --send-to-deepseek "
            "and --trust-tests. Approve edits manually. API requests may incur charges."
        )


def _publish(root, plan, rows):
    data = aggregate(plan, rows)
    template = Path(__file__).with_name("evaluation.html").read_text("utf-8")
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False).replace("<", r"\u003c")
    # The committed row ledger is authoritative. Exports can be rebuilt after interruption.
    write_json(root / "evaluation.json", data)
    with NamedTemporaryFile("w", encoding="utf-8", dir=root, delete=False) as f:
        f.write(template.replace("__EVAL_PAYLOAD__", payload))
        temp = Path(f.name)
    temp.replace(root / "index.html")
    return data


def _validated(manifest):
    try:
        plan = build_plan(
            case_ids=[c["id"] for c in manifest["cases"]],
            **{
                k: manifest[k]
                for k in (
                    "models",
                    "policies",
                    "repeats",
                    "seed",
                    "timeout",
                    "max_attempts",
                    "prices",
                    "skip_skills",
                    "reread_probability",
                )
            },
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Invalid evaluation manifest.") from error
    if _digest(plan) != _digest(manifest):
        raise ValueError(
            "Suite, runtime, configuration or implementation changed. Use a new output directory."
        )
    return plan


def _cell_path(root):
    # Never reuse a directory with partial evidence from an interrupted attempt.
    used = [
        int(p.name)
        for p in (root / "runs").iterdir()
        if len(p.name) == 4 and p.name.isascii() and p.name.isdigit()
    ]
    num = max(used, default=0) + 1
    if num > 9999:
        raise ValueError("Run directory limit exceeded.")
    return root / "runs" / f"{num:04d}"


def _trial(folder, cell, plan):
    model = cell["model"]
    live = plan["mode"] == "live"
    started = monotonic()
    try:
        report = execute(
            folder,
            eval_case=cell["case"],
            eval_model=model,
            strategy=plan["preview_strategy"],
            budget=plan["preview_budget"],
            context_budget=plan["context_budget"],
            tool_budget=plan["tool_budgets"][cell["policy"]],
            focus_symbols=(ALL_CASES[cell["case"]].function,)
            if cell["policy"] in ("focused", "adaptive", "adaptive-v2")
            else (),
            adaptive_preview=cell["policy"] == "adaptive",
            reread_probability=plan["reread_probability"]
            if cell["policy"] == "adaptive-v2"
            else None,
            skip_skills=plan["skip_skills"],
            self_check=cell["policy"] == "self-check",
            timeout=plan["timeout"],
            max_attempts=plan["max_attempts"],
            interactive=live,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Infrastructure failures stay in the denominator. Never publish SDK diagnostics.
        report = {
            "status": "runner_error",
            "accepted": False,
            "attempts": [],
            "elapsed_ms": round((monotonic() - started) * 1000),
        }
    return observation(
        folder,
        report,
        cell,
        live=live,
        rates=plan["prices"].get(model, {}),
        hidden_count=ALL_CASES[cell["case"]].hidden_count,
    )


def _read_checkpoint(root, plan, schedule_rows):
    record = read_json(root / "checkpoint.json")
    try:
        rows = record["rows"]
        valid = (
            record["plan_sha256"] == _digest(plan)
            and isinstance(rows, list)
            and len(rows) <= len(schedule_rows)
            and all(
                all(row[key] == value for key, value in cell.items())
                for row, cell in zip(rows, schedule_rows)
            )
            and _digest(rows) == record["rows_sha256"]
        )
    except (TypeError, KeyError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Checkpoint does not match the evaluation plan.")
    return rows


def _digest(data):
    encoded = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _commit(root, plan, rows):
    write_json(
        root / "checkpoint.json",
        {
            "plan_sha256": _digest(plan),
            "rows": rows,
            "rows_sha256": _digest(rows),
        },
    )


def evaluate(root: Path, plan=None, *, send=False, trust=False, limit=None, progress=None):
    if limit is not None and limit < 1:
        raise ValueError("Use a positive --limit.")
    new = plan is not None
    if new:
        plan = _validated(plan)
        _consent(plan, send, trust)
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
    check_private(root)
    with lock(root, owner=True) as owner:
        if owner is None:
            raise ValueError("This evaluation is already active.")
        if new:
            (root / "runs").mkdir(mode=0o700)
            write_json(root / "manifest.json", plan)
            _commit(root, plan, [])
        else:
            check_private(root / "runs")
            plan = _validated(read_json(root / "manifest.json"))
            _consent(plan, send, trust)
        ordered = list(schedule(plan))
        rows = _read_checkpoint(root, plan, ordered)
        data = _publish(root, plan, rows)
        for cell in ordered[len(rows) :][:limit]:
            if progress:
                progress(len(rows) + 1, plan["planned"], cell)
            row = _trial(_cell_path(root), cell, plan)
            rows.append(row)
            _commit(root, plan, rows)
            data = _publish(root, plan, rows)
        return data


def read_results(root):
    """Display completed trials using the saved manifest, even on a newer installation."""
    check_private(root)
    plan = read_json(root / "manifest.json")
    try:
        if (
            plan["format"] != 1
            or not 1 <= plan["planned"] <= 9999
            or not 1 <= plan["repeats"] <= 100
        ):
            raise ValueError("Invalid matrix size.")
        if (
            len(plan["cases"]) * len(plan["models"]) * len(plan["policies"]) * plan["repeats"]
            != plan["planned"]
        ):
            raise ValueError("Invalid matrix shape.")
        rows = _read_checkpoint(root, plan, list(schedule(plan)))
        return aggregate(
            plan, [enrich_archived(root, r, live=plan["mode"] == "live") for r in rows]
        )
    except (KeyError, TypeError, IndexError, ArithmeticError) as exc:
        raise ValueError("Invalid evaluation record.") from exc
