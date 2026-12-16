"""Offline installation diagnostics. No provider, project or chat history is needed."""

import json
import os
import platform
import shutil
import sys
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory

from . import __version__
from .sessions import storage
from .state_io import check_private, lock

_DSH = "0.2.3a3"


def _package(name, module):
    try:
        installed = version(name)
        import_module(module)
        if name == "pytest":
            # packaging is a dependency of pytest itself.
            from packaging.specifiers import SpecifierSet

            if not SpecifierSet(">=8.4,<10").contains(installed):
                return False, f"{installed} installed. Use pytest >=8.4,<10."
        elif installed != _DSH:
            return False, f"{installed} installed. Reinstall ForgeCode with dsh {_DSH}."
        if name == "deepseek-harness-runtime-bin":
            from deepseek_harness_runtime import bundled_runtime_path

            binary = bundled_runtime_path()
            if not all(os.access(p, os.X_OK) for p in (binary, Path(f"{binary}-rg"))):
                return False, "Install the runtime on an executable Linux filesystem."
    except (ImportError, OSError, ValueError, RuntimeError, PackageNotFoundError):
        return False, "Package missing or unusable. Reinstall in a clean Linux virtual environment."
    return True, installed


def _state():
    try:
        root = storage().parent
        while not root.exists() and root != root.parent:
            root = root.parent
        if root.is_dir() and os.access(root, os.W_OK | os.X_OK):
            return True, "State location has a writable parent."
    except (ValueError, OSError):
        pass
    return False, "Set XDG_STATE_HOME to an absolute, writable directory on Linux."


def _temporary():
    try:
        with TemporaryDirectory(prefix="forgecode-doctor-") as name:
            root = Path(name)
            check_private(root)
            with lock(root, owner=True) as owner, lock(root, owner=True) as other:
                if owner is not None and other is None:
                    return True, "Private directories and exclusive locks work."
    except (OSError, ValueError):
        pass
    return False, "Set TMPDIR to a writable Linux filesystem with private directories and flock."


def diagnose():
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": ok, "detail": detail})

    add(
        "platform",
        sys.platform == "linux",
        f"{platform.system()} {platform.machine()} (Linux required)",
    )
    add("python", sys.version_info >= (3, 11), platform.python_version())
    git = shutil.which("git") is not None
    add("git", git, "On PATH." if git else "Install Git and add it to PATH.")
    for name, module in (
        ("pytest", "pytest"),
        ("deepseek-harness-sdk", "deepseek_harness"),
        ("deepseek-harness-runtime-bin", "deepseek_harness_runtime"),
    ):
        add(name, *_package(name, module))
    assets = (
        "guard.mjs",
        "tool_preview.mjs",
        "dispatch_probe.mjs",
        "timeline.html",
        "evaluation.html",
    )
    present = all(Path(__file__).with_name(asset).is_file() for asset in assets)
    add(
        "assets",
        present,
        "Hooks and report templates found." if present else "Reinstall the complete wheel.",
    )
    add("state", *_state())
    add("temporary", *_temporary())
    return {"version": __version__, "ok": all(c["ok"] for c in checks), "checks": checks}


def doctor(as_json: bool) -> int:
    report = diagnose()
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"ForgeCode {__version__} | local checks only")
        for check in report["checks"]:
            badge = "ok" if check["ok"] else "FAIL"
            print(f"[{badge}] {check['name']}  {check['detail']}")
        if report["ok"]:
            print("Try the offline repair: forgecode-dsh demo --retry")
        else:
            print("Resolve failed checks and run forgecode-dsh doctor again.")
    return 0 if report["ok"] else 1
