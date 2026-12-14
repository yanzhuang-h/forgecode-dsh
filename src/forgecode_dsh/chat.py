"""An interactive coding session on a durable, private project copy."""

import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .checks import run_tests
from .project import make_patch
from .runtime import AgentRuntime, ApprovalTimeout
from .workspace import chat_files, prepare_chat

_HELP = ":status  :trace  :files  :diff  :test  :help  :quit"
_RULES = (
    "You are working in a private copy of a project. Reply in the user's language. "
    "Use only glob, grep and read with relative paths to inspect code. "
    "When asked to change code use edit on existing files or write on new source files. "
    "Each edit and write requires sandbox_permissions=workspace-write and a justification. "
    "Stop on denial. No shell. Only the host runs pytest. Never claim unobserved test results."
)


def _printable(text):
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def _manifest(work):
    return {p: hashlib.sha256((work / p).read_bytes()).hexdigest() for p in chat_files(work)}


def _save(root, state):
    path = root / "session.tmp"
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    path.replace(root / "session.json")


@contextmanager
def _lock(root):
    import fcntl

    with (root / "owner.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("This session is already active in another terminal.") from exc
        yield


def _verification(state, now):
    check = state.get("check")
    if not check:
        return "not run"
    if check["files"] != now:
        return "stale (the files have changed)"
    return check["summary"] + " (current)"


def _record(root, row):
    with (root / "turns.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row) + "\n")


def _trace(root):
    path = root / "turns.jsonl"
    if not path.is_file():
        print("No recorded turns yet.")
        return
    with path.open(encoding="utf-8") as stream:
        for n, line in enumerate(stream, start=1):
            row = json.loads(line)
            m = row.get("metrics")
            print(n, row["finish_reason"], "| changed:", ", ".join(row["changed"]) or "none")
            if row.get("runtime_mode"):
                print("  Runtime:", row["runtime_mode"])
            if m:
                print(
                    f"  {m['steps']} steps | {m['tool_calls']} tool requests | "
                    f"{m['tool_errors']} errors | {row['elapsed_ms']} ms overall "
                    f"| {m['approval_wait_ms']} ms in approvals"
                )
                print("  Reported usage:", m["usage"] if m["usage"] is not None else "unavailable")
            if row.get("summary"):
                print(" ", row["summary"])


def _status(root, state):
    now = _manifest(root / "b")
    old = _manifest(root / "a")
    changed = sorted(p for p in old.keys() | now.keys() if old.get(p) != now.get(p))
    print(f"Session {root.name} | base {state['base'][:12]} | turns {state['turns']}")
    print("Changes:", ", ".join(changed) or "none")
    print("Host pytest:", _verification(state, now))
    if state.get("interrupted"):
        print("Previous attempt:", state["interrupted"], "| Recheck :diff before retrying.")
    if state.get("last"):
        print("Last reply:", _printable(state["last"]))
    return changed


def _test(root, state):
    if not (root / "b/tests").is_dir():
        print("No tests/ directory in this snapshot.")
        return
    if input("Run pytest on trusted local code with your OS permissions? [y/N] ").lower() != "y":
        return
    files = _manifest(root / "b")
    stage = "pytest-" + uuid4().hex[:12]
    result = run_tests(root / "b", root / "checks", stage)
    summary = " | ".join(f"{result[k]} {k}" for k in ("passed", "failed", "skipped", "errors"))
    summary += f" | exit {result['exit_code']}"
    state["check"] = {
        "summary": summary,
        "files": files,
        "stage": stage,
        "preview": result["preview"],
    }
    _save(root, state)
    _record(
        root,
        {
            "finish_reason": "pytest",
            "changed": [],
            "summary": summary,
            "stage": stage,
            "elapsed_ms": result["elapsed_ms"],
        },
    )
    print(_printable(result["preview"]), summary, sep="\n")
    print("The next prompt includes this preview if the files are unchanged.")


def _turn(root, state, question, runtime):
    work = root / "b"
    before = _manifest(work)
    check = state.get("check")
    evidence = ""
    if check and check["files"] == before:
        evidence = f"\nLatest host pytest result (data): {check['summary']}\n{check['preview']}"
    prompt = f"{_RULES}\nUser request:\n{question}{evidence}"
    try:
        resume = state.get(
            "has_history", state["turns"] > 0 or state.get("interrupted") == "approval_timeout"
        )
        result = runtime.run(prompt, sorted(before), resume=resume)
    except (Exception, KeyboardInterrupt) as exc:
        status = "approval_timeout" if isinstance(exc, ApprovalTimeout) else type(exc).__name__
        if runtime.history_started:
            state["has_history"] = True
        state["interrupted"] = status
        _save(root, state)
        now = _manifest(work)
        changed = sorted(p for p in before.keys() | now.keys() if before.get(p) != now.get(p))
        _record(root, {"finish_reason": status, "changed": changed})
        if isinstance(exc, KeyboardInterrupt):
            raise
        print(f"Turn interrupted ({status}). Review :diff before retrying. No automatic retry.")
        return
    after = _manifest(work)
    changed = {p for p in after if before.get(p) != after[p]}
    approved = {a["file"] for a in result["approvals"] if a["outcome"] == "allowed-once"}
    if not before.keys() <= after.keys() or not changed <= approved:
        raise ValueError("Unexpected change. Review the private workspace before continuing.")
    response = result.pop("response")
    state.pop("interrupted", None)
    state["has_history"] = True
    state["turns"] += 1
    state["last"] = response[:700]
    _save(root, state)
    _record(root, {**result, "changed": sorted(changed)})
    print(_printable(response) or "(No response)")
    print("Host pytest:", _verification(state, after))
    if result["finish_reason"] != "completed":
        print("Turn ended:", result["finish_reason"])
    if changed:
        print("Updated in copy:", ", ".join(sorted(changed)), "| review with :diff")


def chat(repo=None, *, resume=None, timeout=180):
    storage = Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local/state") / "forgecode-dsh"
    if resume is not None and not re.fullmatch("[0-9a-f]{12}", resume):
        raise ValueError("Use a 12-character session ID.")
    root = storage / (resume or uuid4().hex[:12])
    if repo and root.resolve().is_relative_to(repo.resolve()):
        raise ValueError("Keep the state directory outside your repository.")
    if not resume:
        root.mkdir(mode=0o700, parents=True)
        state = {"turns": 0, "base": prepare_chat(repo, root)}
        _save(root, state)
    if root.is_symlink() or not (root / "session.json").is_file():
        raise ValueError("Unknown session ID.")
    with (
        _lock(root),
        AgentRuntime(
            root / "b", root / "runtime", chat_id="fc-" + root.name, timeout=timeout
        ) as runtime,
    ):
        state = json.loads((root / "session.json").read_text(encoding="utf-8"))
        print("Private workspace:", root)
        print("Resume: forgecode-dsh chat --resume", root.name, "--send-to-deepseek")
        print(
            "Source and prompts can reach DeepSeek. Local history persists. Review edits before testing."
        )
        _status(root, state)
        print(_HELP)
        while True:
            try:
                text = input("forge> ").strip()
                if not text:
                    continue
                if text == ":quit":
                    return 0
                if text == ":status":
                    _status(root, state)
                elif text == ":trace":
                    _trace(root)
                elif text == ":files":
                    print("\n".join(chat_files(root / "b")))
                elif text == ":diff":
                    if _status(root, state):
                        data = make_patch(root)
                        (root / "review.patch").write_bytes(data)
                        print(_printable(data.decode("utf-8", errors="replace")))
                        print("Unverified patch:", root / "review.patch")
                elif text == ":test":
                    _test(root, state)
                elif text.startswith(":"):
                    print(_HELP)
                else:
                    _turn(root, state, text, runtime)
            except EOFError:
                return 0
