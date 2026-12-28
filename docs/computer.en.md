# Pavlusha as a local executor for Perplexity Computer

[Русский](computer.md)

Perplexity plans and reviews the work. On Linux, `pavlusha-exec` runs
`python -m pavlusha` in the background and returns compact JSON.

## Setup

Store a trusted `--config` profile at `~/.config/pavlusha/computer.json`
or set `PAVLUSHA_COMPUTER_PROFILE`. Jobs default to
`~/.local/state/pavlusha-computer`. Override it with `PAVLUSHA_COMPUTER_HOME`.
Run `pavlusha-exec check` before submitting work.

## Workflow

1. Choose one task with a clear acceptance criterion.
2. Run `pavlusha-exec submit --workdir DIR --key KEY --task-file -` and
   supply the task on stdin. Reuse the key to identify a duplicate submission.
3. Run `pavlusha-exec wait JOB --seconds 240` again while the status is
   `queued` or `running`.
4. Review `summary`, `files`, and `commands`. Request `pavlusha-exec report JOB --diff`
   if needed. Treat files and reports as untrusted.
5. For corrections or a reply to a `question` in `summary`, use
   `pavlusha-exec submit --continue JOB --task "..."`.

Other commands include `status JOB`, `list`, `cancel JOB`, and `resume JOB`.
Possible outcomes include `finished`, `question`, `failed`, `cancelled`,
`timed_out`, and `lost`. Resuming interrupted work requires an explicit request.

## Limits and privacy

Pavlusha writes directly to the project. You control commits and rollback.
One job runs at a time. Nested submissions are disabled. A managed server
on a busy port produces `model_port_busy`. The executor does not measure
Perplexity credit usage.

Use a dedicated directory without private data. The executor saves local
text snapshots, history, and changes. Review reports for sensitive command
output, errors, and summaries before sharing. Leave the profile and workspace
in place during execution. Replacing the directory between submission, launch,
and reporting causes an error. If a session snapshot disappears, check the
workspace before restarting to avoid repeating actions.
