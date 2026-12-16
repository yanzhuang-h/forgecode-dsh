# Changelog

## 1.0.0 · 2026-12-16

The previous public snapshot was 0.2.1.

- Work in a private copy, discover saved chats with `sessions`, resume without replaying the previous prompt, and use `:help` for local actions. Unknown commands starting with either `:` or `：` stay local.
- Reproduce a Python failure, approve edits, test a new regression against old and new code, and export a verified patch. Opt in to bounded retries or a snapshot of tracked local edits.
- Run two read-only analysts and a lead reviewer in checkpointed background jobs. Pass a completed plan to a matching foreground repair.
- Select project notes explicitly. Control context and tool previews. Review approval delays, model usage and test results in offline HTML timelines.
- Compare models and tool policies on synthetic tasks with paired order, checkpoints and held-out tests. The optional test preflight can reject correct constants. It remains off by default.
- Inspect the installation with `doctor` and `--version`. End the lifetime of extracted native dependencies with the SDK process. Keep passing pytest workspaces out of long-lived test caches.

### Upgrade notes

Keep earlier environments for unfinished evaluations. The [upgrade guide](docs/installation.md#keep-state-across-upgrades) covers the tested transition from 0.9.2rc1. Earlier public versions have no blanket migration guarantee. Linked session metadata and directories writable by other users are rejected. Use an absolute state path.

### Scope

Linux x86-64 and WSL2 with Python 3.11 and 3.12 form the release test matrix. The dsh SDK and runtime are pinned to 0.2.3a3. Live use can send code to DeepSeek and incur charges. Host tests require trusted code. The background team produces a plan and cannot merge changes. See the [evaluation notes](docs/evaluation.md) for the distinction between scripted and live model runs.
