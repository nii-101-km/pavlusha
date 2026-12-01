# Bonsai 2.5 as an expert

`examples/inkling.bonsai.expert.config.json` configures the existing `ask_expert`
module to consult a separate OpenAI-compatible server at `127.0.0.1:18909/v1`.
The worker owns decisions and must verify advice. Only the explicit question and
context are sent. The expert has no tools or project access. The module needs
`allow_network: true` even for localhost; this setting grants network access to
that module and is distinct from the worker's `runtime.network` setting.

Use PrismML's llama.cpp fork for PTQ1_0. The example expects model alias
`bonsai-2.5-27b` and a 32,768-token server context. It requests medium reasoning,
up to 8192 completion tokens and a 600-second timeout. Adjust the worker backend,
model URL and optional module paths for the local installation. Start the servers
separately; this module does not own their lifecycle. Q8 KV and MTP support, memory
usage and quality must be checked against the actual PrismML build and GPU.

For a local launcher, select the intended GPU, bind the server to localhost,
and configure a 32K context, Q8 K/V and MTP if the PrismML build and hardware
support them. Set the model, executable and CUDA library paths for your system.


## Bonsai as the parent Worker

Bonsai is a model served here by PrismML's llama.cpp fork, not a separate
Pavlusha backend. For a parent session with sequential delegation, start PrismML
with `--slot-save-path /absolute/shared/kv-dir` and one slot (`-np 1`), and use
`"backend": "llama-cpp"` plus `"kv_snapshot_dir": "/absolute/shared/kv-dir"`
in the assembly's `runtime`. The directory must already exist and be the same
local directory visible to both processes. The installed PrismML binary reports
support for `--slot-save-path`; this combination has not been tested here with a
running model. On a confirmed restore Pavlusha deletes its temporary snapshot;
a failed restore retains it.

The `ask_expert` configuration above is stateless: each consultation sends its
explicit question and context, so it has no parent conversation snapshot to
restore. The snapshot settings apply when Bonsai itself is the parent Worker.
