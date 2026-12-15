"""The sync loop: reading lists -> match against Komga -> ask Mylar for what's missing -> keep Komga read lists current."""
import json
import re
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from . import cbl, db
from .config import settings
from .komga import (Komga, book_series_year, cv_from_file, cv_from_links, cv_volume_from_links, local_path,
                    norm_number, norm_series)
from .mylar import HAVE, Mylar
from . import compose, covers, ownership

sync_lock = threading.Lock()
wake = threading.Event()

OWNED = {"read", "reading", "unread", "other"}
READABLE = {"reading", "unread", "other", "borrowed"}   # you can read these now


def _ago(ts: str | None, hours: float) -> bool:
    """True if ts is missing or older than `hours`."""
    if not ts:
        return True
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - t > timedelta(hours=hours)


# ---------------- lists ----------------

def _entry_key(b) -> str:
    return b["cv_issue_id"] or f"{b['series']}|{b['volume']}|{b['number']}"


def store_entries(list_id: int, parsed: dict):
    with db.conn() as c:
        old = {(_entry_key(r)): r["skip"] for r in c.execute(
            "SELECT * FROM entries WHERE list_id=?", (list_id,))}
        c.execute("DELETE FROM entries WHERE list_id=?", (list_id,))
        for pos, b in enumerate(parsed["books"], start=1):
            c.execute(
                """INSERT INTO entries(list_id, position, series, volume, number, year,
                   cv_series_id, cv_issue_id, skip, status, source_list)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (list_id, pos, b["series"], b["volume"], b["number"], b["year"],
                 b["cv_series_id"], b["cv_issue_id"], old.get(_entry_key(b), 0), "new", b.get("source_list")))


def rebuild(list_id: int, _seen=None):
    """Recompose a list from its own order plus inserted/combined lists, then anything built on it."""
    _seen = _seen or set()
    if list_id in _seen:   # guard against loops (A inside B inside A)
        return
    _seen.add(list_id)
    store_entries(list_id, {"books": compose.compose(list_id)})
    for dep in compose.dependents(list_id):
        rebuild(dep, _seen)


def set_list_books(list_id: int, books: list[dict]):
    compose.set_base(list_id, books)
    rebuild(list_id)


def import_list(data: bytes, source_url: str | None) -> int:
    parsed = cbl.parse(data)
    if not parsed["books"]:
        raise ValueError("That file has no issues in it.")
    h = cbl.digest(data)
    with db.conn() as c:
        row = None
        if source_url:
            row = c.execute("SELECT id FROM lists WHERE source_url=?", (source_url,)).fetchone()
        if row:
            list_id = row["id"]
            c.execute("UPDATE lists SET name=?, cbl_hash=?, last_fetched=? WHERE id=?",
                      (parsed["name"], h, db.now(), list_id))
        else:
            cur = c.execute(
                "INSERT INTO lists(name, source_url, cbl_hash, last_fetched, created) VALUES (?,?,?,?,?)",
                (parsed["name"], source_url, h, db.now(), db.now()))
            list_id = cur.lastrowid
    set_list_books(list_id, parsed["books"])
    missing_ids = sum(1 for b in parsed["books"] if not b["cv_issue_id"])
    db.log(f"Imported '{parsed['name']}' ({len(parsed['books'])} issues"
           + (f", {missing_ids} without ComicVine IDs" if missing_ids else "") + ")")
    return list_id


def refresh_lists(force: bool = False):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM lists WHERE source_url IS NOT NULL AND source_url != ''").fetchall()
    for r in rows:
        if not force and not _ago(r["last_fetched"], settings.LIST_REFRESH_HOURS):
            continue
        try:
            data = cbl.fetch(r["source_url"])
        except Exception as e:
            db.log(f"Couldn't refresh '{r['name']}' from its URL: {e}", "warn")
            continue
        h = cbl.digest(data)
        if h == r["cbl_hash"]:
            with db.conn() as c:
                c.execute("UPDATE lists SET last_fetched=? WHERE id=?", (db.now(), r["id"]))
            continue
        parsed = cbl.parse(data)
        set_list_books(r["id"], parsed["books"])
        with db.conn() as c:
            c.execute("UPDATE lists SET cbl_hash=?, last_fetched=?, name=? WHERE id=?",
                      (h, db.now(), parsed["name"], r["id"]))
        db.log(f"'{parsed['name']}' changed upstream; reloaded ({len(parsed['books'])} issues)")


# ---------------- Komga index ----------------

class Index:
    def __init__(self, books: list[dict]):
        self.by_id = {b["id"]: b for b in books}
        self.by_cv: dict[str, dict] = {}
        self.by_name: dict[tuple, list[dict]] = defaultdict(list)
        self.by_name_noyear: dict[tuple, list[dict]] = defaultdict(list)
        self.cv_source: dict[str, str] = {}
        self.library_ids = Counter(b.get("libraryId") for b in books)

        cache = {}
        if settings.file_fallback:
            with db.conn() as c:
                cache = {r["book_id"]: (r["file_key"], r["cv_issue_id"])
                         for r in c.execute("SELECT * FROM book_cache")}
        new_cache = []
        for b in books:
            if b.get("deleted"):
                continue
            cv = cv_from_links(b)
            src = "cv"
            if not cv and settings.file_fallback:
                key = b.get("fileHash") or b.get("fileLastModified") or ""
                hit = cache.get(b["id"])
                if hit and hit[0] == key:
                    cv = hit[1]
                else:
                    p = local_path(b.get("url"))
                    cv = cv_from_file(p) if p else None
                    new_cache.append((b["id"], key, cv))
                src = "file"
            if cv:
                self.by_cv.setdefault(cv, b)
                self.cv_source[cv] = src
            s = norm_series(b.get("seriesTitle"))
            n = norm_number((b.get("metadata") or {}).get("number") or str(b.get("number")))
            y = book_series_year(b)
            self.by_name[(s, y, n)].append(b)
            self.by_name_noyear[(s, n)].append(b)
        if new_cache:
            with db.conn() as c:
                c.executemany("INSERT OR REPLACE INTO book_cache(book_id, file_key, cv_issue_id) VALUES (?,?,?)",
                              new_cache)

    def match(self, e, manual: dict) -> tuple[dict | None, str | None]:
        cv = e["cv_issue_id"]
        if cv and cv in manual and manual[cv] in self.by_id:
            return self.by_id[manual[cv]], "manual"
        if cv and cv in self.by_cv:
            return self.by_cv[cv], self.cv_source.get(cv, "cv")
        s, n = norm_series(e["series"]), norm_number(e["number"])
        y = (e["volume"] or "").strip() or None
        cands = self.by_name.get((s, y, n), [])
        if len(cands) == 1:
            return cands[0], "name"
        # No year on the Komga side at all: accept only an unambiguous name + number hit
        cands = [b for b in self.by_name_noyear.get((s, n), []) if book_series_year(b) is None]
        if len(cands) == 1 and len(self.by_name_noyear.get((s, n), [])) == 1:
            return cands[0], "name?"
        return None, None


def _progress_status(book: dict) -> str:
    rp = book.get("readProgress")
    if rp and rp.get("completed"):
        return "read"
    if rp and (rp.get("page") or 0) > 0:
        return "reading"
    return "unread"


# ---------------- main sync ----------------

def run_sync(force_refresh: bool = False):
    if not sync_lock.acquire(blocking=False):
        return
    started = time.time()
    try:
        db.kv_set("sync_state", "running")
        refresh_lists(force_refresh)
        komga = Komga()
        books = komga.all_books()
        index = Index(books)
        try:
            _cache_library(komga.all_series(), books, index)
        except Exception as ex:
            db.log(f"Couldn't refresh the collection view from Komga: {ex}", "warn")
        with db.conn() as c:
            manual = {r["cv_issue_id"]: r["komga_book_id"] for r in c.execute("SELECT * FROM mappings")}
            lists = c.execute("SELECT * FROM lists").fetchall()

        # 1) match every entry against Komga
        updates = []
        progress = []
        all_entries = {}
        copies = ownership.copies_by_issue()
        read_else = ownership.read_elsewhere()
        covered = covers.covered_by()
        borrowed_only = set()
        for lst in lists:
            with db.conn() as c:
                ents = c.execute("SELECT * FROM entries WHERE list_id=? ORDER BY position", (lst["id"],)).fetchall()
            all_entries[lst["id"]] = ents
            for e in ents:
                book, how = index.match(e, manual)
                key = e["cv_issue_id"] or (f"book:{book['id']}" if book else None)
                cps = copies.get(key, []) if key else []
                owned_cps = [c for c in cps if ownership.kind(c["format"]) != "borrowed"]
                if e["skip"]:
                    st, detail = "skipped", None
                elif book:
                    st, detail = _progress_status(book), None
                elif key in read_else:
                    st, detail = "read", "Read elsewhere"
                elif owned_cps:
                    st, detail = "other", None   # owned outside Komga: nothing to download
                elif key in covered:
                    st, detail = "covered", f"Covered by {covered[key]['title']}"
                else:
                    st, detail = "missing", None
                    if cps:
                        borrowed_only.add(e["id"])   # still downloads; shown as borrowed below
                updates.append([book["id"] if book else None, how, st, detail, e["id"]])
                rp = (book or {}).get("readProgress") or {}
                progress.append((rp.get("lastModified") or rp.get("readDate"), e["id"]))
        status_by_entry = {u[4]: u for u in updates}
        entry_by_id = {e["id"]: e for ents in all_entries.values() for e in ents}

        # 2) Mylar: show what it knows, and ask for what's missing on auto-fetch lists
        mylar = Mylar()
        komga_scan_needed = False
        if mylar.enabled:
            try:
                komga_scan_needed = _mylar_step(mylar, lists, all_entries, status_by_entry)
            except Exception as ex:
                db.log(f"Mylar step failed: {ex}", "error")
        for u in updates:
            if u[4] in borrowed_only and u[2] not in ("downloaded",):
                was = u[3]
                u[2], u[3] = "borrowed", ("Downloading a copy to keep" if u[2] in
                                            ("wanted", "snatched", "adding", "waiting") else was)
            if u[2] == "missing" and not u[3]:
                u[3] = "Mylar not configured" if not mylar.enabled else None

        with db.conn() as c:
            c.executemany("UPDATE entries SET komga_book_id=?, matched_by=?, status=?, detail=? WHERE id=?", updates)
            c.executemany("UPDATE entries SET progress_at=? WHERE id=?", progress)

        # 3) nudge Komga to pick up files Mylar finished downloading
        if komga_scan_needed and _ago(db.kv_get("last_komga_scan"), 1):
            lib = settings.KOMGA_LIBRARY_ID or (index.library_ids.most_common(1)[0][0] if index.library_ids else None)
            if lib:
                try:
                    komga.scan_library(lib)
                    db.kv_set("last_komga_scan", db.now())
                    db.log("Asked Komga to rescan the library for newly downloaded issues")
                except Exception as ex:
                    db.log(f"Komga scan request failed: {ex}", "warn")

        # 4) collections that are files in Komga: keep read status in step both ways
        tpb_of = {}
        try:
            book_of_key = {}
            for u in updates:   # list issue -> the Komga file it was matched to (by any method)
                e = entry_by_id.get(u[4])
                if e is not None and u[0]:
                    book_of_key.setdefault(_key_of({"cv_issue_id": e["cv_issue_id"], "komga_book_id": u[0]}), u[0])
            tpb_of = _sync_collections(komga, index, read_else, book_of_key)
        except Exception as ex:
            db.log(f"Updating trades/collections failed: {ex}", "error")

        # 5) keep the Komga read lists in step
        for lst in lists:
            if lst["sync_readlist"]:
                try:
                    _sync_readlist(komga, lst, tpb_of)
                except Exception as ex:
                    db.log(f"Updating Komga read list for '{lst['name']}' failed: {ex}", "error")

        db.kv_set("last_sync", db.now())
        db.kv_set("last_error", "")
        db.kv_set("komga_books", len(books))
        db.kv_set("komga_books_with_cv", len(index.by_cv))
        _library_stats(books)
        try:
            from . import library
            n = library.fill_series_info()
            if n:
                db.log(f"Looked up {n} series on ComicVine")
        except Exception as ex:
            db.log(f"ComicVine series lookup failed: {ex}", "warn")
        db.log(f"Sync done in {time.time() - started:.0f}s — {len(books)} books in Komga, "
               f"{len(index.by_cv)} with ComicVine IDs")
    except Exception as ex:
        db.kv_set("last_error", str(ex))
        db.log(f"Sync failed: {ex}", "error")
    finally:
        db.kv_set("sync_state", "idle")
        sync_lock.release()


def _mylar_step(mylar: Mylar, lists, all_entries, status_by_entry) -> bool:
    in_mylar = mylar.series_ids()
    with db.conn() as c:
        actions = {(r["kind"], r["cv_id"]): r["at"] for r in c.execute("SELECT * FROM mylar_actions")}

    def mark(kind, cv_id):
        with db.conn() as c:
            c.execute("INSERT OR REPLACE INTO mylar_actions(kind, cv_id, at) VALUES (?,?,?)", (kind, cv_id, db.now()))

    status_cache: dict[str, dict] = {}

    def statuses(series_id):
        if series_id not in status_cache:
            try:
                status_cache[series_id] = mylar.issue_statuses(series_id)
            except Exception as ex:
                db.log(f"Mylar getComic {series_id} failed: {ex}", "warn")
                status_cache[series_id] = {}
        return status_cache[series_id]

    adds = queues = 0
    scan_needed = False
    for lst in lists:
        missing = [e for e in all_entries[lst["id"]] if status_by_entry[e["id"]][2] == "missing"]
        window = set(e["id"] for e in (missing[:settings.WANT_WINDOW] if settings.WANT_WINDOW else missing))
        for e in missing:
            u = status_by_entry[e["id"]]
            sid, iid = e["cv_series_id"], e["cv_issue_id"]
            act = bool(lst["auto_fetch"]) and e["id"] in window
            if not sid or not iid:
                u[3] = "No ComicVine ID in the list — map it by hand"
                continue
            if sid not in in_mylar:
                if not act:
                    u[3] = "Series not in Mylar" + ("" if lst["auto_fetch"] else " (auto-download is off)")
                    continue
                if not _ago(actions.get(("add", sid)), settings.RETRY_HOURS):
                    u[2], u[3] = "adding", "Series is being added to Mylar"
                elif adds < settings.MAX_SERIES_ADDS_PER_SYNC:
                    try:
                        mylar.add_series(sid)
                        mark("add", sid)
                        actions[("add", sid)] = db.now()
                        adds += 1
                        in_mylar_note = f"Added {e['series']} ({e['volume']}) to Mylar"
                        db.log(in_mylar_note)
                        u[2], u[3] = "adding", "Series is being added to Mylar"
                    except Exception as ex:
                        u[2], u[3] = "error", f"Mylar add failed: {ex}"
                else:
                    u[2], u[3] = "waiting", "Queued — will add series on a later sync"
                continue
            st = statuses(sid).get(iid)
            low = (st or "").lower()
            if st is None:
                u[2], u[3] = "error", "Mylar has the series but not this issue (annual? try Refresh in Mylar)"
            elif low in HAVE:
                u[2], u[3] = "downloaded", "Mylar has the file but Komga hasn't matched it yet"
                scan_needed = True
            elif low == "snatched":
                u[2], u[3] = "snatched", "Downloading"
            elif low == "wanted" and ("queue", iid) not in actions:
                # Already Wanted in Mylar (you or Mylar did it): don't trigger another search,
                # just start the retry clock from now.
                mark("queue", iid)
                actions[("queue", iid)] = db.now()
                u[2], u[3] = "wanted", "Already wanted in Mylar"
            elif low == "wanted" and not (act and _ago(actions.get(("queue", iid)), settings.RETRY_HOURS)):
                u[2], u[3] = "wanted", "Mylar is searching for it"
            elif low == "ignored":
                u[2], u[3] = "ignored", "Marked Ignored in Mylar"
            elif act and queues < settings.MAX_ISSUE_QUEUES_PER_SYNC and _ago(actions.get(("queue", iid)), settings.RETRY_HOURS):
                try:
                    mylar.queue_issue(iid)
                    mark("queue", iid)
                    queues += 1
                    u[2], u[3] = "wanted", "Asked Mylar to search for it"
                except Exception as ex:
                    u[2], u[3] = "error", f"Mylar queue failed: {ex}"
            elif act:
                u[2], u[3] = "waiting", f"Mylar status: {st} — will ask again"
            else:
                u[3] = f"Mylar status: {st}" + ("" if lst["auto_fetch"] else " (auto-download is off)")
    if adds or queues:
        db.log(f"Mylar: added {adds} series, asked for {queues} issues")
    return scan_needed


def _key_of(row) -> str | None:
    if row["cv_issue_id"]:
        return row["cv_issue_id"]
    return f"book:{row['komga_book_id']}" if row["komga_book_id"] else None


def _sync_collections(komga: Komga, index: "Index", read_else: set[str],
                      book_of_key: dict[str, str] | None = None) -> dict[str, str]:
    """For collections linked to a Komga file: finishing the file marks its issues read, and finishing
    all the issues marks the file read. Only changes since the last sync are passed on, so marking one
    issue unread again doesn't get overridden. Returns issue key -> Komga file id for the read lists."""
    tpb_of = {}
    changed = False

    book_of_key = book_of_key or {}

    def book_for(key):
        if key.startswith("book:"):
            return index.by_id.get(key[5:])
        return index.by_cv.get(key) or index.by_id.get(book_of_key.get(key, ""))

    def is_read(key):
        if key in read_else:
            return True
        b = book_for(key)
        return bool(b and (b.get("readProgress") or {}).get("completed"))

    for b in covers.all_bundles().values():
        if b["kind"] != "collection" or not b["komga_book_id"]:
            continue
        tpb = index.by_id.get(b["komga_book_id"])
        if not tpb:
            continue
        for k in b["items"]:
            tpb_of.setdefault(k, tpb["id"])
        tpb_read = bool((tpb.get("readProgress") or {}).get("completed"))
        all_read = bool(b["items"]) and all(is_read(k) for k in b["items"])
        if tpb_read and not b["last_tpb_read"] and not all_read:
            for k in b["items"]:
                if not is_read(k):
                    book = book_for(k)
                    if book:
                        komga.set_read(book["id"], True)
                    else:
                        ownership.set_read_elsewhere(k, True)
            all_read = changed = True
            db.log(f"Finished {b['title']} in Komga, so marked its {len(b['items'])} issues read")
        elif all_read and not b["last_all_read"] and not tpb_read:
            komga.set_read(tpb["id"], True)
            tpb_read = changed = True
            db.log(f"All issues of {b['title']} are read, so marked the file read in Komga")
        with db.conn() as c:
            # only if it's still the same collection, linked to the same file
            c.execute("UPDATE bundles SET last_tpb_read=?, last_all_read=? WHERE id=? AND komga_book_id=? AND created=?",
                      (int(tpb_read), int(all_read), b["id"], b["komga_book_id"], b["created"]))
    if changed:
        wake.set()   # recompute statuses with the new read marks
    return tpb_of


def _sync_readlist(komga: Komga, lst, tpb_of: dict[str, str] | None = None):
    tpb_of = tpb_of or {}
    with db.conn() as c:
        rows = c.execute("SELECT komga_book_id, cv_issue_id, status FROM entries WHERE list_id=? ORDER BY position",
                         (lst["id"],)).fetchall()
    ids, seen = [], set()
    for r in rows:
        if r["status"] in ("skipped", "covered"):
            continue
        b = tpb_of.get(_key_of(r)) or r["komga_book_id"]   # a trade file stands in for its issues
        if b and b not in seen:
            ids.append(b)
            seen.add(b)
    if not ids:
        return
    total = sum(1 for r in rows if r["status"] not in ("skipped", "covered"))
    summary = f"Managed by Readlist Keeper. {len(ids)} of {total} issues in your library."
    name = settings.READLIST_PREFIX + lst["name"]
    rl_id = lst["komga_readlist_id"]
    if rl_id and komga.readlist(rl_id) is None:
        rl_id = None
    if not rl_id:
        existing = komga.find_readlist_by_name(name)
        if existing:
            rl_id = existing["id"]
            komga.update_readlist(rl_id, ids, summary)
        else:
            rl_id = komga.create_readlist(name, summary, ids)["id"]
        db.log(f"Komga read list ready: {name} ({len(ids)} issues)")
    elif json.loads(lst["komga_readlist_books"] or "[]") != ids:
        komga.update_readlist(rl_id, ids, summary)
        db.log(f"Komga read list updated: {name} ({len(ids)} issues)")
    with db.conn() as c:
        c.execute("UPDATE lists SET komga_readlist_id=?, komga_readlist_books=? WHERE id=?",
                  (rl_id, json.dumps(ids), lst["id"]))


def _year(s: str | None) -> str | None:
    return s[:4] if s and len(s) >= 4 and s[:4].isdigit() else None


def _cache_library(series: list[dict], books: list[dict], index: "Index"):
    """Keep a local copy of Komga's series and books for the Collection and series pages."""
    cv_of = {b["id"]: cv for cv, b in index.by_cv.items()}
    last_read: dict[str, str] = {}
    book_rows = []
    for b in books:
        if b.get("deleted"):
            continue
        m = b.get("metadata") or {}
        rp = b.get("readProgress") or {}
        at = rp.get("lastModified") or rp.get("readDate")
        if at and at > last_read.get(b.get("seriesId"), ""):
            last_read[b.get("seriesId")] = at
        try:
            ns = float(m.get("numberSort"))
        except (TypeError, ValueError):
            try:
                ns = float(b.get("number"))
            except (TypeError, ValueError):
                ns = 0.0
        book_rows.append((
            b["id"], b.get("seriesId"), m.get("number") or str(b.get("number") or ""), ns,
            m.get("title") or b.get("name"), 1 if rp.get("completed") else 0,
            rp.get("page") or 0, (b.get("media") or {}).get("pagesCount") or 0,
            at, b.get("created"), cv_of.get(b["id"]),
        ))
    series_rows = []
    for s in series:
        if s.get("deleted"):
            continue
        m = s.get("metadata") or {}
        bm = s.get("booksMetadata") or {}
        title = m.get("title") or s.get("name") or ""
        year = _year(bm.get("releaseDate"))
        if not year:
            ym = re.search(r"\((\d{4})\)", s.get("name") or "")
            year = ym.group(1) if ym else None
        series_rows.append((
            s["id"], title, m.get("titleSort") or title, m.get("publisher") or "", year,
            m.get("summary") or bm.get("summary") or "",
            s.get("booksCount") or 0, s.get("booksReadCount") or 0, s.get("booksUnreadCount") or 0,
            s.get("booksInProgressCount") or 0, m.get("totalBookCount"),
            cv_volume_from_links(s), s.get("created"), last_read.get(s["id"]),
        ))
    with db.conn() as c:
        c.execute("DELETE FROM books")
        c.executemany("INSERT INTO books VALUES (?,?,?,?,?,?,?,?,?,?,?)", book_rows)
        c.execute("DELETE FROM series")
        c.executemany("INSERT INTO series VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", series_rows)


def _library_stats(books: list[dict]):
    """Numbers and recent additions for the home screen."""
    live = [b for b in books if not b.get("deleted")]
    read = sum(1 for b in live if (b.get("readProgress") or {}).get("completed"))
    reading = sum(1 for b in live if (b.get("readProgress") or {}) and not b["readProgress"].get("completed"))
    db.kv_set("komga_read", read)
    db.kv_set("komga_reading", reading)
    db.kv_set("komga_series", len({b.get("seriesId") for b in live}))
    recent = sorted(live, key=lambda b: b.get("created") or "", reverse=True)[:10]
    db.kv_set("recent_books", json.dumps([{
        "id": b["id"], "series": b.get("seriesTitle") or "",
        "number": (b.get("metadata") or {}).get("number") or "",
        "read": bool((b.get("readProgress") or {}).get("completed")),
    } for b in recent]))


# ---------------- summaries for the UI ----------------

def list_summary(list_id: int) -> dict:
    with db.conn() as c:
        ents = c.execute("SELECT * FROM entries WHERE list_id=? ORDER BY position", (list_id,)).fetchall()
    counts = Counter(e["status"] for e in ents)
    active = [e for e in ents if e["status"] not in ("skipped", "covered")]
    total = len(active)
    read = counts["read"]
    owned = sum(counts[s] for s in OWNED) + counts["borrowed"]   # everything you can read right now
    coming = sum(counts[s] for s in ("wanted", "snatched", "downloaded", "adding", "waiting"))
    up_next = next((e for e in active if e["status"] != "read"), None)
    next_readable = next((e for e in active if e["status"] in READABLE), None)
    # how many issues you can read in a row from your current spot before hitting a gap
    streak = 0
    started = False
    for e in active:
        if e["status"] == "read" and not started:
            continue
        started = True
        if e["status"] in READABLE:
            streak += 1
        else:
            break
    return {
        "total": total, "read": read, "owned": owned, "coming": coming,
        "missing": total - owned - coming, "counts": counts,
        "up_next": up_next, "next_readable": next_readable, "streak": streak,
        "pct_read": round(100 * read / total) if total else 0,
        "pct_owned": round(100 * owned / total) if total else 0,
        "pct_coming": round(100 * coming / total) if total else 0,
    }


def loop():
    time.sleep(3)
    while True:
        run_sync()
        wake.wait(settings.SYNC_MINUTES * 60)
        wake.clear()
