# What survives a short pytest preview?

A developer debugging a failed call needs the test name, the observed and expected counts, a useful source location and the final outcome. Can a small rule-based extractor preserve those details when logs are dominated by progress output?

## Reproduce

~~~sh
forgecode-dsh benchmark --budget 1500 --json
forgecode-dsh benchmark --budget 128 --json
forgecode-dsh benchmark --synthetic --budget 1500 --json
~~~

[replay.py](../src/forgecode_dsh/replay.py) generates one failing test with 50,000 lines of noise. Each run changes how many lines bypass pytest capture. Remaining lines appear in captured stdout. Both renderers consume the very same file. A hit requires a failure ID, an exact count comparison, the source frame with line number, and the failed-test summary. An assertion repeated in the short summary counts.

| Live lines | Captured lines | Head/tail missing | Pytest preview missing |
| ---: | ---: | --- | --- |
| 0 | 50,000 | None | None |
| 25,000 | 25,000 | File and line | None |
| 49,200 | 800 | File and line | None |
| 50,000 | 0 | None | None |

Reference run on Linux x86-64, Python 3.12.3 and pytest 9.1.1 with a 1,500 estimated-token cap. Average preview estimates were 1,500 for head/tail and 65 for pytest. [Per-case output](replay-1500.json) lists missing markers. All four outputs from both strategies contained the assertion comparison. The gain here is retaining the source frame.

[preview.py](../src/forgecode_dsh/preview.py) first keeps a short log intact. For an oversized recognizable log it groups failure IDs, assertion differences, frames and error details, collapses repeats and reserves room for the final summary. Up to 32 distinct snippets per category and 900 characters per scanned line are considered. Unknown formats fall back to a head/tail slice. The estimator uses four overhead units plus one per four UTF-16 code units, rounded up. It approximates a single text block, excluding the rest of the prompt and all provider accounting.

The separate `--synthetic` probe places hand-written markers at four offsets in 50,000 lines. It uses a different hit criterion and should be reported separately. Both baselines are implemented locally. Neither benchmark runs a remote model or benchmarks the upstream dsh default policy.

## What to test next

Use a fixed set of distinct trusted bugs, including several where the root cause appears only in captured output. Randomize the order of the two strategies within each task, keep the model, repository commit, tool policy and budget fixed, and repeat each pair. Predefine success using original tests, behavior-specific independent tests, a red/green regression test and patch review. Compare solve rate, failure types, wall time, tool counts and provider-reported usage. Report cases in which filtering discarded useful context. Until then, do not infer solve-rate or cost improvements from marker counts.

## Live smoke test

One run used the official DeepSeek provider, model ID `deepseek-flash`, dsh SDK 0.2.3a3, Python 3.12.3 and pytest 9.1.1 on Linux x86-64. The input was a temporary Git repository containing the demo's original three tests and counter code. The model received the failing pytest output and a request to diagnose the problem and add a mixed-outcome test. The local scripted endpoint and the reference patch were not used in this run.

The model called `glob`, `grep`, three reads, `edit`, `write` and two more reads. A human or supervising operator must inspect and approve each edit. The original suite had one failure. The expanded suite passed all four tests. Running the new test separately reproduced the bug on the old code and passed after the change. The smoke test checked the CLI's repair contract without the offline demo's hidden cases. The result is one observation on a synthetic task. No production performance or solve rate is implied.

## Session recovery

A separate manual run on the sample used a real model and a unique task label. The first turn diagnosed the issue without editing. After the CLI exited and reopened, the model recalled the label and proposed the edit. One approval timed out. The source remained unchanged. A subsequent explicit resume and approval produced the edit. Running pytest from the host passed the three original tests. No additional test was requested in this chat trial.

This incident illustrates why the two commands have different contracts. Chat can help investigate an issue without ever touching files. Its `:diff` output is always for review. Only `repair` enforces a new red/green regression test. The chat transcript and model reply are separate from host verification.

## Chat runtime lifecycle

How long does the second question take if the terminal stays open? Run `python scripts/benchmark_chat.py` from an installed checkout. Each trial uses a fresh sample workspace, a real dsh process and a loopback endpoint with a fixed reply. The script checks the order of the previous question, reply and new question in the second model request. It also checks SDK construction counts, lifecycle labels, turn completion and the absence of tool calls.

