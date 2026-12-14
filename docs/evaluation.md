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
