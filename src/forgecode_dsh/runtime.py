"""Own one dsh process per active chat, isolated repair or read-only review."""

import json
import os
import re
import select
import sys
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import AbstractContextManager, ExitStack, suppress
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Condition
from time import monotonic, monotonic_ns
from unittest.mock import patch
from uuid import uuid4

from deepseek_harness import ApprovalRequestParams, DeepSeekHarness

from .fixture import REASONS, scripted_model
from .instrument import TurnTrace
from .metrics import metrics
from .read_stats import ReadStats
from .workspace import allowed_path

_PREFIX = "escalate sandbox to workspace-write: "


DEFAULT_SCRIPTS = ("script-reference", "script-partial")
SCRIPT_MODELS = (*DEFAULT_SCRIPTS, "script-reread", "script-boundary")


def validate_probability(value: float | None, budget: int) -> None:
    if value is not None and (type(value) not in (float, int) or not 0 <= value <= 1 or not budget):
        raise ValueError("Reread probability requires a tool budget and a value in [0, 1].")


def scripted_evaluation(model: str, *, interactive: bool) -> bool:
    """Require explicit interactive use for every provider-backed evaluation."""
    if model in SCRIPT_MODELS:
        if interactive:
            raise ValueError("Scripted evaluation uses built-in approvals.")
        return True
    if not isinstance(model, str) or not re.fullmatch(r"deepseek-[a-z0-9][a-z0-9._-]{0,54}", model):
        raise ValueError("Choose a scripted evaluation profile or DeepSeek model ID.")
    if interactive is not True or not sys.stdin.isatty():
        raise ValueError("Live evaluation requires interactive approval in a terminal.")
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        raise ValueError("Set DEEPSEEK_API_KEY for live evaluation.")
    return False


class ApprovalTimeout(TimeoutError):
    """No approval arrived before the turn deadline."""


def _elapsed_ms(start_ns):
    return (monotonic_ns() - start_ns) // 1_000_000


def _runtime_span(mode, start_ns, status):
    return {
        "kind": "runtime",
        "name": mode,
        "start_ms": 0,
        "duration_ms": _elapsed_ms(start_ns),
        "status": status,
        "step": None,
    }


def _decide(p, session_id, args, automatic, deny, deadline, *, corrected_draft=False):
    if (
        p.sessionId != session_id
        or p.toolName not in REASONS
        or not p.callId
        or not (p.reason or "").startswith(_PREFIX)
        or not args
    ):
        return "rejected"
    if automatic:
        matches = (
            p.callId == f"{p.toolName}-1"
            or (p.toolName == "edit" and p.callId == "edit-2")
            or (corrected_draft and p.toolName == "write" and p.callId == "write-2")
        ) and p.reason == _PREFIX + REASONS[p.toolName]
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


def validate_focus(focus_symbols: tuple[str, ...], tool_budget: int) -> None:
    if focus_symbols and (
        not tool_budget
        or not isinstance(focus_symbols, tuple)
        or len(focus_symbols) > 8
        or any(
            not isinstance(s, str) or not re.fullmatch(r"[A-Za-z_]\w{0,127}", s, re.ASCII)
            for s in focus_symbols
        )
    ):
        raise ValueError("Use a tool budget and up to eight simple function names.")


def _write_scope(
    home,
    sources,
    tests,
    new_test,
    chat,
    tool_budget=0,
    *,
    review=False,
    focus_symbols=(),
    adaptive_preview=False,
    reread_probability=None,
    probe=False,
    skip_skills=False,
    self_check=False,
):
    overlay = home / "scope.yml"
    overrides = [{"id": "tool-skill", "disabled": True}] if skip_skills else []
    preflight = {}
    if self_check:
        preflight["preflight"] = {
            "python": sys.executable,
            "script": str(Path(__file__).resolve().with_name("preflight.py")),
            "output": str(home.absolute() / "preflight.json"),
        }
    observers = []
    if probe:
        observers.append(
            {
                "id": "forgecode-dispatch-probe",
                "name": Path(__file__).with_name("dispatch_probe.mjs").as_uri(),
                "config": {"output": str(home / "first-step.json")},
            }
        )
    overlay.write_text(
        json.dumps(
            [
                {
                    "insert": [
                        *observers,
                        {
                            "id": "forgecode-scope",
                            "name": Path(__file__).with_name("guard.mjs").as_uri(),
                            "config": {
                                **preflight,
                                "chat": chat,
                                "review": review,
                                "toolBudget": tool_budget,
                                "focusSymbols": list(focus_symbols),
                                "adaptivePreview": adaptive_preview,
                                "rereadProbability": reread_probability,
                                "sources": sources,
                                "tests": [*tests, new_test] if new_test else list(tests),
                                "newTest": new_test,
                            },
                        },
                    ]
                },
                *overrides,
            ]
        ),
        encoding="utf-8",
    )


