# Contributing

Start with a small reproducible case. Describe what the developer tried, what failed, and how to tell whether the change worked. Use synthetic repositories and scripted responses for routine tests. Keep private logs, source files, keys, prompts and model transcripts out of issues and patches.

## Local checks

Use Linux with Git and Python 3.11 or 3.12 in a private virtual environment.

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
forgecode-dsh doctor
python -m pytest -q -m "not integration"
python -m pytest -q
forgecode-dsh benchmark --json
~~~

The full suite starts real dsh processes with scripted loopback replies. It includes an installed CLI test from a temporary directory. Keep the same temporary root for repeated tests so pytest can rotate the last failed run. The [upgrade drill](docs/installation.md#keep-state-across-upgrades) additionally requires two installed versions and isolated Linux namespaces.

## What reviewers look for

- Add a test that fails before your change. Include an error, denial or interruption case when modifying tool execution or recovery.
- Preserve explicit provider consent, per-write approval and the separation of proposed changes from host verification. Keep held-out tests outside the agent's workspace.
- For benchmarks, report the task version, model source, prompt changes, ordering, number of trials and failure counts. Separate approval time from model time. Provide a command that runs on synthetic data.
- For packaging changes, build the wheel and source archive from a clean tree. Install the wheel into a fresh environment outside the checkout. Run `doctor`, `demo --retry` and `trace`, and verify the resulting patch with Git.

Use a focused pull request with the commands and results you actually ran. Explain any compatibility changes and update the English or Chinese guide for user-facing behavior.
