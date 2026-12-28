"""Experimental two-agent asynchronous mailbox backed by a shared SQLite journal."""

import sqlite3
import time
from pathlib import Path

from pavcore import Module
from pavcore.model_backend import WorkerStreamInterrupted
from pavcore.types import AgentError


class Mailbox(Module):
    name = "mailbox"
    requires = ("session",)

    def __init__(self, database, participant, partner):
        if (
            not all(isinstance(n, str) and n.isidentifier() for n in (participant, partner))
            or participant == partner
        ):
            raise ValueError("Expected two distinct collaboration participant names")
        if not isinstance(database, (Path, str)) or not str(database).strip():
            raise ValueError("Expected a collaboration database path")
        self.database = Path(database).expanduser().resolve()
        self.participant = participant
        self.partner = partner
        self.connection = None
        self.registered = False
        self.nudge_cursor = 0
        self.last_nudge_check = 0.0

    def _messages(self, after=0, limit=30):
        rows = self.connection.execute(
            "SELECT id, sender, recipient, kind, body, created FROM messages "
            "WHERE (sender=? OR recipient=?) AND id>? ORDER BY id DESC LIMIT ?",
            (self.participant, self.participant, after, limit),
        ).fetchall()
        return [
            dict(zip(("id", "sender", "recipient", "kind", "text", "time"), row))
            for row in reversed(rows)
        ]

    def _status(self):
        rows = self.connection.execute("SELECT name, status FROM participants").fetchall()
        return dict(rows)

    def _plan(self):
        row = self.connection.execute(
            "SELECT revision, body, serial, proposal, author FROM shared_plan WHERE id=1"
        ).fetchone()
        return {
            "revision": row[0],
            "plan": row[1],
            "proposal_id": row[2] if row[3] else 0,
            "proposal": row[3],
            "proposed_by": row[4],
        }

    def _propose_plan(self, plan, base_revision, replace_proposal=0):
        if (
            not isinstance(plan, str)
            or not plan.strip()
            or len(plan) > 12000
            or type(base_revision) is not int
            or base_revision < 0
            or type(replace_proposal) is not int
            or replace_proposal < 0
        ):
            return {"error": "invalid plan or revision"}
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if self._finish_agreed():
                self.connection.execute("ROLLBACK")
                return {
                    "error": "collaboration_finished",
                    "detail": "Both participants have agreed to finish.",
                }
            current = self._plan()
            if base_revision != current["revision"] or replace_proposal != current["proposal_id"]:
                self.connection.execute("ROLLBACK")
                return {"error": "plan changed; read it before proposing", "shared_plan": current}
            self.connection.execute(
                "UPDATE shared_plan SET serial=serial+1, proposal=?, author=? WHERE id=1",
                (plan.strip(), self.participant),
            )
            result = self._plan()
            self._send(
                "plan_proposal",
                f"Shared plan proposal {result['proposal_id']} is ready; use partner_plan_read.",
            )
            self.connection.execute("COMMIT")
            return {"proposed": True, "shared_plan": result}
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _accept_plan(self, proposal_id):
        if type(proposal_id) is not int or proposal_id < 1:
            return {"error": "invalid proposal id"}
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            if self._finish_agreed():
                self.connection.execute("ROLLBACK")
                return {
                    "error": "collaboration_finished",
                    "detail": "Both participants have agreed to finish.",
                }
            current = self._plan()
            if current["proposal_id"] != proposal_id or current["proposed_by"] != self.partner:
                self.connection.execute("ROLLBACK")
                return {
                    "error": "proposal is stale or was not made by your partner",
                    "shared_plan": current,
                }
            self.connection.execute(
                "UPDATE shared_plan SET revision=revision+1, body=proposal, "
                "proposal=NULL, author=NULL WHERE id=1"
            )
            result = self._plan()
            self._send(
                "plan_accepted",
                f"Shared plan revision {result['revision']} was accepted; use partner_plan_read.",
            )
            self.connection.execute("COMMIT")
            return {"accepted": True, "shared_plan": result}
        except Exception:
            self.connection.execute("ROLLBACK")
            raise

    def _send(self, kind, text):
        text = text.strip()
        if not text or len(text) > 12000:
            return {"error": "message must contain 1–12000 characters"}
        own_transaction = not self.connection.in_transaction
        if own_transaction:
            self.connection.execute("BEGIN IMMEDIATE")
        try:
            if self._finish_agreed():
                result = {
                    "error": "collaboration_finished",
                    "detail": "Both participants have agreed to finish.",
                }
            else:
                if kind in ("message", "nudge", "plan_proposal", "plan_accepted"):
                    self.connection.execute("DELETE FROM finish_votes")
                cursor = self.connection.execute(
                    "INSERT INTO messages (sender, recipient, kind, body, created) VALUES (?,?,?,?,?)",
                    (self.participant, self.partner, kind, text, time.time()),
                )
                result = {
                    "sent": True,
                    "message_id": cursor.lastrowid,
                    "to": self.partner,
                    "partner_status": self._status().get(self.partner, "not_started"),
                }
            if own_transaction:
                self.connection.execute("COMMIT")
            return result
        except Exception:
            if own_transaction:
                self.connection.execute("ROLLBACK")
            raise

    def _finish_agreed(self):
        votes = {row[0] for row in self.connection.execute("SELECT name FROM finish_votes")}
        return self.participant in votes and self.partner in votes

    def _read(self, after=0):
        if type(after) is not int or after < 0:
            return {"error": "after must be a non-negative message id"}
        return {"messages": self._messages(after=after), "participants": self._status()}

    def _wait(self, after, seconds):
        if type(after) is not int or after < 0 or type(seconds) is not int or not 1 <= seconds <= 30:
            return {"error": "after must be non-negative and seconds must be between 1 and 30"}
        deadline = time.monotonic() + seconds
        while True:
            data = self._read(after)
            # A sent message is not an incoming reply.
            if any(item["sender"] == self.partner for item in data["messages"]):
                return data
            if data["participants"].get(self.partner) in ("finished", "stopped", "error", "cancelled"):
                return data
            if time.monotonic() >= deadline:
                return {**data, "timed_out": True}
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))

    def authorize_finish(self):
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute(
                "INSERT OR IGNORE INTO finish_votes(name) VALUES (?)", (self.participant,)
            )
            votes = {row[0] for row in self.connection.execute("SELECT name FROM finish_votes")}
            agreed = self.partner in votes
            self.connection.execute("COMMIT")
        except Exception:
            self.connection.execute("ROLLBACK")
            raise
        if not agreed:
            return {
                "error": "partner_finish_pending",
                "detail": "Your agreement is recorded. Wait for your partner, then call finish again.",
            }
        return None

    def start(self, modules):
        self.journal = modules["journal"]
        if self.journal.finished:
            return
        self.database.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.connection = sqlite3.connect(self.database, timeout=30, isolation_level=None)
        except sqlite3.Error as exc:
            raise ValueError(f"Cannot open collaboration database: {exc}") from exc
        self.connection.execute("PRAGMA busy_timeout=30000")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS participants (name TEXT PRIMARY KEY, status TEXT NOT NULL)"
        )
        self.connection.execute("CREATE TABLE IF NOT EXISTS finish_votes (name TEXT PRIMARY KEY)")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS messages "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, sender TEXT NOT NULL, "
            "recipient TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS shared_plan "
            "(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, "
            "body TEXT, serial INTEGER NOT NULL, proposal TEXT, author TEXT)"
        )
        self.connection.execute("INSERT OR IGNORE INTO shared_plan VALUES (1,0,NULL,0,NULL,NULL)")

        with self.connection:
            self.connection.execute("BEGIN IMMEDIATE")
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS pair (name TEXT PRIMARY KEY, peer TEXT NOT NULL, session TEXT)"
            )
            known = {
                row[0]
                for row in self.connection.execute(
                    "SELECT name FROM pair UNION SELECT name FROM participants"
                )
            }
            if known - {self.participant, self.partner}:
                raise ValueError("Mailbox belongs to another pair")
            self.connection.execute(
                "INSERT OR IGNORE INTO pair VALUES (?,?,NULL)", (self.partner, self.participant)
            )
            self.connection.execute(
                "INSERT OR IGNORE INTO pair VALUES (?,?,NULL)", (self.participant, self.partner)
            )
            own = self.connection.execute(
                "SELECT peer,session FROM pair WHERE name=?", (self.participant,)
            ).fetchone()
            session = str(self.journal.directory)
            if own not in ((self.partner, None), (self.partner, session)):
                raise ValueError("Use a separate collaboration database per pair and task")
            self.connection.execute(
                "UPDATE pair SET session=? WHERE name=?", (session, self.participant)
            )
            self.connection.execute(
                "INSERT OR REPLACE INTO participants VALUES (?,?)", (self.participant, "running")
            )
        self.registered = True

    def close(self):
        if self.connection is not None:
            try:
                if self.registered:
                    self.connection.execute(
                        "UPDATE participants SET status=? WHERE name=?",
                        ("finished" if self.journal.finished else "stopped", self.participant),
                    )
            finally:
                self.connection.close()
                self.connection = None

    def state(self):
        with self.connection:
            self.connection.execute("BEGIN")
            row = self.connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM messages WHERE recipient=? AND kind='nudge'",
                (self.participant,),
            ).fetchone()
            self.nudge_cursor = row[0]
            return dict(
                you=self.participant,
                partner=self.partner,
                participants=self._status(),
                shared_plan=self._plan(),
                recent_messages=self._messages(limit=12),
                finish_votes=[
                    r[0] for r in self.connection.execute("SELECT name FROM finish_votes ORDER BY name")
                ],
            )

    def nudged(self):
        now = time.monotonic()
        if now - self.last_nudge_check < 0.5:
            return None
        self.last_nudge_check = now
        row = self.connection.execute(
            "SELECT id FROM messages WHERE recipient=? AND sender=? AND kind=? AND id>? ORDER BY id DESC LIMIT 1",
            (self.participant, self.partner, "nudge", self.nudge_cursor),
        ).fetchone()
        if row:
            self.nudge_cursor = row[0]
            return True


class PartnerNudge(AgentError):
    pass


class InterruptibleModel:
    def __init__(self, model, box):
        self.model = model
        self.box = box

    @property
    def supports_reasoning_continuation(self):
        return getattr(self.model, "supports_reasoning_continuation", False)

    def worker_completion(self, messages, *, on_delta=None, **options):
        interrupted = False

        def monitor(channel, text):
            nonlocal interrupted
            if on_delta and on_delta(channel, text) is False:
                return False
            if channel == "reasoning" and text and self.box.nudged():
                interrupted = True
            if interrupted:
                return False

        try:
            response = self.model.worker_completion(messages, on_delta=monitor, **options)
        except WorkerStreamInterrupted:
            if not interrupted or (options.get("should_cancel") and options["should_cancel"]()):
                raise
        if interrupted:
            raise PartnerNudge("Partner nudge received")
        return response
