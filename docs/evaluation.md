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
