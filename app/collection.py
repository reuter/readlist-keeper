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


def outside_series() -> list[dict]:
    """Series you have only outside Komga (store, shelf, library) or have read elsewhere.
    Built from reading-list issues, so they look like Komga series rows (id "cv:<ComicVine volume>")."""
    with db.conn() as c:
        in_komga = {r[0] for r in c.execute("SELECT cv_volume_id FROM series WHERE cv_volume_id IS NOT NULL")}
        in_komga |= {r[0] for r in c.execute(
            "SELECT DISTINCT cv_series_id FROM entries WHERE komga_book_id IS NOT NULL AND cv_series_id IS NOT NULL")}
        copies = {}
        for r in c.execute("SELECT issue_key, format, created FROM copies"):
            copies.setdefault(r["issue_key"], []).append(r)
        reads = {r["issue_key"]: r["read_at"] for r in c.execute("SELECT * FROM reads")}
        keys = set(copies) | set(reads)
        if not keys:
            return []
        ents = []
        kl = list(keys)
        for i in range(0, len(kl), 500):
            part = kl[i:i + 500]
            ents += c.execute(f"SELECT * FROM entries WHERE cv_issue_id IN ({','.join('?' * len(part))}) "
                              f"AND cv_series_id IS NOT NULL", part).fetchall()
        added = c.execute("SELECT * FROM items").fetchall()
    ents = list(ents) + [{"cv_series_id": it["cv_series_id"] or f"name:{it['series']}", "series": it["series"],
                          "volume": it["volume"], "year": it["year"], "cv_issue_id": it["issue_key"], "number": it["number"],
                          "list_id": None} for it in added if it["issue_key"] in keys]
    groups = defaultdict(lambda: {"issues": {}, "lists": set()})
    for e in ents:
        if e["cv_series_id"] in in_komga:
            continue
        g = groups[e["cv_series_id"]]
        g["name"], g["year"] = e["series"], e["volume"] or e["year"]
        g["issues"][e["cv_issue_id"]] = e["number"]
        if e["list_id"]:
            g["lists"].add(e["list_id"])
    from . import library
    out = []
    for cvid, g in groups.items():
        info = library.series_info(cvid, fetch=False)
        issue_keys = list(g["issues"])
        read = sum(1 for k in issue_keys if k in reads)
        created = min((cp["created"] for k in issue_keys for cp in copies.get(k, [])), default=None)
        last = max((reads[k] for k in issue_keys if k in reads), default=None)
        cells = sorted(({"n": g["issues"][k], "cls": "read" if k in reads else "unread"} for k in issue_keys),
                       key=lambda x: _num(x["n"]))
        if info and info["count"] and info["count"] > len(cells):   # the rest of the run, not owned
            cells += [{"n": "", "cls": "notowned"} for _ in range(info["count"] - len(cells))]
        out.append({
            "id": f"cv:{cvid}", "title": g["name"], "title_sort": g["name"],
            "publisher": info["publisher"] if info else "", "year": (info["year"] if info else None) or g["year"],
            "summary": "", "books_count": len(issue_keys), "read_count": read, "unread_count": len(issue_keys) - read,
            "in_progress_count": 0, "total_count": info["count"] if info else None, "cv_volume_id": cvid, "created": created,
            "last_read": last, "outside": True, "cells": cells, "lists": len(g["lists"]),
        })
    return out


