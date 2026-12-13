"""Deterministic text retrieval probe. No model, SDK, or network required."""

from collections.abc import Iterator
from statistics import mean

from .preview import estimate, head_tail, preview

_LINES = 50_000
_POSITIONS = (25_000, 49_200, 49_750, 49_990)


def _fixture(position: int) -> Iterator[str]:
    """Vary only the location of the useful lines in the synthetic log."""
    evidence = {
        position - 1: "INPUT started=True is_error=True\n",
        position: "ERROR test_read_not_found: incorrect execution count\n",
        position + 1: "OBSERVED (1, 0, 0) EXPECTED (1, 1, 0)\n",
        _LINES: "1 failed in 0.01s\n",
    }
    for i in range(1, _LINES + 1):
        yield evidence.get(i, f"INFO fixture #{i:05d} ok\n")


def run_benchmark(budget: int = 1500) -> dict:
    """A hit requires input, error name, count comparison and summary together."""
    markers = (
        "started=True is_error=True",
        "test_read_not_found",
        "(1, 0, 0) EXPECTED (1, 1, 0)",
        "1 failed",
    )
    cases = []
    output = {"budget": budget, "lines": _LINES, "positions": list(_POSITIONS), "cases": cases}
    for name, render in (("head_tail", head_tail), ("pytest", preview)):
        rows = []
        for line in _POSITIONS:
            text = render(_fixture(line), budget)
            rows.append(
                {
                    "strategy": name,
                    "line": line,
                    "hit": all(m in text for m in markers),
                    "estimated_tokens": estimate(text),
                }
            )
        hits = sum(row["hit"] for row in rows)
        output[name] = {
            "hits": hits,
            "total": len(rows),
            "hit_rate": hits / len(rows),
            "mean_estimated_tokens": mean(r["estimated_tokens"] for r in rows),
        }
        cases.extend(rows)
    return output
