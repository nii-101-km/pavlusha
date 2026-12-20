# P.A.V.L.U.S.H.A.

<p align="center">
  <img src="assets/pavlusha.png" alt="P.A.V.L.U.S.H.A. mascot eating at a table" width="280">
</p>

Pavlusha is a project agent powered by a local or remote model API. This checkout
is version 0.13.0 and uses an event-driven kernel and trusted, pluggable
Python modules. See the [0.13.0 notes](docs/release-0.13.0.md) and the
limitations below.

## Requirements and installation

Use Linux, Python 3.12, `bubblewrap`, and enabled user namespaces. A compatible model
server must be available for the agent to run. GUI tools also require Xvfb and X11;
ODT/ODS tools require LibreOffice and Python UNO; rendering also requires Poppler and fonts.
On systems where UNO is packaged separately, install the system Python UNO
bindings matching LibreOffice: the adapters invoke `/usr/bin/python3`, not the
project virtual environment. Writer image operations and Calc surface rendering
also need Pillow available to that system Python; surface rendering expects
DejaVu Sans fonts under `/usr/share/fonts/truetype/dejavu`. The draw.io module requires a local draw.io Desktop
executable for PNG export and a graphical environment. Neither application nor
model weights are bundled.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
# For tests, also install:
pip install -r requirements-test.txt
python -m unittest discover -s tests
```

Check the version in the environment with `python agent.py --version` or
`python project_state_agent.py --version`. Both entry points use
`pavlusha_agent.__version__`. Installable Python package metadata is not yet provided;
run the commands from the project checkout.

## Running Pavlusha

To launch the local web interface with the prepared `.venv` (or an active
virtual environment):

```sh
./run-pavlusha-web.sh
```

Open `http://127.0.0.1:8765/` to configure a task and reusable templates.
Agent activity remains in a terminal. See the [web launcher guide](docs/web-launcher.md)
for configuration and requirements.

Use `./run-pavlusha.sh` to run the project with its prepared Python environment.
It uses an active virtual environment or the project’s `.venv`; set
`PAVLUSHA_VENV` to use a different one. The script checks Python dependencies
and passes its arguments to `project_state_agent.py`. It does not install packages
or configure the model server. For example:

```sh
./run-pavlusha.sh --config examples/liquid.cpu.config.json \
  --workdir /absolute/work --session-dir /absolute/session -- 'Describe the task'
```

Before running, configure the paths and settings for your model and server.
The live terminal startup panel lists the loaded module names; some modules,
such as Browser and Expert, may require additional configuration to be active.
In the assembly `runtime` configuration, `max_steps: 0` removes the turn limit;
positive values retain a bounded run. Stopping, pauses and other error handling
continue to apply.
For visual browser setup and local web apps, see the
[browser guide](docs/browser-setup.md). Run `./check-browser.sh` to check the browser dependencies and open a local test page in the private GUI.

Prepare separate, non-nested directories for the work files and the technical session.
Choose an assembly configuration with model, server and module settings:

```sh
python project_state_agent.py --config examples/liquid.cpu.config.json \
  --workdir /absolute/work --session-dir /absolute/session -- 'Describe the task'
```

Session journals can contain prompts, tool arguments, outputs and image data.
Protect the session directory using your operating system's permissions; Pavlusha
does not itself enforce a private mode on a supplied directory or every session file.
Do not publish session logs or place secrets in tool arguments.

Examples cover Glimmer, Mistral NemoChonk, Liquid, Qwen, Ornith, Inkling and Perplexity with a local child agent.
The example model configurations and their adapters and modules are:

| Model / setup | Adapter | Example configuration | Modules |
| --- | --- | --- | --- |
| Qwen3.8-27B | `llama-cpp` | [qwen.native.config.json](examples/qwen.native.config.json) | Shell, Project State, Project Map, Images, Processes, GUI, GPU Shell, Loop Detection, Interactive |
| Qwen4-35B-A3B | `ninfer` | [qwen4.ninfer.config.json](examples/qwen4.ninfer.config.json) | Same module set as Qwen; attached server |
| Glimmer 1.5 30B | `llama-cpp` | [glimmer.task.config.json](examples/glimmer.task.config.json) | Same module set as Qwen; attached server |
| Mistral NemoChonk 95B | `ninfer` | [nemochonk.task.config.json](examples/nemochonk.task.config.json) | Same module set as Qwen; attached server |
| Qwen4-35B-A3B (Task) | `ninfer` | [qwen4.task.config.json](examples/qwen4.task.config.json) | Same module set as Qwen; attached server |
| Ornith-1.5-35B-A3B | `llama-cpp` | [ornith.config.json](examples/ornith.config.json) | Shell, Project State, Loop Detection |
| Inkling 2 Mini | `ninfer` | [inkling.ninfer.config.json](examples/inkling.ninfer.config.json) | Same module set as Qwen; attached server |
| LFM3-1.7B (Liquid) | `llama-cpp` | [liquid.cpu.config.json](examples/liquid.cpu.config.json) | Shell, Finish, Loop Detection, Token Window |
| Perplexity parent with local child | `perplexity-agent` | [arishka-pavlusha.config.json](examples/arishka-pavlusha.config.json) | Shell, Finish, Orchestration, Interactive |

