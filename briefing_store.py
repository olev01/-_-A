from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import json
import secrets
import sqlite3


SESSION_DAYS = 30


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class BriefingStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS profiles (
                    email TEXT PRIMARY KEY,
                    identity TEXT NOT NULL DEFAULT '',
                    topics TEXT NOT NULL DEFAULT '[]',
                    keywords TEXT NOT NULL DEFAULT '[]',
                    enabled INTEGER NOT NULL DEFAULT 0,
                    email_delivery INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    email TEXT NOT NULL REFERENCES profiles(email),
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS briefings (
                    id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL REFERENCES profiles(email),
                    date TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    available_at TEXT,
                    identity TEXT NOT NULL DEFAULT '',
                    topics TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    email_requested INTEGER NOT NULL,
                    headline TEXT NOT NULL DEFAULT '',
                    overview TEXT NOT NULL DEFAULT '',
                    items TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    error TEXT,
                    delivery_status TEXT NOT NULL DEFAULT 'in_app'
                );
                CREATE UNIQUE INDEX IF NOT EXISTS daily_briefing
                    ON briefings(email, date) WHERE trigger = 'daily';
                CREATE INDEX IF NOT EXISTS briefing_history ON briefings(email, id DESC);
                CREATE INDEX IF NOT EXISTS briefing_queue ON briefings(status, id);
                CREATE INDEX IF NOT EXISTS email_queue ON briefings(delivery_status, id);
                CREATE TABLE IF NOT EXISTS briefing_events (
                    id INTEGER PRIMARY KEY,
                    email TEXT NOT NULL REFERENCES profiles(email),
                    briefing_id INTEGER NOT NULL REFERENCES briefings(id)
                );
                CREATE INDEX IF NOT EXISTS events_by_user ON briefing_events(email, id);
            """)
        with self.connect(write=True) as db:
            for table in ("profiles", "briefings"):
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                if "identity" not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN identity TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def connect(self, *, write: bool = False):
        db = sqlite3.connect(self.path, timeout=10)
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

    def enqueue_manual(self, email: str, date: str) -> dict:
        with self.connect(write=True) as db:
            existing = db.execute("""
                SELECT * FROM briefings WHERE email = ? AND date = ? AND status IN ('queued', 'running')
                ORDER BY id DESC LIMIT 1
            """, (email, date)).fetchone()
            if existing:
                return self.public_briefing(existing)
            row = db.execute("""
                INSERT INTO briefings (email, date, trigger, identity, topics, keywords, email_requested, created_at)
                SELECT email, ?, 'manual', identity, topics, keywords, email_delivery, ? FROM profiles WHERE email = ?
                RETURNING *
            """, (date, utc_now().isoformat(), email)).fetchone()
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
