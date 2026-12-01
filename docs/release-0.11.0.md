# Pavlusha 0.11.0

Changes since 0.10.0:

- Added experimental two-agent collaboration with a shared mailbox and agreed
  plan, plus example configurations for Inkling and Bonsai.
- Added an experimental NInfer adapter and Inkling configurations. Optional KV
  snapshots for sequential delegation require exclusive server access and a
  compatible server. Snapshot save and restore have been tested with simulated
  responses; see [NInfer setup](ninfer.md) for limitations.
- Extended delegation to collect selected file creations, edits and deletions
  with conflict detection, and to fall back to conversation history when KV
  snapshots are unavailable. See [orchestration](orchestration.md) for recovery
  and concurrency limitations.
- Added request correlation metadata, optional KVM access for shell and process
  modules, and improvements to session resumption and reasoning loop handling.
- Reduced the default Qwen and standalone Inkling module sets. Optional modules
  remain available for explicit configuration.

The collaboration example has been exercised on a small task with live Inkling
and Bonsai models. It is experimental; each agent has an independent session
plan in addition to the agreed shared plan. See [collaboration](collaboration.md).
