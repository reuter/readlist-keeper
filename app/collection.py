"""Read-side queries for the Collection and series pages (from the cache filled during sync)."""
import re
from collections import defaultdict

from . import covers, db, ownership

PAGE_SIZE = 40
STATUS_FILTERS = {
    "all": ("All", ""),
    "unread": ("Not started", "s.read_count = 0 AND s.in_progress_count = 0"),
    "progress": ("In progress", "(s.in_progress_count > 0 OR (s.read_count > 0 AND s.read_count < s.books_count))"),
    "read": ("Finished", "s.books_count > 0 AND s.read_count = s.books_count"),
}
SORTS = {
    "name": ("Name", "s.title_sort COLLATE NOCASE"),
    "recent": ("Recently added", "s.created DESC"),
    "lastread": ("Recently read", "s.last_read IS NULL, s.last_read DESC"),
    "size": ("Most issues", "s.books_count DESC"),
}
COMING = {"wanted", "snatched", "downloaded", "adding", "waiting"}


def _num(n: str | None) -> float:
    m = re.match(r"-?\d+(\.\d+)?", (n or "").strip())
    return float(m.group(0)) if m else 1e9


def collection(q: str = "", status: str = "all", inlist: bool = False, publisher: str = "",
               sort: str = "name", page: int = 1) -> dict:
    where, args = ["1=1"], []
    if q.strip():
        where.append("(s.title LIKE ? OR s.publisher LIKE ?)")
        args += [f"%{q.strip()}%"] * 2
    if STATUS_FILTERS.get(status, ("", ""))[1]:
        where.append(STATUS_FILTERS[status][1])
    if publisher:
        where.append("s.publisher = ?")
        args.append(publisher)
    if inlist:
        where.append("s.id IN (SELECT b.series_id FROM entries e JOIN books b ON b.id = e.komga_book_id)")
    order = SORTS.get(sort, SORTS["name"])[1]
    w = " AND ".join(where)
    with db.conn() as c:
        total = c.execute(f"SELECT COUNT(*) FROM series s WHERE {w}", args).fetchone()[0]
        rows = c.execute(f"SELECT * FROM series s WHERE {w} ORDER BY {order} LIMIT ? OFFSET ?",
                         args + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
        ids = [r["id"] for r in rows]
        strips = defaultdict(list)
        lists_using = defaultdict(set)
        if ids:
            ph = ",".join("?" * len(ids))
            for b in c.execute(f"SELECT series_id, number, read, page FROM books WHERE series_id IN ({ph}) "
                               f"ORDER BY number_sort", ids):
                strips[b["series_id"]].append(b)
            for r in c.execute(f"SELECT DISTINCT b.series_id, e.list_id FROM entries e JOIN books b "
                               f"ON b.id = e.komga_book_id WHERE b.series_id IN ({ph})", ids):
                lists_using[r["series_id"]].add(r["list_id"])
        totals = c.execute("SELECT COUNT(*) AS series, COALESCE(SUM(books_count),0) AS books, "
                           "COALESCE(SUM(read_count),0) AS read FROM series").fetchone()
        publishers = c.execute("SELECT publisher, COUNT(*) AS n FROM series WHERE publisher != '' "
                               "GROUP BY publisher ORDER BY n DESC LIMIT 12").fetchall()
        counts = {k: c.execute(f"SELECT COUNT(*) FROM series s WHERE {v[1] or '1=1'}").fetchone()[0]
                  for k, v in STATUS_FILTERS.items()}
    items = []
    for r in rows:
        cells = [{"n": b["number"], "cls": "read" if b["read"] else ("reading" if b["page"] else "unread")}
                 for b in strips[r["id"]]]
        items.append({"s": r, "cells": cells[:120], "more": max(0, len(cells) - 120),
                      "lists": len(lists_using[r["id"]]),
                      "pct": round(100 * r["read_count"] / r["books_count"]) if r["books_count"] else 0})
    return {"items": items, "total": total, "page": page, "pages": max(1, -(-total // PAGE_SIZE)),
            "totals": totals, "publishers": publishers, "counts": counts}


def series_detail(series_id: str) -> dict | None:
    with db.conn() as c:
        s = c.execute("SELECT * FROM series WHERE id = ?", (series_id,)).fetchone()
        if not s:
            return None
        books = c.execute("SELECT * FROM books WHERE series_id = ? ORDER BY number_sort", (series_id,)).fetchall()
        book_ids = [b["id"] for b in books]
        cv_series = set()
        if s["cv_volume_id"]:
            cv_series.add(s["cv_volume_id"])
        if book_ids:
            ph = ",".join("?" * len(book_ids))
            cv_series |= {r[0] for r in c.execute(
                f"SELECT DISTINCT cv_series_id FROM entries WHERE komga_book_id IN ({ph}) "
                f"AND cv_series_id IS NOT NULL", book_ids)}
        entries = []
        if cv_series:
            ph = ",".join("?" * len(cv_series))
            entries = c.execute(
                f"SELECT e.*, l.name AS list_name FROM entries e JOIN lists l ON l.id = e.list_id "
                f"WHERE e.cv_series_id IN ({ph}) ORDER BY e.list_id, e.position", list(cv_series)).fetchall()
    owned = set(book_ids)
    # a Komga file matched to a list issue by name has no ComicVine id of its own: use the list's
    entry_cv = {e["komga_book_id"]: e["cv_issue_id"] for e in entries if e["komga_book_id"] and e["cv_issue_id"]}

    def book_key(b):
        return b["cv_issue_id"] or entry_cv.get(b["id"]) or f"book:{b['id']}"

    keys = [book_key(b) for b in books] + \
           [e["cv_issue_id"] or f"pos:{e['list_id']}:{e['position']}" for e in entries]
    cps = ownership.copies_by_issue(keys)
    read_else = ownership.read_elsewhere()
    covered = covers.covered_by()
    tiles = []
    seen = set()
    for b in books:
        key = book_key(b)
        seen.add(key)
        tiles.append({"n": b["number"], "sort": b["number_sort"], "book_id": b["id"], "key": key,
                      "copies": cps.get(key, []),
                      "cls": "read" if b["read"] else ("reading" if b["page"] else "unread"),
                      "label": "Read" if b["read"] else (f"Page {b['page']}" if b["page"] else "Not read")})
    for e in entries:
        if e["komga_book_id"] in owned or e["status"] == "skipped":
            continue
        key = e["cv_issue_id"] or f"pos:{e['list_id']}:{e['position']}"
        if key in seen:
            continue
        seen.add(key)
        have = cps.get(key, [])
        owned_have = [c for c in have if ownership.kind(c["format"]) != "borrowed"]
        if key in read_else:
            cls, lbl = "read", "Read"
        elif owned_have:
            cls, lbl = "other", ownership.FORMATS[owned_have[0]["format"]][1]
        elif key in covered:
            cls, lbl = "covered", "Covered"
        elif have:
            cls, lbl = "borrowed", ownership.FORMATS[have[0]["format"]][1]
        elif e["status"] in COMING:
            cls, lbl = "coming", "On the way"
        else:
            cls, lbl = "missing", "Missing"
        tiles.append({"n": e["number"], "sort": _num(e["number"]), "entry": e, "key": key,
                      "copies": have, "cls": cls, "label": lbl})
    tiles.sort(key=lambda t: t["sort"])
    per_list = defaultdict(lambda: {"total": 0, "owned": 0, "read": 0, "name": "", "id": None})
    for e in entries:
        p = per_list[e["list_id"]]
        p["name"], p["id"] = e["list_name"], e["list_id"]
        if e["status"] == "skipped":
            continue
        p["total"] += 1
        p["owned"] += e["status"] in ("read", "reading", "unread")
        p["read"] += e["status"] == "read"
    missing = sum(1 for t in tiles if t["cls"] == "missing")
    elsewhere = sum(1 for t in tiles if any(ownership.kind(c["format"]) != "borrowed" for c in t["copies"]))
    coming = sum(1 for t in tiles if t["cls"] == "coming")
    tile_keys = {t["key"] for t in tiles}
    bundles = [b for b in covers.all_bundles().values() if b["kind"] == "collection" and tile_keys & set(b["items"])]
    return {"s": s, "tiles": tiles, "lists": list(per_list.values()), "missing": missing, "coming": coming,
            "elsewhere": elsewhere, "bundles": bundles}
