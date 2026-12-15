"""SQLite storage. One small file in DATA_DIR."""
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import settings

_lock = threading.RLock()
_path = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS lists (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    source_url TEXT,
    cbl_hash TEXT,
    komga_readlist_id TEXT,
    komga_readlist_books TEXT,
    auto_fetch INTEGER NOT NULL DEFAULT 0,
    sync_readlist INTEGER NOT NULL DEFAULT 1,
    last_fetched TEXT,
    created TEXT,
    base_books TEXT,
    kind TEXT DEFAULT 'cbl'
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    list_id INTEGER NOT NULL REFERENCES lists(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    series TEXT, volume TEXT, number TEXT, year TEXT,
    cv_series_id TEXT, cv_issue_id TEXT,
    skip INTEGER NOT NULL DEFAULT 0,
    komga_book_id TEXT, matched_by TEXT,
    status TEXT, detail TEXT, progress_at TEXT, source_list INTEGER,
    UNIQUE(list_id, position)
);
CREATE INDEX IF NOT EXISTS ix_entries_list ON entries(list_id, position);
CREATE TABLE IF NOT EXISTS mappings (
    cv_issue_id TEXT PRIMARY KEY,
    komga_book_id TEXT NOT NULL,
    created TEXT
);
CREATE TABLE IF NOT EXISTS mylar_actions (
    kind TEXT NOT NULL, cv_id TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (kind, cv_id)
);
CREATE TABLE IF NOT EXISTS book_cache (
    book_id TEXT PRIMARY KEY, file_key TEXT, cv_issue_id TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS series (
    id TEXT PRIMARY KEY, title TEXT, title_sort TEXT, publisher TEXT, year TEXT, summary TEXT,
    books_count INTEGER, read_count INTEGER, unread_count INTEGER, in_progress_count INTEGER,
    total_count INTEGER, cv_volume_id TEXT, created TEXT, last_read TEXT
);
CREATE TABLE IF NOT EXISTS books (
    id TEXT PRIMARY KEY, series_id TEXT, number TEXT, number_sort REAL, title TEXT,
    read INTEGER, page INTEGER, pages INTEGER, progress_at TEXT, created TEXT, cv_issue_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_books_series ON books(series_id, number_sort);
CREATE TABLE IF NOT EXISTS copies (
    id INTEGER PRIMARY KEY, issue_key TEXT NOT NULL, format TEXT NOT NULL, source TEXT, created TEXT
);
CREATE INDEX IF NOT EXISTS ix_copies_key ON copies(issue_key);
CREATE TABLE IF NOT EXISTS reads (issue_key TEXT PRIMARY KEY, read_at TEXT);
CREATE TABLE IF NOT EXISTS bundles (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, title TEXT, by_key TEXT, format TEXT, source TEXT,
    komga_book_id TEXT, last_tpb_read INTEGER, last_all_read INTEGER, created TEXT
);
CREATE TABLE IF NOT EXISTS items (
    issue_key TEXT PRIMARY KEY, series TEXT, number TEXT, volume TEXT, year TEXT, cv_series_id TEXT,
    cover_url TEXT, created TEXT
);
CREATE TABLE IF NOT EXISTS locg_in (issue_key TEXT PRIMARY KEY, created TEXT);
CREATE TABLE IF NOT EXISTS series_info (
    cv_series_id TEXT PRIMARY KEY, name TEXT, year TEXT, publisher TEXT, count INTEGER, cover TEXT, checked TEXT
);
CREATE TABLE IF NOT EXISTS upc_series (
    upc_base TEXT PRIMARY KEY, cv_series_id TEXT, series TEXT, volume TEXT, komga_series_id TEXT, created TEXT
);
CREATE TABLE IF NOT EXISTS list_notes (
    list_id INTEGER NOT NULL, issue_key TEXT NOT NULL, note TEXT, tags TEXT, PRIMARY KEY (list_id, issue_key)
);
CREATE TABLE IF NOT EXISTS catalog_cache (path TEXT PRIMARY KEY, name TEXT, ids TEXT, fetched TEXT);
CREATE TABLE IF NOT EXISTS list_parts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, list_id INTEGER NOT NULL, child_list_id INTEGER NOT NULL,
    mode TEXT NOT NULL, before_key TEXT, created TEXT
);
CREATE TABLE IF NOT EXISTS bundle_items (
    bundle_id INTEGER NOT NULL, issue_key TEXT NOT NULL, PRIMARY KEY (bundle_id, issue_key)
);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY, at TEXT, level TEXT, msg TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init(path: str | None = None):
    global _path
    _path = path or os.path.join(settings.DATA_DIR, "readlist-keeper.db")
    os.makedirs(os.path.dirname(_path), exist_ok=True)
    with conn() as c:
        c.executescript(SCHEMA)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(entries)")}
        if "progress_at" not in cols:  # databases from v1
            c.execute("ALTER TABLE entries ADD COLUMN progress_at TEXT")
        if "source_list" not in cols:
            c.execute("ALTER TABLE entries ADD COLUMN source_list INTEGER")
        lcols = {r["name"] for r in c.execute("PRAGMA table_info(lists)")}
        if "base_books" not in lcols:
            c.execute("ALTER TABLE lists ADD COLUMN base_books TEXT")
        if "kind" not in lcols:
            c.execute("ALTER TABLE lists ADD COLUMN kind TEXT DEFAULT 'cbl'")
        if "isbn" not in {r["name"] for r in c.execute("PRAGMA table_info(bundles)")}:
            c.execute("ALTER TABLE bundles ADD COLUMN isbn TEXT")
            c.execute("ALTER TABLE bundles ADD COLUMN cover_url TEXT")
        if "bundle_id" not in {r["name"] for r in c.execute("PRAGMA table_info(copies)")}:
            c.execute("ALTER TABLE copies ADD COLUMN bundle_id INTEGER")


@contextmanager
def conn():
    with _lock:
        c = sqlite3.connect(_path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        finally:
            c.close()


def log(msg: str, level: str = "info"):
    print(f"[{level}] {msg}", flush=True)
    with conn() as c:
        c.execute("INSERT INTO log(at, level, msg) VALUES (?,?,?)", (now(), level, msg))
        c.execute("DELETE FROM log WHERE id < (SELECT MAX(id) - 1000 FROM log)")


def kv_get(k: str, default=None):
    with conn() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def kv_set(k: str, v):
    with conn() as c:
        c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))
