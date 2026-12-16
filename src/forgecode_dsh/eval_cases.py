"""Versioned synthetic repair tasks and offline scripts for pipeline calibration."""

import json
import re
from collections import ChainMap
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

from . import fixture

SUITE_VERSION = "python-repair-v1"


def _text(result):
    content = result.get("content", "")
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] for part in content if part["type"] == "text")


def _seen(result, line):
    """dsh prefixes each source line with its number and a colon."""
    return line in re.sub(r"(?m)^\d+: ", "", _text(result)).splitlines()


def _inspection(target, results, reread):
    """Return the read plan and the index of the latest source response in it."""
    if not reread:
        return [("read-1", {"file_path": target})], 0
    # Reproduce the extra request seen on Flash using only model-visible
    # evidence. A shortened test file never triggers a source reread.
    steps = [
        ("glob-1", {"pattern": "**/*.py"}),
        ("read-1", {"file_path": target}),
        ("read-2", {"file_path": "tests/test_public.py"}),
    ]
    notice = r"(?m)^\[ForgeCode: (?:(?:earlier|later) )?lines omitted\. "
    if len(results) > 1 and re.search(notice, _text(results[1])):
        steps.append(("read-3", {"file_path": target}))
        return steps, 3
    return steps, 1


# An intentionally wrong draft observed on a 64-bit unit conversion. This
# scripted endpoint has a fixed response to a specific preflight signal.
# Neither test is part of the prompt, guard, case identity or hidden checks.
_BAD_DRAFT = """from timeouts import timeout_seconds


def test_last_whole_second():
    max_int64 = 2**63 - 1
    assert timeout_seconds(max_int64 - 807) == 9223372036854776
"""
_REVISED_DRAFT = """from timeouts import timeout_seconds


def test_last_whole_second():
    k = (2**63 - 1) // 1000
    assert timeout_seconds(1000 * k - 1) == k
    assert timeout_seconds(1000 * k) == k
    assert timeout_seconds(1000 * k + 1) == k + 1
"""


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    task: str
    target: str
    function: str
    source: str
    public: str
    hidden: str
    bug: str
    fix: str
    regression: str
    partial: str | None = None
    new_test: str = "tests/test_forgecode_regression.py"
    hidden_count: int = 3

    @property
    def fingerprint(self) -> str:
        payload = json.dumps([SUITE_VERSION, asdict(self)], sort_keys=True, separators=(",", ":"))
        return sha256(payload.encode()).hexdigest()

    def create(self, base: Path, external: Path) -> None:
        """Only the faulty module and public tests belong in the agent's workspace."""
        base, external = base.resolve(), external.resolve()
        if base.is_relative_to(external) or external.is_relative_to(base):
            raise ValueError("The external tests must be separate from the project.")
        if any(base.iterdir()) or any(external.iterdir()):
            raise ValueError("The case requires empty directories.")
        (base / "tests").mkdir()
        (base / self.target).write_text(self.source, encoding="utf-8")
        (base / "tests/test_public.py").write_text(self.public, encoding="utf-8")
        (external / "test_acceptance.py").write_text(self.hidden, encoding="utf-8")

    def handler(self, profile: str) -> Callable[[list[dict]], dict]:
        """Derive each decision from the request alone so a retried POST is idempotent."""
        if profile not in (
            "script-reference",
            "script-partial",
            "script-reread",
            "script-boundary",
        ):
            raise ValueError("Unknown offline script profile.")
        boundary = profile == "script-boundary"
        if boundary and self.id not in LENGTH_CASES:
            raise ValueError("The boundary script requires a timeout case.")
        replacement = self.partial if profile == "script-partial" and self.partial else self.fix

        def respond(messages):
            _, results = fixture._history(messages)
            errors = [r for r in results if r.get("is_error")]
            revise = (
                boundary
                and len(errors) == 1
                and errors[0].get("tool_use_id") == "write-1"
                and "ForgeCode preflight: no file written. Derive large expected integers"
                in _text(errors[0])
            )
            if errors and not revise:
                return {"type": "text", "text": "Stopped after a tool failure or denial."}
            steps, source = _inspection(self.target, results, profile == "script-reread")
            if len(results) >= len(steps) and not _seen(results[source], self.bug):
                # Derive the offset from an actual search, even though the fixture is known.
                query = {"pattern": f"^def {self.function}", "output_mode": "content"}
                steps.append(("grep-1", query))
                if len(results) >= len(steps):
                    search = results[len(steps) - 1]
                    match = re.search(rf"Line (\d+): def {self.function}\(", _text(search))
                    if not match:
                        return {"type": "text", "text": "Could not locate the function."}
                    window = {"file_path": self.target, "offset": int(match[1]), "limit": 5}
                    read_id = 1 + sum(name.startswith("read-") for name, _ in steps)
                    steps.append((f"read-{read_id}", window))
                    if len(results) >= len(steps) and not _seen(results[len(steps) - 1], self.bug):
                        return {"type": "text", "text": "Missing the expected source line."}
            steps.extend(
                [
                    (
                        "edit-1",
                        {
                            "file_path": self.target,
                            "old_string": self.bug,
                            "new_string": replacement,
                        },
                    ),
                    (
                        "write-1",
                        {
                            "file_path": self.new_test,
                            "content": _BAD_DRAFT if boundary else self.regression,
                        },
                    ),
                ]
            )
            if revise:
                steps.append(("write-2", {"file_path": self.new_test, "content": _REVISED_DRAFT}))
            if [r.get("tool_use_id") for r in results] != [k for k, _ in steps[: len(results)]]:
                return {"type": "text", "text": "Unexpected tool history."}
            if len(results) == len(steps):
                return {"type": "text", "text": "Ready for host verification."}
            call_id, args = steps[len(results)]
            name = call_id.split("-")[0]
            if name in fixture.REASONS:
                args.update(
                    sandbox_permissions="workspace-write", justification=fixture.REASONS[name]
                )
            return {"type": "tool_use", "id": call_id, "name": name, "input": args}

        return respond


