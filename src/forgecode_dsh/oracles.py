"""Post-session diagnostics for already reviewed synthetic regressions.

The runner executes the approved test again with the user's local permissions.
The reference module, test output and hidden suite never enter the agent's workspace.
A conflict is evidence for human review, not an automatic change of verdict.
"""

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from xml.etree import ElementTree as ET

from .checks import run_tests
from .eval_cases import ALL_CASES, Case
from .project import snapshot


def _evidence(xml: Path, result: dict, test: str, source: bytes):
    """Match the JUnit identity and the failing assert line, not just a test name."""
    if (
        result["exit_code"] not in (0, 1)
        or result["skipped"]
        or result["errors"]
        or xml.is_symlink()
        or not xml.is_file()
        or xml.stat().st_size > 8 * 1024 * 1024
    ):
        raise ValueError("Incomplete test run.")
    module = test.removesuffix(".py").replace("/", ".")
    location = re.compile(rf"^{re.escape(test)}:(\d+): AssertionError\s*\Z", re.MULTILINE)
    lines = source.decode("utf-8").splitlines()
    ids, assertions, collected = set(), set(), set()
    failed = 0
    for item in ET.parse(xml).iter("testcase"):
        group = item.attrib["classname"]
        key = group + "::" + item.attrib["name"]
        if key in collected or item.find("error") is not None or item.find("skipped") is not None:
            raise ValueError("Ambiguous or incomplete test results.")
        collected.add(key)
        failure = item.find("failure")
        failed += failure is not None
        if group != module and not group.startswith(module + "."):
            continue
        ids.add(key)
        if failure is None:
            continue
        match = location.search(failure.text or "")
        if match:
            line = int(match[1])
            # Two statements on one line do not identify which assertion failed.
            if 1 <= line <= len(lines):
                code = lines[line - 1].lstrip()
                if re.match(r"assert\b", code) and ";" not in code:
                    assertions.add((key, line))
    if (
        not ids
        or sorted(collected) != result["ids"]
        or failed != result["failed"]
        or len(collected) - failed != result["passed"]
        or result["exit_code"] != int(bool(failed))
    ):
        raise ValueError("Test identities or outcomes changed.")
    return ids, assertions


def analyze_regression(
    *,
    case: Case,
    base: Path,
    work: Path,
    new_test: str,
    after: dict,
    out: Path,
    approved_bytes: bytes,
) -> dict:
    """Recheck a failing added test on a known-good fixture after the final turn.

    Supply bytes from the approved candidate snapshot that the host tested.
    The stored after.xml must describe that same attempt. No evidence from this
    comparison is eligible for retries, hidden acceptance or patch delivery.
    """
    started = monotonic()

    def report(status="inconclusive", tested=None, failed=None, conflicts=None):
        return {
            "status": status,
            "tested": tested,
            "failed": failed,
            "conflicts": conflicts,
            "elapsed_ms": round((monotonic() - started) * 1000),
        }

    if (
        not isinstance(case, Case)
        or case is not ALL_CASES.get(case.id)
        or new_test != case.new_test
        or not isinstance(approved_bytes, bytes)
        or not approved_bytes
        or not isinstance(after, dict)
        or after.get("exit_code") != 1
        or not after.get("failed")
    ):
        return report()
    try:
        baseline = snapshot(base)
        candidate = snapshot(work)
        public = "tests/test_public.py"
        if (
            baseline != {case.target: case.source.encode(), public: case.public.encode()}
            or candidate.keys() != baseline.keys() | {new_test}
            or candidate[public] != baseline[public]
            or candidate[new_test] != approved_bytes
            or case.source.count(case.bug) != 1
        ):
            return report()
        expected, observed = _evidence(out / "after.xml", after, new_test, approved_bytes)
        if not observed:
            return report()

        with TemporaryDirectory(prefix="forgecode-oracle-") as tmp:
            project, artifacts = Path(tmp) / "project", Path(tmp) / "artifacts"
            (project / "tests").mkdir(parents=True)
            (project / case.target).write_text(case.source.replace(case.bug, case.fix), "utf-8")
            (project / new_test).write_bytes(approved_bytes)
            probe = run_tests(project, artifacts, "reference", selection=new_test)
            current, failures = _evidence(
                artifacts / "reference.xml", probe, new_test, approved_bytes
            )
        if current != expected or len(current) != len(probe["ids"]):
            return report()
        conflicts = len(observed & failures)
        if not probe["failed"]:
            return report("passed_reference", len(current), 0, 0)
        if conflicts:
            return report("reference_conflict", len(current), probe["failed"], conflicts)
    except (OSError, ValueError, TypeError, KeyError, ET.ParseError, subprocess.SubprocessError):
        # A secondary measurement cannot erase an observed failure or expose a traceback.
        pass
    return report()
