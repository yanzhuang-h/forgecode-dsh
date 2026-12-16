"""Private UTF-8 project notes. Reads are explicit and never write inside a checkout."""

import fcntl
import hashlib
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .project import git_read

MAX_NOTE_BYTES = 8192
_KEY = re.compile(r"\w[\w-]{0,47}")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _base():
    root = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not root.is_absolute():
        raise ValueError("Project memory needs an absolute state directory.")
    return root / "forgecode-memory"


def project_id(repo: Path) -> str:
    root = repo.resolve(strict=True)
    path = git_read(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")
    if root != Path(os.fsdecode(path)).resolve():
        raise ValueError("Choose the repository root.")
    if _base().resolve().is_relative_to(root) or _base().is_relative_to(root):
        raise ValueError("Keep project memory outside the repository.")
    return hashlib.sha256(os.fsencode(root)).hexdigest()


def _filename(key):
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        raise ValueError("Use a short note key with letters, digits, underscores or hyphens.")
    return key + ".txt"


def _check(info, *, directory=False):
    valid = (
        stat.S_ISDIR(info.st_mode)
        if directory
        else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    )
    if not valid or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private local note or directory.")


def _validate(text):
    if not text.strip() or "\0" in text or len(text.encode("utf-8")) > MAX_NOTE_BYTES:
        raise ValueError(f"Use nonempty UTF-8 text up to {MAX_NOTE_BYTES} bytes without NUL.")


class MemoryStore:
    def __init__(self, project: str):
        if not isinstance(project, str) or not re.fullmatch("[0-9a-f]{64}", project):
            raise ValueError("Invalid project identity.")
        self.project = project
        self.base = _base()

    @contextmanager
    def _open(self, *, write=False, create=False):
        if create:
            self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = os.open(self.base, _DIRECTORY)
        try:
            _check(os.fstat(parent), directory=True)
            if create:
                try:
                    os.mkdir(self.project, mode=0o700, dir_fd=parent)
                except FileExistsError:
                    pass
            directory = os.open(self.project, _DIRECTORY, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            _check(os.fstat(directory), directory=True)
            fcntl.flock(directory, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield directory
        finally:
            os.close(directory)

    def list(self) -> list[str]:
        try:
            with self._open() as directory:
                keys = []
                for name in os.listdir(directory):
                    if name.endswith(".txt") and _KEY.fullmatch(name[:-4]):
                        _check(os.stat(name, dir_fd=directory, follow_symlinks=False))
                        keys.append(name[:-4])
                return sorted(keys)
        except FileNotFoundError:
            return []

    def get(self, key: str) -> str:
        name = _filename(key)
        with self._open() as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                _check(os.fstat(fd))
                raw = stream.read(MAX_NOTE_BYTES + 1)
        if len(raw) > MAX_NOTE_BYTES:
            raise ValueError("Local note is too large.")
        text = raw.decode("utf-8")
        _validate(text)
        return text

    def put(self, key: str, text: str, *, replace: bool = False):
        name = _filename(key)
        _validate(text)
        with self._open(write=True, create=True) as directory:
            try:
                existing = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                _check(existing)
                if not replace:
                    raise ValueError("Note already exists. Use --replace to overwrite it.")
            tmp = "." + uuid4().hex
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(text.encode("utf-8"))
                    stream.flush()
                    os.fsync(fd)
                os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(tmp, dir_fd=directory)
                raise

    def remove(self, key: str):
        name = _filename(key)
        with self._open(write=True) as directory:
            _check(os.stat(name, dir_fd=directory, follow_symlinks=False))
            os.unlink(name, dir_fd=directory)