Select a **Local task profile** in the launcher or pass its file to `--config`.
The launcher prefers matching files in `~/pavlusha-dev/configs` over bundled examples.
Start the server separately with a context of at least 32768 tokens per slot.
Use llama.cpp with alias `glimmer` on port 18087 and `--reasoning-effort medium`,
or NInfer with structured output and alias `nano` on 18081 or `qwen4-35b-a3b` on 8080.
These three Pavlusha task profiles use temperature 0 and up to 8192 output tokens.
The profiles explicitly request reasoning effort `medium` for Glimmer, `high` for
Mistral NemoChonk and `medium` for Qwen4. Review enabled tools before launch.

The NemoChonk task profile enables `"ninfer_strict_action_tool": true`
(`--ninfer-strict-action-tool` for the agent CLI). Start NInfer with
`--structured-output`. A JSON response format can suppress Mistral reasoning.
This option sends the Worker schema as one strict `submit_action` function
with automatic selection. The adapter pairs previous calls with their results
and accepts exactly one complete call per step. Pavlusha still checks the
original schema and active tools. Plain text or multiple calls stop the step.
Omit this setting to keep the default JSON response format.

For Chat Completions adapters, `"reasoning_effort": "server"` omits the request
field so the server chooses its setting. The original Qwen4 default keeps `xhigh`.

These examples do not
establish compatibility with other models or validate every module in every run.
Browser and Expert require separate configuration. The Perplexity setup requires
an API key and a running local server for the child.

For `shell`, `shell_released`, and `shell_gpu`, network access is determined by
`runtime.network` in the assembly configuration. When enabled, their sandbox
commands share the host network, including loopback. GUI and background process
modules have their own network settings.

The experimental NInfer adapter connects to a separately started NInfer-all
server. Start it with structured output enabled and explicitly configure the
model alias and context budget. The adapter connects to the running server and
does not manage its lifecycle or release its GPU worker. Optional KV snapshots
for sequential delegation require explicit configuration and exclusive server
use. See [NInfer setup and validation](docs/ninfer.md).

The optional [Android emulator module](docs/android9.md) provides session-owned Android 9 testing.

For a workload on a separate NVIDIA GPU, configure `gpu_shell` with the full GPU
UUID shown by `nvidia-smi -L`:

```json
{"factory": "pavlusha_modules.gpu_shell:create_extension",
 "settings": {"gpu_uuid": "GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"}}
```

This adds `shell_gpu`, which runs a bounded sandbox command on that GPU without
unloading the Worker. Choose a GPU distinct from the Worker's GPU. The sandbox
mounts the selected numbered NVIDIA device and sets `CUDA_VISIBLE_DEVICES` to its
UUID. The workload still needs its dependencies and model files in the sandbox.
The existing `shell_released` action remains available for managed Workers.

Modules are trusted Python code and are not sandboxed. `agent.py` runs a minimal
composition with its own CLI. Both entry points support `--help`.

For KVM workloads, opt in separately for each module in the assembly configuration:
`{"factory":"pavlusha_modules.shell:create_extension","settings":{"allow_kvm":true}}`.
The `gpu_shell` module accepts the same setting for `shell_released`; `processes`
accepts it for `process_start`, whose processes persist between turns. Then the
individual action must request `"kvm": true`; other commands do not receive the
device. Only `/dev/kvm` is passed through, and it must be a readable, writable
character device for the current user. This grants KVM access, not general host
device access; networking is a separate permission. Emulator operation may also
require compatible process, display and ADB configuration.

