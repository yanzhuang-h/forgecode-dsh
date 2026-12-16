"""Evaluate real counter semantics on content-free synthetic traces, without model calls."""

import pytest

from forgecode_dsh.eval_metrics import aggregate, enrich_archived, observation
from forgecode_dsh.state_io import write_json

_USAGE = {"inputTokens": 6, "outputTokens": 2, "cacheReadTokens": 7, "totalTokens": 15}
_PRICES = {"input_rate": "2", "output_rate": "3", "cache_read_rate": "1"}
_TOKENS = ("provider_input_tokens", "cache_read_tokens", "provider_output_tokens")


def _phase(kind, name, start, length, **fields):
    return {
        "kind": kind,
        "name": name,
        "start_ms": start,
        "duration_ms": length,
        "status": "ok",
        "attempt": 1,
        **fields,
    }


def _trace(folder, spans):
    write_json(
        folder / "trace.json",
        {
            "kind": "repair",
            "version": 1,
            "duration_ms": 100,
            "status": "repair_failed",
            "attempts": [{"status": "repair_failed"}],
            "spans": spans,
        },
    )


def _observe(folder, *, live=True, elapsed=100):
    return observation(
        folder,
        {"accepted": False, "attempts": [{}], "status": "repair_failed", "elapsed_ms": elapsed},
        {"model": "a", "case": "cache-ttl", "policy": "native", "repeat": 1},
        live=live,
        rates=_PRICES,
        hidden_count=3,
    )


def test_account_once_for_overlapping_approval_waits_and_keep_observed_zero(tmp_path):
    _trace(
        tmp_path,
        [
            _phase("runtime", "start", 0, 5),
            _phase("host", "dispatch", 5, 0),
            _phase("model", "message", 5, 15, usage=_USAGE),
            _phase("tool", "edit", 20, 75),
            _phase("approval", "edit", 25, 40),
            _phase("approval", "write", 40, 50),
        ],
    )
    row = _observe(tmp_path)
    assert (row["elapsed_ms"], row["approval_ms"], row["active_ms"]) == (100, 65, 35)
    assert (row["startup_ms"], row["dispatch_ms"], row["model_ms"]) == (5, 0, 15)
    assert [row[k] for k in _TOKENS] == [6, 7, 2]
    assert row["provider_tokens"] == 15 and row["cost"] == "0.000025"
    scripted = _observe(tmp_path, live=False)
    assert all(scripted[k] is None for k in (*_TOKENS, "provider_tokens", "cost"))


@pytest.mark.parametrize(
    "elapsed,wait,expected",
    [
        (100, 100, 0),
        (100, 0, 100),
        (100, None, None),
        (None, 0, None),
        (5, 6, None),
        (True, 0, None),
    ],
)
def test_missing_wait_or_invalid_elapsed_never_becomes_a_speedup(tmp_path, elapsed, wait, expected):
    _trace(tmp_path, [_phase("approval", "edit", 0, wait)])
    row = _observe(tmp_path, elapsed=elapsed)
    assert row["active_ms"] == expected
    assert row["model_ms"] is row["dispatch_ms"] is row["startup_ms"] is None


def test_missing_trace_has_no_adjusted_measurement(tmp_path):
    row = _observe(tmp_path)
    assert row["elapsed_ms"] == 100
    assert row["approval_ms"] is row["active_ms"] is None


def test_only_report_components_present_in_every_message(tmp_path):
    _trace(
        tmp_path,
        [
            _phase("model", "message", 0, 5, usage=_USAGE),
            _phase("model", "message", 5, 1, usage={"inputTokens": 0, "outputTokens": 1}),
        ],
    )
    row = _observe(tmp_path)
    assert [row[k] for k in _TOKENS] == [6, None, 3]
    assert row["provider_tokens"] is row["cost"] is None


@pytest.mark.parametrize(
    "extra",
    [
        _phase("model", "attempt", 10, 15),
        _phase("step", "step", 0, 50, status="incomplete"),
        _phase("agent", "turn", 0, 50, status="timeout"),
    ],
)
def test_uncommitted_or_incomplete_attempt_hides_provider_accounting(tmp_path, extra):
    _trace(tmp_path, [_phase("model", "message", 0, 10, usage=_USAGE), extra])
    row = _observe(tmp_path)
    assert all(row[k] is None for k in (*_TOKENS, "provider_tokens", "cost"))


def test_legacy_enrichment_requires_matching_trace_and_never_writes(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir(mode=0o700)
    folder = runs / "0001"
    folder.mkdir(mode=0o700)
    _trace(folder, [_phase("model", "message", 0, 10, usage=_USAGE)])
    current = _observe(folder)
    legacy = current.copy()
    for k in ("active_ms", "model_ms", "dispatch_ms", "startup_ms", *_TOKENS):
        del legacy[k]
    raw = (folder / "trace.json").read_bytes()
    (folder / "trace.html").unlink()
    assert enrich_archived(tmp_path, legacy, live=True) == current
    assert "active_ms" not in legacy
    assert (folder / "trace.json").read_bytes() == raw and not (folder / "trace.html").exists()
    bad_links = ("runs/0001/../../runs/0001/trace.html", str(folder / "trace.html"), None)
    for link in bad_links:
        row = enrich_archived(tmp_path, dict(legacy, trace=link), live=True)
        assert row["model_ms"] is None and row["active_ms"] == 100
    _trace(folder, [_phase("approval", "write", 2, 2), _phase("model", "message", 4, 4)])
    assert enrich_archived(tmp_path, legacy, live=True)["model_ms"] is None
    (folder / "trace.json").unlink()
    orphan = enrich_archived(tmp_path, legacy, live=True)
    assert orphan["active_ms"] == 100 and orphan["model_ms"] is None
    assert orphan["cost"] == legacy["cost"]
    assert enrich_archived(tmp_path, current, live=True) == current


def test_median_of_adjusted_trials_and_matched_measurements_only(tmp_path):
    plan = {"cases": [{}], "repeats": 3, "planned": 6, "models": ["a", "b"], "policies": ["native"]}
    legacy = _observe(tmp_path)
    for key in ("active_ms", "model_ms", "dispatch_ms", "startup_ms", *_TOKENS):
        del legacy[key]
    rows = [
        dict(legacy, repeat=1, elapsed_ms=100, approval_ms=90),
        dict(legacy, repeat=2, elapsed_ms=20, approval_ms=0, dispatch_ms=3),
        dict(legacy, repeat=3, elapsed_ms=40, approval_ms=5, dispatch_ms=5),
        dict(legacy, model="b", repeat=1, elapsed_ms=30, approval_ms=15, dispatch_ms=4),
        dict(legacy, model="b", repeat=2, elapsed_ms=10, approval_ms=None, dispatch_ms=0),
    ]
    data = aggregate(plan, rows)
    first, second = data["groups"]
    assert first["p50_active_ms"] == 20
    assert first["p50_approval_ms"] == 5
    assert first["p50_dispatch_ms"] == 4 and second["p50_active_ms"] == 15
    assert first["p50_model_ms"] is first["p50_provider_input_tokens"] is None
    changes = data["pairs"][0]["right_minus_left"]
    assert changes["active_ms"] == {"pairs": 1, "median_delta": 5}
    assert changes["approval_ms"] == {"pairs": 1, "median_delta": -75}
    assert changes["dispatch_ms"] == {"pairs": 1, "median_delta": -3}
    for key in ("model_ms", *_TOKENS):
        assert changes[key] == {"pairs": 0, "median_delta": None}
