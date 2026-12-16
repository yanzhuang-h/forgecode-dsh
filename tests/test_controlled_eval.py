"""Invariant checks for the controlled v0.9 synthetic evaluation."""

from itertools import groupby
from pathlib import Path

import pytest

from forgecode_dsh import evaluation as ev
from forgecode_dsh.eval_metrics import _total
from forgecode_dsh.runtime import AgentRuntime, _write_scope
from forgecode_dsh.state_io import write_json
from forgecode_dsh.workflow import _first_step


def plan(**overrides):
    defaults = dict(
        case_ids=list(ev.CASES),
        models=["script-reference"],
        policies=["native", "adaptive"],
        repeats=2,
        seed=42,
        timeout=60,
        max_attempts=1,
        prices={},
    )
    return ev.build_plan(**{**defaults, **overrides})


@pytest.mark.parametrize("count", [1, 3, 4])
def test_balanced_adjacent_tasks_and_repeat(count):
    spec = plan(case_ids=list(ev.CASES)[:count], models=ev.SCRIPTS)
    blocks = {
        (r, c): [(t["model"], t["policy"]) for t in group]
        for (r, c), group in groupby(ev.schedule(spec), lambda row: (row["repeat"], row["case"]))
    }
    first = [c for r, c in blocks if r == 1]
    assert len(first) == count
    for c in first:
        assert blocks[1, c] == blocks[2, c][::-1]
    for a, b in zip(first[::2], first[1::2]):
        assert blocks[1, a] == blocks[1, b][::-1]


def test_legacy_order_and_resume_fail_closed():
    cfg = plan(repeats=1, policies=["native", "focused"])
    del cfg["schedule_version"]
    previous = list(ev.schedule(cfg))
    assert [r["case"] for r in previous[::2]] == [
        "queue-order",
        "tag-dedup",
        "timeout-units",
        "cache-ttl",
    ]
    assert [r["policy"] for r in previous] == ["focused", "native"] * 4
    with pytest.raises(ValueError):
        ev._validated(cfg)
    with pytest.raises(ValueError):
        list(ev.schedule({**cfg, "schedule_version": "future"}))
    with pytest.raises(ValueError):
        ev._validated({**plan(), "prompt_mode": "different"})


def test_first_step_numbers_only(tmp_path):
    fields = dict(
        before_assemble_ms=2,
        assemble_hook_ms=3,
        between_hooks_ms=1,
        pre_step_hook_ms=10,
        after_pre_step_ms=0,
        engine_ms=16,
    )
    target = tmp_path / "first-step.json"
    assert _first_step(tmp_path) is None
    write_json(target, {**fields, "secret": "never forward"})
    assert _first_step(tmp_path) == fields
    for update in (
        {"engine_ms": 0},
        {"between_hooks_ms": True},
        {"after_pre_step_ms": -1, "engine_ms": 15},
    ):
        write_json(target, {**fields, **update})
        assert _first_step(tmp_path) is None
    target.chmod(0o644)
    assert _first_step(tmp_path) is None


def test_optional_catalog_does_not_change_guard(tmp_path):
    import json

    def config(skip):
        _write_scope(tmp_path, ["a.py"], ["t.py"], "n.py", False, skip_skills=skip, probe=True)
        return json.loads((tmp_path / "scope.yml").read_text())

    assert config(True) == config(False) + [{"id": "tool-skill", "disabled": True}]
    with pytest.raises(ValueError):
        AgentRuntime(Path("."), tmp_path, timeout=10, skip_skills=True)
    with pytest.raises(ValueError):
        plan(skip_skills=1)


def test_unknown_total_is_not_zero():
    assert _total([{"n": 0}, {"n": 8}], "n") == 8
    assert _total([{"n": 0}, {}], "n") is None
    assert _total([], "n") is None


@pytest.mark.integration
def test_controlled_rerun_real_runtime(tmp_path):
    root = tmp_path / "eval"
    cfg = plan(case_ids=["timeout-units"], skip_skills=True)
    first = ev.evaluate(root, cfg, limit=1)
    assert not first["complete"]
    data = ev.evaluate(root)
    assert data["rows"][0] == first["rows"][0]
    assert data["complete"] and len(data["rows"]) == 4
    assert data["pairs"][0]["same_prompt"] == 2
    assert all(r["first_step"]["engine_ms"] > 0 and r["accepted"] for r in data["rows"])
    assert all(g["total_provider_tokens"] is None for g in data["groups"])
    assert len({r["prompt_sha256"] for r in data["rows"]}) == 1
