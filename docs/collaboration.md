# Experimental two-agent collaboration

The optional `pavlusha_modules.collaboration` module gives two independent Pavlusha
sessions an asynchronous shared mailbox. Each session uses its own model, model
context and session directory; both can work in the same
work directory. Agents propose their own division of work and may send another
message after a discussion has ended. The module does not launch the other agent
or the model servers.

Copy both `examples/collaboration.inkling.config.json` and
`examples/collaboration.bonsai.config.json` into the **same new directory for each
collaboration**. Their relative `database` paths resolve to that directory; use a
fresh database for each task. The example endpoints expect separately started
local Inkling and Bonsai servers. Run two `run-pavlusha.sh` processes with the
same `--workdir`, different `--session-dir` paths, their corresponding configs,
and the same task text. Use a shared work directory dedicated to the experiment.

The collaboration examples include `project_state` for each session alongside the
shared collaboration plan. Each agent maintains its own session plan, and both
agents see the shared plan in SQLite on every turn. Coordinate changes through
the shared plan while keeping each session plan aligned. One proposes
the complete plan with `partner_plan_propose`; the other accepts it with
`partner_plan_accept`. Changes use the same proposal-and-acceptance process.
`partner_plan_read` returns the agreed revision and any pending proposal. A proposal
does not become the agreed plan until the partner accepts it; stale proposals and
acceptances are rejected. Plan proposals and acceptances also notify the partner
through the mailbox. Agents agree before implementing shared work. While waiting,
either agent may choose to review or test existing code, prepare isolated drafts,
offer help, or wait; drafts should state their assumptions and their integration
should be coordinated. These instructions are not a technical lock on shell actions.

Finishing a session requires both participants to call `finish`. The first call
records agreement and leaves that agent running. Once the other participant also
calls `finish`, the first can call it again to finish. Before both have agreed,
a new partner message or plan proposal clears both agreements. Once both have
agreed, the collaboration is closed: new messages and plan changes are rejected,
so the remaining participant can finish without losing the completed agreement.
An operator can still stop a session.
Each new collaboration must use a fresh database so old agreements are not reused.


Available actions are `partner_send`, `partner_read`, `partner_wait` (1–30 seconds)
and `partner_close_discussion`. The latter sends a closure **proposal**; it does
not require agreement or disable messaging, and either partner can send another
message. `partner_send` is asynchronous, and the recipient sees the most recent
12 messages at its next turn boundary or can read up to 30 using `partner_read`
with a message ID. Messages persist in the SQLite journal across context resets.
To inspect it, run:

```sh
python3 -c 'import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); [print(*r,sep=" | ") for r in c.execute("select id,sender,recipient,kind,body from messages order by id")]' /path/to/collaboration.sqlite
```

`partner_nudge` sends an urgent message and interrupts an active reasoning stream
when a reasoning fragment arrives. The partial action is not executed, and the
partner sees the message on the next turn. It does not interrupt an executing tool.

This is a local experiment. It does not wake a
finished agent, automatically restart a failed agent, enforce file ownership,
merge concurrent edits, or enforce two-party approval of a closure proposal.
Agents are instructed to coordinate file edits, but this is advisory. Limit each
session's turns and inspect the work and logs before relying on the output. The
SQLite file is trusted local state and should not be shared across unrelated runs.
