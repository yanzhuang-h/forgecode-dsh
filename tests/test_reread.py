"""Probability, per-source attribution, and real runtime recovery."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from forgecode_dsh import evaluation as ev
from forgecode_dsh.cli import main
from forgecode_dsh.read_stats import ReadStats
from forgecode_dsh.runtime import validate_probability


def plan(**options):
    default = dict(
        case_ids=["timeout-units"],
        models=["script-reread"],
        policies=["adaptive-v2"],
        repeats=1,
        seed=42,
        timeout=60,
        max_attempts=1,
        prices={},
    )
    return ev.build_plan(**{**default, **options})


@pytest.mark.parametrize("p", [-0.01, 1.1, True, False, "0.7", float("nan"), float("inf")])
def test_invalid_probability(p):
    with pytest.raises(ValueError):
        plan(reread_probability=p)


def test_no_implicit_new_trials_or_silent_policy_change():
    assert ev.DEFAULT_POLICIES == ("native", "bounded")
    assert ev.SCRIPTS == ("script-reference", "script-partial")
    assert plan()["reread_probability"] == 0.75
    assert plan(reread_probability=0)["reread_probability"] == 0.0
    with pytest.raises(ValueError):
        plan(policies=["native"], reread_probability=0.5)
    with pytest.raises(ValueError):
        validate_probability(0.5, 0)
    with pytest.raises(ValueError):
        ev._validated({**plan(), "reread_probability": None})


def read(step, *, key="a", path="secret.py", clipped=False, fail=False, name="read"):
    content = {"type": "text", "text": "abcd" if clipped else "abcdefghij"}
    if clipped:
        content.update(forgecodePreview={"before": 7, "after": 5})
    return [
        dict(
            type="tool/call",
            data=dict(name=name, step=step, callId=key, arguments=json.dumps({"file_path": path})),
        ),
        dict(
            type="tool/result",
            data=dict(message=dict(toolCallId=key, content=[content], isError=fail)),
        ),
    ]


def test_only_later_successful_reads_of_unchanged_source_count():
    stats = ReadStats()
    sources = {"secret.py"}
    stats.observe(
        read(1, clipped=True) + read(1) + read(2, fail=True) + read(3, path="tests/test_me.py"),
        sources,
    )
    assert stats.summary() == dict(
        source_reads=2, source_tokens=12, clipped_sources=1, reread_sources=0, recovered_sources=0
    )
    stats.observe(read(1) + read(2), sources)
    assert stats.summary()["recovered_sources"] == stats.summary()["reread_sources"] == 1
    assert "secret" not in json.dumps(stats.summary())
    reset = ReadStats()
    reset.observe(read(1, clipped=True) + read(2, name="edit") + read(3), sources)
    assert reset.summary()["reread_sources"] == 0


@pytest.mark.integration
@pytest.mark.parametrize(("probability", "rereads"), [(0.55, 1), (0.58, 0)])
def test_probability_reverses_medium_decision(probability, rereads):
    # Fix temporary path length, since the upstream read header contains the path.
    with TemporaryDirectory(dir="/tmp") as folder:
        import tempfile
        from unittest.mock import patch

        with patch.object(tempfile, "tempdir", "/tmp"):
            result = ev.evaluate(Path(folder) / "calibration", plan(reread_probability=probability))
        (row,) = result["rows"]
        assert row["accepted"]
        assert row["source_reads"] == 1 + rereads
        assert (
            row["clipped_sources"] == row["reread_sources"] == row["recovered_sources"] == rereads
        )
        assert row["source_tokens"] == 559 + 244 * rereads
        assert row["tool_calls"] == 5 + rereads
        assert result["groups"][0]["total_source_tokens"] == row["source_tokens"]


def test_cli_length_sweep_and_model_isolation(tmp_path, capsys):
    assert main(["eval", "list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert len(listing["cases"]) == 4
    assert listing["length_sweep"] == ["timeout-short", "timeout-units", "timeout-long"]
    assert "script-reread" in listing["scripted"]
    root = tmp_path / "invalid"
    assert (
        main(
            [
                "eval",
                "run",
                "--out",
                str(root),
                "--length-sweep",
                "--model",
                "script-reread",
                "--model",
                "deepseek-flash",
                "--policy",
                "adaptive-v2",
            ]
        )
        == 2
    )
    assert not root.exists()
