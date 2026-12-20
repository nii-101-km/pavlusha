# Pavlusha 0.13.0

- Choose a local task profile in the web launcher or pass its JSON file to `--config`. The new profiles request `medium` reasoning for [Glimmer 1.5 30B](../examples/glimmer.task.config.json) and [Qwen4 35B](../examples/qwen4.task.config.json), and `high` for [Mistral NemoChonk 95B](../examples/nemochonk.task.config.json). The original Qwen4 profile keeps `xhigh`.
- Use `"reasoning_effort": "server"` to let a Chat Completions server choose the reasoning level.
- Enable `"ninfer_strict_action_tool": true` to submit Worker actions through one strict function call. The NemoChonk profile uses this mode because a JSON response format can suppress reasoning. Pavlusha validates the action against the original schema and active tool permissions before execution. Other profiles keep the existing response format by default.

Start the model server separately and check the alias, port and enabled modules before launching a task. See the [configuration guide](../README.md) for server settings.
