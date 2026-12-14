"""Exercise real dsh approvals across turns using only a local Messages endpoint."""

import json
import os
import pty
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from forgecode_dsh import chat, fixture, runtime


@pytest.mark.integration
def test_persistent_chat(tmp_path):
    # A leaked worker blocked on next_request() must not hang the pytest process.
    subprocess.run([sys.executable, "-B", __file__, str(tmp_path)], check=True, timeout=60)


def _exercise(tmp_path, patch):
    patch.setenv("XDG_STATE_HOME", str(tmp_path))
    patch.setenv("DEEPSEEK_API_KEY", "local-only")
    processes, resumes, restored, reads = set(), [], [], []
    calls = {"write-1": "VALUE = 1", "write-2": "VALUE = 2", "read-1": None, "read-2": None}

    class LocalHarness(runtime.DeepSeekHarness):
        def __init__(self, **kwargs):
            kwargs.update(base_url=url, api_key="local-only")
            super().__init__(**kwargs)

        def start(self):
            super().start()
            processes.add(self.client._proc)

        def resume_session(self, session_id, options=None):
            resumes.append(session_id)
            return super().resume_session(session_id, options)

    def reply(messages):
        last = json.dumps(messages[-1])
        if "try read-2" in last:
            restored.append(json.dumps(messages))
        if "tool_result" in last and "VALUE = 2" in last:
            reads.append(messages[-1])
        for call_id, content in calls.items():
            if f"try {call_id}" in last:
                args = {"file_path": "note.py"}
                if content:
                    args.update(
                        content=content,
                        sandbox_permissions="workspace-write",
                        justification="Create note.",
                    )
                return {
                    "type": "tool_use",
                    "name": call_id.split("-")[0],
                    "id": call_id,
                    "input": args,
                }
        return {"type": "text", "text": "done"}

    lines = iter(
        [
            "idle-472",
            "try write-1",
            "try write-2",
            "try read-1",
            ":quit",
            "try read-2",
            "last turn",
            ":quit",
        ]
    )
    patch.setattr("builtins.input", lambda _: next(lines))
    patch.setattr(fixture, "_next_block", reply)
    patch.setattr(runtime, "DeepSeekHarness", LocalHarness)

    def assert_stopped():
        assert all(p.poll() is not None for p in processes)
        assert not [t for t in threading.enumerate() if t.name.startswith("forgecode")]

    master, slave = pty.openpty()
    with (
        os.fdopen(master, "wb", buffering=0) as answers,
        os.fdopen(slave) as tty,
        fixture.scripted_model() as url,
    ):
        patch.setattr(sys, "stdin", tty)
        answers.write(b"n\ny\n")
        assert chat.chat(timeout=15) == 0
        assert len(processes) == 1 and not resumes
        assert_stopped()
        (root,) = (tmp_path / "forgecode-dsh").iterdir()
        assert chat.chat(resume=root.name, timeout=15) == 0

    assert len(processes) == 2 and resumes == ["fc-" + root.name]
    assert_stopped()
    assert len(reads) == 2
    assert any("idle-472" in history and "try read-1" in history for history in restored)
    assert (root / "b/note.py").read_text().strip() == "VALUE = 2"
    assert json.loads((root / "session.json").read_text())["turns"] == 6
    timeline = (root / "turns.jsonl").read_text()
    assert "VALUE =" not in timeline
    rows = [json.loads(line) for line in timeline.splitlines()]
    assert all(r["finish_reason"] == "completed" for r in rows)
    assert [r["runtime_mode"] for r in rows] == [
        "start",
        "reuse",
        "reuse",
        "reuse",
        "resume",
        "reuse",
    ]
    assert [r["changed"] for r in rows] == [[], [], ["note.py"], [], [], []]
    assert [[(a["call_id"], a["outcome"]) for a in r["approvals"]] for r in rows] == [
        [],
        [("write-1", "rejected")],
        [("write-2", "allowed-once")],
        [],
        [],
        [],
    ]
    assert [
        [(e["call_id"], e["error"]) for e in r["events"] if e["type"] == "tool/result"]
        for r in rows
    ] == [
        [],
        [("write-1", True)],
        [("write-2", False)],
        [("read-1", False)],
        [("read-2", False)],
        [],
    ]


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch:
        _exercise(Path(sys.argv[1]), patch)
