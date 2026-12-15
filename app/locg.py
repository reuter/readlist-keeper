"""League of Comic Geeks bridge, using its Bulk Import / Export files (there is no API).

In:  their export (xlsx or csv) -> issues you own there count as owned here (so Mylar won't download them),
     issues marked read there are marked read here (and in Komga).
Out: a file in their format with what you've read or own here, to upload with Bulk Import.
Issues are matched on series name + start year + issue number.
"""
import csv
import io
import re
from collections import defaultdict

from . import db, ownership
from .komga import norm_number, norm_series

HEADERS = ["Publisher Name", "Series Name", "Full Title", "Release Date", "In Collection", "In Wish List",
           "Marked Read", "My Rating", "Media Format", "Price Paid", "Date Purchased", "Condition", "Notes", "Tags"]
SOURCE = "League of Comic Geeks"
# how League of Comic Geeks spells the big publishers
PUBLISHERS = {"marvel": "Marvel Comics", "dc": "DC Comics", "image": "Image Comics", "dark horse": "Dark Horse Comics",
              "idw": "IDW Publishing", "boom! studios": "BOOM! Studios", "boom": "BOOM! Studios"}


def _publisher(p) -> str:
    p = (p or "").strip()
    return PUBLISHERS.get(p.lower(), p)
YEAR = re.compile(r"\s*\((\d{4})\)\s*$")


# ---------------- reading their file ----------------

def read_file(data: bytes, filename: str) -> list[dict]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = list(wb.worksheets[0].iter_rows(values_only=True))
    else:
        text = data.decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return []
    head = [str(h or "").strip() for h in rows[0]]
    if "Series Name" not in head or "Full Title" not in head:
        raise ValueError("That doesn't look like a League of Comic Geeks export (no Series Name / Full Title columns).")
    return [{head[i]: r[i] for i in range(min(len(head), len(r)))} for r in rows[1:] if any(v not in (None, "") for v in r)]


def _flag(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "x")


def split_series(name: str) -> tuple[str, str | None]:
    """'Tron: Betrayal (2010)' -> ('Tron: Betrayal', '2010')."""
    name = (name or "").strip()
    m = YEAR.search(name)
    return (name[:m.start()].strip(), m.group(1)) if m else (name, None)


def issue_number(full_title: str) -> str | None:
    """'Batman: The Killing Joke #1 5th Printing' -> '1'. None for books without a number (trades, one-shots)."""
    m = re.search(r"#\s*([0-9]+(?:\.[0-9]+)?[A-Za-z]?|½|[A-Za-z]+-?[0-9]*)", full_title or "")
    return m.group(1) if m else None


# ---------------- matching ----------------

def _index():
    """(series, year, number) -> [issue] for everything the app knows: Komga, reading lists, added issues."""
    idx = defaultdict(list)
    no_year = defaultdict(list)

    def add(series, year, number, key, book_id=None, read=False):
        s, n = norm_series(series), norm_number(str(number or ""))
        if not s or not n:
            return
        it = {"key": key, "book_id": book_id, "read": read}
        idx[(s, str(year or ""), n)].append(it)
        no_year[(s, n)].append(it)

    with db.conn() as c:
        entry_cv = {r["komga_book_id"]: r["cv_issue_id"] for r in c.execute(
            "SELECT komga_book_id, cv_issue_id FROM entries WHERE komga_book_id IS NOT NULL AND cv_issue_id IS NOT NULL")}
        for b in c.execute("SELECT b.*, s.title AS st, s.year AS sy FROM books b JOIN series s ON s.id=b.series_id"):
            name, y = split_series(b["st"])
            key = b["cv_issue_id"] or entry_cv.get(b["id"]) or f"book:{b['id']}"
            add(name, y or b["sy"], b["number"], key, b["id"], bool(b["read"]))
        for e in c.execute("SELECT * FROM entries"):
            key = e["cv_issue_id"] or f"pos:{e['list_id']}:{e['position']}"
            add(e["series"], e["volume"] or e["year"], e["number"], key, e["komga_book_id"])
        for it in c.execute("SELECT * FROM items"):
            add(it["series"], it["volume"] or it["year"], it["number"], it["issue_key"])
    return idx, no_year


def _find(idx, no_year, series, year, number):
    s, n = norm_series(series), norm_number(number)
    hits = idx.get((s, str(year or ""), n)) or []
    if not hits:   # year missing or different: only accept if just one series of that name has the issue
        cands = no_year.get((s, n)) or []
        if len({c["key"] for c in cands}) == 1:
            hits = cands
    if not hits:
        return None
    # prefer the Komga file, then a ComicVine-keyed issue
    hits = sorted(hits, key=lambda h: (h["book_id"] is None, not h["key"].isdigit()))
    return hits[0]


def _fmt_for(row) -> str:
    media = str(row.get("Media Format") or "").lower()
    title = str(row.get("Full Title") or "").lower()
    if "digital" in media:
        return "store"
    if "omnibus" in title or re.search(r"\bhc\b|hardcover", title):
        return "omnibus"
    if re.search(r"\btpb\b|\bvol\.?\s*\d|trade paperback", title):
        return "trade"
    return "single"


