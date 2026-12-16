"""Pre-write diagnostics count proposals independently of repair verdicts."""

import json

import pytest

from forgecode_dsh import evaluation
from forgecode_dsh.cli import main
from forgecode_dsh.eval_metrics import aggregate, observation


def _row(folder, preflight, policy="self-check"):
    return observation(
        folder,
        {"status": "repair_failed", "accepted": False, "attempts": [], "preflight": preflight},
        {"policy": policy, "case": "timeout-units", "model": "script-reference", "repeat": 1},
        live=False,
        rates={},
        hidden_count=3,
    )


def _group(rows, policy="self-check"):
    plan = {
        "models": ["script-reference"],
        "policies": [policy],
        "cases": [{}],
        "repeats": len(rows),
        "planned": len(rows),
    }
    return aggregate(plan, rows)["groups"][0]


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {"checked": True, "blocked": 0},
        {"checked": 3, "blocked": -1},
        {"checked": 2, "blocked": 3},
        {"checked": 2**53, "blocked": 1},
        {"checked": 0},
    ],
)
def test_invalid_preflight_preserves_missing_totals(tmp_path, value):
    missing = _row(tmp_path, value)
    assert missing["preflight_checked"] is missing["preflight_blocked"] is None
    zero = _row(tmp_path, {"checked": 0, "blocked": 0})
    group = _group([missing, dict(zero, repeat=2)])
    assert group["preflight_observed"] == 1
    assert group["total_preflight_checked"] is group["total_preflight_blocked"] is None
    assert _group([zero])["total_preflight_checked"] == 0


def test_other_policies_retain_legacy_fields(tmp_path):
    row = _row(tmp_path, {"checked": 1, "blocked": 0}, "native")
    assert "preflight" not in json.dumps([row, _group([row], "native")])


def test_cli_counts_all_proposals_without_changing_verdict(tmp_path, monkeypatch, capsys):
    def run(folder, **kwargs):
        folder.mkdir()
        return {
            "status": "repair_failed",
            "accepted": False,
            "attempts": [{}, {}],
            "preflight": {"checked": 3, "blocked": 2, "source": "private payload"},
        }

    monkeypatch.setattr(evaluation, "execute", run)
    root = tmp_path / "run"
    args = ["eval", "run", "--out", str(root), "--case", "timeout-units", "--repeats", "2"]
    assert main([*args, "--model", "script-reference", "--policy", "self-check"]) == 0
    output = capsys.readouterr().out
    assert "preflight checked 6 / blocked 4" in output and "observed 2/2 trials" in output
    data = evaluation.read_results(root)
    assert data == json.loads((root / "evaluation.json").read_text())
    assert data["prompt_mode"] == "self-check-v1"
    assert data["groups"][0]["failure_counts"] == {"repair_failed": 2}
    assert data["groups"][0]["reference_conflicts"] == 0
    assert "private payload" not in (root / "index.html").read_text()
