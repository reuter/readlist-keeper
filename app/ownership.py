"""Copies you have outside Komga (stores, shelf, library loans) and reading done elsewhere.

Issues are keyed by ComicVine issue id where we have one, else "book:<komga id>" or "pos:<list>:<n>".
Rules:
  * an owned copy (digital store or physical) counts as owned, so Mylar won't download it
  * a borrowed copy (Libby, Hoopla) lets you read it but isn't owned, so it still downloads
"""
from collections import defaultdict

from . import db

# key: (menu label, short chip label, kind)
FORMATS = {
    "kindle":  ("Kindle / Amazon",              "Kindle",       "digital"),
    "store":   ("Another digital store",        "Digital store", "digital"),
    "single":  ("Physical single issue",        "Single issue", "physical"),
    "trade":   ("Physical trade (TPB)",         "Trade",        "physical"),
    "omnibus": ("Physical omnibus / hardcover", "Omnibus",      "physical"),
    "oneshot": ("Physical one-shot / FCBD",     "One-shot",     "physical"),
    "komga":   ("A file in Komga",              "Komga file",   "digital"),
    "libby":   ("Borrowed on Libby",            "Libby",        "borrowed"),
    "hoopla":  ("Borrowed on Hoopla",           "Hoopla",       "borrowed"),
}


# what you can pick for a single issue ("A file in Komga" only makes sense for a collection)
MENU_FORMATS = {k: v for k, v in FORMATS.items() if k != "komga"}


def kind(fmt: str) -> str:
    return FORMATS.get(fmt, ("", "", "physical"))[2]


def chip(copy) -> str:
    label = FORMATS.get(copy["format"], (copy["format"], copy["format"], ""))[1]
    if copy["bundle_id"]:
        return f"In {copy['source']}" if copy["source"] else label
    return f"{label} · {copy['source']}" if copy["source"] else label


def copies_by_issue(keys=None) -> dict[str, list]:
    with db.conn() as c:
        if keys is None:
            rows = c.execute("SELECT * FROM copies ORDER BY id").fetchall()
        else:
            keys = [k for k in keys if k]
            if not keys:
                return {}
            rows = []
            for i in range(0, len(keys), 500):
                part = keys[i:i + 500]
                rows += c.execute(f"SELECT * FROM copies WHERE issue_key IN ({','.join('?' * len(part))}) ORDER BY id",
                                  part).fetchall()
    out = defaultdict(list)
    for r in rows:
        out[r["issue_key"]].append(r)
    return out


def read_elsewhere() -> set[str]:
    with db.conn() as c:
        return {r[0] for r in c.execute("SELECT issue_key FROM reads")}


def add_copy(key: str, fmt: str, source: str = ""):
    if fmt not in FORMATS:
        raise ValueError("Unknown format")
    with db.conn() as c:
        exists = c.execute("SELECT 1 FROM copies WHERE issue_key=? AND format=?", (key, fmt)).fetchone()
        if exists:
            c.execute("UPDATE copies SET source=? WHERE issue_key=? AND format=?", (source.strip(), key, fmt))
        else:
            c.execute("INSERT INTO copies(issue_key, format, source, created) VALUES (?,?,?,?)",
                      (key, fmt, source.strip(), db.now()))


def remove_copy(copy_id: int):
    with db.conn() as c:
        c.execute("DELETE FROM copies WHERE id=? AND bundle_id IS NULL", (copy_id,))


def remove_copies(key: str):
    """Remove copies added for this issue directly (copies that come from a collection stay)."""
    with db.conn() as c:
        c.execute("DELETE FROM copies WHERE issue_key=? AND bundle_id IS NULL", (key,))


def set_read_elsewhere(key: str, read: bool):
    with db.conn() as c:
        if read:
            c.execute("INSERT OR REPLACE INTO reads(issue_key, read_at) VALUES (?,?)", (key, db.now()))
        else:
            c.execute("DELETE FROM reads WHERE issue_key=?", (key,))


def summary() -> dict:
    with db.conn() as c:
        rows = c.execute("SELECT format, COUNT(DISTINCT issue_key) AS n FROM copies GROUP BY format").fetchall()
    by_kind = defaultdict(int)
    for r in rows:
        by_kind[kind(r["format"])] += r["n"]
    return dict(by_kind)
