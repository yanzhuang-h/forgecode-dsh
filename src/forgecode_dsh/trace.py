"""Content-free trace format. Only closed labels, counters and relative times cross this boundary."""

import json
import os
import sys
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic_ns

from .accounting import _covered_ms, summarize
from .metrics import _TOKEN_FIELDS

_TOOLS = {"glob", "grep", "read", "edit", "write", "unknown"}
_NAMES = {
    "context": {"prompt"},
    "host": {"prepare", "review", "delivery", "dispatch"},
    "runtime": {"start", "reuse", "resume"},
    "agent": {"turn"},
    "step": {"step"},
    "model": {"message", "attempt"},
    "tool": _TOOLS,
    "approval": _TOOLS,
    "pytest": {"before", "after", "acceptance", "regression_before", "regression_after", "chat"},
}
_STATUSES = {
    "ok",
    "error",
    "failed",
    "expected_failure",
    "incomplete",
    "interrupted",
    "timeout",
    "allowed-once",
    "rejected",
    "completed",
    "accepted",
    "approval_denied",
    "approval_timeout",
    "turn_incomplete",
    "repair_failed",
    "missing_original_tests",
    "missing_regression",
    "acceptance_failed",
    "baseline_timeout",
    "baseline_empty",
    "baseline_error",
    "baseline_skipped",
    "no_reproducible_failure",
    "runtime_timeout",
    "runtime_error",
    "scope_violation",
    "weak_regression",
    "workspace_changed",
    "patch_conflict",
    "retrying",
    "running",
    "unknown",
}
_JOB_ROLES = {"baseline", "source", "tests", "lead"}
_RUN_STATES = {"running", "completed", "failed", "interrupted", "cancelled"}
_JOB_STATES = _RUN_STATES | {"paused"}
_CONTEXT_FIELDS = (
    "budget",
    "evidence_tokens",
    "memory_tokens",
    "memory_count",
    "attachment_tokens",
    "prompt_tokens",
)
_OPTIONAL_CONTEXT_FIELDS = ("tool_budget", "review_tokens", "review_truncated")
_TEST_FIELDS = ("passed", "failed", "errors", "skipped")
_LIMIT = 16 * 1024 * 1024


def _label(value, allowed):
    return value if isinstance(value, str) and value in allowed else "unknown"


def _number(value, *, optional=False):
    if optional and value is None:
        return None
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError("Invalid trace counter or time.")
    return value


def _span(row):
    kind = row["kind"]
    if not isinstance(kind, str) or kind not in _NAMES:
        raise ValueError("Unsupported trace span.")
    span = {
        "kind": kind,
        "name": _label(row.get("name"), _NAMES[kind]),
        "status": _label(row.get("status"), _STATUSES),
        "attempt": _number(row["attempt"]),
        "step": _number(row.get("step"), optional=True),
        "start_ms": _number(row["start_ms"]),
        "duration_ms": _number(row.get("duration_ms"), optional=True),
    }
    if (
        kind == "runtime" or (kind == "host" and span["name"] == "dispatch")
    ) and "dispatch_parts" in row:
        parts = row["dispatch_parts"]
        if not isinstance(parts, dict):
            raise ValueError("Invalid dispatch breakdown.")
        checked = {
            key: _number(parts.get(key)) for key in ("queue_ms", "admission_ms", "pre_step_ms")
        }
        if kind == "host" and sum(checked.values()) != span["duration_ms"]:
            raise ValueError("Inconsistent dispatch breakdown.")
        span["dispatch_parts"] = checked
    if kind in ("tool", "approval"):
        span["tool_id"] = _number(row.get("tool_id"), optional=True)
    if kind == "context":
        for key in _CONTEXT_FIELDS:
            span[key] = _number(row.get(key))
        for key in _OPTIONAL_CONTEXT_FIELDS:
            if key in row:
                span[key] = _number(row[key])
        if "review_tokens" in span or "review_truncated" in span:
            tokens, clipped = span.get("review_tokens"), span.get("review_truncated")
            if (
                tokens is None
                or clipped not in (0, 1)
                or not clipped <= tokens <= span["evidence_tokens"]
            ):
                raise ValueError("Invalid review token count or truncation flag.")
        if span["attachment_tokens"] > span["budget"] or span["duration_ms"] != 0:
            raise ValueError("Invalid context budget or time.")
    if kind == "tool" and "before_tokens" in row and span["name"] in ("read", "grep", "glob"):
        before, after = _number(row["before_tokens"]), _number(row["after_tokens"])
        if before < after or row.get("trimmed") is not (before > after):
            raise ValueError("Invalid tool preview sizes.")
        span.update(before_tokens=before, after_tokens=after, trimmed=before > after)
    if kind == "pytest":
        for key in _TEST_FIELDS:
            span[key] = _number(row.get(key), optional=True)
    if kind == "model":
        usage = row.get("usage") or {}
        if not isinstance(usage, dict):
            raise ValueError("Invalid trace usage.")
        span["usage"] = {k: _number(usage[k]) for k in _TOKEN_FIELDS if k in usage} or None
    return span