| Second turn | SDK instances over two turns | Median of four trials |
| --- | ---: | ---: |
| Exit, reopen with `--resume` and ask | 2 | 1,399.44 ms |
| Ask again in the same `chat` | 1 | 23.32 ms |

The [four pairs](chat-lifecycle.json) alternate which mode runs first. Times span the return of the second input to the next CLI prompt, excluding typing time, the prior shutdown and CLI startup before input. This compares two paths in ForgeCode 0.2.1 on WSL2 with Python 3.12.3 and dsh SDK/runtime 0.2.3a3. It isolates local startup and history restoration costs on a short conversation. Remote inference, long histories, tool execution, approval waits, memory use and repair quality were outside this measurement.

[The six-turn test](../tests/test_persistent_chat.py) separately exercises a rejected write, an approved write to the same path, reads before and after reopening, and worker shutdown. [Lifecycle tests](../tests/test_runtime.py) also cover the first approval timing out before any completed turn. The next explicit input recovers the history without replaying the write.

## Reading the trace

[metrics.py](../src/forgecode_dsh/metrics.py) pairs dsh step boundaries by turn and step. A tool request may be declined before execution. Its presence in a trace cannot prove function entry. The approval timer overlaps step and turn time. Tool calls can also overlap. Never add these figures to estimate total latency.

Usage sums SDK fields consistently reported on committed assistant messages. Uncommitted attempts are counted separately. Missing fields are omitted, and unavailable usage is null. These counters do not reproduce a provider invoice. The local timeline omits message bodies and raw tool arguments, but it can include filenames. Raw runtime history and pytest logs may contain sensitive material.

## Trace accounting

Each version 1 trace is a projection onto host monotonic milliseconds. Activity is measured from the start of a repair, or concatenated across chat prompts and host tests. It excludes chat input idle time. Spans inside an agent turn use notification receipt times. The pre-existing `metrics.step_spans` in the private report instead use the dsh event timestamps. Millisecond rounding, buffering and dispatch delays can make those values differ.

| Counter | Interpretation |
| --- | --- |
| `startup_ms` | dsh startup, resume or reuse preparation |
| `dispatch_ms` | Gap between runtime readiness and the first observed step, when both exist |
| `model_ms` | From step start or previous assistant settlement to an assistant message or attempt. May include prompt preparation and backoff. HTTP request latency is unavailable |
| `tool_ms` | Requests through results, including any approval waits. An error result can precede function entry |
| `approval_ms` | Host decision intervals, including waiting for a terminal answer |
| `pytest_ms` | Time spent in the host runner, including copy preparation and report processing |

Within a category overlapping intervals count once. Across categories they can overlap. Do not add them to estimate wall time. Open intervals make that category's duration unknown. Zero can mean no observed intervals or a sub-millisecond interval. The first baseline failure and the isolated regression failure on old code are expected evidence. The loader validates the schema, ignores extra fields, rebuilds counters and rejects files larger than 16 MiB. No uploads or background exporter run. An incomplete, failed or interrupted trace is useful for diagnosis but may lack late events.

`forgecode-dsh trace RUN --input-rate A --output-rate B --cache-read-rate C --cache-write-rate D` accepts decimal prices in the same currency per million tokens. Rates are optional and never fetched. The pinned dsh token format separates uncached input, cache reads, cache writes and output. Reasoning is already included in output. Only complete counters across observed assistant messages are summed. Missing cache counts may be treated as zero only if an exact total proves it. Incomplete turns or attempts without messages prevent cost estimation. The result is an estimate for reported usage, never a provider invoice.

## Model-visible search and read results

Run `python scripts/benchmark_context.py --out runs/context` from an installed checkout.
Compare the traces with `forgecode-dsh trace runs/context/bounded --compare runs/context/native --html context.html`.
Use fresh output paths. Both tasks use a loopback endpoint with scripted decisions and the pinned dsh runtime. No external model, API key or sensitive project is involved.

The fixture puts a known bug between two long comment blocks and adds 70 similarly named files.
Both policies start with the same broad glob, grep and read. The script checks whether the actual read result contains the faulty code before proposing a known edit. When it cannot see the fault, it searches for the function signature and requests 14 lines starting at the observed line number. Pytest, tool calls, approvals, patch generation and the independent regression checks run through the demo workflow.

