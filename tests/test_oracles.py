"""Approved synthetic test diagnostics. All probes use a local temporary checkout."""

import json
from pathlib import Path
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

from forgecode_dsh import oracles
from forgecode_dsh.checks import run_tests
from forgecode_dsh.eval_cases import CASES
from forgecode_dsh.project import snapshot


def inputs(root, case_id, test, implementation=None):
    case = CASES[case_id]
    base, work, out = root / "base", root / "work", root / "out"
    for folder in [base, work]:
        (folder / "tests").mkdir(parents=True)
        (folder / case.target).write_text(case.source)
        (folder / "tests/test_public.py").write_text(case.public)
    if implementation is not None:
        (work / case.target).write_text(case.source.replace(case.bug, implementation))
    source = f"from {Path(case.target).stem} import {case.function}\n\n{test}\n".encode()
    (work / case.new_test).write_bytes(source)
    return dict(
        case=case,
        base=base,
        work=work,
        new_test=case.new_test,
        approved_bytes=source,
        out=out,
        after=run_tests(work, out, "after"),
    )


# Reconstruct failed model assertions without loading historical checkouts.
@pytest.mark.parametrize(
    ("case_id", "observed", "corrected", "broken"),
    [
        (
            "timeout-units",
            "assert timeout_seconds(2**63 - 1000) == (2**63 - 1000) // 1000",
            "assert timeout_seconds(2**63 - 1000) == 9_223_372_036_854_775",
            CASES["timeout-units"].bug,
        ),
        # v0.9.1rc1/rc2. The final whole second and the preceding millisecond
        # both round up to the same second. Floating-point division misses both.
        (
            "timeout-units",
            "assert timeout_seconds((2**63 - 1) - 808) == 9_223_372_036_854_776",
            "assert timeout_seconds((2**63 - 1) - 808) == (2**63 - 1) // 1000",
            CASES["timeout-units"].partial,
        ),
        (
            "timeout-units",
            "assert timeout_seconds((2**63 - 1) - 807) == 9_223_372_036_854_776",
            "assert timeout_seconds((2**63 - 1) - 807) == (2**63 - 1) // 1000",
            CASES["timeout-units"].partial,
        ),
        (
            "cache-ttl",
            "assert not is_fresh(50, 51, 10)",
            "assert is_fresh(50, 51, 10)",
            "    return False",
        ),
    ],
)
def test_same_assertion_on_correct_implementation(tmp_path, case_id, observed, corrected, broken):
    body = "def test_boundary():\n    "
    data = inputs(tmp_path / "bad", case_id, body + observed, CASES[case_id].fix)
    assert data["after"]["failed"] == 1
    before = snapshot(data["base"]), snapshot(data["work"])
    artifacts = {f.name: f.read_bytes() for f in data["out"].iterdir()}
    verdict = oracles.analyze_regression(**data)
    assert verdict["status"] == "reference_conflict"
    assert verdict["conflicts"] == verdict["failed"] == verdict["tested"] == 1
    assert verdict["elapsed_ms"] >= 0
    assert observed not in json.dumps(verdict) and case_id not in json.dumps(verdict)
    assert before == (snapshot(data["base"]), snapshot(data["work"]))
    assert artifacts == {f.name: f.read_bytes() for f in data["out"].iterdir()}

    # A corrected assertion now fails on a defective implementation only.
    fixed = inputs(tmp_path / "corrected", case_id, body + corrected, broken)
    verdict = oracles.analyze_regression(**fixed)
    assert verdict["status"] == "passed_reference"
    assert verdict["tested"] == 1
    assert verdict["failed"] == verdict["conflicts"] == 0


def test_other_bad_assertion_in_same_case_is_not_a_match(tmp_path):
    # The old code fails the first assertion and the reference the second.
    data = inputs(
        tmp_path,
        "cache-ttl",
        """def test_pair():
    assert not is_fresh(50, 60, 10)
    assert not is_fresh(50, 51, 10)
""",
    )
    assert oracles.analyze_regression(**data)["status"] == "inconclusive"


