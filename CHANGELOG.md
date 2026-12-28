# Pavlusha 0.14.0

Pavlusha now runs on [PavCore 0.1.0](https://github.com/nii-101-km/pavcore).
The Linux CLI and local web launcher share the same modular agent runtime.

## Changes

- Assemble agents from JSON profiles or module lists. Choose tools, model adapters, and sandbox permissions per task.
- Delegate work to local agents, coordinate two peers, or run background workers from Codex. The local Perplexity Computer executor supports queued jobs, cancellation, and change reports.
- Resume sessions from a journal. The agent can correct rejected arguments before any command runs. An action with an unknown outcome blocks automatic replay.
- Manage llama.cpp servers across sessions and temporarily release a model for GPU work. Optional KV snapshots preserve context during supported operations.
- Use isolated file, GUI, browser, document, diagram, and Android tools on supported Linux systems.

## Upgrading from 0.13

Start a new session and use the 0.14 profiles. The old session format is incompatible.
Keep existing workspaces and journals backed up. Review tool grants before running a profile.
