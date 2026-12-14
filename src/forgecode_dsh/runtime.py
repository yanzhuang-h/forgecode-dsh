"""Own one dsh process per active chat or isolated repair."""

import json
import os
import select
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack
from importlib.metadata import version
from pathlib import Path
from threading import Condition
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from deepseek_harness import ApprovalRequestParams, DeepSeekHarness

from .fixture import REASONS, scripted_model
from .metrics import metrics
from .workspace import allowed_path

_PREFIX = "escalate sandbox to workspace-write: "


class ApprovalTimeout(TimeoutError):
    """No approval arrived before the turn deadline."""


def _decide(p, session_id, args, automatic, deny, deadline):
    if (
        p.sessionId != session_id
        or p.toolName not in REASONS
        or not p.callId
        or not (p.reason or "").startswith(_PREFIX)
        or not args
    ):
        return "rejected"
    if automatic:
        matches = p.callId == f"{p.toolName}-1" and p.reason == _PREFIX + REASONS[p.toolName]
        return "allowed-once" if matches and deny != p.toolName else "rejected"

    if not sys.stdin.isatty():
        return "rejected"
    # Show the exact proposed edit, with control sequences escaped.
    print(f"\n{p.toolName} {json.dumps(args, ensure_ascii=True, indent=2)}", file=sys.stderr)
    print("Approve this change once? [y/N] ", end="", file=sys.stderr, flush=True)
    ready, _, _ = select.select([sys.stdin], [], [], max(0, deadline - monotonic()))
    if ready and sys.stdin.readline().strip().lower() == "y":
        return "allowed-once"
    return "rejected"


def _write_scope(home, sources, tests, new_test, chat):
    overlay = home / "scope.yml"
    overlay.write_text(
        json.dumps(
            [
                {
                    "insert": [
                        {
                            "id": "forgecode-scope",
                            "name": Path(__file__).with_name("guard.mjs").as_uri(),
                            "config": {
                                "chat": chat,
                                "sources": sources,
                                "tests": [*tests, new_test] if new_test else list(tests),
                                "newTest": new_test,
                            },
                        }
                    ]
                }
            ]
        ),
        encoding="utf-8",
    )


def _report(result, calls, approvals, demo):
    events = []
    for event in result.events:
        kind, data = event["type"], event.get("data", {})
        if kind not in ("tool/call", "tool/result"):
            continue
        msg = data.get("message", {})
        call_id = data.get("callId") or msg.get("toolCallId")
        row = {
            "type": kind,
            "call_id": call_id,
            "tool": calls.get(call_id, {}).get("name"),
            "time": event.get("time"),
            "step": data.get("step"),
        }
        if kind == "tool/result":
            row["error"] = bool(msg.get("isError") or data.get("error"))
        events.append(row)
    return {
        "metrics": metrics(result.events, approvals),
        "sdk": version("deepseek-harness-sdk"),
        "model": "local-script" if demo else "deepseek-flash",
        "finish_reason": result.finish_reason,
        "events": events,
        "approvals": approvals,
    }


