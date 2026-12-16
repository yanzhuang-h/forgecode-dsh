"""Simulate model-list responses on the pinned SDK with networking disabled.

Run from an installed checkout using unshare -Urn .venv/bin/python scripts/benchmark_dispatch.py.
The disposable dsh process receives a synthetic credential and in-memory HTTP fixtures.
"""

import json
import os
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from unittest.mock import patch

from deepseek_harness import DeepSeekHarness

from forgecode_dsh.fixture import _events

_PLUGIN = """
import { appendFileSync } from 'node:fs'
export const name = 'offline-listing-fixture'
export function apply(ctx, cfg) {
  const mark = (stage) => appendFileSync(cfg.events, stage + '\\n')
  globalThis.fetch = async (url, options) => {
    const path = new URL(url).pathname
    if (path.endsWith('/models')) {
      mark('listing')
      await new Promise((resolve, reject) => {
        function abort() {
          clearTimeout(timer)
          mark('timeout')
          reject(options.signal.reason)
        }
        const timer = setTimeout(() => {
          options.signal.removeEventListener('abort', abort)
          resolve()
        }, cfg.delay)
        options.signal.addEventListener('abort', abort, { once: true })
      })
      mark('listed')
      return Response.json({ object: 'list', data: [{
        id: 'deepseek-flash', object: 'model', api_capabilities: { anthropic_messages: {} }
      }] })
    }
    if (path.endsWith('/messages')) {
      mark('reply')
      return new Response(cfg.sse, { headers: { 'Content-Type': 'text/event-stream' } })
    }
    throw new Error('Unexpected fixture request')
  }
}
"""


def probe(root: Path, delay: int) -> dict:
    events = root / "events.txt"
    module = root / "mock.mjs"
    module.write_text(_PLUGIN)
    stream = "".join(
        f"event: {e['type']}\ndata: {json.dumps(e)}\n\n"
        for e in _events("deepseek-flash", {"type": "text", "text": "OK"})
    )
    config = {"events": str(events), "delay": delay, "sse": stream}
    plugin = {"id": "fixture", "name": module.as_uri(), "config": config}
    overlay = root / "fixture.yml"
    overlay.write_text(json.dumps([{"insert": [plugin]}]))
    marks = {}

    def observe(note):
        event = note.payload.get("event", {}).get("type")
        if event in ("turn/start", "step/start"):
            marks.setdefault(event, monotonic_ns())

    start = monotonic_ns()
    with DeepSeekHarness(
        cwd=str(root),
        runtime_cwd=str(root),
        dsh_home=str(root / "dsh"),
        patches=(str(overlay),),
        model="deepseek-flash",
        provider="deepseek-official",
        api_key="synthetic-test-only",
        request_timeout_seconds=30,
    ) as harness:
        session = harness.start_session("dispatch-test")
        ready = monotonic_ns()
        initial = events.read_text().splitlines()
        result = session.run("Reply OK.", on_notification=observe)
        if result.final_response != "OK" or "reply" not in events.read_text().splitlines():
            raise RuntimeError("The pinned SDK did not use the synthetic response.")
    return {
        "listing_delay_ms": delay,
        "before_ready": initial,
        "startup_ms": round((ready - start) / 1e6),
        "dispatch_ms": round((marks["step/start"] - ready) / 1e6),
        "admission_ms": round((marks["turn/start"] - ready) / 1e6),
        "pre_step_ms": round((marks["step/start"] - marks["turn/start"]) / 1e6),
    }


def main():
    if (
        sys.platform != "linux"
        or socket.if_nameindex() != [(1, "lo")]
        or Path("/proc/net/route").read_text().splitlines()[1:]
    ):
        raise SystemExit("Run with unshare -Urn in an isolated network namespace.")
    rows = []
    for delay in (0, 1200, 6200, 6200, 1200, 0):
        with (
            TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {"HOME": tmp, "TMPDIR": tmp, "PATH": os.defpath, "DSH_TELEMETRY_DISABLED": "1"},
                clear=True,
            ),
        ):
            rows.append(probe(Path(tmp), delay))
    print(json.dumps({"source": "isolated SDK fixture, no live traffic", "rows": rows}, indent=2))


if __name__ == "__main__":
    main()