@pytest.mark.parametrize(
    "branch",
    [
        "    if not is_fresh(50, 60, 10): raise RuntimeError('not an assertion')",
        "    if not is_fresh(50, 60, 10): pytest.skip()",
        "    if not is_fresh(50, 60, 10): return\n    assert False; assert False",
    ],
)
def test_ambiguous_failure_signal(tmp_path, branch):
    body = "import pytest\n\ndef test_check():\n" + branch + "\n    assert False"
    data = inputs(tmp_path, "cache-ttl", body)
    assert oracles.analyze_regression(**data)["status"] == "inconclusive"


def test_changed_collection_on_reference(tmp_path):
    data = inputs(
        tmp_path,
        "cache-ttl",
        """import pytest

@pytest.mark.parametrize('value', [is_fresh(50,60,10)])
def test_one(value):
    assert False
""",
    )
    assert oracles.analyze_regression(**data)["status"] == "inconclusive"


def test_replay_contains_no_user_sources_or_other_suites(tmp_path, monkeypatch):
    data = inputs(
        tmp_path,
        "cache-ttl",
        """class TestOrder:
    def test_invalid(self):
        assert not is_fresh(50, 51, 10)
""",
    )
    case = data["case"]

    def inspect(project, artifacts, stage, *, selection):
        assert selection == case.new_test
        assert snapshot(project) == {
            case.target: case.source.replace(case.bug, case.fix).encode(),
            case.new_test: data["approved_bytes"],
        }
        return run_tests(project, artifacts, stage, selection=selection)

    monkeypatch.setattr(oracles, "run_tests", inspect)
    verdict = oracles.analyze_regression(**data)
    assert verdict["status"] == "reference_conflict" and verdict["tested"] == 1


def test_guard_rejects_unreviewed_or_stale_inputs_before_execution(tmp_path, monkeypatch):
    data = inputs(tmp_path, "cache-ttl", "def test_bad():\n    assert False")
    runner = Mock(side_effect=AssertionError("must not execute"))
    monkeypatch.setattr(oracles, "run_tests", runner)

    def reject(**change):
        assert oracles.analyze_regression(**{**data, **change})["status"] == "inconclusive"

    reject(approved_bytes=None)
    reject(approved_bytes=b"other")
    reject(new_test="../other.py")
    reject(after={})
    for change in [dict(errors=1), dict(skipped=1), dict(ids=[]), dict(exit_code=124)]:
        reject(after={**data["after"], **change})
    test = data["work"] / data["new_test"]
    test.unlink()
    test.symlink_to(data["base"] / data["case"].target)
    reject()
    test.unlink()
    test.write_bytes(data["approved_bytes"])
    xml = data["out"] / "after.xml"
    tree = ET.parse(xml)
    case = next(tree.iter("testcase"))
    case.set("name", "different")
    tree.write(xml)
    reject()
    xml.write_text("not xml")
    reject()
    xml.unlink()
    reject()
    runner.assert_not_called()


def test_public_failure_alone_never_triggers_reference_replay(tmp_path, monkeypatch):
    data = inputs(tmp_path, "cache-ttl", "def test_good():\n    assert is_fresh(50,51,10)")
    runner = Mock()
    monkeypatch.setattr(oracles, "run_tests", runner)
    assert data["after"]["failed"] == 1
    assert oracles.analyze_regression(**data)["status"] == "inconclusive"
    runner.assert_not_called()


def test_reference_runner_error_never_exposes_content(tmp_path, monkeypatch):
    data = inputs(tmp_path, "cache-ttl", "def test_bad():\n    assert False")
    marker = "sensitive error detail"
    runner = Mock(side_effect=OSError(marker))
    monkeypatch.setattr(oracles, "run_tests", runner)
    verdict = oracles.analyze_regression(**data)
    runner.assert_called_once()
    assert verdict["status"] == "inconclusive" and marker not in json.dumps(verdict)
