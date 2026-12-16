"""Offline tests for private project notes using disposable state and Git roots."""

import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from forgecode_dsh.memory import MAX_NOTE_BYTES, MemoryStore, project_id


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(root))
    return root


@pytest.fixture
def store(state):
    return MemoryStore("a" * 64)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", root], check=True)
    return root


def test_project_identity_and_read_only_lookup(repo, state, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    other = tmp_path / "other" / "repo"
    subprocess.run(["git", "init", "-q", other], check=True)
    first = MemoryStore(project_id(repo))
    second = MemoryStore(project_id(other))
    assert first.list() == []
    with pytest.raises(FileNotFoundError):
        first.get("absent")
    assert not state.exists()
    first.put("约定-1", "first")
    assert MemoryStore(project_id(alias)).get("约定-1") == "first"
    assert second.list() == []
    second.put("约定-1", "second")
    assert first.get("约定-1") == "first"


def test_repository_and_state_boundaries(repo, state, monkeypatch):
    child = repo / "src"
    child.mkdir()
    with pytest.raises(ValueError, match="root"):
        project_id(child)
    state.symlink_to(child, target_is_directory=True)
    for path in (state, child, "relative"):
        monkeypatch.setenv("XDG_STATE_HOME", str(path))
        with pytest.raises(ValueError, match="outside|absolute"):
            project_id(repo)
    assert not list(child.iterdir())


@pytest.mark.parametrize("project", ["../other", "b" * 63, "g" * 64, "b" * 65, None])
def test_invalid_project_identity(project, state):
    with pytest.raises(ValueError, match="identity"):
        MemoryStore(project)
    assert not state.exists()


@pytest.mark.parametrize("key", ["", "../other", "/abs", "a/b", "a.txt", "line\n", "-a", "字" * 49])
def test_key_validation_precedes_file_access(store, key):
    with pytest.raises(ValueError, match="key"):
        store.put(key, "body")
    with pytest.raises(ValueError, match="key"):
        store.get(key)
    with pytest.raises(ValueError, match="key"):
        store.remove(key)
    assert not store.base.exists()


def test_utf8_byte_limit_and_invalid_replacements(store):
    key = "字" * 48
    body = "😀" * (MAX_NOTE_BYTES // 4)
    store.put(key, body)
    for invalid in ("", " \t\n", "a\0b", body + "x"):
        with pytest.raises(ValueError, match="UTF-8"):
            store.put(key, invalid, replace=True)
    assert store.get(key) == body


@pytest.mark.parametrize("raw", [b"x" * (MAX_NOTE_BYTES + 1), b"\xff", b"\0", b"\n"])
def test_get_revalidates_local_content_but_listing_only_reads_keys(store, raw):
    store.put("note", "valid")
    (store.base / store.project / "note.txt").write_bytes(raw)
    assert store.list() == ["note"]
    with pytest.raises(ValueError):
        store.get("note")


def test_simultaneous_creates_have_one_winner(store):
    barrier = Barrier(8)

    def create(i):
        writer = MemoryStore(store.project)
        body = f"writer-{i}"
        barrier.wait(timeout=10)
        try:
            writer.put("shared", body)
        except ValueError as exc:
            assert "--replace" in str(exc)
            return None
        return body

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        winners = [body for body in pool.map(create, range(barrier.parties)) if body]
    assert winners == [store.get("shared")]
    assert os.listdir(store.base / store.project) == ["shared.txt"]


def test_failed_replace_preserves_original_and_cleans_up(store, monkeypatch):
    store.put("note", "original")

    def fail_replace(*args, **kwargs):
        raise OSError("simulated write failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated"):
        store.put("note", "updated", replace=True)
    assert store.get("note") == "original"
    assert os.listdir(store.base / store.project) == ["note.txt"]


@pytest.mark.parametrize("entry", ["base", "project", "note"])
@pytest.mark.parametrize("change", ["permissions", "symlink"])
def test_refuse_exposed_or_redirected_storage(store, entry, change):
    store.put("note", "private")
    directory = store.base / store.project
    note = directory / "note.txt"
    path = {"base": store.base, "project": directory, "note": note}[entry]
    mode = 0o600 if entry == "note" else 0o700
    assert stat.S_IMODE(path.stat().st_mode) == mode
    if change == "permissions":
        path.chmod(mode | 0o040)
    else:
        moved = path.rename(path.with_name("moved"))
        path.symlink_to(moved, target_is_directory=entry != "note")

    with pytest.raises((ValueError, OSError)):
        store.list()
    with pytest.raises((ValueError, OSError)):
        store.get("note")
    with pytest.raises((ValueError, OSError)):
        store.put("note", "replacement", replace=True)
    with pytest.raises((ValueError, OSError)):
        store.remove("note")
    assert note.read_text() == "private"


def test_refuse_hard_linked_note(store, tmp_path):
    store.put("note", "private")
    note = store.base / store.project / "note.txt"
    (tmp_path / "linked").hardlink_to(note)
    with pytest.raises(ValueError, match="private"):
        store.get("note")
    with pytest.raises(ValueError, match="private"):
        store.put("note", "replacement", replace=True)
    with pytest.raises(ValueError, match="private"):
        store.remove("note")
    assert note.read_text() == "private"
