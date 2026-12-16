"""An interactive coding session on a durable, private project copy."""

import hashlib
import json
import re
from contextlib import contextmanager
from uuid import uuid4

from .checkout import inspect_repo
from .checks import run_tests
from .context import DEFAULT_BUDGET, ContextError, compose, validate_budgets
from .memory import MemoryStore, project_id
from .project import make_patch, uses_src_layout
from .runtime import AgentRuntime, ApprovalTimeout
from .sessions import session_metadata, storage
from .state_io import check_private
from .trace import chat_trace
from .workspace import chat_files, prepare_chat

_HELP = """Local commands do not call the model.
  :files         List files in the private copy.
  :status        Check changes, the last reply and test freshness.
  :diff          Review changes and export a draft review.patch if files changed.
  :test          Run pytest after confirmation. Prompts can include its output.
  :trace         Inspect turns, approvals and reported usage.
  :memory        List project note keys and your pending selection (repos only).
  :use KEY       Attach a project note to your next prompt.
  :clear-memory  Clear pending notes. Earlier prompts remain in history.
  :help          Show this guide.
  :quit          Keep this session. Find its ID with forgecode-dsh sessions."""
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
    if (root / "trace.json").is_file():
        print("Timeline:", root / "trace.json")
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


def _archive_patch(root):
    patch = root / "review.patch"
    if patch.is_symlink() or patch.is_file():
        saved = root / f"review-stale-{uuid4().hex[:12]}.patch"
        patch.rename(saved)
        print("Previous patch retired. Saved as:", saved)


def _review(root, changed, *, export=False):
    """Check pre-existing exports on resume, including sessions from older versions."""
    patch = root / "review.patch"
    if not changed or patch.is_symlink():
        _archive_patch(root)
    if not changed or (not export and not patch.is_file()):
        return
    try:
        data = make_patch(root)
        current = (
            patch.is_file() and patch.stat().st_size == len(data) and patch.read_bytes() == data
        )
    except (Exception, KeyboardInterrupt):
        _archive_patch(root)
        raise
    if not current:
        _archive_patch(root)
    if not export:
        return
    if not current:
        temp = root / f".review-{uuid4().hex}.tmp"
        try:
            temp.write_bytes(data)
            temp.replace(patch)
        finally:
            temp.unlink(missing_ok=True)
    print(_printable(data.decode("utf-8", errors="replace")))
    print("Unverified patch:", patch)


def _status(root, state, *, export=False):
    try:
        now = _manifest(root / "b")
        old = _manifest(root / "a")
    except (OSError, ValueError):
        _archive_patch(root)
        raise
    changed = sorted(p for p in old.keys() | now.keys() if old.get(p) != now.get(p))
    print(f"Session {root.name} | base {state['base'][:12]} | turns {state['turns']}")
    if state.get("working_tree"):
        print("Working tree snapshot of eligible HEAD files. New and untracked files excluded.")
    elif state["base"] != "sample":
        print("Committed HEAD snapshot. Uncommitted changes excluded.")
    if "tracked_changes" in state:
        print(
            f"At session start | tracked changes={state['tracked_changes']} | "
            f"untracked={state['untracked']} | use :files to inspect the copy"
        )
    print("Changes:", ", ".join(changed) or "none")
    print("Host pytest:", _verification(state, now))
    if state.get("interrupted"):
        print("Previous attempt:", state["interrupted"], "| Recheck :diff before retrying.")
    if state.get("last"):
        print("Last reply:", _printable(state["last"]))
    _review(root, changed, export=export)
    return changed


def _test(root, state):
    if not (root / "b/tests").is_dir():
        print("No tests/ directory in this snapshot.")
        return
    if input("Run pytest on trusted local code with your OS permissions? [y/N] ").lower() != "y":
        return
    files = _manifest(root / "b")
    stage = "pytest-" + uuid4().hex[:12]
    trace = chat_trace(root)
    try:
        result = trace.pytest(
            "chat",
            len(trace.attempts),
            run_tests,
            root / "b",
            root / "checks",
            stage,
            src_layout=state.get("src_layout", False),
        )
    finally:
        trace.save(trace.spans[-1]["status"] if trace.spans else "error")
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


