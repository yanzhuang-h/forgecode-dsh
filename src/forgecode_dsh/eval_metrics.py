"""Observed repair outcomes, independent checks and paired comparisons."""

import re
from collections import Counter
from decimal import Decimal, localcontext
from hashlib import sha256
from itertools import combinations
from pathlib import Path
from statistics import median

from .metrics import _count
from .state_io import check_private
from .trace import read_trace
from .trace_view import _load, write_trace_html

# Use the same measurements for group medians and per-pair deltas.
_MEASURES = (
    "elapsed_ms",
    "active_ms",
    "approval_ms",
    "dispatch_ms",
    "model_ms",
    "startup_ms",
    "tool_calls",
    "tool_tokens",
    "source_tokens",
    "source_reads",
    "provider_tokens",
    "provider_input_tokens",
    "cache_read_tokens",
    "provider_output_tokens",
)


def _active_ms(row):
    elapsed, approval = row.get("elapsed_ms"), row.get("approval_ms")
    if not _count(elapsed) or not _count(approval) or approval > elapsed:
        return None
    # The trace already merged overlapping waits. They also overlap tool time.
    return elapsed - approval


def _performance(trace, *, live):
    """Keep unobserved phases distinct from measured sub-millisecond intervals."""
    spans = trace["spans"] if trace else []
    summary = trace["summary"] if trace else {}
    kinds = {s["kind"] for s in spans}
    dispatch = any(s["kind"] == "host" and s["name"] == "dispatch" for s in spans)
    reported = (
        live
        and trace
        and not summary["model_attempts"]
        and all(s["status"] == "ok" for s in spans if s["kind"] in ("agent", "model", "step"))
    )
    usage = (summary.get("usage") or {}) if reported else {}
    return {
        "dispatch_ms": summary.get("dispatch_ms") if dispatch else None,
        "model_ms": summary.get("model_ms") if "model" in kinds else None,
        "startup_ms": summary.get("startup_ms") if "runtime" in kinds else None,
        "provider_input_tokens": usage.get("inputTokens"),
        "cache_read_tokens": usage.get("cacheReadTokens"),
        "provider_output_tokens": usage.get("outputTokens"),
        "provider_tokens": usage.get("totalTokens"),
        "cost": summary.get("estimated_cost") if reported else None,
    }


def enrich_archived(root: Path, row: dict, *, live: bool) -> dict:
    """Read optional v0.7 trace evidence without changing any committed fields or files."""
    if "active_ms" in row:
        return row
    link = row.get("trace")
    trace = None
    if isinstance(link, str) and re.fullmatch(r"runs/[0-9]{4}/trace\.html", link):
        folder = (root / link).parent
        try:
            check_private(root / "runs")
            check_private(folder)
            candidate = read_trace(folder)
            # A replaced or misplaced sidecar should not change a historical measurement.
            if (
                candidate["kind"] == ("repair" if live else "demo")
                and candidate["status"] == row["status"]
                and len(candidate["attempts"]) == row["attempts"]
                and all(
                    candidate["summary"][k] == row[k]
                    for k in ("approval_ms", "tool_calls", "tool_errors", "pytest_ms")
                )
            ):
                trace = candidate
        except (OSError, ValueError):
            pass
    return {**_performance(trace, live=live), "active_ms": _active_ms(row), **row}


def _passed(result):
    if not result:
        return None
    return (
        result["exit_code"] == 0
        and result["passed"] > 0
        and not any(result[k] for k in ("failed", "skipped", "errors"))
    )


def _patch(path):
    data = path.read_bytes()
    # Count only hunk payload. Even a source line beginning with '++' is a change.
    changes = 0
    active = False
    for line in data.split(b"\n"):
        if line.startswith(b"diff --git "):
            active = False
        elif line.startswith(b"@@ "):
            active = True
        elif active and line.startswith((b"+", b"-")):
            changes += 1
    return changes, sha256(data).hexdigest()


