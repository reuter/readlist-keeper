"""One item standing in for others.

  substitute  — e.g. Doctor Strange: Season One read in place of Strange Tales #115.
                The replaced issue shows as "covered": not downloaded, left out of progress.
  collection  — a trade, omnibus or other collected edition covering a run of issues.
                Having it makes the issues owned (via ordinary copies tagged with the collection);
                reading it marks them read; a digital edition can be a file in Komga, which then
                stands in for its issues in the Komga read list and keeps read status in step both ways.
"""
from collections import defaultdict

from . import db, ownership


def all_bundles():
    with db.conn() as c:
        bundles = {b["id"]: dict(b) for b in c.execute("SELECT * FROM bundles")}
        for r in c.execute("SELECT * FROM bundle_items"):
            if r["bundle_id"] in bundles:
                bundles[r["bundle_id"]].setdefault("items", []).append(r["issue_key"])
    for b in bundles.values():
        b.setdefault("items", [])
    return bundles


def get(bundle_id: int):
    return all_bundles().get(bundle_id)


def covered_by() -> dict[str, dict]:
    """issue key -> the substitute bundle that replaces it"""
    out = {}
    for b in all_bundles().values():
        if b["kind"] == "substitute":
            for k in b["items"]:
                out[k] = b
    return out


def collections_by_key() -> dict[str, list[dict]]:
    out = defaultdict(list)
    for b in all_bundles().values():
        if b["kind"] == "collection":
            for k in b["items"]:
                out[k].append(b)
    return out


def add_substitute(replaced_key: str, by_key: str, title: str) -> int:
    with db.conn() as c:
        # one substitute per replaced issue
        old = c.execute("SELECT b.id FROM bundles b JOIN bundle_items i ON i.bundle_id = b.id "
                        "WHERE b.kind='substitute' AND i.issue_key=?", (replaced_key,)).fetchall()
        for o in old:
            c.execute("DELETE FROM bundle_items WHERE bundle_id=?", (o["id"],))
            c.execute("DELETE FROM bundles WHERE id=?", (o["id"],))
        cur = c.execute("INSERT INTO bundles(kind, title, by_key, created) VALUES ('substitute',?,?,?)",
                        (title, by_key, db.now()))
        c.execute("INSERT INTO bundle_items(bundle_id, issue_key) VALUES (?,?)", (cur.lastrowid, replaced_key))
        return cur.lastrowid


def add_collection(title: str, keys: list[str], fmt: str | None, source: str = "") -> int:
    with db.conn() as c:
        cur = c.execute("INSERT INTO bundles(kind, title, format, source, created) VALUES ('collection',?,?,?,?)",
                        (title.strip(), fmt, source.strip(), db.now()))
        bid = cur.lastrowid
        c.executemany("INSERT OR IGNORE INTO bundle_items(bundle_id, issue_key) VALUES (?,?)", [(bid, k) for k in keys])
    if fmt:
        set_format(bid, fmt, source)
    return bid


def set_format(bundle_id: int, fmt: str | None, source: str = ""):
    """How you have the collection. Stored as copies on each covered issue, tagged with the collection."""
    b = get(bundle_id)
    with db.conn() as c:
        c.execute("DELETE FROM copies WHERE bundle_id=?", (bundle_id,))
        c.execute("UPDATE bundles SET format=?, source=? WHERE id=?", (fmt, source.strip(), bundle_id))
        if fmt:
            c.executemany("INSERT INTO copies(issue_key, format, source, created, bundle_id) VALUES (?,?,?,?,?)",
                          [(k, fmt, b["title"], db.now(), bundle_id) for k in b["items"]])


def link_komga(bundle_id: int, book_id: str | None):
    with db.conn() as c:
        c.execute("UPDATE bundles SET komga_book_id=?, last_tpb_read=NULL, last_all_read=NULL WHERE id=?",
                  (book_id, bundle_id))
    b = get(bundle_id)
    if book_id and not b["format"]:
        set_format(bundle_id, "komga", "")
    elif not book_id and b["format"] == "komga":
        set_format(bundle_id, None)


def delete(bundle_id: int):
    with db.conn() as c:
        c.execute("DELETE FROM copies WHERE bundle_id=?", (bundle_id,))
        c.execute("DELETE FROM bundle_items WHERE bundle_id=?", (bundle_id,))
        c.execute("DELETE FROM bundles WHERE id=?", (bundle_id,))