The optional `pavlusha_modules.android9:create_extension` module provides
`android_check`, `android_build_check`, `android_prepare`, `android_start`, `android_status`,
`android_logs`, `android_adb`, `android_view`, `android_hierarchy`, `android_tap_element`,
`android_tap`, `android_text`, `android_key` and `android_stop`. Set `env_dir` to a path inside
the work directory (default `.android-env`), and optionally `avd` (default `tv28`).
Set `system_image` to an installed SDK package such as `system-images;android-28;android-tv;x86` (the default); use an AVD created for that image. For emulator use explicitly grant both permissions in the module settings:
`{"factory":"pavlusha_modules.android9:create_extension","settings":{"allow_network":true,"allow_kvm":true}}`.
Both default to `false`. Network access shares the host network, not only ADB loopback.
The module isolates Android user files under
`env_dir`, and owns the emulator only for the current session. `android_prepare`
accepts SDK licenses and uses an existing official `sdkmanager` to install
the selected image and fixed platform/build-tool package versions; it reports a missing
command-line tools installation rather than installing system dependencies.
Before compiling an app, `android_build_check` checks whether the selected JDK has
executable `java`, `javac` and `jlink` in the shell sandbox. Pass `java_home` to
check a specific JDK; the check does not verify version compatibility.
`android_status` reports process, ADB visibility and boot completion separately; `android_start` alone only
confirms process creation. `android_hierarchy` captures a fresh UI hierarchy; `android_tap_element` matches exact text, resource ID or content description and refuses zero or multiple matches. ADB input actions return a fresh screenshot or a separate capture error. The emulator currently runs headless; the private GUI module does not control its window. A lock is never removed automatically; a missing visible process does not prove it is stale. `android_adb` takes a list of arguments, for example
`{"action":"android_adb","args":["shell","getprop","ro.build.version.sdk"]}`.
For a managed llama-server, set `llama_server` in the assembly configuration
and adapt its paths and options to your system. The examples use placeholder
paths; the model and server are not included in the project.

The Perplexity API adapter is experimental and may contain bugs. API calls can
incur charges, including during long runs; usage, cache hits, and costs are not
currently displayed or limited automatically. Use it at your own risk and monitor
your provider balance. See [adapter notes](docs/perplexity-agent-adapter.md).

The modules provide Shell, Project State and Map, images, background processes,
GUI, Browser, Expert, ODT/ODS and draw.io tools, shell execution with model release, writing code
from reasoning, loop detection, and user input. Browser and Expert are inactive
by default and require configuration; see the [module capabilities](docs/loaded-capabilities.md)
and [module loader](docs/module-loader.md) documentation. Sandboxed shell network
access is controlled separately; external host processes such as Calc and draw.io
are not governed by that shell network setting.

The LibreOffice tools use revision-checked copies. Writer and Calc saves can change
complex document features. See [Writer](docs/writer-create.md),
[Calc](docs/libreoffice-adapter-prototype.md), and [draw.io](docs/drawio-module.md).
The Office module handles ODT/ODS; the former DOCX/XLSX tools are removed and
conversion to those formats is not supplied by the module.
The optional [programmatic module](docs/programmatic-module.md) runs bounded Python
with explicitly allowed tool calls. A local llama-server can be reused between
sequential sessions with [--keep-server](docs/persistent-server.md).

Experimental sequential delegation supports a Perplexity parent and a separately
running local child, as in `examples/arishka-pavlusha.config.json`. Local-to-local
delegation requires a managed llama-server with KV preservation and server control.
Child agents use separate workspaces and visible terminals. See
[orchestration](docs/orchestration.md) for setup, tested behavior and limits.

In an interactive terminal, Ctrl+Z requests a pause after the current turn, while
Ctrl+\ requests an urgent pause. Use `/multiline` and `/send` to enter several lines.
A paused session can resume with a user message. Streaming model messages to the user
and manual history editing have not been carried over.

## Interface and limitations

The [module interface](docs/event-interface.md) describes events, contributions, controls,
invocation context, observations, exclusive modes, and model release. Modules store
their state separately from the technical session; there is no shared crash-safe
transaction between them. An interrupted action with an unknown result blocks
automatic replay. To resume, use the same module configuration and retain both the
work directory and the session directory.

`shell_released` does not enforce the Project State review and context reset that
were mandatory in the previous implementation. Custom function packs and the history
bridge have not been carried over, and the old architecture is not maintained in
parallel. Compatibility with old sessions and configurations is not guaranteed.
See the [0.8.0 notes](docs/release-0.8.0.md).

The local [KV and MTP notes](docs/kv-storage.md) describe model-specific cache
settings and measurements. Earlier 0.7.0 results do not validate later changes.
