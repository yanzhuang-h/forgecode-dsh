"""Project one dsh turn's notifications onto the host's monotonic timeline.

A model interval begins at step/start (or the previous assistant settlement)
and includes preparation, retries and notification latency. A tool interval
runs from request to result and may include approval time. Neither interval
establishes when an HTTP exchange or a tool implementation actually started.
"""

from collections import defaultdict, deque
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock

from .metrics import _TOKEN_FIELDS, _count
from .preview import estimate

_TOOLS = {"glob", "grep", "read", "edit", "write"}
_APPROVALS = {"allowed-once", "rejected", "timeout", "interrupted"}
_EVENTS = {
    "step/start",
    "step/end",
    "tool/call",
    "tool/result",
    "assistant/attempt",
    "assistant/message",
}


def _valid(value):
    return _count(value) and value < 2**53


def _key(value):
    # Use the digest only for in-memory joins. The visible ID is a turn-local ordinal.
    if isinstance(value, str) and value:
        return sha256(value.encode("utf-8", "surrogatepass")).digest()
    return None


def _projection(message):
    """Use only dsh text block lengths. Never retain content or presentation metadata."""
    blocks = message.get("content")
    if not isinstance(blocks, list) or len(blocks) != 1:
        return None
    block = blocks[0]
    if not isinstance(block, dict) or block.get("type") != "text":
        return None
    text = block.get("text")
    if not isinstance(text, str):
        return None
    after = estimate(text)
    if "forgecodePreview" not in block:
        return after, after
    sizes = block["forgecodePreview"]
    if not isinstance(sizes, dict):
        return None
    before = sizes.get("before")
    if (
        _valid(before)
        and before >= after
        and _valid(sizes.get("after"))
        and sizes["after"] == after
    ):
        return before, after
    return None


@dataclass(frozen=True, slots=True)
class _Note:
    at: int
    kind: str
    turn: int | None = None
    step: int | None = None
    key: bytes | None = None
    name: str = "unknown"
    status: str = "ok"
    usage: dict | None = None
    duration: int | None = None
    projection: tuple[int, int] | None = None


def _span(kind, name, step, start, duration=None, status="incomplete", **extra):
    return {
        "kind": kind,
        "name": name,
        "step": step,
        "start_ms": start,
        "duration_ms": duration,
        "status": status,
        **extra,
    }