| One paired fixture on Linux x86-64 | Native | 256 per result |
| --- | ---: | ---: |
| Estimated glob, grep and read text, counted once per result | 5460 | 958 |
| Same text summed across requests, counting history again | 20342 | 5142 |
| Requests to the loopback model | 6 | 8 |
| Read and search results | 3 | 5 |
| Fault visible on first read | yes | no |
| Project tests and independent checks passing | 4 + 3 | 4 + 3 |

The two patches matched byte for byte. The new regression failed before and passed after both repairs.
The bounded trace counts five results, including the two follow-ups. Its own pre-clipping estimate (5673) therefore differs from the native run (5460). Compare the final text totals across runs to account for those extra calls. Absolute paths and the order of filesystem results can change these estimates slightly.

The endpoint counts only text in search and read results with `4 + ceil(UTF-16 units / 4)`. Each unique result is counted once in the first metric. The second counts each appearance in the actual HTTP request history. Both exclude other messages, instructions, edit and write results, tool schemas and protocol overhead. The host measures successful single-text results after downstream dsh policies, before any further processing by the provider. This fixture demonstrates loss and recovery of evidence under a scripted policy. It does not measure provider billing, solve rate or real-model latency.

## Paired Python repairs

The suite `python-repair-v1` uses four fixed, synthetic Python projects. Each has three public tests, one initial failure and three independent checks outside the model workspace. The model must also add a regression. Run `forgecode-dsh eval list --json` for specifications and SHA-256 fingerprints.

| ID | Requirement | Example of a failure that matters |
| --- | --- | --- |
| `cache-ttl` | Reject expired or future entries | Reusing an entry at the deadline |
| `tag-dedup` | Trim and compare tags without case distinctions | Treating Unicode case folding as simple lowercase conversion |
| `queue-order` | Stable scheduling within a priority level | Breaking ties using names |
| `timeout-units` | Round milliseconds up to seconds without losing precision | Rounding large integer inputs through floating point |

### Reproduce the controls

~~~sh
forgecode-dsh eval run --out runs/controls --repeats 2 --seed 42
forgecode-dsh eval report runs/controls --json
~~~

The default matrix crosses `script-reference` and `script-partial` with `native` and `bounded`. Each script proposes known changes only after observing a source line via dsh. The reference fixes all four tasks. The deliberately partial script uses inadequate solutions on two tasks. Scripted approvals are automatic and scoped to the built-in fixture. Tool execution, clean copies, regression checks and independent pytest runs are real. Scripted token usage and cost are null. All tasks and solutions are published, so this suite measures the grading workflow and behavior on these examples. It is unsuitable for claims of unseen-task generalization.

- `native` keeps dsh's normal tool results. `bounded` activates the v0.5 plugin with a per-result limit of 256 estimated tokens on eligible read, grep and glob calls. Every arm gets the same host hint about omitted lines. The opt-in `focused` variant preserves the same budget while favoring the function named in the public task. Optional `adaptive` also includes neighboring lines, gives test files up to 4× the target when they fit and expands rereads after clipping. A separate `--skip-skills` experiment omits the dsh skill tool and its automatic catalog for the entire matrix. It changes what the model sees and is off by default. See [the v0.9 protocol](reliability.md) and [timing and context measurements](performance.md). The log preview and host attachment budgets stay at 1500 and 2048.
- Use a seeded permutation of cases and model/policy combinations. In the first round of each pair of rounds, neighboring tasks get opposite orders. On round two each task receives its own reversed order. Pairing records the number of identical SHA-256 fingerprints of the first host message. The digest excludes provider system messages and later turns. Historical manifests retain the old seeded order for reporting. Each trial starts from a fresh copy and dsh session. A fixed seed controls assignment order only. It cannot eliminate host load, provider caching or model variance.
- Pass criteria include an initially reproducible failure, changes within scope, the original suite intact and green, a new regression failing on the old code and passing on the new one, all independent checks green and delivery of a patch. The agent session ends before the independent tests. Their results never drive a retry. Missing or skipped tests fail closed. Independent checks may be absent if a prior gate failed.
- Acceptance rate divides accepted trials by all recorded trials in a group, including errors. Inspect `failure_counts` and `finished` against `planned`. `public_only` counts public passes with observed hidden failures. A missing measurement stays null. P50 values use available observations. Wall time includes startup, tests and manual waiting. Tool calls count requests, including requests that can be denied. Tool tokens estimate eligible result text once per result, excluding repeated history. Patch lines count inserted and removed lines across source and tests for accepted trials only. Patch size and digest indicate scope and byte equality. They do not measure maintainability.
- `pairs` aligns by case and repetition with the other axis fixed. Right wins and left wins count discordant acceptance outcomes. Each median delta uses right minus left for pairs with both measurements. Pairing on incomplete runs may exclude trials. Compare acceptance and failure types before comparing time, especially when one side fails early.

