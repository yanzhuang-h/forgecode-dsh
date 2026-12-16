"""Offline setup, dependency failures and private session discovery."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from forgecode_dsh import __version__, doctor, sessions
from forgecode_dsh.cli import main


def test_first_run_and_release_version(capsys):
    assert main([]) == 0
    help_text = capsys.readouterr().out
    assert "forgecode-dsh doctor" in help_text and "demo --retry" in help_text
    with pytest.raises(SystemExit) as stopped:
        main(["--version"])
    assert stopped.value.code == 0
    assert capsys.readouterr().out.strip() == f"forgecode-dsh {__version__}"


def test_doctor_private_offline_output(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "do-not-show-sentinel")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("unexpected child"))
    assert main(["doctor", "--json"]) == 0
    text = capsys.readouterr().out
    assert "do-not-show-sentinel" not in text and str(tmp_path) not in text
    data = json.loads(text)
    assert data["ok"] and data["version"] == __version__
    assert all(row["ok"] for row in data["checks"])
    assert {"git", "deepseek-harness-runtime-bin", "state", "temporary", "assets"} <= {
        row["name"] for row in data["checks"]
    }
    assert not list(tmp_path.iterdir())


def test_doctor_reports_all_failures(monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", "relative/path")
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    monkeypatch.setattr(doctor, "version", lambda _: "0.1.0")
    assert main(["doctor", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)["checks"]
    assert {r["name"] for r in checks if not r["ok"]} == {
        "git",
        "state",
        "pytest",
        "deepseek-harness-sdk",
        "deepseek-harness-runtime-bin",
    }


def test_broken_sdk_can_still_be_diagnosed(tmp_path):
    # No site-packages, no SDK. Loading the CLI should not require either.
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-m", "forgecode_dsh", "doctor", "--json"],
        cwd=tmp_path,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "PYTHONPATH": str(root / "src")},
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1, result.stderr
    checks = json.loads(result.stdout)["checks"]
    assert "deepseek-harness-sdk" in {c["name"] for c in checks if not c["ok"]}


def test_sessions_lists_metadata_only(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert main(["sessions", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"sessions": [], "skipped": 0}
    base = sessions.storage()
    assert not base.exists()
    for number in range(1, 5):
        root = base / f"{number:012x}"
        root.mkdir(parents=True, mode=0o700)
        if number == 4:
            continue
        record = root / "session.json"
        record.write_text('{"last":"private text"}')
        os.utime(record, (number, number))
    (base / "000000000003").chmod(0o755)
    (base / "000000000005").symlink_to(base / "000000000001")
    other = base / "000000000006"
    other.mkdir(mode=0o700)
    (other / "session.json").symlink_to(base / "000000000001/session.json")
    (base / "unrelated").mkdir()
    monkeypatch.setattr(Path, "open", lambda *_a, **_k: pytest.fail("opened chat content"))
    assert main(["sessions", "--json"]) == 0
    text = capsys.readouterr().out
    assert "private text" not in text
    data = json.loads(text)
    assert data["sessions"] == [
        {"id": "000000000002", "saved_utc": "1970-01-01T00:00:02+00:00"},
        {"id": "000000000001", "saved_utc": "1970-01-01T00:00:01+00:00"},
    ]
    assert data["skipped"] == 4
    assert main(["sessions"]) == 0
    assert "chat --resume ID" in capsys.readouterr().out


def test_sessions_rejects_unsafe_storage(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    (tmp_path / "forgecode-dsh").symlink_to(tmp_path)
    assert main(["sessions"]) == 2
    assert "owner" in capsys.readouterr().err
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    assert main(["sessions"]) == 2
    assert "absolute" in capsys.readouterr().err