def _job_attempt(number, row, duration):
    role, status = row["role"], row["status"]
    start, length = _number(row["start_ms"]), _number(row["duration_ms"])
    if role not in _JOB_ROLES or status not in _RUN_STATES or start + length > duration:
        raise ValueError("Invalid job role, status or interval.")
    return {
        "number": number,
        "role": role,
        "status": status,
        "start_ms": start,
        "duration_ms": length,
        "changed": None,
        "retry_reason": None,
    }


def _check_job_spans(spans, rounds):
    for span in spans:
        if not 1 <= span["attempt"] <= len(rounds):
            raise ValueError("Missing job run.")
        run = rounds[span["attempt"] - 1]
        start = run["start_ms"]
        if (
            span["start_ms"] < start
            or span["start_ms"] + (span["duration_ms"] or 0) > start + run["duration_ms"]
        ):
            raise ValueError("A span extends beyond its job run.")
        if run["role"] == "baseline":
            valid = span["kind"] == "pytest" and span["name"] == "before"
        else:
            valid = span["kind"] in ("runtime", "step", "model", "tool", "approval", "context") or (
                span["kind"],
                span["name"],
            ) == ("host", "dispatch")
        if not valid or span["status"] == "accepted":
            raise ValueError("Invalid review event.")


def _parallel_ms(rounds):
    """Measure intersection of role coverage, including retried runs only where they overlap."""
    source = [r for r in rounds if r["role"] == "source"]
    tests = [r for r in rounds if r["role"] == "tests"]
    return _covered_ms(source) + _covered_ms(tests) - _covered_ms(source + tests)