_CACHE = Case(
    id="cache-ttl",
    title="Expire cache entries at the deadline",
    task=(
        "Fix is_fresh in cache_policy.py for integer timestamps and nonnegative lifetimes "
        "in seconds. An entry is fresh from the instant it is stored up to, but excluding, "
        "its expiration time. A zero lifetime never permits reuse. Reject future entries."
    ),
    target="cache_policy.py",
    function="is_fresh",
    source="""def is_fresh(stored_at: int, now: int, ttl: int) -> bool:
    age = now - stored_at
    return 0 <= age <= ttl
""",
    bug="    return 0 <= age <= ttl",
    fix="    return 0 <= age < ttl",
    public="""from cache_policy import is_fresh


def test_before_deadline():
    assert is_fresh(50, 59, 10)


def test_at_deadline():
    assert not is_fresh(50, 60, 10)


def test_after_deadline():
    assert not is_fresh(50, 61, 10)
""",
    regression="""from cache_policy import is_fresh


def test_disabled_cache_misses_even_in_write_second():
    assert not is_fresh(120, 120, 0)
""",
    hidden="""from cache_policy import is_fresh


def test_clock_skew():
    assert not is_fresh(1000, 999, 60)


def test_single_second_window():
    assert is_fresh(7, 7, 1)
    assert not is_fresh(7, 8, 1)


def test_expiry_across_epoch():
    assert is_fresh(-3, -1, 3)
    assert not is_fresh(-3, 0, 3)
""",
)

_TAGS = Case(
    id="tag-dedup",
    title="Canonicalize tags before deduplication",
    task=(
        "Fix canonical_tags in tagging.py. For each input string strip surrounding "
        "whitespace, then apply Python's Unicode casefold. Return distinct nonempty "
        "canonical strings in first-seen order. Keep internal whitespace intact."
    ),
    target="tagging.py",
    function="canonical_tags",
    source="""def canonical_tags(values: list[str]) -> list[str]:
    tags = {}
    for value in values:
        tag = value.strip()
        if tag:
            tags[tag] = None
    return list(tags)
""",
    bug="        tag = value.strip()",
    fix="        tag = value.strip().casefold()",
    partial="        tag = value.strip().lower()",
    public="""from tagging import canonical_tags


def test_drop_blanks():
    assert canonical_tags(["", " ", " api  "]) == ["api"]


def test_distinct_in_order():
    assert canonical_tags(["web", "api", "web"]) == ["web", "api"]


def test_case_insensitive():
    assert canonical_tags(["API", "api"]) == ["api"]
""",
    regression="""from tagging import canonical_tags


def test_normalize_before_deduplication():
    assert canonical_tags([" Web ", "DB", "web", " db "]) == ["web", "db"]
""",
    hidden="""from tagging import canonical_tags


def test_expanding_fold():
    assert canonical_tags(["Straße", "STRASSE"]) == ["strasse"]


def test_strip_only_edges():
    assert canonical_tags(["  B  C  ", "a", "B  c"]) == ["b  c", "a"]


def test_empty_input():
    assert canonical_tags([]) == []
""",
)

