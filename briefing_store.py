from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
import json
import secrets
import sqlite3


SESSION_DAYS = 30
SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DATABASE_TIMEOUT = 10


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class BriefingStore:
    def __init__(self, path: Path):
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = monotonic() + DATABASE_TIMEOUT
        while True:
            try:
                with self.connect() as db:
                    db.executescript(schema)
                break
            except sqlite3.OperationalError as error:
                # Switching a new database to WAL can return SQLITE_BUSY without waiting.
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                    raise
                sleep(0.05)
        with self.connect(write=True) as db:
            added_columns = {
                "profiles": {"identity": "TEXT NOT NULL DEFAULT ''"},
                "briefings": {
                    "identity": "TEXT NOT NULL DEFAULT ''",
                    "attempts": "INTEGER NOT NULL DEFAULT 0",
                    "available_at": "TEXT",
                },
            }
            for table, definitions in added_columns.items():
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for column, definition in definitions.items():
                    if column not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @contextmanager
    def connect(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=DATABASE_TIMEOUT)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def start_session(self, email: str, previous_token: str | None) -> tuple[str, dict]:
        token = secrets.token_urlsafe(32)
        now = utc_now()
        with self.connect(write=True) as db:
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
            if previous_token:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (self.token_hash(previous_token),))
            db.execute("INSERT INTO profiles(email) VALUES (?) ON CONFLICT DO NOTHING", (email,))
            db.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                       (self.token_hash(token), email, (now + timedelta(days=SESSION_DAYS)).isoformat()))
            profile = self.read_profile(db.execute("SELECT * FROM profiles WHERE email = ?", (email,)).fetchone())
        return token, profile

    @staticmethod
    def token_hash(token: str) -> str:
        return sha256(token.encode()).hexdigest()

    def session_email(self, token: str | None) -> str | None:
        if not token:
            return None
        with self.connect() as db:
            row = db.execute("SELECT email FROM sessions WHERE token_hash = ? AND expires_at > ?",
                             (self.token_hash(token), utc_now().isoformat())).fetchone()
        return row["email"] if row else None

    def end_session(self, token: str | None) -> None:
        if token:
            with self.connect(write=True) as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (self.token_hash(token),))

    @staticmethod
    def read_profile(row: sqlite3.Row) -> dict:
        return {"email": row["email"], "identity": row["identity"], "topics": json.loads(row["topics"]),
                "keywords": json.loads(row["keywords"]), "enabled": bool(row["enabled"]),
                "email_delivery": bool(row["email_delivery"])}

    def profile(self, email: str) -> dict:
        with self.connect() as db:
            return self.read_profile(db.execute("SELECT * FROM profiles WHERE email = ?", (email,)).fetchone())

    def save_profile(self, email: str, topics: list[str], keywords: list[str], enabled: bool,
                     email_delivery: bool, *, identity: str | None = None) -> dict:
        with self.connect(write=True) as db:
            db.execute("""
                UPDATE profiles SET identity = COALESCE(?, identity), topics = ?, keywords = ?, enabled = ?,
                    email_delivery = ? WHERE email = ?
            """, (identity, json.dumps(topics, ensure_ascii=False), json.dumps(keywords, ensure_ascii=False),
                  enabled, email_delivery, email))
            if not enabled:
                db.execute("DELETE FROM briefings WHERE email = ? AND trigger = 'daily' AND status = 'queued'",
                           (email,))
            return self.read_profile(db.execute("SELECT * FROM profiles WHERE email = ?", (email,)).fetchone())

    def enqueue_daily(self, date: str) -> int:
        with self.connect(write=True) as db:
            cursor = db.execute("""
                INSERT INTO briefings (email, date, trigger, identity, topics, keywords, email_requested, created_at)
                SELECT email, ?, 'daily', identity, topics, keywords, email_delivery, ? FROM profiles
                WHERE enabled = 1 ON CONFLICT DO NOTHING
            """, (date, utc_now().isoformat()))
            return cursor.rowcount

    def enqueue_manual(self, email: str, date: str, *, tool_demo: bool = False) -> dict:
        trigger = "tool_demo" if tool_demo else "manual"
        with self.connect(write=True) as db:
            existing = db.execute("""
                SELECT * FROM briefings WHERE email = ? AND date = ? AND status IN ('queued', 'running')
                    AND (trigger = 'tool_demo') = ?
                ORDER BY id DESC LIMIT 1
            """, (email, date, tool_demo)).fetchone()
            if existing:
                return self.public_briefing(existing)
            row = db.execute("""
                INSERT INTO briefings (email, date, trigger, identity, topics, keywords, email_requested, created_at)
                SELECT email, ?, ?, identity, topics, keywords,
                    CASE WHEN ? THEN 0 ELSE email_delivery END, ? FROM profiles WHERE email = ?
                RETURNING *
            """, (date, trigger, tool_demo, utc_now().isoformat(), email)).fetchone()
            return self.public_briefing(row)

    def claim_job(self) -> sqlite3.Row | None:
        with self.connect(write=True) as db:
            return db.execute("""
                UPDATE briefings SET status = 'running', attempts = attempts + 1
                WHERE id = (
                    SELECT id FROM briefings WHERE status = 'queued' AND (available_at IS NULL OR available_at <= ?)
                    ORDER BY id LIMIT 1
                )
                RETURNING *
            """, (utc_now().isoformat(),)).fetchone()

    def defer_job(self, job_id: int, available_at: datetime) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE briefings SET status = 'queued', available_at = ? WHERE id = ? AND status = 'running'",
                       (available_at.isoformat(), job_id))

    def finish_job(self, job_id: int, result: dict | None = None, *, error: str | None = None) -> None:
        result = result or {}
        with self.connect(write=True) as db:
            db.execute("""
                UPDATE briefings SET status = ?, headline = ?, overview = ?, items = ?, finished_at = ?, error = ?,
                    delivery_status = CASE WHEN ? IS NULL AND email_requested = 1 THEN 'email_pending' ELSE 'in_app' END
                WHERE id = ? AND status = 'running'
            """, ("failed" if error else "completed", result.get("headline", ""), result.get("overview", ""),
                  json.dumps(result.get("items", []), ensure_ascii=False), utc_now().isoformat(), error, error, job_id))
            self.record_event(db, job_id)

    def claim_email(self) -> sqlite3.Row | None:
        with self.connect(write=True) as db:
            return db.execute("""
                UPDATE briefings SET delivery_status = 'email_sending'
                WHERE id = (SELECT id FROM briefings WHERE delivery_status = 'email_pending' ORDER BY id LIMIT 1)
                RETURNING *
            """).fetchone()

    def finish_email(self, job_id: int, status: str) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE briefings SET delivery_status = ? WHERE id = ? AND delivery_status = 'email_sending'",
                       (status, job_id))
            self.record_event(db, job_id)

    def recover_after_restart(self) -> None:
        with self.connect(write=True) as db:
            db.execute("UPDATE briefings SET status = 'queued' WHERE status = 'running'")
            rows = db.execute("""
                UPDATE briefings SET delivery_status = 'email_uncertain' WHERE delivery_status = 'email_sending'
                RETURNING id
            """).fetchall()
            for row in rows:
                self.record_event(db, row["id"])

    @staticmethod
    def record_event(db: sqlite3.Connection, job_id: int) -> None:
        db.execute("INSERT INTO briefing_events (email, briefing_id) SELECT email, id FROM briefings WHERE id = ?",
                   (job_id,))

    @staticmethod
    def public_briefing(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "date": row["date"], "status": row["status"],
                "tool_demo": row["trigger"] == "tool_demo",
                "headline": row["headline"], "overview": row["overview"], "items": json.loads(row["items"]),
                "created_at": row["created_at"], "finished_at": row["finished_at"], "error": row["error"],
                "delivery_status": "email_pending" if row["delivery_status"] == "email_sending" else row["delivery_status"]}

    def history(self, email: str) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM briefings WHERE email = ? ORDER BY id DESC", (email,))
            return [self.public_briefing(row) for row in rows]

    def last_event(self, email: str) -> int:
        with self.connect() as db:
            return db.execute("SELECT COALESCE(MAX(id), 0) FROM briefing_events WHERE email = ?", (email,)).fetchone()[0]

    def events_after(self, email: str, cursor: int) -> list[tuple[int, dict]]:
        with self.connect() as db:
            rows = db.execute("""
                SELECT e.id AS event_id, b.* FROM briefing_events e JOIN briefings b ON b.id = e.briefing_id
                WHERE e.email = ? AND e.id > ? ORDER BY e.id LIMIT 100
            """, (email, cursor))
            return [(row["event_id"], self.public_briefing(row)) for row in rows]