def _report(result, calls, approvals, model):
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
        "model": model,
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
        tool_budget: int = 0,
        review: bool = False,
        block_handler=None,
        eval_model: str | None = None,
        focus_symbols: tuple[str, ...] = (),
        adaptive_preview: bool = False,
        reread_probability: float | None = None,
        skip_skills: bool = False,
        self_check: bool = False,
    ):
        if type(self_check) is not bool or (self_check and (chat_id or review)):
            raise ValueError("Self-check is only available for repair sessions.")
        self.self_check = self_check
        if review and chat_id:
            raise ValueError("A team review requires a fresh, non-chat session.")
        if eval_model is not None:
            scripted = scripted_evaluation(eval_model, interactive=interactive)
            if (
                review
                or chat_id
                or deny is not None
                or demo != scripted
                or (block_handler is not None) != scripted
            ):
                raise ValueError("Mismatched evaluation runtime.")
        elif block_handler is not None and not (review and demo):
            raise ValueError("A review script requires the local sample runtime.")
        if chat_id and demo:
            raise ValueError("The scripted repair is not a chat model.")
        self.work = work
        self.home = home
        self.timeout = timeout
        validate_focus(focus_symbols, tool_budget)
        if adaptive_preview and not tool_budget:
            raise ValueError("Adaptive previews require a tool budget.")
        validate_probability(reread_probability, tool_budget)
        self.reread_probability = reread_probability
        self.adaptive_preview = adaptive_preview or reread_probability is not None
        if skip_skills and eval_model is None:
            raise ValueError("Only synthetic evaluations may omit the skill catalog.")
        self.skip_skills = skip_skills
        self.probe = eval_model is not None
        self.read_stats = ReadStats() if self.probe else None
        self.focus_symbols = focus_symbols
        self.tool_budget = tool_budget
        self.chat = bool(chat_id)
        self.session_id = chat_id or ("fc-" + uuid4().hex)
        self.demo = demo
        self.model = eval_model or ("local-script" if demo else "deepseek-flash")
        self.review = review
        self._block_handler = block_handler
        self.automatic = demo and not interactive and not review
        self.deny = deny
        self.history_started = False
        self.last_spans: list[dict] = []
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
        _write_scope(
            home,
            sources,
            tests,
            new_test,
            self.chat,
            self.tool_budget,
            review=self.review,
            focus_symbols=self.focus_symbols,
            adaptive_preview=self.adaptive_preview,
            reread_probability=self.reread_probability,
            probe=self.probe,
            skip_skills=self.skip_skills,
            self_check=self.self_check,
        )
        self._scope_files = set(sources)
        endpoint = None
        if self.demo:
            endpoint = self._stack.enter_context(scripted_model(block_handler=self._block_handler))
        self._pool = self._stack.enter_context(
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="forgecode")
        )
        key = "local-demo-only" if self.demo else os.environ["DEEPSEEK_API_KEY"]
        # The pinned Linux binary otherwise unpacks its native dependency tree
        # into every HOME/.cache/pkg. Keep only this process's extraction alive.
        # Register before the SDK so ExitStack closes the child first.
        native_cache = self._stack.enter_context(
            TemporaryDirectory(prefix="fc-native-", dir=home.absolute())
        )
        env = {
            "PKG_NATIVE_CACHE_PATH": native_cache,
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
                model="smoke-model" if self.demo else self.model,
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
        start_ns = monotonic_ns()
        self.last_spans = []
        # Keep callbacks bound to this turn. Observation failures must never
        # affect approvals, replace an SDK error, or include its diagnostic text.
        trace = None
        with suppress(Exception):
            trace = TurnTrace()
        mode = "reuse"
        try:
            # The guard knows its initial scope plus successful writes. If files
            # were added or removed out of band, reload it from the host manifest.
            if self.chat and self._session is not None and self._scope_files != set(sources):
                self.close()
            if self._session is None:
                mode = "resume" if resume else "start"
                self._start(sources, tests, new_test, resume)
            elif self._request is not None and self._request.done():
                # A request that arrived between inputs has no current tool call.
                self._reject_late_request()
            deadline = start + self.timeout
            if monotonic() >= deadline:
                raise TimeoutError("dsh startup exhausted the turn budget")
            self.last_spans.append(_runtime_span(mode, start_ns, "ok"))
            result, calls, approvals = self._turn(prompt, deadline, trace, start_ns)
            report = _report(result, calls, approvals, self.model)
            if self.read_stats is not None:
                try:
                    self.read_stats.observe(result.events, self._scope_files)
                    report["source_reads"] = self.read_stats.summary()
                except Exception:
                    self.read_stats = None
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
            if self.chat or self.review:
                report["response"] = result.final_response
            report["runtime_mode"] = mode
            report["elapsed_ms"] = round((monotonic() - start) * 1000)
            return report
        except BaseException as exc:
            if not self.last_spans:
                status = "interrupted" if isinstance(exc, KeyboardInterrupt) else "error"
                if isinstance(exc, TimeoutError):
                    status = "timeout"
                self.last_spans.append(_runtime_span(mode, start_ns, status))
            # Discard queues and session before the host inspects partial changes.
            self.close()
            raise
        finally:
            if trace is not None:
                with suppress(Exception):
                    children = trace.finish()
                    self.last_spans.extend(children)
                    first = next((s["start_ms"] for s in children if s["kind"] == "step"), None)
                    startup = self.last_spans[0]
                    parts = trace.dispatch_parts(startup["duration_ms"], first)
                    if parts is not None:
                        startup["dispatch_parts"] = parts

    def _reject_late_request(self):
        req = self._request.result()
        self._request = None
        if req.method == "approval/request":
            self._client.respond(req.id, {"outcome": "rejected"})
        else:
            self._client.respond_error(req.id, code=-32601, message="Unsupported request")

    def _turn(self, prompt, deadline, trace, start_ns):
        calls = {}
        observed = Condition()
        approvals = []

        def observe(note):
            if note.method != "session.event" or note.payload.get("sessionId") != self.session_id:
                return
            # dsh can persist an admitted input before its first approval.
            self.history_started = True
            event = note.payload.get("event", {})
            if trace is not None:
                with suppress(Exception):
                    trace.observe(event, _elapsed_ms(start_ns))
            if event.get("type") == "tool/call":
                data = event["data"]
                if not self.demo:
                    print("Tool:", ascii(data["name"]), file=sys.stderr, flush=True)
                with observed:
                    calls[data["callId"]] = data
                    observed.notify_all()

        def invoke():
            if trace is not None:
                with suppress(Exception):
                    trace.enter_sdk(_elapsed_ms(start_ns))
            return self._session.run(prompt, on_notification=observe)

        turn = self._pool.submit(invoke)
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
            if not done or monotonic() >= deadline:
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
            args = None
            if not self.review and call.get("name") == p.toolName:
                args = json.loads(call["arguments"])
            if self.chat and args:
                file = args.get("file_path", "")
                if not allowed_path(file) or (
                    p.toolName == "write" and (self.work / file).exists()
                ):
                    args = None
            if not self.chat and args:
                # A retry may edit source, never overwrite a regression it already observed.
                if p.toolName == "write" and (self.work / args.get("file_path", "")).exists():
                    args = None
                if any(row["outcome"] != "allowed-once" for row in approvals):
                    args = None
            waiting = monotonic()
            begin_ms = _elapsed_ms(start_ns)
            decision = "interrupted"
            try:
                # Never delegate a review approval to either the terminal or the demo policy.
                outcome = (
                    "rejected"
                    if self.review
                    else _decide(
                        p,
                        self.session_id,
                        args,
                        self.automatic,
                        self.deny,
                        deadline,
                        # Only the offline fault-injection profile uses this ID.
                        # Its first draft never requested approval.
                        corrected_draft=(
                            self.model == "script-boundary"
                            and self.self_check
                            and not any(a["tool"] == "write" for a in approvals)
                        ),
                    )
                )
                if monotonic() >= deadline:
                    raise ApprovalTimeout("Approval exceeded its deadline")
                if turn.done():
                    outcome = "rejected"
                self._client.respond(req.id, {"outcome": outcome})
                decision = outcome
            except TimeoutError:
                decision = "timeout"
                raise
            finally:
                if trace is not None and p.sessionId == self.session_id and p.callId:
                    with suppress(Exception):
                        trace.approval(p.callId, begin_ms, _elapsed_ms(start_ns), decision)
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
    runtime: AgentRuntime | None = None,
) -> dict:
    """Use an existing repair session or own the complete lifetime of a single turn."""
    if runtime is not None:
        if (
            runtime.chat
            or runtime.review
            or runtime.work != work
            or runtime.home != home
            or runtime.demo != demo
        ):
            raise ValueError("Mismatched repair session.")
        return runtime.run(prompt, sources, tests=tests, new_test=new_test)
    with AgentRuntime(
        work, home, timeout=timeout, demo=demo, deny=deny, interactive=interactive
    ) as runtime:
        return runtime.run(prompt, sources, tests=tests, new_test=new_test)