_QUEUE = Case(
    id="queue-order",
    title="Preserve arrival order within priority levels",
    task=(
        "Fix dispatch_order in dispatch.py. Jobs arrive as a list of (name, priority) "
        "pairs. Return the names in descending integer priority, preserving input order "
        "on ties and keeping duplicates. Negative priorities and empty queues are valid. "
        "Leave the input list unchanged."
    ),
    target="dispatch.py",
    function="dispatch_order",
    source="""def dispatch_order(jobs: list[tuple[str, int]]) -> list[str]:
    pending = sorted(jobs, key=lambda job: (-job[1], job[0]))
    return [name for name, priority in pending]
""",
    bug="    pending = sorted(jobs, key=lambda job: (-job[1], job[0]))",
    fix="    pending = sorted(jobs, key=lambda job: -job[1])",
    public="""from dispatch import dispatch_order


def test_urgent_first():
    assert dispatch_order([("bulk", 1), ("page", 7)]) == ["page", "bulk"]


def test_same_priority():
    assert dispatch_order([("z", 2), ("a", 2)]) == ["z", "a"]


def test_single_job():
    assert dispatch_order([("export", 1)]) == ["export"]
""",
    regression="""from dispatch import dispatch_order


def test_interleaved_arrivals():
    jobs = [("web", 2), ("batch", 0), ("cache", 2), ("audit", 0)]
    assert dispatch_order(jobs) == ["web", "cache", "batch", "audit"]
""",
    hidden="""from dispatch import dispatch_order


def test_empty_queue():
    assert dispatch_order([]) == []


def test_no_mutation():
    jobs = [("wait", -4), ("now", 0), ("later", -1)]
    original = jobs.copy()
    assert dispatch_order(jobs) == ["now", "later", "wait"]
    assert jobs == original


def test_repeated_names():
    jobs = [("sync", -1), ("scan", -1), ("sync", -1)]
    assert dispatch_order(jobs) == ["sync", "scan", "sync"]
""",
)

_TIMEOUT = Case(
    id="timeout-units",
    title="Round millisecond timeouts up to whole seconds",
    task=(
        "Fix timeout_seconds in timeouts.py. The backend takes whole seconds. Return "
        "the smallest integer number of seconds covering the requested duration in "
        "milliseconds. Keep zero and exact multiples of 1000 exact. Preserve precision "
        "across the entire nonnegative signed 64-bit input range. Leave the other "
        "conversion functions unchanged."
    ),
    target="timeouts.py",
    function="timeout_seconds",
    source='''"""Conversions between the client, worker, and scheduler timeout formats."""

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    attempts: int
    connect_ms: int
    read_ms: int
    backoff_ms: int


def parse_policy(config: dict[str, int]) -> RetryPolicy:
    """Read a client retry policy with defaults for optional fields."""
    attempts = config.get("attempts", 1)
    if attempts < 1:
        raise ValueError("At least one attempt is required")
    return RetryPolicy(
        attempts=attempts,
        connect_ms=config.get("connect_ms", 2000),
        read_ms=config.get("read_ms", 5000),
        backoff_ms=config.get("backoff_ms", 250),
    )


def worker_budget(policy: RetryPolicy) -> int:
    """Maximum duration of all attempts including fixed backoff, in ms."""
    requests = policy.attempts * (policy.connect_ms + policy.read_ms)
    return requests + (policy.attempts - 1) * policy.backoff_ms


def timeout_seconds(millis: int) -> int:
    """Convert the worker budget to a whole-second scheduler timeout."""
    return millis // 1000


def scheduler_config(policy: RetryPolicy) -> dict[str, int]:
    return {
        "attempts": policy.attempts,
        "timeout": timeout_seconds(worker_budget(policy)),
    }


def client_config(policy: RetryPolicy) -> dict[str, float]:
    """Client fields are expressed in fractional seconds."""
    return {
        "connect": policy.connect_ms / 1000,
        "read": policy.read_ms / 1000,
        "backoff": policy.backoff_ms / 1000,
    }


def heartbeat_interval(policy: RetryPolicy, beats: int) -> int:
    """Choose a positive millisecond interval within a single attempt."""
    if beats <= 0:
        raise ValueError("Expected at least one heartbeat")
    duration = policy.connect_ms + policy.read_ms
    return max(1, math.floor(duration / beats))
''',
    bug="    return millis // 1000",
    fix="    return (millis + 999) // 1000",
    partial="    return math.ceil(millis / 1000)",
    public="""from timeouts import timeout_seconds


def test_no_timeout():
    assert timeout_seconds(0) == 0


def test_exact_seconds():
    assert timeout_seconds(3000) == 3


def test_fractional_second():
    assert timeout_seconds(1500) == 2
""",
    regression="""from timeouts import timeout_seconds


def test_one_millisecond_still_reserves_a_second():
    assert timeout_seconds(1) == 1
""",
    hidden="""from timeouts import parse_policy, scheduler_config, timeout_seconds


def test_large_integer_remainder():
    assert timeout_seconds(9_000_000_000_000_000_001) == 9_000_000_000_000_001


def test_integer_result():
    seconds = timeout_seconds(999)
    assert type(seconds) is int and seconds == 1


def test_scheduler_includes_partial_backoff():
    policy = parse_policy({"attempts": 2, "backoff_ms": 1})
    assert scheduler_config(policy) == {"attempts": 2, "timeout": 15}
""",
)