def plan(rows: list[dict]) -> dict:
    """What an import would change, without changing anything."""
    idx, no_year = _index()
    copies = ownership.copies_by_issue()
    read_else = ownership.read_elsewhere()
    own, read, same, unmatched, nonum = [], [], 0, [], 0
    seen = set()
    for r in rows:
        in_coll, marked = _flag(r.get("In Collection")), _flag(r.get("Marked Read"))
        if not (in_coll or marked):
            continue   # wish list only
        series, year = split_series(str(r.get("Series Name") or ""))
        num = issue_number(str(r.get("Full Title") or ""))
        label = str(r.get("Full Title") or series)
        if num is None:
            nonum += 1
            unmatched.append({"title": label, "why": "no issue number (trade or one-shot)"})
            continue
        hit = _find(idx, no_year, series, year, num)
        if not hit:
            unmatched.append({"title": label, "why": "not in Komga or your reading lists"})
            continue
        if hit["key"] in seen:
            continue
        seen.add(hit["key"])
        changed = False
        if in_coll and not hit["book_id"]:
            have = [c for c in copies.get(hit["key"], []) if ownership.kind(c["format"]) != "borrowed"]
            if not have:
                own.append({"key": hit["key"], "title": label, "format": _fmt_for(r)})
                changed = True
        if marked and not (hit["read"] or hit["key"] in read_else):
            read.append({"key": hit["key"], "book_id": hit["book_id"], "title": label})
            changed = True
        same += not changed
    return {"own": own, "read": read, "same": same, "unmatched": unmatched, "rows": len(rows)}


# ---------------- writing their file ----------------

def export_rows(since: str | None = None) -> list[list]:
    """Issues you've read or own here, in League of Comic Geeks' import format.
    Things that came from League of Comic Geeks are left out, so nothing goes round in circles."""
    out = {}
    copies = ownership.copies_by_issue()
    reads = {}
    with db.conn() as c:
        for r in c.execute("SELECT * FROM reads"):
            reads[r["issue_key"]] = r["read_at"]
        from_locg = {r["issue_key"] for r in c.execute("SELECT issue_key FROM locg_in")}
        entry_cv = {r["komga_book_id"]: r["cv_issue_id"] for r in c.execute(
            "SELECT komga_book_id, cv_issue_id FROM entries WHERE komga_book_id IS NOT NULL AND cv_issue_id IS NOT NULL")}
        pubs = {r["cv_series_id"]: r["publisher"] for r in c.execute("SELECT cv_series_id, publisher FROM series_info")}
        pubs.update({r["cv_volume_id"]: r["publisher"] for r in c.execute(
            "SELECT cv_volume_id, publisher FROM series WHERE cv_volume_id IS NOT NULL AND publisher IS NOT NULL")})

        def put(key, publisher, series, year, number, owned, media, read, when):
            if since and (when or "") < since:
                return
            if key in from_locg or not series or number in (None, ""):
                return
            if not (owned or read):
                return
            name = f"{series} ({year})" if year else series
            out[key] = [_publisher(publisher), name, f"{series} #{number}", "", 1 if owned else 0, 0,
                        1 if read else 0, "", media, "", "", "", "", ""]

        for b in c.execute("SELECT b.*, s.title AS st, s.year AS sy, s.publisher AS sp FROM books b "
                           "JOIN series s ON s.id=b.series_id"):
            name, y = split_series(b["st"])
            key = b["cv_issue_id"] or entry_cv.get(b["id"]) or f"book:{b['id']}"
            put(key, b["sp"], name, y or b["sy"], b["number"], True, "Digital", bool(b["read"]),
                max(b["progress_at"] or "", b["created"] or ""))
        def other(key, series, year, number, cv_series=None):
            if key in out:
                return
            mine = [cp for cp in copies.get(key, []) if cp["source"] != SOURCE]
            owned = [cp for cp in mine if ownership.kind(cp["format"]) != "borrowed"]
            read = key in reads
            media = "Digital" if owned and ownership.kind(owned[0]["format"]) == "digital" else "Print"
            when = max([cp["created"] or "" for cp in mine] + [reads.get(key) or ""])
            put(key, pubs.get(cv_series, ""), series, year, number, bool(owned), media if owned else "", read, when)

        for e in c.execute("SELECT * FROM entries WHERE cv_issue_id IS NOT NULL AND komga_book_id IS NULL"):
            other(e["cv_issue_id"], e["series"], e["volume"] or e["year"], e["number"], e["cv_series_id"])
        for it in c.execute("SELECT * FROM items"):
            other(it["issue_key"], it["series"], it["volume"] or it["year"], it["number"], it["cv_series_id"])
    return sorted(out.values(), key=lambda r: (r[1].lower(), float(re.match(r"\d+", r[2].rsplit("#", 1)[-1]).group(0))
                                               if re.match(r"\d+", r[2].rsplit("#", 1)[-1]) else 0))


def export_xlsx(rows) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Comics"
    ws.append(HEADERS)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_csv(rows) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(HEADERS)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def apply(p: dict, set_read) -> tuple[int, int, list[str]]:
    """Make the changes plan() listed. set_read(book_id, key, True) marks read here and in Komga."""
    errors, owned, read = [], 0, 0
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO locg_in(issue_key, created) VALUES (?,?)",
                      [(x["key"], db.now()) for x in p["own"] + p["read"]])
    for x in p["own"]:
        ownership.add_copy(x["key"], x["format"], SOURCE)
        owned += 1
    for x in p["read"]:
        try:
            set_read(x["book_id"], x["key"], True)
            read += 1
        except Exception as ex:
            errors.append(f"{x['title']}: {ex}")
    return owned, read, errors