class AgentRuntime(AbstractContextManager):
    """A sequential CLI session. Start lazily and never replay an interrupted input."""

    def __init__(
        self,
        work: Path,
        home: Path,
        *,
        timeout: float,
        chat_id: str | None = None,
        demo: bool = False,
        deny: str | None = None,
        interactive: bool = False,
    ):
        if chat_id and demo:
            raise ValueError("The scripted repair is not a chat model.")
        self.work = work
        self.home = home
        self.timeout = timeout
        self.chat = bool(chat_id)
        self.session_id = chat_id or ("fc-" + uuid4().hex)
        self.demo = demo
        self.automatic = demo and not interactive
        self.deny = deny
        self.history_started = False
        self._scope_files = set()
        self._stack = ExitStack()
        self._session = None
        self._request = None

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def close(self):
        # LIFO: close dsh to wake next_request(), then join both workers.
        self._session = None
        self._request = None
        try:
            self._stack.close()
        finally:
            self._client = self._pool = None

    def _start(self, sources, tests, new_test, resume):
        home = self.home
        home.mkdir(mode=0o700, exist_ok=self.chat)
        _write_scope(home, sources, tests, new_test, self.chat)
        self._scope_files = set(sources)
        endpoint = self._stack.enter_context(scripted_model()) if self.demo else None
        self._pool = self._stack.enter_context(
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="forgecode")
        )
        key = "local-demo-only" if self.demo else os.environ["DEEPSEEK_API_KEY"]
        env = {
            "PATH": os.defpath,
            "HOME": str(home),
            "TMPDIR": str(home),
            "DSH_PERMISSION_MODE": "read-only",
            "DSH_TELEMETRY_DISABLED": "1",
        }
        # The SDK inherits os.environ at Popen. Restore the CLI environment
        # before waiting for model output, running host commands or prompting.
        with patch.dict(os.environ, env, clear=True):
            harness = DeepSeekHarness(
                cwd=str(self.work),
                runtime_cwd=str(self.work),
                dsh_home=str(home / "dsh"),
                patches=(str(home / "scope.yml"),),
                provider="deepseek-official",
                model="smoke-model" if self.demo else "deepseek-flash",
                api_key=key,
                base_url=endpoint,
                approval_requests=True,
                request_timeout_seconds=self.timeout,
                shutdown_timeout_seconds=3,
            )
            self._stack.callback(harness.close)
            self._client = harness.client
            if resume:
                self._session = harness.resume_session(
                    self.session_id, {"permission_mode": "read-only"}
                )
            else:
                self._session = harness.start_session(self.session_id)

    def run(self, prompt: str, sources: list[str], *, resume=False, tests=(), new_test="") -> dict:
        start = monotonic()
        try:
            # The guard knows its initial scope plus successful writes. If files
            # were added or removed out of band, reload it from the host manifest.
            if self.chat and self._session is not None and self._scope_files != set(sources):
                self.close()
            mode = "reuse"
            if self._session is None:
                mode = "resume" if resume else "start"
                self._start(sources, tests, new_test, resume)
            elif self._request is not None and self._request.done():
                # A request that arrived between inputs has no current tool call.
                self._reject_late_request()
            result, calls, approvals = self._turn(prompt)
            report = _report(result, calls, approvals, self.demo)
            if self.chat:
                created = {
                    e["call_id"]
                    for e in report["events"]
                    if e["type"] == "tool/result" and e["tool"] == "write" and not e["error"]
                }
                self._scope_files.update(
                    a["file"]
                    for a in approvals
                    if a["call_id"] in created and a["outcome"] == "allowed-once"
                )
                report.update(response=result.final_response, runtime_mode=mode)
            report["elapsed_ms"] = round((monotonic() - start) * 1000)
            return report
        except BaseException:
            # Discard queues and session before the host inspects partial changes.
            self.close()
            raise

    def _reject_late_request(self):
        req = self._request.result()
        self._request = None
        if req.method == "approval/request":
            self._client.respond(req.id, {"outcome": "rejected"})
        else:
            self._client.respond_error(req.id, code=-32601, message="Unsupported request")

    def _turn(self, prompt):
        calls = {}
        observed = Condition()
        approvals = []

        def observe(note):
            if note.method != "session.event" or note.payload.get("sessionId") != self.session_id:
                return
            # dsh can persist an admitted input before its first approval.
            self.history_started = True
            event = note.payload.get("event", {})
            if event.get("type") == "tool/call":
                data = event["data"]
                if not self.demo:
                    print("Tool:", ascii(data["name"]), file=sys.stderr, flush=True)
                with observed:
                    calls[data["callId"]] = data
                    observed.notify_all()

        deadline = monotonic() + self.timeout
        turn = self._pool.submit(self._session.run, prompt, on_notification=observe)
        while True:
            # A pending reader belongs to the process. A second reader could
            # steal the next approval or occupy both workers between turns.
            if self._request is None:
                self._request = self._pool.submit(self._client.next_request)
            done, _ = wait(
                (turn, self._request),
                timeout=max(0, deadline - monotonic()),
                return_when=FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError("dsh turn exceeded its deadline")
            if turn in done:
                if self._request in done:
                    self._reject_late_request()
                return turn.result(), calls, approvals
            req = self._request.result()
            self._request = None
            if req.method != "approval/request":
                self._client.respond_error(req.id, code=-32601, message="Unsupported request")
                continue
            p = ApprovalRequestParams.model_validate(req.payload)
            # The notification and approval queues have independent consumers.
            with observed:
                if p.sessionId == self.session_id and p.callId:
                    observed.wait_for(
                        lambda: p.callId in calls, timeout=min(3, max(0, deadline - monotonic()))
                    )
                call = calls.get(p.callId, {})
            args = json.loads(call["arguments"]) if call.get("name") == p.toolName else None
            if self.chat and args:
                file = args.get("file_path", "")
                if not allowed_path(file) or (
                    p.toolName == "write" and (self.work / file).exists()
                ):
                    args = None
            waiting = monotonic()
            outcome = _decide(p, self.session_id, args, self.automatic, self.deny, deadline)
            if monotonic() >= deadline:
                raise ApprovalTimeout("Approval exceeded its deadline")
            if turn.done():
                outcome = "rejected"
            self._client.respond(req.id, {"outcome": outcome})
            approvals.append(
                {
                    "call_id": p.callId,
                    "tool": p.toolName,
                    "outcome": outcome,
                    "wait_ms": round((monotonic() - waiting) * 1000),
                    "file": (args or {}).get("file_path"),
                }
            )


def run_agent(
    work: Path,
    home: Path,
    prompt: str,
    sources: list[str],
    tests: list[str],
    *,
    new_test: str,
    demo: bool,
    deny: str | None = None,
    interactive: bool = False,
    timeout: float = 180,
) -> dict:
    """Keep each repair isolated, including its approvals and model endpoint."""
    with AgentRuntime(
        work, home, timeout=timeout, demo=demo, deny=deny, interactive=interactive
    ) as runtime:
        return runtime.run(prompt, sources, tests=tests, new_test=new_test)
