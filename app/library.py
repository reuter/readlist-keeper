"""Finding issues to add, and recording ones that aren't in any reading list."""
import re

from . import comicvine, db
from .komga import norm_number, norm_series


def _split_query(q: str) -> tuple[str, str | None]:
    q = q.strip()
    m = re.match(r"^(.*?)\s*#?\s*(\d+[\w.]*)$", q)
    if m and m.group(1):
        return m.group(1).strip(), m.group(2)
    return q, None


def _rank(series: str, words: str) -> tuple:
    """Exact name first, then names starting with the search, then the rest; shorter names first."""
    a, b = (series or "").casefold(), words.casefold().strip()
    return (0 if a == b else 1 if a.startswith(b) else 2, len(a), a)


def local_search(q: str, limit: int = 30) -> list[dict]:
    """Issues you already know about: reading lists, Komga, and ones added here before."""
    words, number = _split_query(q)
    like = f"%{words}%"
    out, seen = [], set()
    with db.conn() as c:
        rows = c.execute("SELECT * FROM entries WHERE series LIKE ? ORDER BY series, position", (like,)).fetchall()
        for e in rows:
            if number and norm_number(e["number"]) != norm_number(number):
                continue
            k = e["cv_issue_id"] or f"pos:{e['list_id']}:{e['position']}"
            if k in seen:
                continue
            seen.add(k)
            out.append({"key": k, "series": e["series"], "number": e["number"], "year": e["year"],
                        "volume": e["volume"], "cv_series_id": e["cv_series_id"], "book_id": e["komga_book_id"],
                        "where": "In your reading lists"})
        for b in c.execute("SELECT b.*, s.title AS st, s.year AS sy FROM books b JOIN series s ON s.id=b.series_id "
                           "WHERE s.title LIKE ? ORDER BY s.title, b.number_sort", (like,)):
            if number and norm_number(b["number"]) != norm_number(number):
                continue
            k = b["cv_issue_id"] or f"book:{b['id']}"
            if k in seen:
                continue
            seen.add(k)
            out.append({"key": k, "series": b["st"], "number": b["number"], "year": b["sy"], "volume": b["sy"],
                        "cv_series_id": None, "book_id": b["id"], "where": "In Komga"})
        for it in c.execute("SELECT * FROM items WHERE series LIKE ?", (like,)):
            if number and norm_number(it["number"]) != norm_number(number):
                continue
            if it["issue_key"] in seen:
                continue
            seen.add(it["issue_key"])
            out.append({"key": it["issue_key"], "series": it["series"], "number": it["number"], "year": it["year"],
                        "volume": it["volume"], "cv_series_id": it["cv_series_id"], "book_id": None,
                        "where": "Added before", "cover": it["cover_url"]})
    out.sort(key=lambda r: _rank(r["series"], words) + (_num_key(r["number"]),))
    return out[:limit]


def _num_key(n) -> float:
    m = re.match(r"-?\d+(\.\d+)?", str(n or ""))
    return float(m.group(0)) if m else 1e9


def known_series(q: str = "") -> list[dict]:
    """Series to choose from (for 'which series is this barcode?' and 'which issues does this trade collect?')."""
    like = f"%{q.strip()}%"
    out, seen = [], set()
    with db.conn() as c:
        for s in c.execute("SELECT id, title, year, books_count FROM series WHERE title LIKE ? ORDER BY title_sort", (like,)):
            out.append({"id": s["id"], "label": f"{s['title']}" + (f" ({s['year']})" if s["year"] else ""),
                        "detail": f"{s['books_count']} in Komga"})
        for e in c.execute("SELECT cv_series_id, series, volume, COUNT(*) AS n FROM entries WHERE series LIKE ? "
                           "AND cv_series_id IS NOT NULL GROUP BY cv_series_id ORDER BY series", (like,)):
            sid = f"cv:{e['cv_series_id']}"
            if sid in seen:
                continue
            seen.add(sid)
            out.append({"id": sid, "label": f"{e['series']}" + (f" ({e['volume']})" if e["volume"] else ""),
                        "detail": f"{e['n']} in your reading lists"})
        for it in c.execute("SELECT cv_series_id, series, volume FROM items WHERE series LIKE ? AND cv_series_id IS NOT NULL "
                            "GROUP BY cv_series_id", (like,)):
            sid = f"cv:{it['cv_series_id']}"
            if sid not in seen:
                seen.add(sid)
                out.append({"id": sid, "label": f"{it['series']}" + (f" ({it['volume']})" if it["volume"] else ""),
                            "detail": "added before"})
    if q.strip():
        out.sort(key=lambda r: _rank(r["label"].rsplit(" (", 1)[0], q))
    return out


