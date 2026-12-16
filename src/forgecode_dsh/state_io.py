"""Atomic, owner-only state and locks shared by reviews and paired evaluations."""

import fcntl
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile


def check_private(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Use a private Linux directory (mode 0700) for local state.")


def write_json(path, data):
    tmp = None
    try:
        with NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def read_json(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > 16 * 1024 * 1024
        ):
            raise ValueError("Invalid private state file.")
        return json.load(stream)


@contextmanager
def lock(root, *, owner=False):
    # A short control lock serializes requests and checkpoint publication. The long
    # owner lock is shared through exec with descendants and never forcibly unlocked.
    path = root / ("owner.lock" if owner else "control.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if owner else 0))
        except BlockingIOError:
            yield None
        else:
            yield fd
    finally:
        os.close(fd)
