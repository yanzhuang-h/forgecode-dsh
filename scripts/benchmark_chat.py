"""Time chat's second turn with a local model and the real SDK.

From an installed checkout, run: python scripts/benchmark_chat.py
"""

import io
import json
import os
import platform
from contextlib import redirect_stdout
from importlib.metadata import version
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch
from urllib.parse import urlsplit

from deepseek_harness import DeepSeekHarness

from forgecode_dsh import chat, fixture, runtime

FIRST = "Remember sample-473."
SECOND = "Recall the sample."
ANSWER = "fixed-local-response"


def measure(endpoint: str, reopen: bool) -> float:
    """Each trial owns a fresh workspace, one untimed turn and a timed follow-up."""
    if urlsplit(endpoint).hostname != "127.0.0.1":
        raise ValueError("Only the loopback fixture is allowed.")
    prompts = iter([FIRST, ":quit", SECOND, ":quit"] if reopen else [FIRST, SECOND, ":quit"])
    start = stop = None
    history_ok = False
    launches = 0

    def read_input(_prompt):
        nonlocal start, stop
        if start is not None:
            stop = perf_counter_ns()  # Next CLI prompt, before shutdown.
        command = next(prompts)
        if command == SECOND:
            start = perf_counter_ns()
        return command

    def reply(messages):
        nonlocal history_ok
        if len(messages) >= 3:
            expected = [("user", FIRST), ("assistant", ANSWER), ("user", SECOND)]
            history_ok = all(
                message["role"] == role and text in json.dumps(message["content"])
                for message, (role, text) in zip(messages[-3:], expected, strict=True)
            )
        return {"type": "text", "text": ANSWER}

    def launch(**kwargs):
        nonlocal launches
        launches += 1
        kwargs.update(base_url=endpoint, api_key="local-only")
        return DeepSeekHarness(**kwargs)

    with (
        TemporaryDirectory(prefix="fc-bench-") as tmp,
        patch.dict(
            os.environ, {"XDG_STATE_HOME": tmp, "DEEPSEEK_API_KEY": "local-only"}, clear=True
        ),
        patch.object(runtime, "DeepSeekHarness", launch),
        patch.object(fixture, "_next_block", reply),
        patch("builtins.input", read_input),
        redirect_stdout(io.StringIO()),
    ):
        chat.chat(timeout=30)
        (root,) = (Path(tmp) / "forgecode-dsh").iterdir()
        if reopen:
            chat.chat(resume=root.name, timeout=30)
        turns = (root / "turns.jsonl").read_text(encoding="utf-8").splitlines()
        if len(turns) != 2 or not history_ok or launches != (2 if reopen else 1):
            raise RuntimeError(
                "Expected two turns with shared history and the specified lifecycle."
            )
        expected_modes = ["start", "resume" if reopen else "reuse"]
        for line, mode in zip(turns, expected_modes, strict=True):
            row = json.loads(line)
            if row["runtime_mode"] != mode:
                raise RuntimeError("Unexpected runtime lifecycle.")
            if row["finish_reason"] != "completed" or row["metrics"]["tool_calls"]:
                raise RuntimeError("Expected a completed text-only turn.")
        if start is None or stop is None:
            raise RuntimeError("Missing second-turn timing boundary.")
        return (stop - start) / 1_000_000


def main():
    pairs = []
    with fixture.scripted_model() as url:
        for i in range(4):
            order = ["reuse", "resume"] if i % 2 == 0 else ["resume", "reuse"]
            pairs.append({name: measure(url, reopen=name == "resume") for name in order})
    report = {
        "python": platform.python_version(),
        "versions": {
            name: version(name)
            for name in ("forgecode-dsh", "deepseek-harness-sdk", "deepseek-harness-runtime-bin")
        },
        "model": "loopback, fixed response, no tools",
        "measurement": "second input to next prompt, excluding prior shutdown",
        "pairs_ms": pairs,
        "median_ms": {name: median(pair[name] for pair in pairs) for name in ("reuse", "resume")},
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
