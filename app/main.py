import threading
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import cbl, db, sync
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
}
FILTERS = {
    "all": None,
    "owned": {"read", "reading", "unread"},
    "unread": {"reading", "unread"},
    "coming": {"wanted", "snatched", "downloaded", "adding", "waiting"},
    "missing": {"missing", "error", "ignored", "new"},
    "attention": {"downloaded", "error"},
    "skipped": {"skipped"},
}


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
templates.env.globals.update(settings=settings, STATUS_LABEL=STATUS_LABEL, label=label,
                             kv=db.kv_get, FILTERS=FILTERS)


@app.on_event("startup")
def startup():
    db.init()
    db.kv_set("sync_state", "idle")
    threading.Thread(target=sync.loop, daemon=True).start()


def _wake():
    sync.wake.set()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with db.conn() as c:
        lists = c.execute("SELECT * FROM lists ORDER BY name").fetchall()
        log = c.execute("SELECT * FROM log ORDER BY id DESC LIMIT 8").fetchall()
    cards = [(l, sync.list_summary(l["id"])) for l in lists]
    return templates.TemplateResponse(request, "dashboard.html", {"cards": cards, "log": log})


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
        return RedirectResponse("/?err=" + str(ex)[:200], status_code=303)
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
    return templates.TemplateResponse(request, "list.html", {
        "lst": lst, "entries": shown, "f": f, "fcounts": fcounts, "s": sync.list_summary(list_id)})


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
    with db.conn() as c:
        c.execute("DELETE FROM lists WHERE id=?", (list_id,))
    db.log(f"Removed list {list_id} (its Komga read list and your files are untouched)")
    return RedirectResponse("/", status_code=303)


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