def _status_ok(r, status: str) -> bool:
    if status == "unread":
        return r["read_count"] == 0 and r["in_progress_count"] == 0
    if status == "progress":
        return r["in_progress_count"] > 0 or 0 < r["read_count"] < r["books_count"]
    if status == "read":
        return r["books_count"] > 0 and r["read_count"] == r["books_count"]
    return True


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
    w = " AND ".join(where)
    outside = outside_series()
    with db.conn() as c:
        komga_rows = [dict(r) for r in c.execute(f"SELECT * FROM series s WHERE {w}", args)]
        totals = dict(c.execute("SELECT COUNT(*) AS series, COALESCE(SUM(books_count),0) AS books, "
                                "COALESCE(SUM(read_count),0) AS read FROM series").fetchone())
        publishers = c.execute("SELECT publisher, COUNT(*) AS n FROM series WHERE publisher != '' "
                               "GROUP BY publisher ORDER BY n DESC LIMIT 12").fetchall()
        counts = {k: c.execute(f"SELECT COUNT(*) FROM series s WHERE {v[1] or '1=1'}").fetchone()[0]
                  for k, v in STATUS_FILTERS.items()}
    for o in outside:
        totals["series"] += 1
        totals["books"] += o["books_count"]
        totals["read"] += o["read_count"]
        for k in counts:
            counts[k] += _status_ok(o, k)
    totals["outside"] = len(outside)
    ql = q.strip().lower()
    matching_outside = [o for o in outside if (not ql or ql in o["title"].lower()) and _status_ok(o, status)
                        and not publisher and (not inlist or o["lists"])]
    rows = komga_rows + matching_outside
    keyf = {
        "name": (lambda r: (r["title_sort"] or "").lower(), False),
        "recent": (lambda r: r["created"] or "", True),
        "lastread": (lambda r: r["last_read"] or "", True),
        "size": (lambda r: r["books_count"] or 0, True),
    }.get(sort, None) or (lambda r: (r["title_sort"] or "").lower(), False)
    rows.sort(key=keyf[0], reverse=keyf[1])
    total = len(rows)
    rows = rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]

    ids = [r["id"] for r in rows if not r.get("outside")]
    strips = defaultdict(list)
    lists_using = defaultdict(set)
    if ids:
        with db.conn() as c:
            ph = ",".join("?" * len(ids))
            for b in c.execute(f"SELECT series_id, number, read, page FROM books WHERE series_id IN ({ph}) "
                               f"ORDER BY number_sort", ids):
                strips[b["series_id"]].append(b)
            for r in c.execute(f"SELECT DISTINCT b.series_id, e.list_id FROM entries e JOIN books b "
                               f"ON b.id = e.komga_book_id WHERE b.series_id IN ({ph})", ids):
                lists_using[r["series_id"]].add(r["list_id"])
    items = []
    for r in rows:
        if r.get("outside"):
            cells, n_lists = r["cells"], r["lists"]
        else:
            cells = [{"n": b["number"], "cls": "read" if b["read"] else ("reading" if b["page"] else "unread")}
                     for b in strips[r["id"]]]
            n_lists = len(lists_using[r["id"]])
        items.append({"s": r, "cells": cells[:120], "more": max(0, len(cells) - 120), "lists": n_lists,
                      "pct": round(100 * r["read_count"] / r["books_count"]) if r["books_count"] else 0})
    trades = [b for b in covers.all_bundles().values() if b["kind"] == "collection"]
    if ql:
        trades = [b for b in trades if ql in (b["title"] or "").lower()]
    trades.sort(key=lambda b: (b["title"] or "").lower())
    return {"items": items, "total": total, "page": page, "pages": max(1, -(-total // PAGE_SIZE)),
            "totals": totals, "publishers": publishers, "counts": counts, "trades": trades}


def series_detail(series_id: str) -> dict | None:
    if series_id.startswith("cv:"):
        s = next((o for o in outside_series() if o["id"] == series_id), None)
        if not s:   # nothing owned yet, but the series may still be in a reading list
            with db.conn() as c:
                e = c.execute("SELECT * FROM entries WHERE cv_series_id=? LIMIT 1", (series_id[3:],)).fetchone()
            if not e:
                with db.conn() as c:
                    e = c.execute("SELECT series, volume, year FROM items WHERE cv_series_id=? LIMIT 1",
                                  (series_id[3:],)).fetchone()
            if not e:
                return None
            s = {"id": series_id, "title": e["series"], "year": e["volume"] or e["year"], "publisher": "",
                 "summary": "", "books_count": 0, "read_count": 0, "total_count": None,
                 "cv_volume_id": series_id[3:], "outside": True}
    else:
        s = None
    with db.conn() as c:
        if s is None:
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
    if cv_series:   # issues you added by search or scan that aren't in a list
        with db.conn() as c:
            ph = ",".join("?" * len(cv_series))
            added = c.execute(f"SELECT * FROM items WHERE cv_series_id IN ({ph})", list(cv_series)).fetchall()
        more = ownership.copies_by_issue([it["issue_key"] for it in added])
        for it in added:
            key = it["issue_key"]
            if key in seen:
                continue
            seen.add(key)
            have = more.get(key, [])
            owned_have = [c for c in have if ownership.kind(c["format"]) != "borrowed"]
            if key in read_else:
                cls, lbl = "read", "Read"
            elif owned_have:
                cls, lbl = "other", ownership.FORMATS[owned_have[0]["format"]][1]
            elif have:
                cls, lbl = "borrowed", ownership.FORMATS[have[0]["format"]][1]
            else:
                cls, lbl = "missing", "Not owned"
            tiles.append({"n": it["number"], "sort": _num(it["number"]), "item": it, "key": key,
                          "copies": have, "cls": cls, "label": lbl})
    cvid = s["cv_volume_id"] if series_id.startswith("cv:") else None
    if cvid and str(cvid).isdigit():
        from . import comicvine, library
        info = library.series_info(cvid)
        if info:
            s = dict(s)
            s["total_count"], s["publisher"] = info["count"], info["publisher"] or s.get("publisher", "")
            s["year"] = info["year"] or s.get("year")
        if comicvine.enabled():
            try:
                run = comicvine.volume_issues(cvid)
            except Exception:
                run = []
            for i in run:
                if i["cv_issue_id"] in seen:
                    continue
                seen.add(i["cv_issue_id"])
                tiles.append({"n": i["number"], "sort": _num(i["number"]), "item": i, "key": i["cv_issue_id"],
                              "copies": [], "cls": "missing", "label": "Not owned"})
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