def _project(data):
    """Rebuild derived data even for a trace someone edited or sent us."""
    if type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("Expected ForgeCode trace version 1.")
    job = data["kind"] == "job"
    if job and data["status"] not in _JOB_STATES:
        raise ValueError("Invalid job status.")
    if not job and data["kind"] not in ("repair", "demo", "chat"):
        raise ValueError("Unknown run kind.")
    spans = [_span(row) for row in data["spans"]]
    spans.sort(key=lambda s: s["start_ms"])
    duration = _number(data["duration_ms"])
    if any(s["start_ms"] + (s["duration_ms"] or 0) > duration for s in spans):
        raise ValueError("A span extends beyond the trace.")
    rounds = []
    for i, row in enumerate(data["attempts"], start=1):
        if job:
            rounds.append(_job_attempt(i, row, duration))
            continue
        rounds.append(
            {
                "number": i,
                "status": _label(row.get("status"), _STATUSES),
                "changed": _number(row.get("changed"), optional=True),
                "retry_reason": _label(
                    row.get("retry_reason"), {"pytest_failure", "missing_regression"}
                )
                if row.get("retry_reason")
                else None,
            }
        )
    if any(row["attempt"] > len(rounds) for row in spans):
        raise ValueError("Trace refers to an unknown attempt.")
    summary = summarize(spans)
    if job:
        _check_job_spans(spans, rounds)
        summary["parallel_ms"] = _parallel_ms(rounds)
    measured = [s for s in spans if s["kind"] == "tool" and "before_tokens" in s]
    for field in ("before_tokens", "after_tokens", "trimmed"):
        summary["tool_" + field] = sum(s[field] for s in measured) if measured else None
    summary["tool_measured"] = len(measured)
    summary["dispatch_ms"] = _covered_ms(
        [s for s in spans if s["kind"] == "host" and s["name"] == "dispatch"]
    )
    return {
        "version": 1,
        "kind": data["kind"],
        "duration_ms": duration,
        "status": data["status"] if job else _label(data.get("status"), _STATUSES),
        "attempts": rounds,
        "delivery": _label(
            data.get("delivery"),
            {"fixture", "checked", "head_only", "workspace_changed", "patch_conflict"},
        )
        if not job and data.get("delivery")
        else None,
        "stop_reason": "no_progress"
        if not job and data.get("stop_reason") == "no_progress"
        else None,
        "spans": spans,
        "summary": summary,
    }


def read_trace(path: Path) -> dict:
    """Read only the dedicated, bounded trace. Never parse reports, chat text or logs."""
    if path.is_dir():
        path = path / "trace.json"
    if not path.is_file() or path.is_symlink():
        raise ValueError(
            "No trace.json found. Use a v0.4 or newer run directory or a saved trace file."
        )
    try:
        with path.open("rb") as stream:
            raw = stream.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise ValueError
        return _project(json.loads(raw))
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        raise ValueError("Invalid, oversized or incompatible ForgeCode trace.") from exc


def _save(root, data):
    raw = json.dumps(_project(data), ensure_ascii=True, separators=(",", ":")) + "\n"
    if len(raw) > _LIMIT:
        raise ValueError("Trace size limit reached.")
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as f:
            temporary = f.name
            f.write(raw)
        os.replace(temporary, root / "trace.json")
    finally:
        if temporary:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass


def _offset_span(child, attempt, start, end):
    # Two monotonic clocks rounded to milliseconds can disagree by one tick.
    item = _span({**child, "attempt": attempt})
    item["start_ms"] = min(end, start + item["start_ms"])
    if item["duration_ms"] is not None:
        item["duration_ms"] = min(item["duration_ms"], end - item["start_ms"])
    return item


def _dispatch(nested, attempt):
    # dsh can prepare context after start_session but before the first step.
    ready = next((s for s in nested if s["kind"] == "runtime" and s["status"] == "ok"), None)
    first = next((s["start_ms"] for s in nested if s["kind"] == "step"), None)
    if ready and ready["duration_ms"] is not None and first is not None:
        start = ready["start_ms"] + ready["duration_ms"]
        if first >= start:
            parts = ready.pop("dispatch_parts", None)
            extra = (
                {"dispatch_parts": parts} if parts and sum(parts.values()) == first - start else {}
            )
            nested.append(
                {
                    **extra,
                    "kind": "host",
                    "name": "dispatch",
                    "start_ms": start,
                    "duration_ms": first - start,
                    "status": "ok",
                    "attempt": attempt,
                }
            )


def save_job_trace(root: Path, runs: list[dict], status: str, duration_ms: int) -> None:
    """Project a checkpoint on the supervisor's active clock, retaining concurrent starts."""
    duration = _number(duration_ms)
    spans = []
    rounds = []
    for number, run in enumerate(runs, start=1):
        start = min(duration, _number(run["start_ms"]))
        end = min(duration, start + _number(run["duration_ms"]))
        rounds.append(
            {
                "role": run["role"],
                "status": run["status"],
                "start_ms": start,
                "duration_ms": end - start,
            }
        )
        nested = [_offset_span(child, number, start, end) for child in run["spans"]]
        _dispatch(nested, number)
        spans.extend(nested)
    _save(
        root,
        {
            "version": 1,
            "kind": "job",
            "duration_ms": duration,
            "status": status,
            "attempts": rounds,
            "spans": spans,
        },
    )


