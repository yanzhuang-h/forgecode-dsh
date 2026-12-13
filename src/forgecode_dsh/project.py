"""Take a small, Python-only snapshot and export a reviewable Git patch."""

import re
import subprocess
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
MAX_FILES = 250
_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py")


def _git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], timeout=15)


def export_head(repo: Path, dest: Path) -> str:
    """Only read Python blobs at a pinned commit. No checkout hooks or local edits."""
    if _git(repo, "rev-parse", "--show-prefix").strip():
        raise ValueError("Choose the repository root.")
    sha = _git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip().decode()
    listing = _git(repo, "ls-tree", "-r", "-z", "-l", sha)
    size = count = 0
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, length = meta.split()
        if not raw.endswith(b".py"):
            continue
        name = raw.decode()
        if kind != b"blob" or mode not in (b"100644", b"100755") or not _PATH.fullmatch(name):
            raise ValueError("Unsupported Python filename, symlink or special file.")
        count += 1
        size += int(length)
        if count > MAX_FILES or size > MAX_BYTES:
            raise ValueError("Use a smaller fixture (at most 250 files and 4 MiB).")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_git(repo, "cat-file", "blob", oid.decode()))
        target.chmod(0o755 if mode == b"100755" else 0o644)
    if not (dest / "tests").is_dir():
        raise ValueError("Expected committed tests/ and root-importable Python source.")
    return sha


def snapshot(project: Path) -> dict[str, bytes]:
    content = {}
    total = 0
    for path in sorted(project.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Unexpected link or special file in the candidate.")
        if not path.is_file():
            continue
        name = path.relative_to(project).as_posix()
        total += path.stat().st_size
        # Leave space for a new test and the proposed repair.
        if total > MAX_BYTES + 256 * 1024 or len(content) > MAX_FILES or not _PATH.fullmatch(name):
            raise ValueError("Unexpected file or snapshot limit exceeded.")
        data = path.read_bytes()
        if b"\0" in data:
            raise ValueError("Binary Python files are unsupported.")
        data.decode("utf-8")
        content[name] = data
    return content


def split_files(files: dict[str, bytes]) -> tuple[list[str], list[str]]:
    def is_test(name):
        return (
            name.startswith("tests/")
            or Path(name).name.startswith("test_")
            or name.endswith("_test.py")
            or Path(name).name == "conftest.py"
        )

    return ([n for n in files if not is_test(n)], [n for n in files if is_test(n)])


def make_patch(root: Path) -> bytes:
    """The sibling directory names a/ and b/ become the patch prefixes."""
    cmd = [
        "git",
        "-c",
        "color.ui=false",
        "diff",
        "--no-index",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-prefix",
        "--",
        "a",
        "b",
    ]
    diff = subprocess.run(cmd, cwd=root, capture_output=True, timeout=15)
    if diff.returncode != 1 or not diff.stdout:
        raise ValueError("Could not construct the patch.")
    return diff.stdout
