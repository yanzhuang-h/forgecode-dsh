"""Run pytest for a trusted local project. A temporary copy is not a sandbox."""

import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

from .preview import head_tail, preview


def _pytest(work: Path, suite: Path, xml: Path, log: Path, timeout: float, src_layout: bool) -> int:
    env = {
        "HOME": str(work.parent),
        "TMPDIR": str(work.parent),
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "PYTHONNOUSERSITE": "1",
        "PYTHONUTF8": "1",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    # Pytest otherwise walks up through TMPDIR and can inherit unrelated configuration.
    # Resolve the sole supported import path relative to this host-owned config.
    config = work.parent / "pytest.ini"
    config.write_text("[pytest]\n" + ("pythonpath = work/src\n" if src_layout else ""), "utf-8")
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-q",
        "-p",
        "no:cacheprovider",
        "-c",
        str(config),
        f"--rootdir={work}",
        f"--confcutdir={work.parent}",
        f"--junitxml={xml}",
        str(suite),
    ]
    with (
        log.open("wb") as output,
        subprocess.Popen(
            cmd,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        ) as proc,
    ):
        try:
            return proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
            if isinstance(exc, KeyboardInterrupt):
                raise
            output.write(f"\npytest timed out after {timeout}s\n".encode())
            return 124


def run_tests(
    project: Path,
    artifacts: Path,
    stage: str,
    *,
    external: Path | None = None,
    selection: str | None = None,
    src_layout: bool = False,
    timeout: float = 30,
    budget: int = 1500,
    strategy: str = "pytest",
) -> dict:
    """Report JUnit outcomes. A green run requires at least one test and no skips."""
    render = {"pytest": preview, "head_tail": head_tail}.get(strategy)
    if not render or not stage or Path(stage).name != stage or timeout <= 0:
        raise ValueError("Invalid preview strategy, stage or timeout.")
    if artifacts.resolve().is_relative_to(project.resolve()):
        raise ValueError("Test artifacts must live outside the project.")
    artifacts.mkdir(parents=True, exist_ok=True)
    log, xml = artifacts / f"{stage}.log", artifacts / f"{stage}.xml"
    start = time.monotonic()
    ignore = shutil.ignore_patterns(".git", ".venv", "__pycache__", ".pytest_cache")
    with TemporaryDirectory(prefix="forgecode-check-") as tmp:
        root = Path(tmp)
        work = shutil.copytree(project, root / "work", ignore=ignore)
        suite = Path("tests")
        if selection is not None:
            relative = Path(selection)
            if (
                external
                or relative.is_absolute()
                or ".." in relative.parts
                or not relative.is_relative_to("tests")
            ):
                raise ValueError("Expected a relative test under tests/.")
            suite = relative
        if external is not None:
            suite = root / "acceptance"
            if external.is_file():
                suite.mkdir()
                suite = shutil.copyfile(external, suite / external.name)
            else:
                shutil.copytree(external, suite, ignore=ignore)
        report = root / "report.xml"
        code = _pytest(work, suite, report, log, timeout, src_layout)
        try:
            tree = ET.parse(report)
        except (FileNotFoundError, ET.ParseError):
            # Crashes and timeouts can prevent pytest from writing a complete report.
            tree = ET.ElementTree(ET.Element("testsuite", tests="0", errors="1", name="runner"))
            message = "Missing or invalid pytest XML."
            ET.SubElement(tree.getroot(), "system-err").text = message
            tree.write(report, encoding="utf-8")
            with log.open("a", encoding="utf-8") as output:
                output.write(f"\n{message}\n")
            code = code or 1
        shutil.copyfile(report, xml)
    cases = list(tree.iter("testcase"))
    ids = sorted(f"{c.get('classname', '')}::{c.get('name', '')}" for c in cases)
    failed = sum(c.find("failure") is not None for c in cases)
    skipped = sum(c.find("skipped") is not None for c in cases)
    errors = sum(int(s.get("errors", "0")) for s in tree.iter("testsuite"))
    passed = len(cases) - failed - skipped - errors if cases else 0
    if code == 0 and (not passed or skipped or failed or errors):
        code = 1
        with log.open("a", encoding="utf-8") as output:
            output.write("\nVerification requires at least one test and all tests passing.\n")
    with log.open(encoding="utf-8", errors="replace") as lines:
        text = render(lines, budget)
    return {
        "exit_code": code,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": errors,
        "ids": ids,
        "preview": text,
        "elapsed_ms": round((time.monotonic() - start) * 1000),
    }
