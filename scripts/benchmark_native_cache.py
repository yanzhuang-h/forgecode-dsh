"""Measure retained dsh extraction blocks using an isolated, scripted ABBA trial.

Run .venv/bin/python -B scripts/benchmark_native_cache.py in an installed Linux
checkout with unprivileged user/network namespaces, util-linux and iproute2.
Only the temporary loopback endpoint is reachable. The JSON contains no paths.
"""

import json
import os
import socket
import stat
import subprocess
import sys
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch

_ORDER = ("legacy", "scoped", "scoped", "legacy")


def _usage(pkg: Path) -> dict:
    """Count allocated blocks including directories, and regular files only."""
    files = blocks = 0
    if pkg.exists():
        for path in chain((pkg,), pkg.rglob("*")):
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                files += 1
            elif not stat.S_ISDIR(info.st_mode):
                raise RuntimeError("Unexpected file type in the extracted package.")
            blocks += info.st_blocks
    return {"allocated_bytes": blocks * 512, "files": files}


def _trial(root: Path, group: str) -> dict:
    from forgecode_dsh import runtime
    from forgecode_dsh.eval_cases import CASES
    from forgecode_dsh.workflow import _first_step

    work, external, home = (root / part for part in ("work", "external", "home"))
    work.mkdir()
    external.mkdir()
    case = CASES["timeout-units"]
    case.create(work, external)
    legacy = home / ".cache"
    override = {"PKG_NATIVE_CACHE_PATH": str(legacy)}

    # Emulate the previous binary default only during the SDK launch. The
    # surrounding runtime, guard, approvals and scripted decisions stay fixed.
    class LegacyHarness(runtime.DeepSeekHarness):
        def __init__(self, **kwargs):
            with patch.dict(os.environ, override):
                super().__init__(**kwargs)

        def start_session(self, *args, **kwargs):
            with patch.dict(os.environ, override):
                return super().start_session(*args, **kwargs)

    harness = LegacyHarness if group == "legacy" else runtime.DeepSeekHarness
    with (
        patch.object(runtime, "DeepSeekHarness", harness),
        runtime.AgentRuntime(
            work,
            home,
            demo=True,
            eval_model="script-reference",
            block_handler=case.handler("script-reference"),
            timeout=60,
        ) as agent,
    ):
        result = agent.run(
            case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
        )
        approvals = [(a["tool"], a["outcome"]) for a in result["approvals"]]
        if (
            result["finish_reason"] != "completed"
            or approvals != [("edit", "allowed-once"), ("write", "allowed-once")]
            or (work / case.target).read_text() != case.source.replace(case.bug, case.fix)
            or (work / case.new_test).read_text() != case.regression
        ):
            raise RuntimeError("Unexpected tool or approval result.")
        (scoped,) = home.glob("fc-native-*")
        cache, other = (legacy, scoped) if group == "legacy" else (scoped, legacy)
        active = _usage(cache / "pkg")
        if not active["files"] or not active["allocated_bytes"] or (other / "pkg").exists():
            raise RuntimeError("The pinned runtime did not extract into the expected cache.")
        evidence = _first_step(home)

    # Measure after SDK shutdown, before removing this trial's temporary HOME.
    retained = _usage(cache / "pkg")
    if scoped.exists() or (other / "pkg").exists() or (group == "legacy" and retained != active):
        raise RuntimeError("Unexpected cache lifetime.")
    sessions = (home / "dsh/sessions").glob(f"*/{agent.session_id}/session.*jsonl*")
    if not any(p.is_file() and p.stat().st_size for p in sessions):
        raise RuntimeError("Missing persisted dsh session.")
    if not evidence or evidence != _first_step(home):
        raise RuntimeError("Missing first-step evidence.")
    return {
        "group": group,
        "active": active,
        "retained": retained,
        "approved_tools": [name for name, _ in approvals],
        "session_retained": True,
        "first_step_retained": True,
    }


def _worker():
    if socket.if_nameindex() != [(1, "lo")] or Path("/proc/net/route").read_text().splitlines()[1:]:
        raise SystemExit("Expected a loopback-only network namespace.")
    rows = []
    for group in _ORDER:
        with TemporaryDirectory(prefix="trial-") as tmp:
            rows.append(_trial(Path(tmp), group))
    summary = {}
    for group in dict.fromkeys(_ORDER):
        samples = [r for r in rows if r["group"] == group]
        summary[group] = {
            stage: {key: median(r[stage][key] for r in samples) for key in samples[0][stage]}
            for stage in ("active", "retained")
        }
    print(
        json.dumps(
            {
                "case": "timeout-units",
                "model": "script-reference",
                "runtime": version("deepseek-harness-runtime-bin"),
                "measurement": "pkg subtree st_blocks * 512 including directories",
                "rows": rows,
                "medians": summary,
            },
            indent=2,
        )
    )


def main():
    if sys.platform != "linux":
        raise SystemExit("Linux namespaces are required.")
    if sys.argv[1:] == ["--worker"]:
        _worker()
        return
    if len(sys.argv) != 1 or os.geteuid() == 0:
        raise SystemExit(__doc__)
    with TemporaryDirectory(prefix="fc-cache-") as tmp:
        # Activate loopback only after unshare succeeds. No API credentials,
        # provider configuration or parent package-cache override is inherited.
        subprocess.run(
            [
                "unshare",
                "-Urn",
                "--",
                "sh",
                "-ec",
                'ip link set lo up; exec "$@"',
                "worker",
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).resolve()),
                "--worker",
            ],
            env={
                "HOME": tmp,
                "TMPDIR": tmp,
                "LANG": "C.UTF-8",
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            },
            check=True,
        )


if __name__ == "__main__":
    main()