CASES: dict[str, Case] = {case.id: case for case in (_CACHE, _TAGS, _QUEUE, _TIMEOUT)}


# Hold the task, public and independent tests, and the call to timeout_seconds
# constant. These two additional fixtures are opt-in, including for live runs.
_SHORT_SOURCE = """import math
from dataclasses import dataclass


@dataclass
class RetryPolicy:
    attempts: int = 1
    connect_ms: int = 2000
    read_ms: int = 5000
    backoff_ms: int = 250


def parse_policy(config):
    return RetryPolicy(**config)


def worker_budget(policy):
    return (policy.attempts * (policy.connect_ms + policy.read_ms)
            + (policy.attempts - 1) * policy.backoff_ms)


""" + _TIMEOUT.source[
    _TIMEOUT.source.index("def timeout_seconds") : _TIMEOUT.source.index("def client_config")
]


def _long_source():
    """Generate a single module of service-specific timeout configuration adapters."""
    services = (
        ("auth", 2, 150, 500, 100),
        ("catalog", 3, 300, 1000, 200),
        ("inventory", 3, 200, 800, 100),
        ("orders", 1, 500, 3000, 0),
        ("billing", 1, 1000, 5000, 0),
        ("shipping", 2, 250, 3500, 250),
        ("email", 4, 400, 4500, 500),
        ("archive", 3, 1000, 30000, 2000),
        ("reports", 2, 2000, 45000, 1500),
        ("search", 2, 100, 500, 50),
    )
    adapters = [
        f'''def {name}_policy(settings: dict[str, int]) -> RetryPolicy:
    """Resolve {name} request timeouts from a shared configuration."""
    return parse_policy({{
        "attempts": settings.get("{name}_attempts", {attempts}),
        "connect_ms": settings.get("{name}_connect_ms", {connect}),
        "read_ms": settings.get("{name}_read_ms", {read}),
        "backoff_ms": settings.get("{name}_backoff_ms", {backoff}),
    }})


def {name}_budget(settings: dict[str, int]) -> int:
    return worker_budget({name}_policy(settings))


'''
        for name, attempts, connect, read, backoff in services
    ]
    middle = len(adapters) // 2
    start = _TIMEOUT.source.index("def timeout_seconds")
    return "".join(
        [_TIMEOUT.source[:start], *adapters[:middle], _TIMEOUT.source[start:], *adapters[middle:]]
    )


LENGTH_CASES = {
    "timeout-short": replace(
        _TIMEOUT, id="timeout-short", title="Timeouts in a small module", source=_SHORT_SOURCE
    ),
    "timeout-units": _TIMEOUT,
    "timeout-long": replace(
        _TIMEOUT, id="timeout-long", title="Timeouts across service adapters", source=_long_source()
    ),
}
# Resolve original tasks from the canonical suite, including the hidden check count.
# A copied registry can silently keep an outdated acceptance requirement.
ALL_CASES = ChainMap(CASES, {k: v for k, v in LENGTH_CASES.items() if k not in CASES})
