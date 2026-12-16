"""Offline CLI reader and standalone HTML export for the public trace projection."""

import json
from pathlib import Path

from .accounting import estimate_cost
from .trace import read_trace

_COUNTERS = (
    "steps",
    "messages",
    "model_attempts",
    "tool_calls",
    "tool_errors",
    "tool_before_tokens",
    "tool_after_tokens",
    "tool_trimmed",
    "approvals",
    "denied",
    "startup_ms",
    "dispatch_ms",
    "model_ms",
    "tool_ms",
    "approval_ms",
    "pytest_ms",
)


def trace_parser(sub):
    p = sub.add_parser("trace", help="Inspect a local demo, repair, chat or job trace offline")
    p.add_argument("path", type=Path, help="Run directory or trace.json file")
    p.add_argument(
        "--compare", type=Path, help="Reference trace (deltas are current minus reference)"
    )
    p.add_argument("--html", type=Path, help="Write a new, standalone interactive HTML file")
    p.add_argument("--json", action="store_true", help="Print the validated trace and summary")
    for key in ("input", "output", "cache-read", "cache-write"):
        p.add_argument(
            f"--{key}-rate",
            metavar="PRICE",
            help=f"Price per million {key} tokens in your currency",
        )


def _load(path, rates):
    trace = read_trace(path)
    summary = trace["summary"]
    summary["estimated_cost"] = None
    if any(value is not None for value in rates.values()):
        if rates["input_rate"] is None or rates["output_rate"] is None:
            raise ValueError("Estimates require both --input-rate and --output-rate.")
        cost = estimate_cost(summary, **rates)
        if trace["kind"] == "job":
            # Discarded or in-flight runs may have billed calls without a message snapshot.
            reported = {
                s["attempt"]
                for s in trace["spans"]
                if s["kind"] == "model" and s["name"] == "message"
            }
            if trace["status"] != "completed" or any(
                row["status"] != "completed" or row["number"] not in reported
                for row in trace["attempts"]
                if row["role"] != "baseline"
            ):
                cost = None
        if not any(
            span["kind"] in ("agent", "step", "model") and span["status"] != "ok"
            for span in trace["spans"]
        ):
            summary["estimated_cost"] = cost
    return trace


def _delta(current, baseline):
    fields = ("duration_ms", *_COUNTERS)
    if current["kind"] == baseline["kind"] == "job":
        fields += ("parallel_ms",)
    a, b = ({**t["summary"], "duration_ms": t["duration_ms"]} for t in (current, baseline))
    return {key: a[key] - b[key] if None not in (a[key], b[key]) else None for key in fields}


def _terminal(trace, delta=None):
    def value(number):
        return "?" if number is None else str(number)

    def field(key):
        n = trace["duration_ms"] if key == "duration_ms" else summary[key]
        suffix = f" ({delta[key]:+})" if delta and delta.get(key) is not None else ""
        return value(n) + suffix

    summary = trace["summary"]
    print(f"{trace['kind']} | {trace['status']} | {field('duration_ms')} ms")
    if trace["kind"] == "job":
        print("Read-only review | completion does not imply patch acceptance")
        print(f"Source/tests overlap {field('parallel_ms')} ms | pauses excluded")
        for row in trace["attempts"]:
            print(
                f"  {row['number']:2}  {row['role']:8} {row['status']:12} "
                f"start {row['start_ms']} ms | duration {row['duration_ms']} ms"
            )
    else:
        for row in trace["attempts"]:
            print(f"  {row['number']:2}  {row['status']}", row["retry_reason"] or "")
    print(
        f"Steps {field('steps')} | Messages {field('messages')} | Attempts without message "
        f"{field('model_attempts')}"
    )
    print(
        f"Tool requests {field('tool_calls')} | Errors {field('tool_errors')} | "
        f"Approvals {field('approvals')} | Rejected {field('denied')}"
    )
    print("Observed intervals in ms (can overlap)")
    for item in _COUNTERS:
        if item.endswith("_ms"):
            print(f"  {item[:-3]:10} {field(item)}")
    for s in trace["spans"]:
        if s["kind"] == "context":
            review = ""
            if s.get("review_tokens"):
                state = "truncated" if s["review_truncated"] else "full"
                review = f" (includes review {s['review_tokens']}, {state})"
            print(
                f"Turn {s['attempt']} estimated tokens | prompt {s['prompt_tokens']} | "
                f"attachments {s['attachment_tokens']}/{s['budget']} | "
                f"evidence {s['evidence_tokens']}{review} | notes {s['memory_count']} ({s['memory_tokens']})"
            )
    if summary["tool_measured"]:
        print(
            f"Estimated tool text ({summary['tool_measured']} results) | "
            f"{field('tool_before_tokens')} -> {field('tool_after_tokens')} | "
            f"trimmed {field('tool_trimmed')}"
        )
    print("Reported tokens:", summary["usage"] or "unavailable")
    print("Estimated cost:", value(summary["estimated_cost"]))
    if trace["delivery"]:
        print("Delivery:", trace["delivery"])


def write_trace_html(path: Path, current: dict, baseline=None):
    if path.suffix.lower() not in (".htm", ".html"):
        raise ValueError("Choose a new .html file for the trace.")
    template = Path(__file__).with_name("timeline.html").read_text(encoding="utf-8")
    data = {
        "current": current,
        "baseline": baseline,
        "delta": _delta(current, baseline) if baseline else None,
    }
    payload = json.dumps(data, ensure_ascii=True, allow_nan=False).replace("<", r"\u003c")
    with path.open("x", encoding="utf-8") as stream:
        stream.write(template.replace("__TRACE_PAYLOAD__", payload))


def show_trace(args):
    rates = {
        key: getattr(args, key)
        for key in ("input_rate", "output_rate", "cache_read_rate", "cache_write_rate")
    }
    current = _load(args.path, rates)
    baseline = _load(args.compare, rates) if args.compare else None
    delta = _delta(current, baseline) if baseline else None
    data = {"current": current, "baseline": baseline, "delta": delta}
    if args.html:
        write_trace_html(args.html, current, baseline)
    if args.json:
        print(json.dumps(data if baseline else current, indent=2))
    else:
        if baseline:
            print(
                f"Reference: {baseline['kind']} | {baseline['status']} | {baseline['duration_ms']} ms"
            )
            print("Deltas in parentheses are current minus reference.")
        _terminal(current, delta)
        if args.html:
            print("HTML:", args.html)
    return 0
