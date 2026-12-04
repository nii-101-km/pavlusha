# Experimental NInfer backend

Pavlusha can connect to a separately started [NInfer server](https://github.com/iamwavecut/ninfer-all). The adapter uses its OpenAI-compatible chat endpoint and structured output. It has automated tests with simulated responses and has been exercised with a live Inkling model in a small collaboration task.

Start NInfer with `--structured-output`, an appropriate model ID, and enough context for the configured Pavlusha budget. Enable vision in NInfer if the selected model and workflow need images. See the [NInfer serving documentation](https://github.com/iamwavecut/ninfer-all/blob/master/docs/serving.md) for server options and model-specific requirements.

Copy `examples/inkling.ninfer.config.json` and set `runtime.base_url`, `runtime.model`, and `runtime.worker_context_budget` to match the server. The example expects a server at `http://127.0.0.1:8080/v1` serving model ID `inkling-2-mini`. Adjust the module settings and paths for the local installation, then start Pavlusha with that configuration:

```sh
./run-pavlusha.sh --config /path/to/inkling.ninfer.config.json
```

The adapter connects to an existing server; it does not start or stop NInfer or release its GPU worker. Workflows requiring Pavlusha to release the GPU worker therefore need a different backend. NInfer's own cache and server features can be used separately where supported.

NInfer's streamed response preview is currently disabled. In live console mode,
reasoning and completed actions are displayed as before. Response fragments
are still recorded in `generation.jsonl` when live logging is enabled. The
preview implementation is retained for future refinement.

To retain partial streamed reasoning after an interrupted request, set
`"recover_interrupted_reasoning": true` in `runtime`. On reopening the same
session, the next request receives the saved fragment as incomplete working
hypotheses. The default is `false`. The fragment is stored in
`interrupted_reasoning.jsonl` in the session directory, independently of live
logging, and is limited to the last `output_limit` characters on recovery.
Only reasoning fragments delivered by the backend can be recovered. An action
whose outcome is uncertain still blocks automatic session recovery.

## Sequential delegation and KV snapshots

Opt in with `"ninfer_snapshots": true` under `runtime` only when Pavlusha has
exclusive use of the NInfer server during delegation. Start a compatible NInfer
server with `--slot-save-path DIR` and exactly one selected model. NInfer must
report `id_slot` and `session_digest` on the Worker's completed response. The
adapter saves that exact session with `if_digest` and verifies the returned slot,
digest, token count and byte count; it verifies them again after restore. An
unsupported or disabled API, missing slot identity, or a failed operation falls
back to the parent's dialog history and reports the corresponding KV status.
Restore overwrites a server slot, hence the exclusive-use requirement.

NInfer keeps files in its own server-side slot directory and provides no file
deletion API. Snapshots remain there after both successful and failed restores;
the server administrator must remove unneeded `pavlusha-*.bin` files. A failed
restore reports the server-side filename. Results have been checked with mocked
HTTP responses, not with a running NInfer model. Prefix cache reuse by NInfer is
independent of this explicit save/restore.
