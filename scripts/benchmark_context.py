"""Compare real dsh tool results received by a scripted loopback model.

Run from an installed checkout: python scripts/benchmark_context.py [--out NEW_DIR]
Only synthetic projects are created. No provider credentials are needed.
"""

import argparse
import hashlib
import json
import re
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from forgecode_dsh import fixture, workflow
from forgecode_dsh.preview import estimate

LIMIT = 256
BROAD = [
    ("glob-1", {"pattern": "**/*.py"}),
    ("grep-1", {"pattern": "executions", "output_mode": "content"}),
    ("read-1", {"file_path": fixture.TARGET}),
]


def _large_project(project, acceptance):
    fixture.create_fixture(project, acceptance)
    target = project / fixture.TARGET
    # Put the fault outside a first/last window. No padding code is executed.
    padding = "".join(f"# shard {i:03d}: historical executions counter\n" for i in range(90))
    target.write_text(padding + target.read_text() + "\n" + padding)
    for i in range(70):
        (target.parent / f"historical_calculator_{i:03d}.py").write_text("# synthetic\n")


def _text(block):
    raw = block["content"]
    if isinstance(raw, str):
        return raw
    return "".join(part["text"] for part in raw if part["type"] == "text")


def _has_fault(content):
    code = re.sub(r"(?m)^\s*\d+: ", "", content)
    return fixture._BUG in code


class Probe:
    """Use a known fix only after finding the fault in an actual read result."""

    def __init__(self):
        self.results = {}
        self.requests = 0
        self.history_estimate = 0

    def __call__(self, messages):
        self.requests += 1
        _, blocks = fixture._history(messages)
        for block in blocks:
            if block.get("is_error"):
                return {"type": "text", "text": "Unexpected tool failure."}
            name = block["tool_use_id"]
            content = _text(block)
            self.results[name] = content
            if name.startswith(("glob-", "grep-", "read-")):
                self.history_estimate += estimate(content)
        if len(blocks) < len(BROAD):
            call, args = BROAD[len(blocks)]
        elif not _has_fault(self.results["read-1"]) and "grep-2" not in self.results:
            call, args = "grep-2", {"pattern": "^def summarize", "output_mode": "content"}
        elif "grep-2" in self.results and "read-2" not in self.results:
            match = re.search(r"Line (\d+): def summarize", self.results["grep-2"])
            if not match:
                return {"type": "text", "text": "No matching line."}
            call = "read-2"
            args = {"file_path": fixture.TARGET, "offset": int(match[1]), "limit": 14}
        elif not _has_fault(self.results.get("read-2", self.results["read-1"])):
            return {"type": "text", "text": "Missing the source evidence."}
        elif "edit-1" not in self.results:
            call = "edit-1"
            args = {
                "file_path": fixture.TARGET,
                "old_string": fixture._BUG,
                "new_string": fixture._FIX,
                "sandbox_permissions": "workspace-write",
                "justification": fixture.REASONS["edit"],
            }
        elif "write-1" not in self.results:
            call = "write-1"
            args = {
                "file_path": fixture.NEW_TEST,
                "content": fixture._REGRESSION,
                "sandbox_permissions": "workspace-write",
                "justification": fixture.REASONS["write"],
            }
        else:
            return {"type": "text", "text": "Ready for host validation."}
        return {"type": "tool_use", "name": call.split("-")[0], "id": call, "input": args}


def measure(root, limit):
    probe = Probe()
    with (
        patch.object(workflow, "create_fixture", _large_project),
        patch.object(fixture, "_next_block", probe),
    ):
        report = workflow.execute(root, tool_budget=limit, timeout=45)
    if not report["accepted"] or "write-1" not in probe.results:
        raise RuntimeError(f"Repair did not pass verification: {report['status']}")
    sizes = {
        name: estimate(value)
        for name, value in probe.results.items()
        if name.startswith(("glob-", "grep-", "read-"))
    }
    if limit and any(n > limit for n in sizes.values()):
        raise RuntimeError("A model-visible result exceeded the selected tool limit.")
    return {
        "tool_budget": limit,
        "estimated_by_result": sizes,
        "estimated_once": sum(sizes.values()),
        "estimated_including_repeated_history": probe.history_estimate,
        "fault_in_first_read": _has_fault(probe.results["read-1"]),
        "fault_in_last_read": _has_fault(probe.results.get("read-2", probe.results["read-1"])),
        "tool_results_including_changes": len(probe.results),
        "loopback_requests": probe.requests,
        "before_failed": report["before"]["failed"],
        "after_passed": report["after"]["passed"],
        "acceptance_passed": report["acceptance"]["passed"],
        "regression_red": report["regression_before"]["failed"],
        "regression_green": report["regression_after"]["passed"],
        "patch_sha256": hashlib.sha256((root / "changes.patch").read_bytes()).hexdigest(),
    }


def compare(root):
    native = measure(root / "native", 0)
    bounded = measure(root / "bounded", LIMIT)
    if native["patch_sha256"] != bounded["patch_sha256"]:
        raise RuntimeError("The repairs produced different patches.")
    if not native["fault_in_first_read"] or bounded["fault_in_first_read"]:
        raise RuntimeError("The expected loss of evidence was not reproduced.")
    return {
        "sdk": version("deepseek-harness-sdk"),
        "scope": "Scripted decisions. Estimates count glob/grep/read result text only.",
        "native": native,
        "bounded": bounded,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Keep both demo runs in a new directory")
    args = parser.parse_args()
    if args.out:
        args.out.mkdir(mode=0o700, parents=True, exist_ok=False)
        report = compare(args.out)
        (args.out / "comparison.json").write_text(json.dumps(report, indent=2) + "\n")
    else:
        with TemporaryDirectory(prefix="forgecode-budget-") as tmp:
            report = compare(Path(tmp))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
