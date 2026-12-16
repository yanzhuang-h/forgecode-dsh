"""Build an isolated chat snapshot of eligible tracked files and review later edits."""

import os
import re
import shutil
import stat
from pathlib import Path

from .checkout import read_working_file, tracked_files
from .fixture import create_fixture
from .project import MAX_BYTES, MAX_FILES, git_read

MAX_FILE_BYTES = 256 * 1024
_EXTENSIONS = {".py", ".js", ".ts", ".jsx", ".tsx", ".md", ".rs", ".go", ".java", ".css", ".html"}
_EXCLUDED = {"node_modules", "__pycache__", "venv", "vendor", "build", "dist", "target"}
_COMPONENT = re.compile(r"\w[\w-]*(?:\.[\w-]+)*")
_PRIVATE = re.compile(
    r"secret|credential|password|passwd|passphrase|keyring|keystore|cookie|"
    r"(?:private|access|api|signing)[_.-]?key|token(?!iz)|id_(?:rsa|dsa|ecdsa|ed25519)|"
    r"(?:^|[_.-])(?:env|keys?|private|config|settings)(?:[_.-]|$)"
)


def allowed_path(name: str, *, directory: bool = False) -> bool:
    parts = name.casefold().split("/")
    return (
        len(parts) <= 32
        and (directory or Path(parts[-1]).suffix in _EXTENSIONS)
        and all(
            _COMPONENT.fullmatch(p) and p not in _EXCLUDED and not _PRIVATE.search(p) for p in parts
        )
    )


def _text(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return b"\0" not in data


def _limit(count: int, total: int) -> None:
    if count > MAX_FILES or total > MAX_BYTES:
        raise ValueError("Chat supports at most 250 files and 4 MiB of text.")


def _export(repo: Path, base: Path, working_tree: bool) -> str:
    if git_read(repo, "rev-parse", "--show-prefix").strip():
        raise ValueError("Choose the repository root.")
    commit = git_read(repo, "rev-parse", "--verify", "HEAD^{commit}").strip().decode()
    listing = git_read(repo, "ls-tree", "-r", "-z", "-l", commit)
    # Only eligible HEAD paths may be read from disk, and only while still tracked.
    tracked = tracked_files(repo) if working_tree else None
    files = {}
    total = 0
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755") or int(size) > MAX_FILE_BYTES:
            continue
        name = os.fsdecode(raw)
        if not allowed_path(name):
            continue
        data = git_read(repo, "cat-file", "blob", oid.decode())
        if not _text(data):
            continue
        executable = mode == b"100755"
        if tracked is not None:
            if raw not in tracked:
                raise ValueError("A selected HEAD file is no longer tracked as a regular file.")
            data, executable = read_working_file(repo, name, MAX_FILE_BYTES)
            if not _text(data):
                raise ValueError("Working tree files must be UTF-8 text.")
        total += len(data)
        _limit(len(files) + 1, total)
        files[name] = data, executable
    if not files:
        raise ValueError("No supported code or Markdown files in committed HEAD.")
    # Validate all inputs before persisting any uncommitted data.
    for name, (data, executable) in files.items():
        path = base / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(data)
        path.chmod(0o755 if executable else 0o644)
    return commit


def prepare_chat(repo: Path | None, root: Path, *, working_tree: bool = False) -> str:
    """Populate a/ and b/ in a fresh directory. The original repository stays untouched."""
    if working_tree and repo is None:
        raise ValueError("--working-tree requires a repository.")
    if repo is not None and root.resolve().is_relative_to(repo.resolve()):
        raise ValueError("Choose a chat workspace outside the repository.")
    if root.is_symlink() or not root.is_dir() or any(root.iterdir()):
        raise ValueError("An empty chat workspace is required.")
    base = root / "a"
    base.mkdir()
    if repo is None:
        acceptance = root / "acceptance"
        acceptance.mkdir()
        create_fixture(base, acceptance)
        commit = "sample"
    else:
        commit = _export(repo, base, working_tree)
    shutil.copytree(base, root / "b")
    return commit


def chat_files(work: Path) -> list[str]:
    """Reject unexpected files in a candidate rather than hiding them from patch review."""
    if work.is_symlink() or not work.is_dir():
        raise ValueError("Expected a chat workspace directory.")
    files = []
    total = 0
    pending = [work]
    while pending:
        for path in pending.pop().iterdir():
            name = path.relative_to(work).as_posix()
            info = path.lstat()
            directory = stat.S_ISDIR(info.st_mode)
            if not allowed_path(name, directory=directory):
                raise ValueError("Unsupported or sensitive path in chat workspace.")
            if directory:
                pending.append(path)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Links and special files are not allowed in chat.")
            total += info.st_size
            _limit(len(files) + 1, total)
            if info.st_size > MAX_FILE_BYTES or not _text(path.read_bytes()):
                raise ValueError("Chat requires small UTF-8 text files.")
            files.append(name)
    return sorted(files)