def _after_turn(root, before):
    # An interrupted turn may already have written files. Retire an obsolete
    # export even if the resulting workspace cannot be validated.
    after = None
    try:
        after = _manifest(root / "b")
        return after
    finally:
        if after != before:
            _archive_patch(root)


def _turn(
    root,
    state,
    question,
    runtime,
    *,
    memory_keys=(),
    context_budget=DEFAULT_BUDGET,
    tool_budget=0,
):
    work = root / "b"
    before = _manifest(work)
    check = state.get("check")
    current = check and check["files"] == before
    context = compose(
        f"{_RULES}\nUser request:\n{question}",
        evidence=check["preview"] if current else "",
        label=f"Latest host pytest result (data): {check['summary']}" if current else "",
        project=state.get("project_id"),
        keys=memory_keys,
        budget=context_budget,
        tool_budget=tool_budget,
    )
    trace = chat_trace(root)
    attempt = {"status": "running"}
    trace.attempts.append(attempt)
    trace.context(len(trace.attempts), context.stats)
    try:
        resume = state.get(
            "has_history", state["turns"] > 0 or state.get("interrupted") == "approval_timeout"
        )
        with trace.measure("agent", "turn", len(trace.attempts), runtime=runtime) as turn:
            result = runtime.run(context.prompt, sorted(before), resume=resume)
            if result["finish_reason"] != "completed":
                turn["status"] = "incomplete"
    except (Exception, KeyboardInterrupt) as exc:
        attempt["status"] = (
            "interrupted"
            if isinstance(exc, KeyboardInterrupt)
            else "approval_timeout"
            if isinstance(exc, ApprovalTimeout)
            else "runtime_timeout"
            if isinstance(exc, TimeoutError)
            else "runtime_error"
        )
        trace.save(attempt["status"])
        status = "approval_timeout" if isinstance(exc, ApprovalTimeout) else type(exc).__name__
        if runtime.history_started:
            state["has_history"] = True
        state["interrupted"] = status
        try:
            _save(root, state)
        finally:
            now = _after_turn(root, before)
        changed = sorted(p for p in before.keys() | now.keys() if before.get(p) != now.get(p))
        _record(root, {"finish_reason": status, "changed": changed})
        if isinstance(exc, KeyboardInterrupt):
            raise
        print(f"Turn interrupted ({status}). Review :diff before retrying. No automatic retry.")
        return
    try:
        with trace.measure("host", "review", len(trace.attempts)):
            after = _after_turn(root, before)
            changed = {p for p in after if before.get(p) != after[p]}
            approved = {a["file"] for a in result["approvals"] if a["outcome"] == "allowed-once"}
            if not before.keys() <= after.keys() or not changed <= approved:
                raise ValueError(
                    "Unexpected change. Review the private workspace before continuing."
                )
    except (OSError, ValueError):
        attempt["status"] = "scope_violation"
        trace.save(attempt["status"])
        raise
    attempt["changed"] = len(changed)
    attempt["status"] = "completed" if result["finish_reason"] == "completed" else "turn_incomplete"
    trace.save(attempt["status"])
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


def _memory_command(project, text, pending):
    if text == ":clear-memory":
        pending.clear()
        print("Pending selection cleared. Earlier prompts remain in session history.")
        return
    if not project:
        print("No memory for samples or legacy sessions. Start a new chat with --repo.")
        return
    try:
        keys = MemoryStore(project).list()
    except (OSError, ValueError):
        print("Cannot open local project memory.")
        return
    if text == ":memory":
        print("Local keys:", ", ".join(keys) or "none")
    else:
        key = text.removeprefix(":use ").strip()
        if key not in keys:
            print("Unknown key. See :memory.")
            return
        if key not in pending:
            pending.append(key)
    print("Next prompt only:", _printable(", ".join(pending)) or "none")


