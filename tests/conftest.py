"""Keep pytest's numbered-directory pruning local to this checkout and user."""

import os
import stat
from hashlib import sha256
from pathlib import Path
from tempfile import gettempdir

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if config.getoption("basetemp") or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return
    checkout = sha256(os.fsencode(config.rootpath.resolve())).hexdigest()[:12]
    root = Path(gettempdir()) / f"forgecode-pytest-{os.getuid()}-{checkout}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise pytest.UsageError("ForgeCode test root must be private and owned by this user.")
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setenv("PYTEST_DEBUG_TEMPROOT", str(root))
