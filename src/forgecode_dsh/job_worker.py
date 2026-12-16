"""Private supervisor entrypoint. Only read-only analysis runs without a terminal."""

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from .checks import run_tests
from .handoff import fingerprint
from .job_store import NEEDS, load_state, lock, read_json, request, save_state, spawn, write_json
from .team import review


def _folder(root, i):
    return root / f"run-{i + 1:03d}"


def _baseline(work, folder, config):
    result = run_tests(
        work, folder, "before", src_layout=config["src_layout"], timeout=config["timeout"]
    )
    if result["exit_code"] == 124:
        raise TimeoutError
    if (
        result["exit_code"] not in (0, 1)
        or result["errors"]
        or result["skipped"]
        or (result["exit_code"] and not result["failed"])
    ):
        raise ValueError("Unusable pytest baseline.")
    summary = f"{result['passed']} passed, {result['failed']} failed"
    span = {
        "kind": "pytest",
        "name": "before",
        "start_ms": 0,
        "duration_ms": result["elapsed_ms"],
        "status": "expected_failure" if result["failed"] else "ok",
        **{k: result[k] for k in ("passed", "failed", "errors", "skipped")},
    }
    return summary + "\n" + result["preview"], [span]


def _check(root, config):
    if fingerprint(root / "snapshot") != config["fingerprint"]:
        raise ValueError("Changed snapshot.")


def _role(root, i):
    # The only writer to this pipe is the supervisor. A crash closes it as well.
    def watch_owner():
        if not os.read(0, 1):
            os.kill(os.getpid(), signal.SIGINT)

    signal.signal(signal.SIGINT, signal.default_int_handler)
    threading.Thread(target=watch_owner, daemon=True).start()
    state = load_state(root)
    role = state["runs"][i]["role"]
    folder = _folder(root, i)
    config = state["config"]
    _check(root, config)
    work = shutil.copytree(root / "snapshot", folder / "work", symlinks=True)
    if fingerprint(work) != config["fingerprint"]:
        raise ValueError("Snapshot changed during copy.")
    started = time.monotonic_ns()
    if role == "baseline":
        text, spans = _baseline(work, folder, config)
    else:
        results = state["results"]

        text, spans = review(
            role,
            work,
            folder / "home",
            task=config["task"],
            baseline=results["baseline"],
            findings={name: results[name] for name in NEEDS[role] if name != "baseline"},
            sample=config["sample"],
            timeout=config["timeout"],
            tool_budget=config["tool_budget"],
        )
    if not text.strip() or fingerprint(work) != config["fingerprint"]:
        raise ValueError("Invalid or modified review copy.")
    write_json(folder / "result.json", {"text": text, "spans": spans, "started_ns": started})


def _stop(children):
    # Notify just these live children, never a PID read from disk. SIGINT lets
    # pytest reap its process group and lets the SDK close each private runtime.
    for process in children.values():
        if process.poll() is None:
            process.send_signal(signal.SIGINT)
    until = time.monotonic() + 6
    for process in children.values():
        try:
            process.wait(timeout=max(0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdin.close()
    children.clear()


class Supervisor:
    def __init__(self, root, fd):
        self.root, self.fd = root, fd
        self.state = load_state(root)
        self.interrupt = False
        self.offset = self.state["duration_ms"]
        self.start = time.monotonic_ns()
        self.children = {}

    def _signal(self, *_):
        self.interrupt = True

    def now(self):
        return self.offset + (time.monotonic_ns() - self.start) // 1_000_000

    def _save(self):
        now = self.now()
        self.state["duration_ms"] = now
        for run in self.state["runs"]:
            if run["status"] == "running":
                run["duration_ms"] = now - run["start_ms"]
        save_state(self.root, self.state)

    def _finish(self, status, error=None):
        state = self.state
        if request(self.root) == "cancel":
            status, error = "cancelled", None
        for run in state["runs"]:
            if run["status"] == "running":
                run.update(status=status, duration_ms=self.now() - run["start_ms"])
        state.update(status=status, error=error)
        self._save()

    def _dispatch(self):
        state = self.state
        results = state["results"]

        ready = [
            r for r, needs in NEEDS.items() if r not in results and all(k in results for k in needs)
        ]
        if not ready:
            raise ValueError("No ready step.")
        indexes = []
        for role in ready:
            i = len(state["runs"])
            indexes.append(i)
            state["runs"].append(
                dict(role=role, status="running", start_ms=self.now(), duration_ms=0, spans=[])
            )
        self._save()
        for i in indexes:
            _folder(self.root, i).mkdir(mode=0o700)
            live = not state["config"]["sample"] and state["runs"][i]["role"] != "baseline"
            self.children[i] = spawn(self.root, self.fd, role_index=i, live=live)

    def _collect(self):
        error = None
        heartbeat = self.now()
        while self.children:
            if self.interrupt or request(self.root) == "cancel":
                return "interrupted"
            for i, proc in list(self.children.items()):
                run = self.state["runs"][i]
                if proc.poll() is None:
                    if self.now() - run["start_ms"] > (self.state["config"]["timeout"] + 15) * 1000:
                        return "timeout"
                    continue
                self.children.pop(i)
                proc.stdin.close()
                run["duration_ms"] = self.now() - run["start_ms"]
                if proc.returncode:
                    run["status"] = "failed"
                    error = "timeout" if proc.returncode == 124 else "step_failed"
                else:
                    result = read_json(_folder(self.root, i) / "result.json")
                    # All children share the same Linux monotonic clock.
                    delay = (
                        self.offset
                        + (result["started_ns"] - self.start) // 1_000_000
                        - run["start_ms"]
                    )
                    for span in result["spans"]:
                        span["start_ms"] += max(0, delay)
                    run.update(status="completed", spans=result["spans"])
                    self.state["results"][run["role"]] = result["text"]
                with lock(self.root):
                    self._save()
            if self.now() - heartbeat >= 2000:
                with lock(self.root):
                    self._save()
                heartbeat = self.now()
            if self.children:
                time.sleep(0.08)
        return error

    def run(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._signal)
        state = self.state
        try:
            while True:
                with lock(self.root):
                    action = request(self.root)
                    if self.interrupt or action == "cancel":
                        return self._finish("interrupted")
                    if "lead" in state["results"]:
                        return self._finish("completed")
                    pause = state["pause_after"]
                    if (
                        action == "pause"
                        or (pause == "baseline" and "baseline" in state["results"])
                        or (
                            pause == "analysis"
                            and all(k in state["results"] for k in NEEDS["lead"])
                        )
                    ):
                        return self._finish("paused")
                    _check(self.root, state["config"])
                    self._dispatch()
                error = self._collect()
                if error:
                    _stop(self.children)
                    with lock(self.root):
                        if error == "interrupted":
                            return self._finish("interrupted")
                        return self._finish("failed", error)
        except BaseException:
            _stop(self.children)
            with lock(self.root):
                self._finish("failed", "supervisor_error")
            raise


def main():
    root = Path.cwd()
    fd = int(sys.argv[1])
    if not os.path.samestat(os.fstat(fd), (root / "owner.lock").lstat()):
        raise ValueError("Expected an inherited job lock.")
    if len(sys.argv) == 3:
        try:
            _role(root, int(sys.argv[2]))
        except TimeoutError:
            return 124
    else:
        Supervisor(root, fd).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
