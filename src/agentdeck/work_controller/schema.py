"""The Work Controller's own tables (#5822).

They are part of the deck's one schema: ``db.Db`` creates them with the rest, and the
ordered migrations in ``db_migrations`` upgrade them. ``works``, ``work_actions`` and
``session_tokens`` are the deck's own tables, defined once in ``db._SCHEMA``.
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_lifecycle (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('started', 'completed', 'reopened')),
    at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_work_lifecycle_work ON work_lifecycle(work_id, seq);
CREATE TABLE IF NOT EXISTS work_pull_links (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL,
    pull TEXT NOT NULL,
    target TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('add', 'remove')),
    at TEXT NOT NULL,
    by_chat TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_work_pull_links_work ON work_pull_links(work_id, seq);
CREATE INDEX IF NOT EXISTS idx_work_pull_links_pull ON work_pull_links(pull, seq);
CREATE TABLE IF NOT EXISTS work_ready (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    work_id TEXT NOT NULL,
    chat TEXT NOT NULL,
    pulls TEXT NOT NULL,
    membership_seq INTEGER NOT NULL,
    considered TEXT NOT NULL,
    attestation TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_ready_work ON work_ready(work_id, seq);
CREATE TABLE IF NOT EXISTS work_shown (
    work_id TEXT PRIMARY KEY,
    decision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_claims (
    name TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    until REAL NOT NULL
);
"""
