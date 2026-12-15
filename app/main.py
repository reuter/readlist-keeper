import time
import re
from urllib.parse import urlencode
import json
import threading
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import isbn as isbn_lib
from . import locg
from . import barcode, catalog, cbl, cbro, collection, comicvine, compose, covers, db, library, ownership, sync
from .config import settings
from .komga import Komga

HERE = Path(__file__).parent
app = FastAPI(title="Readlist Keeper")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")

STATUS_LABEL = {
    "read": "Read", "reading": "Reading", "unread": "Ready to read",
    "downloaded": "Downloaded – not matched", "snatched": "Downloading", "wanted": "Searching",
    "adding": "Adding series", "waiting": "Queued", "missing": "Missing", "ignored": "Ignored",
    "error": "Problem", "skipped": "Skipped", "new": "Not synced yet",
    "other": "Owned elsewhere", "borrowed": "Borrowed", "covered": "Covered",
}
FILTERS = {
    "all": None,
    "owned": {"read", "reading", "unread", "other"},
    "unread": {"reading", "unread", "other", "borrowed"},
    "coming": {"wanted", "snatched", "downloaded", "adding", "waiting"},
    "missing": {"missing", "error", "ignored", "new"},
    "attention": {"downloaded", "error"},
    "skipped": {"skipped", "covered"},
}


def issue_key(e) -> str:
    """How an issue is identified for copies and read-elsewhere marks."""
    if e["cv_issue_id"]:
        return e["cv_issue_id"]
    if e["komga_book_id"]:
        return f"book:{e['komga_book_id']}"
    return f"pos:{e['list_id']}:{e['position']}"


def label(e) -> str:
    vol = f" ({e['volume']})" if e["volume"] else ""
    return f"{e['series']}{vol} #{e['number']}"


def when(ts: str | None) -> str:
    """UTC timestamp -> local MM/DD/YYYY h:mm AM/PM."""
    if not ts:
        return "never"
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    try:
        t = t.astimezone(ZoneInfo(settings.TZ_LABEL)) if settings.TZ_LABEL else t.astimezone()
    except Exception:
        pass
    return t.strftime("%m/%d/%Y %I:%M %p").replace(" 0", " ")


templates.env.filters["when"] = when


def komga_book_url(book_id: str) -> str:
    return f"{settings.komga_link_base}/book/{book_id}"


def komga_series_url(series_id: str) -> str:
    return f"{settings.komga_link_base}/series/{series_id}"


def komga_readlist_url(rl_id: str) -> str:
    # Komga's web app uses the singular /readlist/<id>
    return f"{settings.komga_link_base}/readlist/{rl_id}"
templates.env.globals.update(issue_key=issue_key, FORMATS=ownership.MENU_FORMATS, copy_chip=ownership.chip, copy_kind=ownership.kind, komga_book_url=komga_book_url, komga_series_url=komga_series_url, komga_readlist_url=komga_readlist_url, settings=settings, STATUS_LABEL=STATUS_LABEL, label=label,
                             kv=db.kv_get, FILTERS=FILTERS)


@app.on_event("startup")
def startup():
    db.init()
    db.kv_set("sync_state", "idle")
    threading.Thread(target=sync.loop, daemon=True).start()


def _wake():
    sync.wake.set()


def _continue_reading(lists_with_summary):
    """The issue to pick up next: whatever you read most recently, in the list it belongs to."""
    with db.conn() as c:
        last = c.execute(
            "SELECT * FROM entries WHERE progress_at IS NOT NULL AND status != 'skipped' "
            "ORDER BY progress_at DESC LIMIT 1").fetchone()
    by_id = {l["id"]: (l, s) for l, s in lists_with_summary}
    if last and last["list_id"] in by_id:
        lst, s = by_id[last["list_id"]]
        if last["status"] == "reading":
            return lst, s, last
        if s["next_readable"]:
            return lst, s, s["next_readable"]
    for lst, s in lists_with_summary:
        if s["next_readable"]:
            return lst, s, s["next_readable"]
    return None


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with db.conn() as c:
        lists = c.execute("SELECT * FROM lists ORDER BY name").fetchall()
        attention = c.execute(
            "SELECT e.*, l.name AS list_name FROM entries e JOIN lists l ON l.id = e.list_id "
            "WHERE e.status IN ('downloaded', 'error') ORDER BY l.name, e.position LIMIT 6").fetchall()
        attention_total = c.execute(
            "SELECT COUNT(*) FROM entries WHERE status IN ('downloaded', 'error')").fetchone()[0]
    cards = [(l, sync.list_summary(l["id"])) for l in lists]
    recent = json.loads(db.kv_get("recent_books", "[]") or "[]")
    cont = _continue_reading(cards)
    cont_copies = ownership.copies_by_issue([issue_key(cont[2])]).get(issue_key(cont[2]), []) if cont else []
    return templates.TemplateResponse(request, "home.html", {
        "cards": cards, "cont": cont, "cont_copies": cont_copies, "recent": recent[:5],
        "elsewhere": ownership.summary(),
        "attention": attention, "attention_total": attention_total,
    })


