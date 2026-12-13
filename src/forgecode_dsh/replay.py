"""Compare two renders of each real pytest failure report from a trusted fixture."""

from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from .checks import run_tests
from .preview import estimate, head_tail

_NOISE = 50_000
_LIVE = (0, 25_000, 49_200, 50_000)
_TEST = r"""def test_read_not_found(capsys):
    with capsys.disabled():
        print("INFO progress\n" * {live}, end="")
    print("INFO progress\n" * {captured}, end="")
    actual = (1, 0, 0)
    assert actual == (1, 1, 0)
"""

# Count the comparison even if only the short test summary retained it.
_EVIDENCE = {
    "id": "FAILED tests/test_counts.py::test_read_not_found",
    "comparison": "assert (1, 0, 0) == (1, 1, 0)",
    "frame": "tests/test_counts.py:6: AssertionError",
    "summary": "1 failed in ",
}


def _missing(text: str) -> list[str]:
    normalized = text.replace("\\", "/")
    return [key for key, marker in _EVIDENCE.items() if marker not in normalized]


def _validate_log(log: Path, live: int) -> None:
    """Do not score a fixture that failed to produce the requested evidence."""
    with log.open(encoding="utf-8") as stream:
        report = []
        before = after = 0
        for line in stream:
            if line != "INFO progress\n":
                report.append(line)
            elif report:
                after += 1
            else:
                before += 1
    if before != live or after != _NOISE - live or _missing("".join(report)):
        raise RuntimeError(f"Unexpected pytest output in {log.name}")


def run_replay(budget: int = 1500) -> dict:
    """Vary the split between live and captured stdout, keeping total noise fixed."""
    rows = []
    with TemporaryDirectory(prefix="forgecode-replay-") as tmp:
        project = Path(tmp) / "example"
        artifacts = Path(tmp) / "artifacts"
        test = project / "tests" / "test_counts.py"
        test.parent.mkdir(parents=True)
        for live in _LIVE:
            captured = _NOISE - live
            test.write_text(_TEST.format(live=live, captured=captured), encoding="utf-8")
            stage = f"live-{live}"
            result = run_tests(project, artifacts, stage, budget=budget, strategy="pytest")
            if result["exit_code"] != 1 or result["failed"] != 1 or result["errors"]:
                raise RuntimeError(f"Expected a single failing test in {stage}")

            # The first preview came from run_tests. Reopen the exact same log.
            log = artifacts / f"{stage}.log"
            _validate_log(log, live)
            with log.open(encoding="utf-8") as lines:
                baseline = head_tail(lines, budget)
            for strategy, text in (("head_tail", baseline), ("pytest", result["preview"])):
                missing = _missing(text)
                rows.append(
                    {
                        "strategy": strategy,
                        "live_lines": live,
                        "captured_lines": captured,
                        "hit": not missing,
                        "missing": missing,
                        "estimated_tokens": estimate(text),
                    }
                )

    report = {"budget": budget, "noise_lines": _NOISE, "positions": list(_LIVE), "cases": rows}
    for name in ("head_tail", "pytest"):
        cases = [row for row in rows if row["strategy"] == name]
        hits = sum(row["hit"] for row in cases)
        report[name] = {
            "hits": hits,
            "total": len(cases),
            "hit_rate": hits / len(cases),
            "mean_estimated_tokens": mean(row["estimated_tokens"] for row in cases),
        }
    return report
