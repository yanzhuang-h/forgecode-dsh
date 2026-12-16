"""Reproduce synchronous Node diagnostic-report DNS waits without external traffic.

Run from an installed Linux checkout as an unprivileged user:
    .venv/bin/python scripts/benchmark_report_dns.py [--quick] [--repeats 2]

Requires util-linux unshare/mount and iproute2. The worker has its own user, mount
and network namespaces. It uses only loopback, a temporary resolver mount and a
scripted local model. The DNS fixture counts and drops queries, never replies.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
from contextlib import ExitStack
from ipaddress import IPv4Address
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_NAMESPACES = ("user", "net", "mnt")
_RESOLVER = Path("/etc/resolv.conf")
_PEER = "192.0.2.17"
_DNS = "127.0.0.153"
# A DNS question encodes each label as its one-byte size followed by ASCII.
_PTR = b"".join(
    bytes([len(part)]) + part.encode("ascii")
    for part in IPv4Address(_PEER).reverse_pointer.split(".")
) + bytes([0, 0, 12, 0, 1])
_FIXTURE = """
import net from 'node:net'
export const name = 'offline-peer'
export async function apply(ctx, cfg) {
  const client = net.createConnection({
    localAddress: '127.0.0.1', host: '192.0.2.17', port: cfg.port,
  })
  await new Promise((resolve, reject) => client.once('connect', resolve).once('error', reject))
  ctx.effect(() => () => client.destroy())
}
"""


def _require(condition, message):
    if not condition:
        raise SystemExit(message)


def _check_isolation(fds):
    # Parent descriptors survive exec. Verify their types and identity against
    # the live namespaces, even if someone manually invokes the worker.
    for kind, fd in zip(_NAMESPACES, fds, strict=True):
        before = os.readlink(f"/proc/self/fd/{int(fd)}")
        after = os.readlink(f"/proc/self/ns/{kind}")
        _require(before.startswith(f"{kind}:[") and before != after, "Missing private namespace.")
    mapping = Path("/proc/self/uid_map").read_text().split()
    _require(
        len(mapping) == 3
        and mapping[0] == "0"
        and mapping[1] != "0"
        and mapping[2] == "1"
        and os.geteuid() == 0,
        "Expected a single unprivileged UID map.",
    )
    _require(socket.if_nameindex() == [(1, "lo")], "Expected loopback only.")
    _require(not Path("/proc/net/route").read_text().splitlines()[1:], "Unexpected route.")
    mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    _require(
        mounts
        and all(
            not field.startswith(("shared:", "master:", "propagate_from:"))
            for line in mounts
            for field in line.split(" - ", 1)[0].split()[6:]
        ),
        "Mount propagation must be private.",
    )
    _require(_RESOLVER.is_file(), "An existing resolver mount target is required.")


def _trial(root, group):
    from forgecode_dsh import runtime
    from forgecode_dsh.eval_cases import CASES
    from forgecode_dsh.workflow import _first_step

    original = runtime._write_scope
    case = CASES["timeout-units"]
    work, external, home = (root / part for part in ("work", "external", "home"))
    work.mkdir()
    external.mkdir()
    case.create(work, external)

    def scope(*args, **kwargs):
        original(*args, **kwargs)
        path = home / "scope.yml"
        config = json.loads(path.read_text())
        plugins = config[0]["insert"]
        if group != "exclude":
            # Change only the report switch in the fixture copy. Keep approvals,
            # persistence, runtime timing and every other tool guard intact.
            (plugin,) = (p for p in plugins if p["id"] == "forgecode-scope")
            base = Path(runtime.__file__).resolve().parent
            guard = (base / "guard.mjs").read_text()
            marker = "\n  installReportScope(ctx)\n"
            _require(guard.count(marker) == 1, "Unknown report guard layout.")
            copy = home / "control.mjs"
            copy.write_text(
                guard.replace(marker, "\n").replace(
                    "./tool_preview.mjs", (base / "tool_preview.mjs").as_uri()
                )
            )
            plugin["name"] = copy.as_uri()
        if group != "control":
            fixture = home / "peer.mjs"
            fixture.write_text(_FIXTURE)
            plugins.append(
                {
                    "id": "local-socket",
                    "name": fixture.as_uri(),
                    "config": {"port": listener.getsockname()[1]},
                }
            )
        path.write_text(json.dumps(config))

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns, socket.socket() as listener:
        dns.bind((_DNS, 53))
        listener.bind((_PEER, 0))
        listener.listen(1)
        listener.settimeout(2)
        with (
            patch.object(runtime, "_write_scope", scope),
            runtime.AgentRuntime(
                work,
                home,
                demo=True,
                eval_model="script-reference",
                block_handler=case.handler("script-reference"),
                timeout=60,
            ) as agent,
        ):
            result = agent.run(
                case.task, [case.target], tests=["tests/test_public.py"], new_test=case.new_test
            )
        if group != "control":
            peer, address = listener.accept()
            peer.close()
            _require(address[0] == "127.0.0.1", "Unexpected fixture source.")
        # A handful of unanswered UDP packets fit in the kernel queue. Count
        # only PTR questions about the synthetic peer and discard all content.
        dns.setblocking(False)
        ptr = other = 0
        while True:
            try:
                packet = dns.recv(4096)
            except BlockingIOError:
                break
            if packet[12:].lower().startswith(_PTR):
                ptr += 1
            else:
                other += 1
    _require(
        result["finish_reason"] == "completed"
        and [r["outcome"] for r in result["approvals"]] == ["allowed-once"] * 2
        and (work / case.target).read_text() == case.source.replace(case.bug, case.fix)
        and (work / case.new_test).read_text() == case.regression,
        "Scripted edit failed.",
    )
    probe = _first_step(home)
    _require(probe and "node_report_ms" in probe.get("details", {}), "Missing report timing.")
    return {"group": group, "ptr_queries": ptr, "other_queries": other, **probe}


def _worker(options):
    _check_isolation(options.worker)
    timeout, attempts = (1, 1) if options.quick else (5, 2)
    with TemporaryDirectory(prefix="fc-report-", dir="/tmp") as tmp:
        root = Path(tmp)
        fixture = root / "resolver"
        content = f"nameserver {_DNS}\noptions timeout:{timeout} attempts:{attempts}\n"
        fixture.write_text(content)
        subprocess.run(["mount", "--bind", fixture, _RESOLVER], check=True)
        _require(
            _RESOLVER.samefile(fixture) and _RESOLVER.read_text() == content,
            "Resolver override not active.",
        )
        subprocess.run(["ip", "link", "set", "lo", "up"], check=True)
        subprocess.run(["ip", "addr", "add", f"{_PEER}/32", "dev", "lo"], check=True)
        _check_isolation(options.worker)
        rows = []
        for index in range(options.repeats):
            order = ("control", "peer", "exclude")
            for group in reversed(order) if index % 2 else order:
                with TemporaryDirectory(dir=root) as sub:
                    rows.append({"repeat": index + 1, **_trial(Path(sub), group)})
    print(json.dumps({"timeout_seconds": timeout, "attempts": attempts, "rows": rows}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quick", action="store_true", help="Use one 1-second resolver attempt.")
    parser.add_argument("--repeats", type=int, default=1, choices=range(1, 6))
    parser.add_argument("--worker", type=int, nargs=3, help=argparse.SUPPRESS)
    options = parser.parse_args()
    _require(sys.platform == "linux", "Linux user namespaces are required.")
    if options.worker:
        _worker(options)
        return
    _require(os.geteuid() != 0, "Run as a normal unprivileged user.")
    with ExitStack() as stack:
        fds = []
        for namespace in _NAMESPACES:
            fd = os.open(f"/proc/self/ns/{namespace}", os.O_RDONLY)
            stack.callback(os.close, fd)
            fds.append(fd)
        cmd = [
            "unshare",
            "-Urnm",
            "--propagation",
            "private",
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            "--worker",
            *map(str, fds),
            "--repeats",
            str(options.repeats),
        ]
        if options.quick:
            cmd.append("--quick")
        run = subprocess.run(
            cmd,
            pass_fds=fds,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp"},
        )
        raise SystemExit(run.returncode)


if __name__ == "__main__":
    main()