class TurnTrace:
    """Collect only correlation keys, allowlisted labels, timing and numeric usage."""

    def __init__(self):
        self._lock = Lock()
        self._notes: list[_Note] = []
        self._entered: int | None = None
        self._turn: int | None = None

    def enter_sdk(self, at_ms: int) -> None:
        with self._lock:
            self._entered = at_ms

    def dispatch_parts(self, ready: int, first: int | None) -> dict | None:
        """Relative host observations. A notification can include buffering in the SDK."""
        with self._lock:
            enter, turn = self._entered, self._turn
        if enter is None or turn is None or first is None or not ready <= enter <= turn <= first:
            return None
        return {
            "queue_ms": enter - ready,
            "admission_ms": turn - enter,
            "pre_step_ms": first - turn,
        }

    def observe(self, event: dict, at_ms: int) -> None:
        if not isinstance(event, dict) or not _valid(at_ms):
            return
        kind, data = event.get("type"), event.get("data")
        if kind == "turn/start":
            with self._lock:
                if self._turn is None:
                    self._turn = at_ms
            return
        if not isinstance(kind, str) or kind not in _EVENTS or not isinstance(data, dict):
            return
        turn, step = data.get("turn"), data.get("step")
        turn = turn if _valid(turn) else None
        step = step if _valid(step) else None
        fields = (at_ms, kind, turn, step)
        if kind == "tool/call":
            name = data.get("name")
            if not isinstance(name, str) or name not in _TOOLS:
                name = "unknown"
            note = _Note(*fields, key=_key(data.get("callId")), name=name)
        elif kind == "tool/result":
            msg = data.get("message")
            msg = msg if isinstance(msg, dict) else {}
            key = _key(msg.get("toolCallId") or data.get("callId"))
            error = msg.get("isError") or data.get("error")
            note = _Note(
                *fields,
                key=key,
                status="error" if error else "ok",
                projection=None if error else _projection(msg),
            )
        elif kind == "assistant/message":
            usage = data.get("usage")
            usage = usage if isinstance(usage, dict) else {}
            note = _Note(
                *fields,
                status="interrupted" if data.get("interrupted") else "ok",
                usage={k: usage[k] for k in _TOKEN_FIELDS if _valid(usage.get(k))} or None,
            )
        elif kind == "assistant/attempt":
            note = _Note(*fields, status="error")
        elif step is not None:
            note = _Note(*fields)
        else:
            return
        with self._lock:
            self._notes.append(note)

    def approval(self, call_id: str, start_ms: int, end_ms: int, outcome: str) -> None:
        if not _valid(start_ms):
            return
        duration = end_ms - start_ms if _valid(end_ms) and end_ms >= start_ms else None
        if not isinstance(outcome, str) or outcome not in _APPROVALS:
            outcome = "incomplete"
        with self._lock:
            self._notes.append(
                _Note(start_ms, "approval", key=_key(call_id), status=outcome, duration=duration)
            )

    def finish(self) -> list[dict]:
        """Return a detached snapshot, including requests and steps still open."""
        with self._lock:
            notes = self._notes.copy()
        # Approvals are submitted by a separate worker after its decision. Match
        # them by the start of the wait, even if the result has already arrived.
        notes.sort(key=lambda n: (n.at, n.kind == "approval"))
        rows = []
        steps, model_start = {}, {}
        pending, latest = defaultdict(deque), {}
        ordinal = 0
        for n in notes:
            pos = (n.turn, n.step)
            if n.kind == "step/start":
                if pos not in steps:
                    row = _span("step", "step", n.step, n.at)
                    rows.append(row)
                    steps[pos] = row
                    model_start[pos] = n.at
            elif n.kind == "step/end":
                model_start.pop(pos, None)
                if row := steps.pop(pos, None):
                    row.update(duration_ms=n.at - row["start_ms"], status="ok")
            elif n.kind.startswith("assistant/"):
                start = model_start.get(pos)
                if start is not None:
                    model_start[pos] = n.at
                rows.append(
                    _span(
                        "model",
                        n.kind.split("/")[1],
                        n.step,
                        n.at if start is None else start,
                        None if start is None else n.at - start,
                        n.status,
                        usage=n.usage.copy() if n.usage else None,
                    )
                )
            elif n.kind == "tool/call":
                ordinal += 1
                row = _span("tool", n.name, n.step, n.at, tool_id=ordinal)
                rows.append(row)
                if n.key is not None:
                    pending[pos, n.key].append(row)
                    latest[n.key] = row
            elif n.kind == "tool/result":
                if calls := pending.get((pos, n.key)):
                    row = calls.popleft()
                    row.update(duration_ms=n.at - row["start_ms"], status=n.status)
                    if n.projection and row["name"] in {"read", "grep", "glob"}:
                        before, after = n.projection
                        row.update(before_tokens=before, after_tokens=after, trimmed=before > after)
            elif n.kind == "approval":
                call = latest.get(n.key)
                if call and call["duration_ms"] is not None:
                    if n.at > call["start_ms"] + call["duration_ms"]:
                        call = None
                if call is None:
                    ordinal += 1
                rows.append(
                    _span(
                        "approval",
                        call["name"] if call else "unknown",
                        call["step"] if call else None,
                        n.at,
                        n.duration,
                        n.status,
                        tool_id=call["tool_id"] if call else ordinal,
                    )
                )
        return sorted(rows, key=lambda row: row["start_ms"])
