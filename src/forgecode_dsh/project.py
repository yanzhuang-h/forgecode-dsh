"""Take a small, Python-only snapshot and export a reviewable Git patch."""

import os
import re
import subprocess
import tomllib
from pathlib import Path

MAX_BYTES = 4 * 1024 * 1024
MAX_FILES = 250
_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.py")


def git_read(repo: Path, *args: str) -> bytes:
    # Pin the repository and disallow fetching missing objects in a partial clone.
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
    }
    try:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            env=env,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except subprocess.SubprocessError as exc:
        raise ValueError("Could not read committed HEAD from the local repository.") from exc


def uses_src_layout(repo: Path, commit: str) -> bool:
    """Read one allowlisted pytest setting from the same Git tree as the source."""
    entry = git_read(repo, "ls-tree", "-l", "-z", commit, "--", "pyproject.toml")
    if not entry:
        return False
    mode, kind, oid, size = entry.split(b"\t", 1)[0].split()
    if mode not in (b"100644", b"100755") or kind != b"blob" or int(size) > 256 * 1024:
        return False
    data = git_read(repo, "cat-file", "blob", oid.decode())
    try:
        config = tomllib.loads(data.decode("utf-8"))
        path = config["tool"]["pytest"]["ini_options"]["pythonpath"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return False
    # No absolute paths, parent directories, additional roots or executable options.
    return path == ["src"] or path == "src"


def export_head(repo: Path, dest: Path) -> str:
    """Only read Python blobs at a pinned commit. No checkout hooks or local edits."""
    if git_read(repo, "rev-parse", "--show-prefix").strip():
        raise ValueError("Choose the repository root.")
    sha = git_read(repo, "rev-parse", "--verify", "HEAD^{commit}").strip().decode()
    listing = git_read(repo, "ls-tree", "-r", "-z", "-l", sha)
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
        target.write_bytes(git_read(repo, "cat-file", "blob", oid.decode()))
        target.chmod(0o755 if mode == b"100755" else 0o644)
    if not (dest / "tests").is_dir():
        raise ValueError("Expected a committed tests/ directory.")
    return sha


def snapshot(project: Path) -> dict[str, bytes]:
    if project.is_symlink() or not project.is_dir():
        raise ValueError("Expected a project directory.")
    content = {}
    total = 0
    for path in sorted(project.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Unexpected link or special file in the candidate.")
        if not path.is_file():
            continue
        name = path.relative_to(project).as_posix()
        info = path.stat()
        if info.st_nlink != 1:
            raise ValueError("Hard links are unsupported in a project snapshot.")
        total += info.st_size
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
    env = {
        "PATH": os.defpath,
        "GIT_CEILING_DIRECTORIES": str(root.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    diff = subprocess.run(cmd, cwd=root, env=env, capture_output=True, timeout=15)
    if diff.returncode != 1 or not diff.stdout:
        raise ValueError("Could not construct the patch.")
    return diff.stdout