def _list_names() -> dict[int, str]:
    with db.conn() as c:
        return {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM lists")}


@app.get("/lists", response_class=HTMLResponse)
def lists_page(request: Request):
    with db.conn() as c:
        lists = c.execute("SELECT * FROM lists ORDER BY name").fetchall()
        n_parts = {r[0]: r[1] for r in c.execute("SELECT list_id, COUNT(*) FROM list_parts GROUP BY list_id")}
        used_in = {r[0]: r[1] for r in c.execute("SELECT child_list_id, COUNT(DISTINCT list_id) FROM list_parts GROUP BY child_list_id")}
    cards = [(l, sync.list_summary(l["id"])) for l in lists]
    return templates.TemplateResponse(request, "lists.html", {"cards": cards, "n_parts": n_parts, "used_in": used_in})


# ---------------- adding books: search and barcode scanning (stage 7) ----------------

def _redir(path: str, **query) -> RedirectResponse:
    """Redirect with a message, quoted so text like "#15" survives."""
    return RedirectResponse(f"{path}?{urlencode(query)}", status_code=303)


@app.get("/add", response_class=HTMLResponse)
def add_page(request: Request, q: str = "", err: str = "", base: str = ""):
    local, cv, cv_err = [], None, None
    if q.strip():
        local = library.local_search(q)
        if comicvine.enabled():
            try:
                cv = comicvine.search(q)
            except Exception as ex:
                cv_err = str(ex)
    keys = [r["key"] for r in local]
    have = ownership.copies_by_issue(keys)
    return templates.TemplateResponse(request, "add.html", {
        "q": q, "local": local, "cv": cv, "cv_err": cv_err, "cv_on": comicvine.enabled(), "err": err, "have": have,
        "base": re.sub(r"\D", "", base), "base_series": library.upc_series(re.sub(r"\D", "", base)) if base else None})


@app.post("/add/scan")
async def add_scan(photo: UploadFile | None = File(None), code: str = Form(""), base: str = Form(""),
                   issue: str = Form("")):
    codes = []
    if base.strip() and issue.strip():
        n = re.sub(r"\D", "", issue)
        if not n:
            return _redir("/add", err="Type the issue number, e.g. 115.", base=base)
        # either the 5 small digits (issue, cover, printing) or just the issue number
        code = base.strip() + (n if len(n) == 5 else f"{int(n):03d}11")
    try:
        if code.strip():
            codes = [code.strip()]
        elif photo is not None and photo.filename:
            codes = barcode.read(await photo.read())
    except Exception as ex:
        return _redir("/add", err=f"Couldn't read that photo: {str(ex)[:120]}")
    if not codes:
        return _redir("/add", err=f"No barcode found. Try again closer, in good light, with the whole barcode "
                                "in the frame, or type the numbers under it.")
    info = barcode.parse(codes[0])
    if info["kind"] == "isbn":
        return RedirectResponse(f"/add/trade?isbn={info['isbn']}", status_code=303)
    if info["kind"] != "upc":
        return _redir("/add", err=f"That barcode ({info['code']}) isn't a comic or book barcode.")
    if not info["issue"]:
        return _redir("/add", base=info["base"])
    known = library.upc_series(info["base"])
    if known:
        sid = f"cv:{known['cv_series_id']}" if known["cv_series_id"] else known["komga_series_id"]
        return RedirectResponse(f"/add/issue?series={sid}&n={info['issue']}&code={info['code']}", status_code=303)
    return RedirectResponse(f"/add/which?base={info['base']}&n={info['issue']}&code={info['code']}", status_code=303)


@app.get("/add/which", response_class=HTMLResponse)
def add_which(request: Request, base: str, n: str, code: str = "", q: str = ""):
    choices = library.known_series(q) if q.strip() else []
    cv = None
    if q.strip() and comicvine.enabled():
        try:
            cv = comicvine.search(q)["volumes"]
        except Exception:
            cv = None
    return templates.TemplateResponse(request, "add_which.html", {
        "base": base, "n": n, "code": code, "q": q, "choices": choices, "cv": cv, "cv_on": comicvine.enabled()})


@app.post("/add/which")
def add_which_set(base: str = Form(...), n: str = Form(...), code: str = Form(""), series_id: str = Form(...),
                  label: str = Form("")):
    library.remember_upc(base, series_id, label)
    db.log(f"Learned barcode {base} = {label or series_id}")
    return RedirectResponse(f"/add/issue?series={series_id}&n={n}&code={code}", status_code=303)


@app.get("/add/issue", response_class=HTMLResponse)
def add_issue_page(request: Request, key: str = "", series: str = "", n: str = "", cv: str = "", code: str = ""):
    info = None
    try:
        if series and n:
            info = library.issue_in_series(series, n)
        elif cv and comicvine.enabled():
            i = comicvine.issue(cv)
            info = {"key": i["cv_issue_id"], **i, "book_id": None}
        elif key:
            info = next((r for r in library.local_search_key(key)), None)
    except Exception as ex:
        return _redir("/add", err=f"{str(ex)[:150]}")
    if not info:
        where = "this series" if series else "that issue"
        hint = "" if comicvine.enabled() else " Adding a ComicVine API key lets the app find issues that aren't in your lists or Komga."
        return _redir("/add", err=f"Couldn't find issue #{n or ''} of {where}.{hint}")
    cps = ownership.copies_by_issue([info["key"]]).get(info["key"], [])
    read = info["key"] in ownership.read_elsewhere()
    with db.conn() as c:
        if info.get("book_id"):
            b = c.execute("SELECT read FROM books WHERE id=?", (info["book_id"],)).fetchone()
            read = read or bool(b and b["read"])
        in_lists = c.execute("SELECT l.id, l.name FROM entries e JOIN lists l ON l.id=e.list_id WHERE e.cv_issue_id=? "
                             "GROUP BY l.id", (info["key"],)).fetchall()
    return templates.TemplateResponse(request, "add_issue.html", {
        "info": info, "copies": cps, "read": read, "in_lists": in_lists, "code": code,
        "series_id": series or (f"cv:{info['cv_series_id']}" if info.get("cv_series_id") else "")})


@app.post("/add/issue")
def add_issue(key: str = Form(...), series: str = Form(""), number: str = Form(""), year: str = Form(""),
              volume: str = Form(""), cv_series_id: str = Form(""), cover: str = Form(""), book_id: str = Form(""),
              format: str = Form(""), source: str = Form(""), read: str = Form(""), series_page: str = Form("")):
    info = {"key": key, "series": series, "number": number, "year": year, "volume": volume,
            "cv_series_id": cv_series_id or None, "cover": cover or None}
    library.ensure_item(info)
    did = []
    if format in ownership.FORMATS:
        ownership.add_copy(key, format, source)
        did.append(ownership.FORMATS[format][0].lower())
    if read == "1":
        _set_read(book_id or None, key, True)
        did.append("read")
    _restatus({key})
    _wake()
    label_ = f"{series} #{number}"
    db.log(f"Added {label_}" + (f": {', '.join(did)}" if did else ""))
    target = series_page or (f"cv:{cv_series_id}" if cv_series_id else "")
    msg = f"Added {label_}" + (f" ({', '.join(did)})" if did else "")
    return _redir(f"/series/{target}", msg=msg) if target else _redir("/add", err=msg)


@app.get("/add/series", response_class=HTMLResponse)
def add_series_page(request: Request, cv: str):
    if not comicvine.enabled():
        return _redir("/add", err=f"Picking issues from a whole series needs a ComicVine API key.")
    try:
        vol, issues = comicvine.volume(cv), comicvine.volume_issues(cv)
    except Exception as ex:
        return _redir("/add", err=f"{str(ex)[:150]}")
    have = ownership.copies_by_issue([i["cv_issue_id"] for i in issues])
    return templates.TemplateResponse(request, "add_series.html", {"vol": vol, "issues": issues, "have": have})


@app.post("/add/series")
async def add_series(request: Request):
    form = await request.form()
    cv = form.get("cv")
    fmt, source, read = form.get("format", ""), form.get("source", ""), form.get("read") == "1"
    picked = set(form.getlist("issue"))
    issues = [i for i in comicvine.volume_issues(cv) if i["cv_issue_id"] in picked]
    for i in issues:
        info = {"key": i["cv_issue_id"], **i}
        library.ensure_item(info)
        if fmt in ownership.FORMATS:
            ownership.add_copy(i["cv_issue_id"], fmt, source)
        if read:
            ownership.set_read_elsewhere(i["cv_issue_id"], True)
    _restatus({i["cv_issue_id"] for i in issues})
    _wake()
    db.log(f"Added {len(issues)} issues of {issues[0]['series'] if issues else 'a series'}")
    return _redir(f"/series/cv:{cv}", msg=f"Added {len(issues)} issues")


@app.get("/add/trade", response_class=HTMLResponse)
def add_trade_page(request: Request, isbn: str):
    found = None
    try:
        found = isbn_lib.lookup(isbn)
    except Exception:
        found = None
    with db.conn() as c:
        existing = c.execute("SELECT id, title FROM bundles WHERE isbn=?", (isbn,)).fetchone()
    return templates.TemplateResponse(request, "add_trade.html", {"isbn": isbn, "found": found, "existing": existing,
                                                                  "ALL_FORMATS": ownership.FORMATS})


@app.post("/add/trade")
def add_trade(isbn_: str = Form("", alias="isbn"), title: str = Form(...), format: str = Form("trade"),
              source: str = Form(""), cover: str = Form(""), read: str = Form("")):
    bid = covers.add_collection(title, [], format if format in ownership.FORMATS else None, source)
    with db.conn() as c:
        c.execute("UPDATE bundles SET isbn=?, cover_url=?, last_all_read=? WHERE id=?",
                  (isbn_ or None, cover or None, 1 if read == "1" else None, bid))
    db.log(f"Added trade {title}")
    return RedirectResponse(f"/bundles/{bid}?new=1" + ("&read=1" if read == "1" else ""), status_code=303)


@app.post("/bundles/{bundle_id}/issues")
def bundle_add_issues(bundle_id: int, series_id: str = Form(...), from_n: str = Form(""), to_n: str = Form(""),
                      mark_read: str = Form("")):
    b = covers.get(bundle_id)
    lo = collection._num(from_n) if from_n.strip() else float("-inf")
    hi = collection._num(to_n) if to_n.strip() else float("inf")
    keys = []
    if series_id.startswith("cv:") and comicvine.enabled():
        try:
            for i in comicvine.volume_issues(series_id[3:]):
                if lo <= collection._num(i["number"]) <= hi:
                    info = {"key": i["cv_issue_id"], **i}
                    library.ensure_item(info)
                    keys.append(i["cv_issue_id"])
        except Exception as ex:
            db.log(f"ComicVine lookup failed: {ex}", "warn")
    if not keys:
        data = collection.series_detail(series_id)
        keys = [t["key"] for t in (data or {}).get("tiles", []) if lo <= t["sort"] <= hi]
    if not keys:
        return _redir(f"/bundles/{bundle_id}", err=f"No issues found in that range. Without a ComicVine key, "
                                f"only issues in your reading lists or Komga can be picked.")
    with db.conn() as c:
        c.executemany("INSERT OR IGNORE INTO bundle_items(bundle_id, issue_key) VALUES (?,?)", [(bundle_id, k) for k in keys])
    covers.set_format(bundle_id, b["format"], b["source"] or "")
    if mark_read == "1":
        for k in keys:
            ownership.set_read_elsewhere(k, True)
    _restatus(set(keys))
    _wake()
    db.log(f"{b['title']}: added {len(keys)} issues")
    return RedirectResponse(f"/bundles/{bundle_id}", status_code=303)


# ---------------- League of Comic Geeks import / export files (stage 8) ----------------

@app.get("/locg", response_class=HTMLResponse)
def locg_page(request: Request, msg: str = "", err: str = ""):
    last = db.kv_get("locg_last_export")
    return templates.TemplateResponse(request, "locg.html", {
        "msg": msg, "err": err, "last": last, "count_all": len(locg.export_rows()),
        "count_new": len(locg.export_rows(last)) if last else None, "plan": None, "ALL_FORMATS": ownership.FORMATS})


@app.post("/locg/upload", response_class=HTMLResponse)
async def locg_upload(request: Request, file: UploadFile = File(...)):
    try:
        rows = locg.read_file(await file.read(), file.filename or "")
    except Exception as ex:
        return _redir("/locg", err=f"Couldn't read that file: {str(ex)[:200]}")
    db.kv_set("locg_pending", json.dumps(rows, default=str))
    p = locg.plan(rows)
    return templates.TemplateResponse(request, "locg.html", {
        "msg": "", "err": "", "last": db.kv_get("locg_last_export"), "count_all": None, "count_new": None,
        "plan": p, "filename": file.filename, "ALL_FORMATS": ownership.FORMATS})


@app.post("/locg/apply")
def locg_apply():
    raw = db.kv_get("locg_pending")
    if not raw:
        return _redir("/locg", err="Upload the file again; nothing is waiting to import.")
    p = locg.plan(json.loads(raw))
    owned, read, errors = locg.apply(p, _set_read)
    db.kv_set("locg_pending", "")
    _restatus({x["key"] for x in p["own"] + p["read"]})
    _wake()
    db.log(f"League of Comic Geeks import: {owned} owned, {read} read" + (f", {len(errors)} failed" if errors else ""),
           "warn" if errors else "info")
    for e in errors[:20]:
        db.log(f"League of Comic Geeks import: {e}", "warn")
    msg = f"Imported: {owned} marked owned, {read} marked read."
    return _redir("/locg", **({"msg": msg} if not errors else {"err": msg + f" {len(errors)} couldn't be marked read; see Activity."}))


@app.get("/locg/export.{ext}")
def locg_export(ext: str, new: int = 0):
    since = db.kv_get("locg_last_export") if new else None
    rows = locg.export_rows(since)
    stamp = time.strftime("%Y-%m-%d")
    db.kv_set("locg_last_export", db.now())
    db.log(f"League of Comic Geeks export: {len(rows)} issues{' (new since last time)' if since else ''}")
    if ext == "csv":
        return Response(locg.export_csv(rows), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="readlist-keeper-for-comicgeeks-{stamp}.csv"'})
    return Response(locg.export_xlsx(rows),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="readlist-keeper-for-comicgeeks-{stamp}.xlsx"'})


# ---------------- notes from comicbookreadingorders.com (stage 6) ----------------

def _notes_for(list_id: int) -> dict[str, dict]:
    with db.conn() as c:
        return {r["issue_key"]: {"note": r["note"], "tags": json.loads(r["tags"] or "[]")}
                for r in c.execute("SELECT * FROM list_notes WHERE list_id=?", (list_id,))}


def _cbro_state(list_id: int) -> dict:
    st = json.loads(db.kv_get(f"cbro:{list_id}", "{}") or "{}")
    if st.get("suggestions"):
        covered = covers.covered_by()
        st["suggestions"] = [g for g in st["suggestions"] if g["replaces_key"] not in covered]
    return st


@app.get("/lists/{list_id}/notes", response_class=HTMLResponse)
def notes_page(request: Request, list_id: int):
    with db.conn() as c:
        lst = c.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    if not lst:
        raise HTTPException(404)
    st = _cbro_state(list_id)
    return templates.TemplateResponse(request, "notes.html", {
        "lst": lst, "st": st, "url": st.get("url") or cbro.guess_url(lst), "err": request.query_params.get("err")})


@app.post("/lists/{list_id}/notes")
def notes_fetch(list_id: int, url: str = Form(...)):
    url = url.strip()
    try:
        parsed = cbro.parse(cbro.fetch(url))
        res = cbro.match(list_id, parsed)
    except Exception as ex:
        db.log(f"Couldn't read notes from {url}: {ex}", "error")
        return RedirectResponse(f"/lists/{list_id}/notes?err={str(ex)[:200]}", status_code=303)
    if not parsed["items"]:
        return RedirectResponse(f"/lists/{list_id}/notes?err=That page didn't have a reading order I could read. "
                                f"Check the address, or tell me so the reader can be fixed.", status_code=303)
    with db.conn() as c:
        c.execute("DELETE FROM list_notes WHERE list_id=?", (list_id,))
        c.executemany("INSERT OR REPLACE INTO list_notes(list_id, issue_key, note, tags) VALUES (?,?,?,?)",
                      [(list_id, issue_key(n["entry"]), n["note"], json.dumps(n["tags"])) for n in res["notes"]])
    db.kv_set(f"cbro:{list_id}", json.dumps({
        "url": url, "fetched": db.now(), "tips": parsed["tips"], "found": res["found"],
        "matched": res["matched"], "unmatched": res["unmatched"],
        "suggestions": [{"by_key": issue_key(g["by"]), "by_label": label(g["by"]),
                         "replaces_key": issue_key(g["replaces"]), "replaces_label": label(g["replaces"]),
                         "note": g["note"]} for g in res["suggestions"]],
    }))
    db.log(f"Read {res['found']} issues from the reading-order page: {res['matched']} notes added"
           + (f", {len(res['suggestions'])} substitute suggestion(s)" if res["suggestions"] else ""))
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


@app.post("/lists/{list_id}/notes/clear")
def notes_clear(list_id: int):
    with db.conn() as c:
        c.execute("DELETE FROM list_notes WHERE list_id=?", (list_id,))
        c.execute("DELETE FROM kv WHERE k=?", (f"cbro:{list_id}",))
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


@app.post("/lists/{list_id}/suggestions")
def suggestion_act(list_id: int, replaces_key: str = Form(...), action: str = Form(...)):
    st = json.loads(db.kv_get(f"cbro:{list_id}", "{}") or "{}")
    g = next((x for x in st.get("suggestions", []) if x["replaces_key"] == replaces_key), None)
    if g and action == "apply":
        covers.add_substitute(g["replaces_key"], g["by_key"], g["by_label"])
        _restatus({g["replaces_key"]})
        db.log(f"{g['replaces_label']} is now covered by {g['by_label']} (from the reading-order notes)")
        _wake()
    st["suggestions"] = [x for x in st.get("suggestions", []) if x["replaces_key"] != replaces_key]
    db.kv_set(f"cbro:{list_id}", json.dumps(st))
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


# ---------------- events inside lists, combined lists (stage 5) ----------------

@app.get("/lists/{list_id}/parts", response_class=HTMLResponse)
def parts_page(request: Request, list_id: int, child: int | None = None, scan: int = 0):
    with db.conn() as c:
        lst = c.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
        if not lst:
            raise HTTPException(404)
        others = c.execute("SELECT * FROM lists WHERE id != ? ORDER BY name", (list_id,)).fetchall()
    base = compose.base_books(list_id) if (lst["kind"] or "cbl") != "combined" else []
    suggested, shared = None, 0
    if child:
        suggested = compose.suggested_before(list_id, child)
        ck = {compose.key(b) for b in compose.base_books(child)}
        shared = sum(1 for b in base if compose.key(b) in ck)
    found = None
    if scan:
        try:
            found = catalog.find_events(lst, base)
        except Exception as ex:
            found = {"error": f"Couldn't check the reading-list collection: {ex}", "events": []}
        with db.conn() as c:
            mine = {r["source_url"]: r["id"] for r in c.execute("SELECT id, source_url FROM lists WHERE source_url IS NOT NULL")}
        in_parts = {p["child_list_id"] for p in compose.parts_of(list_id)}
        for ev in found.get("events", []):
            ev["list_id"] = mine.get(ev["url"])
            ev["added"] = ev["list_id"] in in_parts
    return templates.TemplateResponse(request, "parts.html", {
        "lst": lst, "parts": compose.parts_of(list_id), "others": others, "child": child, "found": found,
        "base": [(compose.key(b), b) for b in base], "suggested": suggested, "shared": shared})


@app.post("/lists/{list_id}/parts")
def parts_add(list_id: int, child: str = Form(""), url: str = Form(""), before_key: str = Form("")):
    with db.conn() as c:
        lst = c.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    try:
        if url.strip():
            child_id = sync.import_list(cbl.fetch(url), url.strip())
            return RedirectResponse(f"/lists/{list_id}/parts?child={child_id}", status_code=303)
        child_id = int(child)
    except Exception as ex:
        db.log(f"Couldn't add that list: {ex}", "error")
        return RedirectResponse(f"/lists/{list_id}/parts", status_code=303)
    if child_id == list_id or list_id in _ancestors_of(child_id):
        return RedirectResponse(f"/lists/{list_id}/parts", status_code=303)
    mode = "append" if (lst["kind"] or "cbl") == "combined" else "event"
    compose.add_part(list_id, child_id, mode, before_key or None)
    sync.rebuild(list_id)
    db.log(f"Added {_list_names().get(child_id)} to {lst['name']}")
    _wake()
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


def _ancestors_of(list_id: int) -> set[int]:
    """Lists that (directly or not) include list_id, so we never create a loop."""
    out, todo = set(), [list_id]
    while todo:
        for d in compose.dependents(todo.pop()):
            if d not in out:
                out.add(d)
                todo.append(d)
    return out


@app.post("/lists/{list_id}/events/add")
def events_add(list_id: int, url: str = Form(...)):
    try:
        with db.conn() as c:
            row = c.execute("SELECT id FROM lists WHERE source_url=?", (url,)).fetchone()
        child_id = row["id"] if row else sync.import_list(cbl.fetch(url), url)
        if child_id != list_id and list_id not in _ancestors_of(child_id) and \
                child_id not in {p["child_list_id"] for p in compose.parts_of(list_id)}:
            compose.add_part(list_id, child_id, "event", compose.suggested_before(list_id, child_id))
            sync.rebuild(list_id)
            db.log(f"Added event {_list_names().get(child_id)} to list {list_id}")
            _wake()
    except Exception as ex:
        db.log(f"Couldn't add that event: {ex}", "error")
    return RedirectResponse(f"/lists/{list_id}/parts?scan=1#found", status_code=303)


@app.post("/parts/{part_id}/delete")
def parts_delete(part_id: int):
    list_id = compose.remove_part(part_id)
    if list_id:
        sync.rebuild(list_id)
        db.log("Removed a list from a combined/event list")
        _wake()
    return RedirectResponse(f"/lists/{list_id}" if list_id else "/lists", status_code=303)


@app.post("/lists/combined")
async def lists_combine(request: Request):
    form = await request.form()
    name = (form.get("name") or "").strip()
    ids = [int(x) for x in form.getlist("lists") if str(x).isdigit()]
    if not name or len(ids) < 2:
        return RedirectResponse("/lists?err=Give the combined list a name and pick at least two lists", status_code=303)
    with db.conn() as c:
        cur = c.execute("INSERT INTO lists(name, kind, base_books, created) VALUES (?, 'combined', '[]', ?)",
                        (name, db.now()))
        new_id = cur.lastrowid
    for i in ids:
        compose.add_part(new_id, i, "append", None)
    sync.rebuild(new_id)
    db.log(f"Created combined list {name} from {len(ids)} lists")
    _wake()
    return RedirectResponse(f"/lists/{new_id}", status_code=303)


@app.post("/lists")
async def add_list(url: str = Form(""), file: UploadFile | None = File(None)):
    try:
        if file is not None and file.filename:
            list_id = sync.import_list(await file.read(), None)
        elif url.strip():
            list_id = sync.import_list(cbl.fetch(url), url.strip())
        else:
            raise ValueError("Paste a link or choose a .cbl file.")
    except Exception as ex:
        db.log(f"Couldn't import list: {ex}", "error")
        return RedirectResponse("/lists?err=" + str(ex)[:200], status_code=303)
    _wake()
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


@app.get("/lists/{list_id}", response_class=HTMLResponse)
def list_page(request: Request, list_id: int, f: str = "all"):
    with db.conn() as c:
        lst = c.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
        if not lst:
            raise HTTPException(404)
        ents = c.execute("SELECT * FROM entries WHERE list_id=? ORDER BY position", (list_id,)).fetchall()
    want = FILTERS.get(f)
    shown = [e for e in ents if want is None or e["status"] in want]
    fcounts = {k: sum(1 for e in ents if v is None or e["status"] in v) for k, v in FILTERS.items()}
    with db.conn() as c:
        series_of = {r["id"]: r["series_id"] for r in c.execute(
            "SELECT b.id, b.series_id FROM books b JOIN entries e ON e.komga_book_id = b.id WHERE e.list_id = ?",
            (list_id,))}
    colls = covers.collections_by_key()
    rows = []   # consecutive issues from the same collection are shown as one group
    for e in shown:
        b = (colls.get(issue_key(e)) or [None])[0]
        if b and rows and rows[-1]["bundle"] and rows[-1]["bundle"]["id"] == b["id"]:
            rows[-1]["entries"].append(e)
        else:
            rows.append({"bundle": b, "entries": [e]})
    display = []
    for r in rows:
        if r["bundle"] and len(r["entries"]) > 1:
            n_read = sum(1 for e in r["entries"] if e["status"] == "read")
            display.append({"group": r["bundle"], "entries": r["entries"], "read": n_read})
        else:
            display += [{"entry": e} for e in r["entries"]]
    subs_by = {}
    for b in covers.all_bundles().values():
        if b["kind"] == "substitute":
            subs_by.setdefault(b["by_key"], []).append(b)
    return templates.TemplateResponse(request, "list.html", {
        "lst": lst, "display": display, "entries": shown, "f": f, "fcounts": fcounts, "series_of": series_of,
        "copies": ownership.copies_by_issue([issue_key(e) for e in shown]), "s": sync.list_summary(list_id),
        "covered_map": covers.covered_by(), "subs_by": subs_by, "coll_map": colls,
        "list_names": _list_names(), "parts": compose.parts_of(list_id),
        "notes": _notes_for(list_id), "cbro": _cbro_state(list_id),
        "labels": {issue_key(e): label(e) for e in ents}})


@app.post("/lists/{list_id}/settings")
def list_settings(list_id: int, auto_fetch: str = Form(""), sync_readlist: str = Form("")):
    with db.conn() as c:
        c.execute("UPDATE lists SET auto_fetch=?, sync_readlist=? WHERE id=?",
                  (1 if auto_fetch else 0, 1 if sync_readlist else 0, list_id))
    db.log(f"List {list_id}: auto-download {'on' if auto_fetch else 'off'}, "
           f"Komga read list {'on' if sync_readlist else 'off'}")
    _wake()
    return RedirectResponse(f"/lists/{list_id}", status_code=303)


@app.post("/lists/{list_id}/delete")
def delete_list(list_id: int):
    deps = compose.dependents(list_id)
    with db.conn() as c:
        c.execute("DELETE FROM list_parts WHERE list_id=? OR child_list_id=?", (list_id, list_id))
        c.execute("DELETE FROM lists WHERE id=?", (list_id,))
    for d in deps:
        sync.rebuild(d)
    db.log(f"Removed list {list_id} (its Komga read list and your files are untouched)")
    return RedirectResponse("/lists", status_code=303)


@app.post("/sync")
def sync_now(refresh: str = Form(""), back: str = Form("/")):
    if refresh:
        db.kv_set("force_refresh", "1")
        threading.Thread(target=sync.run_sync, kwargs={"force_refresh": True}, daemon=True).start()
    else:
        _wake()
    return RedirectResponse(back or "/", status_code=303)


@app.get("/entries/{entry_id}/map", response_class=HTMLResponse)
def map_page(request: Request, entry_id: int, q: str | None = None):
    with db.conn() as c:
        e = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
    if not e:
        raise HTTPException(404)
    query = q if q is not None else f"{e['series']} {e['number']}"
    results, err = [], None
    try:
        results = Komga().search_books(query) if query.strip() else []
    except Exception as ex:
        err = str(ex)
    return templates.TemplateResponse(request, "map.html", {"e": e, "q": query, "results": results, "err": err})


@app.post("/entries/{entry_id}/map")
def do_map(entry_id: int, book_id: str = Form(...)):
    with db.conn() as c:
        e = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        if not e:
            raise HTTPException(404)
        key = e["cv_issue_id"] or f"pos:{e['list_id']}:{e['position']}"
        c.execute("INSERT OR REPLACE INTO mappings(cv_issue_id, komga_book_id, created) VALUES (?,?,?)",
                  (key, book_id, db.now()))
        if not e["cv_issue_id"]:
            c.execute("UPDATE entries SET cv_issue_id=? WHERE id=?", (key, entry_id))
        c.execute("UPDATE entries SET komga_book_id=?, matched_by='manual', status='unread', detail=NULL WHERE id=?",
                  (book_id, entry_id))
    db.log(f"Mapped {label(e)} to a Komga book by hand")
    _wake()
    return RedirectResponse(f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.post("/entries/{entry_id}/unmap")
def do_unmap(entry_id: int):
    with db.conn() as c:
        e = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        c.execute("DELETE FROM mappings WHERE cv_issue_id=?", (e["cv_issue_id"],))
    _wake()
    return RedirectResponse(f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.post("/entries/{entry_id}/skip")
def toggle_skip(entry_id: int, back: str = Form("")):
    with db.conn() as c:
        e = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        new = 0 if e["skip"] else 1
        c.execute("UPDATE entries SET skip=?, status=? WHERE id=?",
                  (new, "skipped" if new else "new", entry_id))
    _wake()
    return RedirectResponse(back or f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.get("/collection", response_class=HTMLResponse)
def collection_page(request: Request, q: str = "", status: str = "all", inlist: int = 0,
                    publisher: str = "", sort: str = "name", view: str = "rows", page: int = 1):
    data = collection.collection(q, status, bool(inlist), publisher, sort, max(1, page))
    params = {"q": q, "status": status, "inlist": inlist, "publisher": publisher, "sort": sort, "view": view}
    return templates.TemplateResponse(request, "collection.html", {
        **data, "p": params, "STATUS_FILTERS": collection.STATUS_FILTERS, "SORTS": collection.SORTS})


@app.get("/series/{series_id}", response_class=HTMLResponse)
def series_page(request: Request, series_id: str):
    data = collection.series_detail(series_id)
    if not data:
        raise HTTPException(404, "That series isn't in the collection yet. Try Sync now.")
    return templates.TemplateResponse(request, "series.html", data)


# ---------------- status editing (stage 3) ----------------

def _restatus(keys: set[str]):
    """Set obvious new statuses straight away; the background sync tidies up the rest."""
    if not keys:
        return
    cps = ownership.copies_by_issue(list(keys))
    read_else = ownership.read_elsewhere()
    covered = covers.covered_by()
    with db.conn() as c:
        for key in keys:
            if key.startswith("book:"):
                rows = c.execute("SELECT * FROM entries WHERE komga_book_id=?", (key[5:],)).fetchall()
            else:
                rows = c.execute("SELECT * FROM entries WHERE cv_issue_id=?", (key,)).fetchall()
            for e in rows:
                if e["skip"] or e["komga_book_id"]:
                    continue   # Komga books take their status from Komga
                have = cps.get(key, [])
                if key in read_else:
                    st, detail = "read", "Read elsewhere"
                elif any(ownership.kind(x["format"]) != "borrowed" for x in have):
                    st, detail = "other", None
                elif key in covered:
                    st, detail = "covered", f"Covered by {covered[key]['title']}"
                elif have:
                    st, detail = "borrowed", None
                else:
                    st, detail = "missing", None
                c.execute("UPDATE entries SET status=?, detail=? WHERE id=?", (st, detail, e["id"]))


def _set_read(book_id: str | None, key: str, read: bool):
    if book_id:
        Komga().set_read(book_id, read)
        with db.conn() as c:
            c.execute("UPDATE books SET read=?, page=0 WHERE id=?", (1 if read else 0, book_id))
            c.execute("UPDATE entries SET status=?, progress_at=? WHERE komga_book_id=? AND skip=0",
                      ("read" if read else "unread", db.now(), book_id))
    else:
        ownership.set_read_elsewhere(key, read)
        _restatus({key})


def _entry(entry_id: int):
    with db.conn() as c:
        e = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
    if not e:
        raise HTTPException(404)
    return e


@app.post("/entries/{entry_id}/read")
def entry_read(entry_id: int, value: str = Form("1"), back: str = Form("")):
    e = _entry(entry_id)
    try:
        _set_read(e["komga_book_id"], issue_key(e), value == "1")
        db.log(f"Marked {label(e)} as {'read' if value == '1' else 'not read'}"
               + (" in Komga" if e["komga_book_id"] else ""))
    except Exception as ex:
        db.log(f"Couldn't update read status for {label(e)}: {ex}", "error")
    _wake()
    return RedirectResponse(back or f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.post("/entries/{entry_id}/copy")
def entry_copy(entry_id: int, format: str = Form(...), source: str = Form(""), back: str = Form("")):
    e = _entry(entry_id)
    key = issue_key(e)
    ownership.add_copy(key, format, source)
    _restatus({key})
    db.log(f"{label(e)}: added {ownership.FORMATS[format][0]}" + (f" ({source})" if source else ""))
    _wake()
    return RedirectResponse(back or f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.post("/issues/read")
def issue_read(key: str = Form(...), book_id: str = Form(""), value: str = Form("1"), back: str = Form("/")):
    try:
        _set_read(book_id or None, key, value == "1")
    except Exception as ex:
        db.log(f"Couldn't update read status: {ex}", "error")
    _wake()
    return RedirectResponse(back, status_code=303)


@app.post("/issues/copy")
def issue_copy(key: str = Form(...), format: str = Form(...), source: str = Form(""), back: str = Form("/")):
    ownership.add_copy(key, format, source)
    _restatus({key})
    _wake()
    return RedirectResponse(back, status_code=303)


@app.post("/copies/{copy_id}/remove")
def copy_remove(copy_id: int, back: str = Form("/")):
    with db.conn() as c:
        cp = c.execute("SELECT * FROM copies WHERE id=?", (copy_id,)).fetchone()
    if cp:
        ownership.remove_copy(copy_id)
        _restatus({cp["issue_key"]})
        db.log(f"Removed a {ownership.FORMATS.get(cp['format'], ('copy',))[0]} copy")
        _wake()
    return RedirectResponse(back or "/", status_code=303)


@app.post("/series/{series_id}/bulk")
def series_bulk(series_id: str, from_n: str = Form(""), to_n: str = Form(""), action: str = Form(...),
                source: str = Form("")):
    data = collection.series_detail(series_id)
    if not data:
        raise HTTPException(404)
    lo = collection._num(from_n) if from_n.strip() else float("-inf")
    hi = collection._num(to_n) if to_n.strip() else float("inf")
    picked = [t for t in data["tiles"] if lo <= t["sort"] <= hi]
    keys, done, failed = set(), 0, 0
    for t in picked:
        try:
            if action in ("read", "unread"):
                _set_read(t.get("book_id"), t["key"], action == "read")
            elif action.startswith("copy:"):
                ownership.add_copy(t["key"], action[5:], source)
            elif action == "removecopies":
                ownership.remove_copies(t["key"])
            keys.add(t["key"])
            done += 1
        except Exception as ex:
            failed += 1
            db.log(f"Bulk update failed for #{t['n']}: {ex}", "warn")
    _restatus(keys)
    what = {"read": "marked read", "unread": "marked not read", "removecopies": "copies removed"}.get(
        action, f"marked as {ownership.FORMATS.get(action[5:], ('owned',))[0]}")
    db.log(f"{data['s']['title']}: {done} issue(s) {what}" + (f", {failed} failed" if failed else ""))
    _wake()
    msg = f"{done} issue{'s' if done != 1 else ''} {what}" + (f" ({failed} failed — see Activity)" if failed else "")
    return RedirectResponse(f"/series/{series_id}?msg={msg}", status_code=303)


# ---------------- covers: substitutes and collections (stage 4) ----------------

def _issue_labels(keys) -> dict[str, dict]:
    """key -> {label, book_id, entry} from reading lists and the Komga cache."""
    out = {}
    keys = list(keys)
    with db.conn() as c:
        for k in keys:
            if k.startswith("book:"):
                b = c.execute("SELECT b.*, s.title AS st FROM books b LEFT JOIN series s ON s.id=b.series_id "
                              "WHERE b.id=?", (k[5:],)).fetchone()
                if b:
                    out[k] = {"label": f"{b['st'] or ''} #{b['number']}", "book_id": b["id"], "entry": None}
                continue
            e = c.execute("SELECT * FROM entries WHERE cv_issue_id=? ORDER BY list_id, position LIMIT 1", (k,)).fetchone()
            b = c.execute("SELECT b.*, s.title AS st FROM books b LEFT JOIN series s ON s.id=b.series_id "
                          "WHERE b.cv_issue_id=?", (k,)).fetchone()
            it = None if (e or b) else c.execute("SELECT series, number, volume FROM items WHERE issue_key=?", (k,)).fetchone()
            name = (f"{it['series']}" + (f" ({it['volume']})" if it["volume"] else "") + f" #{it['number']}") if it else f"ComicVine issue {k}"
            out[k] = {"label": label(e) if e else (f"{b['st']} #{b['number']}" if b else name),
                      "book_id": (b["id"] if b else (e["komga_book_id"] if e else None)), "entry": e}
    return out


@app.get("/entries/{entry_id}/substitute", response_class=HTMLResponse)
def substitute_page(request: Request, entry_id: int):
    e = _entry(entry_id)
    with db.conn() as c:
        near = c.execute("SELECT * FROM entries WHERE list_id=? AND id != ? AND position BETWEEN ? AND ? "
                         "ORDER BY position", (e["list_id"], e["id"], e["position"] - 12, e["position"] + 12)).fetchall()
    return templates.TemplateResponse(request, "substitute.html", {"e": e, "near": near})


@app.post("/entries/{entry_id}/substitute")
def substitute_set(entry_id: int, by_entry: int = Form(...)):
    e, by = _entry(entry_id), _entry(by_entry)
    covers.add_substitute(issue_key(e), issue_key(by), label(by))
    _restatus({issue_key(e)})
    db.log(f"{label(e)} is now covered by {label(by)}")
    _wake()
    return RedirectResponse(f"/lists/{e['list_id']}#e{entry_id}", status_code=303)


@app.post("/series/{series_id}/collection")
def series_collection(series_id: str, from_n: str = Form(""), to_n: str = Form(""), title: str = Form(...),
                      format: str = Form(""), source: str = Form("")):
    data = collection.series_detail(series_id)
    if not data:
        raise HTTPException(404)
    lo = collection._num(from_n) if from_n.strip() else float("-inf")
    hi = collection._num(to_n) if to_n.strip() else float("inf")
    keys = [t["key"] for t in data["tiles"] if lo <= t["sort"] <= hi]
    if not keys or not title.strip():
        return RedirectResponse(f"/series/{series_id}?msg=Pick a range with issues in it and give the collection a name",
                                status_code=303)
    bid = covers.add_collection(title, keys, format if format in ownership.FORMATS else None, source)
    _restatus(set(keys))
    db.log(f"Created collection {title.strip()} covering {len(keys)} issues")
    _wake()
    return RedirectResponse(f"/bundles/{bid}", status_code=303)


@app.get("/bundles/{bundle_id}", response_class=HTMLResponse)
def bundle_page(request: Request, bundle_id: int, q: str | None = None):
    b = covers.get(bundle_id)
    if not b:
        raise HTTPException(404)
    info = _issue_labels(b["items"])
    read_else = ownership.read_elsewhere()
    with db.conn() as c:
        read_books = {r[0] for r in c.execute("SELECT id FROM books WHERE read=1")}
        tpb = c.execute("SELECT b.*, s.title AS st FROM books b LEFT JOIN series s ON s.id=b.series_id WHERE b.id=?",
                        (b["komga_book_id"],)).fetchone() if b["komga_book_id"] else None
    items = []
    cps = ownership.copies_by_issue(b["items"])
    for k in b["items"]:
        i = info.get(k, {"label": k, "book_id": None, "entry": None})
        items.append({**i, "key": k, "read": k in read_else or (i["book_id"] in read_books),
                      "copies": [c for c in cps.get(k, []) if c["bundle_id"] != bundle_id]})
    items.sort(key=lambda i: (i["entry"]["position"] if i["entry"] else 10**6, i["label"]))
    results, err = [], None
    if q is not None and q.strip():
        try:
            results = Komga().search_books(q)
        except Exception as ex:
            err = str(ex)
    return templates.TemplateResponse(request, "bundle.html", {
        "b": b, "items": items, "n_read": sum(i["read"] for i in items), "tpb": tpb,
        "q": q if q is not None else b["title"], "results": results, "err": err or request.query_params.get("err"),
        "ALL_FORMATS": ownership.FORMATS, "series_choices": library.known_series(), "cv_on": comicvine.enabled(),
        "new": request.query_params.get("new")})


@app.post("/bundles/{bundle_id}/read")
def bundle_read(bundle_id: int, value: str = Form("1"), back: str = Form("")):
    b = covers.get(bundle_id)
    read = value == "1"
    info = _issue_labels(b["items"])
    failed = 0
    for k in b["items"]:
        try:
            _set_read(info.get(k, {}).get("book_id"), k, read)
        except Exception as ex:
            failed += 1
            db.log(f"Couldn't update {info.get(k, {}).get('label', k)}: {ex}", "warn")
    if b["komga_book_id"]:
        try:
            Komga().set_read(b["komga_book_id"], read)
        except Exception as ex:
            db.log(f"Couldn't update the Komga file for {b['title']}: {ex}", "warn")
    with db.conn() as c:   # this change came from you, not from Komga: don't echo it back next sync
        c.execute("UPDATE bundles SET last_tpb_read=?, last_all_read=? WHERE id=?", (int(read), int(read), bundle_id))
    db.log(f"{b['title']}: marked {len(b['items']) - failed} issues {'read' if read else 'not read'}")
    _wake()
    return RedirectResponse(back or f"/bundles/{bundle_id}", status_code=303)


@app.post("/bundles/{bundle_id}/format")
def bundle_format(bundle_id: int, format: str = Form(""), source: str = Form("")):
    covers.set_format(bundle_id, format if format in ownership.FORMATS else None, source)
    b = covers.get(bundle_id)
    _restatus(set(b["items"]))
    _wake()
    return RedirectResponse(f"/bundles/{bundle_id}", status_code=303)


@app.post("/bundles/{bundle_id}/link")
def bundle_link(bundle_id: int, book_id: str = Form("")):
    covers.link_komga(bundle_id, book_id or None)
    b = covers.get(bundle_id)
    _restatus(set(b["items"]))
    db.log(f"{b['title']}: " + ("linked to a Komga file" if book_id else "unlinked from its Komga file"))
    _wake()
    return RedirectResponse(f"/bundles/{bundle_id}", status_code=303)


@app.post("/bundles/{bundle_id}/delete")
def bundle_delete(bundle_id: int, back: str = Form("/")):
    b = covers.get(bundle_id)
    if b:
        covers.delete(bundle_id)
        _restatus(set(b["items"]))
        db.log(f"Removed {'substitute' if b['kind'] == 'substitute' else 'collection'}: {b['title']}")
        _wake()
    return RedirectResponse(back or "/", status_code=303)


@app.get("/thumb/series/{series_id}")
def series_thumb(series_id: str):
    try:
        t = Komga().series_thumbnail(series_id)
    except Exception:
        t = None
    if not t:
        raise HTTPException(404)
    return Response(t[0], media_type=t[1], headers={"Cache-Control": "max-age=86400"})


@app.get("/thumb/{book_id}")
def thumb(book_id: str):
    try:
        t = Komga().thumbnail(book_id)
    except Exception:
        t = None
    if not t:
        raise HTTPException(404)
    return Response(t[0], media_type=t[1], headers={"Cache-Control": "max-age=86400"})


@app.get("/log", response_class=HTMLResponse)
def log_page(request: Request):
    with db.conn() as c:
        rows = c.execute("SELECT * FROM log ORDER BY id DESC LIMIT 300").fetchall()
    return templates.TemplateResponse(request, "log.html", {"rows": rows})


@app.get("/healthz")
def health():
    return {"ok": True, "last_sync": db.kv_get("last_sync"), "state": db.kv_get("sync_state")}
