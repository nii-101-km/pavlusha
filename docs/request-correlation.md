# Correlating Pavlusha requests with llama-server logs

New `events.jsonl` journal entries have a `timestamp_utc` in UTC. Existing journal
entries remain readable and are not rewritten solely to add a timestamp. Each Worker
`request` entry has a random `request_id`, a `turn_id`, a `context_epoch`, and a
`server_trace` field. The same ID is retained in the completed turn's `request`.
These fields are diagnostic metadata; they are not included in the model prompt.

With a controller-managed llama-server, `PAVLUSHA_REQUEST` JSON markers are appended
to the server's own log immediately before and after the Worker HTTP call. Both
markers carry the same session, turn, epoch and request ID, their UTC timestamps,
and a `begin` or `end` phase. They contain no prompt, response, API key or URL.
Server messages in the interval can be examined for slot/task IDs and cache events.
The end marks the end of the client call, not a guarantee that remote computation
has stopped after cancellation. If other clients issue requests concurrently, the
server's task lines can interleave; markers alone cannot uniquely assign those lines.

Before writing, Pavlusha checks the log inode against the managed process's stdout
on Linux. If that check or the write fails (including an adopted server with a
different log or a rotated log), a `server_trace_unavailable` event records the phase
and ID, and inference continues. With an externally managed server, `server_trace`
is `journal_only`: there is no claim that the server received or logged the ID.
Its logs can be compared using timestamps only when the server's logging supports it.
Markers are appended to the existing log; they do not change llama-server's format,
timers, or stdout settings.

The session journal can still contain private prompts and tool outputs. Protect it
and the server log, and do not publish them without reviewing their contents.