def observation(folder: Path, report: dict, cell: dict, *, live, rates, hidden_count):
    """Keep only closed fields and measurements. Logs and raw patches remain private."""
    hidden = _passed(report.get("acceptance"))
    if hidden and report["acceptance"]["passed"] != hidden_count:
        hidden = False
    public = _passed(report.get("after"))
    red, green = report.get("regression_before"), report.get("regression_after")
    regression = None
    if red and green:
        regression = bool(
            red["exit_code"] == 1
            and red["failed"]
            and not red["errors"]
            and not red["skipped"]
            and _passed(green)
            and red["ids"] == green["ids"]
        )
    patch = folder / "changes.patch"
    before = report.get("before") or {}
    reproduced = bool(
        before.get("exit_code") == 1
        and before.get("failed")
        and not before.get("errors")
        and not before.get("skipped")
    )
    accepted = bool(
        reproduced
        and report["accepted"]
        and report["status"] == "accepted"
        and public
        and hidden
        and regression
        and patch.is_file()
        and not patch.is_symlink()
    )
    status = report["status"]
    if report["accepted"] != accepted:
        status = "invalid_evidence"
    lines, digest = _patch(patch) if accepted else (None, None)
    trace = None
    try:
        trace = _load(folder, rates)
    except (ValueError, OSError):
        # Missing trace data must not turn into a zero, or trigger another paid run.
        pass
    summary = trace["summary"] if trace else {}
    link = None
    if trace:
        try:
            write_trace_html(folder / "trace.html", trace)
        except OSError:
            # Keep outcomes even if an optional trace page cannot be written.
            pass
        else:
            link = f"runs/{folder.name}/trace.html"
    diagnostics = report.get("oracle") or {}
    reads = (report.get("agent") or {}).get("source_reads") or {}
    row = {
        **cell,
        "prompt_sha256": report.get("prompt_sha256"),
        "first_step": report.get("first_step"),
        **{
            k: reads.get(k) if _count(reads.get(k)) else None
            for k in (
                "source_reads",
                "source_tokens",
                "clipped_sources",
                "reread_sources",
                "recovered_sources",
            )
        },
        "oracle_status": diagnostics.get("status"),
        "oracle_ms": diagnostics.get("elapsed_ms"),
        "status": status,
        "accepted": accepted,
        "reproduced": reproduced,
        "public_pass": public,
        "hidden_pass": hidden,
        "regression_pass": regression,
        "elapsed_ms": report.get("elapsed_ms"),
        "attempts": len(report["attempts"]),
        "tool_calls": summary.get("tool_calls"),
        "tool_errors": summary.get("tool_errors"),
        "approval_ms": summary.get("approval_ms"),
        "pytest_ms": summary.get("pytest_ms"),
        "tool_tokens": summary.get("tool_after_tokens"),
        "trimmed": summary.get("tool_trimmed"),
        **_performance(trace, live=live),
        "patch_lines": lines,
        "patch_sha256": digest,
        "trace": link,
    }
    if cell.get("policy") == "self-check":
        # The runtime reports cumulative counts across turns. Missing telemetry
        # or an inconsistent pair cannot establish that no writes were blocked.
        preflight = report.get("preflight")
        checked = blocked = None
        if isinstance(preflight, dict):
            checked, blocked = preflight.get("checked"), preflight.get("blocked")
            if not (_count(checked) and _count(blocked) and blocked <= checked < 2**53):
                checked = blocked = None
        row.update(preflight_checked=checked, preflight_blocked=blocked)
    row["active_ms"] = _active_ms(row)
    return row


def _median(rows, key):
    values = [r[key] for r in rows if r.get(key) is not None]
    return median(values) if values else None


def _total_cost(rows):
    if not rows or any(r["cost"] is None for r in rows):
        return None
    with localcontext() as ctx:
        ctx.prec = 350
        return format(sum(Decimal(r["cost"]) for r in rows), "f")


