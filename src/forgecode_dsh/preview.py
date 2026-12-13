"""One-pass, bounded previews for a stream of pytest output lines."""

import re
from collections import Counter, deque
from collections.abc import Iterable, Iterator
from itertools import zip_longest

_MAX_LINE = 900
_MAX_PER_KIND = 32
_GAP = "\n[…]\n"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FRAME = re.compile(r"\.py:\d+(?::|$)")
_SUMMARY = re.compile(
    r"^(?:=+\s*)?\d+ (?:failed|passed|errors?|skipped|deselected|xfailed|xpassed|warnings?)\b.*\bin [\d.]+s\b"
)


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def estimate(text: str) -> int:
    """dsh's estimate for one text block, not the provider's tokenizer."""
    return 4 + (_units(text) + 3) // 4


def _capacity(budget: int) -> int:
    if type(budget) is not int or budget < 5:
        raise ValueError("budget must be an integer of at least 5 tokens")
    return 4 * (budget - 4)


def _ends(lines: Iterable[str], capacity: int) -> tuple[str, bool]:
    """Keep enough of both ends to slice by UTF-16 units without buffering the log."""
    start = ""
    tail: deque[str] = deque()
    size = tail_size = 0
    for line in lines:
        if not line:
            continue
        size += len(line)
        if len(start) < capacity:
            start += line[: capacity - len(start)]
        part = line[-capacity:]
        tail.append(part)
        tail_size += len(part)
        while tail_size - len(tail[0]) >= capacity:
            tail_size -= len(tail.popleft())
    if size <= capacity and _units(start) <= capacity:
        return start, True

    # UTF-16 boundaries may split an emoji. Drop the incomplete code point.
    if capacity <= len(_GAP):
        return "…", False
    remaining = capacity - len(_GAP)
    left = (remaining + 1) // 2
    right = remaining - left
    head = start.encode("utf-16-le", "replace")[: 2 * left].decode("utf-16-le", "ignore")
    data = "".join(tail).encode("utf-16-le", "replace")
    end = data[len(data) - 2 * right :].decode("utf-16-le", "ignore")
    return head + _GAP + end, False


def head_tail(lines: Iterable[str], budget: int = 1500) -> str:
    """Reference text-only head/tail baseline, without a path or tool envelope."""
    return _ends(lines, _capacity(budget))[0]


def preview(lines: Iterable[str], budget: int = 1500) -> str:
    """Return a plain-text preview. The caller owns the exit status and full log."""
    capacity = _capacity(budget)
    groups = [Counter() for _ in range(5)]
    failed, assertions, frames, errors, details = groups
    summary = ""

    def save(group: Counter[str], text: str) -> None:
        if text in group or len(group) < _MAX_PER_KIND:
            group[text] += 1

    def scan() -> Iterator[str]:
        nonlocal summary
        previous = ""
        pending = None
        for raw in lines:
            yield raw
            text = _ANSI.sub("", raw[:_MAX_LINE]).rstrip("\r\n")
            if len(raw) > _MAX_LINE:
                text += "…"
            if pending is not None:
                save(errors, (pending + "\n" + text).strip())
                pending = None
            if text.startswith("FAILED "):
                save(failed, text)
            elif text.startswith("ERROR "):
                pending = previous + "\n" + text
            elif text.startswith("E ") and text[1:].strip():
                save(assertions if "assert " in text else details, text)
            elif ".py:" in text and _FRAME.search(text):
                save(frames, text)
            elif _SUMMARY.match(text):
                summary = text
            previous = text
        if pending is not None:
            save(errors, pending.strip())

    baseline, complete = _ends(scan(), capacity)
    if complete or not any(groups) or not (summary or failed or assertions):
        return baseline

    # Each category gets a turn before any category gets its second example.
    left = capacity - (_units(summary) + 1 if summary else 0)
    kept = []
    for batch in zip_longest(*(g.items() for g in groups)):
        for pair in batch:
            if pair is None:
                continue
            text, count = pair
            snippet = f"[x{count}] {text}" if count > 1 else text
            cost = _units(snippet) + bool(kept)
            if cost <= left:
                kept.append(snippet)
                left -= cost
    if not kept:
        return baseline
    if summary:
        kept.append(summary)
    return "\n".join(kept)
