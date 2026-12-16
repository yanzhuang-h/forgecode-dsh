"""Offline repair exercise. Only the model decisions are scripted."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

TASK = (
    "Fix test_read_not_found. Count failed calls that started as executions, "
    "and add a regression test for a mix of successful and failed calls."
)
TARGET = "agent_metrics/calculator.py"
NEW_TEST = "tests/test_mixed_calls.py"
REASONS = {
    "edit": "Correct the execution count in the demo calculator.",
    "write": "Add a mixed-outcome regression test to the demo project.",
}

_BUG = """        if call["is_error"]:
            continue
        executions += int(call["started"])
        successes += 1"""
# The retry demo first counts every request, including cancellations.
_PARTIAL = """        executions += 1
        if not call["is_error"]:
            successes += 1"""
_FIX = """        if call["started"]:
            executions += 1
            if not call["is_error"]:
                successes += 1"""

_CALCULATOR = f'''def summarize(calls: list[dict]) -> tuple[int, int, int]:
    """Return the number of requested, started and successful calls."""
    executions = 0
    successes = 0
    for call in calls:
{_BUG}
    return len(calls), executions, successes
'''

_TEST_IMPORT = "from agent_metrics.calculator import summarize\n\n\n"
_TESTS = (
    _TEST_IMPORT
    + """def test_read_ok():
    assert summarize([{"started": True, "is_error": False}]) == (1, 1, 1)


def test_cancelled_before_dispatch():
    assert summarize([{"started": False, "is_error": True}]) == (1, 0, 0)


def test_read_not_found():
    assert summarize([{"started": True, "is_error": True}]) == (1, 1, 0)
"""
)

_REGRESSION = (
    _TEST_IMPORT
    + """def test_mixed_calls():
    ok = {"started": True, "is_error": False}
    failed = {"started": True, "is_error": True}
    assert summarize([ok, failed]) == (2, 2, 1)
"""
)

_ACCEPTANCE = (
    _TEST_IMPORT
    + """def test_empty_turn():
    assert summarize([]) == (0, 0, 0)


def test_repeated_failures():
    failed = {"started": True, "is_error": True}
    assert summarize([failed, failed]) == (2, 2, 0)


def test_success_failure_and_cancellation():
    calls = [
        {"started": True, "is_error": True},
        {"started": False, "is_error": True},
        {"started": True, "is_error": False},
    ]
    assert summarize(calls) == (3, 2, 1)
"""
)


def create_fixture(project: Path, acceptance: Path) -> None:
    """Populate two empty, disjoint directories owned by the demo runner."""
    project, acceptance = project.resolve(), acceptance.resolve()
    if project.is_relative_to(acceptance) or acceptance.is_relative_to(project):
        raise ValueError("The acceptance directory must be separate from the project.")
    if any(project.iterdir()) or any(acceptance.iterdir()):
        raise ValueError("The fixture requires empty directories.")
    (project / "agent_metrics").mkdir()
    (project / "tests").mkdir()
    (project / "agent_metrics/__init__.py").touch()
    (project / TARGET).write_text(_CALCULATOR, encoding="utf-8")
    (project / "tests/test_calculator.py").write_text(_TESTS, encoding="utf-8")
    (acceptance / "test_metrics.py").write_text(_ACCEPTANCE, encoding="utf-8")


def _history(messages):
    """Pair each user prompt with the number of preceding tool results."""
    prompts, results = [], []
    for message in messages:
        if message.get("role") != "user":
            continue
        content = message["content"]
        if isinstance(content, str):
            prompts.append((len(results), content))
            continue
        tools = [block for block in content if block.get("type") == "tool_result"]
        if tools:
            results.extend(tools)
            continue
        # dsh appends system reminders to the user prompt as separate blocks.
        if content and content[0].get("type") == "text":
            prompts.append((len(results), content[0]["text"]))
    return prompts, results


def _next_block(messages: list[dict]) -> dict:
    """Derive progress from the request so a retried POST repeats the same decision."""
    prompts, results = _history(messages)
    retry = bool(
        prompts
        and prompts[0][0] == 0
        and "ForgeCode demo scenario: retry" in prompts[0][1].splitlines()
    )
    steps = [
        ("glob-1", {"pattern": "calculator.py"}),
        ("read-1", {"file_path": TARGET}),
        (
            "edit-1",
            {"file_path": TARGET, "old_string": _BUG, "new_string": _PARTIAL if retry else _FIX},
        ),
        ("write-1", {"file_path": NEW_TEST, "content": _REGRESSION}),
    ]
    if retry and len(prompts) > 1:
        count, feedback = prompts[1]
        evidence = (
            "ForgeCode host verification for attempt 1",
            "FAILED tests/test_calculator.py::test_cancelled_before_dispatch",
            "assert (1, 1, 0) == (1, 0, 0)",
        )
        if len(prompts) != 2 or count != len(steps) or not all(s in feedback for s in evidence):
            return {"type": "text", "text": "Stopped without the expected host test evidence."}
        steps.extend(
            [
                ("read-2", {"file_path": TARGET}),
                ("edit-2", {"file_path": TARGET, "old_string": _PARTIAL, "new_string": _FIX}),
            ]
        )
    expected = [call_id for call_id, _ in steps[: len(results)]]
    if [b.get("tool_use_id") for b in results] != expected:
        return {"type": "text", "text": "Stopped due to unexpected tool history."}
    for name, result in zip(expected, results):
        if result.get("is_error"):
            return {"type": "text", "text": f"Stopped after {name} failed or was denied."}
    if len(results) == len(steps):
        return {"type": "text", "text": "Updated the counter and added a regression test."}
    call_id, arguments = steps[len(results)]
    tool = call_id.split("-")[0]
    if tool in REASONS:
        arguments.update(sandbox_permissions="workspace-write", justification=REASONS[tool])
    return {"type": "tool_use", "name": tool, "id": call_id, "input": arguments}


def _events(model: str, block: dict) -> Iterator[dict]:
    stop = "tool_use" if block["type"] == "tool_use" else "end_turn"
    yield {
        "type": "message_start",
        "message": {
            "id": "local-demo",
            "model": model,
            "role": "assistant",
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
    yield {"type": "content_block_start", "index": 0, "content_block": block}
    yield {"type": "content_block_stop", "index": 0}
    yield {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 0}}
    yield {"type": "message_stop"}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != "/v1/messages":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4 * 1024 * 1024:
                raise ValueError
            request = json.loads(self.rfile.read(length))
            block = (self.server.block_handler or _next_block)(request["messages"])
        except (KeyError, AttributeError, TypeError, ValueError):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in _events(request.get("model", "local-demo"), block):
            frame = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"
            self.wfile.write(frame.encode("utf-8"))


@contextmanager
def scripted_model(*, block_handler=None) -> Iterator[str]:
    """Serve a deterministic Messages endpoint for the synthetic demo only."""
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        server.block_handler = block_handler
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()
