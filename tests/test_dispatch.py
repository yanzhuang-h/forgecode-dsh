"""Check dispatch clock boundaries, compatibility and named-read opt-in."""

import sys
from unittest.mock import Mock

import pytest

from forgecode_dsh import cli, evaluation, workflow
from forgecode_dsh.instrument import TurnTrace
from forgecode_dsh.trace import _dispatch, _span, read_trace


def test_observation_order_and_private_metadata():
    t = TurnTrace()
    t.enter_sdk(13)
    t.observe({"type": "turn/start", "data": {"text": "secret"}}, 17)
    t.observe({"type": "turn/start", "data": {}}, 24)
    assert t.dispatch_parts(10, None) is None
    assert t.dispatch_parts(16, 31) is None
    assert t.dispatch_parts(10, 14) is None
    parts = t.dispatch_parts(10, 31)
    assert parts == {"queue_ms": 3, "admission_ms": 4, "pre_step_ms": 14}
    assert t.finish() == []
    nested = [
        {
            "kind": "runtime",
            "start_ms": 72,
            "duration_ms": 10,
            "status": "ok",
            "dispatch_parts": parts,
        },
        {"kind": "step", "start_ms": 103},
    ]
    _dispatch(nested, 1)
    assert _span(nested[-1])["dispatch_parts"] == parts
    assert "dispatch_parts" not in nested[0]
    with pytest.raises(ValueError, match="breakdown"):
        _span(dict(nested[-1], duration_ms=22))
    del nested[-1]["dispatch_parts"]
    assert "dispatch_parts" not in _span(nested[-1])


def test_missing_turn_marker_stays_unknown():
    t = TurnTrace()
    t.enter_sdk(10)
    t.observe({"type": "other", "data": {"step": 5}}, 12)
    assert t.dispatch_parts(10, 55) is None


@pytest.mark.parametrize(
    "args",
    [
        dict(tool_budget=256, focus_symbols=("unknown",)),
        dict(tool_budget=0, focus_symbols=("timeout_seconds",)),
        dict(tool_budget=256, focus_symbols=("*.py",)),
        dict(tool_budget=256, focus_symbols=("x",) * 9),
    ],
)
def test_focus_rejects_bad_inputs_before_work(tmp_path, args):
    with pytest.raises(ValueError):
        workflow.execute(
            tmp_path / "bad", eval_case="timeout-units", eval_model="script-reference", **args
        )
    assert not (tmp_path / "bad").exists()


def test_repair_forwards_explicit_focus(monkeypatch, tmp_path):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "unusable-placeholder")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    stub = Mock(side_effect=ValueError("no network"))
    monkeypatch.setattr(workflow, "execute", stub)
    if hasattr(cli, "execute"):
        monkeypatch.setattr(cli, "execute", stub)
    result = cli.main(
        [
            "repair",
            str(tmp_path),
            "--task",
            "fix f",
            "--send-to-deepseek",
            "--tool-budget",
            "256",
            "--focus-symbol",
            "f",
        ]
    )
    assert result == 2
    assert stub.call_args.kwargs["focus_symbols"] == ("f",)


@pytest.mark.integration
def test_focused_matrix_real_runtime_local_endpoint(tmp_path):
    assert evaluation.DEFAULT_POLICIES == ("native", "bounded")
    root = tmp_path / "eval"
    plan = evaluation.build_plan(
        case_ids=["timeout-units"],
        models=["script-reference"],
        policies=["focused"],
        seed=42,
        repeats=1,
        timeout=45,
        max_attempts=1,
        prices={},
    )
    data = evaluation.evaluate(root, plan)
    assert data == evaluation.read_results(root)
    (row,) = data["rows"]
    assert row["accepted"] and row["tool_calls"] == 3
    assert row["tool_tokens"] <= 256
    assert row["active_ms"] == row["elapsed_ms"] - row["approval_ms"]
    assert row["provider_tokens"] is None and row["cost"] is None
    trace = read_trace(root / "runs" / "0001")
    (dispatch,) = [s for s in trace["spans"] if s["name"] == "dispatch"]
    assert row["dispatch_ms"] == sum(dispatch["dispatch_parts"].values()) == dispatch["duration_ms"]
