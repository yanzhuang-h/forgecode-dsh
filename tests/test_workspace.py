"""Chat snapshots use synthetic repositories and never run a model or project code."""

import os
import subprocess

import pytest

from forgecode_dsh.fixture import TARGET
from forgecode_dsh.project import make_patch
from forgecode_dsh.workspace import MAX_FILE_BYTES, chat_files, prepare_chat


def _git(repo, *args):
    return (
        subprocess.check_output(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.org",
                *args,
            ],
            env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        )
        .decode()
        .strip()
    )


@pytest.fixture
def paths(tmp_path):
    repo, root = tmp_path / "source", tmp_path / "scratch"
    repo.mkdir()
    root.mkdir()
    _git(repo, "init", "-q")
    return repo, root


def test_sample_and_reviewable_patch(tmp_path):
    assert prepare_chat(None, tmp_path) == "sample"
    base, work = tmp_path / "a", tmp_path / "b"
    original = chat_files(base)
    assert original == chat_files(work)
    assert TARGET in original and len(original) == 3
    assert (tmp_path / "acceptance/test_metrics.py").is_file()
    (work / "demo.md").write_text("new docs\n")
    assert chat_files(work) == sorted([*original, "demo.md"])
    assert b"+++ b/demo.md" in make_patch(tmp_path)
    assert not (base / "demo.md").exists()


def test_only_committed_small_source_blobs(paths):
    repo, root = paths
    keep = ["README.md", "web/App.tsx", "src/main.py", "lib.rs", "ui/base.css", "api.spec.ts"]
    skip = [
        ".env",
        ".hidden.py",
        "src/.keys/note.md",
        "api-key.py",
        "docs/Secrets.md",
        "src/private_key.js",
        "credentials/auth.py",
        "app/settings.py",
        "node_modules/lib.js",
        "config.yaml",
        "some file.py",
        "unknown.bin",
    ]
    for name in [*keep, *skip]:
        path = repo / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"original\n")
    (repo / "src/main.py").chmod(0o755)
    (repo / "link.py").symlink_to("src/main.py")
    (repo / "large.py").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (repo / "binary.md").write_bytes(b"test\x00")
    (repo / "invalid.go").write_bytes(b"\xff")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Synthetic code")
    first = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{first},submodule.py")
    _git(repo, "commit", "-qm", "Synthetic gitlink")
    head = _git(repo, "rev-parse", "HEAD")
    (repo / "untracked.py").write_text("new file")
    (repo / "README.md").write_text("dirty")
    (repo / "src/main.py").write_text("staged file")
    _git(repo, "add", "src/main.py")

    assert prepare_chat(repo, root) == head
    for folder in (root / "a", root / "b"):
        assert chat_files(folder) == sorted(keep)
        assert (folder / "README.md").read_bytes() == b"original\n"
        assert (folder / "src/main.py").read_bytes() == b"original\n"
        assert (folder / "src/main.py").stat().st_mode & 0o111
    (root / "b/README.md").write_text("chat edit\n")
    assert b"-original\n+chat edit" in make_patch(root)
    assert (repo / "README.md").read_text() == "dirty"


def test_invalid_destination(paths):
    repo, root = paths
    (repo / "scratch").mkdir()
    with pytest.raises(ValueError, match="outside"):
        prepare_chat(repo, repo / "scratch")
    (root / "existing.md").touch()
    with pytest.raises(ValueError, match="empty"):
        prepare_chat(None, root)


@pytest.mark.parametrize(
    "name,data",
    [
        ("secret.js", b"text"),
        ("main.py", b"\x00"),
        ("invalid.md", b"\xff"),
        ("large.py", b"x" * (MAX_FILE_BYTES + 1)),
        (".hidden.rs", b""),
        ("bad.exe", b""),
    ],
    ids=["secret", "binary", "encoding", "size", "hidden", "extension"],
)
def test_reject_invalid_edits(tmp_path, name, data):
    (tmp_path / name).write_bytes(data)
    with pytest.raises(ValueError):
        chat_files(tmp_path)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "hidden-dir"])
def test_reject_special_entries(paths, kind):
    repo, root = paths
    target = repo / "outside.py"
    target.touch()
    entry = root / "linked.py"
    if kind == "symlink":
        entry.symlink_to(target)
    elif kind == "hardlink":
        entry.hardlink_to(target)
    elif kind == "fifo":
        os.mkfifo(entry)
    else:
        (root / ".git").mkdir()
    with pytest.raises(ValueError):
        chat_files(root)


@pytest.mark.parametrize("count,size", [(251, 1), (17, MAX_FILE_BYTES)])
def test_total_limits_on_export_and_review(paths, count, size):
    repo, root = paths
    source = repo / "src"
    source.mkdir()
    for index in range(count):
        (source / f"file{index}.py").write_bytes(b"x" * size)
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Oversized fixture")
    with pytest.raises(ValueError, match="250"):
        prepare_chat(repo, root)
    with pytest.raises(ValueError, match="250"):
        chat_files(source)
