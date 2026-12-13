"""Drive one dedicated dsh process and handle approvals while its turn runs."""

import json
import os
import select
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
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


def _run(harness, prompt, demo, deny, interactive, timeout, chat_id, resume):
    session_id = chat_id or ("fc-" + uuid4().hex)
    calls = {}
    observed = Condition()
    approvals = []
    start = monotonic()

    def observe(note):
        if note.method != "session.event" or note.payload.get("sessionId") != session_id:
            return
        event = note.payload.get("event", {})
        if event.get("type") == "tool/call":
            data = event["data"]
            if not demo:
                print("Tool:", ascii(data["name"]), file=sys.stderr, flush=True)
            with observed:
                calls[data["callId"]] = data
                observed.notify_all()

    # Close dsh before joining the worker blocked on next_request().
    with ThreadPoolExecutor(max_workers=2) as pool, harness:
        if resume:
            harness.resume_session(session_id, {"permission_mode": "read-only"})
        deadline = monotonic() + timeout
        turn = pool.submit(harness.run, prompt, session_id=session_id, on_notification=observe)
        while True:
            request = pool.submit(harness.client.next_request)
            done, _ = wait(
                (turn, request), timeout=max(0, deadline - monotonic()), return_when=FIRST_COMPLETED
            )
            if turn in done:
                result = turn.result()
                break
            if not done:
                raise TimeoutError("dsh turn exceeded its deadline")
            req = request.result()
            if req.method != "approval/request":
                harness.client.respond_error(req.id, -32601, "Unsupported request")
                continue
            p = ApprovalRequestParams.model_validate(req.payload)
            # The notification and approval queues have independent consumers.
            with observed:
                if p.sessionId == session_id and p.callId:
                    observed.wait_for(
                        lambda: p.callId in calls, timeout=min(3, max(0, deadline - monotonic()))
                    )
                call = calls.get(p.callId, {})
            args = json.loads(call["arguments"]) if call.get("name") == p.toolName else None
            if chat_id and args and not allowed_path(args.get("file_path", "")):
                args = None
            waiting = monotonic()
            outcome = _decide(p, session_id, args, demo and not interactive, deny, deadline)
            if monotonic() >= deadline:
                raise ApprovalTimeout("Approval exceeded its deadline")
            if turn.done():
                result = turn.result()
                break
            harness.client.respond(req.id, {"outcome": outcome})
            approvals.append(
                {
                    "call_id": p.callId,
                    "tool": p.toolName,
                    "outcome": outcome,
                    "wait_ms": round((monotonic() - waiting) * 1000),
                    "file": (args or {}).get("file_path"),
                }
            )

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
        **({"response": result.final_response} if chat_id else {}),
        "metrics": metrics(result.events, approvals),
        "sdk": version("deepseek-harness-sdk"),
        "model": "local-script" if demo else "deepseek-flash",
        "finish_reason": result.finish_reason,
        "events": events,
        "approvals": approvals,
        "elapsed_ms": round((monotonic() - start) * 1000),
    }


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
    chat_id: str | None = None,
    resume: bool = False,
) -> dict:
    """CLI entry point only. Restrict the process environment during SDK startup."""
    if chat_id and demo:
        raise ValueError("The scripted repair is not a chat model.")
    home.mkdir(mode=0o700, exist_ok=bool(chat_id))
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
                                "chat": bool(chat_id),
                                "sources": sources,
                                "tests": [*tests, new_test],
                                "newTest": new_test,
                            },
                        }
                    ]
                }
            ]
        ),
        encoding="utf-8",
    )
    key = "local-demo-only" if demo else os.environ["DEEPSEEK_API_KEY"]
    env = {
        "PATH": os.defpath,
        "HOME": str(home),
        "TMPDIR": str(home),
        "DSH_PERMISSION_MODE": "read-only",
        "DSH_TELEMETRY_DISABLED": "1",
    }
    with scripted_model() if demo else nullcontext(None) as endpoint:
        with patch.dict(os.environ, env, clear=True):
            harness = DeepSeekHarness(
                cwd=str(work),
                runtime_cwd=str(work),
                dsh_home=str(home / "dsh"),
                patches=(str(overlay),),
                provider="deepseek-official",
                model="smoke-model" if demo else "deepseek-flash",
                api_key=key,
                base_url=endpoint,
                approval_requests=True,
                request_timeout_seconds=timeout,
                shutdown_timeout_seconds=3,
            )
            try:
                return _run(harness, prompt, demo, deny, interactive, timeout, chat_id, resume)
            finally:
                # Also cover errors during the initial SDK handshake.
                harness.close()
