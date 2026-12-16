"""A runtime can outlive a turn, but its native extraction must not outlive the SDK."""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from forgecode_dsh import fixture, runtime


@pytest.mark.parametrize("failure", [KeyboardInterrupt, RuntimeError, TimeoutError])
def test_native_cache_lifetime_on_failed_start(tmp_path, monkeypatch, failure):
    home = tmp_path / "session"
    original = home / ".cache/pkg"
    original.mkdir(parents=True)
    sentinel = original / "keep"
    sentinel.write_text("older session")
    monkeypatch.setenv("PKG_NATIVE_CACHE_PATH", str(original))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "local-only")
    monkeypatch.chdir(tmp_path)
    visited = []

    def start(**kwargs):
        cache = Path(os.environ["PKG_NATIVE_CACHE_PATH"])
        assert cache.is_absolute() and cache.parent == home and cache != original
        assert not cache.stat().st_mode & 0o077
        (cache / "pkg").mkdir()
        (cache / "pkg" / "link").symlink_to(sentinel)
        visited.append(cache)
        sdk = Mock()
        sdk.start_session.side_effect = failure
        sdk.close.side_effect = lambda: visited.append(cache.is_dir())
        return sdk

    monkeypatch.setattr(runtime, "DeepSeekHarness", start)
    agent = runtime.AgentRuntime(tmp_path, Path("session"), chat_id="fc-test", timeout=3)
    with pytest.raises(failure):
        agent.run("start", [])
    agent.close()
    cache, alive_at_close = visited
    assert alive_at_close and not cache.exists()
    assert os.environ["PKG_NATIVE_CACHE_PATH"] == str(original)
    assert sentinel.read_text() == "older session"


@pytest.mark.integration
def test_real_runtime_discards_only_native_cache(tmp_path):
    work, external, home = (tmp_path / name for name in ("work", "external", "home"))
    work.mkdir()
    external.mkdir()
    fixture.create_fixture(work, external)
    with runtime.AgentRuntime(work, home, demo=True, timeout=45) as agent:
        result = agent.run(
            fixture.TASK,
            [fixture.TARGET],
            tests=["tests/test_calculator.py"],
            new_test=fixture.NEW_TEST,
        )
        assert result["finish_reason"] == "completed"
        (cache,) = home.glob("fc-native-*")
        assert (cache / "pkg").is_dir()
        assert not (home / ".cache/pkg").exists()
    assert not cache.exists() and not (home / ".cache/pkg").exists()
    assert (home / "dsh").is_dir() and (work / fixture.NEW_TEST).is_file()