def issue_in_series(series_id: str, number: str) -> dict | None:
    """The issue #number of a series (Komga id or cv:<ComicVine volume>), wherever we know it from."""
    n = norm_number(number)
    with db.conn() as c:
        if not series_id.startswith("cv:"):
            s = c.execute("SELECT * FROM series WHERE id=?", (series_id,)).fetchone()
            for b in c.execute("SELECT * FROM books WHERE series_id=?", (series_id,)):
                if norm_number(b["number"]) == n:
                    e = c.execute("SELECT * FROM entries WHERE komga_book_id=? LIMIT 1", (b["id"],)).fetchone()
                    key = b["cv_issue_id"] or (e["cv_issue_id"] if e and e["cv_issue_id"] else f"book:{b['id']}")
                    return {"key": key, "series": s["title"] if s else "", "number": b["number"],
                            "year": s["year"] if s else "", "book_id": b["id"], "cv_series_id": s["cv_volume_id"] if s else None}
            return None
        cvid = series_id[3:]
        for e in c.execute("SELECT * FROM entries WHERE cv_series_id=?", (cvid,)):
            if norm_number(e["number"]) == n:
                return {"key": e["cv_issue_id"], "series": e["series"], "number": e["number"], "year": e["year"],
                        "volume": e["volume"], "book_id": e["komga_book_id"], "cv_series_id": cvid}
        for it in c.execute("SELECT * FROM items WHERE cv_series_id=?", (cvid,)):
            if norm_number(it["number"]) == n:
                return {"key": it["issue_key"], "series": it["series"], "number": it["number"], "year": it["year"],
                        "volume": it["volume"], "book_id": None, "cv_series_id": cvid, "cover": it["cover_url"]}
    if comicvine.enabled():
        for i in comicvine.volume_issues(cvid):
            if norm_number(i["number"]) == n:
                return {"key": i["cv_issue_id"], "series": i["series"], "number": i["number"], "year": i["year"],
                        "book_id": None, "cv_series_id": cvid, "cover": i["cover"]}
    return None


def ensure_item(info: dict):
    """Remember an issue that isn't in a reading list or Komga, so the Collection can show it."""
    key = info["key"]
    with db.conn() as c:
        known = c.execute("SELECT 1 FROM entries WHERE cv_issue_id=? LIMIT 1", (key,)).fetchone() or \
            (key.startswith("book:") and c.execute("SELECT 1 FROM books WHERE id=?", (key[5:],)).fetchone())
        if known:
            return
        volume = info.get("volume") or _series_year(c, info.get("cv_series_id")) or info.get("year")
        c.execute("INSERT OR IGNORE INTO items(issue_key, series, number, volume, year, cv_series_id, cover_url, created) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (key, info.get("series"), info.get("number"), volume,
                   info.get("year"), info.get("cv_series_id"), info.get("cover"), db.now()))
    series_info(info.get("cv_series_id"))


def _series_year(c, cv_series_id) -> str | None:
    """The year a series started (how series are told apart), from your lists or ComicVine."""
    if not cv_series_id:
        return None
    r = c.execute("SELECT volume FROM entries WHERE cv_series_id=? AND volume IS NOT NULL AND volume != '' LIMIT 1",
                  (cv_series_id,)).fetchone() or \
        c.execute("SELECT volume FROM items WHERE cv_series_id=? AND volume IS NOT NULL LIMIT 1", (cv_series_id,)).fetchone()
    if r:
        return r["volume"]
    if comicvine.enabled():
        try:
            return str(comicvine.volume(cv_series_id).get("year") or "") or None
        except Exception:
            return None
    return None