def chat(
    repo=None,
    *,
    resume=None,
    timeout=180,
    working_tree=False,
    memory_keys=(),
    context_budget=DEFAULT_BUDGET,
    tool_budget=0,
):
    validate_budgets(context_budget, tool_budget)
    if memory_keys and not (repo or resume):
        raise ValueError("Project memory requires --repo or a saved repository session.")
    if working_tree and (repo is None or resume is not None):
        raise ValueError("--working-tree requires a new session with --repo.")
    if resume is not None and repo is not None:
        raise ValueError("A saved session already has a snapshot. Omit --repo.")
    if resume is not None and not re.fullmatch("[0-9a-f]{12}", resume):
        raise ValueError("Use a 12-character session ID.")
    root = storage() / (resume or uuid4().hex[:12])
    if repo and root.resolve().is_relative_to(repo.resolve()):
        raise ValueError("Keep the state directory outside your repository.")
    if not resume:
        info = inspect_repo(repo) if repo is not None else None
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.mkdir(mode=0o700)
        check_private(root)
        state = {"turns": 0, "base": prepare_chat(repo, root, working_tree=working_tree)}
        if info is not None:
            if info["commit"] != state["base"]:
                raise ValueError("HEAD changed during snapshot creation. Start a new session.")
            state.update(
                project_id=project_id(repo),
                working_tree=working_tree,
                tracked_changes=info["tracked_changes"],
                untracked=info["untracked"],
                src_layout=uses_src_layout(repo, state["base"]),
            )
        _save(root, state)
    else:
        try:
            session_metadata(root)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError("Unknown session ID.") from None
    with (
        _lock(root),
        AgentRuntime(
            root / "b",
            root / "runtime",
            chat_id="fc-" + root.name,
            timeout=timeout,
            tool_budget=tool_budget,
        ) as runtime,
    ):
        state = json.loads((root / "session.json").read_text(encoding="utf-8"))
        project = state.get("project_id")
        pending = list(dict.fromkeys(memory_keys))
        if pending and not project:
            raise ValueError("This session has no project memory. Start a new chat with --repo.")
        print("Private workspace:", root)
        print("Resume: forgecode-dsh chat --resume", root.name, "--send-to-deepseek")
        print("Prompts, code and test output can reach DeepSeek. Charges may apply.")
        print("Local history persists. Each edit needs approval. Review :diff before :test.")
        if project:
            print("Selected notes reach DeepSeek and remain in history even after local removal.")
        if pending:
            print("Next prompt only:", _printable(", ".join(pending)))
        _status(root, state)
        if resume:
            print("Reopened the saved copy. No prompt resent. Check :diff before continuing.")
        elif repo is None:
            print("Try :test to reproduce test_read_not_found, then ask why it fails.")
        else:
            print("Use :files to check the snapshot before your first prompt.")
        print("Local commands include :status, :diff, :test and :quit. Type :help for more.")
        while True:
            try:
                text = input("forge> ").strip()
                if not text:
                    continue
                # Keep commands typed with a full-width colon local too.
                if text.startswith("："):
                    text = ":" + text[1:]
                if text == ":quit":
                    return 0
                if text == ":status":
                    _status(root, state)
                elif text == ":trace":
                    _trace(root)
                elif text == ":files":
                    print("\n".join(chat_files(root / "b")))
                elif text == ":diff":
                    _status(root, state, export=True)
                elif text == ":test":
                    _test(root, state)
                elif text in (":memory", ":clear-memory") or text.startswith(":use "):
                    _memory_command(project, text, pending)
                elif text == ":use":
                    print("Select a note with :use KEY. List keys with :memory.")
                elif text == ":help":
                    print(_HELP)
                elif text.startswith(":"):
                    print("Unknown command or extra arguments. Nothing sent. Type :help.")
                else:
                    try:
                        _turn(
                            root,
                            state,
                            text,
                            runtime,
                            memory_keys=pending,
                            context_budget=context_budget,
                            tool_budget=tool_budget,
                        )
                    except ContextError as exc:
                        print(f"Nothing sent. {exc} Use :clear-memory to reset the selection.")
                    else:
                        pending.clear()
            except EOFError:
                return 0