def _total(rows, field):
    if not rows or not all(_count(r.get(field)) for r in rows):
        return None
    return sum(r[field] for r in rows)


def _group(rows, planned):
    n = len(rows)
    passed = sum(r["accepted"] for r in rows)
    return {
        "planned": planned,
        "finished": n,
        "accepted": passed,
        "acceptance_rate": passed / n if n else None,
        "failure_counts": dict(Counter(r["status"] for r in rows if not r["accepted"])),
        "public_only": sum(r["public_pass"] is True and r["hidden_pass"] is False for r in rows),
        "total_cost": _total_cost(rows),
        "reference_conflicts": sum(r.get("oracle_status") == "reference_conflict" for r in rows),
        **{
            "total_" + key: _total(rows, key)
            for key in (
                "provider_tokens",
                "tool_tokens",
                "source_tokens",
                "source_reads",
                "clipped_sources",
                "reread_sources",
                "recovered_sources",
                "provider_input_tokens",
                "cache_read_tokens",
                "provider_output_tokens",
            )
        },
        **{f"p50_{name}": _median(rows, name) for name in _MEASURES},
        "p50_patch_lines_accepted": _median(rows, "patch_lines"),
    }


def _pair(rows, axis, fixed, value, left, right):
    """Only match identical case and repetition on the other, fixed axis."""

    def selected(label):
        return {(r["case"], r["repeat"]): r for r in rows if r[fixed] == value and r[axis] == label}

    a, b = selected(left), selected(right)
    pairs = [(a[k], b[k]) for k in sorted(a.keys() & b.keys())]
    changes = {}
    for name in (*_MEASURES, "patch_lines"):
        valid = [
            y[name] - x[name]
            for x, y in pairs
            if x.get(name) is not None and y.get(name) is not None
        ]
        changes[name] = {"pairs": len(valid), "median_delta": median(valid) if valid else None}
    solved = [(x, y) for x, y in pairs if x["accepted"] and y["accepted"]]
    return {
        "axis": axis,
        fixed: value,
        "left": left,
        "right": right,
        "matched": len(pairs),
        "same_prompt": sum(
            bool(x.get("prompt_sha256")) and x["prompt_sha256"] == y.get("prompt_sha256")
            for x, y in pairs
        ),
        "right_wins": sum(y["accepted"] and not x["accepted"] for x, y in pairs),
        "left_wins": sum(x["accepted"] and not y["accepted"] for x, y in pairs),
        "both_accepted": len(solved),
        "both_failed": sum(not x["accepted"] and not y["accepted"] for x, y in pairs),
        "same_accepted_patch": sum(x["patch_sha256"] == y["patch_sha256"] for x, y in solved),
        "right_minus_left": changes,
    }


def aggregate(plan, rows):
    rows = [r if "active_ms" in r else {**r, "active_ms": _active_ms(r)} for r in rows]
    n = len(plan["cases"]) * plan["repeats"]
    groups = []
    for model in plan["models"]:
        for policy in plan["policies"]:
            items = [r for r in rows if r["model"] == model and r["policy"] == policy]
            group = {"model": model, "policy": policy, **_group(items, n)}
            if policy == "self-check":
                group.update(
                    preflight_observed=sum(_count(r.get("preflight_checked")) for r in items),
                    total_preflight_checked=_total(items, "preflight_checked"),
                    total_preflight_blocked=_total(items, "preflight_blocked"),
                )
            groups.append(group)
    pairs = []
    for axis, fixed, labels, values in (
        ("model", "policy", plan["models"], plan["policies"]),
        ("policy", "model", plan["policies"], plan["models"]),
    ):
        for value in values:
            for left, right in combinations(labels, 2):
                pairs.append(_pair(rows, axis, fixed, value, left, right))
    return {
        **plan,
        "rows": rows,
        "groups": groups,
        "pairs": pairs,
        "complete": len(rows) == plan["planned"],
    }
