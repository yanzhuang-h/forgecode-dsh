"""Matched comparisons, charging boundaries, failure retention and restart behavior."""

import json
import sys
from unittest.mock import Mock

import pytest

from forgecode_dsh import evaluation as ev
from forgecode_dsh.cli import main
from forgecode_dsh.eval_metrics import _patch, aggregate, observation
from forgecode_dsh.state_io import lock, read_json, write_json


def plan(**options):
    base = dict(
        case_ids=list(ev.CASES),
        models=ev.SCRIPTS,
        policies=list(ev.DEFAULT_POLICIES),
        seed=7,
        timeout=40,
        repeats=1,
        max_attempts=1,
        prices={},
    )
    return ev.build_plan(**{**base, **options})


def fake(folder, cell, config):
    folder.mkdir()
    return observation(
        folder,
        {"accepted": False, "attempts": [], "status": "runtime_timeout", "elapsed_ms": 42},
        cell,
        live=False,
        rates={},
        hidden_count=3,
    )


def test_matrix_balance_order_and_manifest():
    spec = plan(repeats=3)
    assert spec["planned"] == 48
    rows = list(ev.schedule(spec))
    assert rows == list(ev.schedule(plan(repeats=3)))
    assert rows != list(ev.schedule(plan(seed=1, repeats=3)))
    assert len({tuple(r.values()) for r in rows}) == len(rows) == 48
    assert len({case["fingerprint"] for case in spec["cases"]}) == 4
    for i in range(0, len(rows), 4):
        assert len({(r["repeat"], r["case"]) for r in rows[i : i + 4]}) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"models": ["deepseek-flash", "script-partial"]},
        {"models": ["arbitrary"]},
        {"case_ids": ["../outside"]},
        {"case_ids": ["cache-ttl"] * 2},
        {"policies": ["native"] * 2},
        {"repeats": 0},
        {"seed": -1},
        {"seed": True},
        {"timeout": 3601},
        {"max_attempts": 4},
        {"prices": {"script-reference": {"input_rate": 1, "output_rate": 2}}},
        {"models": ["deepseek-flash"], "prices": {"deepseek-flash": {"input_rate": 1}}},
        {
            "models": ["deepseek-flash"],
            "prices": {"deepseek-flash": {"input_rate": -1, "output_rate": 2}},
        },
    ],
)
def test_reject_unmatched_or_invalid_configuration(overrides):
    with pytest.raises(ValueError):
        plan(**overrides)


