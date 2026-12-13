# ForgeCode · dsh

**A terminal coding assistant with test-driven Python repair, built on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness).** Start with a failing pytest case, inspect each proposed change, and keep a patch only if the new regression test fails on the old code and passes on the new code.

[中文指南与实现导读](docs/guide.zh.md) · [Reproducing the evaluation](docs/evaluation.md) · [MIT](LICENSE)

This independent project uses the published [Python SDK](https://pypi.org/project/deepseek-harness-sdk/0.2.3a3/). It is unaffiliated with DeepSeek and the separate [ForgeCode](https://forgecode.dev/docs/) product.

## Run a local repair

Use Linux or WSL2, Git, Python 3.11+ and a platform supported by the pinned dsh binary wheel. The reference environment is Linux x86-64 with Python 3.12.3. From this repository run

~~~sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
forgecode-dsh demo --out runs/first
cat runs/first/changes.patch
~~~

Choose a fresh directory for each run, or omit `--out` for a unique path under the system temporary directory. The demo uses a local scripted Messages endpoint on loopback. The dsh process, tool execution, approval protocol, file changes and pytest runs are real. The script knows the fix in advance. No API key is needed.

The demo asks a counter to distinguish requests, executions and successes. A file read that started and then failed must count as `(1, 1, 0)`. The broken code returns `(1, 0, 0)`. Compare these runs.

| Command | Expected project tests | Separate acceptance tests | Patch |
| --- | --- | --- | --- |
| `forgecode-dsh demo` | 4 pass | 3 pass | Yes |
| `forgecode-dsh demo --deny edit` | 2 pass, 1 fails | 1 passes, 2 fail | No |
| `forgecode-dsh demo --deny write` | 3 pass | 3 pass | No, the regression test is missing |
| `forgecode-dsh demo --ask` | Depends on terminal approvals | Depends on approvals | Only if accepted |

Both denial examples return exit code 1. The SDK can complete in all three automated cases. A repair is accepted only after the host checks permissions, file scope, original test IDs, the expanded suite and a separate red/green run of the new test. The demo also checks three held-out cases.

Each run records `report.json`, a filtered tool timeline in `events.jsonl` and test logs with JUnit XML. A successful run exports `changes.patch`. No patch is applied automatically. The demo keeps a copy of the original fixture. Do not publish live logs or patches without reviewing them for sensitive data.

## Compare log previews

~~~sh
forgecode-dsh benchmark --budget 1500 --json
forgecode-dsh benchmark --synthetic
python -m pytest -q
~~~

The default benchmark runs pytest on four controlled variants of the same failure. At the default budget, the focused preview retained all four evidence markers in 4/4 logs. The local head/tail baseline retained them in 2/4. See [the exact missing evidence and limits](docs/evaluation.md). This measures text retention. Model solve rate, latency and billed token savings are open questions.

## Optional live mode

**Use only trusted, non-sensitive Python projects in a disposable environment.** Pytest executes local code, including approved edits, with your operating system permissions. Copying a directory and reducing the child environment do not sandbox Python. Review each approval before accepting. Code, task text and failure logs can be sent to DeepSeek and charges may apply.

Set `DEEPSEEK_API_KEY` through your environment. Use an interactive Linux terminal. For a small repository you own, the command form is

~~~sh
forgecode-dsh repair /path/to/trusted-repo \
  --task "Fix the failing counter test and add a regression test" \
  --send-to-deepseek --strategy pytest --budget 1500
~~~

The CLI exports UTF-8 `.py` blobs from Git `HEAD` into a temporary directory. Local edits, untracked files, non-Python assets, build configuration and repository metadata are excluded. Use root-importable packages with a `tests/` directory, simple filenames, at most 250 Python files and 4 MiB of Python source. Install trusted test dependencies yourself in the environment. Plugin auto-loading is disabled. The workflow requires reproducible failing tests, no collection errors or skips, and a free `tests/test_forgecode_regression.py` path.

Live mode uses the official DeepSeek provider with `deepseek-flash`. It asks for each write, uses a single dsh turn with multiple tool steps, and verifies the candidate outside the model loop. The demo's held-out cases are specific to its fixture. Live mode has no hidden oracle. One [live check on a synthetic project](docs/evaluation.md#live-smoke-test) passed with the official provider. Change `--timeout` to set the turn deadline in seconds. Each pytest run has its own 30-second timeout.

## Ownership and contribution

DeepSeek Harness owns the model loop, JSON-RPC, native tools and approval transport. This repository implements the [repair contract](src/forgecode_dsh/workflow.py), [SDK orchestration](src/forgecode_dsh/runtime.py), [tool scope](src/forgecode_dsh/guard.mjs), [test runner](src/forgecode_dsh/checks.py), [log preview](src/forgecode_dsh/preview.py) and [comparison](src/forgecode_dsh/replay.py). The JavaScript guard uses the dsh Cordis plugin interface. The rest is Python.

Contributions should include a small, synthetic failure case, the expected verdict and a test. Run `python -m pytest -q` for the full suite or `python -m pytest -q -m "not integration"` to skip dsh process tests. Avoid provider keys, private traces and third-party repositories in examples.
