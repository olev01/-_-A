-- SQLite schema for the AI news briefing application.
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;

BEGIN IMMEDIATE;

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

COMMIT;
