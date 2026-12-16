"""Offline working-tree and delivery checks, against disposable Git projects."""

import os
import shutil
import subprocess

import pytest

from forgecode_dsh.checkout import (
    check_delivery,
    inspect_repo,
    prepare_repair,
    read_working_file,
    workspace_fingerprint,
)
from forgecode_dsh.project import MAX_BYTES, make_patch, snapshot


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", repo, "-c", "user.email=test@example.org", "-c", "user.name=Fixture", *args],
        env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )


@pytest.fixture
def project(tmp_path):
    repo, base = tmp_path / "repo", tmp_path / "a"
    (repo / "tests").mkdir(parents=True)
    base.mkdir()
    (repo / "main.py").write_text("x = 1\n")
    (repo / "tests/test_a.py").write_text("from main import x\ndef test_x(): assert x == 2\n")
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["src"]\n')
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".gitattributes").write_text("*.py filter=fixture\n")
    git(repo, "init", "-q")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "Synthetic project")
    return repo, base


def new_patch(base):
    work = shutil.copytree(base, base.parent / "b")
    (work / "main.py").write_text("x = 2\n")
    (work / "tests/test_regression.py").write_text(
        "from main import x\ndef test_r(): assert x > 1\n"
    )
    return make_patch(base.parent)


def test_local_changes_require_opt_in_and_current_index_membership(project):
    repo, base = project
    (repo / "main.py").write_text("staged\n")
    (repo / "new.py").write_text("new\n")
    git(repo, "add", "main.py", "new.py")
    (repo / "main.py").write_text("disk\n")
    (repo / "main.py").chmod(0o755)
    (repo / "pyproject.toml").write_text("local only\n")
    (repo / "temp.py").write_text("untracked\n")
    (repo / "a\nb").touch()
    (repo / ".env").touch()
    index = (repo / ".git/index").read_bytes()
    meta = inspect_repo(repo)
    assert meta == {
        "commit": git(repo, "rev-parse", "HEAD").decode().strip(),
        "tracked_changes": 3,
        "untracked": 2,
    }
    for local in (False, True):
        target = base / str(local)
        target.mkdir()
        result = prepare_repair(repo, target, working_tree=local)
        assert result == {**meta, "src_layout": True, "working_tree": local, "included_files": 2}
        assert set(snapshot(target)) == {"main.py", "tests/test_a.py"}
        assert (target / "main.py").read_text() == ("disk\n" if local else "x = 1\n")
        assert bool((target / "main.py").stat().st_mode & 0o100) == local
    assert (repo / ".git/index").read_bytes() == index


def test_inspection_does_not_launch_git_drivers_or_refresh_index(project):
    repo, base = project
    index = (repo / ".git/index").read_bytes()
    git(repo, "config", "core.fsmonitor", "touch fsmonitor-hit")
    git(repo, "config", "filter.fixture.clean", "touch filter-hit; cat")
    git(repo, "config", "filter.fixture.required", "true")
    (repo / "main.py").write_text("x = 0\n")
    result = prepare_repair(repo, base, working_tree=True)
    assert result["tracked_changes"] == 1
    assert check_delivery(repo, base, result["commit"], new_patch(base), working_tree=True) is None
    assert (repo / ".git/index").read_bytes() == index
    assert not list(repo.glob("*-hit"))
    assert (repo / "main.py").read_text() == "x = 0\n"
    assert not (repo / "tests/test_regression.py").exists()


@pytest.mark.parametrize("change", ["commit", "mode", "source", "test", "missing", "link", "index"])
def test_drift_after_snapshot_blocks_delivery(project, change):
    repo, base = project
    sha = prepare_repair(repo, base)["commit"]
    digest = workspace_fingerprint(repo, base)
    assert digest and workspace_fingerprint(repo, base) == digest
    path = repo / "main.py"
    if change == "commit":
        git(repo, "commit", "--allow-empty", "-qm", "Other revision")
    elif change == "mode":
        path.chmod(0o755)
    elif change == "source":
        path.write_text("x = 3\n")
    elif change == "test":
        (repo / "tests/test_a.py").write_text("changed\n")
    elif change == "index":
        git(repo, "rm", "--cached", "-q", "main.py")
    else:
        path.unlink()
        if change == "link":
            path.symlink_to(base / "main.py")
    if change != "commit":
        assert workspace_fingerprint(repo, base) != digest
    assert check_delivery(repo, base, sha, new_patch(base)) == "workspace_changed"


def test_new_file_collision_and_invalid_patch(project):
    repo, base = project
    sha = prepare_repair(repo, base)["commit"]
    patch = new_patch(base)
    assert check_delivery(repo, base, sha, patch) is None
    assert check_delivery(repo, base, sha, b"not a patch") == "patch_conflict"
    path = repo / "tests/test_regression.py"
    path.write_text("in progress\n")
    assert check_delivery(repo, base, sha, patch) == "patch_conflict"
    assert path.read_text() == "in progress\n"
    git(repo, "add", "tests/test_regression.py")
    path.unlink()
    assert check_delivery(repo, base, sha, patch) == "patch_conflict"
    assert git(repo, "show", ":tests/test_regression.py") == b"in progress\n"


@pytest.mark.parametrize(
    "kind", ["symlink", "hardlink", "directory", "fifo", "removed", "oversized"]
)
def test_invalid_local_files_are_never_imported(project, kind):
    repo, base = project
    path = repo / "main.py"
    if kind == "directory":
        tests = repo / "tests"
        tests.rename(repo / "old")
        tests.symlink_to(repo / "old", target_is_directory=True)
    elif kind == "removed":
        git(repo, "rm", "--cached", "-q", "main.py")
    elif kind == "oversized":
        path.write_bytes(b"x" * MAX_BYTES)  # Tests count toward the aggregate cap too.
    else:
        path.unlink()
        if kind == "symlink":
            path.symlink_to(repo / "tests/test_a.py")
        elif kind == "hardlink":
            path.hardlink_to(repo / "tests/test_a.py")
        else:
            os.mkfifo(path)
    with pytest.raises(ValueError):
        prepare_repair(repo, base, working_tree=True)
    assert workspace_fingerprint(repo, base) is None


def test_root_and_path_boundaries(project):
    repo, base = project
    assert workspace_fingerprint(repo, base / "missing") is None
    with pytest.raises(ValueError, match="root"):
        inspect_repo(repo / "tests")
    with pytest.raises(ValueError, match="outside"):
        prepare_repair(repo, repo, working_tree=True)
    for name in ("../a", "/etc/hosts", "//path", "a/../main.py", "a\\b", "main.py\0"):
        with pytest.raises(ValueError):
            read_working_file(repo, name, MAX_BYTES)
