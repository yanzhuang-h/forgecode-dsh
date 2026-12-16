"""Session-local measurements of successful source reads on synthetic cases."""

import json

from .instrument import _projection


class ReadStats:
    """A second call in the same step cannot be a response to a clipped result."""

    def __init__(self):
        self.reads = 0
        self.tokens = 0
        self.clipped = set()
        self.reread = set()
        self.recovered = set()
        self.pending = {}
        self.turn = 0

    def observe(self, events, sources):
        self.turn += 1
        calls = {}
        for event in events:
            data = event.get("data") or {}
            if event.get("type") == "tool/call":
                key = data.get("callId")
                name = data.get("name")
                if not key or name not in {"read", "edit"}:
                    continue
                try:
                    args = json.loads(data.get("arguments", ""))
                except (ValueError, TypeError):
                    continue
                path = args.get("file_path") if isinstance(args, dict) else None
                if isinstance(path, str) and path in sources and type(data.get("step")) is int:
                    calls[key] = (name, path, (self.turn, data["step"]))
            elif event.get("type") == "tool/result":
                msg = data.get("message") or {}
                call = calls.pop(msg.get("toolCallId") or data.get("callId"), None)
                if not call or msg.get("isError") or data.get("error"):
                    continue
                name, path, step = call
                if name == "edit":
                    self.pending.pop(path, None)
                    continue
                sizes = _projection(msg)
                if sizes is None:
                    continue
                before, after = sizes
                self.reads += 1
                self.tokens += after
                prior = self.pending.get(path)
                if prior and step > prior[0]:
                    self.reread.add(path)
                    if before == after == prior[1]:
                        self.recovered.add(path)
                if before > after:
                    self.clipped.add(path)
                    self.pending.setdefault(path, (step, before))

    def summary(self):
        # Counts only. Even a path digest can identify a file in a small benchmark.
        return {
            "source_reads": self.reads,
            "source_tokens": self.tokens,
            "clipped_sources": len(self.clipped),
            "reread_sources": len(self.reread),
            "recovered_sources": len(self.recovered),
        }
