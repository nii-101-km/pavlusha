# Pavlusha 0.18.0

**English** · [Русский](README.ru.md)

<p align="center">
  <img src="assets/pavlusha.png" width="420" alt="Pavlusha at the kitchen table with a bowl and spoon">
</p>

Pavlusha is a Linux agent built on [PavCore](https://github.com/nii-101-km/pavcore).
Give it a task and a dedicated directory. It can plan the work, run commands in
Bubblewrap, inspect the results, and ask you questions along the way. Start
from the terminal or use the [web launcher](#local-web-launcher).

[Installation](#installation) · [Configuration](#json-configuration) · [Codex workers](#local-workers-for-codex) · [Perplexity Computer](docs/computer.en.md) · [Release notes](CHANGELOG.md)

[Dialog memory](#per-dialog-memory-cores) · [Automatic sleep](#automatic-sleep) · [Meta settings and notes](#meta-settings-and-notes) · [Research journal](#research-journal)

## Installation

You need Python 3.10+, Linux, Bubblewrap with user namespaces enabled, and
a model server that supports structured responses.

Download both wheels from the [0.18.0 release](https://github.com/nii-101-km/pavlusha/releases/tag/v0.18.0).
In an active virtual environment, run
`python -m pip install ./pavcore-0.1.0-py3-none-any.whl ./pavlusha-0.18.0-py3-none-any.whl`.
Use `pavlusha` in place of `./run-pavlusha.sh` in the examples.

Place [PavCore 0.1.0](https://github.com/nii-101-km/pavcore) and Pavlusha
in sibling directories named `pavcore/` and `pavlusha/`. Run the following
commands from `pavlusha/` to install both projects in editable mode.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ../pavcore -e .
python -m unittest discover -s tests
```

## Run your first task

Start the model server separately. Set `--url` and, if necessary, `--model`
to match your server. You can replace `--preset` with `--model-config`
and a PavCore `ModelConfig` JSON file. The default key variable is `PAVLUSHA_API_KEY`.

```sh
base=$(mktemp -d)
mkdir "$base/work"
printf '13\n29\n' > "$base/work/input.txt"
./run-pavlusha.sh --preset glimmer-task --url http://127.0.0.1:18087/v1 \
  --workdir "$base/work" --session-dir "$base/session" -- \
  'Add the numbers in input.txt, write the sum to result.txt and verify it.'
```

The agent can write to the workspace mounted at `/work`. Use a dedicated
directory for each task. **Keep the session directory private and outside
the workspace.** It contains prompts, reasoning, commands, and results.

To resume, pass `--resume` with the original task, directories, and mode.
Completed sessions return the saved answer. Pavlusha saves a snapshot before
the first request, so you can resume even if generation stopped before the
first action. Missing snapshots, invalid JSON, and gaps in history block
recovery. Preserve the session for diagnosis and inspect the workspace.

If the journal records the start of an action but no result, Pavlusha
blocks automatic resumption. Check the files before starting a new session.
**Session logs from 0.13 are incompatible with 0.14 and 0.15.**

## Local web launcher

Run `./run-pavlusha-web.sh` from the repository root or use `pavlusha-web`
after installation. Open [the local page](http://127.0.0.1:8765/).
Use `--port` to change the port and `--terminal` to select a compatible
alternative to GNOME Terminal.

Enter absolute paths to a trusted JSON configuration and an existing
workspace. Review the modules and enter a task. The launcher opens the CLI
in a separate terminal. You can save the settings as a template. The module
list includes built-in factories and external factories from the selected
configuration. Supply required parameters in the JSON file first.

Templates, generated configurations, and sessions live in
`~/.local/share/pavlusha-web` by default. Set `--data-dir` to change it.
Keep it outside the workspace. The launcher listens on loopback only.
Use it on a trusted machine and keep the port private.

### Browser dialogs

Load a trusted configuration, select modules and enter an existing working
directory. **Create dialog** saves the task as a draft. Review it and select
**Send** or press Ctrl+Enter. **Dialogs** reopens the history. You can still
launch a task in a separate terminal.

The launcher processes browser tasks one at a time. An answer to an agent
question resumes its session. After completion, sending another message starts
a new task without copying previous messages into the model context. Closing
the browser tab leaves the task running. If the result is uncertain, check the
workspace before starting another task. The launcher never retries it automatically.

Open **•••** in a dialog to rename it or choose **Archive**. Archived dialogs
are read-only. Open **Archive** in the sidebar and select **Restore** to bring
back a dialog with its history and draft. Archiving keeps the data on disk.
A running or queued task, an unanswered question or an uncertain result
blocks archiving.

Use **Preview tools** after loading a configuration or **Permissions** in
a dialog to check the selected modules offline. The table shows which
actions appear in the model schema and which are available on the first
turn in an empty workspace. This includes the profile's `tool_allowlist`.
Availability can change during a run. The preview does not test OS permissions
or start a model. Changed profiles, managed servers, external modules and
unsupported configurations show an unavailable preview.

Open **Task** in a dialog to see the latest run. It shows the first 100
plan items when `project_state` is enabled, the last 100 committed actions,
context compactions and token counts for the last reported request. A dash
means the count is unavailable. The context bar compares input tokens with
the configured capacity. It does not measure KV cache reuse.

Private snapshots under `task_panel/` in the launcher data directory include
plan objectives, action names, statuses and counters. Objectives may contain
project details. The panel omits raw prompts, reasoning, tool arguments and
tool output. Older runs without a snapshot have no panel data.

Under **Task → Files**, select a file to preview it. The private snapshot
keeps relative names, IDs and SHA-256 revisions for up to 20 recent outputs
from direct `write_file`, `replace_text` and `drawio_export` actions.
The launcher reads the file on demand and rejects changed files and links.
On supported POSIX systems it displays plain UTF-8 text (TXT, MD, CSV, TSV,
JSON up to 128 KiB) and static PNG, JPEG or WebP thumbnails (sources up to
4 MiB and 8 megapixels). Shell outputs are not indexed.

Choose **Pause** and wait for **Paused**. A tool already executing may finish
first. Enter a clarification in its own field and press **Clarify and resume**,
or leave it blank to continue the same task. The next-task draft is separate.
Unsent clarifications are held in the tab until reload. A paused task keeps
the worker occupied. Resume or stop it to let queued tasks run.

For supported responses, a temporary preview shows up to 4,000 characters
of the final summary while the model generates it. Providers that do not
stream a recognizable finish summary show only the completed result.
The preview can change or disappear. Only the committed answer enters history.

**Remove from queue** cancels a task before it starts. If it has already
started, review its current state and choose **Stop** separately. Stopping is
cooperative. Previously completed actions remain in effect. Wait for **Stopped**
before starting a new task. **Check result** means the last action could not be
verified. Inspect the workspace and session before continuing in a new dialog.

The private `dialogs/dialogs.db` under the launcher data directory contains
plaintext messages, drafts, paths and module names. Keep this directory private.
Only run one launcher per data directory.

### Per-dialog memory cores

```bash
pavlusha-web --memory-dir "/path/to/private-directory" --dialog-cores --edit-dialog-cores
```

Use an existing private memory database outside the workspace and a local
model endpoint such as `http://127.0.0.1:8080/v1`. Each new web dialog gets
its own core, even when two dialogs share a profile and working directory.
Open **Core** to view the global core and edit the individual one (8192 UTF-8
bytes). Omit `--edit-dialog-cores` for viewing only. Archived dialogs are
read-only. The database must be writable to pin versions for the current
context. Changes apply to the next task or after a context reset.

The launcher keeps the binding across renames and restarts. Reopen with
the same database to continue. Existing unbound dialogs and terminal runs
keep their original settings. If the profile enables the `memory` module,
it must use the same database. Its individual notes use the dialog scope
instead of the profile scope. Cores alone grant no note tools. The model
receives the global and individual cores, never the Meta core through this
feature. Only use trusted profiles, tools and local servers.

### Manual sleep

```bash
pavlusha-web --memory-dir "/path/to/private-directory" --dialog-cores --sleep-model examples/meta.local.json
```

Start a local model server separately and set its address in a copy of the
[example](examples/meta.local.json). The `--sleep-model` flag authorizes model
updates to bound dialogs’ individual cores even when manual editing is off.
Global memory, the Meta core and notes remain unchanged.

After a task finishes, select **Sleep → Run now**. Each run sends the current
individual core and up to 8 visible exchanges or 6,000 characters to the model.
Clarifications are included. Drafts, tool calls and unanswered requests are
skipped. Select **Process next section** if more remains. The database saves
progress together with the result. Review the text under **Core** for mistakes.

Closing the panel keeps the run active. **Stop**, a new web dialog task or a
Meta chat message interrupts a pending request. Committed changes stay saved.
The panel lists the latest 20 events for this dialog since launcher startup
without message text.
### Automatic sleep

Automatic sleep is off by default. Add `--sleep-idle-seconds 60` to the manual
sleep command to wait one minute (range 1–86400 seconds). The launcher tracks
web dialog and Meta chat tasks only. Terminal and desktop activity do not
affect this timer.

Each successful task queues its bound dialog once. Foreground tasks take
priority. After a full idle interval the launcher processes one section.
If more history remains or a foreground task interrupts the run, the dialog
returns to the queue. Errors do not trigger retries.

**Sleep → Pause** suspends automatic processing across this launcher and
keeps the queue. **Resume** restarts the delay. A manual run also works
while paused. It removes the dialog from the queue and processes one section.
**Stop** cancels the current run without requeuing it.

The queue and pause state last until launcher shutdown. Checkpoints persist.
After restarting, run sleep manually or finish another task in that dialog
to continue from its checkpoint.

### Dialog notes

```bash
pavlusha-web --memory-dir "/path/to/private-directory" --dialog-cores --dialog-notes --edit-dialog-notes
```

Open **Notes** in a bound dialog to browse and search its individual notes.
Use `--dialog-notes` with `--dialog-cores` for read access. Add
`--edit-dialog-notes` for version history, editing and archiving existing
notes. Archived dialogs are read-only. If versions conflict, copy your draft
before refreshing the list.

These grants cover all launcher dialogs bound to this database. They do
not enable core editing or grant tools to the model. The launcher's main
**Memory** button keeps its separate access settings.

### Browse memory

Access is off by default. To browse notes, start the launcher with
`pavlusha-web --memory-dir "/path/to/private-directory" --memory-scope project-a`.
Use the existing directory containing `pavlusha-memory.sqlite3` and the
profile’s individual scope. Add `--memory-global` to allow global notes too.
Open **Memory** to search titles and content, browse child notes and view sources.

SQLite opens in read-only mode by default. To edit existing individual notes,
add `--memory-edit` alongside `--memory-scope`. This also enables version history
and archiving. The editor loads the entire note (up to 64,000 characters).
If another client saves first, copy your draft before refreshing. Global
notes remain read-only. The names `meta` and `global` are reserved. Check
existing scope names before upgrading. Access is fixed for the launcher’s lifetime.
Changing the selected profile does not change the visible notes. Any local
client able to load this launcher can obtain its token. Enable memory only
on a trusted single-user machine and keep the database outside agent workspaces.

### Chat with MetaPavlusha

Start a trusted local model server separately. Copy [the example model
file](examples/meta.local.json) and match its URL, backend and model alias
to your server. Use a model JSON file, without a task profile or server
command. The URL must use HTTP on `127.0.0.1` or `[::1]` with an explicit
port and the `/v1` path.

```sh
pavlusha-web --memory-dir "/path/to/private-directory" --meta-model examples/meta.local.json
```

Open **Meta → New chat**. By default, sending a message grants the model access to
the conversation, the global and Meta cores, and read-only tools for Meta’s
own notes. Other dialogs and individual notes are excluded. **Memory cores**
shows the latest stored versions. A running conversation keeps its pinned
versions until the context resets. Start a new chat for fresh versions.

Use an existing writable database for version bindings. The launcher stores
chat history and session journals in plaintext under its private `meta/`
directory, separately for each model configuration and store identity.
Local clients with launcher access can read these chats and cores. Use only
on a trusted single-user machine. Reopen with the same configuration to
continue. Unfinished turns are never retried automatically.

### Meta settings and notes

Open **Meta → Settings** to set reasoning effort, token limit, temperature
and response timeout (up to 3,600 seconds). Defaults are saved per launcher
profile for new chats. Existing chats keep their original settings. The sleep
model has a separate configuration.

**Meta → Notes** shows MetaPavlusha’s long-term notes shared between its
chats in this database. Two independent flags control writes.

- `--edit-meta-notes` lets the user create and edit notes, inspect revisions,
  archive notes and restore them.
- `--allow-meta-write` enables the agent write toggle in Settings. Turn it on,
  save and start a **new chat**. The model can create and update its own notes.
  This grants no core publishing, global writes or access to ordinary dialogs.

Both flags require `--meta-model`. Notes are read-only by default. Write tools
are available for the entire authorized chat without per-write confirmation.
Review changes in **Notes**. Turning the toggle off affects future chats only.
To revoke write access across chats, restart without `--allow-meta-write`.
Chats that required the grant remain available as read-only transcripts.
Launching with the flag again restores the original grants and saved default.

### Research journal

```bash
pavlusha-web --research-dir "$HOME/.local/share/pavlusha-research"
```

The journal is off by default. Give it a private directory outside the
agent workspace. If the directory exists, only its owner may access it.
Open **Research**, create a project and import two UTF-8 CSV catalogs.
Each file can contain up to 1,000 records and occupy up to 64 KiB.

```csv
folio,side
1,r
1,v
2,r
```

Use a positive folio number and `r` (recto) or `v` (verso). Repeated entries
count separately. Changed content under the same label creates a new
version. Importing the same content under that label reuses its version.
Compare two versions to see the original line numbers, counting the header
as line 1. A missing reference alone cannot establish that a leaf was lost.

A new dialog can use one project with a local model and networking disabled.
To let the agent propose hypotheses and record evidence or objections, start
with `--research-agent-write` and grant permission in that dialog. You decide
whether to support, reject or reopen a hypothesis. The journal keeps the reasons.

For a local MetaPavlusha review, also supply `--memory-dir` and `--meta-model`.
Preview the input before sending it. The model sees linked comparisons in
full when they fit. Otherwise the preview marks summaries and cited rows.
Reviews belong to a specific hypothesis version and become stale after edits.
They leave decisions and memory unchanged.

**Export project** previews a Markdown or JSON snapshot up to 8 MiB.
It includes source versions, SHA-256 hashes, comparisons, hypothesis history
and completed reviews. Keep the original CSV files separately. Standalone
32-character hexadecimal strings are replaced with local references or
`[id]`. Check free text for private details before sharing. If a dialog hits
its step limit, inspect the saved journal before retrying.

## JSON configuration

The [Glimmer example](examples/glimmer.task.config.json) grants file tools,
reasoning loop detection, and `finish`. It leaves shell and background processes
disabled. Start the model server separately.

```sh
base=$(mktemp -d)
mkdir "$base/work"
printf '18\n24\n' > "$base/work/input.txt"
./run-pavlusha.sh --config examples/glimmer.task.config.json \
  --workdir "$base/work" --session-dir "$base/session" -- \
  'Read input.txt, write the sum to result.txt and read it back to verify it.'
```

The web launcher offers project profiles for [Glimmer](examples/glimmer.full.config.json),
[NemoChonk](examples/nemochonk.task.config.json), and [Qwen4](examples/qwen4.task.config.json)
with shell, GUI, and planning enabled. Personal `*.task.config.json` profiles
in `~/.config/pavlusha/profiles` take precedence. For strict NInfer calls
use `"action_format": "strict_tool"`.

Replace `/absolute/path/to/...` placeholders in managed server examples.
[Inkling with Expert](examples/inkling.bonsai.expert.config.json) reads
`browser.json` and `inkling.bonsai.expert.json` alongside the profile.
Check the CDP endpoint, target page, and Expert server. The collaboration
profiles share `collaboration.sqlite` beside their configurations, so keep
them in a separate writable directory.

To choose the model on the command line, use a module list. The
[project example](examples/project.modules.json) provides planning, a code
map, shell, processes, image viewing, reasoning checks, and user questions.

```sh
./run-pavlusha.sh --preset glimmer-task --modules examples/project.modules.json \
  --workdir "$base/work" --session-dir "$base/project" -- 'Verify the result.'
```

With `--config`, supply a workspace, session directory, and task. You may add
`--resume`, `--keep-server`, `--enable-server-control`, and diagnostics flags.
Use `--modules` with `--preset` or `--model-config` in place of individual module
flags. Resume with the same configuration. The journal checks the task,
workspace, and project mode, but does not compare the entire configuration.

- Only full configurations have a `runtime` section. Use a `preset` with
  overrides or specify `backend`, `url`, `model`, and other PavCore fields.
  `timeout` controls model requests, `context_tokens` sets the context size,
  and `api_key_env` names the environment variable holding the key.
- Runtime options include `max_steps`, `history_high`, `history_context_high`,
  `review_every`, `live`, `request_trace`, `sandbox`, and `command_timeout`.
  `network`, `gpu_uuid`, and `kvm` grant access and default to off. If set,
  `interactive` must agree with the presence of the corresponding module.
- Each entry in `modules` specifies a `factory` and optional `settings`.
  Pavlusha supplies the journal, context, sandbox, and loop. Without
  `project_state` it adds a plain `finish`. Unknown options and missing
  modules cause startup errors.

| Built-in factory | Settings |
|---|---|
| `shell`, `processes`, `filesystem`, `images`, `reasoning_code`, `project_map`, `interactive`, `finish`, `recent_messages` | None |
| `memory` | `directory`, `individual_scope`, optional `include_cores` |
| `web_get` | `allow_network` |
| `project_state` | `review_every` overrides the global interval. Supports combined reviews. |
| `orchestration` | Optional child `config` and `child_window` |
| `collaboration` | `database`, `participant`, `partner` |
| `gpu_shell` | `gpu_uuid`, `allow_kvm` |
| `token_window` | `tokenizer_url`, `context_tokens`, `retain_fraction`, `single_fraction` |
| `loop_detection` | `max_interruptions`, `reasoning_window_words`, `reasoning_stride_words`, `reasoning_min_lag_words` |
| `programmatic` | `allowed_tools`, `timeout_seconds`, `max_calls`, `output_limit` |
| `office` | Writer and Calc together. `enable_basic_macro` defaults to off. |
| `android9` | `env_dir`, `avd`, `system_image`, `allow_network`, `allow_kvm`, `allow_device_changes` |
| `gui` | `allow_network` defaults to off |
| `drawio` | Optional `executable` path |
| `browser`, `expert` | JSON `config` path. Expert also accepts inline `settings`. |

### Reading long-term memory

The `memory` module is enabled explicitly. A manifest for `--modules` gives
access to searching and reading notes. In `--config`, use the same fields
beside `runtime`.

```json
{
  "modules": [
    {"factory": "memory", "settings": {
      "directory": "private-notes",
      "individual_scope": "project-a",
      "include_cores": false
    }},
    {"factory": "finish"}
  ],
  "tool_allowlist": ["memory_search", "memory_read", "finish"]
}
```

A relative path is resolved from the manifest directory or `module_base_dir`.
Choose a separate private directory outside the workspace and the session
directory. On Linux it must be owned by the user and closed to others
(mode `0700`). On first run Pavlusha creates an empty `pavlusha-memory.sqlite3`
database. Keep it in a trusted directory. Path checking does not protect
against another process simultaneously replacing its components.

The `memory_list`, `memory_search`, and `memory_read` actions are available
for the `global` scope and the profile's `individual` scope. Responses enter
the session history and model requests. These tools cannot write notes.

With `include_cores: true`, the model also receives published blocks from
global and individual memory even without search and read permissions. Their
versions are fixed for the context epoch and restored on `--resume`. Changing
the database, individual scope, or this flag requires a new session. Profile
preview with memory is rejected before the database is opened.

The example above grants search and read access. Add `memory_list` to
`tool_allowlist` to let the agent list notes as well.

### Meta agents and idle memory processing

Python applications can use `build_meta_agent` and `build_global_meta_agent`
from `pavlusha.meta` to manage individual and global memory. Idle processing
with `SleepSession` requires `allow_publish=True`. Writing notes and refuting
hypotheses require separate grants. These features are available only in Python.

Both builders accept `include_meta_cores=True` to include the global core
and MetaPavlusha’s own `meta` core in model requests. This option is off by
default. The store pins both versions for a context epoch, including when
resuming the session. A context reset picks up newer versions. The prefix
does not include individual notes or change tool grants. Use a writable
store for version bindings and a model trusted to receive both cores.

### Restricting individual tools

In JSON for `--modules` or `--config`, restrict actions inside enabled
modules. For example, this `--modules` manifest allows listing directories,
reading files, and finishing the task.

```json
{
  "modules": [{"factory": "filesystem"}, {"factory": "finish"}],
  "tool_allowlist": ["list_directory", "read_file", "finish"]
}
```

Without `tool_allowlist`, all actions of enabled modules are available,
subject to the current phase. An explicit list must include `finish` and,
for `project_state`, `project_init`, `project_update`, and
`project_review_complete`. If `programmatic` has nested tools, include them
and `execute_program`. Initial filling through `ods_create` also requires
`ods_edit`. An empty list, duplicates, and unknown names are errors. On
resume, the permission set must match.

A child agent with an automatically created profile inherits only permitted
actions from its available modules. A separately specified child profile
has its own permissions. Check them before enabling delegation.

The list restricts tool calls. For example, permitted `shell` and
`execute_program` can still write files even when `write_file` is disabled.
Use folder permissions to protect directories.

### Access to individual folders in the CLI (Linux, Bubblewrap)

Without `--folders-json`, the agent sees the whole workspace. To open only
`docs` for reading and `out` for writing, create both folders first and pass
the rules as one argument.

```sh
base=$(mktemp -d)
mkdir -p "$base/work/docs" "$base/work/out"
./run-pavlusha.sh --preset glimmer-task --simple \
  --workdir "$base/work" --session-dir "$base/scoped" \
  --folders-json '{"read_only":["docs"],"read_write":["out"]}' \
  -- 'List the files in docs and save the list to out/list.txt.'
```

Specify both lists. Two empty lists hide all workspace contents. Up to 64
non-overlapping relative paths are allowed, without symbolic links or `.` or
`..` segments. On `--resume`, repeat the same rules in the same order.
Replacing a selected directory requires a new session.

The flag works with both `--config` and `--modules`. Automatic project
mapping is disabled. An explicit `project_map`, Android, delegation through
`orchestration`, and external factories are incompatible with restrictions.
The policy applies to workspace access. External service and network
permissions are configured separately. This mode is not yet available in
profiles and Perplexity Computer.

### External factories

**Use only trusted configurations.** Imports and factory code run on the host
with your privileges. Keep code and JSON outside the workspace. Relative
module paths resolve from the configuration directory or its top-level
`module_base_dir`. The loader leaves Python's import path unchanged.

Install your package in Pavlusha's environment. Add
`{"factory":"my_package.tools:create","settings":{"value":"ready"}}` to
`modules`. Here is an example of `my_package/tools.py`.

```python
from pavcore import ToolModule
from pavcore.tools import Outcome, declare

def create(*, settings, context):
    def invoke(args, ctx):
        return Outcome({"value": settings["value"]})

    module = ToolModule("example", [
        declare("read_value", "Read the configured value.", {}, (), invoke)
    ])
    module.system_instructions = "Read the current value before reporting it."
    return module
```

Each run supplies fresh copies of `settings` and `context`. Context includes
`config_dir`, `workdir`, `session_dir`, `task`, `network`, and `review_every`.
Return a `Module` or a nonempty list or tuple of modules, such as a service
and its `ToolModule`. Declare dependencies in `requires`, acquire resources
in `start`, and release them in `close`.

### Module instructions

Each request combines a base protocol with module instructions. Set
`system_instructions` to a string or implement `system_instructions(self, actions)`.
The method receives a `frozenset` of filtered action names and returns text.
Empty strings are ignored. Calls may repeat, so keep the method free of side effects.

`MODULE` blocks carry module instructions and `ACTION` blocks describe available
actions. Hiding every tool in a `ToolModule` also hides its instructions.
Services can supply instructions without tools. Keep file contents, command
output, and partner messages in results or messages, outside the system prompt.

### Stable prefixes and turn messages

`context_prefix()` runs at startup, on resume, and after a context window
change. It returns text messages with the `user` role. These stay between
the task and the history. For temporary hints, append messages in
`prepare_turn`. They follow the history and expire after the request.

```python
def context_prefix(self):
    yield {"role": "user", "content": self.snapshot_text()}

def prepare_turn(self, tools, messages):
    if self.warning:
        messages.append({"role": "user", "content": self.warning})
    return tools
```

The project snapshot, latest handoff, and code map describe the start of the
window. Action results reflect accepted plan changes. Initial planning and
review reminders appear only when due. A regular review within the same
window keeps the prefix stable.

## Delegation

The parent picks a subtask and input files. The [parent](examples/orchestration.config.json)
and [worker](examples/worker.config.json) examples share a running Glimmer server.

```sh
base=$(mktemp -d)
mkdir "$base/work"
printf '14\n27\n' > "$base/work/input.txt"
./run-pavlusha.sh --config examples/orchestration.config.json \
  --workdir "$base/work" --session-dir "$base/session" -- \
  'Delegate the addition to a child agent with input.txt. Collect only result.txt using collect_agent and verify the contents.'
```

| Action | Purpose |
|---|---|
| `delegate_agent(task, inputs)` | Wait for the child to reply |
| `start_agent(task, inputs)` | Start a background child and return its `child_id` |
| `agent_status(child_id)` | Read status, summary, or question |
| `answer_agent(child_id, answer)` | Resume a child waiting for input |
| `collect_agent(child_id, paths)` | Accept selected changes, including deletions, from a completed job |

Use relative paths. Empty `inputs` starts with an empty workspace. `["."]`
copies everything except symlinks and special files. Files and logs live in
`children/<child_id>` under the session. Collection checks original checksums
and rejects conflicts. Avoid simultaneous edits and allow temporary directory
creation beside the parent workspace.

Set `--child-config` or `orchestration.settings.config` for a trusted child
profile. The default key variable is `PAVLUSHA_CHILD_API_KEY`. For a separate
module file, set `modules`, `base_url`, and `model` with optional `context_budget`
and `max_steps`. With `--orchestration` or empty factory settings, the child
uses the parent model and inherits only enabled `filesystem`, `shell`, `images`,
`reasoning_code`, and `interactive` modules. Network, GPU, and KVM access
stay off. Review explicit profiles separately. Delegation cannot recurse.

Each parent runs one child at a time. Use `delegate_agent` when sharing a
parent-managed server. With `preserve_kv`, the parent saves its slot and
restores it on return. Check `kv_status`. History remains available without
snapshots. Background jobs require a separate server or a shared external
server. Retrieve results with `agent_status`. These jobs do not notify Codex.

On Linux, `--child-window` or `"child_window": true` opens a read-only
`--watch` terminal when available. Closing it leaves the child running.
The parent answers questions through `answer_agent`.

## Collaboration between peers

Two agents use separate sessions and one SQLite database. Create a fresh
database outside both workspaces for each pair and task. The example shares
files. With separate workspaces, only messages, plans, and votes are shared.

```sh
base=$(mktemp -d)
mkdir "$base/work"
cp examples/collaboration.*.modules.json "$base/"
for name in alice bob; do
  ./run-pavlusha.sh --preset glimmer-task \
    --modules "$base/collaboration.$name.modules.json" \
    --workdir "$base/work" --session-dir "$base/$name" -- \
    'Agree on a plan. Alice writes the sum of 14 and 27 to result.txt. Bob checks it. Exchange results and finish.' &
done
wait
```

Alternatively, pass `--collaboration-db`, `--participant`, and `--partner`,
swapping names for the second agent. Use `partner_send`, `partner_read`, and
`partner_wait` to communicate. Waits last up to 30 seconds. Context includes
the latest 12 messages. If the adapter streams reasoning, `partner_nudge`
can interrupt before execution up to three times per turn.

`partner_plan_read` returns the revision and proposal. `partner_plan_propose`
checks the revision and the proposal ID it replaces. `partner_plan_accept`
accepts only the partner's current proposal. Agreement does not lock files.

`partner_close_discussion` proposes ending discussion. Both agents must call
`finish`. The first gets `partner_finish_pending` and calls again after the
partner votes. A new work message or plan edit before the second vote resets
agreement. Two votes close messaging. Project mode still requires a local plan.

## Local workers for Codex

`pavlusha.orchestrator` exposes `ask_pavlusha`, `submit_pavlusha`, and
`pavlusha_status` over MCP stdio. The caller chooses a worker, defines the
task, answers questions, and reviews the result. Each job gets separate
`work` and `session` directories. Supply files explicitly. The [worker example](examples/worker.config.json)
allows file operations and questions and expects Glimmer on port 18087.

Install the extra from the repository root. Configure the MCP client with
absolute paths to Python, the profile, and the jobs directory.

```sh
uv pip install -e '.[orchestrator]'
.venv/bin/python -I -m pavlusha.orchestrator \
  --jobs "$HOME/.local/state/pavlusha/jobs" \
  --worker review="$PWD/examples/worker.config.json" \
  --worker check="$PWD/examples/worker.config.json"
```

Assign trusted profiles with minimal permissions to worker names at startup.
Synchronous `ask_pavlusha` handles one call at a time. `max_steps` applies per
answer and zero disables the limit. Use a private jobs directory outside the
project. Inputs, files, and logs remain there until you remove them.

For a single CLI call without MCP registration or the Codex SDK, run the following.

```sh
.venv/bin/python -I -m pavlusha.orchestrator \
  --jobs "$HOME/.local/state/pavlusha/jobs" \
  --worker review="$PWD/examples/worker.config.json" --ask review <<'JSON'
{"task":"Read prices.py, find the error and suggest a fix.","files":{"prices.py":"def total(prices):\n    return sum(prices[:-1])\n"}}
JSON
```

For MCP, include `"worker":"review"`. Supply up to 32 UTF-8 files totaling
1 MiB, without subdirectories. For `status=question`, send the same worker
the `job_id` and an answer in `task`, omitting `files`. This also works after
a restart with the same directory and profile. At `status=finished` review
`message` and `workspace`. Replies are limited to 4,000 characters, with a
`truncated` flag. Treat outputs as untrusted. Changes require manual review
and transfer. Both `--ask` and `ask_pavlusha` block until a reply.

### Background jobs and Codex notifications

On Linux, use `submit_pavlusha` or `--submit` for an immediate `job_id`.
The process survives MCP client shutdown. One worker name can run one job
per jobs directory at a time. A busy worker rejects new jobs. Different names
can run concurrently, though a single-slot server serializes requests.

```sh
jobs="$HOME/.local/state/pavlusha/jobs"
.venv/bin/python -I -m pavlusha.orchestrator --jobs "$jobs" \
  --worker review="$PWD/examples/worker.config.json" \
  --thread "${CODEX_THREAD_ID:?}" --submit review <<'JSON'
{"task":"Read prices.py and check the formula.","files":{"prices.py":"def total(prices): return sum(prices[:-1])"}}
JSON
```

Use `pavlusha_status(job_id)` or
`.venv/bin/python -I -m pavlusha.orchestrator --jobs "$jobs" --status "$job_id"`.
State lives in `<jobs>/<job_id>/result.json`. After `queued` and `running`,
expect `finished`, `question`, or `failed`. Answer with the same profile,
`--thread`, and `--submit` using `{"job_id":"…","task":"15, 27 and 9 rubles"}`.

To watch a running job in a separate terminal, use the following command.

```sh
.venv/bin/python -I -m pavlusha.orchestrator --jobs "$jobs" --watch "$job_id"
```

The watcher shows elapsed time, turns, actions, and generation speed when
available. The final message may contain task data. Ctrl+C stops only the
watcher. Check `--status` after a crash.

`--thread` binds notifications to one thread UUID. For MCP, start a separate
server for that thread. Without this option, notifications are off. After
saving a result, question, or error, the process runs
`codex queue --thread … --message … --resume`. Only worker name, ID, and
status enter the queue. Model text stays on disk. A `notification` value of
`queued` or `queued_with_warning` means the CLI exited successfully. Thread
wakeup is unverified. For `failed` or `unknown`, check manually. There is no
automatic retry. A shutdown can prevent delivery.

## Modes and permissions

By default the agent plans, uses shell and background processes, updates
the plan, and checks progress before finishing. The Python map refreshes at
the start of each context window. Review follows every ten work operations.
Set `--review-every 0` to disable periodic reviews.

- `--simple` keeps shell and finish. `--interactive` adds `ask_user`.
- `--max-steps` limits TaskLoop decisions, including processing results.
  Ten tool calls followed by `finish` and the final reply take 23 decisions
  in a straight run. If the limit interrupts a task, check saved changes
  before starting another run. The default is 100. Zero removes the limit. `--timeout` limits a shell
  command in seconds.
- Host networking, GPU, and KVM access default to off. `--network` shares
  the host network, including loopback, with shell and allows processes to
  request it. `--gpu-uuid` lets shell request the selected GPU. `--kvm` lets
  it request `/dev/kvm`. Background processes last only for the agent run.
  Shutdown sends SIGKILL to the process group.

### Terminal input

Answer `ask_user` with Enter. Terminals with bracketed paste accept a whole
block. For multiline input, enter `/multiline` on its own line, then the
text, then `/send`. This preserves blank lines and indentation and also works
with redirected input. Use `/quit` or Ctrl+D to leave a question pending.
Resume with the same task and session directory to see it before the next request.

In an interactive POSIX terminal, Ctrl+Z pauses after the current action.
`Ctrl+\` interrupts generation at the next cancellation check and discards
a response if the action has yet to start. Both wait for any active tool
to record its result. At the pause, enter a clarification or press Enter
to continue. Multiline commands work here too. After `/quit` or Ctrl+D,
resume interactively. Submitted clarifications survive a failed request.
Ctrl+C exits.

### Repetition and recovery

When an identical sequence of one to three actions and results occurs three
times in a row, the model sees the last cycle and a warning. The full journal
remains intact. User clarifications break the sequence. Turns with saved
images remain visible.

If streaming breaks before execution, use `--resume`. Pavlusha discards
incomplete actions. If execution began and the outcome is unknown, check
the workspace before trying again. Automatic resumption is blocked.

## Live console and request tracing

Both services default to on in the CLI. Flags override `runtime` even with
`--config`. The Python `assemble` defaults are `live=False` and `request_trace=True`.

| Service | CLI flags | JSON field |
|---|---|---|
| Live Console | `--live`, `--no-live` | `runtime.live` |
| Request Trace | `--request-trace`, `--no-request-trace` | `runtime.request_trace` |

Live Console writes the model, modules, steps, streamed reasoning, token usage,
tool calls, and results to stderr. STEP counts TaskLoop decisions and can
skip numbers between requests. Draft JSON is hidden by default. The final
answer goes to stdout. Set `NO_COLOR` to disable color.

**Keep `generation.jsonl` private.** Live Console saves reasoning and response
fragments, including interrupted drafts. `--no-live` disables this file and
progress output. The session still records history in `session.json`.

Request Trace records UTC time, session, turn and request IDs, context epoch,
duration, and available token counts in `events.jsonl`. It omits task text,
action arguments, and model answers. Every retry gets a new `request_id`.
`turn_completed` links a committed turn to its request.

Match `PAVLUSHA_REQUEST` markers in the managed server log by `request_id`
and `begin` or `end`. Look for `server_trace_unavailable` if marking failed
and `journal_only` on external servers without markers. Resume appends
diagnostics without duplicating old turns.

## Managed llama-server and GPU shell

Copy the [Glimmer example](examples/glimmer.managed.config.json) outside the
workspace. Enter absolute paths to the binary and GGUF and replace the zero
UUID with a full ID from `nvidia-smi -L`. `gpu_uuid` selects a GPU for commands.
Use llama.cpp options or `CUDA_VISIBLE_DEVICES` at launch for the model itself.

```sh
base=$(mktemp -d)
mkdir "$base/work"
./run-pavlusha.sh --config "$HOME/glimmer.managed.config.json" \
  --workdir "$base/work" --session-dir "$base/session" -- \
  'Run nvidia-smi via shell_gpu and then shell_released with gpu=true. Compare free memory.'
```

The `model_server` service uses the `llama-cpp` adapter. Provide
`runtime.llama_server` or set `runtime.llama_server_config` to a JSON file
relative to the main configuration with `argv`, `preserve_kv`, and `kv_storage`.
On the CLI, combine `--model-config` and `--llama-server-config`. Add
`--gpu-shell` for unloading and optionally `--gpu-uuid` for command access.
In Python pass a `ModelConfig`, `llama_server`, and `gpu_shell` to `assemble`.

The server runs on the host with your permissions. Trust the files and
arguments before launching. Use a free local endpoint matching `base_url`
and a model alias matching `model`. Logs default to `llama-server.log` in the
session directory. Pavlusha waits for readiness and normally stops its server
on exit. A busy port blocks startup. Use different ports for concurrent
servers. Resuming a completed task skips startup.

- `shell_gpu` runs a command in Bubblewrap while the model remains loaded.
  It also works with an external server and a GPU UUID.
- `shell_released` stops a managed server, runs a command in Bubblewrap, and
  restarts the server. GPU access requires `gpu=true` and an authorized UUID.
  CPU commands can release the model without a UUID.
- Grants in `gpu_shell.settings` apply only to that module. `runtime.gpu_uuid`
  and `runtime.kvm` also apply to ordinary shell. Each configuration permits
  one command GPU. Neither GPU shell tool is callable from `execute_program`.

After unloading, the default is to rebuild context from history.
`preserve_kv: true` requires an exclusive slot and llama.cpp slot snapshots.
The controller sets `--slot-save-path`. Set `kv_storage` to `"ram"` for tmpfs
in `/dev/shm` or `"disk"` for an ordinary temporary directory. A failed
snapshot blocks the command. If command termination is uncertain, the server
stays unloaded. A restore failure stops the session and prevents automatic replay.

### Persistent servers on Linux

`--keep-server` or `runtime.keep_server: true` reuses a local llama-server
between sequential sessions. Supply the complete launch configuration and
the `llama-cpp` adapter. Look for `started` on the first run and `reused`
afterward. Each session has its own history.

The [persistent example](examples/glimmer.persistent.config.json) enables
persistence and child control. Replace the binary and model paths. A CPU
command is enough to test unloading.

```sh
base=$(mktemp -d)
mkdir "$base/work"
profile="$HOME/glimmer.persistent.config.json"
./run-pavlusha.sh --config "$profile" --workdir "$base/work" \
  --session-dir "$base/first" -- 'Use finish to report readiness.'
./run-pavlusha.sh --config "$profile" --workdir "$base/work" \
  --session-dir "$base/second" -- \
  'Call delegate_agent with inputs=[] and the task "Run echo CHILD_OK via shell_released and report its output". Check the result.'
.venv/bin/python -I -m pavlusha.stop_server --base-url http://127.0.0.1:19837/v1
```

**The model occupies VRAM until stopped.** Use `pavlusha-stop-server` or
`.venv/bin/python stop_server.py`. Include `--base-url` if multiple servers
are registered.

The private registry and logs default to `~/.local/state/pavlusha/servers`.
Use the same `PAVLUSHA_SERVER_STATE_DIR` outside the workspace for start
and stop. An active session locks its endpoint. Other launches and stop
requests fail until it closes. Reuse checks launch arguments, KV settings,
`CUDA_VISIBLE_DEVICES`, model name, and process identity. Stop the old
server before changing settings. Shutdown verifies owner, start time,
command line, and Linux boot ID and signals via pidfd. Pavlusha leaves
unrelated processes on occupied ports alone.

### Child session control

`--enable-server-control` or `runtime.enable_server_control: true` allows a
synchronous child to request temporary model unloading, even without
`--keep-server`. Use a managed server with `preserve_kv: true` and one slot.
Enable `orchestration` and `gpu_shell` on the parent. The default child gets
`shell_released` without automatic GPU, KVM, or network grants.

For a custom child, use the same endpoint, `llama-cpp` adapter, model name,
and `gpu_shell`. Leave startup and both control flags to the owner. Set a
child UUID for GPU access. Background `start_agent` cannot control the parent's server.

The owner creates a temporary private Unix socket. It saves the parent's KV
before delegation and the child's before unloading. After the command, it
restarts the server, restores the child slot, and updates the registered PID.
When delegation ends it restores the parent. A lost connection during a command
blocks recovery until termination is confirmed.

## Architecture

`pavlusha/assembly.py` connects services in the agent process. Journal records
PavCore snapshots and forwards committed turns to `committed` hooks during
recording and recovery. `prepare_turn` adds messages and narrows available
actions. ClassicActions uses a shared TurnView for schema and dispatch.
Shell and Processes depend on `sandbox` through the PavCore registry.

## Sandbox service

`SandboxService` manages backend startup, permissions, timeouts, and shutdown.
See `Backend` and `Capabilities` in `pavlusha/services/sandbox.py`.
Pass a trusted implementation to `assemble(..., backend=...)`. It specifies
a shell and sandbox path, implements `start`, `run`, `process`, and `close`,
and enforces OS isolation and cleanup even after partial startup.
`processes=False` disables background tools.

On Linux, `--sandbox auto` and `--sandbox bubblewrap` select
`pavlusha/backends/bubblewrap`. Missing support stops startup. There is no
direct host fallback or Windows backend. Tests can use a simulated shell.

## Images and observations

Project mode offers `view_image` when the sandbox supports file reads.
Use `--no-images` for text models or `--simple --images` for simple mode.
The server must support `image_url` blocks. For Glimmer on llama.cpp supply
a compatible projector with `--mmproj`.

Use a workspace-relative path or a sandbox path like `/work/sample.png`.
Linux rejects symlinks, `..` traversal, and special files. Single PNG, JPEG,
and WebP images may be up to 8 MiB and 4096 pixels per side. WebP converts
to PNG under the same limit. Results include source SHA-256 and transparency.

Viewing sends the image to the model server, potentially repeatedly with
history. PNG and JPEG include metadata. `Observations` stores copies under
`observations/` beside `session.json`. Resume uses saved bytes even if the
source changed. Context trimming leaves files intact. Protect the entire directory.

Modules return `pavcore.tools.Observation` through `Outcome.observations`.
`history` keeps images until trimming, `next_request` shows them once, and
`until_replaced` keeps them until the same module returns another result.

## Files, code, and draw.io

Enable each module separately with a backend supporting `workspace_tools=True`.
On Linux these calls use separate offline Bubblewrap processes even with
`--network`. Arguments arrive as JSON on stdin. Use relative paths without
symlinks or `..`. Parent directories must exist.

- `--filesystem` adds `list_directory`, `read_file`, `find_text`, `write_file`,
  and `replace_text`. Reads and regex searches return one-based line numbers
  and a SHA-256 `revision`. Pass the revision to replace exactly one matching
  fragment. Writes create new files only. Limits are 2 MB per UTF-8 file,
  200 lines or names per call, and 24,000 output characters.
- `--reasoning-code` adds `write_code_from_reasoning` for models returning
  `reasoning_content`. Save a closed Markdown block by one-based `block_index`
  or a previous turn's `block_ref`. Up to 64 blocks totaling 1 MiB survive
  until context trimming or restart. `create` needs a new path. `overwrite`
  replaces the entire file. Saving never executes the code.
- `--drawio` adds `drawio_save` and `drawio_export`. Save uncompressed XML
  with `mxfile/diagram/mxGraphModel/root` up to 2 MB. Export the first page
  to a new PNG up to 8 MiB. Install draw.io Desktop, Xvfb, xauth, and Pillow
  for system Python. If `drawio` or `draw.io` is missing from PATH, supply a
  trusted binary or AppImage outside the workspace with `--drawio-executable`.
  Image viewing is enabled unless you pass `--no-images`.

To test export with the installed application, set its path before testing.

```sh
PAVLUSHA_TEST_DRAWIO=/path/to/drawio.AppImage python -m unittest discover -s tests -p test_workspace.py
```

## Calling tools from Python

`--programmatic` adds `execute_program`. In one turn the model can run Python 3
and call several tools sequentially. Bubblewrap supplies writable `/work`,
system Python, a temporary directory, and a short-lived Unix socket.
The program has no direct host network, GPU, or KVM access.

Nested tools default to none. Repeat `--program-tool NAME` for each grant
and enable the corresponding modules separately.

```sh
--programmatic --filesystem --office \
  --program-tool read_file --program-tool write_file \
  --program-tool ods_create --program-tool ods_edit --program-tool ods_read
```

In Python, pass `filesystem=True` and
`programmatic={"allowed_tools":["read_file"],"timeout_seconds":60,"max_calls":20,"output_limit":8000}`
to `assemble`. An empty dictionary allows programs with no nested tools.
`None` disables the module. This example calls two tools in one `code` field.

```python
from pavlusha_tools import call

source = call("read_file", path="input.txt", count=200)
if "error" in source:
    raise RuntimeError(source["error"])
if source["total_lines"] > len(source["lines"]):
    raise ValueError("Read remaining lines before computing the sum")
total = sum(int(line.split(": ", 1)[1]) for line in source["lines"])
print(call("write_file", path="sum.txt", text=str(total)))
```

Every call must pass the program allowlist, current turn restrictions,
and PavCore schema validation. The tool must support `programmatic=True`.
Initial edits in `ods_create` require `ods_edit` too. Recursion, finishing,
user questions, and visual observations are unavailable. Inspect the returned
dictionary for tool errors. Dispatch rejection raises `RuntimeError`.

The allowlist covers `call`. Python can still write files and launch sandbox
processes. An authorized `shell` retains its own grants, including `--network`.

| Option | Default | Maximum |
|---|---:|---:|
| `--program-timeout` in seconds | 60 | 300 |
| `--program-max-calls` including rejections | 20 | 100 |
| `--program-output-limit` in combined stdout and stderr bytes | 8000 | 16000 |

`--timeout` also applies. Limits are 32,000 code characters, 64 KiB per request,
and 128 KiB per response. One journal action records status, exit code,
output, and the count and list of calls. `returned` only confirms receipt of
a dictionary. Inspect changes before rerunning a stopped or failed program.

## LibreOffice Writer and Calc

`--office` adds 22 tools and enables `view_image` even with `--simple`.
Use `--no-images` for text models. On Debian or Ubuntu install
`libreoffice-writer libreoffice-calc python3-uno python3-pil poppler-utils`.
Check with `/usr/bin/python3 -I -c 'import uno, PIL'`. Poppler renders previews.

```sh
base=$(mktemp -d)
mkdir "$base/work"
./run-pavlusha.sh --simple --office --preset glimmer-task \
  --url http://127.0.0.1:18087/v1 --workdir "$base/work" --session-dir "$base/session" -- \
  'Create report.odt titled Purchases. We bought 12 notebooks at 35 rubles each. Show the total, render the document and check the page with view_image.'
```

Use relative paths and inputs up to 25 MB. `odt_inspect` and `ods_inspect`
return a SHA-256 `revision`. Inspect again if the source changes. Save each
edit under a new name and check the copy for formatting changes.

- Writer creates ODT files, reads paragraphs and tables, replaces exact
  text, inserts paragraphs, lists, tables, and images, and adjusts styles.
- Calc creates ODS files, reads A1 ranges, recalculates formulas, and creates
  and exports charts. `calc_surface_create` embeds a static surface image
  from a numeric grid. `ods_create` accepts initial `edits` for 1–64 cells.
  Set `sheet`, `cell`, and one of `value`, `date`, or `formula`. A new formula
  error after recalculation aborts the save.
- `odt_render` and `ods_render` create a directory with PDF, PNG pages, and
  `manifest.json`. Pass a path from `pages` to `view_image`. Limits are 200
  pages and 72–200 dpi.

OfficeService uses a fresh offline Bubblewrap instance for each call,
even with `--network`. LibreOffice runs headless with a temporary profile.
Input macros and external link updates are disabled. Calls normally take
up to 60 seconds and rendering allows 120 seconds by default. `--timeout`
sets the overall limit.

`--office-basic` with `--office` enables `calc_basic_macro`. Basic runs on
a new workbook, can access the entire workspace, and is saved in the output
ODS. Enable it only for trusted tasks. Shell commands retain their own sandbox
permissions to run programs.

## Android 9 emulator

The Linux `android9` module uses a session device. Defaults are the SDK in
`.android-env/sdk`, AVD `tv28` in `.android-env/avd`, and image
`system-images;android-28;android-tv;x86`. Configure AVD paths for `/work`.

`--android9` alone checks SDK and JDK files. Running the emulator requires
`--network --kvm` including host loopback. JSON requires both `runtime.network`
and `runtime.kvm` plus module grants `allow_network` and `allow_kvm`.
All default to off. This example assumes a prepared environment.

```sh
./run-pavlusha.sh --preset glimmer-task --modules examples/android9.modules.json \
  --network --kvm --workdir "$work" --session-dir "$session" -- \
  'Check the environment. Start the emulator, wait for boot, read the hierarchy and stop it.'
```

- `android_check` checks components, image, and KVM. `android_build_check`
  checks java, javac, and jlink. `android_prepare` uses sdkmanager, accepts
  SDK licenses, downloads packages, and creates the AVD. Use it only if
  you agree to those licenses.
- `android_start` starts dedicated ADB and emulator processes. Keep ports
  5038, 5554, and 5555 free. Wait for `boot_completed` in `android_status`.
  Use `android_logs` for diagnostics and `android_stop` to stop both processes.
  AVD locks are never removed automatically.
- `android_view` supplies a screenshot for the next multimodal request.
  `android_hierarchy` reads the UI tree. Use `android_tap`, `android_tap_element`,
  `android_key`, and `android_text` for input.
- `android_adb` defaults to diagnostics. Broader app and data access requires
  `allow_device_changes: true` or `--android-device-changes`. This restriction
  applies only to ADB. Screen input remains available. Use a test device
  without personal data.

## HTTP without workspace access

The `--web-get` flag allows the agent to make HTTP(S) GET requests through
host networking, including local services. In a profile, add
`{"factory":"web_get","settings":{"allow_network":true}}`. This does not
enable shell networking. The tool makes one request in a separate Bubblewrap
process without the workspace, returns up to 16,000 bytes of text, and does
not follow redirects automatically. The process timeout is 15 seconds. Do
not put secrets in URLs. Response content is untrusted and may enter the
journal and model requests.

## Private display and browser

Install the GUI extras, Xvfb, and X11. The browser also needs Epiphany,
D-Bus, and GSettings. On Debian or Ubuntu use
`xvfb epiphany-browser dbus-daemon libglib2.0-bin`.

```sh
python -m pip install -e ../pavcore -e '.[gui,browser]'
./check-browser.sh
```

The check starts a temporary site and Epiphany in one offline sandbox.
It locates a blue button in the screenshot, clicks it, checks for green,
and closes the session without using a model.

`--gui` enables GuiService and GUI tools. Use a vision model. The following
example assumes a site with an `index.html` and Glimmer with a vision projector.

```sh
./run-pavlusha.sh --preset glimmer-task --gui --workdir /path/to/site \
  --session-dir /path/to/session -- 'Open the site in the private browser and check the buttons.'
```

Each session gets an 800×600 Xvfb display, temporary profile, and private
D-Bus. For an offline site, start the server and browser together.

```json
{"action":"gui_start","command":"python3 -m http.server 8000 --bind 127.0.0.1 >/tmp/web.log 2>&1 & exec pavlusha-browser http://127.0.0.1:8000/","delay":4}
```

Tools include `view_gui`, `click`, `double_click`, `right_click`, `drag`,
`type_text`, `press_key`, `hold_key`, and `gui_close`. Each action supplies
a fresh frame for one request. A pink marker shows the latest gesture.
Screenshots remain in the private session directory. Resume cannot recreate
the old window. `--no-images` disables file viewing but leaves GUI frames enabled.

**Isolation.** Even with `--network`, GUI apps need both `--gui-network`
and `network: true` in `gui_start` for host network access. The Epiphany
helper disables nested WebKit sandboxing because WebKit could not create
another namespace on the test host. The outer Bubblewrap sandbox stays
active with a writable workspace. Use a separate copy without secrets.

### Dexter on the private display

For Linux, install the `.[dexter]` extras and run a trusted local Dexter-1
server with binary protocol 106 separately. In CLI mode with individual
module flags, add `--gui --dexter-port 8765`, substituting your server's
port. In Python, pass `gui=True, dexter_port=8765` to `assemble`. In an
explicit permission list, include `gui_act` and `gui_start`.

The flag allows sending private window frames, pointer state, and the
instruction to the server at `127.0.0.1`. For authorization, set the same
`DEXTER_SERVER_KEY` in the server and Pavlusha environments. The client sends
the key separately from the tool arguments. Application network access remains off by default.

After `gui_start`, request one gesture, for example
`{"action":"gui_act","instruction":"Click the Apply button."}`. Check the
result from the new frame. If the connection drops, the press may already
have happened. If no frame is available, call `view_gui` first.

## Single-page browser diagnostics

`--browser-config /path/to/browser.json` connects to a running browser via
CDP independently of Epiphany and `--gui`. Install `.[browser]`. Use a test
profile and select one page by exact URL or `target_id`.

```json
{
  "adapter": "cdp",
  "endpoint": "http://127.0.0.1:9222",
  "target_url": "http://127.0.0.1:8000/",
  "allow_evaluate": false
}
```

CDP accepts only local endpoints. Ambiguous selection stops startup.
`browser_diagnostics` reads or clears console events, exceptions, network
failures, and HTTP errors. If supported, `allow_evaluate: true` enables
`browser_evaluate` for JavaScript in the tab. Changes may persist after
a timeout. The controller runs outside the GUI sandbox. Page events and
results may contain personal data and go to the model and journal.

`{"adapter":"module","path":"adapter.py"}` loads trusted host Python code.
Keep the configuration and adapter outside the workspace. Set
`PAVLUSHA_TEST_CHROMIUM` to a Chromium Headless Shell binary for the optional
integration test with a temporary profile.

## Expert consultation

`--expert-config /path/to/expert.json` enables `ask_expert`. Keep this trusted
file outside the workspace. Here is a local Chat Completions example.

```json
{
  "base_url": "http://127.0.0.1:19837/v1",
  "model": "glimmer",
  "transport": "chat-completions",
  "allow_network": true,
  "max_calls": 5,
  "max_tokens": 4096,
  "timeout": 60
}
```

In Python, pass a path or dictionary as `expert_config` to `assemble`.
Pavlusha connects from the host. Even local endpoints need `allow_network: true`
in the Expert settings. The sandbox's `--network` flag is independent.
Use HTTPS remotely. For authorization, set `"api_key_env":"EXPERT_API_KEY"`
and provide the key in the environment. Otherwise no authorization header
is sent. Redirects are disabled.

`chat-completions` and `perplexity-agent` append `/chat/completions` and
`/agent` respectively to the base URL. Set `reasoning_effort` if supported.
All attempts count toward the limit, including network failures. Resume
restores the count from the journal.

The model supplies `question` and optional context text in `context`.
These accompany a fixed instruction. History, files, and tools are never
attached automatically, but the question can include project data. Choose
a trusted server and verify its advice. `execute_program` cannot call Expert.

## Reasoning loops

By default, ReasoningGuard checks streamed reasoning or inspects a complete
response before dispatch. Models without separate reasoning still get
action and result repetition checks. Fenced code blocks are excluded.

| Option | Default | Meaning |
|---|---:|---|
| `--reasoning-window-words` | 240 | Words per sample |
| `--reasoning-stride-words` | 40 | Comparison stride |
| `--reasoning-min-lag-words` | 480 | Minimum distance between sample starts |
| `--max-interruptions` | 2 | Retries per decision |

The detector compares sets of four-word sequences. Two consecutive Jaccard
scores of at least 0.70 interrupt generation. Pavlusha discards the response,
records numeric metrics in `reasoning-loops.jsonl` beside the journal, and
requests a different approach. Exhausting retries stops execution. Closing
a stream may leave a remote server computing. Repetitive prose can also
trigger detection. Disable it with `--no-reasoning-loop` or
`assemble(..., reasoning_loop=False)`. Python also accepts a settings
dictionary with underscore-separated names.

## Recovery before execution

Pavlusha allows one extra attempt for malformed JSON, unknown actions,
truncation, or a recognized stream failure such as a missing `[DONE]`.
Continuing truncated output uses this allowance. Rejected actions do not run.

The same allowance applies if Glimmer proposes `finish` while its reasoning
contains a simulated available tool call such as `shell<|message|>{...}`.
This heuristic cannot verify files or results. A second match stops the run.

Cancellation, permission denial, and errors after tool startup do not
trigger this retry. If `pending` remains, inspect the workspace manually.
Pavlusha never replays an uncertain action automatically.

## Working context

WorkingContext builds requests from a journal window. By default it requests
review after 200 turns or when the previous prompt used at least 85% of the
configured context. Set positive `--context-tokens` to the model slot size
(default 32768) and `--history-high` to a turn count. Set
`--history-context-high 0.85` or `runtime.history_context_high` strictly
between zero and one. Without `prompt_tokens` only the turn threshold applies.
This check runs after a response. It cannot predict the next prompt size
or reserve output space.

During project review only `project_review_complete` is available. At a
planned context change the agent accepts a handoff, updates the map, and
retains up to three complete turns. The task, user replies, current plan,
and latest handoff remain available. Simple mode trims without review.
`--review-every 0` disables only periodic operation reviews.

Choose one optional retention policy in place of the default.

- `--recent-messages` or `{"factory":"recent_messages"}` retains up to three
  complete turns since the previous trim without a tokenizer.
- `--token-window` or `{"factory":"token_window"}` selects whole text messages
  from the end. A result can survive without its preceding call. The default
  budget is 25% of the window. The newest message may take up to 40%.
  Encountering a message above that threshold discards the selected segment.

Set the binary and model paths in the [CPU example](examples/liquid.cpu.config.json).
To use the policy elsewhere, add this entry to `modules`.

```json
{
  "factory": "token_window",
  "settings": {"retain_fraction": 0.25, "single_fraction": 0.4}
}
```

Require `0 < retain_fraction <= single_fraction <= 1`. Any module context size
must match `runtime.context_tokens`. Token Window submits each candidate's
text to the model server's `/tokenize` endpoint without the trailing `/v1`.
Use a separate `tokenizer_url` only with a server you trust with task data
and results. The model key stays with its original endpoint. Only `content`
counts toward the budget. Old hidden reasoning is omitted. Instructions,
pinned replies, images, and chat formatting can consume additional space.

The journal commits completed actions before tokenization. On failure,
restore connectivity and use `--resume`. Successful selection saves the first
message position in `session.json` to avoid counting the same segment again.

After `ProviderContextOverflow`, Pavlusha can retry without prior turns or
the map. It keeps information about the last action. The map returns at the
next planned trim.

Project State requires a checkpoint from an accepted `project_init` or
`project_review_complete`. Recovery restores the plan, handoff, and operation
count. Files and history remain intact. A second overflow at the same
checkpoint stops execution even after resume. `project_update` does not
grant another retry. Without Project State, one retry is allowed per request.
Journal recovery never reruns tools.

`session.json` stores the complete history, epoch, and visible window
boundary together. A new epoch can include some earlier messages and resets
repetition detection. Rewriting the whole journal after each action can
be expensive in long sessions.

## Profile preview without a model

From the repository root, run `python -m pavlusha.preview examples/glimmer.task.config.json`.
The preview uses an empty temporary workspace and a placeholder task named `Preview`.
The JSON contains the first system instruction and the schema before adapter
transformations. The `declared` field lists registered actions, `advertised`
lists actions from the schema, and `available_now` lists actions available
in the current phase. For example, at project start the schema may include
shell, although only `project_init` is available.

Supported modules include shell, finish, filesystem, project_state,
interactive, processes, project_map, images, loop_detection, web_get, gui,
recent_messages, and reasoning_code. Other modules, external factories,
`module_base_dir`, managed servers, and memory profiles cause the preview
to fail. It does not check whether external services work.

## Upgrading from 0.14

Back up the journal and inspect the workspace before migrating from 0.14.
Compatibility with every 0.14 session has not been verified.

When resuming, keep the same ordered folder policy, action permissions,
memory settings, and Dexter port. Start a new session to change them.
