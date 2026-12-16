"""Test local HTTP framing and the independent red/green fixture without an SDK."""

import json
import os
import subprocess
import sys
from http.client import HTTPConnection
from urllib.parse import urlsplit

import pytest

from forgecode_dsh.checks import run_tests as host_tests
from forgecode_dsh.fixture import (
    NEW_TEST,
    REASONS,
    TARGET,
    _next_block,
    create_fixture,
    scripted_model,
)


def request(url, results):
    endpoint = urlsplit(url)
    connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
    try:
        payload = {"model": "local-demo", "messages": [{"role": "user", "content": results}]}
        connection.request("POST", "/v1/messages", json.dumps(payload))
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type") == "text/event-stream"
        chunks = [
            json.loads(line[6:])
            for line in response.read().splitlines()
            if line.startswith(b"data: ")
        ]
        assert chunks[-1]["type"] == "message_stop"
        return chunks[1]["content_block"]
    finally:
        connection.close()


def run_tests(project, suite, expected_exit, summary):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", str(suite)],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
    )
    assert result.returncode == expected_exit, result.stdout + result.stderr
    assert summary in result.stdout


def test_demo_red_green(tmp_path):
    project, acceptance = tmp_path / "work", tmp_path / "acceptance"
    project.mkdir()
    acceptance.mkdir()
    create_fixture(project, acceptance)
    run_tests(project, "tests", 1, "1 failed, 2 passed")
    run_tests(project, acceptance, 1, "2 failed, 1 passed")
    history = []
    with scripted_model() as url:
        for name in ("glob", "read", "edit", "write"):
            block = request(url, history)
            assert block["name"] == name
            args = block["input"]
            if name in REASONS:
                assert args["sandbox_permissions"] == "workspace-write"
                assert args["justification"] == REASONS[name]
            if name == "edit":
                assert args["file_path"] == TARGET
                source = project / TARGET
                text = source.read_text(encoding="utf-8")
                assert text.count(args["old_string"]) == 1
                fixed = text.replace(args["old_string"], args["new_string"])
                source.write_text(fixed, encoding="utf-8")
            if name == "write":
                assert args["file_path"] == NEW_TEST
                (project / NEW_TEST).write_text(args["content"], encoding="utf-8")
            history.append({"type": "tool_result", "tool_use_id": block["id"], "content": "ok"})
        assert request(url, history)["type"] == "text"
    run_tests(project, "tests", 0, "4 passed")
    run_tests(project, acceptance, 0, "3 passed")


def test_denial_and_retry():
    with scripted_model() as url:
        history = [{"type": "tool_result", "tool_use_id": f"{name}-1"} for name in ("glob", "read")]
        assert request(url, history) == request(url, history)
        history.append({"type": "tool_result", "tool_use_id": "edit-1", "is_error": True})
        assert request(url, history)["type"] == "text"
        assert request(url, history[1:])["type"] == "text"


def test_require_separate_acceptance(tmp_path):
    with pytest.raises(ValueError):
        create_fixture(tmp_path, tmp_path)


def test_retry_requires_new_host_evidence_after_first_attempt(tmp_path):
    project, acceptance = tmp_path / "work", tmp_path / "acceptance"
    project.mkdir()
    acceptance.mkdir()
    create_fixture(project, acceptance)
    source = project / TARGET
    test = project / NEW_TEST
    first = {
        "role": "user",
        "content": [{"type": "text", "text": "ForgeCode demo scenario: retry"}],
    }
    messages = [first]

    def apply_step(call_id):
        block = _next_block(messages)
        assert block["id"] == call_id and block == _next_block(messages)
        args = block["input"]
        if block["name"] == "edit":
            assert args["justification"] == REASONS["edit"] and args["file_path"] == TARGET
            text = source.read_text()
            assert text.count(args["old_string"]) == 1
            source.write_text(text.replace(args["old_string"], args["new_string"]))
        if block["name"] == "write":
            assert args["file_path"] == NEW_TEST
            test.write_text(args["content"])
        result = {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}
        messages.append({"role": "user", "content": [result]})

    for call_id in ("glob-1", "read-1", "edit-1", "write-1"):
        apply_step(call_id)
    assert _next_block(messages)["type"] == "text"
    regression = test.read_bytes()
    red = host_tests(project, tmp_path / "out", "first")
    assert (red["failed"], red["passed"], red["errors"]) == (1, 3, 0)
    marker = "ForgeCode host verification for attempt 1"
    feedback = {"role": "user", "content": marker + "\n" + red["preview"]}
    assert _next_block([*messages, {"role": "user", "content": marker}])["type"] == "text"
    assert _next_block([*messages, {**feedback, "role": "assistant"}])["type"] == "text"
    assert _next_block([first, feedback, *messages[1:]])["type"] == "text"
    messages.append(feedback)
    apply_step("read-2")
    apply_step("edit-2")
    assert _next_block(messages)["type"] == "text"
    assert test.read_bytes() == regression
    green = host_tests(project, tmp_path / "out", "second")
    assert (green["exit_code"], green["passed"]) == (0, 4)
