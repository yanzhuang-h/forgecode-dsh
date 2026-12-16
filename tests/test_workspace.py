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


def test_chat_src_import_setting_survives_resume_without_the_original(paths, monkeypatch):
    import json

    from forgecode_dsh import chat

    repo, state = paths
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/fc_base.py").write_text("value = 1\n")
    (repo / "tests/test_base.py").write_text(
        "from fc_base import value\ndef test_base(): assert value == 2\n"
    )
    config = repo / "pyproject.toml"
    config.write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\naddopts = "-k ignore"\n')
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Synthetic src project")
    config.write_text("ignored local change")
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    commands = iter([":quit", ":test", "y", ":quit"])
    monkeypatch.setattr("builtins.input", lambda _: next(commands))
    assert chat.chat(repo) == 0
    (root,) = (state / "forgecode-dsh").iterdir()
    assert not (root / "b/pyproject.toml").exists()
    repo.rename(repo.with_name("moved"))
    assert chat.chat(resume=root.name) == 0
    session = json.loads((root / "session.json").read_text())
    assert session["src_layout"] is True
    assert "1 failed" in session["check"]["summary"]
    assert "0 errors" in session["check"]["summary"]


def test_working_tree_uses_disk_bytes_only_for_eligible_head_paths(paths):
    repo, root = paths
    for name in ("main.py", "ui.ts", "api-key.py", ".hidden.py"):
        (repo / name).write_text("committed\n")
    (repo / ".gitignore").write_text("ignored.py\n")
    (repo / "binary.py").write_bytes(b"\x00")
    (repo / "large.py").write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    (repo / "link.py").symlink_to("main.py")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Tracked files")
    for name in ("main.py", "ui.ts", "added.py"):
        (repo / name).write_text("staged\n")
    _git(repo, "add", ".")
    (repo / "link.py").unlink()
    for name in ("link.py", "binary.py", "large.py", "ignored.py", "other.py", "main.py"):
        (repo / name).write_text("disk\n")
    (repo / "main.py").chmod(0o755)

    assert prepare_chat(repo, root, working_tree=True) == _git(repo, "rev-parse", "HEAD")
    for folder in (root / "a", root / "b"):
        assert chat_files(folder) == ["main.py", "ui.ts"]
        assert (folder / "main.py").read_text() == "disk\n"
        assert (folder / "main.py").stat().st_mode & 0o111
        assert (folder / "ui.ts").read_text() == "staged\n"
    (root / "b/main.py").write_text("proposal\n")
    patch = make_patch(root)
    assert b"-disk\n+proposal" in patch and b"committed" not in patch
    assert (repo / "main.py").read_text() == "disk\n"
    assert _git(repo, "show", ":main.py") == "staged"


@pytest.mark.parametrize(
    "kind", ["symlink", "ancestor", "hardlink", "removed", "untracked", "binary", "oversized"]
)
def test_working_tree_rejects_invalid_replacements_before_persisting(paths, kind):
    repo, root = paths
    (repo / "src").mkdir()
    source = repo / "src/main.py"
    source.write_text("committed")
    (repo / "README.md").write_text("committed")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Valid source")
    (repo / "README.md").write_text("private change")
    outside = repo.parent / "main.py"
    outside.write_text("outside")
    if kind == "untracked":
        _git(repo, "rm", "--cached", "src/main.py")
    else:
        source.unlink()
        if kind == "symlink":
            source.symlink_to(outside)
        elif kind == "ancestor":
            source.parent.rmdir()
            source.parent.symlink_to(outside.parent)
        elif kind == "hardlink":
            source.hardlink_to(outside)
        elif kind == "binary":
            source.write_bytes(b"\x00")
        elif kind == "oversized":
            source.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
    with pytest.raises(ValueError):
        prepare_chat(repo, root, working_tree=True)
    assert not list((root / "a").rglob("*"))
    assert not (root / "b").exists()


def test_working_tree_enforces_total_size_on_local_data(paths):
    repo, root = paths
    files = [repo / f"module{i}.py" for i in range(17)]
    for path in files:
        path.write_text("# small")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Small project")
    for path in files:
        path.write_bytes(b"x" * MAX_FILE_BYTES)
    with pytest.raises(ValueError, match="4 MiB"):
        prepare_chat(repo, root, working_tree=True)


@pytest.mark.parametrize("working_tree", [False, True])
def test_chat_snapshot_notice_and_resume_without_repo(paths, monkeypatch, capsys, working_tree):
    import json

    from forgecode_dsh import chat

    repo, state = paths
    (repo / "main.py").write_text("committed")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "Initial")
    (repo / "main.py").write_text("disk")
    (repo / "other.py").write_text("untracked")
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setattr("builtins.input", lambda _: ":quit")
    assert chat.chat(repo, working_tree=working_tree) == 0
    (root,) = (state / "forgecode-dsh").iterdir()
    session = json.loads((root / "session.json").read_text())
    assert session["working_tree"] is working_tree
    assert session["tracked_changes"] == session["untracked"] == 1
    assert (root / "b/main.py").read_text() == ("disk" if working_tree else "committed")
    assert not (root / "b/other.py").exists()
    repo.rename(repo.with_name("moved"))
    assert chat.chat(resume=root.name) == 0
    output = capsys.readouterr().out
    label = "Working tree snapshot" if working_tree else "Committed HEAD snapshot"
    assert output.count(label) == 2
    assert output.count("tracked changes=1 | untracked=1") == 2
    assert "other.py" not in output