### Read recovery experiment

`--length-sweep` selects three sizes of the same timeout task. It is mutually exclusive
with `--case`. You may also select `timeout-short` or `timeout-long` individually.
The optional `script-reread` profile performs discovery, reads the module and public
tests, and requests the module again once if it observed a ForgeCode omission marker.
It may still use a targeted search if the line is missing. The historical profiles
retain their original behavior and remain the only two default scripted models.

`--policy adaptive-v2` estimates the returned text of a preview plus a possible reread.
Select `--reread-probability P` in [0,1] to vary the assumed probability (default 0.75).
This is a fixed experiment parameter captured by the manifest. Raw tool error messages
and structured responses pass through without clipping. `source_tokens` sums successful
measurable source reads. Each trial counts distinct clipped sources, those successfully
read again on a later step before an edit, and those returned untrimmed with the original
estimated length. Matching lengths alone do not prove equality. Test reads are excluded.
Group ratios require observed counts and a nonzero denominator.

For fresh evaluations, optional `first_step.details` samples the first session flush,
skill snapshot and native load plus event loop active/idle times during the pre-step hook.
These intervals can overlap. The observer restores the original methods, forwards the
original calls, and exports only millisecond counters. A missing gauge stays unknown.
See [the protocol](rereads.md) for examples.

### Select a provider

The pinned dsh runtime supports the model IDs below in our adapter. The local integration tests redirect its transport to a loopback endpoint and check the outgoing model ID and approval decisions. They do not establish current account availability, prices or real model results.

**The following example sends synthetic code and test output to DeepSeek and can incur charges.** Set `DEEPSEEK_API_KEY` securely in a Linux terminal. Inspect every edit and generated test before approving. Pytest runs locally with your user permissions. Use an isolated test environment for untrusted output. When an approved new test fails, the host may rerun it on the synthetic reference after closing the agent. Diagnostics never change acceptance, send reference answers to the model or retry a paid request. Repair elapsed time excludes this separate diagnostic run.

~~~sh
forgecode-dsh eval run --out runs/live-pair --case cache-ttl --policy native \
  --model deepseek-flash --model deepseek-v4-pro --max-attempts 1 \
  --send-to-deepseek --trust-tests
~~~

Only the selected cases and models run. Omitting `--policy` runs the two original policies. Select `focused` or `adaptive` explicitly to include the named-function preview. A separate directory is required for offline controls. Use `--prices path/to/rates.json` to supply your own nonnegative decimal prices in the same currency per million tokens. The JSON object maps each priced model ID to `input_rate` and `output_rate`, with optional `cache_read_rate` and `cache_write_rate`. Missing required usage or rates, incomplete model turns or uncommitted model attempts suppress the corresponding estimate. A group total requires a known estimate for every recorded row. These figures do not replace billing statements.

### Recovery and data handling

The new private output directory contains `manifest.json`, `checkpoint.json`, `evaluation.json`, `index.html` and `runs/NNNN/` with per-trial traces, private reports, code and pytest logs. Keep it on a Linux filesystem. Share only reviewed reports and relative trace pages. The dashboard is self-contained except for links to those pages.

`--limit N` stops after N new trials. `eval resume DIR` checks the saved order, code and case hashes, environment, prices and prior results, then runs only unrecorded trials. For live resume pass both consent flags again. Completion checkpoints are atomic at trial boundaries. An interrupted trial may have sent a paid request and may run again in a fresh directory. Recorded failures are retained. Use a new directory to rerun them. `eval report DIR` reads the saved checkpoints without calling a model. Exit code 0 indicates a recorded evaluation, including ordinary rejected patches. Runtime or evidence errors can return 1. Invalid input returns 2.
