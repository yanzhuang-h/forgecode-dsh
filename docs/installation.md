# Installation, upgrades and troubleshooting

[Quick start](../README.md#start-here) · [中文使用指南](guide.zh.md) · [Release notes](../CHANGELOG.md)

## Pick an environment

Use a Linux terminal with Git and Python 3.11 or 3.12 on x86-64. WSL2 is supported. Create the checkout, virtual environment, saved state and private run directories on a Linux filesystem. The Python wheel depends on a platform-specific DeepSeek Harness runtime. Native Windows and macOS are outside the supported host configuration.

For a downloaded release, keep the wheel, source archive and `SHA256SUMS` together. Check their digests in that directory, then use the wheel in a fresh virtual environment. The checksums cover the two uploaded Python packages. GitHub's automatically generated source snapshots have different bytes.

~~~sh
sha256sum -c SHA256SUMS
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./forgecode_dsh-1.0.0-py3-none-any.whl
python -m pip check
forgecode-dsh --version
forgecode-dsh doctor --json
~~~

For a source build, extract `forgecode_dsh-1.0.0.tar.gz` and run `python -m pip install .` in its root. A developer checkout can use `python -m pip install -e .`. Use the same virtual environment for the CLI and the trusted dependencies your project's tests import.

## Check the installation

`doctor` checks the host, Python, Git availability, importable dependencies, the bundled Linux executable and search helper, packaged hooks and report templates, the state location, and a temporary private directory with a file lock. It does not run a model, send requests, inspect source code or validate provider credentials. Use `demo --retry` to exercise the installed runtime. Choose an unused path for `--out` and a new file for `trace --html`.

| Symptom | Next steps |
| --- | --- |
| Missing executable or unexpected version | Activate the intended environment. Compare `command -v forgecode-dsh` with `python -m forgecode_dsh --version`. Reinstall from one release in a fresh environment. |
| Dependency or runtime failure | Run `python -m pip check`. Both dsh packages are pinned to 0.2.3a3. Confirm executable permissions and a compatible platform wheel. |
| Temporary or state check fails | Choose absolute local paths for `TMPDIR` and `XDG_STATE_HOME`. Check write permission, space, Linux ownership and support for exclusive file locks. |
| A saved chat is missing | Check the account and state location. `sessions` inspects names and file timestamps only. It skips incomplete entries and linked metadata. Inspect ownership before changing permissions. |
| Chat is already active | Finish the open session in its terminal. Avoid deleting lock files. After an interruption, review `:diff` before issuing another prompt. |
| No changes.patch | Read the final status, `before.log` and `after.log`. A rejected operation, a missing regression, a failed baseline or a changed workspace can stop delivery. |
| Missing imports in a project | Install trusted dependencies in the active environment. Check the committed source layout and snapshot limits in [live repair](../README.md#live-python-repair). |
| Long elapsed time | Inspect the approval and model spans in `forgecode-dsh trace RUN_DIR`. Approval time consumes the shared repair deadline. |
| Version mismatch on evaluation resume | Inspect with `eval report RUN_DIR`. Resume in the original environment or create a new matrix and keep the previous results separate. |

For `demo` and `repair`, exit 0 indicates an accepted patch and 1 indicates a completed run without acceptance. `doctor` returns 1 if any check fails. Argument and setup errors generally return 2. Commands that use a real provider require explicit opt-in, an API key and a terminal. A local copy does not isolate untrusted test code.

## Keep state across upgrades

Stop foreground chats and allow background jobs to finish or reach a paused checkpoint. Keep the old environment and a private backup of the state before upgrading. Install into a separate virtual environment. Do not point two active versions at the same chat or job. The default state root is `~/.local/state`. An absolute `XDG_STATE_HOME` overrides it.

| Local data | Inspect after upgrading |
| --- | --- |
| `forgecode-dsh/` | `forgecode-dsh sessions` shows IDs and save times. Reopen the same saved copy with `chat --resume ID --send-to-deepseek`. Prompts are never automatically replayed. |
| `forgecode-memory/` | `forgecode-dsh memory --repo /path/to/repo list` shows keys for the same repository path. Attach notes explicitly. |
| `forgecode-jobs/` | `forgecode-dsh jobs list` and `jobs status ID` show checkpoints. Inspect the result before resuming work. |
| Your evaluation directories | Keep each manifest, checkpoint and its runs together. A changed implementation can inspect an old report but cannot add trials to it. |

A session directory must be owned by the current user and inaccessible to group and other users. Its parent must not be writable by others. If an older installation created group-writable storage, inspect the owner and contents first. Move trusted state to private storage before reopening. Do not recursively change permissions on unrelated files.

The [upgrade drill](../scripts/check_upgrade.py) exercises 0.9.2rc1 to 1.0.0 on synthetic data. It checks real SDK session history, a private edit, exported patch bytes, explicit memory selection, paused job recovery and an unchanged old evaluation checkpoint. It requires Linux user, PID and network namespaces, Git and iproute2. The model endpoint runs on isolated loopback. No provider account is required.

~~~sh
python3 scripts/check_upgrade.py --old-python /path/to/old/bin/python --new-python /path/to/new/bin/python
~~~

## Storage and support

The runtime removes its own extracted package cache when it closes. An abrupt machine shutdown can leave temporary files. Persistent chat copies, job reports, evaluation folders and patch exports remain for review. Keep those private. Check for active jobs and back up any work you need before removing your own old runs.

For a bug report, include the version, affected command, expected result, observed status and a minimal synthetic example. Redact paths and identifiers. Keep keys, original repositories, private transcripts and full run directories out of public reports.