def test_list_has_no_reference_solution(capsys):
    assert main(["eval", "list", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert len(listing["cases"]) == 4 and listing["suite"] == "python-repair-v1"
    assert all(
        set(case) == {"id", "title", "task", "fingerprint", "hidden_count"}
        for case in listing["cases"]
    )


def test_live_and_local_never_cross_implicitly(tmp_path, monkeypatch):
    root = tmp_path / "out"
    run = Mock(side_effect=AssertionError("No dispatch allowed"))
    monkeypatch.setattr(ev, "execute", run)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-test-only")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    cmd = ["eval", "run", "--out", str(root)]
    live = cmd + ["--model", "deepseek-flash"]
    for args in (
        live,
        live + ["--trust-tests"],
        live + ["--send-to-deepseek"],
        cmd + ["--send-to-deepseek"],
    ):
        assert main(args) == 2
    assert not root.exists()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(live + ["--trust-tests", "--send-to-deepseek"]) == 2
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    assert main(live + ["--trust-tests", "--send-to-deepseek"]) == 2
    run.assert_not_called()


def test_checkpoint_resume_no_duplicates_handles_orphan_and_version_drift(tmp_path, monkeypatch):
    root = tmp_path / "out"
    monkeypatch.setattr(ev, "_trial", fake)
    cfg = plan(case_ids=["tag-dedup"])
    first = ev.evaluate(root, cfg, limit=1)
    assert not first["complete"] and len(first["rows"]) == 1
    with pytest.raises(FileExistsError):
        ev.evaluate(root, cfg)
    with lock(root, owner=True), pytest.raises(ValueError, match="active"):
        ev.evaluate(root)
    with monkeypatch.context() as m:
        m.setattr(ev, "_environment", lambda: {"sdk": "changed"})
        with pytest.raises(ValueError, match="changed"):
            ev.evaluate(root)
        assert ev.read_results(root) == first
    orphan = root / "runs/0002"
    orphan.mkdir()
    (orphan / "private.txt").write_text("interrupted")
    done = ev.evaluate(root)
    assert done["complete"] and len(done["rows"]) == 4
    assert ev.evaluate(root) == done
    assert (orphan / "private.txt").read_text() == "interrupted" and (root / "runs/0005").is_dir()
    assert all(g["failure_counts"] == {"runtime_timeout": 1} for g in done["groups"])
    assert all(g["p50_tool_calls"] is None for g in done["groups"])
    assert "interrupted" not in json.dumps(done)
    raw = read_json(root / "checkpoint.json")
    raw["rows"][0]["accepted"] = True
    write_json(root / "checkpoint.json", raw)
    with pytest.raises(ValueError, match="Checkpoint"):
        ev.evaluate(root)


def test_interruption_does_not_commit_an_unfinished_cell(tmp_path, monkeypatch):
    root = tmp_path / "out"
    cfg = plan(case_ids=["queue-order"], models=["script-reference"])

    def run(folder, cell, config):
        if folder.name == "0002":
            folder.mkdir()
            raise KeyboardInterrupt()
        return fake(folder, cell, config)

    monkeypatch.setattr(ev, "_trial", run)
    with pytest.raises(KeyboardInterrupt):
        ev.evaluate(root, cfg)
    assert len(ev.read_results(root)["rows"]) == 1
    assert ev.evaluate(root)["complete"]
    assert (root / "runs/0003").exists()


def test_explicit_consent_again_on_live_resume(tmp_path, monkeypatch):
    root = tmp_path / "out"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "should-not-persist")
    monkeypatch.setattr(ev, "_trial", fake)
    cfg = plan(case_ids=["queue-order"], models=["deepseek-flash"])
    ev.evaluate(root, cfg, send=True, trust=True, limit=1)
    with pytest.raises(ValueError, match="--send-to-deepseek"):
        ev.evaluate(root)
    assert "should-not-persist" not in "".join(p.read_text() for p in root.iterdir() if p.is_file())
    assert ev.evaluate(root, send=True, trust=True)["complete"]


def test_aggregates_do_not_pair_different_repetitions_or_missing_values(tmp_path):
    cfg = plan(case_ids=["timeout-units"], repeats=2, models=["script-reference"])
    rows = []
    for i, cell in enumerate(ev.schedule(cfg)):
        if cell["repeat"] == 2 and cell["policy"] == "bounded":
            continue
        row = fake(tmp_path / str(i), cell, cfg)
        row.update(
            tool_calls=3 if cell["policy"] == "native" else 5,
            cost="0.002" if cell["repeat"] == 1 else None,
        )
        rows.append(row)
    result = aggregate(cfg, rows)
    (pair,) = result["pairs"]
    assert pair["matched"] == pair["both_failed"] == 1
    assert pair["right_minus_left"]["tool_calls"] == {"pairs": 1, "median_delta": 2}
    assert pair["right_minus_left"]["patch_lines"] == {"pairs": 0, "median_delta": None}
    assert result["groups"][0]["total_cost"] is None
    assert result["groups"][1]["total_cost"] == "0.002"


def test_patch_lines_count_hunks_only(tmp_path):
    p = tmp_path / "changes.patch"
    p.write_bytes(
        b"diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n---i\n+++i\n"
    )
    assert _patch(p)[0] == 2


def test_no_claim_without_independent_checks_or_patch(tmp_path):
    result = observation(
        tmp_path,
        {"status": "accepted", "accepted": True, "attempts": []},
        {},
        live=False,
        rates={},
        hidden_count=3,
    )
    assert not result["accepted"] and result["status"] == "invalid_evidence"
    assert result["regression_pass"] is None and result["hidden_pass"] is None


def test_failure_denominator_and_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "execute", Mock(side_effect=RuntimeError("private diagnostic")))
    result = ev.evaluate(tmp_path / "out", plan(case_ids=["cache-ttl"], policies=["bounded"]))
    assert result["complete"] and len(result["rows"]) == 2
    assert all(g["finished"] == 1 and g["accepted"] == 0 for g in result["groups"])
    assert "private diagnostic" not in json.dumps(result)
    assert "private diagnostic" not in (tmp_path / "out/index.html").read_text()


@pytest.mark.integration
def test_real_cli_paired_acceptance_and_recovery(tmp_path, capsys):
    root = tmp_path / "scored"
    assert (
        main(
            [
                "eval",
                "run",
                "--case",
                "tag-dedup",
                "--policy",
                "native",
                "--out",
                str(root),
                "--limit",
                "1",
                "--json",
            ]
        )
        == 0
    )
    partial = json.loads(capsys.readouterr().out)
    assert partial["planned"] == 2 and not partial["complete"]
    assert main(["eval", "resume", str(root), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["complete"] and result["rows"][0] == partial["rows"][0]
    assert main(["eval", "report", str(root), "--json"]) == 0
    assert result == json.loads(capsys.readouterr().out)
    by_model = {r["model"]: r for r in result["rows"]}
    assert by_model["script-reference"]["accepted"]
    assert by_model["script-partial"]["status"] == "acceptance_failed"
    assert by_model["script-partial"]["hidden_pass"] is False
    assert result["pairs"][0]["left_wins"] == 1
    assert result["groups"][1]["public_only"] == 1
    for row in result["rows"]:
        assert row["public_pass"] and row["regression_pass"] and row["reproduced"]
        assert row["provider_tokens"] is None and row["cost"] is None
        assert row["tool_calls"] == 3
        assert (root / row["trace"]).exists()
        assert (root / row["trace"]).with_name("changes.patch").exists() == row["accepted"]
    assert "__EVAL_PAYLOAD__" not in (root / "index.html").read_text()