def series_info(cv_series_id, fetch: bool = True):
    """Name, publisher and issue count of a ComicVine series, saved so pages don't need ComicVine."""
    if not cv_series_id or not str(cv_series_id).isdigit():
        return None
    with db.conn() as c:
        row = c.execute("SELECT * FROM series_info WHERE cv_series_id=?", (cv_series_id,)).fetchone()
    if row or not fetch or not comicvine.enabled():
        return row
    try:
        v = comicvine.volume(cv_series_id)
    except Exception:
        return None
    with db.conn() as c:
        c.execute("INSERT OR REPLACE INTO series_info VALUES (?,?,?,?,?,?,?)",
                  (cv_series_id, v["series"], str(v["year"] or ""), v["publisher"], v["count"], v["cover"], db.now()))
        return c.execute("SELECT * FROM series_info WHERE cv_series_id=?", (cv_series_id,)).fetchone()


def fill_series_info(limit: int = 20) -> int:
    """Look up series you have issues of outside Komga that haven't been looked up yet (a few per sync)."""
    if not comicvine.enabled():
        return 0
    with db.conn() as c:
        ids = [r[0] for r in c.execute(
            "SELECT DISTINCT cv_series_id FROM items WHERE cv_series_id IS NOT NULL AND cv_series_id NOT IN "
            "(SELECT cv_series_id FROM series_info) UNION SELECT DISTINCT e.cv_series_id FROM entries e "
            "JOIN copies cp ON cp.issue_key=e.cv_issue_id WHERE e.cv_series_id IS NOT NULL AND e.cv_series_id NOT IN "
            "(SELECT cv_series_id FROM series_info)")]
    done = 0
    for cid in ids[:limit]:
        if series_info(cid):
            done += 1
    return done


def upc_series(base: str):
    with db.conn() as c:
        return c.execute("SELECT * FROM upc_series WHERE upc_base=?", (base,)).fetchone()


def remember_upc(base: str, series_id: str, label: str):
    with db.conn() as c:
        c.execute("INSERT OR REPLACE INTO upc_series(upc_base, cv_series_id, series, komga_series_id, created) "
                  "VALUES (?,?,?,?,?)",
                  (base, series_id[3:] if series_id.startswith("cv:") else None, label,
                   None if series_id.startswith("cv:") else series_id, db.now()))


def local_search_key(key: str) -> list[dict]:
    """An issue by its key, from lists, Komga or added items."""
    with db.conn() as c:
        if key.startswith("book:"):
            b = c.execute("SELECT b.*, s.title AS st, s.year AS sy FROM books b JOIN series s ON s.id=b.series_id "
                          "WHERE b.id=?", (key[5:],)).fetchone()
            return [{"key": key, "series": b["st"], "number": b["number"], "year": b["sy"], "book_id": b["id"],
                     "cv_series_id": None}] if b else []
        e = c.execute("SELECT * FROM entries WHERE cv_issue_id=? LIMIT 1", (key,)).fetchone()
        if e:
            return [{"key": key, "series": e["series"], "number": e["number"], "year": e["year"], "volume": e["volume"],
                     "book_id": e["komga_book_id"], "cv_series_id": e["cv_series_id"]}]
        b = c.execute("SELECT b.*, s.title AS st, s.year AS sy FROM books b JOIN series s ON s.id=b.series_id "
                      "WHERE b.cv_issue_id=?", (key,)).fetchone()
        if b:
            return [{"key": key, "series": b["st"], "number": b["number"], "year": b["sy"], "book_id": b["id"],
                     "cv_series_id": None}]
        it = c.execute("SELECT * FROM items WHERE issue_key=?", (key,)).fetchone()
        if it:
            return [{"key": key, "series": it["series"], "number": it["number"], "year": it["year"],
                     "volume": it["volume"], "book_id": None, "cv_series_id": it["cv_series_id"], "cover": it["cover_url"]}]
    return []
