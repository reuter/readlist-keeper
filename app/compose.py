"""Lists built from other lists.

* Event inside a list: insert another list (e.g. an event's reading order) at a chosen point.
  Issues the two lists share are read once, inside the event, so they're dropped from their
  original spots in the host list.
* Combined list: several lists one after another, each issue only once (first place wins).

Every list keeps its own original order (base_books); entries are rebuilt from that plus its
parts whenever something changes, so upstream updates to any list flow through.
"""
import json

from . import db

FIELDS = ("series", "volume", "number", "year", "cv_series_id", "cv_issue_id")


def key(b) -> str:
    return b.get("cv_issue_id") or f"{b.get('series')}|{b.get('volume')}|{b.get('number')}"


def base_books(list_id: int) -> list[dict]:
    with db.conn() as c:
        row = c.execute("SELECT base_books FROM lists WHERE id=?", (list_id,)).fetchone()
        if row and row["base_books"]:
            return json.loads(row["base_books"])
        # lists imported before this feature: their entries are the original order
        ents = c.execute("SELECT * FROM entries WHERE list_id=? AND source_list IS NULL ORDER BY position",
                         (list_id,)).fetchall()
    books = [{f: e[f] for f in FIELDS} for e in ents]
    set_base(list_id, books)
    return books


def set_base(list_id: int, books: list[dict]):
    with db.conn() as c:
        c.execute("UPDATE lists SET base_books=? WHERE id=?",
                  (json.dumps([{f: b.get(f) for f in FIELDS} for b in books]), list_id))


def parts_of(list_id: int):
    with db.conn() as c:
        return c.execute("SELECT p.*, l.name AS child_name FROM list_parts p JOIN lists l ON l.id = p.child_list_id "
                         "WHERE p.list_id=? ORDER BY p.id", (list_id,)).fetchall()


def dependents(child_id: int) -> list[int]:
    with db.conn() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT list_id FROM list_parts WHERE child_list_id=?", (child_id,))]


def compose(list_id: int) -> list[dict]:
    with db.conn() as c:
        lst = c.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    parts = parts_of(list_id)
    out, seen = [], set()

    def emit(b, source=None):
        k = key(b)
        if k in seen:
            return
        seen.add(k)
        out.append({**{f: b.get(f) for f in FIELDS}, "source_list": source})

    if (lst["kind"] or "cbl") == "combined":
        for p in parts:
            for b in base_books(p["child_list_id"]):
                emit(b, p["child_list_id"])
        return out

    base = base_books(list_id)
    blocks = [(p, base_books(p["child_list_id"])) for p in parts if p["mode"] == "event"]
    event_keys = {key(b) for _, books in blocks for b in books}
    base_keys = [key(b) for b in base]
    placed = set()
    for b, k in zip(base, base_keys):
        for p, books in blocks:
            if p["id"] not in placed and p["before_key"] == k:
                placed.add(p["id"])
                for eb in books:
                    emit(eb, p["child_list_id"])
        if k not in event_keys:
            emit(b)
    for p, books in blocks:          # insertion point gone, or "at the end"
        if p["id"] not in placed:
            for eb in books:
                emit(eb, p["child_list_id"])
    return out


def suggested_before(list_id: int, child_id: int) -> str | None:
    """Where the event's first issue already appears in the list (its first tie-in)."""
    child = {key(b) for b in base_books(child_id)}
    for b in base_books(list_id):
        if key(b) in child:
            return key(b)
    return None


def add_part(list_id: int, child_id: int, mode: str, before_key: str | None):
    with db.conn() as c:
        c.execute("INSERT INTO list_parts(list_id, child_list_id, mode, before_key, created) VALUES (?,?,?,?,?)",
                  (list_id, child_id, mode, before_key, db.now()))


def remove_part(part_id: int) -> int | None:
    with db.conn() as c:
        p = c.execute("SELECT * FROM list_parts WHERE id=?", (part_id,)).fetchone()
        if not p:
            return None
        c.execute("DELETE FROM list_parts WHERE id=?", (part_id,))
    return p["list_id"]
