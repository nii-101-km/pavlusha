# Pavlusha 0.18.0

## Local research journal

- Enable the web journal with `--research-dir`. Import versioned folio catalogs, compare sides and trace repeated references to their original CSV lines.
- Propose hypotheses, record evidence and objections, and keep a history of decisions. A local dialog can read one selected project. Agent contributions require both `--research-agent-write` and permission in that dialog.
- Preview a local MetaPavlusha review of a hypothesis and its linked comparisons. Reviews are tied to a specific version. Large comparisons may be summarized, with cited rows retained.
- Preview and download Markdown or JSON reports with source versions and SHA-256 hashes. Keep the original CSV files to reproduce the comparison.
- Dialogs can now explain step and output limits. Check saved work before retrying an interrupted task.

## Upgrading from 0.17.0

The journal is off by default. Give it a private directory outside the agent workspace. Existing dialogs keep their original permissions. PavCore stays at 0.1.0.

# Pavlusha 0.17.0

## Dialog memory, MetaPavlusha and sleep

- Give each new web dialog a private memory core with `--dialog-cores`. Dialogs can share a profile and workspace while keeping separate notes. The global core is shared and the Meta core stays separate.
- Browse notes, inspect revisions and edit or archive entries with explicit permissions. Concurrent edits are checked against the saved version.
- Chat with MetaPavlusha using a local model. Set generation defaults for new chats. Manual note editing and agent writes have separate grants. Agent writes are off by default.
- Run sleep manually to update a dialog’s core from completed exchanges. Add `--sleep-idle-seconds` to queue successful tasks for processing during idle time. Foreground web tasks take priority. Progress is saved between runs.

## Upgrading from 0.16.0

Back up your private memory database and launcher data before upgrading. Existing dialogs retain their bindings. The names `meta` and `global` are reserved regardless of case. Check individual scope names before enabling memory. Use a trusted single-user machine and trusted local model servers. PavCore stays at 0.1.0.

# Pavlusha 0.16.0

## Local web interface

- Create dialogs, keep drafts and history, answer questions, rename and archive conversations.
- Follow streaming output, pause to clarify a task, resume it or request a stop. A single worker handles the queue.
- Open the task panel to review plans, committed actions, token counts and previews of supported files written by the latest run.
- Check first-turn tool availability offline before starting a task. Open read-only memory views for scopes explicitly granted to the launcher.
- Terminal launch and the PavCore 0.1.0 dependency remain unchanged.

# Pavlusha 0.15.0

## Changes

- Inspect a supported JSON profile before starting a model with `python -m pavlusha.preview examples/glimmer.full.config.json`. Preview uses an empty temporary workspace and distinguishes declared tools, tools advertised to the model, and tools available on the first turn. It rejects external factories, memory profiles, and managed servers.
- Grant `web_get` separately from shell networking with `--web-get` or `{"factory":"web_get","settings":{"allow_network":true}}`. The tool makes one HTTP(S) GET in a Bubblewrap process without the workspace. It rejects credentials in URLs, reports redirects without following them, and reads up to 16,000 bytes of text for the response. The process timeout is 15 seconds.
- Use `--folders-json` on Linux to give Bubblewrap up to 64 non-overlapping workspace folders. Supply both `read_only` and `read_write` arrays. Two empty arrays hide the workspace. This mode disables automatic project mapping and excludes explicit project maps, delegation, Android, and extensions.
- Restrict enabled actions with a top-level `tool_allowlist` in JSON or the corresponding Python argument. Include `finish`, required project actions, and any authorized nested tools alongside `execute_program`. Turn-specific restrictions still apply.
- Enable read-only memory tools with the `memory` factory, a private `directory`, and an `individual_scope`. The agent can read global and individual notes. Set `include_cores` explicitly to include memory cores in the context.
- Python applications can build Meta agents and opt into idle memory processing with `SleepSession`. Publishing requires explicit permission. Note writes and refutations have separate grants.
- Add `--gui --dexter-port PORT` to enable `gui_act` for one mouse gesture. This grants a local Dexter server access to private display frames, pointer state, and the instruction. Check the resulting screenshot before retrying an uncertain gesture.

## Upgrading from 0.14

For sessions using these features, keep the same ordered folder policy, action permissions, memory settings, and Dexter port when resuming. Start a fresh session to change them.

## Pavlusha 0.14.0

Pavlusha now runs on [PavCore 0.1.0](https://github.com/nii-101-km/pavcore).
The Linux CLI and local web launcher share the same modular agent runtime.

### Changes

- Assemble agents from JSON profiles or module lists. Choose tools, model adapters, and sandbox permissions per task.
- Delegate work to local agents, coordinate two peers, or run background workers from Codex. The local Perplexity Computer executor supports queued jobs, cancellation, and change reports.
- Resume sessions from a journal. The agent can correct rejected arguments before any command runs. An action with an unknown outcome blocks automatic replay.
- Manage llama.cpp servers across sessions and temporarily release a model for GPU work. Optional KV snapshots preserve context during supported operations.
- Use isolated file, GUI, browser, document, diagram, and Android tools on supported Linux systems.

### Upgrading from 0.13

Start a new session and use the 0.14 profiles. The old session format is incompatible.
Keep existing workspaces and journals backed up. Review tool grants before running a profile.
