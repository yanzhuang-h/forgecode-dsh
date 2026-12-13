"""Check that an assertion copied into pytest's short summary counts as evidence."""

import json

from forgecode_dsh.replay import run_replay


def test_real_pytest_replay():
    result = run_replay()
    assert json.loads(json.dumps(result)) == result
    assert result["positions"] == [0, 25_000, 49_200, 50_000]
    assert result["head_tail"]["hits"] == 2
    assert result["pytest"]["hits"] == 4
    assert result["head_tail"]["total"] == result["pytest"]["total"] == 4
    assert len(result["cases"]) == 8
    for row in result["cases"]:
        assert row["live_lines"] + row["captured_lines"] == 50_000
        assert row["estimated_tokens"] <= result["budget"]
        middle = row["live_lines"] in (25_000, 49_200)
        lost_frame = row["strategy"] == "head_tail" and middle
        assert row["missing"] == (["frame"] if lost_frame else [])
