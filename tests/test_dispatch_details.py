"""Isolate optional first-step gauges from dsh execution and persistent state."""

import json
from pathlib import Path

import pytest

from forgecode_dsh import runtime
from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.state_io import write_json
from forgecode_dsh.workflow import _first_step


def test_nested_timings_overlap_and_ignore_invalid_optional_fields(tmp_path):
    record = dict(
        before_assemble_ms=2,
        assemble_hook_ms=0,
        between_hooks_ms=1,
        pre_step_hook_ms=80,
        after_pre_step_ms=1,
        engine_ms=84,
    )
    observed = dict(session_flush_ms=70, native_load_ms=65, node_report_ms=3, loop_active_ms=78)
    for details in (
        None,
        "invalid",
        {},
        {
            **observed,
            "skill_snapshot_ms": True,
            "loop_idle_ms": 81,
            "report": {"environmentVariables": {"private": "never forward"}},
            "url": "private",
            "filename": "local.py",
        },
    ):
        write_json(tmp_path / "first-step.json", dict(record, details=details))
        assert _first_step(tmp_path) == (
            dict(record, details=observed) if isinstance(details, dict) and details else record
        )


def _run(tmp_path, skip_skills=False):
    case = CASES["cache-ttl"]
    work, home, external = (tmp_path / name for name in ("work", "home", "external"))
    work.mkdir()
    external.mkdir()
    case.create(work, external)
    with runtime.AgentRuntime(
        work,
        home,
        timeout=45,
        demo=True,
        eval_model="script-reference",
        block_handler=case.handler("script-reference"),
        skip_skills=skip_skills,
    ) as agent:
        result = agent.run(
            case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
        )
    assert result["finish_reason"] == "completed"
    assert [r["outcome"] for r in result["approvals"]] == ["allowed-once"] * 2
    assert (work / case.target).read_text() == case.source.replace(case.bug, case.fix)
    assert (work / case.new_test).read_text() == case.regression
    return home


@pytest.mark.integration
@pytest.mark.parametrize("skip", [False, True])
def test_first_call_gauges_in_real_dsh(tmp_path, skip):
    home = _run(tmp_path, skip)
    data = _first_step(home)
    assert data == json.loads((home / "first-step.json").read_text())
    details = data["details"]
    assert {"session_flush_ms", "loop_active_ms", "loop_idle_ms"} <= details.keys()
    if runtime.sys.platform == "linux":
        assert "node_report_ms" in details
    assert ("skill_snapshot_ms" in details) == (not skip)
    assert all(type(n) is int and 0 <= n <= data["pre_step_hook_ms"] for n in details.values())


@pytest.mark.integration
def test_existing_output_does_not_change_approvals(tmp_path, monkeypatch):
    original = runtime._write_scope

    def prefill(home, *args, **kwargs):
        original(home, *args, **kwargs)
        write_json(home / "first-step.json", {"untouched": True})

    monkeypatch.setattr(runtime, "_write_scope", prefill)
    home = _run(tmp_path)
    assert _first_step(home) is None
    assert json.loads((home / "first-step.json").read_text()) == {"untouched": True}


@pytest.mark.integration
@pytest.mark.skipif(runtime.sys.platform != "linux", reason="Linux libc detection")
def test_diagnostic_scope_restored_in_real_sdk(tmp_path, monkeypatch):
    """Exercise next, error and re-entry on the packaged Node, without collecting reports."""
    original = runtime._write_scope
    guard = Path(runtime.__file__).with_name("guard.mjs").resolve().as_uri()
    test = """
import { strict as assert } from 'node:assert'
import { apply as register } from '__MODULE__'

export const name = 'probe-restore'
export async function apply() {
  const previous = process.report.excludeNetwork
  try {
    for (const preset of [false, true]) {
      for (const error of ['sync', 'async', 'ok']) {
        process.report.excludeNetwork = preset
        let hook, calls = 0
        const on = (key, handler) => { if (key === 'agent/pre-step') hook = handler }
        register({ on, tools: { guard() {} } }, { sources: [], tests: [], toolBudget: 0 })
        const first = hook({}, () => {
          calls += 1
          assert.equal(process.report.excludeNetwork, true)
          if (error === 'sync') throw new Error('test-error')
          if (error === 'async') return Promise.reject(new Error('test-error'))
          return Promise.resolve('ok')
        })
        if (error === 'ok') assert.equal(await first, 'ok')
        else await assert.rejects(first, /test-error/)
        assert.equal(process.report.excludeNetwork, preset)
        await hook({}, () => {
          calls += 1
          assert.equal(process.report.excludeNetwork, preset)
        })
        assert.equal(calls, 2)
      }
    }
  } finally { process.report.excludeNetwork = previous }
}
""".replace("__MODULE__", guard)

    def add_check(home, *args, **kwargs):
        original(home, *args, **kwargs)
        module = home / "check.mjs"
        module.write_text(test)
        path = home / "scope.yml"
        config = json.loads(path.read_text())
        config[0]["insert"].append({"id": "probe-restore", "name": module.as_uri()})
        path.write_text(json.dumps(config))

    monkeypatch.setattr(runtime, "_write_scope", add_check)
    home = _run(tmp_path)
    assert _first_step(home)["details"]["node_report_ms"] >= 0