class Trace:
    """Repair uses elapsed time. Chat concatenates activity and omits idle time between commands."""

    def __init__(self, root: Path, kind: str, previous: dict | None = None):
        self.root = root
        self.kind = kind
        self.spans = previous["spans"] if previous else []
        self.attempts = previous["attempts"] if previous else []
        self.offset = previous["duration_ms"] if previous else 0
        self.started = monotonic_ns()
        self.enabled = True

    def now(self):
        return self.offset + (monotonic_ns() - self.started) // 1_000_000

    def context(self, attempt: int, stats: dict):
        """Record one host input at its dispatch boundary, without any text or note keys."""
        if self.enabled:
            self.spans.append(
                {
                    "kind": "context",
                    "name": "prompt",
                    "status": "ok",
                    "attempt": attempt,
                    "start_ms": self.now(),
                    "duration_ms": 0,
                    **{key: stats[key] for key in _CONTEXT_FIELDS},
                    **{key: stats[key] for key in _OPTIONAL_CONTEXT_FIELDS if key in stats},
                }
            )

    @contextmanager
    def measure(self, kind, name, attempt=0, *, runtime=None):
        start = self.now()
        row = {"kind": kind, "name": name, "start_ms": start, "attempt": attempt, "status": "ok"}
        try:
            yield row
        except BaseException as exc:
            row["status"] = (
                "interrupted"
                if isinstance(exc, KeyboardInterrupt)
                else "timeout"
                if isinstance(exc, TimeoutError)
                else "error"
            )
            raise
        finally:
            end = self.now()
            row["duration_ms"] = end - start
            self.spans.append(row)
            children = getattr(runtime, "last_spans", None)
            if isinstance(children, list):
                nested = []
                for child in children:
                    try:
                        item = _offset_span(child, attempt, start, end)
                    except (ValueError, KeyError, TypeError, AttributeError):
                        continue
                    nested.append(item)
                _dispatch(nested, attempt)
                self.spans.extend(nested)

    def pytest(self, name, attempt, run, *args, **kwargs):
        with self.measure("pytest", name, attempt) as span:
            result = run(*args, **kwargs)
            span.update({key: result.get(key) for key in _TEST_FIELDS})
            if result["exit_code"] == 124:
                span["status"] = "timeout"
            elif result.get("errors") or result["exit_code"] not in (0, 1, 5):
                span["status"] = "error"
            elif result["exit_code"]:
                expected = name in ("before", "regression_before") and result.get("failed")
                span["status"] = (
                    "expected_failure" if expected and not result.get("skipped") else "failed"
                )
            return result

    def save(self, status, *, delivery=None, stop_reason=None):
        if not self.enabled:
            return
        try:
            _save(
                self.root,
                {
                    "version": 1,
                    "kind": self.kind,
                    "duration_ms": self.now(),
                    "status": status,
                    "delivery": delivery,
                    "stop_reason": stop_reason,
                    "attempts": self.attempts,
                    "spans": self.spans,
                },
            )
        except (OSError, ValueError, KeyError, TypeError):
            self.enabled = False
            print("Trace unavailable. Previous trace data may be stale.", file=sys.stderr)


def chat_trace(root: Path) -> Trace:
    path = root / "trace.json"
    try:
        if path.exists():
            previous = read_trace(path)
            if previous["kind"] != "chat":
                raise ValueError
            return Trace(root, "chat", previous)
    except (OSError, ValueError):
        print("Cannot append to saved chat trace. Existing file preserved.", file=sys.stderr)
        trace = Trace(root, "chat")
        trace.enabled = False
        return trace
    return Trace(root, "chat")
