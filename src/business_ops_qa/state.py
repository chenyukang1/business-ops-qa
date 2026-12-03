import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from uuid import uuid4

from .config import Identity


@dataclass(frozen=True)
class Message:
    actor: Identity
    message_id: str
    question: str


@dataclass(frozen=True)
class Turn:
    id: int
    session: int
    message: Message
    lease: str
    attempts: int
    send_attempts: int
    answer: str | None
    grant_key: str | None
    answer_at: float | None


class ConversationStore:
    """Durable per-user queue with expiring leases and delivery-only retries."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY, tenant TEXT NOT NULL, app TEXT NOT NULL,
                    user TEXT NOT NULL, UNIQUE(tenant, app, user)
                );
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY, session INTEGER NOT NULL REFERENCES sessions(id),
                    tenant TEXT NOT NULL, app TEXT NOT NULL, message_id TEXT NOT NULL,
                    question TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    available_at REAL NOT NULL, lease TEXT, lease_until REAL,
                    attempts INTEGER NOT NULL DEFAULT 0, send_attempts INTEGER NOT NULL DEFAULT 0,
                    answer TEXT, references_json TEXT, grant_key TEXT, answer_at REAL, reply_id TEXT,
                    UNIQUE(tenant, app, message_id)
                );
                CREATE INDEX IF NOT EXISTS turn_queue ON turns(state, available_at, id);
                CREATE INDEX IF NOT EXISTS session_turns ON turns(session, id);
                CREATE TABLE IF NOT EXISTS tool_audit (
                    id INTEGER PRIMARY KEY, turn INTEGER NOT NULL REFERENCES turns(id),
                    at REAL NOT NULL, tool TEXT NOT NULL, target TEXT NOT NULL,
                    status TEXT NOT NULL, duration_ms INTEGER NOT NULL
                );
                """)

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=2, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            yield db
        finally:
            db.close()

    def enqueue(self, message: Message) -> bool:
        actor = message.actor
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO sessions(tenant, app, user) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (actor.tenant, actor.app, actor.user),
            )
            inserted = db.execute(
                """INSERT INTO turns(session, tenant, app, message_id, question, available_at)
                   SELECT id, tenant, app, ?, ?, ? FROM sessions
                   WHERE tenant=? AND app=? AND user=? ON CONFLICT DO NOTHING""",
                (message.message_id, message.question, self.clock(), actor.tenant, actor.app, actor.user),
            ).rowcount
            db.commit()
        return inserted == 1

    def claim(self, seconds: int) -> Turn | None:
        now = self.clock()
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT t.*, s.user FROM turns t JOIN sessions s ON s.id=t.session
                   WHERE ((t.state='pending' AND t.available_at<=?)
                        OR (t.state='working' AND t.lease_until<=?))
                     AND NOT EXISTS (
                        SELECT 1 FROM turns older WHERE older.session=t.session AND older.id<t.id
                          AND older.state IN ('pending', 'working')
                     )
                   ORDER BY t.id LIMIT 1""",
                (now, now),
            ).fetchone()
            if row is None:
                return None
            lease = uuid4().hex
            attempts = row["attempts"] + (row["answer"] is None)
            send_attempts = row["send_attempts"] + (row["answer"] is not None)
            db.execute(
                """UPDATE turns SET state='working', lease=?, lease_until=?, attempts=?, send_attempts=?
                   WHERE id=?""",
                (lease, now + seconds, attempts, send_attempts, row["id"]),
            )
            db.commit()
        actor = Identity(row["tenant"], row["app"], row["user"])
        message = Message(actor, row["message_id"], row["question"])
        return Turn(row["id"], row["session"], message, lease, attempts, send_attempts,
                    row["answer"], row["grant_key"], row["answer_at"])

    def history(self, turn: Turn, grant_key: str, budget: int = 6000) -> list[dict[str, str]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT question, answer FROM turns
                   WHERE session=? AND id<? AND state='sent' AND grant_key=?
                   ORDER BY id DESC LIMIT 8""",
                (turn.session, turn.id, grant_key),
            ).fetchall()
        history = []
        for row in rows:
            size = len(row["question"]) + len(row["answer"])
            if size > budget:
                break
            history.append(dict(row))
            budget -= size
        return history[::-1]

    def save_answer(self, turn: Turn, answer: str, references: list[str], grant_key: str) -> bool:
        # Release the lease so delivery has its own attempt counter and deadline.
        now = self.clock()
        return self._update(
            turn,
            """answer=?, references_json=?, grant_key=?, answer_at=?, state='pending', available_at=?,
               lease=NULL, lease_until=NULL""",
            (answer, json.dumps(references, ensure_ascii=False), grant_key, now, now),
        )

    def retry(self, turn: Turn, delay: int) -> bool:
        return self._update(
            turn, "state='pending', available_at=?, lease=NULL, lease_until=NULL",
            (self.clock() + delay,),
        )

    def finish(self, turn: Turn, state: str, reply_id: str | None = None) -> bool:
        if state not in {"sent", "discarded", "failed"}:
            raise ValueError("Invalid terminal state")
        return self._update(turn, "state=?, reply_id=?, lease=NULL, lease_until=NULL", (state, reply_id))

    def audit(self, turn: Turn, tool: str, target: str, status: str, duration_ms: int) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO tool_audit(turn, at, tool, target, status, duration_ms)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (turn.id, self.clock(), tool, target, status, duration_ms),
            )

    def _update(self, turn: Turn, assignments: str, values: tuple) -> bool:
        with self._connect() as db:
            count = db.execute(
                f"""UPDATE turns SET {assignments}
                    WHERE id=? AND state='working' AND lease=? AND lease_until>?""",
                (*values, turn.id, turn.lease, self.clock()),
            ).rowcount
        return count == 1
