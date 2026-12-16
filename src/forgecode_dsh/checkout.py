"""Inspect a trusted Git checkout and optionally capture local edits to tracked code."""

import hashlib
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile

from .project import MAX_BYTES, export_head, git_read, snapshot, uses_src_layout

_READ_ONLY = ("--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


def _worktree_git(repo: Path, *args: str) -> bytes:
    # Even read-only Git status can run a configured clean filter. Ignore all
    # conversion drivers for these checks, which concern the actual disk bytes.
    keys = git_read(repo, *_READ_ONLY, "config", "--null", "--name-only", "--list")
    options = []
    for raw in set(keys.split(b"\0")):
        if raw.startswith(b"filter.") and raw.endswith(
            (b".clean", b".smudge", b".process", b".required")
        ):
            value = "false" if raw.endswith(b".required") else ""
            options.extend(("-c", f"{os.fsdecode(raw)}={value}"))
    return git_read(repo, *_READ_ONLY, *options, *args)


def _head(repo: Path) -> str:
    return git_read(repo, "rev-parse", "--verify", "HEAD^{commit}").strip().decode()


def inspect_repo(repo: Path) -> dict:
    """Count changed paths without emitting their names or refreshing the index."""
    root = git_read(repo, "rev-parse", "--show-toplevel").removesuffix(b"\n")
    if repo.resolve() != Path(os.fsdecode(root)).resolve():
        raise ValueError("Choose the repository root.")
    commit = _head(repo)
    status = _worktree_git(
        repo,
        "status",
        "--porcelain=v1",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=all",
    )
    entries = status.split(b"\0")[:-1]
    untracked = sum(item.startswith(b"?? ") for item in entries)
    return {"commit": commit, "tracked_changes": len(entries) - untracked, "untracked": untracked}


def tracked_files(repo: Path) -> set[bytes]:
    """Paths still present as regular, unconflicted index entries."""
    index = git_read(repo, *_READ_ONLY, "ls-files", "--stage", "-z")
    files = set()
    for entry in index.split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            mode, _, stage = metadata.split()
            if stage == b"0" and mode in (b"100644", b"100755"):
                files.add(path)
    return files


def read_working_file(repo: Path, name: str, limit: int) -> tuple[bytes, bool]:
    """Open a relative path component by component without following symlinks."""
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts) or "\\" in name or "\0" in name or limit < 0:
        raise ValueError("Invalid working-tree path or remaining budget.")
    directory = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    try:
        with ExitStack() as stack:
            parent = os.open(repo, directory)
            stack.callback(os.close, parent)
            for part in parts[:-1]:
                parent = os.open(part, directory, dir_fd=parent)
                stack.callback(os.close, parent)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(parts[-1], flags, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Only regular working-tree files without links are supported.")
                data = stream.read(limit + 1)
                if len(data) > limit:
                    raise ValueError("Working-tree snapshot exceeds the size limit.")
                return data, bool(info.st_mode & stat.S_IXUSR)
    except OSError as exc:
        raise ValueError("A tracked file is missing, inaccessible or a link.") from exc


def _working_files(repo: Path, base: Path):
    if base.is_symlink() or not base.is_dir():
        raise ValueError("Missing or invalid repair snapshot.")
    tracked = tracked_files(repo)
    remaining = MAX_BYTES
    for path in sorted(base.rglob("*.py")):
        name = path.relative_to(base).as_posix()
        if os.fsencode(name) not in tracked:
            raise ValueError(
                "A committed Python file was removed or has an unresolved index entry."
            )
        data, executable = read_working_file(repo, name, remaining)
        remaining -= len(data)
        yield name, data, executable


def workspace_fingerprint(repo: Path, base: Path) -> str | None:
    """Fingerprint only the disk paths represented in a repair snapshot."""
    digest = hashlib.sha256()
    try:
        for name, data, executable in _working_files(repo, base):
            digest.update(
                name.encode() + b"\0" + bytes([executable]) + hashlib.sha256(data).digest()
            )
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


def prepare_repair(repo: Path, base: Path, *, working_tree: bool = False) -> dict:
    """Use the committed file set and pytest layout even when local edits are selected."""
    if base.is_symlink() or any(base.iterdir()) or base.resolve().is_relative_to(repo.resolve()):
        raise ValueError("An empty snapshot directory outside the repository is required.")
    summary = inspect_repo(repo)
    commit = export_head(repo, base)
    if working_tree:
        for name, data, executable in _working_files(repo, base):
            target = base / name
            target.write_bytes(data)
            target.chmod(0o755 if executable else 0o644)
    count = len(snapshot(base))
    if summary["commit"] != commit or _head(repo) != commit:
        raise ValueError("HEAD changed while preparing the repair.")
    return {
        **summary,
        "src_layout": uses_src_layout(repo, commit),
        "working_tree": working_tree,
        "included_files": count,
    }


def new_path_available(repo: Path, name: str) -> bool:
    """A new regression must not shadow an ignored, staged or untracked file."""
    if os.path.lexists(repo / name):
        return False
    return not git_read(repo, *_READ_ONLY, "ls-files", "--cached", "-z", "--", name)


def check_delivery(
    repo: Path, base: Path, commit: str, patch: bytes, *, working_tree: bool = False
) -> str | None:
    """Check against disk in either mode. Never apply a patch or update the source index."""
    try:
        if _head(repo) != commit:
            return "workspace_changed"
        for name, data, executable in _working_files(repo, base):
            original = base / name
            if (
                executable != bool(original.stat().st_mode & stat.S_IXUSR)
                or data != original.read_bytes()
            ):
                return "workspace_changed"
    except (OSError, ValueError):
        return "workspace_changed"
    try:
        with NamedTemporaryFile(dir=base.parent) as stream:
            stream.write(patch)
            stream.flush()
            changes = _worktree_git(
                repo, "apply", "--check", "--numstat", "-z", "--whitespace=nowarn", stream.name
            )
        # --check tests the disk. A new file can also collide with a staged
        # addition whose working copy has since been removed.
        indexed = set(git_read(repo, *_READ_ONLY, "ls-files", "--cached", "-z").split(b"\0"))
        for entry in changes.split(b"\0")[:-1]:
            _, _, path = entry.split(b"\t", 2)
            if path in indexed and not (base / os.fsdecode(path)).is_file():
                return "patch_conflict"
    except (OSError, ValueError):
        return "patch_conflict"
    try:
        return None if _head(repo) == commit else "workspace_changed"
    except (OSError, ValueError):
        return "workspace_changed"
