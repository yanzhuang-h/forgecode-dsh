"""Exercise the installed command outside the checkout, also in the Linux CI matrix."""

import importlib.util
import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from forgecode_dsh import __version__


@pytest.mark.integration
def test_installed_cli(tmp_path):
    cli = Path(sysconfig.get_path("scripts")) / "forgecode-dsh"
    env = {
        "PATH": os.pathsep.join((str(cli.parent), os.defpath)),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INDEX": "1",
        "LANG": "C.UTF-8",
    }

    def run(*args):
        return subprocess.run(
            args,
            cwd=tmp_path,
            env=env,
            check=True,
            text=True,
            timeout=90,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        ).stdout

    if importlib.util.find_spec("pip"):
        run(sys.executable, "-m", "pip", "check")
    assert run(cli, "--version").strip() == f"forgecode-dsh {__version__}"
    assert json.loads(run(cli, "doctor", "--json"))["ok"]
    assert not json.loads(run(cli, "sessions", "--json"))["sessions"]
    data = json.loads(run(cli, "demo", "--retry", "--out", "demo", "--json"))
    assert [t["status"] for t in data["attempts"]] == ["repair_failed", "accepted"]
    run(cli, "trace", "demo", "--html", "demo/trace.html")
    assert (tmp_path / "demo/trace.html").stat().st_size > 0
    run("git", "apply", "--check", "--directory=demo/original", "demo/changes.patch")
    assert not list(tmp_path.rglob("fc-native-*"))
