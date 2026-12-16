# ForgeCode · dsh

A terminal coding assistant for reviewing changes in a private copy of a Git project. Ask about code, pause a conversation, or reproduce a failing Python test and get a patch you can verify. Built on [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) and its [Python SDK](https://pypi.org/project/deepseek-harness-sdk/0.2.3a3/).

[中文使用指南](docs/guide.zh.md) · [v1.0.0 downloads](https://github.com/yanzhuang-h/forgecode-dsh/releases/tag/v1.0.0) · [Troubleshooting](docs/installation.md) · [Changes](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [MIT](LICENSE)

This independent project is unaffiliated with DeepSeek and the separate [ForgeCode](https://forgecode.dev/docs/) product.

## Start here

Use Linux or WSL2 with Git. The tested configuration is Linux x86-64 with Python 3.11 or 3.12. On WSL, use your Linux home directory for workspaces, virtual environments and saved state. Install dependencies from a trusted source. The first install usually needs internet access.

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install https://github.com/yanzhuang-h/forgecode-dsh/releases/download/v1.0.0/forgecode_dsh-1.0.0-py3-none-any.whl
forgecode-dsh --version
forgecode-dsh doctor
forgecode-dsh demo --retry --out runs/first-demo
forgecode-dsh trace runs/first-demo --html runs/first-demo/trace.html
~~~

From a source checkout, use `python -m pip install .` in place of the wheel URL. Use a new output directory for each run. The demo needs no API key. A loopback server scripts the model decisions. The dsh runtime, edits and pytest checks actually run.

**What to look for**

The first edit counts a cancelled call. Pytest catches it. ForgeCode sends that failure to the same session, checks the next edit and exports `runs/first-demo/changes.patch`. Expect `repair_failed` followed by `accepted` and three independent acceptance tests passing. Open `runs/first-demo/trace.html` locally to inspect both attempts. Use `demo --retry --max-attempts 1` to stop after the first failure and observe exit code 1 with no patch.

| What you want to do | Where to start |
| --- | --- |
| Verify an installation or diagnose a local failure | [doctor and exit codes](docs/installation.md) |
| Ask questions and review each change | [Interactive chat](#interactive-chat) |
| Recover a saved conversation | `forgecode-dsh sessions` lists IDs and UTC save times offline |
| Fix a failing test in your repository | [Live Python repair](#live-python-repair) |
| Run a background investigation and resume it | [Team review](#delegate-a-background-review) |
| Compare strategies on reproducible tasks | [Evaluation](#evaluate-repairs) and [experiment notes](docs/evaluation.md) |

## Interactive chat

Live commands require `DEEPSEEK_API_KEY` in your environment and an interactive terminal. The provider can receive prompts, code and test output. Charges may apply. Work with trusted, non-sensitive code. Host pytest executes code with your OS permissions.


~~~sh
forgecode-dsh chat --sample --send-to-deepseek
# Or work from a trusted repository's committed HEAD
forgecode-dsh chat --repo /path/to/project --send-to-deepseek
~~~

Try a first conversation on the built-in sample.

~~~text
forge> Read the counter. Why is a failed read missing from the execution count?
forge> :test
forge> Fix the issue and add a mixed-outcome test.
forge> :diff
forge> :test
forge> :trace
forge> :quit
~~~

Run `forgecode-dsh sessions` to find the ID. Use `forgecode-dsh chat --resume SESSION_ID --send-to-deepseek` with the ID printed at startup. ForgeCode keeps the working copy, runtime history and test logs under `$XDG_STATE_HOME/forgecode-dsh` (default `~/.local/state/forgecode-dsh`). This local history may include private code and prompts. Keep it private. The first model prompt starts one dsh process. Further prompts reuse that process and its SDK session. Quitting stops the process. A resumed chat restores history on the first new prompt. An interrupted prompt is never resent automatically. Inspect `:diff` before continuing.

Run `python scripts/benchmark_chat.py` from the checkout to [compare second-turn times](docs/evaluation.md#chat-runtime-lifecycle) using a local model fixture. The benchmark checks the history received by the model in both paths.

| Chat command | What you get |
| --- | --- |
| `:help` | Command guide. Both `:` and `：` work. Unknown commands stay local |
| `:status` | Base revision, changed files, last reply and whether the latest pytest result matches the current file hashes |
| `:files` | Exact file list for the private copy |
| `:diff` | Display changes and export `review.patch` for manual review. Superseded drafts are archived as `review-stale-*.patch` |
| `:test` | Confirm and run pytest on a fresh copy. The next prompt includes a bounded preview when the files still match |
| `:trace` | Runtime mode (`start`, `reuse`, `resume`), turn outcomes, tool requests, errors, approval waits, reported usage and host test outcomes |
| `:memory` | List this project's note keys and the selection for the next prompt |
| `:use KEY` | Add one saved note to the next prompt |
| `:clear-memory` | Clear the pending selection and keep the saved notes |
| `:quit` | Exit and keep local state for later |

By default, chat imports selected committed UTF-8 files including Python, JS/TS, Rust, Go, Java, HTML, CSS and Markdown. It skips untracked changes, hidden paths, symlinks, files above 256 KiB and some sensitive filenames. See [workspace.py](src/forgecode_dsh/workspace.py) for the full filter. Ordinary code can still contain credentials. Check `:files` before sending a prompt. Maximum 250 files and 4 MiB per snapshot. The model can request approved edits and new files, with no shell access through the tool guard. Only Python projects with `tests/` have a built-in test runner. A copy is not a security sandbox.

## Project memory

Save a reference for a trusted Git checkout. These commands run locally without an API key. Use the repository root.

~~~sh
repo=/path/to/trusted-repo
printf '%s\n' 'A failed read counts as an execution.' | forgecode-dsh memory --repo "$repo" put counter
forgecode-dsh memory --repo "$repo" list
forgecode-dsh memory --repo "$repo" get counter
~~~

`put` reads one line interactively or multiple lines from stdin. Use `put --replace counter` to overwrite or `remove counter` to delete. Keys accept 1–48 letters, digits, underscores or hyphens, with no leading hyphen. Each note must contain nonblank UTF-8 text, at most 8,192 bytes, without NUL.

Notes are private, plain-text files under `$XDG_STATE_HOME/forgecode-memory` (default `~/.local/state/forgecode-memory`), grouped by the resolved checkout path. Branches in the same directory share notes. Keep the state directory outside the checkout.

**Review notes before sending them to DeepSeek.** Choose either live command below. Repeat `--memory KEY` to select several notes. By default, ForgeCode attaches none.

~~~sh
forgecode-dsh chat --repo "$repo" --memory counter --send-to-deepseek
forgecode-dsh repair "$repo" --memory counter --send-to-deepseek \
  --task "Fix the failing counter test and add a regression test"
~~~

Chat attaches the selected notes as JSON to the next prompt. This also works with `--resume` for sessions with a saved project ID. Samples and older sessions without that ID have no project memory. Repair attaches notes on the first attempt only. Even after `:clear-memory` or local deletion, session history can send earlier notes back to DeepSeek.

## Context and tool budgets

ForgeCode estimates `4 + ceil(UTF-16 code units / 4)` tokens per text block. These limits leave user instructions and prior history intact. Total input and billing remain uncapped.

| Option | Applies to | Estimated tokens |
| --- | --- | --- |
| `--budget` | Each pytest log preview in `repair`, `demo` and `benchmark` | 5–100,000, default 1500 |
| `--context-budget` | Selected notes and current pytest evidence together per prompt in `chat`, `repair` and `demo` | 128–100,000. Chat defaults to 2048. Repair and demo default to `min(100000, max(2048, budget + 128))` |
| `--tool-budget` | Each successful direct `read`, `grep` or `glob` result containing a single text block in `chat`, `repair` and `demo` | 0 (default, off) or 128–100,000 |

ForgeCode reserves up to half the context budget for available test evidence, fits whole notes and uses the remaining space for the preview. If a note is missing or the selection cannot fit, no prompt is sent. In chat, use `:clear-memory` and select fewer notes. A clipped tool result can hide the relevant line. Narrow the search or request a smaller line range before editing.

Compare the default (`--tool-budget 0`) with `--tool-budget 256` on a synthetic project using a scripted local model. From the installed checkout, choose a fresh output directory. The script saves `comparison.json` and both runs. The trace shows prompt estimates and tool text sizes before and after clipping. It records note counts and size estimates without note keys or bodies.

~~~sh
python scripts/benchmark_context.py --out runs/context
forgecode-dsh trace runs/context/bounded --compare runs/context/native
~~~

## Delegate a background review

Run a read-only review while you continue working. The host first runs pytest.
Two dsh agents inspect the source and tests in parallel, each with its own process,
workspace, history and tool guard. A lead receives both reports to propose a repair.
Each analyst must successfully read a file. The host keeps all writes and patch
acceptance in the foreground.

Try the offline fixture. Replace ID with the 12-character job ID printed at launch.

~~~sh
forgecode-dsh jobs start --sample --pause-after analysis
job=ID
forgecode-dsh jobs wait "$job"
forgecode-dsh jobs resume "$job"
forgecode-dsh jobs wait "$job"
forgecode-dsh jobs result "$job"
forgecode-dsh demo --review-job "$job" --retry
~~~

The first wait stops at the analysis checkpoint. Resume runs the lead. The last
command demonstrates handoff with a fresh baseline, a failed first repair and a
verified retry. Demo approvals are scripted unless you use `--ask`.

For a **live** review use `jobs start --repo /path/to/project --task "Diagnose the failure" --trust-tests --send-to-deepseek` with `DEEPSEEK_API_KEY` set.
Both flags and the key are required again on live resume. Use only trusted Python
code with a `tests/` directory. Pytest runs with local OS privileges. Code, task,
test output and findings may be sent to the provider and incur charges. Live
reviews cannot edit files, run arbitrary shell commands or approve any changes.

- `jobs list` and `jobs status ID --json` show progress. `jobs result ID` displays the private plan.
- `jobs pause ID` finishes the current batch. `jobs cancel ID` requests a terminal stop.
  `jobs wait ID --timeout 60` only controls how long the caller waits.
- `jobs resume ID` explicitly retries unfinished roles after a pause, failure or
  interruption. The optional `--timeout` on start or resume applies per worker.
  Completed checkpoints survive restart. An unfinished call can run again and be billed again.
- Use `repair /path/to/project --task "Fix the failure" --review-job ID --send-to-deepseek`
  to pass the proposal to a foreground repair. Match the original revision,
  Python layout, file bytes and modes, and `--working-tree` choice. The first prompt
  includes the proposal as untrusted data within one third of the attachment budget.
  Approval and verification still apply to every repair.
- The Linux host or WSL distribution must stay running. Keep `$XDG_STATE_HOME/forgecode-jobs`
  (by default `~/.local/state/forgecode-jobs`) private. It contains local plaintext
  snapshots, model history, reports and checkpoints. The `trace` command accepts
  a job directory to show overlapping roles without private text.

See the [development roadmap](docs/roadmap.zh.md) for scope and planned evaluations.

## Inspect a run offline

ForgeCode records a separate `trace.json` in each run or chat directory. Compare the same scripted task with one and two turns. Use fresh output paths.

~~~sh
forgecode-dsh demo --retry --out runs/two
# Stops after the incomplete first repair. Exit 1 is expected here.
forgecode-dsh demo --retry --max-attempts 1 --out runs/one
forgecode-dsh trace runs/two --compare runs/one --html comparison.html
forgecode-dsh trace runs/two --json
~~~

Open the HTML in a browser. The standalone view uses Chinese labels, allows filtering by turn, operation and outcome, and makes no network requests. It refuses to overwrite an existing file. The terminal and JSON views use English field names. `--compare` subtracts the reference from the current run. Compare like tasks and environments. A longer accepted run and a short failed run answer different questions.

In chat, `:trace` still shows local history. Use `forgecode-dsh trace /path/to/session --html chat.html` for an offline view that excludes idle time between commands. Old v0.3 sessions only start accumulating this trace with their next recorded action. The trace reader does not synthesize missing events from old reports.

The projection omits prompts, file names, paths, raw model text, tool arguments and call IDs. It still reveals activity, relative timing, test counts and model usage. Treat the containing directory as private. Reports, test logs, patches and the original conversation can contain sensitive content.

See [timing and cost conventions](docs/evaluation.md#trace-accounting) before interpreting these numbers.

## Local edits

By default, both `chat --repo` and `repair` read the committed tree. Add `--working-tree` to use the **current on-disk contents** of eligible paths that exist in the starting commit and remain tracked in the index. New, staged-only additions and untracked paths stay out of scope. A file edited after staging contributes its last saved contents. Missing paths, links and unsupported data can block the snapshot. The model can receive these local edits. Pick a trusted repository and review the mode before continuing.

~~~sh
forgecode-dsh chat --repo /path/to/project --working-tree --send-to-deepseek
~~~

The snapshot is frozen when a chat starts. Resuming that session retains the copy. `:diff` shows changes relative to that starting copy. A chat draft has no delivery checks against the current checkout.

## Verified repair workflow

Chat keeps you in the loop and can export a draft at any time. For a stricter Python workflow, `repair` withholds the patch until the old tests and new regression checks pass. Try the deterministic version first.

~~~sh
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

## Evaluate repairs

`eval` runs the entire repair workflow on a versioned suite. `benchmark` still
compares log previews only. Start with one matched pair. No API key is needed.

~~~sh
forgecode-dsh eval list
forgecode-dsh eval run --case tag-dedup --policy native --out runs/pair
forgecode-dsh eval report runs/pair
~~~

Open `runs/pair/index.html` to compare results and follow each trial to its trace.
The reference script makes the intended change. The partial script misses a Unicode
edge case. Both should pass the public suite and add a red/green regression.
Only the reference change should pass the independent checks on this task.
These scripted controls measure the pipeline. Real model performance remains unmeasured.

Run the full matrix in stages. Use a new private Linux directory for each experiment.

~~~sh
forgecode-dsh eval run --out runs/calibration --seed 42 --repeats 2 --limit 4
forgecode-dsh eval resume runs/calibration
forgecode-dsh eval report runs/calibration --json
~~~

The default selection covers four isolated Python bugs, two scripted profiles and
two tool-output policies. Repeat `--case`, `--model` or `--policy` to select a subset.
Use [the evaluation protocol](docs/evaluation.md#paired-python-repairs) for live model
comparison, pricing, pairing rules and limitations. A complete run may include failed
repairs. Only fully accepted trials export a patch.

### Compare tool results on a large Python file

Select all four policies explicitly to compare them on the same tasks and scripted profiles.
The default remains `native` plus `bounded`. `focused` uses the same 256-token estimate
as `bounded` and prioritizes the first matching Python function named in the task.
A line-based heuristic can omit imports, related code or a later definition. Follow the
omission notices and read the missing ranges when necessary.

~~~sh
forgecode-dsh eval run --out runs/four-policies --repeats 2 --seed 42 \
  --policy native --policy bounded --policy focused --policy adaptive
~~~

The optional `adaptive` policy fills spare space with nearby lines. Test files that fit
within 1,024 estimated tokens survive intact. Reading a clipped file again opens the
same wider window. The choice affects tool results only. Telemetry records the
first host prompt fingerprint, dsh pre-step durations and post-session regression
checks. See [the v0.9 protocol and limits](docs/reliability.md).

For real Python projects, add `--tool-budget 256 --focus-symbol function_name` to
`repair`. Add `--adaptive-preview` to enable the wider windows. You can supply up to eight simple function names. Existing approval and
file access rules still apply. The [performance notes](docs/performance.md) cover
the timing boundaries, partial observations, local fixtures and paired results.

### Measure the cost of a second read

The opt-in `adaptive-v2` policy compares sending the whole result with the estimated
cost of a preview followed by a possible full reread. It keeps the fourfold recovery
limit. The default assumption of 0.75 is configurable, and only applies to this option.
The original four tasks, default scripted profiles and default live behavior are unchanged.

~~~sh
forgecode-dsh eval run --out runs/lengths --length-sweep --repeats 2 \
  --model script-reference --model script-reread \
  --policy native --policy adaptive --policy adaptive-v2 --reread-probability 0.75
~~~

For `repair` on a trusted project, add `--tool-budget 256 --reread-probability 0.75`.
You can still name a function with `--focus-symbol`. The previous `--adaptive-preview`
flag alone keeps the earlier behavior. See [the experiment and its limits](docs/rereads.md).

On Linux, the private dsh child temporarily excludes network information from
Node diagnostic reports during the first pre-step. This avoids a synchronous
reverse lookup observed while initializing session storage. See the
[isolated reproduction and timing limits](docs/report-dns.md).

### Check a proposed regression before approval

Use `repair --self-check` on a trusted Python project to request independently
derived boundary cases. The opt-in dsh hook parses a new Python test before
approval and requests revision for unsupported drafts, including direct large
integer comparisons. It never executes the draft. Approved tests still run with
local privileges. Review them carefully. This heuristic can reject valid constants
and miss incorrect expressions.

~~~sh
forgecode-dsh eval run --out runs/preflight --case timeout-units --model script-boundary --policy native --policy self-check --repeats 2
~~~

This loopback fixture deliberately proposes a bad expectation and has a scripted
revision. It checks the workflow. In two paired rounds on the same synthetic
timeout task, DeepSeek Flash passed both trials per policy. Both self-check
drafts passed preflight immediately. Recovery after feedback remains unmeasured.
See [the paired results and mutation test](docs/preflight.zh.md#同一任务的反序对照).
The private runtime now releases its extracted native packages after shutdown.
Host tests discard passing fixtures as they finish. See the
[reproduction, limitations and cache measurements](docs/preflight.zh.md).

## Compare log previews

~~~sh
forgecode-dsh benchmark --budget 1500 --json
forgecode-dsh benchmark --synthetic
python -m pytest -q
~~~

The default benchmark runs pytest on four controlled variants of the same failure. At the default budget, the focused preview retained all four evidence markers in 4/4 logs. The local head/tail baseline retained them in 2/4. See [the exact missing evidence and limits](docs/evaluation.md). This measures text retention. Model solve rate, latency and billed token savings are open questions.

## Live Python repair

**Use only trusted, non-sensitive Python projects in a disposable environment.** Pytest executes local code, including approved edits, with your operating system permissions. Copying a directory and reducing the child environment do not sandbox Python. Review each approval before accepting. Code, task text and failure logs can be sent to DeepSeek and charges may apply.

Set `DEEPSEEK_API_KEY` through your environment. Use an interactive Linux terminal. For a small repository you own, the command form is

~~~sh
forgecode-dsh repair /path/to/trusted-repo \
  --task "Fix the failing counter test and add a regression test" \
  --send-to-deepseek --strategy pytest --budget 1500
~~~

The CLI exports UTF-8 `.py` blobs from Git `HEAD` into a temporary directory. Only an explicit `--working-tree` includes local edits to tracked files. Untracked files, non-Python assets, build configuration and repository metadata stay outside the model workspace. Use simple filenames, a `tests/` directory, at most 250 Python files and 4 MiB of Python source. Install trusted test dependencies in the environment. Plugin auto-loading is disabled.

Both `repair` and new `chat` sessions support root imports and one optional setting from the committed root `pyproject.toml` (regular file up to 256 KiB). The host recognizes `pythonpath = ["src"]` or `pythonpath = "src"` under `[tool.pytest.ini_options]`. It records a boolean for later checks and ignores other configuration. Pytest uses a fresh host configuration and an explicit test root. Check the snapshot if your tests depend on other paths, assets or plugins.

Repair starts only on a reproducible failure. If the initial run reports `baseline_error`, `baseline_empty`, `baseline_skipped` or `baseline_timeout`, inspect `before.log`. A green baseline returns `no_reproducible_failure`. Each repair reserves an unused file in the pinned tree starting at `tests/test_forgecode_regression.py` and continuing with `_2.py`, `_3.py` and so on. Existing tests remain protected.

### Bounded repair

The live command uses `deepseek-flash` with one turn by default. Opt into at most three turns (including the first). Each turn can make multiple provider calls and each write requires fresh approval. Additional turns can increase charges.

~~~sh
forgecode-dsh repair /path/to/trusted-repo --working-tree \
  --task "Fix the failing Python tests and add a regression case" \
  --max-attempts 2 --timeout 180 --send-to-deepseek
~~~

After a changed candidate fails ordinary assertions, the host sends a bounded pytest preview to the same dsh session. It can also request an absent regression test. It stops on a denial, interruption, timeout, missing original tests, an unusable test run, a repeated snapshot or an invalid edit. Once added, a regression test stays fixed across retries. The demo's held-out tests never enter the retry prompt. Live mode has no hidden oracle. The earlier [live smoke test](docs/evaluation.md#live-smoke-test) covers one synthetic task.

`--timeout` is shared by the repair turns, including startup and approvals. Each host pytest invocation separately allows 30 seconds. `--budget` controls the estimated size of **each** pytest preview. Neither option caps provider billing.

The output directory contains `report.json` with ordered `attempts`, `events.jsonl` with attempt numbers, and per-attempt `after.log` and `after.xml` under `attempt-01/`, `attempt-02/` and so on. Root-level `agent` and `after` describe the latest completed turn and retest respectively. Use the final `status` and `delivery` to decide whether to review the patch.

| Delivery | What the host checked |
| --- | --- |
| `checked` | Tests, the pinned snapshot and `git apply --check` against the checkout at delivery |
| `head_only` | A verified patch against the pinned commit only. Existing local edits were excluded and still differ. Review in a clean checkout of that commit |
| `fixture` | The local demo and its additional acceptance tests |
| `workspace_changed` or `patch_conflict` | No patch exported. Inspect changes and start from an updated snapshot |

No checkout is locked. Recheck the diff and run `git apply --check /path/to/changes.patch` in the intended checkout before applying it yourself.

## Ownership and contribution

DeepSeek Harness owns the model loop, JSON-RPC, native tools and approval transport. This repository implements the [repair contract](src/forgecode_dsh/workflow.py), [SDK orchestration](src/forgecode_dsh/runtime.py), [tool scope](src/forgecode_dsh/guard.mjs), [test runner](src/forgecode_dsh/checks.py), [project notes](src/forgecode_dsh/memory.py), [prompt assembly](src/forgecode_dsh/context.py), [tool previews](src/forgecode_dsh/tool_preview.mjs), [log preview](src/forgecode_dsh/preview.py) and [comparison](src/forgecode_dsh/replay.py). The JavaScript guard and tool previews use the dsh Cordis plugin interface. The rest is Python.

Contributions should include a small, synthetic failure case, the expected verdict and a test. Run `python -m pytest -q` for the full suite or `python -m pytest -q -m "not integration"` to skip dsh process tests. Avoid provider keys, private traces and third-party repositories in examples.
